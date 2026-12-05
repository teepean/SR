#!/usr/bin/env python3
# sr64-9f rbfast.py (2026-12-05; written against an AnyKyty fork of 2026-11 that also carries my counter patches)
#
# Measured: the execution thread's own readbacks of data the GPU had finished take 0.07 ms from vkQueueSubmit to the
# fence when little else is going on, 0.44-0.74 ms while walking (~8 per frame = 4-6 ms per frame of stall).
# dispbench/rbbench.c shows the transfer-only queue itself is not the reason: a copy there takes ~10 us under ANY
# main-queue load. So the copy waits inside its own queue: every readback copy (the game threads' too) goes to queue
# 0 of the transfer family, one FIFO, and a game-thread copy whose data is submitted but not finished waits there for
# its timeline value - with every later copy behind it (StartReadbackQueueRead takes any read whose writes are
# submitted). The family has 2 queues on this GPU.
#
# KYTY_READBACK_FAST=1: the execution thread's own reads (BufferCache::DownloadOnReadbackQueue) use the family's
#   second queue. They are one at a time (the thread spins on the fence), so they only ever wait for their own data.
# KYTY_READBACK_FAST=2: also game-thread queue reads whose needed values are all reached at submit time go to the
#   second queue (they cannot block it); the ones that have to wait stay on queue 0.
# Unset / 0, or a transfer family with one queue: unchanged. No read gets other bytes: each copy still waits its own
# needed timeline values; only which FIFO it stands in changes.
# Counters: [kyty-readback-fast] every 10 s.
# Usage: rbfast.py <tree root containing core/>   (after exectight.py .. exectight4.py)
import sys
root = sys.argv[1] + '/core/kyty/graphics/'
VW = root + 'presentation/window/vulkanWindow.cpp'
GH = root + 'host_gpu/graphicContext.h'
BC = root + 'host_gpu/renderer/cache/bufferCache.cpp'


def rep(path, old, new, count=1):
    s = open(path).read()
    if s.count(new) == count:
        return
    assert s.count(old) == count, (path, old[:80], s.count(old))
    open(path, 'w').write(s.replace(old, new))


rep(GH, """	vk::Queue                          readback_queue  = nullptr;
""", """	vk::Queue                          readback_queue  = nullptr;
	vk::Queue                          readback_queue_fast  = nullptr;   // sr64-9f rbfast.py: second queue of that family
	uint32_t                           readback_queue_count = 0;
""")

rep(VW, """			graphics.readback_family = family;
			queue_create_infos[queue_create_count++] = {
			    .queueFamilyIndex = family, .queueCount = 1, .pQueuePriorities = &queue_priority};
			break;
""", """			graphics.readback_family = family;
			// sr64-9f rbfast.py: both queues of the transfer family when it has two (KYTY_READBACK_FAST)
			static const float readback_priorities[2] {1.0f, 1.0f};
			graphics.readback_queue_count = families[family].queueCount >= 2 ? 2u : 1u;
			queue_create_infos[queue_create_count++] = {.queueFamilyIndex = family,
			                                            .queueCount       = graphics.readback_queue_count,
			                                            .pQueuePriorities = readback_priorities};
			break;
""")

rep(VW, """		graphic_ctx.device.getQueue(graphic_ctx.readback_family, 0, &graphic_ctx.readback_queue);
""", """		graphic_ctx.device.getQueue(graphic_ctx.readback_family, 0, &graphic_ctx.readback_queue);
		if (graphic_ctx.readback_queue_count >= 2) {   // sr64-9f rbfast.py
			graphic_ctx.device.getQueue(graphic_ctx.readback_family, 1, &graphic_ctx.readback_queue_fast);
		}
""")

rep(BC, """struct ExecReadStats4 {   // sr64-9f exectight4.py
""", """// sr64-9f rbfast.py
int ReadbackFast() {
	static const int mode = [] {
		const char* value = std::getenv("KYTY_READBACK_FAST");
		return value != nullptr ? std::atoi(value) : 0;
	}();
	return mode;
}
std::array<std::atomic<uint64_t>, 4> g_rb_fast {};   // 0 own reads fast, 1 own reads on queue 0, 2 game reads fast, 3 game reads on queue 0
struct ExecReadStats4 {   // sr64-9f exectight4.py
""")

rep(BC, """		             mss(s4.spin_ns), mss(s4.priority_ns), cnt(s4.priority_waits), mss(s4.priority_max_ns));
	}
""", """		             mss(s4.spin_ns), mss(s4.priority_ns), cnt(s4.priority_waits), mss(s4.priority_max_ns));
		std::fprintf(stderr,   // sr64-9f rbfast.py
		             "[kyty-readback-fast] last 10 s, mode %d: own reads on the second queue %llu, on queue 0 %llu; game-thread "
		             "queue reads on the second queue %llu, on queue 0 %llu\\n",
		             ReadbackFast(), cnt(g_rb_fast[0]), cnt(g_rb_fast[1]), cnt(g_rb_fast[2]), cnt(g_rb_fast[3]));
	}
""")

# game-thread queue reads
rep(BC, """	if (m_graphics.readback_queue.submit(1, &submit, queue.fence) != vk::Result::eSuccess) {
		EXIT("BufferCache: readback queue submission failed\\n");
	}
	read.slot           = slot;
""", """	// sr64-9f rbfast.py: KYTY_READBACK_FAST=2 - a read that has nothing left to wait for does not stand behind waiting ones
	bool game_fast = ReadbackFast() == 2 && m_graphics.readback_queue_fast;
	if (game_fast) {
		auto& master = m_scheduler.GetMasterSemaphore();
		for (uint32_t lane = 0; lane < MaxLanes && lane < m_scheduler.LaneCount(); lane++) {
			if (needed.ticks[lane] == 0) continue;
			master.Refresh(lane);
			game_fast &= needed.ticks[lane] <= master.KnownGpuTick(lane);
		}
	}
	g_rb_fast[game_fast ? 2 : 3].fetch_add(1, std::memory_order_relaxed);
	if ((game_fast ? m_graphics.readback_queue_fast : m_graphics.readback_queue).submit(1, &submit, queue.fence) != vk::Result::eSuccess) {
		EXIT("BufferCache: readback queue submission failed\\n");
	}
	read.slot           = slot;
""")

# the execution thread's own reads
rep(BC, """	if (m_graphics.readback_queue.submit(1, &submit, m_readback.fence) != vk::Result::eSuccess) {
		EXIT("BufferCache: readback queue submission failed\\n");
	}
	for (;;) {
		const auto status = device.getFenceStatus(m_readback.fence);
""", """	const bool own_fast = ReadbackFast() != 0 && m_graphics.readback_queue_fast;   // sr64-9f rbfast.py
	g_rb_fast[own_fast ? 0 : 1].fetch_add(1, std::memory_order_relaxed);
	if ((own_fast ? m_graphics.readback_queue_fast : m_graphics.readback_queue).submit(1, &submit, m_readback.fence) != vk::Result::eSuccess) {
		EXIT("BufferCache: readback queue submission failed\\n");
	}
	for (;;) {
		const auto status = device.getFenceStatus(m_readback.fence);
""")
print('ok')
