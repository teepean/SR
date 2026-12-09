# shader-sr: static recompilation of PS5 GPU shaders for NVIDIA

Static recompilation of the GPU side, the counterpart of what SR/SRW/SRW64 do for CPU code: every RDNA shader
(PS5 GPU, LLVM target `gfx1013`) a game uses is translated once, offline, into SPIR-V written for NVIDIA GPUs. The
Agc emulation (Kyty) then loads the translated shader by hash in place of its run-time translation.

## Why

A run-time translator that keeps the RDNA execution model emulates it instruction by instruction. Measured on one
large wave64 compute shader (a cloth solver, 7,984 instructions, 1,024 threads per workgroup), with the NVIDIA
driver's pipeline statistics (`VK_KHR_pipeline_executable_properties`) and `spirv-dis`:

| | count |
|---|---|
| SPIR-V instructions | 110,753 |
| of these: float multiply/add/sub (the actual math) | ~11,300 |
| OpPhi / OpSelect / OpBitcast | 14,770 / 12,545 / 10,406 |
| OpGroupNonUniformBallot (one per branch on exec/vcc) | 565 |
| NVIDIA binary | ~1.8 MB |
| registers per thread | 128 (the limit for 512 threads) plus 240-336 bytes of spills |
| shared memory | 46.5 KB of 48 KB (one workgroup per SM) |

The expansion comes from the execution model, not from the shader's work:
- every VGPR write is `select(exec, new, old)`;
- every branch on exec/vcc is a subgroup ballot (the wave decides together);
- a wave64 runs either as two lanes per NVIDIA thread ("lane pairs", doubling everything) or split across two warps
  with shared-memory exchange around every cross-lane operation.

Three smaller variants of the same shader that already run "split" still compile to ~1 MB with 128 registers. An
NVIDIA thread is not a wave lane, and most RDNA code does not need it to be.

## Execution model of the translation

Lane pairs: one NVIDIA thread runs guest lanes j and j + 32 of its wave, so one guest wave64 is one warp and a guest
workgroup of N lanes is a host workgroup of N / 2 threads. Every per-lane instruction is translated twice (VGPR
`v<n>_0` / `v<n>_1`, exec bit `EXB0` / `EXB1`); scalar instructions run once per thread (wave-uniform values computed
redundantly by the 32 threads, as the guest's scalar unit computes them once per wave).

- exec is the thread's two bits (`EXM`); a lane mask in SGPRs keeps the thread's two bits in place;
- every branch on exec or a lane mask takes the wave's decision with a subgroup vote (`subgroupAny`), so control
  flow is the guest's own, wave-wide; VALU instructions are guarded by the lane's exec bit;
- cross-lane operations are subgroup operations of the one warp (ballot per half, readlane / readfirstlane by
  shuffle, DPP and permlane by shuffles); LDS written by other lanes of the wave is ordered by a subgroup barrier,
  `s_barrier` is the workgroup barrier.

The first model (one lane per thread, a wave in two warps) needed a handshake between the two warps at every wave
decision; inside the cloth solver's loops that cost more than the solver itself (2x slower than the emulator's own
program); lane pairs have no cross-warp synchronisation at all.

### One lane per thread, each warp a wave of its own (`--lanes 1`, compute)

One NVIDIA thread runs one guest lane and every 32-thread subgroup is treated as a wave of its own: ballots, counts,
the first lane, lane reads and row operations are the subgroup's. No handshake, half the registers per thread, and a
workgroup of N lanes is N host threads again. It is exact only for programs whose result does not depend on which 64
lanes share a wave:

- a branch taken when no lane is active, a uniform value read from the first lane: exact;
- a wave reduction merged by an atomic (`min`/`max`/`add`), a slot allocation (count of the mask added to a counter by
  the first lane, slots from the prefix count): exact as a set; two halves allocate separately, so the order of the
  records can differ, as it differs between waves on the console;
- a value of the whole wave stored once per wave (a tile's minimum and maximum written back by the first lane, a mask
  of the 64 lanes stored as data): NOT exact; such programs need lane pairs.

The translator does not prove this yet: the mode is chosen per program and every program is compared against the
emulator's module on real or made-up inputs before it is used (order-independent compare where records are allocated).

Idioms the mode lowers, each only when exec is known to be all lanes (`exec_known_true`, which follows the pairs known
to equal exec: `s_orn2_saveexec d, s` with s = exec is how the compiler turns every lane on around a reduction):

- the wave reduction (`v_min/max_f32_dpp row_shr:1,2,4,8`, `v_permlanex16 -1,-1`, combine, `v_readlane 31 / 63`) is one
  `subgroupMin` / `subgroupMax`; the scan and the permute emit nothing (`reduction_idioms`).

