#!/usr/bin/env python3
# join an nsys SQLite export (DWARF samples) with a KYTY_EXEC_TIMELINE file of the same run: the execute thread's samples
# that fall inside the selected operations (by queue / kind / hash / minimum duration), aggregated by frame name
# (inclusive) -- what the long operations do. Times: the timeline is CLOCK_MONOTONIC; nsys sample times are mapped with
# TARGET_INFO_SESSION_START_TIME's monotonic session start.
# usage: tljoin.py <sqlite> <timeline> <queue|*> <kind|*> <hash|*> <min us> [thread, default kytyGpuExecute] [top N]
import bisect, collections, sqlite3, sys
db, tl, fq, fk, fh, min_us = sys.argv[1:7]
tname = sys.argv[7] if len(sys.argv) > 7 else 'kytyGpuExecute'
top = int(sys.argv[8]) if len(sys.argv) > 8 else 40
c = sqlite3.connect(db)
row = c.execute('select * from TARGET_INFO_SESSION_START_TIME').fetchone()
mono0 = next(v for v in row if isinstance(v, int) and 10**12 < v < 10**17)
ops = []
for line in open(tl):
    if line[0] == '#': continue
    p = line.split()
    s, e, q, k, h = int(p[0]), int(p[1]), p[3], p[4], p[5]
    if (fq != '*' and q != fq) or (fk != '*' and k != fk) or (fh != '*' and h != fh) or e - s < int(min_us) * 1000: continue
    ops.append((s - mono0, e - mono0))
ops.sort()
starts = [a for a, b in ops]
strs = dict(c.execute('select id, value from StringIds'))
tn = {g: strs.get(n, '?') for n, g in c.execute('select nameId, globalTid from ThreadNames')}
cnt = collections.Counter(g for (g,) in c.execute('select globalTid from COMPOSITE_EVENTS'))
th = max((g for g, n in tn.items() if n == tname), key=lambda g: cnt[g])
inside = {}
first = last = None
for sid, t in c.execute(f'select id, start from COMPOSITE_EVENTS where globalTid = {th}'):
    first = t if first is None else min(first, t); last = t if last is None else max(last, t)
    i = bisect.bisect_right(starts, t) - 1
    if i >= 0 and t < ops[i][1]:
        inside[sid] = i
covered = [o for o in ops if first is not None and o[0] >= first and o[1] <= last]
op_ns = sum(b - a for a, b in covered)
per = collections.defaultdict(set)
for sid, sym, depth in c.execute('select id, symbol, stackDepth from SAMPLING_CALLCHAINS'):
    if sid in inside:
        per[sid].add(strs.get(sym, '?').split('(')[0][-110:])
hits = collections.Counter()
for names in per.values():
    hits.update(names)
n = len(inside)
print(f'{len(ops)} selected operations, {len(covered)} inside the sampled window ({op_ns / 1e6:.1f} ms), {n} samples in them '
      f'(sample interval {(last - first) / max(cnt[th], 1) / 1e3:.0f} us)')
seen = set()
for name, k in hits.most_common(top):
    print(f'  {100.0 * k / max(n, 1):5.1f} %  {name}')
