#!/usr/bin/env python3
"""starveflush2.py <kyty tree root>: fix for starveflush1.py (sr64-9f, 2026-12-06). Needs starveflush1.

stfX1 (KYTY_STARVE_FLUSH=1) died at boot: "condition (!Active(lane.index)) is true in commandScheduler.cpp:1250"
(BeginNext after Flush). The execute thread waits for its first operations before the graphics lane is bound to its
registers (Active() is false until then; the end-of-operation idle submit never runs that early), and the starved
check flushed anyway. Now the check runs on lane 0 (LaneScope, the graphics lane, the one the waits and the idle submit
are about) and does nothing while that lane is not active - exactly the condition BeginNext asserts.
Idempotent; anchors asserted."""
import sys

root = sys.argv[1].rstrip('/')
G = root + '/core/kyty/graphics/guest_gpu/graphicsRun.cpp'
MARK = 'starveflush2.py'

s = open(G).read()
assert 'starveflush1.py' in s, 'apply starveflush1.py first'
if MARK not in s:
    old = '''				if (!decided && now >= next_check) {
					next_check = now + 10'000;
					if (!scheduler.HasRecordedWork()) {
						decided = true;   // nothing recorded: nothing to submit (only this thread records)
'''
    assert s.count(old) == 1, s.count(old)
    s = s.replace(old, '''				if (!decided && now >= next_check) {
					next_check = now + 10'000;
					const CommandScheduler::LaneScope starve_lane(0);   // sr64-9f starveflush2.py: the graphics lane
					if (!scheduler.Active()) {
						// sr64-9f starveflush2.py: not bound yet (boot): nothing to submit, and BeginNext would fail
					} else if (!scheduler.HasRecordedWork()) {
						decided = true;   // nothing recorded: nothing to submit (only this thread records)
''')
    open(G, 'w').write(s)
print('starveflush2: lane 0 + Active() guard')
