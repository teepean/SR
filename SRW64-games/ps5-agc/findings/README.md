# Findings: a recompiled PS5 title on a Vulkan back end (Linux, NVIDIA), December 2026

Notes from several days of measuring where a frame goes when a PS5 title (recompiled with SRW64) renders through
a Kyty-based emulator back end (an AnyKyty fork) on a discrete NVIDIA card. Written to be reusable for other
titles and other emulators: the numbers are from one title and one machine, the methods and the hardware facts are
general.

Setup: Ryzen 9 9950X, RTX 3090 (driver 620.85.02), Linux, 1080p. One test scene with a 10 s walk; "standing" and
"walking" are its two phases (about 31 and 23-25 fps). Section 9 is about a second, much heavier scene (12 fps), and
section 9a about the same scene after section 9's fix (21.6 fps).

Contents of this directory:

| Path | What |
|---|---|
| `gpu-bench/dispbench.c` | stand-alone Vulkan test: how the GPU runs many small compute dispatches |
| `gpu-bench/rbbench.c` | stand-alone Vulkan test: latency of a small readback copy on a second queue under load |
| `gpu-bench/*.out` | their output on the RTX 3090 |
| `emulator-patches/heapranges.py` | fix 1 below, as an idempotent patch script for the emulator tree |
| `emulator-patches/rbfast.py` | fix 2 below (the script expects my counter patches in the tree; the change itself is three small edits, see below) |
| `emulator-patches/psr0ee7.py` | section 9: a ray tracing library build recognised by its code, so the emulator's native BVH refit replaces its passes |
| `emulator-patches/psrcheck.py`, `psrroot.py` | section 9: the check that compares the native refit with the guest passes, and the fix for what it found |
| `emulator-patches/inflightwait1.py` | section 9a: the command thread waits for a readback copy in flight by the copy's completion flag, not by the queue position it was ordered at (expects my counter patches in the tree, like `rbfast.py`) |
| `emulator-patches/starveflush1.py`, `2`, `3` | section 9a: the command thread submits its recorded work while it waits for the next operation (apply in order; 2 fixes a boot-time flush on a lane not yet bound, 3 adds the "at once outside a render pass" mode) |

## 1. Method: what worked

- **Inject delay before building anything.** A switch that adds N ns to every executed operation of one kind (draws,
  dispatches, callbacks) or to every game-thread readback gives the slope "ms of frame per ms injected" for that
  stage. A stage with slope near 0 is not on the frame's critical path, however much time it burns. This killed a
  readback worker design (game-thread readbacks: +10 ms per frame injected, no fps change) before it was written.
- **Counters before fixes.** For every guess, first a counter that could refute it. Five of my seven guesses in one
  night were wrong; four of them were stopped by a counter run instead of an fps series.
- **Mirrored A/B** (A B B A, or N R R N), same scene, draw counts per window compared before any fps is believed. A
  static-scene "coherence" run (draws per window flat and equal) before anything that touches readbacks or ordering.
- **A side-by-side self-check** for a pure optimisation: run the new path, then the old path on top, count
  differences over a whole run (fix 1: 0).
- **A wrong-frame detector on a recorded walk** for anything that changes the ORDER of execution. Record the game
  window at 60 fps over a scripted walk, measure the sharpness (Laplacian) of a fixed region per frame, flag frames
  above 1.25x the running median, count events per walk. It found single wrong frames that frame rates, draw counts
  per window and a look at single screenshots had all missed (section 6, priority queues).