Measured on one particle update program (64 threads, 175 instructions; stand-alone bench that also checks the output
against the emulator's module in four input mixes; RTX 3090; us per dispatch, alone between barriers / in a chain):

| module | alone | chained | SPIR-V instructions |
|---|---|---|---|
| emulator's own (two subgroups, shared memory + barrier at each wave operation) | 7.0-7.6 | 0.42-0.45 | 1878 |
| lane pairs | 10.5 | 0.54 | 3221 |
| one lane per thread | 6.2 | 0.44 | 1663 |
| + reductions as subgroup operations, first-lane work done by one lane | 5.9 | 0.33-0.36 | 1338 |
| + one guard block per run of statements, memory addressed as the emulator does | 4.8 | 0.30 | 1010 |
| written by hand for the host | 3.3-3.5 | 0.25-0.27 | 431 |

A dispatch that runs alone costs about 2.4 us + 2.5 ns per static SPIR-V instruction here: for small dispatches the
length of the code is the cost, so the mode's work is to emit less code (guards merged: a write that needs no guard
goes into the open guard block of its lane, an inactive lane's write is dead either way).

### One lane per thread, exact waves (`SHADER_SR_EXACT_WAVE=1` with `--lanes 1`, compute)

The half-local mode above is wrong for a program whose result depends on the 64 lanes of a wave together (a prefix
count over the wave's mask, a slot allocation in lane order, a value stored once per wave): seen in the game as the
right records in another order. The exact mode keeps one lane per thread and makes the WAVE two subgroups, numbered as
the emulator's split modules number them (thread = subgroup id x 32 + invocation in the subgroup, lane = thread & 63),
so prefix counts and first lanes come out lane for lane as in the emulator's module:

- a value that crosses the halves (the 64-bit number of a lane mask, a vote, a lane read, the first active lane, a
  reduction) goes through a small `shared` array and one `barrier()` (prelude `EXACT_WAVE`; two sets of slots used
  in turn, so a half that runs ahead cannot overwrite what the other half has not read yet);
- exchanges cost time (about 30-50 ns per barrier and workgroup here; the emulator's split modules have 45-260 of
  them), so the mode removes the ones it can prove away, on the emitted program text:
  - a forward `s_cbranch_execz` whose skipped region a thread may skip by its OWN lane's bit (`lane_local_regions`):
    the region holds no wave operation, loop or exit; the bit of a thread that is inactive at the branch stays 0
    through the region (`inactive_bits`: the thread's mask bits as truth tables over its bits at the branch, through
    saveexec / logic / compare forms); every scalar name written inside is dead behind it (`text_effects`,
    `text_liveness`: a register is two parts, the thread's mask bit and the rest), or is a mask that comes out as it
    went in. The program is emitted twice: every branch for the wave, the analysis on that text, then again;
  - a loop's exits the same way (`lane_local_regions`, loop sets): a `s_cbranch_execz` to the loop's end and a
    `s_cbranch_execnz` latch are taken by the thread's own bit when the whole loop is such a set, so a per-lane
    search (`v_cmpx; s_cbranch_execz`) runs in each thread alone, with no vote per round. The inactive thread is
    followed through the set on every way to a fixpoint. Loops inside local sets count against a loop budget of
    their own: the wave's budget must stay the same in every thread, or one thread would leave a wave loop alone;
  - values that are the same in every active lane ("uniform": `uniform_values2`, `SHADER_SR_UNIFORM=1`): a fact
    "every lane of exec value v holds the shadow U<r>" is made by a pure computation from uniform operands and
    scalars (no memory: two threads may load at different times), kept per exec VALUE (`exec_values`: exec and the
    pairs, halves and spill lanes that hold a copy of it, in SSA form with a proven subset relation, so a fact
    cannot outlive the lanes it was made for), and ended by any other write. The shadow statement (the computation
    over the shadows, unguarded, in front of the instruction's own statements) is run by every thread where a served
    operation can still read it. Served with no exchange: `v_readfirstlane` of a uniform VGPR (the scalar takes the
    thread's shadow), and the vote of `s_cbranch_vccz / vccnz` on a mask that is all of v's lanes or none ("exact":
    a compare of uniform operands, exec itself, and / andn2 / or of such) when v is known not to be empty (the way
    on from an execz branch not taken). The compiler's keyframe searches (`v_readfirstlane` + `s_buffer_load` in a
    loop) then run with no exchange at all;
  - the compiler's SGPR spills (`spill_slots`): a scalar parked in a VGPR lane (`v_writelane_b32 v, s, <lane>`) and
    taken back (`v_readlane_b32 s, v, <lane>`) is the thread's own copy in a plain variable where, on every way to
    the read, the lane was last written by such a spill: no exchange, and a spilled lane mask comes back as the mask
    it was. The write into the lane stays for the reads this does not hold for;
  - one mask number per mask value (`exact_wave_postpass`): reused across copies of the mask and for the vote of a
    branch on the same mask; three reductions per exchange.
- scalar state must be the same in every thread wherever the wave decides something. Two places where the
  translation had kept a thread's own bit, both wrong in this mode only: the SCC of a lane mask operation
  (`s_andn2_b64 rest, rest, same; s_cbranch_scc1`: the latch of the compiler's waterfall loop; a thread whose lane
  was served left the loop alone) is voted where a later instruction reads it (`exact_scc`), and a half of exec read
  as a number (`s_sub_u32 s, 0, exec_lo`: the first active lane) is the wave's ballot.
- EVERY thread makes EVERY exchange. An exchange is a subgroup operation, a write by the half's first thread, a
  `barrier()` and a flip of the thread's slot-set bit; a thread that makes one alone sees only itself in the
  subgroup operation, waits at a barrier the others do not make, and from there on reads the other set of slots.
  When that thread is the first of its half, the whole wave reads values one exchange old for that half until the
  program ends. So an exchange may stand neither in a block a thread enters by its own lane (the rules above) nor
  behind a condition inside ONE statement. The second happened: `v_writelane_b32 v, s, <lane>` of half a lane mask
  (the compiler spills a copy of exec into lanes of a VGPR) was emitted as "if this thread is the lane: v = the
  mask's number", with the ballot behind the `if`. In the game: two counters of a header counted one half of the
  wave and its bounds covered a subset of the records. The number is now taken by every thread in a statement of
  its own in front of the write (the lane-pair form had the same shape: a subgroup ballot of one thread).
- a module the emulator itself proves lane-local (its module has no barrier) is built in the half-local mode: the same
  lowering class as the module it replaces.

Pilot (a particle update, 64 threads): 1,102 SPIR-V instructions and 6 barriers against the emulator's 3,452 and 45;
the records in the emulator's order on six input mixes; alone 4.3-5.2 us against 6.2-7.5, chained 0.28-0.31 against
0.34-0.45. Over 240 larger programs of one kind (static barrier counts; the emulator's modules: 15,086): 6,565 with
the first two rules, 3,738 with per-thread loops, uniform values, spill copies, the whole-wave idiom in its
direct form (`s_orn2_saveexec_b64 d, exec`) and the votes the SCC fix adds. Not there yet: the
compiler's waterfall loop (`s_ff1` of a rest mask, `v_readlane`, `v_cmp_eq`, body, `s_andn2`, `s_cbranch_scc1`)
still costs three exchanges a round; each thread could run its one round alone with its own lane's value.

### Lane masks read as numbers

A lane mask in an SGPR pair holds only the thread's own bits. Instructions that take the mask as a mask (logic on
pairs, saveexec, `v_cndmask`, carries, `v_mbcnt`, `s_bcnt1`, `s_ff1`) read the register; an instruction that reads it
as a NUMBER (`s_sub_u32 0, mask` / `s_subb_u32` to isolate the first lane, `s_cmp_*_u64 mask, 0`, a shift, a move into
a VGPR) gets the wave's ballot of the bits (`mask_number`; in a per-lane instruction the ballot is taken by every
thread in front of the per-lane statements). Before this, "the first active lane does X" was done by every active
lane (harmless only when X is idempotent), and a 64-bit compare read the low word only.

`s_*_saveexec_b64 d, s` with d = s reads the source before it writes the old exec to the destination.

A scalar instruction that writes ONE register of a pair that holds a lane mask leaves the other register behind: in
the hardware half of the mask's number, here half of the thread's own form (its bit in the low register, 0 in the
high one), while the pair's kind turns to "value" with the write. `s_sub_u32 lo, 0, lo; s_subb_u32 hi, 0, hi` on a
mask in place (the first lane again) then read 0 for the upper half: wrong for lanes 32-63. Where the other half is
read later on some way before it is written (`sgpr_read_later`), it gets its number at the write: in front of the instruction when
the low register is written, behind it when the high one is.

A DPP instruction reads its operand from another lane of the row, and an inactive source lane is no source: the
source lane's exec bit is shuffled by every thread in front of the statement's condition (`bool sx_ =
subgroupShuffle(EX, sl_)`), as the value is. Behind the condition only the threads that got there made the shuffle,
and a shuffle from a thread that did not is undefined by the specification, although that is the very case the
test is for (no wrong result is known from it with the driver in use; the emulator's own lowering selects too).

`v_writelane_b32` in the one-lane exact mode writes the one thread whose lane it is (the lane-pair form of the
statement wrote lane l and lane l ^ 32 there). When the value written is a mask's number, all threads take the
ballot in front of the write and the one thread stores it (see "EVERY thread makes EVERY exchange" above).

The same holds for the operands that are not plain registers of a scalar instruction: a half of exec in the exact
mode (above), and the SGPR pair of a 64-bit compare (`v_cmp_ne_u64 vcc, vcc, 0`: "any lane set", given to every
active lane), which read the pair's registers as they were.

## Memory

Guest memory is reached by guest address: `s_load`, `s_buffer_load`, `buffer_*` (through V# descriptors read at run
time, including `buffer_load_format_*` with the V#'s data/number format), `global_*`. The translation uses the
emulator's own guest memory map: Kyty's BDA page table (one device address per 16 KB guest page, 0 = not cached on
the GPU), the table Kyty's own device address loads use.
- Scalar loads: the emulator's own translation reads the tables behind `s_load` chains flattened on the CPU, so the
  GPU copies of CPU-written tables may be stale. The translator follows the chains from the user data
  (`scalar_reach`: nodes are pointers in user SGPRs or loaded by `s_load`, plus the V#s `s_buffer_load` reads
  through) and writes them to `<name>.reach`; before each dispatch Kyty resolves the chains on the CPU and uploads a
  snapshot of every small (<= 4 KB) clean range, one ScalarTable entry per node in node order. Each `s_load` knows
  its node at translation time and checks only that entry (`sxlate_k`; the hot loops issue dozens of scalar loads
  per iteration, so no search); `s_buffer_load` translates its V# once (`sbuf_xlate`, shared by all loads through
  it); a node without a snapshot (GPU-written, large) and a pointer the chains do not reach (loaded at a run-time
  offset) are read through the page table, as the emulator's own program reads them.
- V# accesses: one translation of the descriptor's base per instruction (Kyty keeps a V# range in one cached
  buffer); `global_*`: each lane translates its own address and marks the page as used.
- `glc` / `dlc` buffer loads go through a `coherent volatile` reference: spin and compare-swap retry loops reread
  what other waves' atomics wrote (a plain load can be served stale from L1 or hoisted out of the loop: the wave
  spins forever, a GPU hang).
- Constant tables in the code: a V# built from `s_getpc_b64` + constants (`s_add_u32` / `s_addc_u32 0`, words 2-3
  from `s_mov`) whose pair feeds nothing else (`code_tables`) becomes an embedded const array; `build.py` extends
  `<name>.code` over the table, so the emulator's code match covers it.
- A miss reads 0 / skips the store and records the page in Kyty's fault bitmap (one page per thread, at the end of
  the program), which Kyty turns into a cached buffer after the submit, as for its own programs.
