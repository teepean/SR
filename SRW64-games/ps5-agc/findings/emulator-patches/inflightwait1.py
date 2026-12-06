#!/usr/bin/env python3
"""inflightwait1.py <kyty tree root>: KYTY_EXEC_FAST_INFLIGHT=1 - the execution thread's own reads (ReadMemoryOnGpuThread)
wait for an in-flight readback-queue copy of their pages by its published flag only (sr64-9f, 2026-12-06).

Before: such a read waited m_scheduler.Wait(inflight) + WaitPriorityOperations(inflight), inflight = the tick the copy
was ordered at = CurrentTick() when a game thread STARTED the copy: a submit of the open command buffer and a wait for all
lane-0 GPU work recorded before it, although the copy itself waits only for its writers (StartReadbackQueueRead refuses
unsubmitted writers). Heavy scene: [kyty-exec-reads2] "waited for an in-flight readback first" ~149 reads, 276 ms / 10 s;
"nothing copied" 122 reads, 232 ms / 10 s (~1.05 ms/frame of execute).

After (switch on, reads only - writes keep the old wait): when every overlapping in-flight entry carries a published flag
(readback-queue copies; in-stream copies have none -> old wait), wait for those flags. They are a subset of what the old
wait waited for (its priority operations block on the same flags), so no new dependency; nothing is erased, the copies'
owners release their own pages, as on game threads with KYTY_FAST_INFLIGHT_WAITS=1. CollectDownloadCopies subtracted the
copied ranges when the copy started, so the read's own DownloadBufferMemory still downloads only newer GPU writes.
Counters: 10 s line [kyty-exec-inflight] fast waits / ms, old waits / ms, not publishable. Idempotent; anchors asserted."""
import sys

root = sys.argv[1].rstrip('/')
B = root + '/core/kyty/graphics/host_gpu/renderer/cache/bufferCache.cpp'
MARK = 'inflightwait1.py'


def rep(s, old, new, count=1):
    assert s.count(old) == count, (old[:90], s.count(old))
    return s.replace(old, new)


s = open(B).read()
if MARK in s:
    print('inflightwait1: already applied')
    sys.exit(0)

# globals + switch, before the exectight read notes (namespace scope, seen by the 10 s print and ReadMemoryOnGpuThread)
anchor = '// sr64-9f exectight.py: the execution thread\'s own readbacks (BufferCache::ReadMemoryOnGpuThread) by what the GPU had\n'
s = rep(s, anchor, '''// sr64-9f inflightwait1.py: KYTY_EXEC_FAST_INFLIGHT=1 - the execution thread's own reads wait for in-flight
// readback-queue copies of their pages by the copies' published flags only
struct ExecInflightStats {
	std::atomic<uint64_t> fast {0}, fast_ns {0}, old {0}, old_ns {0}, unpublishable {0};
};
ExecInflightStats g_exec_inflight;
bool ExecFastInflight() {
	static const bool on = [] {
		const char* value = std::getenv("KYTY_EXEC_FAST_INFLIGHT");
		return value != nullptr && value[0] == '1';
	}();
	return on;
}

''' + anchor)

# the wait in ReadMemoryOnGpuThread
old = '''		if (const auto inflight = InFlightReadbackTick(pages_begin, pages_end); inflight != 0) {
			const auto inflight_start = ExecReadNowNs();   // sr64-9f exectight2.py
			m_scheduler.Wait(inflight);
			m_scheduler.WaitPriorityOperations(inflight);
			std::erase_if(m_inflight_readbacks, [inflight](const InFlightReadback& readback) {
				return readback.tick <= inflight;
			});
			read_note.inflight_ns = std::max<int64_t>(ExecReadNowNs() - inflight_start, 1);
		}
'''
new = '''		if (const auto inflight = InFlightReadbackTick(pages_begin, pages_end); inflight != 0) {
			const auto inflight_start = ExecReadNowNs();   // sr64-9f exectight2.py
			// sr64-9f inflightwait1.py (KYTY_EXEC_FAST_INFLIGHT=1): readback-queue copies' bytes are in the backing once
			// published; their owners release their pages
			std::vector<std::shared_ptr<std::atomic<bool>>> inflight_flags;
			if (ExecFastInflight() && !is_write && InFlightReadbacksPublishable(pages_begin, pages_end, inflight_flags)) {
				for (const auto& flag: inflight_flags) {
					flag->wait(false, std::memory_order_acquire);
				}
				g_exec_inflight.fast.fetch_add(1, std::memory_order_relaxed);
				g_exec_inflight.fast_ns.fetch_add(static_cast<uint64_t>(ExecReadNowNs() - inflight_start), std::memory_order_relaxed);
			} else {
				if (ExecFastInflight() && !is_write) g_exec_inflight.unpublishable.fetch_add(1, std::memory_order_relaxed);
				m_scheduler.Wait(inflight);
				m_scheduler.WaitPriorityOperations(inflight);
				std::erase_if(m_inflight_readbacks, [inflight](const InFlightReadback& readback) {
					return readback.tick <= inflight;
				});
				g_exec_inflight.old.fetch_add(1, std::memory_order_relaxed);
				g_exec_inflight.old_ns.fetch_add(static_cast<uint64_t>(ExecReadNowNs() - inflight_start), std::memory_order_relaxed);
			}
			read_note.inflight_ns = std::max<int64_t>(ExecReadNowNs() - inflight_start, 1);
		}
'''
s = rep(s, old, new)

# 10 s line after [kyty-exec-reads2]
old = '''		             writers.size(), list.c_str());
	}
}
'''
s = rep(s, old, '''		             writers.size(), list.c_str());
	}
	{   // sr64-9f inflightwait1.py
		auto&      e   = g_exec_inflight;
		const auto cnt = [](std::atomic<uint64_t>& v) { return static_cast<unsigned long long>(v.exchange(0, std::memory_order_relaxed)); };
		const auto mss = [](std::atomic<uint64_t>& v) { return static_cast<double>(v.exchange(0, std::memory_order_relaxed)) / 1e6; };
		const auto fc = cnt(e.fast), oc = cnt(e.old), un = cnt(e.unpublishable);
		const auto fm = mss(e.fast_ns), om = mss(e.old_ns);
		std::fprintf(stderr,
		             "[kyty-exec-inflight] last 10 s, mode %d: execution-thread reads behind in-flight copies: published-flag waits "
		             "%llu %.0f ms, tick waits %llu %.0f ms (not publishable %llu)\\n",
		             ExecFastInflight() ? 1 : 0, fc, fm, oc, om, un);
	}
}
''')
open(B, 'w').write(s)
print('inflightwait1: KYTY_EXEC_FAST_INFLIGHT=1 + [kyty-exec-inflight] line')