- **Stand-alone GPU tests** for hardware questions. Two guesses about the GPU ("it runs every dispatch one after
  another", "a second queue waits for the main one") were wrong in ways only a 300-line test showed.
- A timeline profiler with Vulkan GPU workload tracing (Nsight Systems, no GPU metrics sampling) joined with the
  emulator's own per-operation timeline gives "what was the command thread doing while the GPU was idle".

## 2. How the GPU schedules our kind of work (stand-alone, RTX 3090)

`dispbench`: one workgroup of 64 threads runs a dependent loop (0.375 ms); N such dispatches in one command buffer.

| Pattern | Result |
|---|---|
| N dispatches back to back, no barrier | overlap 32 wide: flat up to N = 32, then N / 32. Also across 8 alternating pipelines |
| a pipeline barrier between dispatches | fully serial |
| one dispatch per vkQueueSubmit | fully serial, + 11 us per submit |
| a 64-byte vkCmdCopyBuffer or vkCmdFillBuffer between dispatches | fully serial, with or without a barrier |
| ONE dispatch of N workgroups | fully parallel |
| cost of the stop itself for very short jobs | barrier ~0.8 us, copy or fill ~4 us, submit 9-11 us |

So "a barrier / copy / submit between two compute jobs is a full stop" is true, and the stop itself costs
microseconds. What a stop really costs is the lost overlap: a job that stands alone between two stops takes its full
latency, and a 64-thread dispatch of translated code is 20-40 us long (section 3a). In the title about half of ~2,300
dispatches per frame sit in runs of 32 or more; the ones that do not are the expensive part.

`rbbench`: a 4 KiB / 128 KiB copy to host-visible memory, vkQueueSubmit to fence, while the main queue runs compute
batches.

| Main queue load | Copy on the transfer-only family | Copy on a second queue of the main family |
|---|---|---|
| idle | 8 / 13 us | 10-35 us |
| 64 short dispatches per batch | 8 / 13 us | 718 us (main queue -6 %) |
| 8 dispatches of 0.4 ms | 8 / 13 us | 720-734 us (-7 %) |
| 2 dispatches of 2 ms | 8-9 / 13-14 us | 2,090 us (-5 %) |
| 1 dispatch of 8 ms | 8-9 / 13-14 us | 5,540 us, max 13 ms (-2 %) |

A copy on the transfer-only queue family never waits for the main queue. A second queue of the graphics family
waits for the main queue's running dispatch and slows it down. Readbacks belong on the transfer family. A wait on an
already reached timeline semaphore value costs nothing.

## 3. Where the frame goes

- The frame is a latency loop, not a throughput problem: the title submits, waits for GPU-written results on the
  CPU (about 170 readbacks of GPU-written memory per frame, on several threads), then submits more. While walking
  the GPU is idle ~25 % of the time and the main thread is blocked ~20 ms of a ~40 ms frame.
- What the title reads back every frame is its own occlusion test: a small depth grid and a bit grid made on the
  GPU and tested on the CPU. Those waits end when the GPU has caught up; they are real, not emulator waste.
- Time saved on the emulator's command ("execute") thread converts very unevenly: 2.3 ms saved in indirect draws
  made the frame 3.3 ms shorter (those draws sat where the GPU was starving); 5 ms saved in a compute chain made it
  0.65 ms shorter (the GPU had backlog there). In GPU-idle gaps over 0.5 ms the command thread was inside draws
  78 % of the time. So: per-operation cost matters in the draw phases, much less in compute chains.
- Shader code translation is not a per-frame cost (it is cached on disk after first use). What is still done per
  draw is resource resolution: following the shader's resource pointers in guest memory and picking a variant.

## 3a. Lone operations take half of the GPU time (found the day after, from the same capture)

Read per command buffer (the capture has every pipeline bind and barrier call of the recording thread in order, and
the GPU time of each command buffer):

| | standing | walking |
|---|---|---|
| operations per frame | 3,401 | 4,231 |
| runs without a barrier between operations | 577 | 630 |
| runs of ONE operation | 429 | 454 |
| GPU time per frame | 25.4 ms | 30.6 ms |
| command buffers that are mostly lone operations | 12.9 ms, 23 us per operation | 13.6 ms, 26 us per operation |
| command buffers that are mostly long runs | 3.1 ms, 2.2 us per operation | 4.9 ms, 2.8 us per operation |
| fit: GPU time per lone operation / per operation inside a run of 8 or more | 27 us / 0.2-0.5 us | 34 us / 1.0-1.4 us |

About 440 operations per frame run alone between two barriers and the command buffers made of them take about half
of the GPU-busy time. A first reading of the stop costs alone (section 2) had called the serial stops a small matter;
that was too quick. But "half of the GPU time is lost overlap" is wrong as well, as the next run showed.

A counter at record time (per program: dispatches, runs started, lone, and what was recorded since the previous
dispatch: barrier call site, copy, guest sync, readback service, submit), priced with each program's GPU time per
dispatch, walking:

| lone dispatches per frame | count | GPU time alone |
|---|---|---|
| big ones (100 us or more each: light culling, probes, fog, upscaler; long anyway) | 31 | 10.8 ms |
| small ones, the title's own sync in front (its order; stays) | 152 | 2.0 ms |
| small ones, an upload copy in front | 66 | 1.8 ms |
| small ones, an emulator image conversion job in front | 41 | 1.0 ms |
| small ones, an image state barrier in front | 76 | 0.9 ms |
| small ones, other (readback service, submit, other barriers) | 35 | 0.7 ms |
| the emulator's own conversion jobs (lone, time not known) | 133 | ? |

So about 4 ms of 31 ms of GPU time per frame is overlap lost to the emulator's own stops, another 2 ms to the title's
order, and the largest share of the "lone" time is big jobs that would take as long in a run. The particle updates,
the largest group of small dispatches (240 per frame), were NOT in the lone set: they sit in runs of ten. The guess
"the lone operations are the particle dispatches" was made from matching counts and was refuted by this counter
before anything was built on it. Stand-alone check of one particle program: 7.4 us per dispatch with a barrier
between dispatches, 0.45 us in a barrier-free run, so the overlap factor itself is real (x16); it applies to fewer
dispatches than the capture suggested.

A lone warp runs one dependent instruction per ~2-5 ns, so the latency of a small dispatch is its executed path
length. The emulator's SPIR-V for the title's small compute programs has 3.7-7 work instructions per guest instruction
(after spirv-opt -O; masks, selects, bounds checks, and a two-warp exchange through workgroup memory for every
cross-lane step), so shorter translated code is the second way to cut the same time.

## 3b. What paces the frame: two causal tests (after fixes 1 and 2)

Counters and traces say where time is spent, not what the frame waits for. Two injections answer that.

Extra GPU work: one extra serial compute job before every flip (a loop of N steps in a one-thread dispatch).

| extra GPU time per frame | standing frame | walking frame |
|---|---|---|
| none | 32.44 ms | 39.40 ms |
| +0.99 ms | +1.15 ms | +1.20 ms |
| +3.0 ms | +2.20 ms | +2.71 ms |

Extra time on the command thread: 2 us added to every draw, or to every dispatch.

| added per frame (standing / walking) | standing frame | walking frame |
|---|---|---|
| to draws: ~2.6 / ~3.9 ms | +0.56 ms | +0.19 ms |
| to dispatches: ~4.3 / ~5.0 ms | +1.13 ms | +0.35 ms |

A millisecond of GPU work costs about a millisecond of frame. A millisecond of command-thread time costs 0.05-0.07 ms
walking and 0.2-0.26 ms standing. So with the two fixes below in, the GPU paces the frame and the command thread has
slack: splitting or speeding up the command thread further is not worth building, and 30 fps walking means about
6 ms less GPU time per frame. Before the fixes the same delay test gave about 1:1 after 3 ms of slack (the fixes
took ~7 ms out of the command thread's walking frame), so the answer moves with the build: repeat the test. A
prediction made from traces alone ("draw time converts at 0.7 or more") was wrong by an order of magnitude.
The answer also moves with the scene: in the heavy scene of section 9a the command thread paces the frame.

GPU time of a walking frame (30.6 ms, timeline capture): draws ~9, 31 large compute dispatches 10.8, small
dispatches that run alone 6.5 (section 3a), small overlapped dispatches 1-2, the emulator's own jobs and copies the
rest.

## 4. Fix 1: the bindless texture table tracker re-checked 10x too much (`heapranges.py`)

The emulator mirrors the title's texture descriptor tables ("image heap"). On a change it recorded the first and
last changed word and every view re-probed every slot in between. Standing: ~31,000 words re-probed for ~24,000
changed. Walking: ~270,000 for ~27,000, because a few changes far apart span the whole table. The fix keeps the
runs of changed words (joined when closer than 16 words, at most 256 runs per view, else the old hull) and probes
only those. `KYTY_HEAP_CHANGED_RANGES=log` counts, `=check` runs both ways and counts differences (0 over a run),
`=1` uses it.

Result: tracker work per walking frame 3.37 -> 1.02 ms, walking 23.3 -> 25.3 fps, standing unchanged.

General lesson: look for "first..last" dirty tracking over sparse changes. It is cheap to write, exact, and
pathological exactly when the camera moves.

Upstream note: the patch is for the image heap of our base (AnyKyty of 2026-11-22). The AnyKyty head of 2026-12-04
has a reworked image heap that keeps the written byte runs itself; the patch does not apply there and should not be
needed.

## 5. Fix 2: head-of-line blocking in the readback queue (`rbfast.py`)

While walking the command thread stopped ~8 times per frame for 0.5-0.7 ms to fetch GPU-written table data that
the GPU had already finished (0.07 ms when standing). Counters ruled out, one after another: read-ahead, the number
of copy regions, waits for device-address writers, the emulator's deferred-operation queue, the driver call
(3.5 us). `rbbench` then showed the queue kind is fast under any load. The cause: every readback copy, also the
game threads', is submitted to queue 0 of the transfer family, and a game-thread read is admitted when its data is
only submitted, not finished; its submit waits on a timeline semaphore value, and one VkQueue is one FIFO, so every
later copy waits behind it.

The transfer family has two queues on this card. The change: ask for both queues at device creation, and submit
the command thread's own synchronous reads to the second one. Each copy still waits for its own data.

Result: the command thread's fetch time while walking -90 %, its resource resolution per walking frame 9.7 -> 4.7
ms, walking +0.4 fps (the stalls sat where the GPU was behind anyway). Putting the game threads' already-finished
reads on the second queue too gave +0.5 walking but -1.2 fps in the first seconds after loading, not explained;
not used.

Both fixes together against the setup before: walking 23.65 -> 25.40 fps (+7.4 %, 4 + 4 mirrored runs), standing
equal. In a second scene (open field, 650-770 draws in view, 36-37 fps, a route with two turns) they change nothing
(36.9 / 36.8 fps, 2 + 2 runs): the gain is where many draws and table changes meet.

Upstream note: in the AnyKyty head of 2026-12-04 the game threads' reads and the command thread's own reads still
go to the one readback queue (queue 0 of the family). Not measured there.

## 6. Did not help, or hurt

- **Moving buffer uploads to the front of their command buffer** (so they stop interrupting the GPU): GPU hang
  (Xid 109) within seconds of walking. The check looked only for GPU writes to the upload's target range in the
  open command buffer, not for earlier jobs that read it; an earlier job then saw later bytes. Do not reorder CPU
  uploads against recorded GPU work without full read and write tracking; the gain was ~1 ms of GPU time anyway.
- **Keeping a big block-compressed texture array instead of rebuilding it.** The title packs the cube maps of its reflection probes (17 cubes of 6 faces) on
  the GPU by writing compressed blocks through small uncompressed views of single layers of one 9 MiB array; the
  texture cache freed the whole array on every such view and rebuilt it (once or twice per frame). Keeping it and
  refreshing only the stale layers works (10.7 -> 1.9 MiB refilled per frame, picture the same) and changes fps by
  nothing. Skipping the packer altogether is worth +0.8..1.0 fps, but that is the packer's own work.
- **Lane pairs instead of the two-subgroup split** for 64-lane programs on 32-lane hardware: slower in 296 of 332
  programs (one warp runs twice the instructions). Barriers inside a program are not the cost.
- **Running more async compute queues ahead of the main queue.** Our "priority path" lets the operations of chosen
  async queues skip the parse / resolve rings and run before older main-queue operations; for the queue that feeds
  the title's CPU-side culling this has been on for weeks. Adding two more queues (shadow resolve and reflection
  maps; G-buffer clear, light culling, screen-space reflections, fog) gave +0.6 fps standing, nothing walking, and
  single wrong frames while walking (surfaces shaded with another frame's data for one frame, seen by the user as
  flickering buildings): 17-30 flagged frames per recorded walk in four walks with the two queues, 0 in five walks
  without. Cause, counted: 45 % of the priority operations ran before the main-queue operation that writes the label
  their own wait had passed on. The parser resolves waits ahead of execution from label writes that are parsed but
  not yet executed, so "the wait passed" does not mean "the writer has run". Holding each priority operation until
  that writer has executed removes every wrong frame and costs more than the two queues had gained (-0.7 fps
  standing, -0.8 walking against the old setting), so the old one-queue setting is the better one. (That one queue
  jumps its writers too, 72 % of its operations, with no flagged frame; holding them there cost nothing measurable
  in one run and is the safer setting, still to be confirmed by a mirrored A/B.) The A/B that had admitted the change
  compared frame rates and draw counts per window; one wrong frame every few seconds passes both.
- **A lower internal resolution** (through the title's own dynamic-resolution table, 1080p output): 900p saves
  0.4-0.6 ms per frame, 720p 1.7-1.8 ms. Only ~3 ms of the GPU time scale with the pixel count; compute dominates.
- **Leaving out image barriers between dispatches that write the same image again**: 0.5 fps lower. The image
  barriers in front of the lone dispatches are mostly real layout changes (general <-> read-only, ~360 per frame).
- Replaying false-sharing reads on the CPU copy (a served read leaves the page protected, the next read faults
  again) and spinning instead of sleeping on either side of the hand-over: flat.
- Dropped before any fps run: a readback worker thread (the delay test of section 1 said it cannot pay) and a later
  start for the texture collector (a counter showed the re-created textures came from the array rebuild above, not
  from the collector).

## 7. Lowering 64-lane programs to 32-lane hardware: two traps

- **A hidden group barrier.** A 64-thread workgroup is one wave64 on the console, so the compiler drops
  `s_barrier`; a program that stores to a buffer, waits with `s_waitcnt_vscnt null, 0` and then loads what other
  lanes stored relies on the whole wave having stored. Split into two 32-lane subgroups this needs a workgroup
  barrier (AcquireRelease on buffer and image memory), not a subgroup barrier and never lane-local treatment. Symptom
  in the title: a merge sort of blended particles with duplicated and lost entries (blotchy fog).
- **A compare whose destination mask register is also a source** (`v_cmp_eq_u32 s[10:11], s10, v49`): the
  hardware reads all lanes' sources before writing the mask. Lowered half by half, the second half must not see
  the first half's result.

## 8. "Convert the shaders once" - what that can and cannot give

| Level | What | Gives |
|---|---|---|
| 1 | read all shaders from the title's packs and convert before play | no first-use hitches; no fps |
| 2 | one generic module per shader instead of variants | removes the variant choice; costs GPU time |
| 3 | converted shaders follow the title's own resource pointers on the GPU (page table for buffers, a GPU-side texture table) | removes per-draw resolution; needs shared memory instead of two copies kept in step |

Measured against level 3's promise: halving the command thread's resolution work moved fps by +0.4, because
resolution was not what held the frame. Level 3 pays only together with memory shared in place (no uploads, no
write tracking, no readbacks) and a thinner command path.

## 8a. For scale: a native PC program of the same engine family

An API capture of a PC port of an earlier title of the same engine, same machine, 1440p, gameplay stretches, per
frame: 601-633 dispatches (+9-19 indirect), 1,109-1,849 draws, 51-78 render passes, 193-305 barrier calls, 40-54
command buffers, 9.5-12.7 queue submits, one fence wait, descriptor heap + push data instead of descriptor sets.
65-122 dispatches run alone; 329-401 one-group dispatches sit in one or two runs of 140-680.
The emulated frame (other game, heavier): ~2,300 dispatches, 1,300-1,950 draws, ~1,800 barrier calls, 83-101 command
buffers, 93 submits, 430-540 lone dispatches. So about 4x the dispatches, 6-9x the barrier calls and 8x the submits
for a comparable number of draws: the native program keeps its small compute work in long uninterrupted runs.

## 9. A heavy scene: 45 % of the frame was one library's bookkeeping

A second test scene (a cutscene with a crowd) ran at 12 fps where the first one runs at 25-31, with almost the same
number of draws (2,229 against 1,988 per frame). What differed, per frame: guest operations 8,253 against 4,807,
compute dispatches 3,892 against 2,123, and 1,239 indirect dispatches with THREAD counts against 27.

- **GPU time per operation, summed by debug marker**, named it in one run: one marker, "Build BVH", held ~2,750
  dispatches and 31 ms of an ~90 ms serialized GPU timeline; on the command thread the same marker was 52 % of its
  operation time. Sums by marker should come before anything else in a new scene: every dispatch in there is tiny
  and none stands out in a list sorted by time per program.
- **What it is:** the PS5 ray tracing library refitting ~480 bottom-level BVHs per frame (one per skinned mesh).
  Per BVH four small passes: copy the dispatch arguments, refit the fan nodes (indirect, thread counts), recover the
  boxes, refit the bottom level (indirect, thread counts). The game issues them pass by pass, 486 of each. On the
  console this is cheap; here every one is a separate operation with its own bindings and barriers, and the two
  indirect ones each need a one-group conversion pass (thread counts to group counts) with barriers around it.
- **A skip test gives the ceiling:** with every operation under that marker dropped, 12.2 -> 22.4 fps (frame 82 ->
  44.6 ms, guest operations 8,253 -> 4,012). In these runs the only consumers of the BVHs (two compute programs with
  BVH intersection instructions) are not served by the emulator and "run empty" (every ray misses), so the picture
  cannot change; that makes "skip while nothing reads the result" a legitimate switch, but not a fix.
- **The emulator already had the fix, for other builds of the library.** It replaces the refit passes of a whole
  window of BVHs by one batched native refit, for library builds it recognises: by registered shader names, or by
  compiler revision plus a code fingerprint (a hash over the decoded instructions, registers left out). This title's
  build has no names and a compiler revision in no table, so every pass ran emulated. Computing the fingerprints of
  the 588 shader binaries in the executable with the emulator's own function (built stand-alone from its decoder
  sources) showed that the refit passes are code-identical to a generation the emulator supports: the same four
  fingerprints. The patch is one table (82 fingerprints: the five refit passes with their roles, the rest of the
  known library passes as "other" so that an unexpected pass inside a refit window still stops the replacement) and
  one accepted revision (`emulator-patches/psr0ee7.py`, behind a switch). Result, mirrored pairs in that scene:
  12.3 -> 17.2 fps (frames per 10 s: 125 119 124 126 122 114 134 and 125 120 122 128 without, 169 164 172 177 175
  162 184 and 171 164 172 179 174 163 184 with), guest operations 6,900-8,250 -> 5,000-5,650 per frame, over 1,000
  refit windows of ~465 BVHs per run replaced with no fallback.
- **Fast is not proof: a check found a real difference, and named it.** `emulator-patches/psrcheck.py`: every n-th
  refit window runs the guest's own passes (not replaced), reads the BVHs back, runs the native refit on the same
  state, reads them back again and compares dword by dword. First result: of ~300,000 dwords per check, exactly 30
  per BVH differed, by 0.2-0.3 %, always the same places: 24 dwords of one node plus 6 in the header. That shape is
  the four child boxes of the root node and the header's bounding box, and the size is extent / 256: the emulator's
  native pass pads the root's child boxes by that margin for this library generation, while this build's own
  bottom-level refit pass has no float arithmetic at all (min and max only), so it cannot pad. With the margin made
  conditional (`emulator-patches/psrroot.py`): 0 of 589,506, 565,440 and 244,350 dwords differ. Same code
  fingerprints had been strong evidence and still not the whole truth: the difference sat in the replacement, not
  in the recognition. A compare that prints WHERE the differences are (offset modulo the record size) turns "30
  differ" into a diagnosis in one run.
- **What the skip still removes on top of that** (22.4 against 17.2 fps): the game's own vertex passes for those
  meshes (~720 direct dispatches), a handful of BVH builds and the top-level build per frame, and with them two
  STALLS of the command thread: passes of those builds load their buffer descriptors from a table that an earlier
  pass writes on the GPU, so the emulator has to read GPU-written memory back before it can bind anything, and that
  read waits for everything queued in front of it. One such dispatch per frame cost 15.8 ms while the refit ring
  was in front of it; with the ring gone the same reads cost about 5 ms per frame. A stall's price is set by the
  work queued ahead of it, so removing serialized work pays twice.
- **Do not key library recognition on the compiler revision alone:** here the engine's own built-in shaders (the
  upscaler, fills, depth metadata passes) carry the same revision as the library; only 103 of the 588 binaries have
  fingerprints that the emulator's library tables know.
