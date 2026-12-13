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
 * pgd_send_runs: a file's runs of pages read, checked and written as PAGE_DATA frames in one call (the native send
 *   loop, December 1): reader threads fill a ring of buffers while the calling thread writes, so the sending
 *   thread never returns to Python between runs.
 * pgd_mask_page, pgd_mask_run: the masked page comparison's canonical form of heap and btree pages (December 7;
 *   pgdelta/pagemask.py is the reference and documents the rules).
 * pgd_hmac_sha256_masked_leaves: pgd_hmac_sha256_leaves of each 8 KiB page's canonical form, masked in a scratch
 *   copy of one page inside the leaf loop (owner's yes, December 7: step 6 measured +22% CPU when each whole run
 *   was masked into a new buffer before hashing). A short last piece is hashed as it is.
 */
#include <errno.h>
#include <poll.h>
#include <pthread.h>
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/uio.h>
#include <time.h>
#include <unistd.h>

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

int pgd_version(void) { return 4; }

static long hmac_leaves(const unsigned char *key, size_t key_len, const unsigned char *data, size_t len,
                        size_t block, unsigned char *out, size_t digest_size, int kind, int level);
int pgd_mask_page(unsigned char *page, int kind, int level);

long pgd_hmac_sha256_leaves(const unsigned char *key, size_t key_len, const unsigned char *data, size_t len,
                            size_t block, unsigned char *out, size_t digest_size)
{
    return hmac_leaves(key, key_len, data, len, block, out, digest_size, 0, 1);
}

/* The leaf loop; kind 0 hashes the pages as they are, PGD_MASK_HEAP or PGD_MASK_BTREE each 8 KiB page's canonical
 * form at `level` (see pgd_hmac_sha256_masked_leaves). */
