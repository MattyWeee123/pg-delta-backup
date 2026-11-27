"""The true number of changed pages: every 8 KiB page of a copy before and after a refresh, compared byte for byte.

    python3 pagediff.py --old /data/B --new /data/Bw --out /data/mon/pagediff.json [--block 8192]

This is the minimum any tool had to write to turn the old copy into the new one, counted independently of
pgdelta's own statistics (which it cross-checks). Files are compared 1 MiB at a time and a differing MiB page
by page. It reads both copies in full, so run it after the timed copy. Standard library only.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import Counter

CHUNK = 1 << 20


def category(rel):
    top = rel.split(os.sep, 1)[0]
    return top if top in ('base', 'global', 'pg_wal', 'pg_xact', 'pg_multixact') else 'other'


def compare_file(old_path, new_path, block):
    """(pages in the new file, pages that differ or are new)."""
    size = os.path.getsize(new_path)
    pages = (size + block - 1) // block
    if not os.path.exists(old_path):
        return pages, pages
    changed = 0
    with open(old_path, 'rb') as old, open(new_path, 'rb') as new:
        while True:
            a, b = old.read(CHUNK), new.read(CHUNK)
            if not b:
                break
            if a == b:
                continue
            for i in range(0, len(b), block):
                if a[i:i + block] != b[i:i + block]:
                    changed += 1
    return pages, changed


def diff(old_root, new_root, block=8192):
    started = time.perf_counter()
    totals, by_category, files = Counter(), {}, []
    for directory, _, names in os.walk(new_root):
        for name in names:
            new_path = os.path.join(directory, name)
            if os.path.islink(new_path) or not os.path.isfile(new_path):
                continue
            rel = os.path.relpath(new_path, new_root)
            pages, changed = compare_file(os.path.join(old_root, rel), new_path, block)
            totals['pages'] += pages
            totals['changed'] += changed
            totals['files'] += 1
            row = by_category.setdefault(category(rel), Counter())
            row['pages'] += pages
            row['changed'] += changed
            if changed:
                files.append((changed, pages, rel))
    files.sort(reverse=True)
    return {'block': block, 'pages': totals['pages'], 'changed_pages': totals['changed'],
            'changed_bytes': totals['changed'] * block, 'files': totals['files'],
            'changed_share': round(totals['changed'] / totals['pages'], 6) if totals['pages'] else 0,
            'by_category': {k: dict(v) for k, v in sorted(by_category.items())},
            'top_files': [{'path': p, 'changed': c, 'pages': n} for c, n, p in files[:20]],
            'seconds': round(time.perf_counter() - started, 1)}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('--old', required=True)
    ap.add_argument('--new', required=True)
    ap.add_argument('--out', required=True)
    ap.add_argument('--block', type=int, default=8192)
    a = ap.parse_args(argv)
    result = diff(a.old, a.new, a.block)
    with open(a.out, 'w') as f:
        json.dump(result, f, indent=1)
    print(json.dumps({k: result[k] for k in ('pages', 'changed_pages', 'changed_share', 'seconds')}))
    return 0


if __name__ == '__main__':
    sys.exit(main())
