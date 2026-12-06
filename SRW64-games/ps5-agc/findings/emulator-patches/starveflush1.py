#!/usr/bin/env python3
"""starveflush1.py <kyty tree root>: KYTY_STARVE_FLUSH=1|2 - while the execute thread waits for its next operation, it
submits the open command buffer as soon as the GPU has finished all submitted work (sr64-9f, 2026-12-06).

Why (nsys nsH3, heavy scene, gapend2.py / gapwho.py): the GPU idles 9.7 ms a frame in ~52 gaps; 9.57 ms of them end
<= 200 us after a submit. In 1.57 ms/f of gaps >= 10 operations were recorded but not submitted while the record thread
sat idle, and the execute thread's top item in those gaps is SpscQueue::Pop: it waits for the resolve thread with
recorded work in its open command buffer. The idle-submit check (KYTY_IDLE_SUBMIT, CommitWriteTicks) runs only at the
end of each operation; when the GPU drains AFTER that check, nothing submits until the next operation has arrived and
finished. Callback operations skip the check entirely.

This patch: in GuestGpu::ExecutionThread, when TryPop finds no operation and the mode is on, the thread spins (as Pop
already does) for up to 2 ms, running urgent commands, and every 10 us checks: open command buffer has recorded work,
no flush in flight at the record thread (SubmittedTick + TickStep == CurrentTick), the GPU finished the last submitted
tick -> scheduler.Flush(), the same call and the same point (between operations) as the existing idle submit. Mode 1
skips it while a render pass is open (a submit there splits the pass, ~40 us on NVIDIA), mode 2 does not.
CommandScheduler::HasRecordedWork() reads the lane's `recorded` flag without the side effect of Current().
10 s line [kyty-starve-flush]: starved waits, flushes (inside a pass), mean wait before a flush, skipped for an open pass.
Idempotent; anchors asserted."""
import sys

root = sys.argv[1].rstrip('/')
H = root + '/core/kyty/graphics/host_gpu/renderer/commandScheduler.h'
G = root + '/core/kyty/graphics/guest_gpu/graphicsRun.cpp'
MARK = 'starveflush1.py'


def rep(s, old, new, count=1):
    assert s.count(old) == count, (old[:90], s.count(old))
    return s.replace(old, new)


s = open(H).read()
if MARK not in s:
    old = '''	[[nodiscard]] uint64_t SubmittedTick(uint32_t lane) const noexcept {
		return m_lanes[lane]->submitted_tick.load(std::memory_order_acquire);
	}
'''
    s = rep(s, old, old + '''	// sr64-9f starveflush1.py: commands were recorded into the current lane's open command buffer since it began (unlike
	// Current(), this does not mark it recorded)
	[[nodiscard]] bool HasRecordedWork() const noexcept {
		return m_lanes[CurrentLane()]->recorded.load(std::memory_order_relaxed);
	}
''')
    open(H, 'w').write(s)