- **An instrumentation trap:** the indirect dispatch path with thread counts did not record which program it ran,
  so the timeline and the per-program GPU times named each such dispatch by the PREVIOUS dispatch's program. The
  36 us "recover boxes" rows were really the bottom-level refits, and for days the ring had looked like particle
  bookkeeping. A per-operation table is only as good as the weakest path that feeds it; the pass order in a
  timeline (each "indirect X" directly behind a run of "direct X", in equal numbers) gave it away.
- Things tried on the same passes earlier, when they were taken for particle work: merging two of the four barriers
  around the indirect dispatches (+1.3 %), a leaner barrier before the conversion pass (+3 %, and +0.3 fps on the
  second try): small, because the cost is the NUMBER of serialized operations, not the barriers between them.

## 9a. The same heavy scene after the refit fix: the command thread paces it

With section 9's fix in, the scene runs at 21.6 fps (46.2 ms; ~5,000 guest operations, ~1,950 dispatches and
~2,250 draws per frame). Unlike the first scene (section 3b), the command thread paces this frame.

- **Where the command thread's time goes** (CPU samples of one walk: 36 ms per frame on the CPU, ~31 ms of it work):
  serving the game threads' readbacks 3.9 ms, binding resources for operations that the resolve thread (the one that
  prepares operations ahead) could not prepare 3.7, buffer bindings 3.4, draw state 3.3, descriptor writes 2.8,
  page protection changes 2.6 (plus 0.9 inside the readback service), dispatch recording 2.1, command processing
  2.0, images 1.9, and 4.7 ms spinning while it waits for the resolve thread. mprotect alone is ~3.3 ms per frame:
  ~640 calls of ~5 us. No single class is large enough to halve the frame.
