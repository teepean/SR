#!/usr/bin/env python3
# sr64-9f heapranges.py (2026-12-05; written against an AnyKyty fork of 2026-11): the image heap re-probes only the
# descriptor slots whose words changed.
#
# Today ImageHeap::Refresh finds the first and the last changed word of a refreshed run of a guest descriptor table and
# every view re-probes ALL slots between them (UpdateProbes over changed_begin..changed_end): two changed descriptors
# far apart cost thousands of probes (hash + intern each). Census 12-04: ~30,800 "table words changed" per frame for 2
# new entries per frame; the probes run inside single operations of the execute thread (indirect draws, 1-8 ms),
# during which nothing is fed to the GPU and urgent commands (game-thread readbacks) wait.
#
# KYTY_HEAP_CHANGED_RANGES=
#   log    old behaviour; [kyty-heap-census] also says what the ranges would cover ("in N ranges of M words")
#   1      probe only the ranges of changed words (words closer than 16 join one range; more than 256 ranges per view
#          = the old first..last range for that view)
#   check  as 1, then the old first..last probing as well: any slot or kind it still changes is counted and logged
#          ([kyty-heap-ranges] MISMATCH ...); costs the old time, proves the new result
# Unset = unchanged code path. An unchanged slot re-probes to the same entry (same key -> same element, dead slots stay
# dead by their hash), so skipping it leaves the heap as it was.
# Usage: heapranges.py <tree root containing core/>
import sys
base = sys.argv[1] + '/core/kyty/graphics/host_gpu/renderer/pipeline/'
H = base + 'imageHeap.h'
C = base + 'imageHeap.cpp'


def rep(path, old, new, count=1):
    s = open(path).read()
    if s.count(new) == count:
        return
    assert s.count(old) == count, (path, old[:80], s.count(old))
    open(path, 'w').write(s.replace(old, new))


rep(H, """		size_t                       changed_begin = 0;
		size_t                       changed_end   = 0;
""", """		size_t                       changed_begin = 0;
		size_t                       changed_end   = 0;
		// sr64-9f heapranges.py: the byte ranges whose words changed; full = too many, use changed_begin/end
		std::vector<std::pair<size_t, size_t>> changed_ranges;
		bool                                   changed_ranges_full = false;
""")

rep(C, """#include <algorithm>
#include <atomic>
#include <string>
""", """#include <algorithm>
#include <atomic>
#include <cstdio>
#include <cstdlib>
#include <string>
""")

rep(C, """	std::atomic<uint64_t> new_entries {0}, changed_words {0};   // E5 census
""", """	std::atomic<uint64_t> new_entries {0}, changed_words {0};   // E5 census
	std::atomic<uint64_t> range_words {0}, range_count {0}, range_full {0}, range_mismatch {0};   // sr64-9f heapranges.py
	std::atomic<uint64_t> assign_changes {0};
""")

rep(C, """constexpr uint32_t LargeTableIdleFrames = 32;
""", """constexpr uint32_t LargeTableIdleFrames = 32;
// sr64-9f heapranges.py: KYTY_HEAP_CHANGED_RANGES = log (2) | 1 | check (3), see SR64-work/e5/plog/heapranges.py
int HeapChangedRanges() {
	static const int mode = [] {
		const char* value = std::getenv("KYTY_HEAP_CHANGED_RANGES");
		if (value == nullptr || value[0] == 0 || value[0] == '0') return 0;
		return value[0] == 'l' ? 2 : value[0] == 'c' ? 3 : 1;
	}();
	return mode;
}
constexpr size_t HeapRangeGapWords = 16;    // changed words closer than this join one range
constexpr size_t HeapRangesAtMost  = 256;   // per view; more = the old first..last range
""")

rep(C, """	} else if (!(*view)->overflowed) {
		UpdateProbes(**view, (*view)->changed_begin, (*view)->changed_end);
		(*view)->changed_begin = (*view)->changed_end = 0;
	}""", """	} else if (!(*view)->overflowed) {
		auto&      changed = **view;
		const auto mode    = HeapChangedRanges();
		if ((mode == 1 || mode == 3) && !changed.changed_ranges_full) {   // sr64-9f heapranges.py
			for (const auto& [begin, end]: changed.changed_ranges) UpdateProbes(changed, begin, end);
			if (mode == 3 && !changed.overflowed) {
				const auto before = g_heap_times.assign_changes.load(std::memory_order_relaxed);
				const auto kinds  = changed.kinds;
				UpdateProbes(changed, changed.changed_begin, changed.changed_end);
				const auto moved = g_heap_times.assign_changes.load(std::memory_order_relaxed) - before;
				if (moved != 0 || !std::ranges::equal(kinds, changed.kinds)) {
					if (g_heap_times.range_mismatch.fetch_add(1, std::memory_order_relaxed) < 32) {
						std::fprintf(stderr, "[kyty-heap-ranges] MISMATCH: first..last probing changed %llu more slot(s), kinds %s "
						                     "(table 0x%llx, %zu ranges, range 0x%zx..0x%zx)\\n",
						             static_cast<unsigned long long>(moved), kinds == changed.kinds ? "same" : "DIFFERENT",
						             static_cast<unsigned long long>(changed.memory.base), changed.changed_ranges.size(),
						             changed.changed_begin, changed.changed_end);
					}
				}
			}
		} else {
			UpdateProbes(changed, changed.changed_begin, changed.changed_end);
		}
		changed.changed_ranges.clear();
		changed.changed_ranges_full = false;
		changed.changed_begin = changed.changed_end = 0;
	}""")

