#!/usr/bin/env python3
"""starveflush3.py <kyty tree root>: KYTY_STARVE_FLUSH=3 / 4 - eager starvation flush (sr64-9f, 2026-12-06).
Needs starveflush1 + starveflush2.

stg (b4, S stack, mode 1): +0.4 fps; starved waits 4,843 / 10 s (~6 ms/f starved), flushes 146, mean wait before a
flush 177 us (the GPU still ran the tail of submitted work), 877 not flushed for an open render pass. Modes 1 / 2 wait
until the GPU has finished the last submitted tick; when the next operation arrives first, nothing is submitted and the
GPU may drain during that operation (the end-of-operation idle check then comes late again).

Mode 3: at the first check of a starved wait, with recorded work and no flush in flight, flush AT ONCE when no render
pass is open (no split; the work queues behind the GPU's tail, so no gap at the tail's end); inside an open pass behave
as mode 2 (wait until the GPU is idle, then flush = one pass split). Mode 4: flush at once also inside a pass (a split
every starved wait with recorded work). Counter split: "eager" flushes (GPU still busy) vs "idle" flushes.
Idempotent; anchors asserted."""
import sys

root = sys.argv[1].rstrip('/')
G = root + '/core/kyty/graphics/guest_gpu/graphicsRun.cpp'
MARK = 'starveflush3.py'

s = open(G).read()
assert 'starveflush2.py' in s, 'apply starveflush1.py and starveflush2.py first'
if MARK not in s:
    def rep(old, new):
        global s
        assert s.count(old) == 1, (old[:80], s.count(old))
        s = s.replace(old, new)

    # counters: eager flushes
    rep('''	std::atomic<uint64_t> waits {0}, flushes {0}, in_pass {0}, wait_ns {0}, skipped_pass {0}, starved_ns {0};
''', '''	std::atomic<uint64_t> waits {0}, flushes {0}, in_pass {0}, wait_ns {0}, skipped_pass {0}, starved_ns {0};
	std::atomic<uint64_t> eager {0};   // sr64-9f starveflush3.py: flushed while the GPU was still busy
''')
    rep('''	const auto wait_ns = st.wait_ns.exchange(0), skipped = st.skipped_pass.exchange(0), starved = st.starved_ns.exchange(0);
''', '''	const auto wait_ns = st.wait_ns.exchange(0), skipped = st.skipped_pass.exchange(0), starved = st.starved_ns.exchange(0);
	const auto eager = st.eager.exchange(0);   // sr64-9f starveflush3.py
''')
    rep('''	             "mean wait before a flush %.0f us; not flushed for an open render pass %llu\\n",
''', '''	             "mean wait before a flush %.0f us; not flushed for an open render pass %llu; eager (GPU still busy) %llu\\n",
''')
    rep('''	             static_cast<unsigned long long>(skipped));
}
''', '''	             static_cast<unsigned long long>(skipped), static_cast<unsigned long long>(eager));
}
''')
    # the decision: eager flush in modes 3 / 4 before the GPU-idle test
    rep('''						auto&      master    = scheduler.GetMasterSemaphore();
						const auto submitted = scheduler.SubmittedTick();
						if (!master.IsFree(submitted)) master.Refresh();
						if (master.IsFree(submitted)) {
''', '''						auto&      master    = scheduler.GetMasterSemaphore();
						const auto submitted = scheduler.SubmittedTick();
						if (!master.IsFree(submitted)) master.Refresh();
						const int  sf_mode   = StarveFlushMode();   // sr64-9f starveflush3.py: eager modes 3 / 4
						const bool gpu_idle  = master.IsFree(submitted);
						if (!gpu_idle && sf_mode >= 3) {
							const bool in_pass_now = scheduler.Current().IsRendering();
							if (sf_mode == 4 || !in_pass_now) {
								scheduler.Flush();
								st.flushes.fetch_add(1, std::memory_order_relaxed);
								st.eager.fetch_add(1, std::memory_order_relaxed);
								if (in_pass_now) st.in_pass.fetch_add(1, std::memory_order_relaxed);
								st.wait_ns.fetch_add(static_cast<uint64_t>(now - wait_begin), std::memory_order_relaxed);
								decided = true;
							}
						}
						if (!decided && gpu_idle) {
''')
    # mode 3 inside a pass behaves as mode 2 (split when idle): the mode-1 skip applies to mode 1 only (unchanged test)
    open(G, 'w').write(s)
print('starveflush3: KYTY_STARVE_FLUSH=3 (eager outside passes, idle split inside) / 4 (eager everywhere)')