- **One stack, measured in mirrored arms** (draws per window equal in all): five command-thread changes together
  took the frame from 46.2 to 44.2-44.9 ms (+0.85 fps). The faster converted programs that save 3.3 ms of GPU time
  per frame, and gave 0 fps on their own, add +0.25 fps on top of the stack (43.6-44.6 ms). Command-thread time
  converts at about 0.4 here, and GPU time starts to count only once the command thread is cut: both stages are
  near the frame time, and 30 fps needs cuts in both.
- **The five changes:**
  - Lazy relaxation: when the command thread only loosens a page's protection, it changes its own state and leaves
    the kernel stricter; the next fault on the page applies the state. Its mprotect time 788 -> 583 ms per 10 s;
    +0.45 fps here and +1.1 fps in the first scene's walk.
  - Wait for the copy, not for the queue (`emulator-patches/inflightwait1.py`): when a game thread's readback of a
    page was in flight, the command thread's own read of that page waited for the queue position the copy had been
    ordered at, which means a submit and a wait for everything recorded before it. It now waits for the copy's
    completion flag: such waits 276 -> 86 ms per 10 s. The old wait included the same flag, so nothing new can block.
  - Reading the counts of indirect dispatches only when a group count is really needed, and applying the "no
    access" protections of an operation's buffer hand-overs merged at the end of the operation (calls 80k -> 57k per
    10 s): +0.35 fps together.
  - A readback whose writers are recorded but not yet submitted submits them and copies on the readback queue,
    instead of a copy at the end of the queue that waits for everything recorded: +0.3 fps when tried alone.