static long hmac_leaves(const unsigned char *key, size_t key_len, const unsigned char *data, size_t len,
                        size_t block, unsigned char *out, size_t digest_size, int kind, int level)
{
    unsigned char k[64], pad[64], md[32];
    unsigned char scratch[8192] __attribute__((aligned(16)));
    SHA256_CTX inner, outer, c;
    size_t offset, i;
    long count = 0;

    if (block == 0 || digest_size == 0 || digest_size > 32)
        return -1;
    if (kind != 0 && (block != sizeof scratch || (level != 1 && level != 2)))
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
        const unsigned char *bytes = data + offset;
        if (kind != 0 && piece == sizeof scratch) {
            memcpy(scratch, bytes, sizeof scratch);
            pgd_mask_page(scratch, kind, level);  /* 0 (not masked) leaves the copy as the page is */
            bytes = scratch;
        }
        c = inner;
        SHA256_Update(&c, bytes, piece);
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


/* ---- The masked page comparison's canonical form (pgdelta/pagemask.py is the reference; same bytes) -------- */
#define PGD_MASK_HEAP 1
#define PGD_MASK_BTREE 2
#define PGD_MAXALIGN(n) (((n) + 7u) & ~7u)

static uint16_t mask_get16(const unsigned char *p) { uint16_t v; memcpy(&v, p, 2); return v; }
static uint32_t mask_get32(const unsigned char *p) { uint32_t v; memcpy(&v, p, 4); return v; }
static void mask_put16(unsigned char *p, uint16_t v) { memcpy(p, &v, 2); }
static void mask_put32(unsigned char *p, uint32_t v) { memcpy(p, &v, 4); }

static int mask_checks(const unsigned char *page, int kind)
{
    uint32_t lower, upper, special, k;
    size_t i;

    for (i = 0; i < BLCKSZ && !page[i]; i++)
        ;
    if (i == BLCKSZ)
        return 0;
    lower = mask_get16(page + 12);
    upper = mask_get16(page + 14);
    special = mask_get16(page + 16);
    if (mask_get16(page + 18) != (BLCKSZ | 4) || lower < 24 || lower > upper || upper > special || special > BLCKSZ
        || (lower - 24) % 4)
        return 0;
    if (kind == PGD_MASK_HEAP) {
        if (special != BLCKSZ)
            return 0;
    } else if (kind == PGD_MASK_BTREE) {
        if (special != BLCKSZ - 16)
            return 0;
        if ((mask_get16(page + special + 12) & (0x0004 | 0x0008 | 0x0010 | 0x0100)) || mask_get16(page + special + 14) > 0xFF7F)
            return 0;
    } else {
        return 0;
    }
    for (k = 0; k < (lower - 24) / 4; k++) {
        uint32_t w = mask_get32(page + 24 + 4 * k), off = w & 0x7FFF, flags = (w >> 15) & 3, len = w >> 17;
        if (len == 0)
            continue;
        if (off < upper || off % 8 || off + PGD_MAXALIGN(len) > special)
            return 0;
        if (kind == PGD_MASK_HEAP && flags == 1 && len < 24)
            return 0;
    }
    return 1;
}

/* One page in place: 1 masked, 0 left as it is (masking doesn't apply), -1 a bad level. */
int pgd_mask_page(unsigned char *page, int kind, int level)
{
    uint32_t lower, upper, special, k;
    int leaf = 0;

    if (level != 1 && level != 2)
        return -1;
    if (!mask_checks(page, kind))
        return 0;
    lower = mask_get16(page + 12);
    upper = mask_get16(page + 14);
    special = mask_get16(page + 16);
    mask_put16(page + 8, 0);                                              /* pd_checksum */
    mask_put16(page + 10, mask_get16(page + 10) & ~(0x0001 | 0x0002));  /* PD_HAS_FREE_LINES, PD_PAGE_FULL */
    mask_put32(page + 20, 0);                                             /* pd_prune_xid */
    memset(page + lower, 0, upper - lower);                               /* unused space */
    if (kind == PGD_MASK_BTREE)
        leaf = mask_get16(page + special + 12) & 0x0001;                  /* BTP_LEAF */
    for (k = 0; k < (lower - 24) / 4; k++) {
        uint32_t w = mask_get32(page + 24 + 4 * k), off = w & 0x7FFF, flags = (w >> 15) & 3, len = w >> 17;
        if (len)
            memset(page + off + len, 0, PGD_MAXALIGN(len) - len);        /* padding */
        if (kind == PGD_MASK_HEAP && flags == 1) {
            uint16_t infomask = mask_get16(page + off + 20);
            if (!(infomask & 0xC000))                                     /* not HEAP_MOVED: t_cid, not xvac */
                mask_put32(page + off + 8, 0);
            if (level >= 2) {
                infomask &= ~(0x0400 | 0x0800);                           /* HEAP_XMAX_COMMITTED, _INVALID */
                if ((infomask & 0x0300) != 0x0300)                        /* not HEAP_XMIN_FROZEN */
                    infomask &= ~0x0300;
                mask_put16(page + off + 20, infomask);
            }
        } else if (leaf && level >= 2 && flags == 3) {                    /* LP_DEAD -> LP_NORMAL */
            mask_put32(page + 24 + 4 * k, (w & ~(3u << 15)) | (1u << 15));
        }
    }
    if (kind == PGD_MASK_BTREE) {
        uint16_t flags = mask_get16(page + special + 12) & ~0x0020;       /* BTP_SPLIT_END */
        if (level >= 2)
            flags &= ~0x0040;                                             /* BTP_HAS_GARBAGE */
        mask_put16(page + special + 12, flags);
        mask_put16(page + special + 14, 0);                               /* btpo_cycleid */
    }
    return 1;
}

/* `data` copied to `out` with each 8 KiB page in its canonical form: the number of pages masked, or -1. */
long pgd_mask_run(const unsigned char *data, size_t len, unsigned char *out, int kind, int level)
{
    size_t offset;
    long masked = 0;

    if (len % BLCKSZ || (level != 1 && level != 2))
        return -1;
    memcpy(out, data, len);
    for (offset = 0; offset < len; offset += BLCKSZ)
        masked += pgd_mask_page(out + offset, kind, level);
    return masked;
}

/* pgd_hmac_sha256_leaves of each 8 KiB page's canonical form (kind PGD_MASK_HEAP or PGD_MASK_BTREE, level 1 or 2):
 * the pieces hashed, or -1 (block not 8 KiB, a bad kind or level). */
long pgd_hmac_sha256_masked_leaves(const unsigned char *key, size_t key_len, const unsigned char *data, size_t len,
                                   size_t block, unsigned char *out, size_t digest_size, int kind, int level)
{
    if (kind != PGD_MASK_HEAP && kind != PGD_MASK_BTREE)
        return -1;
    return hmac_leaves(key, key_len, data, len, block, out, digest_size, kind, level);
}

/* ---- The native send loop ----------------------------------------------------------------------------------- */
#define FRAME_PAGE_DATA 6 /* pgdelta.protocol.PAGE_DATA */
#define SHOWN_FAILURES 8

typedef struct {
    uint64_t first;  /* the run's first page */
    uint64_t length; /* its bytes (the file's last page may be short) */
} pgd_run;

typedef struct {
    /* in */
    int file_fd;            /* the source file; -1 when it is gone (its pages are zeros, as when it was hashed) */
    int out_fd;             /* the stream: a socket or a pipe, blocking or not */
    uint32_t file_index;
    uint32_t block;
    const pgd_run *runs;
    size_t nruns;
    int check;              /* 1: PostgreSQL page checksums, pg_basebackup's rules */
    uint32_t checksum_base; /* the block number of the file's page 0 (segment number * blocks per segment) */
    uint64_t skip_lsn;      /* the backup's start: a page with an LSN at or past it is not checked */
    size_t window;          /* bytes read ahead of the write */
    int threads;            /* reader threads */
    /* out */
    uint64_t frames, bytes; /* frames written, and their bytes, headers included */
    uint64_t pages_checked, pages_skipped, failures;
    uint32_t failed_blocks[SHOWN_FAILURES];
    uint32_t failed_shown;
    uint64_t read_ns, check_ns, write_ns; /* read and check summed over the reader threads */
    int err;                /* errno of the first failure, 0 if none */
    long err_run;           /* the run it failed at, -1 if none */
    int err_stage;          /* 1 reading the file, 2 writing the stream, 3 out of memory */
} pgd_send_job;

typedef struct {
    pgd_send_job *job;
    pthread_mutex_t mutex;
    pthread_cond_t ready_cv, free_cv;
    unsigned char **slots;
    long *ready;            /* per slot: the run it holds, ready to write, or -1 */
    size_t nslots, slot_bytes, next_read, consumed;
    int stop;
} pgd_loop;

static uint64_t now_ns(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000000000u + (uint64_t)ts.tv_nsec;
}

/* `length` bytes at `offset`, zeros past the file's end (a file that shrank, or is gone). 0, or an errno. */
static int read_upto(int fd, unsigned char *buf, size_t length, uint64_t offset)
{
    size_t done = 0;
    while (fd >= 0 && done < length) {
        ssize_t got = pread(fd, buf + done, length - done, (off_t)(offset + done));
        if (got < 0) {
            if (errno == EINTR)
                continue;
            return errno;
        }
        if (got == 0)
            break;
        done += (size_t)got;
    }
    if (done < length)
        memset(buf + done, 0, length - done);
    return 0;
}

static void fail(pgd_loop *loop, int err, long run, int stage)
{
    pgd_send_job *job = loop->job;
    if (!job->err) {
        job->err = err;
        job->err_run = run;
        job->err_stage = stage;
    }
    loop->stop = 1;
    pthread_cond_broadcast(&loop->ready_cv);
    pthread_cond_broadcast(&loop->free_cv);
}

/* One run read into its slot and, if asked, checked; a page that fails is read again once and checked again. */
static int fill(pgd_loop *loop, size_t index, unsigned char *buf, uint64_t *checked, uint64_t *skipped,
                uint32_t *failed, uint32_t *nfailed, uint64_t *rns, uint64_t *cns)
{
    pgd_send_job *job = loop->job;
    const pgd_run *run = &job->runs[index];
    uint64_t t0 = now_ns(), t1;
    int rc = read_upto(job->file_fd, buf, run->length, run->first * job->block);
    t1 = now_ns();
    *rns += t1 - t0;
    if (rc)
        return rc;
    *nfailed = 0;
    if (job->check && job->block == BLCKSZ) {
        size_t whole = run->length - run->length % BLCKSZ, pages = whole / BLCKSZ, i;
        uint32_t bad[256], skips = 0;
        long failures = pages ? pgd_checksum_pages(buf, whole, job->checksum_base + (uint32_t)run->first,
                                                   job->skip_lsn, bad, pages < 256 ? pages : 256, &skips) : 0;
        *checked = pages - skips;
        *skipped = skips;
        for (i = 0; failures > 0 && i < (size_t)failures && i < 256; i++) {
            unsigned char *page = buf + (size_t)bad[i] * BLCKSZ;
            uint32_t again_bad[1], again_skips;
            rc = read_upto(job->file_fd, page, BLCKSZ, (run->first + bad[i]) * BLCKSZ);
            if (rc)
                return rc;
            if (pgd_checksum_pages(page, BLCKSZ, job->checksum_base + (uint32_t)(run->first + bad[i]), job->skip_lsn,
                                   again_bad, 1, &again_skips) > 0)
                failed[(*nfailed)++] = job->checksum_base + (uint32_t)(run->first + bad[i]);
        }
        *cns += now_ns() - t1;
    }
    return 0;
}

static void *reader(void *arg)
{
    pgd_loop *loop = arg;
    pgd_send_job *job = loop->job;
    uint64_t rns = 0, cns = 0;
    uint32_t failed[256];
    pthread_mutex_lock(&loop->mutex);
    for (;;) {
        size_t index, slot;
        uint64_t checked = 0, skipped = 0;
        uint32_t nfailed = 0, k;
        int rc;
        if (loop->stop || loop->next_read >= job->nruns)
            break;
        index = loop->next_read++;
        while (!loop->stop && index - loop->consumed >= loop->nslots)
            pthread_cond_wait(&loop->free_cv, &loop->mutex);
        if (loop->stop)
            break;
        slot = index % loop->nslots;
        pthread_mutex_unlock(&loop->mutex);
        rc = fill(loop, index, loop->slots[slot], &checked, &skipped, failed, &nfailed, &rns, &cns);
        pthread_mutex_lock(&loop->mutex);
        if (rc) {
            fail(loop, rc, (long)index, 1);
            break;
        }
        job->pages_checked += checked;
        job->pages_skipped += skipped;
        job->failures += nfailed;
        for (k = 0; k < nfailed && job->failed_shown < SHOWN_FAILURES; k++)
            job->failed_blocks[job->failed_shown++] = failed[k];
        loop->ready[slot] = (long)index;
        pthread_cond_broadcast(&loop->ready_cv);
    }
    job->read_ns += rns;
    job->check_ns += cns;
    pthread_mutex_unlock(&loop->mutex);
    return NULL;
}

/* All of iov written to fd, waiting for room when it is non-blocking. 0, or an errno. */
static int write_all(int fd, struct iovec *iov, int count)
{
    while (count > 0) {
        ssize_t put = writev(fd, iov, count);
        if (put < 0) {
            if (errno == EINTR)
                continue;
            if (errno == EAGAIN || errno == EWOULDBLOCK) {
                struct pollfd p = {fd, POLLOUT, 0};
                if (poll(&p, 1, -1) < 0 && errno != EINTR)
                    return errno;
                continue;
            }
            return errno;
        }
        while (count > 0 && (size_t)put >= iov->iov_len) {
            put -= (ssize_t)iov->iov_len;
            iov++;
            count--;
        }
        if (count > 0 && put > 0) {
            iov->iov_base = (char *)iov->iov_base + put;
            iov->iov_len -= (size_t)put;
        }
    }
    return 0;
}

static void put_be32(unsigned char *p, uint32_t v) { p[0] = v >> 24; p[1] = v >> 16; p[2] = v >> 8; p[3] = v; }
static void put_be64(unsigned char *p, uint64_t v) { put_be32(p, (uint32_t)(v >> 32)); put_be32(p + 4, (uint32_t)v); }

/* The runs of one file, read on `threads` threads up to `window` bytes ahead, written in order as PAGE_DATA frames
 * (pgdelta.protocol: a 5-byte header, size and type, then the file index, the first page and the pages). Returns
 * 0, or -1 with job->err, err_run and err_stage set; job->frames and bytes say what was written before it. */
int pgd_send_runs(pgd_send_job *job)
{
    pgd_loop loop;
    pthread_t threads[16];
    size_t i, longest = 0, started = 0;
    int nthreads = job->threads < 1 ? 1 : (job->threads > 16 ? 16 : job->threads);

    job->frames = job->bytes = job->pages_checked = job->pages_skipped = job->failures = 0;
    job->failed_shown = 0;
    job->read_ns = job->check_ns = job->write_ns = 0;
    job->err = 0;
    job->err_run = -1;
    job->err_stage = 0;
    if (job->nruns == 0)
        return 0;
    for (i = 0; i < job->nruns; i++)
        if (job->runs[i].length > longest)
            longest = job->runs[i].length;
    memset(&loop, 0, sizeof loop);
    loop.job = job;
    loop.slot_bytes = longest;
    loop.nslots = job->window / (longest ? longest : 1);
    if (loop.nslots < 2)
        loop.nslots = 2;
    if (loop.nslots > job->nruns)
        loop.nslots = job->nruns;
    if ((size_t)nthreads > loop.nslots)
        nthreads = (int)loop.nslots;
    loop.slots = calloc(loop.nslots, sizeof *loop.slots);
    loop.ready = malloc(loop.nslots * sizeof *loop.ready);
    if (!loop.slots || !loop.ready) {
        free(loop.slots);
        free(loop.ready);
        job->err = ENOMEM;
        job->err_stage = 3;
        return -1;
    }
    for (i = 0; i < loop.nslots; i++) {
        loop.ready[i] = -1;
        if (!(loop.slots[i] = malloc(longest ? longest : 1))) {
            job->err = ENOMEM;
            job->err_stage = 3;
            goto out;
        }
    }
    pthread_mutex_init(&loop.mutex, NULL);
    pthread_cond_init(&loop.ready_cv, NULL);
    pthread_cond_init(&loop.free_cv, NULL);
    for (i = 0; i < (size_t)nthreads; i++)
        if (pthread_create(&threads[i], NULL, reader, &loop) == 0)
            started++;
    if (!started) {
        job->err = EAGAIN;
        job->err_stage = 3;
        goto done;
    }
    for (i = 0; i < job->nruns; i++) {
        size_t slot = i % loop.nslots;
        unsigned char head[17];
        struct iovec iov[2];
        uint64_t t0;
        int rc;
        pthread_mutex_lock(&loop.mutex);
        while (!loop.stop && loop.ready[slot] != (long)i)
            pthread_cond_wait(&loop.ready_cv, &loop.mutex);
        if (loop.ready[slot] != (long)i) {
            pthread_mutex_unlock(&loop.mutex);
            break;
        }
        pthread_mutex_unlock(&loop.mutex);
        put_be32(head, (uint32_t)(12 + job->runs[i].length));
        head[4] = FRAME_PAGE_DATA;
        put_be32(head + 5, job->file_index);
        put_be64(head + 9, job->runs[i].first);
        iov[0].iov_base = head;
        iov[0].iov_len = sizeof head;
        iov[1].iov_base = loop.slots[slot];
        iov[1].iov_len = job->runs[i].length;
        t0 = now_ns();
        rc = write_all(job->out_fd, iov, 2);
        job->write_ns += now_ns() - t0;
        pthread_mutex_lock(&loop.mutex);
        if (rc) {
            fail(&loop, rc, (long)i, 2);
            pthread_mutex_unlock(&loop.mutex);
            break;
        }
        job->frames++;
        job->bytes += sizeof head + job->runs[i].length;
        loop.ready[slot] = -1;
        loop.consumed = i + 1;
        pthread_cond_broadcast(&loop.free_cv);
        pthread_mutex_unlock(&loop.mutex);
    }
    pthread_mutex_lock(&loop.mutex);
    loop.stop = 1;
    pthread_cond_broadcast(&loop.free_cv);
    pthread_cond_broadcast(&loop.ready_cv);
    pthread_mutex_unlock(&loop.mutex);
    for (i = 0; i < started; i++)
        pthread_join(threads[i], NULL);
done:
    pthread_cond_destroy(&loop.ready_cv);
    pthread_cond_destroy(&loop.free_cv);
    pthread_mutex_destroy(&loop.mutex);
out:
    for (i = 0; i < loop.nslots; i++)
        free(loop.slots[i]);
    free(loop.slots);
    free(loop.ready);
    return job->err ? -1 : 0;
}
