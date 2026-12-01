/*
 * pgdelta's native core (owner decision, December 1, 2026): the per-page work in one call per run of pages,
 * so Python's interpreter and its global lock are paid once per run instead of once per page.
 *
 * Built by pgdelta.native into a shared library and called through ctypes, which releases the GIL for the
 * whole call. Linked against the libcrypto (OpenSSL) the platform has; its SHA-256 uses the CPU's SHA
 * instructions where there are any.
 *
 * pgd_hmac_sha256_leaves: HMAC-SHA256 of each `block`-byte piece of `data` (the last may be short),
 *   truncated to `digest_size` bytes, as pgdelta.hashing.Hasher.leaf computes it for --hash sha256.
 * pgd_checksum_pages: PostgreSQL's page checksum (src/include/storage/checksum_impl.h, PostgreSQL License)
 *   checked for each 8 KiB page of a run, with pg_basebackup's rules (src/backend/backup/basebackup.c):
 *   a new (all-zero header) page and a page whose LSN is at or past the backup's start are skipped.
 */
#include <stddef.h>
#include <stdint.h>
#include <string.h>

/* OpenSSL's SHA256_CTX and its low-level calls (deprecated in 3.0, still exported, ABI-stable). */
typedef struct {
    unsigned int h[8];
    unsigned int Nl, Nh;
    unsigned int data[16];
    unsigned int num, md_len;
} SHA256_CTX;
int SHA256_Init(SHA256_CTX *c);
int SHA256_Update(SHA256_CTX *c, const void *data, size_t len);
int SHA256_Final(unsigned char *md, SHA256_CTX *c);

int pgd_version(void) { return 1; }

long pgd_hmac_sha256_leaves(const unsigned char *key, size_t key_len, const unsigned char *data, size_t len,
                            size_t block, unsigned char *out, size_t digest_size)
{
    unsigned char k[64], pad[64], md[32];
    SHA256_CTX inner, outer, c;
    size_t offset, i;
    long count = 0;

    if (block == 0 || digest_size == 0 || digest_size > 32)
        return -1;
    memset(k, 0, sizeof k);
    if (key_len > 64) {
        SHA256_Init(&c);
        SHA256_Update(&c, key, key_len);
        SHA256_Final(k, &c);
    } else {
        memcpy(k, key, key_len);
    }
    for (i = 0; i < 64; i++)
        pad[i] = k[i] ^ 0x36;
    SHA256_Init(&inner);
    SHA256_Update(&inner, pad, 64);
    for (i = 0; i < 64; i++)
        pad[i] = k[i] ^ 0x5c;
    SHA256_Init(&outer);
    SHA256_Update(&outer, pad, 64);
    for (offset = 0; offset < len; offset += block, count++) {
        size_t piece = len - offset < block ? len - offset : block;
        c = inner;
        SHA256_Update(&c, data + offset, piece);
        SHA256_Final(md, &c);
        c = outer;
        SHA256_Update(&c, md, 32);
        SHA256_Final(md, &c);
        memcpy(out + (size_t)count * digest_size, md, digest_size);
    }
    return count;
}

/* ---- PostgreSQL's page checksum (checksum_impl.h) ------------------------------------------------------- */
#define BLCKSZ 8192
#define N_SUMS 32
#define FNV_PRIME 16777619

static const uint32_t checksum_base_offsets[N_SUMS] = {
    0x5B1F36E9, 0xB8525960, 0x02AB50AA, 0x1DE66D2A, 0x79FF467A, 0x9BB9F8A3, 0x217E7CD2, 0x83E13D2C,
    0xF8D4474F, 0xE39EB970, 0x42C6AE16, 0x993216FA, 0x7B093B5D, 0x98DAFF3C, 0xF718902A, 0x0B1C9CDB,
    0xE58F764B, 0x187636BC, 0x5D7B3BB1, 0xE73DE7DE, 0x92BEC979, 0xCCA6C0B2, 0x304A0979, 0x85AA43D4,
    0x783125BB, 0x6CA8EAA2, 0xE407EAC6, 0x4B5CFC3E, 0x9FBF8C76, 0x15CA20BE, 0xF2CA9FD3, 0x959BD756
};