s = open(G).read()
if MARK not in s:
    old = 'void GuestGpu::ExecutionThread() {\n'
    s = rep(s, old, '''// sr64-9f starveflush1.py: KYTY_STARVE_FLUSH=1 (outside render passes) / 2 (also inside): while the execute thread waits
// for its next operation, it submits the open command buffer as soon as the GPU has finished all submitted work
namespace {
int StarveFlushMode() {
	static const int mode = [] {
		const char* value = std::getenv("KYTY_STARVE_FLUSH");
		return value != nullptr ? std::atoi(value) : 0;
	}();
	return mode;
}
struct StarveFlushStats {
	std::atomic<uint64_t> waits {0}, flushes {0}, in_pass {0}, wait_ns {0}, skipped_pass {0}, starved_ns {0};
	std::atomic<int64_t>  last {0};
};
StarveFlushStats g_starve_flush;
void StarveFlushPrint() {
	auto&         st   = g_starve_flush;
	const int64_t now  = static_cast<int64_t>(Common::SteadyNs());
	auto          last = st.last.load(std::memory_order_relaxed);
	if (last == 0) {
		st.last.compare_exchange_strong(last, now);
		return;
	}
	if (now - last < 10'000'000'000ll || !st.last.compare_exchange_strong(last, now)) return;
	const auto waits = st.waits.exchange(0), flushes = st.flushes.exchange(0), in_pass = st.in_pass.exchange(0);
	const auto wait_ns = st.wait_ns.exchange(0), skipped = st.skipped_pass.exchange(0), starved = st.starved_ns.exchange(0);
	std::fprintf(stderr,
	             "[kyty-starve-flush] last 10 s, mode %d: starved waits %llu (%.0f ms), flushes %llu (inside a render pass %llu), "
	             "mean wait before a flush %.0f us; not flushed for an open render pass %llu\\n",
	             StarveFlushMode(), static_cast<unsigned long long>(waits), static_cast<double>(starved) / 1e6,
	             static_cast<unsigned long long>(flushes), static_cast<unsigned long long>(in_pass),
	             flushes != 0 ? static_cast<double>(wait_ns) / 1e3 / static_cast<double>(flushes) : 0.0,
	             static_cast<unsigned long long>(skipped));
}
}   // namespace

''' + old)
    old = '''		if (!operation) {
			m_executed.Notify();
			unnotified = 0;
			const auto since = PipeStatsOn() ? Common::SteadyNs() : 0;
'''
    s = rep(s, old, '''		if (!operation && StarveFlushMode() != 0) {   // sr64-9f starveflush1.py
			m_executed.Notify();
			unnotified = 0;
			auto&         scheduler  = m_renderer.GetCommandScheduler();
			auto&         st         = g_starve_flush;
			const int64_t wait_begin = static_cast<int64_t>(Common::SteadyNs());
			int64_t       next_check = 0;
			bool          decided    = false;
			st.waits.fetch_add(1, std::memory_order_relaxed);
			while (!operation && !operations.IsStopped()) {
				if (m_urgent_pending.load(std::memory_order_relaxed) != 0) {
					RunUrgentCommands();
				}
				operation = operations.TryPop();
				if (operation) break;
				const int64_t now = static_cast<int64_t>(Common::SteadyNs());
				if (!decided && now >= next_check) {
					next_check = now + 10'000;
					if (!scheduler.HasRecordedWork()) {
						decided = true;   // nothing recorded: nothing to submit (only this thread records)
					} else if (scheduler.SubmittedTick() + TickStep == scheduler.CurrentTick()) {
						// no flush in flight at the record thread; did the GPU finish the last submitted tick?
						auto&      master    = scheduler.GetMasterSemaphore();
						const auto submitted = scheduler.SubmittedTick();
						if (!master.IsFree(submitted)) master.Refresh();
						if (master.IsFree(submitted)) {
							const bool in_pass = scheduler.Current().IsRendering();
							if (in_pass && StarveFlushMode() == 1) {
								st.skipped_pass.fetch_add(1, std::memory_order_relaxed);
							} else {
								scheduler.Flush();
								st.flushes.fetch_add(1, std::memory_order_relaxed);
								if (in_pass) st.in_pass.fetch_add(1, std::memory_order_relaxed);
								st.wait_ns.fetch_add(static_cast<uint64_t>(now - wait_begin), std::memory_order_relaxed);
							}
							decided = true;
						}
					}
				}
				if (now - wait_begin > 2'000'000) break;   // then the blocking Pop below, as before
				__builtin_ia32_pause();
			}
			st.starved_ns.fetch_add(static_cast<uint64_t>(static_cast<int64_t>(Common::SteadyNs()) - wait_begin),
			                        std::memory_order_relaxed);
			StarveFlushPrint();
		}
''' + old)
    open(G, 'w').write(s)
print('starveflush1: KYTY_STARVE_FLUSH=1|2 and [kyty-starve-flush]')