- **Where the GPU's idle time goes, and what ends it** (the same nsys capture, CPU samples against the union of the
  GPU workloads): the GPU is busy 35.5 ms and idle 9.7 ms a frame, in ~52 short gaps (~186 us each). The command
  thread is busy in them (8.2 of 9.7 ms), spread over all its work classes, which is why its time converts at ~0.4
  (about a quarter of it falls in gaps). Ceiling: with no gaps the frame is the GPU's 35.5 ms (28 fps), with the
  converted programs ~32 ms. Almost every gap ends right after a vkQueueSubmit (9.57 of 9.68 ms). Counting the
  pipeline binds the record thread had replayed since its last submit: in 1.6 ms/frame of gaps >= 10 operations were
  recorded but not submitted while the record thread sat idle, and there the command thread's top item was its wait for
  the next operation from the resolve thread. Its "submit when the GPU is idle" check runs only at the end of an
  operation; when the GPU drains after that, nothing submits until the next operation has arrived and finished.
  Starvation flush (`emulator-patches/starveflush1.py` + `2` + `3`): while the command thread waits for work it
  submits its recorded commands: at once outside a render pass, inside one only when the GPU is idle (a submit splits
  the pass). That class fell from 1.57 to 0.49 ms/frame; +0.4 fps for the idle-only form, +0.18 more for the "at once"
  form. Submitting inside render passes whenever the GPU is idle, and splitting passes for it, gave 0. The record thread
  itself is not a limiter (busy 3.45 ms/frame inside gaps, waiting otherwise). The rest of the gap time (~7 ms/frame)
  had nothing recorded yet: command-thread speed.