#define CHECKSUM_COMP(checksum, value) \
    do { \
        uint32_t __tmp = (checksum) ^ (value); \
        (checksum) = __tmp * FNV_PRIME ^ (__tmp >> 17); \
    } while (0)

static uint32_t pg_checksum_block(const uint32_t *data)
{
    uint32_t sums[N_SUMS];
    uint32_t result = 0;
    uint32_t i, j;

    memcpy(sums, checksum_base_offsets, sizeof(checksum_base_offsets));
    for (i = 0; i < (uint32_t)(BLCKSZ / (sizeof(uint32_t) * N_SUMS)); i++)
        for (j = 0; j < N_SUMS; j++)
            CHECKSUM_COMP(sums[j], data[i * N_SUMS + j]);
    for (i = 0; i < 2; i++)
        for (j = 0; j < N_SUMS; j++)
            CHECKSUM_COMP(sums[j], 0);
    for (i = 0; i < N_SUMS; i++)
        result ^= sums[i];
    return result;
}

/* The page header: pd_lsn (8 bytes: xlogid, xrecoff), pd_checksum (2), pd_flags (2), pd_lower, pd_upper... */
#define PD_CHECKSUM_OFFSET 8
#define PD_UPPER_OFFSET 14

uint16_t pgd_page_checksum(const unsigned char *page, uint32_t blkno)
{
    uint32_t copy[BLCKSZ / sizeof(uint32_t)];
    uint32_t checksum;

    memcpy(copy, page, BLCKSZ);
    ((unsigned char *)copy)[PD_CHECKSUM_OFFSET] = 0;
    ((unsigned char *)copy)[PD_CHECKSUM_OFFSET + 1] = 0;
    checksum = pg_checksum_block(copy);
    checksum ^= blkno;
    return (uint16_t)((checksum % 65535) + 1);
}

/*
 * The pages of `data` (whole 8 KiB pages, the first being block `first_blkno` of its relation segment file)
 * whose checksum fails, by pg_basebackup's rules. Writes up to `max_bad` page indexes (0-based in `data`)
 * into `bad` and returns how many failed (which may exceed max_bad); -1 if `len` is not whole pages.
 * `skip_lsn`: a page whose LSN is at or past it was written after the backup started and is skipped (WAL
 * replay restores it); `skipped` receives how many were skipped that way or as new.
 */
long pgd_checksum_pages(const unsigned char *data, size_t len, uint32_t first_blkno, uint64_t skip_lsn,
                        uint32_t *bad, size_t max_bad, uint32_t *skipped)
{
    size_t pages, i;
    long failures = 0;
    uint32_t skips = 0;

    if (len % BLCKSZ)
        return -1;
    pages = len / BLCKSZ;
    for (i = 0; i < pages; i++) {
        const unsigned char *page = data + i * BLCKSZ;
        uint16_t upper, stored;
        uint32_t xlogid, xrecoff;
        uint64_t lsn;

        memcpy(&upper, page + PD_UPPER_OFFSET, 2);
        if (upper == 0) {  /* PageIsNew: never initialized, nothing to check */
            skips++;
            continue;
        }
        memcpy(&xlogid, page, 4);
        memcpy(&xrecoff, page + 4, 4);
        lsn = ((uint64_t)xlogid << 32) | xrecoff;
        if (lsn >= skip_lsn) {
            skips++;
            continue;
        }
        memcpy(&stored, page + PD_CHECKSUM_OFFSET, 2);
        if (pgd_page_checksum(page, first_blkno + (uint32_t)i) != stored) {
            if ((size_t)failures < max_bad)
                bad[failures] = (uint32_t)i;
            failures++;
        }
    }
    if (skipped)
        *skipped = skips;
    return failures;
}
