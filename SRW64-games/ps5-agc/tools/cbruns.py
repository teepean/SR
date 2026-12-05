#! /usr/bin/env python3
# cbruns.py <nsys parquet dir> [standing_from:standing_to walking_from:walking_to (seconds from the first present)]
#
# Runs of operations between barriers per command buffer, joined with the GPU time of each command buffer.
# Input: a timeline capture of the emulator with Vulkan API calls and GPU workloads (Nsight Systems; export the
# report to parquet: VULKAN_API.parquet, VULKAN_WORKLOAD.parquet, StringIds.parquet). The API table of such a capture
# holds the pipeline binds and barrier calls but no draw / dispatch / copy rows, so a bind stands for an operation
# and copies are not seen.
# Output per phase: operations, barrier-free runs, lone operations (a run of one), GPU time per frame; command buffers
# by kind (mostly lone operations / mixed / mostly long runs) with their GPU time per operation; a least-squares fit
# of the GPU time of a command buffer on its lone operations and its operations in longer runs; what stands in front
# of a lone operation (1 = vkCmdPipelineBarrier, 2 = vkCmdPipelineBarrier2, [ ] = command buffer boundary).
# The recording thread is the thread with most vkQueueSubmit calls; the main queue is workload context 1.
import bisect, collections, re, sys
import numpy as np
import polars as pl

d = sys.argv[1]
phases = [('first third', None), ('last half', None)]
if len(sys.argv) > 3:
    phases = [('phase 1', tuple(float(x) for x in sys.argv[2].split(':'))),
              ('phase 2', tuple(float(x) for x in sys.argv[3].split(':')))]
api = pl.read_parquet(d + '/VULKAN_API.parquet')
strings = pl.read_parquet(d + '/StringIds.parquet')
wl = pl.read_parquet(d + '/VULKAN_WORKLOAD.parquet')
names = dict(zip(strings['id'].to_list(), strings['value'].to_list()))
api = api.with_columns(pl.col('nameId').cast(pl.Int32).replace_strict(names, default='?').alias('name'))
rec = api.filter(pl.col('name') == 'vkQueueSubmit').group_by('globalTid').len().sort('len', descending=True)['globalTid'][0]
a = api.filter(pl.col('globalTid') == rec).sort('start').select(['start', 'name', 'correlationId'])
main = wl.filter(pl.col('contextId') == 1).sort('start')
by_submit = collections.defaultdict(list)
for st, en, c in zip(main['start'].to_list(), main['end'].to_list(), main['correlationId'].to_list()):
    by_submit[c].append((st, en))
presents = api.filter(pl.col('name') == 'vkQueuePresentKHR').sort('start')['start'].to_list()
CODE = {'vkCmdBindPipeline': 'B', 'vkCmdPipelineBarrier': '1', 'vkCmdPipelineBarrier2': '2'}
buffers, cur, done, stream = [], None, [], []
for st, name, corr in zip(a['start'].to_list(), a['name'].to_list(), a['correlationId'].to_list()):
    if name == 'vkBeginCommandBuffer':
        cur = []
        stream.append('[')
    elif name == 'vkEndCommandBuffer':
        if cur is not None:
            done.append(cur)
        cur = None
        stream.append(']')
    elif name == 'vkQueueSubmit':
        w = by_submit.get(corr, [])
        for k, ev in enumerate(done):
            if k < len(w):
                buffers.append((st, ''.join(ev), (w[k][1] - w[k][0]) / 1e3))
        done = []
    elif name in CODE:
        if cur is not None:
            cur.append(CODE[name])
        stream.append(CODE[name])
t0 = presents[0]
T = [(p - t0) / 1e9 for p in presents]
if phases[0][1] is None:
    phases = [('first third', (1.0, T[-1] / 3)), ('last half', (T[-1] / 2, T[-1] - 1.0))]
rows = []
for submit, ev, gpu_us in buffers:
    runs = [len(r) for r in re.findall(r'B+', ev)]
    rows.append(((submit - t0) / 1e9, sum(runs), len(runs), sum(1 for r in runs if r == 1), sum(r for r in runs if 2 <= r <= 7),
                 sum(r for r in runs if 8 <= r <= 31), sum(r for r in runs if r >= 32), len(ev) - sum(runs), gpu_us))
A = np.array(rows)
print('recording thread %d, %d command buffers with GPU time, %d presents in %.1f s' % (rec, len(A), len(presents), T[-1]))
for label, (lo, hi) in phases:
    n = sum(1 for t in T if lo <= t < hi)
    X = A[(A[:, 0] >= lo) & (A[:, 0] < hi)]
    ops, runs, lone, r27, r831, r32, nb, gpu = (X[:, k] for k in range(1, 9))
    print('\n%s (%.1f-%.1f s): %d frames, %.1f fps' % (label, lo, hi, n, n / (hi - lo)))
    print('  per frame: command buffers %.0f, operations %.0f, runs %.0f, lone operations %.0f, in runs of 2-7 / 8-31 / 32+ '
          '%.0f / %.0f / %.0f, barrier calls %.0f, GPU time %.1f ms' % (len(X) / n, ops.sum() / n, runs.sum() / n, lone.sum() / n,
                                                                      r27.sum() / n, r831.sum() / n, r32.sum() / n, nb.sum() / n,
                                                                      gpu.sum() / n / 1e3))
    kind = np.where(ops == 0, 0, np.where(lone >= 0.8 * runs, 1, np.where(r32 >= 0.8 * ops, 3, 2)))
    for k, name in ((1, 'mostly lone operations (>= 80 % of runs)'), (2, 'mixed'), (3, 'mostly long runs (>= 80 % of ops in 32+)')):
        m = kind == k
        if m.sum():
            print('  %-42s buffers/frame %5.1f  ops/frame %6.0f  GPU ms/frame %5.2f  us per operation %5.1f' % (
                name, m.sum() / n, ops[m].sum() / n, gpu[m].sum() / n / 1e3, gpu[m].sum() / max(ops[m].sum(), 1)))
    try:
        from scipy.optimize import nnls
        M = np.stack([lone, r27, r831, r32, np.ones(len(X))], axis=1)
        c, _ = nnls(M, gpu)
        print('  fit: GPU us of a command buffer = %.1f x lone + %.1f x ops(2-7) + %.2f x ops(8-31) + %.2f x ops(32+) + %.0f' % tuple(c))
    except ImportError:
        pass
tok = re.findall(r'[12\[\]]+|B', ''.join(stream))
front = collections.Counter()
for i, t in enumerate(tok):
    if t != 'B':
        continue
    prev = tok[i - 1] if i else ''
    nxt = tok[i + 1] if i + 1 < len(tok) else ''
    if prev != 'B' and nxt != 'B':
        front[prev] += 1
frames = len(presents)
print('\nin front of a lone operation, per frame (whole capture, %.0f lone per frame):' % (sum(front.values()) / frames))
print('  ' + ', '.join('%s %.1f' % (p or '-', c / frames) for p, c in front.most_common(12)))