- **The whole stack, confirmed** (the five changes + the starvation flush + the converted programs, mirrored arms,
  draws equal): heavy scene 45.6 / 46.3 -> 45.2 / 44.6 ms (+0.5 fps; the stepwise arms gave +1.05), first scene's walk
  41.6 / 41.4 -> 39.6 / 39.3 ms (+1.2 fps, +5 %).
- **What did not help:**
  - A copy made ahead for the descriptor tables that the resolve thread may not read because the GPU wrote them:
    about 80 % of the command thread's reads of GPU-written bytes have their writer EARLIER IN THE SAME FRAME, so
    when the resolve thread walks the table no copy can hold the new bytes yet. Letting it predict from the old
    bytes cut its refusals from 251 to 118 operations per frame, but ~100 per frame then failed revalidation (the
    data changes every frame). The structural fix is to fetch such descriptors on the GPU.
  - Skipping protection changes for pages already in the wanted state: mprotect costs per CALL (VMA work and a TLB
    shootdown IPI; this CPU and kernel have no INVLPGB), not per page. 282k skipped pages per 10 s saved 0.17 ms
    per frame, because the pages sat inside runs that still needed the call.
  - Per-shape plans for the bindings: operation shapes repeat 94-99 %, but most buffer bindings already hit a memo
    and whole operations (same buffers too) repeat only 13-23 %.
  - Byte-exact edges for the 64-byte "GPU-written" line marks: refused look-ahead reads 295k -> 35k per 10 s, but
    the frame got 0.9 fps slower (mirrored arms on top of the stack, draws equal): keeping the edges exact costs the
    command thread more than the fewer refusals save. (A first result had been void: the arm script read the log of
    an older run when a run label was reused; it now refuses a used label.)
  - Taking mprotect out of the page tracker's lock: a 4 MiB region's spin lock is held across the mprotect call
    (60k contended acquisitions and ~0.7 s of spinning per 10 s), but the command thread's own spinning is only
    ~0.43 ms per frame; the rest is game threads, which are not on the frame path here.
- **Single changes below ~1.5 ms of command-thread time per frame did not show in fps arms on their own** (run to
  run noise of these walks); stacking them, as above, did.

## 10. Open

- Draw-phase time per operation kind (the GPU-side causal test is done: section 3b).
- Section 3a: name the lone operations and what cuts them apart (per-program counters at record time), then keep
  them in one run.
- The hand-over of each readback to the command thread costs ~0.1 ms, about 170 times per frame; cause unknown.
- Memory shared in place (imported host memory) for everything except textures: how fast the GPU reads and writes
  it is the first thing to measure.
- Section 9a: descriptors that the GPU writes in the same frame, fetched on the GPU instead of walked on the CPU
  (buffers through device addresses; images still need the CPU-side descriptor-to-view map).