rep(C, """		if (first == last) continue;
		g_heap_times.changed_words.fetch_add(last - first, std::memory_order_relaxed);
		std::copy(m_scratch.begin() + first, m_scratch.begin() + last, words.begin() + first);
		const auto offset = address - memory.base;
		for (auto& view: memory.views) {
			Widen(view->changed_begin, view->changed_end, offset + first * 4u, offset + last * 4u);
		}""", """		if (first == last) continue;
		g_heap_times.changed_words.fetch_add(last - first, std::memory_order_relaxed);
		const auto offset = address - memory.base;
		if (HeapChangedRanges() != 0) {   // sr64-9f heapranges.py: the runs of changed words inside first..last
			std::vector<std::pair<size_t, size_t>> ranges;
			size_t                                 begin = first;
			size_t                                 end   = first + 1u;   // words[first] differs
			for (size_t word = first + 1u; word < last; ++word) {
				if (words[word] == m_scratch[word]) continue;
				if (word - end >= HeapRangeGapWords) {
					ranges.emplace_back(begin, end);
					begin = word;
				}
				end = word + 1u;
			}
			ranges.emplace_back(begin, end);
			uint64_t range_words = 0;
			for (const auto& [b, e]: ranges) range_words += e - b;
			g_heap_times.range_words.fetch_add(range_words, std::memory_order_relaxed);
			g_heap_times.range_count.fetch_add(ranges.size(), std::memory_order_relaxed);
			for (auto& view: memory.views) {
				if (view->changed_ranges_full) continue;
				if (view->changed_ranges.size() + ranges.size() > HeapRangesAtMost) {
					view->changed_ranges_full = true;
					view->changed_ranges.clear();
					g_heap_times.range_full.fetch_add(1, std::memory_order_relaxed);
					continue;
				}
				for (const auto& [b, e]: ranges) view->changed_ranges.emplace_back(offset + b * 4u, offset + e * 4u);
			}
		}
		std::copy(m_scratch.begin() + first, m_scratch.begin() + last, words.begin() + first);
		for (auto& view: memory.views) {
			Widen(view->changed_begin, view->changed_end, offset + first * 4u, offset + last * 4u);
		}""")

rep(C, """void ImageHeap::Assign(View& view, size_t slot, uint32_t entry) {
	const auto previous = std::exchange(view.slots[slot], entry);
	if (previous != entry) {
		Unlink(view, slot, previous);
		Link(view, slot, entry);
	}""", """void ImageHeap::Assign(View& view, size_t slot, uint32_t entry) {
	const auto previous = std::exchange(view.slots[slot], entry);
	if (previous != entry) {
		g_heap_times.assign_changes.fetch_add(1, std::memory_order_relaxed);   // sr64-9f heapranges.py (check mode)
		Unlink(view, slot, previous);
		Link(view, slot, entry);
	}""")

rep(C, """	return fmt::format("tables {} ({:.2f} MiB; largest {}), views {} with {} slots ({} non-empty), kinds per view "
	                   "0/1/2/3-4/5-8/>8: {}/{}/{}/{}/{}/{} (max {}), live entries {}, lists {}; per frame: new entries "
	                   "{:.1f}, table words changed {:.0f}",
	                   m_memories.size(), static_cast<double>(bytes) / 1048576.0, top, views, slots, used_slots,
	                   kinds_hist[0], kinds_hist[1], kinds_hist[2], kinds_hist[3], kinds_hist[4], kinds_hist[5], kinds_max,
	                   m_index.size(), m_lists.size(), per(new_entries), per(changed_words));""",
    """	// sr64-9f heapranges.py
	const auto  range_words = g_heap_times.range_words.exchange(0, std::memory_order_relaxed);
	const auto  range_count = g_heap_times.range_count.exchange(0, std::memory_order_relaxed);
	const auto  range_full  = g_heap_times.range_full.exchange(0, std::memory_order_relaxed);
	std::string ranges;
	if (HeapChangedRanges() != 0) {
		ranges = fmt::format(" (in {:.1f} ranges of {:.0f} words; {} view fall-backs, {} check mismatches, mode {})",
		                     per(range_count), per(range_words), range_full,
		                     g_heap_times.range_mismatch.load(std::memory_order_relaxed), HeapChangedRanges());
	}
	return fmt::format("tables {} ({:.2f} MiB; largest {}), views {} with {} slots ({} non-empty), kinds per view "
	                   "0/1/2/3-4/5-8/>8: {}/{}/{}/{}/{}/{} (max {}), live entries {}, lists {}; per frame: new entries "
	                   "{:.1f}, table words changed {:.0f}{}",
	                   m_memories.size(), static_cast<double>(bytes) / 1048576.0, top, views, slots, used_slots,
	                   kinds_hist[0], kinds_hist[1], kinds_hist[2], kinds_hist[3], kinds_hist[4], kinds_hist[5], kinds_max,
	                   m_index.size(), m_lists.size(), per(new_entries), per(changed_words), ranges);""")
print('ok')
