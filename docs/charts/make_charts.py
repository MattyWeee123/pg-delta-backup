"""The README's charts, as SVG, from the December 7-8 same-session runs (hdb50-lssd-vspgb, hdb500-lssd-vspgb; runs/ is not in git).

Standard library only: python3 docs/charts/make_charts.py writes copy-time.svg and data-sent.svg beside this file,
each in a light and a dark version. The numbers are typed in below from the runs' report.md; see
docs/research/2026-12-08-pgdelta-vs-pg-basebackup.md.
"""
from pathlib import Path

HERE = Path(__file__).resolve().parent
THEMES = {  # pgdelta blue, pg_basebackup orange, as in the December 1 slides
    'light': dict(pgd='#2a78d6', pgb='#eb6834', ink='#0b0b0b', ink2='#52514e', grid='#d9d8d4', bg='#ffffff'),
    'dark': dict(pgd='#3987e5', pgb='#d95926', ink='#f0efec', ink2='#c3c2b7', grid='#3a3a38', bg='#0d1117'),
}
SETUP = ('HammerDB TPROC-C, 256 users; two n2-highmem-16 VMs, 16 local SSDs each; PostgreSQL 17; '
         'one session per size, Dec 7-8, 2026.')

# name: (y-axis label, tick suffix, [(pgdelta, pg_basebackup, headline, pgdelta label, pg_basebackup label)], notes)
CHARTS = {
    'copy-time': (
        'Copy time (s), lower is better', '',
        [(108.8, 174.4, '50 GB: pgdelta 1.60\u00d7 faster', '108.8 s', '174.4 s'),
         (478.7, 942.4, '500 GB: pgdelta 1.97\u00d7 faster', '478.7 s', '942.4 s')],
        [SETUP,
         'pgdelta refreshes the old copy in place (page mask m1); pg_basebackup copies everything (-X stream, '
         'fast checkpoint).',
         'Every copy recovered, started, and passed the TPC-C consistency checks and pg_amcheck.']),
    'data-sent': (
        'Data files sent, WAL excluded (%)', '%',
        [(62.7, 100, '50 GB: pgdelta sent 37% less', '63% (40.9 GB)', '100%'),
         (28.3, 100, '500 GB: pgdelta sent 72% less', '28% (144.3 GB)', '100%')],
        [SETUP,
         'pgdelta: bytes sent over the bytes of data files it read (40.9 of 65.1 GB; 144.3 of 509.1 GB). '
         'pg_basebackup sends every data file.',
         "WAL is left out of both; each streams it separately. 50% and 23.5% of pages had changed when pgdelta's "
         'copy started.']),
}


def nice_step(top, ticks=5):
    raw = top / ticks
    mag = 10 ** len(str(int(raw))) / 10 if raw >= 1 else 1
    for m in (1, 2, 2.5, 5, 10):
        if raw <= m * mag:
            return m * mag
    return 10 * mag


def fmt(v):
    return f'{v:,.0f}' if v >= 100 or v == int(v) else f'{v:,.1f}'


def bar(x, y, w, h, color):
    r = min(4, h / 2)  # rounded at the data end, square on the baseline
    return (f'<path d="M{x:.1f},{y + h:.1f} V{y + r:.1f} Q{x:.1f},{y:.1f} {x + r:.1f},{y:.1f} H{x + w - r:.1f} '
            f'Q{x + w:.1f},{y:.1f} {x + w:.1f},{y + r:.1f} V{y + h:.1f} Z" fill="{color}"/>')


def chart(name, theme):
    ylabel, suffix, panels, notes = CHARTS[name]
    c = THEMES[theme]
    W, H, top, base = 960, 490, 92, 372
    pw, gap, left0 = 380, 100, 78
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" height="{H}" role="img" '
           f'aria-label="{panels[0][3]}; {panels[1][3]}" font-family="Arial, Helvetica, sans-serif">',
           f'<rect width="{W}" height="{H}" fill="{c["bg"]}"/>']
    out.append(f'<text transform="translate(22,{(top + base) / 2}) rotate(-90)" text-anchor="middle" font-size="14" '
               f'fill="{c["ink2"]}">{ylabel}</text>')
    for i, (pgd, pgb, headline, pgd_label, pgb_label) in enumerate(panels):
        x0 = left0 + i * (pw + gap)
        step = nice_step(max(pgd, pgb) * 1.18)
        ymax = step * -(-max(pgd, pgb) * 1.18 // step)
        sy = lambda v: base - (base - top) * v / ymax
        out.append(f'<text x="{x0}" y="40" font-size="21" font-weight="700" fill="{c["ink"]}">{headline}</text>')
        if suffix == '%':  # a share: no ticks past 100%
            ymax = 115
        v = 0.0
        while v <= min(ymax, 100 if suffix == '%' else ymax) + 1e-9:
            y = sy(v)
            if v:
                out.append(f'<line x1="{x0}" x2="{x0 + pw}" y1="{y:.1f}" y2="{y:.1f}" stroke="{c["grid"]}" '
                           f'stroke-width="1"/>')
            out.append(f'<text x="{x0 - 10}" y="{y + 5:.1f}" text-anchor="end" font-size="13" '
                       f'fill="{c["ink2"]}">{fmt(v)}{suffix}</text>')
            v += step
        bw = pw / 2 * 0.62
        for j, (label, val, color, text) in enumerate((('pgdelta', pgd, c['pgd'], pgd_label),
                                                         ('pg_basebackup', pgb, c['pgb'], pgb_label))):
            cx = x0 + pw * (0.25 + 0.5 * j)
            out.append(bar(cx - bw / 2, sy(val), bw, base - sy(val), color))
            out.append(f'<text x="{cx:.1f}" y="{sy(val) - 9:.1f}" text-anchor="middle" font-size="17" '
                       f'fill="{c["ink"]}">{text}</text>')
            out.append(f'<text x="{cx:.1f}" y="{base + 26}" text-anchor="middle" font-size="17" '
                       f'fill="{c["ink"]}">{label}</text>')
        out.append(f'<line x1="{x0}" x2="{x0 + pw}" y1="{base}" y2="{base}" stroke="{c["ink2"]}" stroke-width="1.2"/>')
    for k, line in enumerate(notes):
        out.append(f'<text x="22" y="{H - 62 + 19 * k}" font-size="12.5" fill="{c["ink2"]}">{line}</text>')
    out.append('</svg>')
    return '\n'.join(out) + '\n'


if __name__ == '__main__':
    for name in CHARTS:
        for theme in THEMES:
            path = HERE / (f'{name}.svg' if theme == 'light' else f'{name}-dark.svg')
            path.write_text(chart(name, theme))
            print('wrote', path.relative_to(HERE.parent.parent))