- Kyty prepares the memory: the translated pipeline is built with the pipeline layout of Kyty's program for the same
  guest code, and Kyty's whole dispatch preparation runs as for its own program (buffer sync, DMA reach, page table);
  before it, every V# range of the dispatch is made readable through the page table (Kyty may bind a streamed copy).
- The translated program's own push constants (112 of the layout's 128 bytes): page table, fault buffer, user SGPRs,
  workgroup id enables; or a table of user data per workgroup (one guest dispatch per workgroup, for batching).
- Bypass (Kyty clone, `KYTY_TRANSLATED_BYPASS=1` with batch mode): a dispatch of a program with a `<name>.bypass` is
  batched before any of Kyty's preparation (Kyty's execute thread is the frame's bottleneck). The host then does
  Kyty's memory work for the dispatch itself, at take time so that the bookkeeping keeps the guest order: every
  range the dispatch reads is registered and synced, every range it writes too and is then marked GPU-written in
  the open tick (marks at flush time, or a generation-gated full sync instead of per-dispatch syncs, broke the cloth;
  marking a whole V# whose range also holds CPU-owned data the program does not write broke other rendering). The
  ranges: `read` / `write <sgpr> <o1> ... <on>` (p = the user pointer, p = *(p + o) for each offset but the last,
  the V# at p + on), derived by `store_vsharps` (reaching definitions of the SGPRs: each SGPR of the V# reached by one
  `s_load` / `s_buffer_load` with a constant offset, whose base is again such a chain) for a program whose loads and
  stores all have such chains; or `walker cloth 0|1`, the host's exact walker of the cloth solver (collider sets
  reached at run-time offsets, palette writes only at the entries it writes). `build.py` writes the chains with
  `SHADER_SR_BYPASS=1` (opt-in: whole-V# write marks), `bypass_decl.py` a declaration for a native replacement.

### The emulator module's own interface (`--kyty <record>`, compute)

Instead of the page table, a translation can declare the interface of the emulator's module for the same program
(one module per resource specialisation; `kyty_if.py` reads the module's record): the buffers as the module's array of
storage buffers, the dwords of the scalar loads as the block of "flattened" words the emulator fills on the CPU for
every dispatch, and the push data (per buffer: byte offset of its first byte in the bound range, size, stride). The
emulator then binds everything as for its own module, and the translation can replace that module one to one.
- an `s_load` of a V# becomes a handle (buffer index, offset, stride, size from the push data); a plain scalar load
  reads its flattened word; a pointer that is only followed reads nothing; a dword without a slot that the program
  never reads again (`sgpr_live_out`: a wide load of which a few dwords are used) needs no value;
- a buffer access is addressed as the emulator's modules address it: offset of the buffer + stride x index + offset,
  no check against the buffer's size (the device's robust access covers the bound range);
- `s_buffer_load`, dword by dword as the emulator's module: a dword the plan reads on the CPU (a `ReadConstBuffer`
  read; found by the value numbers of the V#'s registers, so register moves do not matter) comes from the flattened
  block; the others of the same load are read in the shader: index = (offset >> 2) + (constant >> 2), through the
  buffer's uniform view while the element is below 16,384 and 0 at or beyond size >> 2, else through the storage view;
- a V# the program takes from a table at a run-time offset (the plan's "indirect" sources): the emulator finds the
  buffer on the CPU and binds it like any other; the record names every buffer's first use, and an access whose V#
  registers have the value numbers of that first use goes to that buffer (`kyty_if.BufferMap`; the handle then comes
  from the record, not from the registers). An access through a table V# that fits no buffer of the record is read
  by guest address (below); one whose table field has SEVERAL buffers in the record is picked by the emulator's
  module at run time from a mapping in the flattened block: not built yet (the record has to say where the mapping
  is);
- a descriptor word the program also computes with (the element count): the register holds the number from the
  word's own flattened word, as in the emulator's module, and the accesses through that V# take their buffer by first
  use;
- images and samplers by the record's bindings; images of the emulator's image heap (a T# taken from a table) as the
  emulator's module reads them: {slot count, address of the slots} in the flattened block, key = byte offset of the
  T# in its table, slot = element of the heap and kind, each kind from its typed array with the sampler variant of its
  numeric class;
- a buffer the record lists as not live is dead code in that module (the emulator specialises a module on the scalar
  loads it only tests for zero): reads through it give 0;
- a buffer of the record that the module does not bind at all (descriptor index -1: a null descriptor the module is
  specialised on, or a table of descriptors the emulator resolves on the CPU): its handle is 0 and a load through it
  gives 0;
- an EMPTY buffer: specialised stride 0 and a descriptor the program takes from a table at run time. The emulator's
  module makes no access through it (a load gives 0, a store does nothing), although the record lists it as written
  and live with a slot of its own. The translation stored through that slot at first: the use check showed "the
  candidate writes element 2, the emulator's module does not" in eight new modules before any was run;
- not there yet: buffers picked at run time from a table (above), stores and atomics by guest address, 16-bit
  formatted loads by guest address, heap images whose T# does not come from a table, indexed samplers, GDS.

#### Reads by guest address

What the emulator's plan cannot bind or flatten, its module reads through its page table: one device address per
16 KiB guest page (0: the page is not cached on the GPU) in one bound buffer, and a second buffer with a fault bitmap
(a read of a missing page gives 0 and sets the page's bit; the emulator caches the page after the submit) and a use
bitmap (every page read is marked, so the cache keeps it). Every program the mode could not build before had such
reads (the record's `uses_dma`); none of the others has. The translation declares the same two bindings and reads
the same way, statement for statement from the emulator's own lowering (the source of its SPIR-V emitter is the
specification here, not the hardware: the two modules must read the same bytes under the same bounds):
- `s_load` with a register offset (a table indexed at run time): address = pointer + (offset & ~3) + (constant & ~3),
  the pointer's low word & ~3. The pointer must be a value at run time: a user data pair the module gets as values,
  or a loaded pointer whose two dwords the plan flattens (the emulator's module takes it from the same two words);
- a buffer access through a V# that is four run-time numbers (the emulator's "indirect buffer"): base from word 0
  and 16 bits of word 1, stride and swizzle from word 1, records from word 2, format (0: no access), index stride,
  add-thread-id and the bounds mode from word 3; raw loads of 1 to 4 dwords, 8 and 16 bits, and formatted loads
  whose format is decoded at run time from a table of the 78 buffer formats (selector per output component: zero,
  one, or a component of the element; UNORM / SNORM by a float division as the emulator does it);
- `s_buffer_load` through such a V#: inside while the dword ends at or before max(stride, 1) x records;
- `global_load_*` (an array in the tables indexed per lane): base pair + offset + constant at any byte alignment,
  one load per dword: the dword that holds the first byte and, when the value runs into the next dword, that one
  too (looked up again when it lies on the next page). The base must be a user data pair the module gets as values.
Which accesses: those that fit no buffer of the record, when every word of the V# is a value the translation really
loaded (a flattened word, a table dword read in the shader, a load by address: `kyty_real_dwords`), never a handle
or a pointer the emulator only follows. Before, such an access went through the handle arithmetic with descriptor
words in place of a handle; only programs that did not build for other reasons had one.

The helpers are long and a program calls them hundreds of times. GLSL cannot say "do not inline", and `spirv-opt -O`
inlines every call: one module came out with 254,624 instructions where the emulator's has 28,297.
`spvnoinline.py` sets DontInline on the helpers in the compiler's output before the optimiser runs (37,785 then:
the rest is the calls' argument copies, which only inlining removes; the driver inlines as it likes anyway).

A static cross-check for these modules (beside the interface and use checks; `dmacount.py <program.comp>
<emulator.spv>`): the number of places that read by address must be the emulator module's own: its calls of the per-access functions and of the page-table dword load
from the program's body. 21 of 23 such modules agree to the call (462, 387, 153, 75, 31, 29 buffer accesses; 3 to 16
scalar dwords); the two that do not are programs where the emulator reads flattened words with a run-time index
instead, and are left out.

Every translated loop counts its back edges and ends after `LOOP_LIMIT` (65,536) iterations: a translation that
would spin gives wrong results instead of hanging the GPU (Xid 109, context switch timeout).

LDS is a `shared` array of the guest LDS size.

Candidates for the comparison on the GPU are picked by a list, not by "it built": per module the class (buffers
only, images, reads by address) and a status from the static checks: the use check OK or explained (push words; a
buffer only the emulator reads where the build log says the translation embeds a code table for that element), the
by-address call counts equal, no exchange behind a condition. Anything else is "look", with the reason, and is read
before it is explained away: the empty buffers above were found that way.

## Exactness

- Float mode: guest code leans on infinity and NaN (`0x7f800000 * |x|` with clamp as "x != 0", NaN-aware min/max).
  A module without `OpExecutionMode SignedZeroInfNanPreserve 32` lets the driver assume there are none, and the result
  then depends on the optimiser (seen: a value unchanged with the raw module, wrong with the optimised one). The
  emulator's own modules carry the mode; `spvfloat.py` adds the capability and the mode to a compiled module
  (`build.py` with `SHADER_SR_FLOAT_CONTROLS=1`; off by default so older sets rebuild bit-identically).
- `v_mad_f32` / `v_mac_f32` are unfused; the translation keeps multiply and add separate (`precise`).
- Bit for bit against the emulator's module means the emulator's FORMS, not forms that are equal in value on ordinary
  numbers. Read from its emitters and mirrored (`prelude.py`, "float forms as the emulator emits them"):
  min / max / min3 / max3 / med3 are a select chain (rhs NaN gives lhs; two zeros give the OR / AND of the bits),
  not GLSL min / max; a denormal operand is a signed zero for sqrt, rsq, rcp, log2 and - in compute - for both
  operands of a float compare (a constant, or a register that a plain move just loaded with a constant, is flushed
  when translating); the clamp modifier and float -> int go through NClamp; `v_fract_f32` is fract and a select;
  float -> half is PackHalf2x16; float atomics on buffers and LDS replace by the emulator's key order.
- NoContraction marks are the emulator's, no more and no less (`nocontract.py`, on the optimised module): an add
  or subtract with an operand that comes from a product (an OpFMul result, through negate / bitcast / select /
  phi), the product and sum of `v_mad_f32` (the helper's `precise`), and every Fma (GLSL may split an fma that is
  not precise). NO plain multiply and NO division is marked. A device compiles an unmarked multiply chain its own
  way (`c1 * (c2 * x)` as `(c1 * c2) * x`, `x / const` as a multiply), and it must have the same freedom in both
  modules to give the same bits: with every float operation marked, five programs differed from the emulator's
  module by 1 to 41 units in the last place in some dispatches, and one emitted a particle the other did not. GLSL has no NClamp / NMin / NMax:
  `nocontract.py` turns the FClamp inside the helper `nclamp_f32` (FMin / FMax inside `nmin_f16` / `nmax_f16`) into
  them while the helper still exists (before the optimiser inlines it). Helpers select with `mix(a, b, bool)`: a
  `?:` whose operand is an expression compiles to a branch and a phi, which made modules a quarter longer.
- A float constant that the emulator computes in float must be written as its bits: GLSL folds a constant
  expression in double (`1.0 / 1.055` is 0x3f72a76e; the emulator's `1.0f / 1.055f` is 0x3f72a76f).
- A constant operand of a 16-bit float instruction is a 32-bit word whose halves the instruction picks, as a
  register's: an inline float constant is its half-float value in the LOW half and zero above. The compiler writes
  `v_pk_fma_f16 d, 1.0, x, 1.0 op_sel:[0,0,1] op_sel_hi:[0,1,1]` for x * 1.0 + 0.0 (the addend is the HIGH half).
- A half-float add / sub / mul / fma / min / max is native f16 only without a result modifier; with clamp or a
  scale each operand becomes an f32, the operation runs in f32, the modifiers apply, one PackHalf2x16 makes the
  result (the emulator's non-native path).
- An R8G8 sRGB image is decoded in the shader where the device has no filtered sRGB view of that format (the
  emulator's module then holds the curve; an R8 sRGB image had a view on the device used here).
- f16 operands (`op_sel`, `v_fma_mix_f32`), SDWA selects and modifiers, `clamp`, `omod`, legacy multiplies,
  `v_sin/v_cos` in revolutions, `v_exp/v_log` base 2, `v_rcp/v_rsq` (approximations; denormal handling as the
  emulation does it).
- doubles (a VGPR pair): `v_cvt_f64_i32`, `v_rcp_f64` (1.0 / x), `v_mul_f64` / `v_add_f64` (not fused), `v_fma_f64`,
  `v_cvt_f32_f64` (a finite value beyond the float range gives +-FLT_MAX, a denormal result a signed zero): the
  compiler's exact integer division. A negated register pair (`-v[1:2]`) is an operand, not a `key:value` modifier.
- `s_wqm_b64` in a compute program: quads are runs of four lanes (four threads of one subgroup: a ballot inside the
  subgroup). `s_bitset0_b64` / `s_bitset1_b64` on a lane mask (the scan `s_ff1_i32_b64 i, m; s_bitset0_b64 m, i`):
  the thread whose lane it is clears / sets its own bit. `ds_or_b64` / `ds_and_b64` / `ds_xor_b64`: two atomics.
- `image_load_mip` on a sampled image: a fetch at the level the address carries behind the coordinates.
- llvm-mc must decode as `gfx1013`: as `gfx1030` it rejects `v_mad_f32`/`v_mac_f32` and mis-decodes the following
  dword. It prints `v_fma_mix` literals truncated to 16 bits, so literals are taken from the raw bytes.

## Validation

Check mode (Kyty clone, `translatedShaders.cpp`, `KYTY_TRANSLATED_DIR=<dir>`, `KYTY_TRANSLATED_MODE=check`): one
dispatch in N of each translated program runs the translated program first, its outputs are copied away and the
inputs restored, then Kyty's program runs on the same inputs (the game keeps its results). `compare.comp` counts the
output dwords that differ and those beyond 1e-3 relative (as floats; bitwise for other values) and reports the first
of each. `KYTY_TRANSLATED_MODE=replace` runs only the translated program. A translation is used only for a dispatch
whose guest code matches its `.code` file byte for byte (`build.py` writes `<name>.spv` and `<name>.code`).

The exec guards a VGPR write may lose (`exec_guards_needed`: no lane that is inactive at the write reads the old
value) take an instruction's reads from its operands AND from its emitted statements: a write of the low 16 bits
keeps the rest of the register (`v_cvt_f16_f32`), which no operand shows.

An offline checker for the exact mode's decisions (`wavesim.py`, no GPU): the emitted statements of a program are
run on made-up data two ways at once: as ONE wave (one control flow, scalars held once, lane masks as 64-bit
numbers, lane statements for the active lanes, wave operations by their hardware meaning) and as 64 threads with
the translator's decisions (branches by the thread's own lane: a thread that leaves waits where the wave comes out;
writes whose guard was dropped done by inactive threads too; uniform values from the thread's shadows). Values are
uninterpreted: a statement's result is a hash of what it reads, a compare a random bit of it; only copies, the lane
mask logic, exec and the wave operations are real, so a run takes ways no real input may take and a difference is a
hole in an analysis' claim. It reports a wave operation while a thread is away, a wrong bit or value brought to an
exchange, a thread's own branch decision that is not the wave's, a store that differs, a served read that is not
the first active lane's value. It found the two scalar-state errors above, the guard error, a shadow statement
placed behind an instruction that overwrites its operand, the 64-bit compare and the half of a mask left behind; a
statement form it does not know is listed, not passed. One error showed in one run of eight of one program: more
runs find more, and a clean sweep is evidence, not proof. For a spill copy it also holds the hardware's lane beside
the copy and reports a read where the two differ.

What the runs cannot see is the exchange protocol itself: the model's threads meet at every wave operation by
construction. The lone exchange of `v_writelane` above passed 5,232 clean runs and was found by the compare on the
GPU (the emulator's module and the candidate on the same inputs, outputs compared). The checker now reads the
statements' text for it (`cond-exchange`; `--static` runs only this): an exchange call behind an `if`, inside a
`?:`, behind `&&` / `||`, or in a statement the emitter puts under the exec guard. `exchscan.py <program.comp>...`
does the same scan over the finished program text (so it covers what the later passes write), and lists the line
that opens every block around an exchange: each must be a decision all threads share (a vote, a scalar of the
wave, a wave loop). Over one set of 503 programs it flags the five with the spill of a mask and nothing else.

For the emulator-interface mode two static checks run before any module is compared on the GPU. The interface check:
the candidate declares a subset of the emulator module's bindings with the same types (its pipeline gets that module's
layout; a mismatch is undefined behaviour, not an error). The use check: what each of the two modules reaches through
the interface, from their SPIR-V: flattened words (by the plan's path, so the two words the emulator fills from one
guest dword count once; the emulator's uniform view of the flattened block included), elements of the buffer array
read and written, words of the uniform buffers, push words, images, heap arrays, samplers. The sets a candidate
writes must equal the emulator module's, and it must read nothing the emulator's module does not read; what may
differ is size words in the push data (the two check bounds in different places). This check found a wrong value
(a lane-mask kind that survived a wide scalar load into a later register pair) and two places where the candidate
took a number from the wrong source, in modules that compiled and passed the interface check.

### What the first whole-set compare in the running game found

About 120 buffer-only modules that had passed every static check went through the compare on the GPU (candidate and
emulator module on the same inputs of a sampled dispatch, outputs compared bit for bit). A fifth differed. The
causes, each fixed and confirmed by the same compare:

- **Build order.** `spirv-opt -O` ran before the SignedZeroInfNanPreserve capability went on, and without it the
  optimiser folds float arithmetic by its own rules: `((c * x) * (c * x)) * 2` became `(x * x) * (2 c c)`,
  `c * a + (-c) * b` became `c * (a - b)`: one to thirty units in the last place. The capability now goes on the
  raw module (with it spirv-opt folds no float arithmetic at all), then the optimiser runs, then the
  NoContraction marks go on.
- **Too many marks.** See "NoContraction marks are the emulator's" above: the build marked every float operation,
  the emulator leaves plain multiplies to the device.
- **16-bit data forms of formatted buffer accesses** (`buffer_load_format_d16_*`, `buffer_store_format_d16_*`) were
  translated as the 32-bit forms. They are two 16-bit values per register: a load saturates integers and packs the
  others with PackHalf2x16, and an odd count keeps the high half of the last register; a store takes the data
  apart first. A `d16_hi` form is the high half of the register.
- **Bounds of a formatted access** are those of the element: the storage element of its last byte must lie in the
  buffer, counted in the view of the component size. A test that took four bytes for every format read 0 for the
  last one to three small elements of a buffer.
- **16- / 8-bit loads** go through 16- / 8-bit views of the buffer, as the emulator's module: a dword view ends
  before the last 16-bit word of a buffer whose size is 2 mod 4 (an index buffer with an odd number of indices
  lost its last index).
- **A formatted store** writes every component of the format (one the instruction does not give is 0) and
  saturates a signed integer.
- **Not a module's fault:** a program whose workgroups each add a block of records with ONE atomic add (the
  compiler's atomic optimiser: the first active lane adds the wave's count, the lanes take base + prefix) gives the
  blocks in the order the workgroups reach the add, which differs between two modules of one program. The compare
  got a mode that runs both modules one workgroup at a time, in order; with it these programs compare equal. A
  program whose emulator module differs from itself in that mode cannot be judged by a bit compare.

Formatted buffer accesses are specialised on the buffer's format and swizzle (`kfmt.py`): the emulator's module is
(the record names both), and with a run-time decode a module with such accesses was a fifth to a half longer than
the emulator's.

Two more static checks came out of it, both a comparison of KINDS between the candidate's and the emulator's SPIR-V
(counts differ for honest reasons: a split wave has every lane instruction twice, both sides merge equal
expressions their own way): `floatcount.py` (rounding and special-value operations: Sqrt, InverseSqrt, Sin, Cos,
Exp2, Log2, Fract, Fma, NClamp, NMin / NMax, PackHalf2x16, Pow, division) and `imgcount.py` (image instructions
and their operands). A kind one module has and the other has not at all is a form that is not mirrored: this
found the half-float clamp, the missing sRGB decode and the run-time format decode before any of them reached the
GPU. And the lesson the other way: every one of the causes above sat in modules the static checks called clean.

`imgcount.py` also found, before any module with images ran: a sample with a texel offset (`image_sample_*_o`,
6-bit signed fields of a register) was always written with a computed offset, which is the `Offset` image operand
(`GL_EXT_texture_offset_non_const`; on anything but a gather it needs VK_KHR_maintenance8). Where the register
holds a constant the emulator's module has `ConstOffset` with a constant vector. Now the translator writes literal
fields when the register's last write is a move of a constant under the same EXEC, and `spvconstoffset.py`
(a build step on the optimised module) evaluates what only the optimiser can see as constant - spirv-opt does not
fold a bit field extract of a constant. A truly computed offset keeps the `Offset` operand, as in the emulator.

Two more findings of the same night came from programs the compare called different in a few dispatches only.

- **The compare itself.** A check prepares the dispatch twice, once per run, and each preparation uploads what the
  guest CPU wrote to the bound buffers since the last one - while the game is already building its next frame. So
  the second run could read other inputs than the first: "the first run emits a particle, the second does not",
  also with ONE module in both runs. The compare now copies every bound buffer range before the first run and
  gives the second run those contents (and reports a check whose inputs had changed). Four programs that could
  "not be judged" compare equal with it. Lesson: when a module differs from itself, look at the harness before
  calling the program racy.
- **Lane mask or number, by control flow.** A scalar register pair that holds a lane mask is kept as the thread's
  own bits, one that holds a number as the number; which of the two a register is was tracked in program order.
  Behind a branch around a block that is wrong: the block may leave a mask (a saved EXEC) in a register that
  holds a number (a loaded base index) on the path that jumps over it. The code behind the block then read the
  number as a mask's ballot: records went to `count + lane` instead of `base + count + lane`, right whenever the
  base was 0. Now every instruction starts from the kinds its predecessors in the control flow graph leave. A
  register that is live with two kinds at a join has no translation yet (the module is not built); nineteen
  programs have one (VCC set by a compare on one path and by a scalar instruction on the other).

A limit of the compare, to be said with every verdict: it samples. A module that differs in one dispatch of
seventy (seen: a particle program whose emit test sits on a last-bit boundary) passes eight clean checks
more often than not. "Clean at n" means no difference was seen in n sampled dispatches, no more.
A check result holds for the BYTES that were compared; a change of the translator or of the build that alters a
module's bytes puts it back in the queue.

### Later fixes, each found by the in-game compare or by a check that followed it

- **Kinds at joins.** A scalar register can hold a number on one path and a lane mask (the thread's own bit) on
  another. Where such paths meet and the merged value is read, the number gets the lane-mask form at its
  definition, and a reader that wants the number takes it from the wave's ballot. Scalar-memory offsets are always
  read as numbers this way: one program used the condition register for a record offset inside a loop where it
  also held a mask, and fetched its descriptors from record 0.
- **16-bit floats as the emulator marks them.** Every native f16 add, subtract, multiply and fma carries
  NoContraction, the module declares SignedZeroInfNanPreserve for 16 bits, and f16 operands are reinterpreted bits
  (no conversion through f32). Packed f16 vector instructions follow the emulator's lowering.
- **NaN lanes in float min / max reductions.** The hardware's v_min / v_max drop a NaN operand; a reduction across
  lanes must do the same (some programs keep dead elements as NaN and rely on it).
- **Formatted loads and stores as straight code** (no per-component loops, no local arrays), helpers built from
  selects instead of branches (GLSL `a ? b : c` and `a && b` with non-trivial operands compile to branch + phi),
  one helper per component count, and a per-thread cache of the last two pages of the by-address page table.
- **One descriptor loaded at two places.** The emulator keeps a buffer per load place of its static walk, so a
  descriptor the program loads twice from the same address is two buffers of the record with equal register
  values. An access takes the buffer whose first use read its descriptor from the same load instructions.

## Loops whose lanes do not talk (`perlane.py`)

In exact wave mode every wave operation is an exchange through shared memory with a workgroup barrier. A wave loop
whose round only asks "is any lane still in?" (a search over a list in which every lane looks for its own first
hit) pays several exchanges per round although its lanes never exchange data. `perlane.py` (a pass on the GLSL text
before glslc; the header lists its obligations) runs such named loops per lane: every thread runs its own copy while
its own exec bit is set, all statements unchanged. Measured on two search-heavy programs: only 6-11 % faster - the
barriers were not the cost; the round's dependent loads were (an index load by guest address, then the loads that
depend on it), the same entry for every lane. The second part of the pass computes those round-uniform values for a
chunk of rounds in parallel into a small shared table and lets each lane walk the table: about 8x faster per
dispatch, bit-exact in the in-game compare.

A lesson from measuring it: the emulator compiles a pipeline in two stages, a quick build first and the driver's full
compile in the background. For these large translated modules the full compile took 9-12 minutes, so every frame
measurement taken in a short run measured the quick build - and lost frame time (first with the whole list in a 36 KiB
table, then with chunks of 64 rounds in 2.3 KiB, about the emulator module's own shared memory; the chunked form was
kept). Swapping the emulator's own SPIR-V through the same path cost nothing (it was cached). With the full pipeline
cached the chunked form gained 1.45 ms per frame. So a new module gets its full pipeline compiled and cached (one run
that compiles it in place) before any timing.

The driver's compile time follows the code the module hands it. With the formatted by-address load helper inlined at
every call site, the full compile of these two modules took 531 and 688 s; with the helper left a function
(spvnoinline.py keeps it out of spirv-opt's inliner) it took 200 and 258 s, and the frame was the same or 0.45 ms
better. So the by-address helpers stay functions.

## Order

1. The cloth solver's 64-thread variant (one wave, no barriers): translator core, lane-local and wave-coupled
   regions, the wave reduction, LDS, the guest address table, driver statistics, A/B.
2. Its 512/1024-thread variants (several waves, `s_barrier`, global scratch memory).
3. The other large compute shaders of the frame (global illumination, particles, lighting), then all compute shaders.
4. Vertex and pixel shaders.

## Native programs

`native.py` builds a hand-written GLSL replacement of a guest program on the same runtime (prelude: guest memory
through the page table, V# decoding, batched user data). It drops in where the translation would (`<name>.spv`
next to `<name>.code`). `native/cloth.glsl` is the first one: the 1024-thread cloth solver, rewritten operation for
operation (every multiply and add rounded alone, `fma` where the guest fuses), with NVIDIA-native threads (one cloth
instance per workgroup, subgroups of 32, no guest-wave emulation). Its binary is ~470 KB instead of ~1.8 MB, and the
largest instance of a frame runs in 0.68 ms instead of 3.1 ms.

`clothbench.cpp` replays one captured frame (`hooks` `SRH_CLOTH_CAPTURE`) through any set of programs and compares
the memory afterwards. Two things limit an exact comparison and have switches:
- instances of one phase share memory and constraint groups share vertices, so the guest itself is order dependent:
  `CLOTHBENCH_SERIAL=1` runs one instance at a time, and a capture can be made race free (no shared vertices);
- the driver compiles `sin` differently per shader: `SHADER_SR_SOFT_SIN=1` builds both with the same software sin.
With both, the native solver is bit-identical to the translation on a whole frame. `SHADER_SR_STOP_AT=<pc>` ends a
translation at a barrier, to compare intermediate states.

## Graphics stages

gcn2glsl.py `--stage vs|ps --gres <STAGE>_<hash>_<id>.gres` translates a vertex or pixel program against one of the
emulator's graphics modules (Kyty's graphics plug-in: KYTY_GRAPHICS_DUMP records the module's interface,
KYTY_GRAPHICS_TRANSLATED swaps the module for `<STAGE>_<hash>_<id>.spv`). gfx.py reads the record and the module's
SPIR-V (input/output locations, types, interpolation decorations, builtins).

- One guest lane per invocation (no lane pairs, LMASK = 1u); the host subgroup is the wave for the cross-lane
  instructions.
- Memory as in the compute translations: guest addresses through the BDA page table, the user SGPRs from the push block
  at byte 128 (geometry stage from s[user_data_base]), the s_load chains optionally from a per-draw ScalarTable
  (`.reach` next to the .spv; push bytes 240 pixel / 248 geometry).
- Vertex (NGG) programs: s2 / s3 as the emulator sets them (all lanes vertices and primitives), v5 / v8 = vertex /
  instance index; the fetch is the guest's own (its V#s through the page table); exp prim is dropped, exp pos0 /
  param<n> write gl_Position (with the emulator's clip distance for a vertex at the origin) and the module's outputs.
- Pixel programs: v_interp_p2 reads the module's interpolated input (p1 nothing), v_interp_mov its interpolation
  parameter (per-vertex inputs through gl_BaryCoordEXT, as the emulator does); exec starts as the live mask, s_wqm is a
  quad OR; exp mrt<n> converts per the target's export format into the module's output type; the vm export's exec is
  the pixel's valid mask (discard at the end); the kill block after the main s_endpgm is decoded.
- Images bind as the module's (vk_binding per image, the stage's sampler binding).

Validation: in-game screenshot comparison against the emulator's own modules (control-vs-control noise band).
