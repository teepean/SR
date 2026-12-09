#!/usr/bin/env python3
# gcn2glsl.py <code.bin> <out.comp> [--threads N] [--lds-bytes N] [--user-sgprs N] [--tgid-sgpr N]
#
# Static recompilation of a PS5 GPU (gfx1013, wave64) compute shader into a GLSL compute shader for NVIDIA GPUs:
# one guest lane = one thread (see DESIGN.md). This first version covers the instruction set of the cloth solver
# shaders; unknown instructions are reported.
#
# Execution model of the generated code
# - VGPRs: uint V[n] per thread; SGPRs: uint S[128] per thread (wave-uniform values computed redundantly).
# - exec: the thread's own lane bit (bool EX). SGPR pairs holding lane masks keep the thread's bit in the low
#   register (0/1) and 0 in the high one; a mask read as data needs the wave's ballot (reported).
# - VALU instructions are predicated by EX (if (EX) ...), which NVIDIA compiles to predicated instructions.
# - Control flow: forward branches set a per-thread flag that guards the instructions up to the target; backward
#   branches are loops. Branches on exec/vcc decide per thread (the thread's own lane), except where the analysis
#   marks them wave-coupled (then the wave's decision is computed with a ballot over the 64 threads of the wave).
# - Memory: guest addresses are translated through a range table (push constant) to buffer device addresses.

import argparse
import os
import collections
import re
import struct
import sys

import gcnisa
import images
import kfmt
import kyty_if

WAVE = 64


def const16_word(o):
    """the 32-bit word of a constant operand of a 16-bit instruction, whose halves the instruction picks: an inline
    float constant is its half-float value in the low half and zero above (the emulator's Read16LaneBits: sign, and
    the exponent rebased; 1 / (2 pi) is 0x3118), an inline integer or a literal is the word itself"""
    if o.text in gcnisa.INLINE_FLOATS:
        v = gcnisa.INLINE_FLOATS[o.text]
        return 0x3118 if v == 0x3e22f983 else ((v >> 16) & 0x8000) | ((((v >> 23) & 0xff) - 112) << 10)
    return o.value & 0xffffffff


def f32const(bits):
    return 'uintBitsToFloat(0x%08xu)' % (bits & 0xffffffff)


class KindMap(dict):
    """the kinds of the SGPR pairs ('mask' / 'value') at the instruction being translated. A pair whose reaching
    definitions disagree - a lane mask on one path, a number on another - is 'conflict': a read of it is recorded
    (the translation is then unhandled) and answered as 'value'"""

    def __init__(self, owner):
        dict.__init__(self)
        self.owner = owner

    def get(self, key, default=None):
        v = dict.get(self, key, default)
        if v == 'conflict':
            inst = self.owner.cur_inst
            self.owner.kind_conflicts.add((inst.off if inst is not None else -1, key))
            return 'value'
        return v


class KindRestart(Exception):
    """pass 1 found numbers that meet a lane mask at a join: translate again with those definitions turned into
    the mask form (coerce: set of (instruction offset, even SGPR index))"""

    def __init__(self, coerce):
        Exception.__init__(self, 'kind restart')
        self.coerce = set(coerce)


class Translator:
    def __init__(self, insts, threads, lds_bytes, user_sgprs, tgid_sgpr):
        self.insts = insts
        self.threads = threads
        self.lds_dwords = max(1, (lds_bytes + 3) // 4)
        self.user_sgprs = user_sgprs
        self.readfirst_offs = set()
        self.tgid_sgpr = tgid_sgpr
        self.unknown = collections.Counter()
        self.notes = []
        # SGPR index (even) -> 'mask' / 'value': the definition that reaches the instruction being translated
        # (pass 1 sets it from the instruction's predecessors in the control flow graph)
        self.mask_kind = KindMap(self)
        self.kind_conflicts = set()
        self.max_v = 0
        self.lines = []
        self.wave_branches = set()   # offsets of branches that need the wave's decision
        self.used_s, self.used_v = set(range(16)), {0}
        self.ballot_uses = set()     # offsets of instructions reading a lane mask as data
        self.cur_inst = None         # the instruction being translated
        self.counts = {}             # what -> number of uses, reported as notes
        self.mask_reads = []         # its SGPR pairs (even index) that hold a lane mask and are read as a number
        # lane pairs: a host thread runs guest lanes j (half 0) and j + 32 (half 1); per-lane instructions are
        # translated once per half (h = 0/1: VGPR v<n>_<h>, exec bit EX -> EXB<h>, lane bit B = 1 << h), scalar ones
        # once (h = None: a lane mask is the thread's two bits, exec is EXM)
        self.h = None
        # graphics stages (vs, ps): one guest lane per invocation (half 0 only, LMASK = 1u); the host subgroup is the
        # wave for the cross-lane instructions
        self.stage = 'cs'
        self.halves = (0, 1)
        self.gfx = None          # graphics: gfx.Interface of the module (Kyty's record)
        # compute with the emulator module's own interface (--kyty, kyty_if.Record): the scalar loads read the
        # module's flattened words, V#s are handles of the module's buffers
        self.kyty = None
        self.kyty_bases = []     # guest address of every scalar_reach node in the recorded dispatch
        self.kyty_slots = {}     # guest address of a plain scalar load dword -> its flattened word
        self.param_outputs = set()  # graphics: (parameter, location) of the exported parameters
        self.ps_inputs = {}      # pixel stage: spirv location -> Kyty's input (interface info) the program reads
        self.ps_outputs = {}     # pixel stage: MRT -> Kyty's output (interface info) the program writes
        self.ps_depth = False
        self.heap_addrs = set()  # s_load offsets whose T# address a heap image lookup reads (TADDR_<off>)
        self.fetch_map = {}      # vertex stage: embedded fetch instruction offset -> attribute (embedded_fetches)
        self.vs_inputs = {}      # vertex stage: attribute -> (location, interface info) of Kyty's vertex inputs read
        self.vgpr_limit = 1      # one past the highest VGPR the program names (relative accesses stay below it)
        self.images = None

    # ------------------------------------------------------------------------------------------------ operands
    def note_reg(self, o):
        if o.kind == 'reg' and o.file == 'v':
            self.max_v = max(self.max_v, o.first + o.count)

    def reg(self, o, i=0):
        self.note_reg(o)
        n = o.first + i
        if o.file == 's':
            if n in (126, 127):
                # exec lives in EXM (the thread's lane bits); a handler that asks for it as a plain scalar variable
                # would read or write a dead variable: report it (never silently)
                self.unknown['exec as a plain scalar in %s' % getattr(self, 'cur_text', '?')] += 1
            self.used_s.add(n)
            return 's%d' % n
        if self.h is None:
            raise ValueError('VGPR in a scalar instruction: %r' % o)
        self.used_v.add(n)
        return 'v%d_%d' % (n, self.h)

    def vname(self, o, i, h):
        """a VGPR of either half (for the scalar instructions that read lanes: readlane, readfirstlane)"""
        self.note_reg(o)
        self.used_v.add(o.first + i)
        return 'v%d_%d' % (o.first + i, h if h in self.halves else self.halves[0])

    def lane_bit_const(self):
        return '%du' % (1 << self.h)

    def src_u32(self, o, i=0):
        """32-bit source bits as uint (no modifiers)"""
        if o.kind == 'const':
            return '0x%08xu' % o.value
        if o.kind == 'reg':
            if o.file == 's' and o.first + i in (126, 127):
                if self.h is None:
                    if getattr(self, 'exact_wave', False) and self.cur_inst is not None:
                        # a half of exec as a NUMBER in a scalar instruction: the wave's 64 bits (the thread holds
                        # its own bit only)
                        self.ballot_uses.add(self.cur_inst.off)
                        self.unknown_note('lane masks read as numbers (wave ballots)')
                        return 'wave_ballot2((EXM & 1u) != 0u, (EXM & 2u) != 0u).%s' % 'xy'[o.first + i - 126]
                    return 'EXM' if o.first + i == 126 else '0u'
                if getattr(self, 'exact_wave', False):
                    self.unknown_note('exec read as a value by a lane instruction (the thread\'s own bit: not the wave\'s)')
                return '(EX ? 1u : 0u)' if o.first + i == 126 else '0u'
            if o.file == 's' and self.stage == 'cs':
                m = self.mask_number(o, i)
                if m is not None:
                    return m
            return self.reg(o, i)
        if o.kind in ('null', 'off'):
            return '0u'
        if o.kind == 'scc':
            return '(SCC ? 1u : 0u)'
        raise ValueError(o)

    def mask_number(self, o, i):
        """An SGPR that holds a lane mask (a compare result, a saved exec), read as a NUMBER: scalar arithmetic on the
        mask (0 - mask to isolate the first lane, a compare with 0, a shift), or the mask moved into a VGPR. The
        register holds only the thread's own bits, so the number is the wave's ballot of them. The instructions that
        take a mask as a mask (logic on pairs, saveexec, v_cndmask, carries, v_mbcnt, s_bcnt1, s_ff1) do not come
        here: they read the register itself. Compute only: a graphics invocation is a wave of one lane. In a
        per-lane instruction the ballot is a scalar statement in front of the halves (translate). None: not a mask."""
        n = o.first + i
        even = n & ~1
        if self.cur_inst is None or self.mask_kind.get(even) != 'mask':
            return None
        self.reg(o, i)
        self.ballot_uses.add(self.cur_inst.off)
        self.unknown_note('lane masks read as numbers (wave ballots)')
        word = 'xy'[n & 1]
        if self.h is None:
            return 'wave_ballot2((s%d & 1u) != 0u, (s%d & 2u) != 0u).%s' % (even, even, word)
        if even not in self.mask_reads:
            self.mask_reads.append(even)
        return 'mkn_%x_%d_.%s' % (self.cur_inst.off, even, word)

    def unknown_note(self, what):
        self.counts[what] = self.counts.get(what, 0) + 1

    def const_in_reg(self, o):
        """the constant a register operand of the current instruction holds in every lane that is active now, or
        None. Known when the last write to it is a plain v_mov_b32 / s_mov_b32 of a constant in the same straight line
        of code: no branch target and no write to EXEC between the two (a VGPR write is under EXEC: with another
        EXEC a lane could still hold the older value)."""
        if o.kind != 'reg' or o.count != 1 or self.cur_inst is None:
            return None
        if not hasattr(self, '_const_index'):
            self._const_index = {i.off: k for k, i in enumerate(self.insts)}
            self._const_targets = set(i.target for i in self.insts if i.target is not None)
        k = self._const_index.get(self.cur_inst.off)
        if k is None:
            return None
        for j in range(k - 1, max(k - 3000, -1), -1):
            if self.insts[j + 1].off in self._const_targets:
                return None                     # a join: another path reaches the reader
            i = self.insts[j]
            if i.base.startswith('v_cmpx') or 'saveexec' in i.base or i.base == 'v_swap_b32':
                return None
            if not i.ops:
                continue
            if '_co_' in i.base and len(i.ops) > 1 and i.ops[1].kind == 'reg' and i.ops[1].file == o.file and \
                    i.ops[1].first <= o.first < i.ops[1].first + max(i.ops[1].count, 1):
                return None                     # the carry output is the second operand
            d = i.ops[0]
            if d.kind != 'reg':
                continue
            if d.file == 's' and d.first <= 127 and d.first + max(d.count, 1) > 126:
                return None                     # EXEC is written
            if d.file == o.file and d.first <= o.first < d.first + max(d.count, 1):
                src = i.ops[1] if len(i.ops) == 2 else None
                if i.base in ('v_mov_b32', 's_mov_b32') and i.encoding not in ('sdwa', 'dpp') and src is not None \
                        and src.kind == 'const' and not src.abs and not src.neg and d.count == 1:
                    return src.value & 0xffffffff
                return None
        return None

    def src_f32(self, o, inst, idx=None):
        """32-bit float source with neg/abs and SDWA select"""
        bits = self.src_u32(o)
        sel = None
        if inst.encoding == 'sdwa' and idx is not None:
            sel = inst.mods.get('src%d_sel' % idx)
        if sel and sel != 'DWORD':
            bits = self.sdwa_sel(bits, sel, o.sext)
        e = 'uintBitsToFloat(%s)' % bits
        if o.kind == 'const' and o.value == 0:
            e = '0.0'
        if o.abs:
            e = 'abs(%s)' % e
        if o.neg:
            e = '(-%s)' % e
        return e

    def sdwa_sel(self, bits, sel, sext):
        if sel == 'DWORD':
            return bits
        m = {'BYTE_0': (0, 8), 'BYTE_1': (8, 8), 'BYTE_2': (16, 8), 'BYTE_3': (24, 8), 'WORD_0': (0, 16),
             'WORD_1': (16, 16)}[sel]
        if sext:
            return 'uint(bitfieldExtract(int(%s), %d, %d))' % (bits, m[0], m[1])
        return 'bitfieldExtract(%s, %d, %d)' % (bits, m[0], m[1])

    def src_int(self, o, inst, idx=None):
        bits = self.src_u32(o)
        if inst.encoding == 'sdwa' and idx is not None:
            sel = inst.mods.get('src%d_sel' % idx, 'DWORD')
            bits = self.sdwa_sel(bits, sel, o.sext)
        elif o.sext:
            bits = 'uint(int(%s))' % bits
        # input modifiers on a 32-bit operand of a bit-moving instruction (v_cndmask_b32 VOP3 / SDWA: LLVM's select of
        # -x / |x|) act on the sign bit, as the float modifiers they are; not integer negation
        if o.abs:
            bits = '(%s & 0x7fffffffu)' % bits
        if o.neg:
            bits = '(%s ^ 0x80000000u)' % bits
        return bits

    def write_v_f32(self, inst, dst, expr):
        """write a float result with clamp / omod and SDWA dst_sel"""
        if 'mul' in inst.mods:
            expr = '(%s * %s.0)' % (expr, inst.mods['mul'])
        if 'div' in inst.mods:
            expr = '(%s * 0.5)' % expr if inst.mods['div'] == '2' else '(%s * 0.25)' % expr
        if inst.mods.get('clamp'):
            expr = 'sat_f32(%s)' % expr          # NClamp, as the emulator's FPSaturate32 (prelude)
        self.write_v_u32(inst, dst, 'floatBitsToUint(%s)' % expr)

    def write_v_u32(self, inst, dst, expr):
        target = self.reg(dst)
        sel = inst.mods.get('dst_sel', 'DWORD') if inst.encoding == 'sdwa' else 'DWORD'
        if sel != 'DWORD':
            m = {'BYTE_0': (0, 8), 'BYTE_1': (8, 8), 'BYTE_2': (16, 8), 'BYTE_3': (24, 8), 'WORD_0': (0, 16),
                 'WORD_1': (16, 16)}[sel]
            unused = inst.mods.get('dst_unused', 'UNUSED_PAD')
            if unused == 'UNUSED_PRESERVE':
                expr = 'bitfieldInsert(%s, %s, %d, %d)' % (target, expr, m[0], m[1])
            elif unused == 'UNUSED_SEXT':
                expr = 'uint(bitfieldExtract(int(%s) << %d, 0, 32) >> %d)' % (expr, 32 - m[0] - m[1], 32 - m[1])
            else:
                expr = '((%s & 0x%xu) << %d)' % (expr, (1 << m[1]) - 1, m[0])
        self.emit('%s = %s;' % (target, expr), valu=True)

    def emit(self, text, valu=False):
        self.cur.append((text, valu, None))

    # ------------------------------------------------------------------------------------------------ f16 helpers
    def f16_operand(self, o, half, inst):
        """operand as f16 -> float (half 0 = low, 1 = high), with neg/abs"""
        if o.kind == 'const':
            # the constant's 32-bit word (const16_word), the picked half of it as a half float
            e = 'unpackHalf2x16(0x%04xu).x' % ((const16_word(o) >> (16 * (1 if half else 0))) & 0xffff)
        else:
            e = 'unpackHalf2x16(%s).%s' % (self.src_u32(o), 'y' if half else 'x')
        if o.abs:
            e = 'abs(%s)' % e
        if o.neg:
            e = '(-%s)' % e
        return e

    # ------------------------------------------------------------------------------------------------ instructions
    LANE_PREFIXES = ('v_', 'buffer_', 'tbuffer_', 'global_', 'flat_', 'scratch_', 'ds_', 'image_', 'exp')
    CROSS_SCALAR = ('v_readlane_b32', 'v_readfirstlane_b32', 'v_writelane_b32')

    def translate(self, inst):
        self.cur_inst, self.mask_reads = inst, []
        if inst.base in ('v_mbcnt_lo_u32_b32', 'v_mbcnt_hi_u32_b32'):
            self.mbcnt_ballot(inst)
        if inst.op.startswith(self.LANE_PREFIXES) and inst.base not in self.CROSS_SCALAR:
            halves = []
            for h in self.halves:
                self.h = h
                saved, self.cur = self.cur, []
                self.translate_one(inst)
                halves.append(self.cur)
                self.cur = saved
            self.h = None
            for even in self.mask_reads:
                # a lane mask read as a number by a per-lane instruction: the wave's ballot, taken by every thread
                # in front of the per-lane statements (mask_number)
                self.cur.append(('uvec2 mkn_%x_%d_ = wave_ballot2((s%d & 1u) != 0u, (s%d & 2u) != 0u);' % (
                    inst.off, even, even, even), False, None))
            for h, items in zip(self.halves, halves):
                for item in items:
                    self.cur.append((item[0], item[1], h))
            self.trace(inst)
            return
        self.h = None
        other = self.mask_half_left(inst)
        if other is not None and not (other & 1):
            # the high register is written: the low one still holds the thread's bit behind the instruction
            self.translate_one(inst)
            self.mask_half_number(inst, other)
        else:
            if other is not None:
                self.mask_half_number(inst, other)
            self.translate_one(inst)
        self.trace(inst)

    def mask_half_left(self, inst):
        """A scalar instruction that writes one register of a pair that holds a lane mask, where the other register is
        read later: that other register, else None. (The hardware has half of the mask's number in it; the translation
        half of the thread's own form of the mask.)"""
        ops = inst.ops or []
        d = ops[0] if ops else None
        if self.stage != 'cs' or d is None or not inst.base.startswith('s_') or d.kind != 'reg' or d.file != 's' or \
                d.count != 1 or d.first >= 126 or inst.base.startswith(SALU_NO_DST):
            return None
        if self.mask_kind.get(d.first & ~1) != 'mask':
            return None
        other = d.first ^ 1
        return other if self.sgpr_read_later(inst, other) else None

    def sgpr_read_later(self, inst, reg, start=None):
        """does some way from behind `inst` read scalar register `reg` before it is written? (flow: translate_shader's
        instructions and successors; without it: yes). start: an instruction index - from that instruction on,
        itself included (is the register live there?)"""
        flow = getattr(self, 'flow', None)
        if flow is None:
            return True
        insts, succ, index = flow
        name = 's%d' % reg
        seen, work = set(), ([start] if start is not None else list(succ[index[inst.off]]))
        while work:
            k = work.pop()
            if k in seen:
                continue
            seen.add(k)
            i = insts[k]
            b, ops = i.base, i.ops or []
            co = '_co' in b
            # (operand 0 is a source for the instructions with no destination and the ones that read theirs; a
            # compare's is the mask it writes)
            first_is_source = b.startswith(SALU_NO_DST + SALU_READS_DST + ('v_cmpx',) + tuple(
                x for x in GUARD_STORE if not x.startswith('v_cmp')))
            for q, o in enumerate(ops):
                if (q == 0 and not first_is_source) or (q == 1 and co):
                    continue
                if name in o.regs():
                    return True
            if b.startswith('s_cbranch_vcc') and reg in (106, 107):
                return True
            if name in all_sgpr_defs(i) or (co and len(ops) > 1 and name in ops[1].regs()):
                continue
            work.extend(succ[k])
        return False

    def mask_half_number(self, inst, other):
        even = other & ~1
        self.used_s.add(other)
        self.used_s.add(even)
        self.ballot_uses.add(inst.off)
        self.unknown_note('halves of a lane mask given their number where the other half is written')
        self.cur.append(('s%d = wave_ballot2((s%d & 1u) != 0u, (s%d & 2u) != 0u).%s;' % (other, even, even,
                                                                                    'xy'[other & 1]), False, None))

    TRACE = set(int(x, 16) for x in __import__('os').environ.get('SHADER_SR_TRACE', '').split(',') if x)

    def trace(self, inst):
        """SHADER_SR_TRACE=<hex pc>,...: after the instruction, lane 0 of workgroup 0 records its destination
        registers in the probe slots (logged as s_load entries at address 0xffff0000_<pc>, one per dword; needs
        SHADER_SR_PROBES)"""
        if inst.off not in self.TRACE or not inst.ops or inst.ops[0].kind not in ('reg',):
            return
        d = inst.ops[0]
        for k in range(d.count):
            name = ('v%d_0' % (d.first + k)) if d.file == 'v' else ('s%d' % (d.first + k))
            self.emit('probe_sload(0xffff000000000000ul | %dul | (%dul << 32), %s);' % (inst.off, k, name))

    def translate_one(self, inst):
        op, b, ops = inst.op, inst.base, inst.ops
        self.cur_text = inst.text
        for o in ops:
            self.note_reg(o)
        if inst.encoding == 'dpp' and b not in self.DPP_AWARE:
            # a DPP form of an instruction that has no DPP handler of its own: the table operations go through the
            # generic lowering, everything else is reported. Never the plain instruction: lane i would combine its own
            # source instead of the selected lane's, a silent wrong result (found 2026-12-04: the prefix sum
            # v_add_nc_u32_dpp row_shr:1/2/4/8 came out as four doublings)
            if b == 'v_mov_b32' and len(ops) == 2:
                done = self.dpp_generic(inst, '%s', False)
            else:
                done = self.dpp_generic(inst, INT2.get(b), False) or self.dpp_generic(inst, FLOAT2.get(b), True)
            if not done:
                self.unknown['dpp form %s' % inst.text] += 1
                self.emit('/* UNHANDLED %s */' % inst.text)
            return
        handler = getattr(self, 'op_' + b, None)
        if handler is not None:
            handler(inst)
            return
        for prefix, h in (('v_cmpx_', self.op_vcmpx), ('v_cmp_', self.op_vcmp), ('s_cmp_', self.op_scmp),
                          ('s_cmpk_', self.op_scmpk), ('s_load_', self.op_sload), ('s_buffer_load_', self.op_sbufload),
                          ('buffer_load_', self.op_bufload), ('buffer_store_', self.op_bufstore),
                          ('buffer_atomic_', self.op_bufatomic), ('image_', self.op_image),
                          ('global_load_', self.op_globalload), ('ds_', self.op_ds)):
            if b.startswith(prefix):
                h(inst)
                return
        f = FLOAT2.get(b)
        if f:
            d, a, c = ops[0], ops[1], ops[2]
            self.write_v_f32(inst, d, f % (self.src_f32(a, inst, 0), self.src_f32(c, inst, 1)))
            return
        f = FLOAT1.get(b)
        if f:
            d, a = ops[0], ops[1]
            self.write_v_f32(inst, d, f % self.src_f32(a, inst, 0))
            return
        f = INT2.get(b)
        if f:
            d, a, c = ops[0], ops[1], ops[2]
            self.write_v_u32(inst, d, f % (self.src_int(a, inst, 0), self.src_int(c, inst, 1)))
            return
        f = INT3.get(b)
        if f:
            d, a, c, e = ops[0], ops[1], ops[2], ops[3]
            self.write_v_u32(inst, d, f % (self.src_int(a, inst, 0), self.src_int(c, inst, 1), self.src_int(e, inst, 2)))
            return
        if b in ('s_waitcnt', 's_waitcnt_vscnt', 's_waitcnt_vmcnt', 's_waitcnt_expcnt', 's_waitcnt_lgkmcnt', 's_nop',
                 's_inst_prefetch', 's_barrier'):   # s_barrier: barrier() in the emission
            return
        self.unknown[op] += 1
        self.emit('/* UNHANDLED %s */' % inst.text)

    # --- graphics: exports and messages
    def op_exp(self, inst):
        tgt = inst.ops[0].text
        srcs = inst.ops[1:5]
        if tgt == 'prim':
            return                   # NGG primitive export: the input assembler builds Vulkan's primitives
        if self.stage == 'ps':
            self.ps_export(inst, tgt)
            return
        if inst.mods.get('compr'):
            self.unknown['exp compr'] += 1
            return
        comps = [None if o.kind in ('off', 'null') else self.src_u32(o) for o in srcs]
        if tgt == 'pos0':
            self.emit('if (EX) { exp_pos0(uvec4(%s)); }' % ', '.join(c or '0u' for c in comps), valu=True)
            return
        if tgt.startswith('param'):
            n = int(tgt[5:])
            loc = self.gfx.param_location(n) if self.gfx is not None else None
            if loc is None:
                return               # a parameter the pixel stage does not read (not in Kyty's interface)
            self.param_outputs.add((n, loc))
            writes = ' '.join('P%d.%s = uintBitsToFloat(%s);' % (n, 'xyzw'[k], c) for k, c in enumerate(comps) if c)
            self.emit('if (EX) { %s }' % writes, valu=True)
            return
        self.unknown['exp ' + tgt] += 1

    # --- pixel stage: interpolation (Kyty: v_interp_p1 nothing, p2 = the interpolated input, mov = the input's
    # interpolation parameter), whole quad mode
    def ps_input(self, attr):
        """Kyty's pixel-stage input of guest attribute `attr`: (spirv location, interface info) or (None, None)"""
        if self.gfx is None:
            return None, None
        for d in self.gfx.inputs:
            if d.get('kind') == 'Parameter' and int(d.get('location', -1)) == attr:
                sloc = int(d.get('spirv_location', d['location']))
                return sloc, self.gfx.interface.get(('in', sloc, 0))
        return None, None

    def op_v_interp_p1_f32(self, inst):
        pass

    def op_v_interp_p2_f32(self, inst):
        d, a = inst.ops[0], inst.ops[2]
        sloc, info = self.ps_input(a.attr)
        if info is None or info['type'] != 'float' or info['n'] <= a.chan:
            self.unknown['v_interp_p2_f32 attr %d' % a.attr] += 1
            return
        c = 'xyzw'[a.chan]
        if info['array'] is not None:
            # a per-vertex input (Kyty: spirvEmitterFlow.cpp EmitPixelAttribute): flat -> the provoking vertex, else
            # the barycentric sum over the three vertices
            if 'PerVertex' not in info['decorations'] or info['array'] != 3:
                self.unknown['v_interp_p2_f32 of an input array'] += 1
                return
            desc = next((x for x in self.gfx.inputs if x.get('kind') == 'Parameter' and int(x.get('location', -1)) ==
                         a.attr), {})
            self.ps_inputs[sloc] = info
            if desc.get('flat') == '1':
                vtx = 2 if self.gfx.pixel.get('parameter_mode') == '1' else 0
                self.write_v_u32(inst, d, 'floatBitsToUint(IN%d[%d].%s)' % (sloc, vtx, c))
                return
            bary = 'gl_BaryCoordNoPerspEXT' if self.gfx.pixel.get('no_perspective') == '1' else 'gl_BaryCoordEXT'
            self.write_v_u32(inst, d, 'floatBitsToUint(IN%d[0].%s * %s.x + IN%d[1].%s * %s.y + IN%d[2].%s * %s.z)' % (
                sloc, c, bary, sloc, c, bary, sloc, c, bary))
            return
        self.ps_inputs[sloc] = info
        self.write_v_u32(inst, d, 'floatBitsToUint(IN%d.%s)' % (sloc, c))

    def op_v_interp_mov_f32(self, inst):
        # Kyty (spirvEmitterFlow.cpp EmitInterpolationParameter): an input that is not per vertex gives its value for
        # every mode; a per-vertex one gives vertex (mode + 1) % 3 (p10: 1, p20: 2, p0: 0, or the last vertex for a
        # flat p0 when the parameter mode says so), minus vertex 0 for p10 / p20 unless the input is custom
        d, p, a = inst.ops[0], inst.ops[1], inst.ops[2]
        sloc, info = self.ps_input(a.attr)
        mode = {'p10': 0, 'p20': 1, 'p0': 2}.get(p.text)
        if info is None or info['n'] <= a.chan or mode is None or info['type'] != 'float':
            self.unknown['v_interp_mov_f32 %s attr %d' % (p.text, a.attr)] += 1
            return
        self.ps_inputs[sloc] = info
        c = 'xyzw'[a.chan]
        if info['array'] is None:
            self.write_v_u32(inst, d, 'floatBitsToUint(IN%d.%s)' % (sloc, c))
            return
        if 'PerVertex' not in info['decorations'] or info['array'] != 3:
            self.unknown['v_interp_mov_f32 of an input array'] += 1
            return
        desc = next((x for x in self.gfx.inputs if x.get('kind') == 'Parameter' and int(x.get('location', -1)) ==
                     a.attr), {})
        custom = desc.get('custom') == '1'
        flat = desc.get('flat') == '1'
        vtx = (mode + 1) % 3
        if mode == 2 and flat and self.gfx.pixel.get('parameter_mode') == '1':
            vtx = 2
        e = 'IN%d[%d].%s' % (sloc, vtx, c)
        if not custom and mode < 2:
            e = '(%s - IN%d[0].%s)' % (e, sloc, c)
        self.write_v_u32(inst, d, 'floatBitsToUint(%s)' % e)

    def wqm_expr(self, bits):
        """whole quad mode of the thread's lane bit: set when any lane of the pixel quad has it"""
        return 'quad_any(%s)' % bits

    def op_s_wqm_b64(self, inst):
        d, a = inst.ops
        if self.stage == 'cs':
            # compute: quads are runs of four lanes = four threads of one subgroup
            src = self.mask_val(a)
            quad = ' | '.join('((((subgroupBallot((%s & %du) != 0u).x >> (gl_SubgroupInvocationID & ~3u)) & 0xfu) '
                              '!= 0u) ? %du : 0u)' % (src, bit, bit) for bit in (1, 2))
            if d.first == 126:
                self.emit('{ uint r_ = (%s) & LMASK; EXM = r_; SCC = r_ != 0u; }' % quad)
                return
            self.emit('{ uint r_ = (%s) & LMASK; %s = r_; %s = 0u; SCC = r_ != 0u; }' % (
                quad, self.reg(d, 0), self.reg(d, 1)))
            self.set_kind(d, 'mask')
            return
        if self.stage != 'ps':
            self.unknown['s_wqm_b64 outside the pixel stage'] += 1
            return
        e = self.wqm_expr(self.mask_val(a))
        if d.first == 126:
            self.emit('EXM = %s; SCC = EXM != 0u;' % e)
            return
        self.emit('%s = %s; %s = 0u; SCC = %s != 0u;' % (self.reg(d, 0), e, self.reg(d, 1), self.reg(d, 0)))
        self.set_kind(d, 'mask')

    def ps_export(self, inst, tgt):
        """exp mrt<n> / mrtz / null: the color outputs as Kyty declares them, converted per the target's export
        format (SPI_SHADER_COL_FORMAT); vm: the lane's exec bit is its pixel's valid mask"""
        srcs = inst.ops[1:5]
        compr = bool(inst.mods.get('compr'))
        writes = ''
        if tgt.startswith('mrt') and tgt != 'mrtz':
            n = int(tgt[3:])
            info = self.gfx.interface.get(('out', n, 0)) if self.gfx is not None else None
            mode = self.gfx.target_output_mode[n] if self.gfx is not None and n < len(self.gfx.target_output_mode) \
                else 0
            # Kyty's per-target conversion flags (CB format classes); they matter for the 16-bit exports only (the
            # 32-bit ones are raw bits into Kyty's output type)
            special = compr and any((int(self.gfx.pixel.get(k, '0'), 0) >> n) & 1
                                    for k in ('packed_unorm', 'uint', 'sint', 'round'))
            if info is not None and mode != 0:
                if special or info['array'] is not None or info['type'] not in ('float', 'uint'):
                    self.unknown['exp %s: format mode %d special' % (tgt, mode)] += 1
                    return
                if compr:
                    lo = self.src_u32(srcs[0]) if srcs[0].kind == 'reg' else '0u'
                    hi = self.src_u32(srcs[2]) if srcs[2].kind == 'reg' else '0u'
                    unpack = {4: 'unpackHalf2x16', 5: 'unpackUnorm2x16', 6: 'unpackSnorm2x16'}.get(mode)
                    if info['type'] == 'float' and unpack:
                        val = 'vec4(%s(%s), %s(%s))' % (unpack, lo, unpack, hi)
                    elif info['type'] == 'uint' and mode == 7:
                        val = 'uvec4(%s & 0xffffu, %s >> 16, %s & 0xffffu, %s >> 16)' % (lo, lo, hi, hi)
                    else:
                        self.unknown['exp %s: compressed mode %d into %s' % (tgt, mode, info['type'])] += 1
                        return
                else:
                    comps = [self.src_u32(o) if o.kind == 'reg' else '0u' for o in srcs]
                    if mode not in (1, 2, 9):
                        self.unknown['exp %s: 32-bit export mode %d' % (tgt, mode)] += 1
                        return
                    if mode == 1:
                        comps = [comps[0], '0u', '0u', '0u']
                    elif mode == 2:
                        comps = [comps[0], comps[1], '0u', '0u']
                    val = 'uvec4(%s)' % ', '.join(comps)
                    if info['type'] == 'float':
                        val = 'uintBitsToFloat(%s)' % val
                n_out = info['n']
                sw = 'xyzw'[:n_out]
                self.ps_outputs[n] = info
                writes = 'OUT%d = (%s).%s;' % (n, val, sw) if n_out < 4 else 'OUT%d = %s;' % (n, val)
        elif tgt == 'mrtz':
            if srcs[0].kind != 'reg' or any(o.kind == 'reg' for o in srcs[1:]):
                self.unknown['exp mrtz other than depth'] += 1
                return
            if self.gfx is None or self.gfx.pixel.get('depth_export') != '1':
                self.unknown['exp mrtz without depth_export'] += 1
                return
            self.ps_depth = True
            writes = 'gl_FragDepth = uintBitsToFloat(%s);' % self.src_u32(srcs[0])
        elif tgt != 'null':
            self.unknown['exp ' + tgt] += 1
            return
        text = ''
        if writes:
            text += 'if (EX) { %s } ' % writes
        if inst.mods.get('vm'):
            text += 'PS_VALID = EX; '
        if text:
            self.emit(text.strip())

    def op_s_sendmsg(self, inst):
        text = inst.ops[0].text if inst.ops else ''
        if 'GS_ALLOC_REQ' in text or 'DEALLOC_VGPRS' in text:
            return                   # NGG allocation: Vulkan's input assembler; VGPR release: nothing to do
        self.unknown['s_sendmsg ' + text] += 1

    # --- VALU float
    def op_v_mac_f32(self, inst):
        d, a, c = inst.ops
        self.write_v_f32(inst, d, 'fma_unfused(%s, %s, uintBitsToFloat(%s))' % (
            self.src_f32(a, inst, 0), self.src_f32(c, inst, 1), self.reg(d)))

    def op_v_mad_f32(self, inst):
        d, a, c, e = inst.ops
        self.write_v_f32(inst, d, 'fma_unfused(%s, %s, %s)' % (self.src_f32(a, inst), self.src_f32(c, inst),
                                                               self.src_f32(e, inst)))

    def op_v_madmk_f32(self, inst):
        d, a, k, c = inst.ops
        self.write_v_f32(inst, d, 'fma_unfused(%s, %s, %s)' % (self.src_f32(a, inst), f32const(k.value),
                                                               self.src_f32(c, inst)))

    def op_v_med3_f32(self, inst):
        d, a, c, e = inst.ops
        self.write_v_f32(inst, d, 'med3(%s, %s, %s)' % (self.src_f32(a, inst), self.src_f32(c, inst),
                                                        self.src_f32(e, inst)))

    def op_v_fma_mix_f32(self, inst):
        d, a, c, e = inst.ops
        op_sel, op_sel_hi = inst.mod_list('op_sel'), inst.mod_list('op_sel_hi')
        srcs = []
        for k, o in enumerate((a, c, e)):
            if op_sel_hi[k]:
                srcs.append(self.f16_operand(o, op_sel[k], inst))
            else:
                srcs.append(self.src_f32(o, inst))
        self.write_v_f32(inst, d, 'fma(%s, %s, %s)' % tuple(srcs))

    def fma_mix_expr(self, inst):
        d, a, c, e = inst.ops
        op_sel, op_sel_hi = inst.mod_list('op_sel'), inst.mod_list('op_sel_hi')
        srcs = [self.f16_operand(o, op_sel[k], inst) if op_sel_hi[k] else self.src_f32(o, inst)
                for k, o in enumerate((a, c, e))]
        expr = 'fma(%s, %s, %s)' % tuple(srcs)
        return 'sat_f32(%s)' % expr if inst.mods.get('clamp') else expr

    def op_v_fma_mixlo_f16(self, inst):
        d = inst.ops[0]
        self.write_v_u32(inst, d, '((%s & 0xffff0000u) | f2h_bits(%s))' % (self.reg(d), self.fma_mix_expr(inst)))

    def op_v_fma_mixhi_f16(self, inst):
        d = inst.ops[0]
        self.write_v_u32(inst, d, '((%s & 0xffffu) | (f2h_bits(%s) << 16))' % (self.reg(d), self.fma_mix_expr(inst)))

    # --- packed f16 (VOP3P: op_sel picks the half for the low result, op_sel_hi (default 1) for the high one)
    def pk_operand(self, o, inst, k, lane):
        op_sel = inst.mod_list('op_sel')
        op_sel_hi = inst.mod_list('op_sel_hi') if 'op_sel_hi' in inst.mods else [1, 1, 1]
        neg = inst.mod_list('neg_lo' if lane == 0 else 'neg_hi')
        half = op_sel[k] if lane == 0 else op_sel_hi[k]
        if o.kind == 'const':
            # the constant's 32-bit word (const16_word), the picked half of it
            e = 'uint16BitsToHalf(uint16_t(0x%04xu))' % ((const16_word(o) >> (16 * (1 if half else 0))) & 0xffff)
        else:
            e = 'unpackFloat2x16(%s).%s' % (self.src_u32(o), 'y' if half else 'x')
        if neg[k] if k < len(neg) else 0:
            e = '(-%s)' % e
        return e

    def f16_modified(self, inst):
        return bool(inst.mods.get('clamp') or 'mul' in inst.mods or 'div' in inst.mods)

    def pk_bits(self, o, inst, k):
        """a packed operand as the 32 bits the emulator's ReadPackedF16 builds (pkvec1): the half op_sel picks in the
        low lane, the half op_sel_hi picks in the high lane; neg_lo / neg_hi flip the sign BITS"""
        op_sel = inst.mod_list('op_sel')
        op_sel_hi = inst.mod_list('op_sel_hi') if 'op_sel_hi' in inst.mods else [1, 1, 1]
        lo = op_sel[k] if k < len(op_sel) else 0
        hi = op_sel_hi[k] if k < len(op_sel_hi) else 1
        neg_lo, neg_hi = inst.mod_list('neg_lo'), inst.mod_list('neg_hi')
        sign = (0x8000 if (neg_lo[k] if k < len(neg_lo) else 0) else 0) | \
               (0x80000000 if (neg_hi[k] if k < len(neg_hi) else 0) else 0)
        if o.kind == 'const':
            w = const16_word(o)
            bits = ((w >> (16 if lo else 0)) & 0xffff) | (((w >> (16 if hi else 0)) & 0xffff) << 16)
            return '0x%08xu' % (bits ^ sign)
        raw = self.src_u32(o)
        if lo and not hi:
            e = '((%s >> 16) | (%s << 16))' % (raw, raw)
        elif not lo and not hi:
            e = 'bitfieldInsert(%s, %s, 16, 16)' % (raw, raw)
        elif lo and hi:
            e = 'bitfieldInsert(%s, (%s >> 16), 0, 16)' % (raw, raw)
        else:
            e = raw
        return '(%s ^ 0x%08xu)' % (e, sign) if sign else e

    def pk_native(self, inst, d, operands, fmt, quiet_snan=False):
        """the native packed operation: one f16vec2 instruction on the operands' bits (the emulator's
        PackedF16Operation); for min / max the emulator's QuietPackedSnan behind it"""
        bits = [self.pk_bits(o, inst, k) for k, o in enumerate(operands)]
        result = 'packFloat2x16(%s)' % (fmt % tuple('unpackFloat2x16(%s)' % b for b in bits))
        if quiet_snan:
            result = 'pk_quiet_snan(%s, %s, %s)' % (bits[0], bits[1], result)
        self.write_v_u32(inst, d, result)

    def f32_modifiers(self, inst, e):
        """the result modifiers of an f32 expression (the emulator's ApplyF32ResultModifiers)"""
        if 'mul' in inst.mods:
            e = '(%s * %s.0)' % (e, inst.mods['mul'])
        if 'div' in inst.mods:
            e = '(%s * %s)' % (e, '0.5' if inst.mods['div'] == '2' else '0.25')
        if inst.mods.get('clamp'):
            e = 'sat_f32(%s)' % e
        return e

    def pk_result(self, inst, d, lanes, fmt16, fmt32=None):
        """lanes: the float16_t operand expressions of each lane. Native f16 without a result modifier; with one, each
        lane in f32, the modifiers, one PackHalf2x16 (the emulator's PackedFloat16)"""
        if self.f16_modified(inst):
            lo, hi = (self.f32_modifiers(inst, (fmt32 or fmt16) % tuple('float(%s)' % x for x in ops)) for ops in lanes)
            self.write_v_u32(inst, d, 'packHalf2x16(vec2(%s, %s))' % (lo, hi))
        else:
            self.write_v_u32(inst, d, 'packFloat2x16(f16vec2(%s, %s))' % (fmt16 % lanes[0], fmt16 % lanes[1]))

    def op_v_pk_fma_f16(self, inst):
        d, a, c, e = inst.ops
        if not self.f16_modified(inst):
            return self.pk_native(inst, d, (a, c, e), 'fma(%s, %s, %s)')
        lanes = [tuple(self.pk_operand(o, inst, k, lane) for k, o in enumerate((a, c, e))) for lane in (0, 1)]
        self.pk_result(inst, d, lanes, 'fma(%s, %s, %s)')

    def pk2(self, inst, fmt, fmt32=None, quiet_snan=False):
        d, a, c = inst.ops
        if not self.f16_modified(inst):
            return self.pk_native(inst, d, (a, c), fmt, quiet_snan)
        lanes = [tuple(self.pk_operand(o, inst, k, lane) for k, o in enumerate((a, c))) for lane in (0, 1)]
        self.pk_result(inst, d, lanes, fmt, fmt32)

    def op_v_pk_mul_f16(self, inst):
        self.pk2(inst, '(%s * %s)')

    def op_v_pk_add_f16(self, inst):
        self.pk2(inst, '(%s + %s)')

    def op_v_pk_min_f16(self, inst):
        self.pk2(inst, 'nmin_f16(%s, %s)', 'fmin_gcn(%s, %s)', quiet_snan=True)

    def op_v_pk_max_f16(self, inst):
        self.pk2(inst, 'nmax_f16(%s, %s)', 'fmax_gcn(%s, %s)', quiet_snan=True)

    def op_v_pk_fmac_f16(self, inst):
        d, a, c = inst.ops
        self.write_v_u32(inst, d, 'packFloat2x16(fma(unpackFloat2x16(%s), unpackFloat2x16(%s), unpackFloat2x16(%s)))' % (
            self.src_u32(a), self.src_u32(c), self.reg(d)))

    def op_v_cvt_pkrtz_f16_f32(self, inst):
        d, a, c = inst.ops
        self.write_v_u32(inst, d, '(f2h_rtz(%s) | (f2h_rtz(%s) << 16))' % (self.src_f32(a, inst, 0),
                                                                        self.src_f32(c, inst, 1)))

    def op_v_cvt_f16_f32(self, inst):
        # gfx10 keeps the other half of the destination (e32 / VOP3: low half, or high with op_sel[dst]); SDWA as given
        d, a = inst.ops
        self.write_f16(inst, d, 1, expr32=self.src_f32(a, inst, 0))

    # --- 16-bit float VALU (gfx10): the result goes to one half of the destination and the other half is kept (Kyty's
    # WriteF16Lane / Write16Bits: VOP3 op_sel[dst] = high half, SDWA dst_sel / dst_unused as given, otherwise the low
    # half); a source reads the half SDWA src_sel or VOP3 op_sel picks. Kyty computes add / sub / mul / min / max / fma
    # natively in f16 (without clamp / omod), the others in f32 rounded to f16 once
    def f16_src(self, inst, k, native=False):
        o = inst.ops[1 + k]
        if inst.encoding == 'sdwa':
            half = 1 if inst.mods.get('src%d_sel' % k, 'DWORD') == 'WORD_1' else 0
        else:
            half = inst.mod_list('op_sel', 4)[k] if 'op_sel' in inst.mods else 0
        return self.f16_native_operand(o, half) if native else self.f16_operand(o, half, inst)

    def f16_native_operand(self, o, half):
        """operand of a NATIVE f16 operation, a float16_t: the 16 bits as they are (the emulator's ReadF16Lane: a
        bitcast of the word, no way through f32), abs / neg on the f16 value (f16forms1)"""
        if o.kind == 'const':
            e = 'uint16BitsToHalf(uint16_t(0x%04xu))' % ((const16_word(o) >> (16 * (1 if half else 0))) & 0xffff)
        else:
            e = 'unpackFloat2x16(%s).%s' % (self.src_u32(o), 'y' if half else 'x')
        if o.abs:
            e = 'abs(%s)' % e
        if o.neg:
            e = '(-%s)' % e
        return e

    def write_f16(self, inst, d, nsrc, expr16=None, expr32=None):
        """expr16: a float16_t expression (native f16 math); expr32: a float expression rounded to f16 once"""
        modified = inst.mods.get('clamp') or 'mul' in inst.mods or 'div' in inst.mods
        if expr32 is None and modified:
            expr32 = 'float(%s)' % expr16
        if expr32 is not None:
            if 'mul' in inst.mods:
                expr32 = '(%s * %s.0)' % (expr32, inst.mods['mul'])
            if 'div' in inst.mods:
                expr32 = '(%s * %s)' % (expr32, '0.5' if inst.mods['div'] == '2' else '0.25')
            if inst.mods.get('clamp'):
                expr32 = 'sat_f32(%s)' % expr32
            bits = 'f2h_bits(%s)' % expr32
        else:
            bits = 'uint(float16BitsToUint16(%s))' % expr16
        if inst.encoding == 'sdwa':
            self.write_v_u32(inst, d, bits)
            return
        hi = inst.mod_list('op_sel', nsrc + 1)[nsrc] if 'op_sel' in inst.mods else 0
        self.emit('%s = bitfieldInsert(%s, %s, %d, 16);' % (self.reg(d), self.reg(d), bits, 16 * hi), valu=True)

    def f16_native2(self, inst, fmt, reverse=False, fmt32=None):
        d = inst.ops[0]
        if self.f16_modified(inst):
            # not native in the emulator (Float16Binary): the operation in f32, the modifiers, one conversion
            a, c = self.f16_src(inst, 0), self.f16_src(inst, 1)
            if reverse:
                a, c = c, a
            self.write_f16(inst, d, 2, expr32=(fmt32 or fmt) % (a, c))
        else:
            a, c = self.f16_src(inst, 0, native=True), self.f16_src(inst, 1, native=True)
            if reverse:
                a, c = c, a
            self.write_f16(inst, d, 2, expr16=fmt % (a, c))

    def op_v_add_f16(self, inst):
        self.f16_native2(inst, '(%s + %s)')

    def op_v_sub_f16(self, inst):
        self.f16_native2(inst, '(%s - %s)')

    def op_v_subrev_f16(self, inst):
        self.f16_native2(inst, '(%s - %s)', reverse=True)

    def op_v_mul_f16(self, inst):
        self.f16_native2(inst, '(%s * %s)')

    def op_v_min_f16(self, inst):
        self.f16_native2(inst, 'nmin_f16(%s, %s)', fmt32='fmin_gcn(%s, %s)')

    def op_v_max_f16(self, inst):
        self.f16_native2(inst, 'nmax_f16(%s, %s)', fmt32='fmax_gcn(%s, %s)')

    def f16_fma(self, inst, nsrc, s, s16):
        """s: three float operand expressions (the f32 route, with a result modifier); s16: the same as float16_t
        (native)"""
        d = inst.ops[0]
        if self.f16_modified(inst):
            self.write_f16(inst, d, nsrc, expr32='fma(%s, %s, %s)' % tuple(s))
        else:
            self.write_f16(inst, d, nsrc, expr16='fma(%s, %s, %s)' % tuple(s16))

    def op_v_fma_f16(self, inst):
        self.f16_fma(inst, 3, [self.f16_src(inst, k) for k in range(3)],
                     [self.f16_src(inst, k, native=True) for k in range(3)])

    def op_v_fmac_f16(self, inst):
        acc = self.reg(inst.ops[0])
        self.f16_fma(inst, 2, [self.f16_src(inst, 0), self.f16_src(inst, 1), 'unpackHalf2x16(%s).x' % acc],
                     [self.f16_src(inst, 0, native=True), self.f16_src(inst, 1, native=True), 'unpackFloat2x16(%s).x' % acc])

    def op_v_max3_f16(self, inst):
        s = [self.f16_src(inst, k) for k in range(3)]
        self.write_f16(inst, inst.ops[0], 3, expr32='fmax3_gcn(%s, %s, %s)' % tuple(s))

    def op_v_min3_f16(self, inst):
        s = [self.f16_src(inst, k) for k in range(3)]
        self.write_f16(inst, inst.ops[0], 3, expr32='fmin3_gcn(%s, %s, %s)' % tuple(s))

    def op_v_med3_f16(self, inst):
        s = [self.f16_src(inst, k) for k in range(3)]
        self.write_f16(inst, inst.ops[0], 3, expr32='med3(%s, %s, %s)' % tuple(s))

    def op_v_exp_f16(self, inst):
        self.write_f16(inst, inst.ops[0], 1, expr32='exp2(%s)' % self.f16_src(inst, 0))

    def op_v_log_f16(self, inst):
        self.write_f16(inst, inst.ops[0], 1, expr32='log2_f32(%s)' % self.f16_src(inst, 0))

    def op_v_rcp_f16(self, inst):
        self.write_f16(inst, inst.ops[0], 1, expr32='rcp_f32(%s)' % self.f16_src(inst, 0))

    def op_v_sqrt_f16(self, inst):
        self.write_f16(inst, inst.ops[0], 1, expr32='sqrt_f32(%s)' % self.f16_src(inst, 0))

    def op_v_rsq_f16(self, inst):
        self.write_f16(inst, inst.ops[0], 1, expr32='rsq_f32(%s)' % self.f16_src(inst, 0))

    def op_v_cvt_i32_f32(self, inst):
        d, a = inst.ops
        self.write_v_u32(inst, d, 'uint(cvt_i32_f32(%s))' % self.src_f32(a, inst, 0))

    def op_v_cvt_flr_i32_f32(self, inst):
        d, a = inst.ops
        self.write_v_u32(inst, d, 'uint(cvt_flr_i32_f32(%s))' % self.src_f32(a, inst, 0))

    def op_v_cvt_f32_u32(self, inst):
        d, a = inst.ops
        self.write_v_f32(inst, d, 'float(%s)' % self.src_int(a, inst, 0))

    def op_v_cvt_f32_ubyte1(self, inst):
        d, a = inst.ops
        self.write_v_f32(inst, d, 'float((%s >> 8) & 0xffu)' % self.src_u32(a))

    def op_v_cvt_f32_ubyte2(self, inst):
        d, a = inst.ops
        self.write_v_f32(inst, d, 'float((%s >> 16) & 0xffu)' % self.src_u32(a))

    def op_v_cvt_f32_ubyte3(self, inst):
        d, a = inst.ops
        self.write_v_f32(inst, d, 'float(%s >> 24)' % self.src_u32(a))

    def op_v_bfi_b32(self, inst):
        d, a, c, e = inst.ops
        x, y, z = self.src_int(a, inst, 0), self.src_int(c, inst, 1), self.src_int(e, inst, 2)
        self.write_v_u32(inst, d, '((%s & %s) | (~%s & %s))' % (x, y, x, z))

    def op_v_bfe_u32(self, inst):
        d, a, c, e = inst.ops
        self.write_v_u32(inst, d, 'bfe_u32(%s, %s, %s)' % (self.src_int(a, inst, 0), self.src_int(c, inst, 1),
                                                         self.src_int(e, inst, 2)))

    def op_v_bfe_i32(self, inst):
        d, a, c, e = inst.ops
        self.write_v_u32(inst, d, 'bfe_i32(%s, %s, %s)' % (self.src_int(a, inst, 0), self.src_int(c, inst, 1),
                                                         self.src_int(e, inst, 2)))

    def op_v_min3_f32(self, inst):
        d, a, c, e = inst.ops
        self.write_v_f32(inst, d, 'fmin3_gcn(%s, %s, %s)' % (self.src_f32(a, inst), self.src_f32(c, inst),
                                                            self.src_f32(e, inst)))

    def op_v_max3_f32(self, inst):
        d, a, c, e = inst.ops
        self.write_v_f32(inst, d, 'fmax3_gcn(%s, %s, %s)' % (self.src_f32(a, inst), self.src_f32(c, inst),
                                                            self.src_f32(e, inst)))

    def op_v_med3_i32(self, inst):
        d, a, c, e = inst.ops
        x, y, z = ('int(%s)' % self.src_int(o, inst, k) for k, o in enumerate((a, c, e)))
        self.write_v_u32(inst, d, 'uint(max(min(%s, %s), min(max(%s, %s), %s)))' % (x, y, x, y, z))

    def op_v_fmaak_f32(self, inst):
        d, a, c, k = inst.ops
        self.write_v_f32(inst, d, 'fma(%s, %s, %s)' % (self.src_f32(a, inst), self.src_f32(c, inst), f32const(k.value)))

    def op_v_fmamk_f32(self, inst):
        d, a, k, c = inst.ops
        self.write_v_f32(inst, d, 'fma(%s, %s, %s)' % (self.src_f32(a, inst), f32const(k.value), self.src_f32(c, inst)))

    def cube(self, inst, fn):
        d, x, y, z = inst.ops
        self.write_v_f32(inst, d, '%s(%s, %s, %s)' % (fn, self.src_f32(x, inst), self.src_f32(y, inst),
                                                      self.src_f32(z, inst)))

    def op_v_cubeid_f32(self, inst):
        self.cube(inst, 'cube_id')

    def op_v_cubesc_f32(self, inst):
        self.cube(inst, 'cube_sc')

    def op_v_cubetc_f32(self, inst):
        self.cube(inst, 'cube_tc')

    def op_v_cubema_f32(self, inst):
        self.cube(inst, 'cube_ma')

    def permlane(self, inst, cross):
        """v_permlane16 / v_permlanex16: lane i of each 16-lane row reads lane sel[i] of its own row (x16: of the other
        row of its 32); the shuffle runs for every thread (outside the exec guard)"""
        d, src, lo, hi = inst.ops
        sel = '((%s < 8u ? (%s >> ((%s) * 4u)) : (%s >> ((%s - 8u) * 4u))) & 15u)' % (
            '(LANE & 15u)', self.sval(lo), '(LANE & 15u)', self.sval(hi), '(LANE & 15u)')
        row = '((LANE & 16u) ^ 16u)' if cross else '(LANE & 16u)'
        self.emit('{ uint pl_ = subgroupShuffle(%s, %s | %s); if (EX) %s = pl_; }' % (self.reg(src), row, sel, self.reg(d)),
                  valu=True)
        self.wave_points.add(inst.off)

    def op_v_permlane16_b32(self, inst):
        self.permlane(inst, False)

    def op_v_madak_f32(self, inst):
        d, a, c, k = inst.ops
        self.write_v_f32(inst, d, 'fma_unfused(%s, %s, %s)' % (self.src_f32(a, inst), self.src_f32(c, inst),
                                                               f32const(k.value)))

    # --- scalar
    def op_s_lshr_b32(self, inst):
        d, a, c = inst.ops
        self.emit('%s = %s >> (%s & 31u); SCC = %s != 0u;' % (self.reg(d), self.sval(a), self.sval(c), self.reg(d)))
        self.set_kind(d, 'value')

    def op_s_ashr_i32(self, inst):
        d, a, c = inst.ops
        self.emit('%s = uint(int(%s) >> (%s & 31u)); SCC = %s != 0u;' % (self.reg(d), self.sval(a), self.sval(c),
                                                                        self.reg(d)))
        self.set_kind(d, 'value')

    def op_s_pack_ll_b32_b16(self, inst):
        d, a, c = inst.ops
        self.emit('%s = (%s & 0xffffu) | (%s << 16);' % (self.reg(d), self.sval(a), self.sval(c)))
        self.set_kind(d, 'value')

    def op_s_addk_i32(self, inst):
        d, k = inst.ops
        v = k.value & 0xffff
        v = v - 0x10000 if v & 0x8000 else v
        self.emit('%s = uint(int(%s) + (%d));' % (self.reg(d), self.reg(d), v))
        self.set_kind(d, 'value')

    def op_s_mulk_i32(self, inst):
        d, k = inst.ops
        v = k.value & 0xffff
        v = v - 0x10000 if v & 0x8000 else v
        self.emit('%s = uint(int(%s) * %d);' % (self.reg(d), self.reg(d), v))
        self.set_kind(d, 'value')

    def op_s_bfe_i32(self, inst):
        d, a, c = inst.ops
        self.emit('{ uint b_ = %s; %s = bfe_i32(%s, b_ & 31u, (b_ >> 16) & 0x7fu); SCC = %s != 0u; }' % (
            self.sval(c), self.reg(d), self.sval(a), self.reg(d)))
        self.set_kind(d, 'value')

    def op_s_bfe_u32(self, inst):
        d, a, c = inst.ops
        self.emit('{ uint b_ = %s; %s = bfe_u32(%s, b_ & 31u, (b_ >> 16) & 0x7fu); SCC = %s != 0u; }' % (
            self.sval(c), self.reg(d), self.sval(a), self.reg(d)))
        self.set_kind(d, 'value')

    def op_v_cvt_f32_f16(self, inst):
        d, a = inst.ops
        sel = inst.mods.get('src0_sel', 'DWORD') if inst.encoding == 'sdwa' else 'DWORD'
        half = 'y' if sel == 'WORD_1' else 'x'
        e = 'unpackHalf2x16(%s).%s' % (self.src_u32(a), half)
        if a.abs:
            e = 'abs(%s)' % e
        if a.neg:
            e = '(-%s)' % e
        self.write_v_f32(inst, d, e)

    def op_v_cvt_f32_i32(self, inst):
        d, a = inst.ops
        self.write_v_f32(inst, d, 'float(int(%s))' % self.src_int(a, inst, 0))

    def op_v_cvt_f32_ubyte0(self, inst):
        d, a = inst.ops
        self.write_v_f32(inst, d, 'float(%s & 0xffu)' % self.src_u32(a))

    def op_v_cvt_u32_f32(self, inst):
        d, a = inst.ops
        self.write_v_u32(inst, d, 'cvt_u32_f32(%s)' % self.src_f32(a, inst, 0))

    def op_v_cmp_class_f32(self, inst):
        # VOPC with sdst (sdwa/e64) or vcc
        d, a, m = inst.ops if len(inst.ops) == 3 else (None,) + tuple(inst.ops)
        cond = 'cmp_class(%s, %s)' % (self.src_f32(a, inst, 0), self.src_int(m, inst, 1))
        self.write_mask(inst, d, cond)

    # --- VALU integer / moves
    def op_v_mov_b32(self, inst):
        d, a = inst.ops
        if a.kind == 'reg' and a.file == 's' and a.first in (106, 107) and self.mask_kind.get(106) == 'mask':
            self.ballot_uses.add(inst.off)
            # the wave's ballot of the lane mask: all threads of the wave take part (outside the exec guard)
            self.emit('{ uvec2 bal_ = wave_ballot2((s106 & 1u) != 0u, (s106 & 2u) != 0u); if (EX) %s = bal_.%s; }' % (
                self.reg(d), 'x' if a.first == 106 else 'y'))
            return
        if a.neg or a.abs:
            # neg / abs on a move (SDWA): float modifiers, the sign bit
            plain = gcnisa.Operand(a.text.replace('-', '', 1).strip('|') if not a.text.startswith('0x') else a.text)
            bits = self.src_int(plain, inst, 0)
            if a.abs:
                bits = '(%s & 0x7fffffffu)' % bits
            if a.neg:
                bits = '(%s ^ 0x80000000u)' % bits
            self.write_v_u32(inst, d, bits)
            return
        self.write_v_u32(inst, d, self.src_int(a, inst, 0))

    def op_v_cndmask_b32(self, inst):
        d, a, c, m = inst.ops
        self.write_v_u32(inst, d, '(%s ? %s : %s)' % (self.mask_bit(m), self.src_int(c, inst, 1),
                                                      self.src_int(a, inst, 0)))

    def op_v_add_co_u32(self, inst):
        d, cy, a, c = inst.ops
        self.emit('{ uint lo_; uint cy_ = 0u; lo_ = uaddCarry(%s, %s, cy_); if (EX) %s = lo_; %s }' % (
            self.src_int(a, inst, 0), self.src_int(c, inst, 1), self.reg(d), self.mask_store(cy, 'EX && cy_ != 0u')))

    def op_v_add_co_ci_u32(self, inst):
        d, cy, a, c, ci = inst.ops
        self.emit('{ uint c1_ = 0u, c2_ = 0u; uint t_ = uaddCarry(%s, %s, c1_); uint r_ = uaddCarry(t_, %s ? 1u : 0u, '
                  'c2_); if (EX) %s = r_; %s }' % (self.src_int(a, inst, 0), self.src_int(c, inst, 1),
                                                   self.mask_bit(ci), self.reg(d),
                                                   self.mask_store(cy, 'EX && (c1_ | c2_) != 0u')))

    def op_v_lshlrev_b64(self, inst):
        d, sh, a = inst.ops
        self.emit('{ uint64_t t_ = packUint2x32(uvec2(%s, %s)) << (%s & 63u); if (EX) { %s = uint(t_); %s = uint(t_ >> 32); } }'
                  % (self.src_u32(a, 0), self.src_u32(a, 1) if a.kind == 'reg' else '0u', self.src_u32(sh),
                     self.reg(d, 0), self.reg(d, 1)))

    def op_v_mul_hi_u32(self, inst):
        d, a, c = inst.ops
        self.write_v_u32(inst, d, 'mulhi_u32(%s, %s)' % (self.src_int(a, inst, 0), self.src_int(c, inst, 1)))

    def op_v_readfirstlane_b32(self, inst):
        d, a = inst.ops
        # the value of the first active lane: the thread's own value where the whole wave is known to be active (the
        # compiler reads wave-uniform values here), else through the wave (translate_shader resolves "readfirst(")
        self.readfirst_offs.add(inst.off)
        if a.kind == 'reg' and a.file == 'v':
            self.emit('%s = readfirst(%s, %s);' % (self.reg(d), self.vname(a, 0, 0), self.vname(a, 0, 1)))
        else:
            self.emit('%s = %s;' % (self.reg(d), self.src_u32(a)))
        self.set_kind(d, 'value')

    def op_v_readlane_b32(self, inst):
        d, a, lane = inst.ops
        slot = getattr(self, 'spill_reads', {}).get(inst.off)
        kind = self.spill_kind.get(slot) if slot is not None else None
        if kind is not None:
            # a scalar the compiler spilled into this lane (spill_slots): the thread's own copy of it. A lane mask
            # comes back as the mask it was (the thread's bit), into the same half of a pair
            if kind[0] == 'mask' and kind[1] != (d.first & 1):
                self.unknown['a spilled half of a lane mask taken back into the other half of a pair'] += 1
            self.used_s.add(slot)
            self.emit('%s = s%d;' % (self.reg(d), slot))
            self.set_kind(d, kind[0])
            self.counts['spilled scalars read back from the thread\'s own copy'] = self.counts.get(
                'spilled scalars read back from the thread\'s own copy', 0) + 1
            return
        self.emit('%s = wave_readlane2(%s, %s, %s);' % (self.reg(d), self.vname(a, 0, 0), self.vname(a, 0, 1),
                                                       self.src_u32(lane)))
        self.wave_points.add(inst.off)
        self.set_kind(d, 'value')

    def op_v_permlanex16_b32(self, inst):
        d, a, s1, s2 = inst.ops
        if not (s1.kind == 'const' and s2.kind == 'const' and s1.value == 0xffffffff and s2.value == 0xffffffff):
            self.permlane(inst, True)
            return
        # lane i reads lane (i ^ 16) of the other row within the same 32 lanes (selects -1: reverse order?)
        # with selects 0xffffffff every lane picks lane 15 of the other row -> row broadcast of lane 15/31
        self.write_v_u32(inst, d, 'permlanex16_ff(%s)' % self.src_u32(a))
        self.wave_points.add(inst.off)

    def op_dpp(self, inst, fn):
        d, a, c = inst.ops
        shr = int(inst.mods.get('row_shr', '0'))
        if not (shr and inst.mods.get('row_mask', '0xf') == '0xf' and inst.mods.get('bank_mask', '0xf') == '0xf' and
                not inst.mods.get('bound_ctrl') and len(inst.mods) <= 3):
            # any other control: the general lowering
            cur = self.src_u32(c)
            if not self.dpp_lower(inst, lambda src: 'floatBitsToUint(%s(uintBitsToFloat(%s), uintBitsToFloat(%s)))' % (
                    fn, src, cur), '0u'):
                self.unknown['dpp form %s' % inst.text] += 1
                self.emit('/* UNHANDLED %s */' % inst.text)
            return
        # v_op_dpp d, a, b row_shr:n : lane i combines a from lane i-n of the same 16-lane row with b of lane i;
        # lanes whose source is outside the row keep d (bound_ctrl off)
        self.emit('{ uint src_ = subgroupShuffleUp(%s, %du); bool ok_ = (gl_SubgroupInvocationID & 15u) >= %du; '
                  'if (EX && ok_) %s = floatBitsToUint(%s(uintBitsToFloat(src_), uintBitsToFloat(%s))); }'
                  % (self.src_u32(a), shr, shr, self.reg(d), fn, self.src_u32(c)))
        self.wave_points.add(inst.off)

    DPP_AWARE = ('v_or_b32', 'v_min_f32', 'v_max_f32')   # instructions whose handlers lower their DPP forms

    DPP_CONTROLS = ('quad_perm', 'row_shl', 'row_shr', 'row_ror', 'row_mirror', 'row_half_mirror', 'row_share',
                    'row_xmask')

    def dpp_source(self, inst):
        """The lane a DPP instruction's first source comes from, for the controls that stay inside a 16-lane row:
        (expression of the source lane in the subgroup, expression "the source is inside the row" or None when it
        always is), or None for a control that is not lowered. `id` is the thread's lane in its subgroup (the rows of
        a half are the subgroup's two rows in either mode).
          quad_perm:[a,b,c,d]  lane 4q + j reads lane 4q + perm[j]
          row_shl:n / row_shr:n  lane i reads lane i + n / i - n of its row (outside the row: no source)
          row_ror:n            lane i reads lane (i - n) mod 16 of its row
          row_mirror / row_half_mirror   lane i reads lane 15 - i of its row / 7 - i of its half row
          row_share:n          every lane reads lane n of its row
          row_xmask:n          lane i reads lane i ^ n of its row"""
        mods = inst.mods
        controls = [k for k in mods if k in self.DPP_CONTROLS]
        others = [k for k in mods if k not in self.DPP_CONTROLS + ('row_mask', 'bank_mask', 'bound_ctrl', 'fi')]
        if len(controls) != 1 or others:
            return None
        k = controls[0]
        ident = 'gl_SubgroupInvocationID'
        if k == 'quad_perm':
            perm = [int(x) for x in mods[k].strip('[]').split(',')]
            if len(perm) != 4 or any(not 0 <= x < 4 for x in perm):
                return None
            if perm == [0, 1, 2, 3]:
                return ident, None
            packed = perm[0] | perm[1] << 2 | perm[2] << 4 | perm[3] << 6
            return '((%s & ~3u) + ((%du >> ((%s & 3u) * 2u)) & 3u))' % (ident, packed, ident), None
        if k in ('row_mirror', 'row_half_mirror'):
            m = 15 if k == 'row_mirror' else 7
            return '((%s & ~%du) | (%du - (%s & %du)))' % (ident, m, m, ident, m), None
        n = int(str(mods[k]), 0)
        if not 0 <= n < 16:
            return None
        if k == 'row_shl':
            return '(%s + %du)' % (ident, n), '(%s & 15u) + %du < 16u' % (ident, n)
        if k == 'row_shr':
            return '(%s - %du)' % (ident, n), '(%s & 15u) >= %du' % (ident, n)
        if k == 'row_ror':
            return '((%s & ~15u) | ((%s - %du) & 15u))' % (ident, ident, n), None
        if k == 'row_share':
            return '((%s & ~15u) | %du)' % (ident, n), None
        return '(%s ^ %du)' % (ident, n), None           # row_xmask

    def dpp_lower(self, inst, combine, zero):
        """A DPP instruction `v_op_dpp d, a[, c]`: lane i takes a from its source lane (dpp_source) and combines it
        with its own c: d = combine(source value, c). A lane writes only when it is active and its row and bank are
        enabled (row_mask: rows of 16 lanes, bank_mask: groups of 4 lanes of a row). A source outside the row, or an
        inactive source lane without `fi`, is no source: the lane keeps d, or with bound_ctrl takes `zero` in its
        place. combine(expression of the source bits) -> the statement's right-hand side (uint bits)."""
        source = self.dpp_source(inst)
        if source is None:
            return False
        lane, inside = source
        d, a = inst.ops[0], inst.ops[1]
        mods = inst.mods
        conds = ['EX']
        row_mask = int(str(mods.get('row_mask', '0xf')), 16)
        bank_mask = int(str(mods.get('bank_mask', '0xf')), 16)
        if row_mask != 0xf:
            conds.append('((%du >> ((LANE >> 4u) & 3u)) & 1u) != 0u' % row_mask)
        if bank_mask != 0xf:
            conds.append('((%du >> ((LANE >> 2u) & 3u)) & 1u) != 0u' % bank_mask)
        own = lane == 'gl_SubgroupInvocationID'
        pieces = ['uint sl_ = %s;' % (lane if inside is None else '(%s) ? %s : gl_SubgroupInvocationID' % (inside, lane))]
        pieces.append('uint src_ = %s;' % (self.src_u32(a) if own else 'subgroupShuffle(%s, sl_)' % self.src_u32(a)))
        have = []
        if inside is not None:
            have.append('(%s)' % inside)
        flag = lambda name: str(mods.get(name, '0')) not in ('0', 'False')
        if not own and not flag('fi'):
            # the source lane must be active: its exec bit, shuffled by every thread (not behind the condition: a
            # subgroup operation sees only the threads that reach it); `EX && ` goes away where exec is known to be
            # set for every lane
            pieces.append('bool sx_ = subgroupShuffle(EX, sl_);')
            have.append('(EX && sx_)')
        write = '%s = %s;' % (self.reg(d), combine('src_'))
        if have:
            if flag('bound_ctrl'):
                write = 'if (!(%s)) src_ = %s; %s' % (' && '.join(have), zero, write)
            else:
                conds += have
        self.emit('{ %s if (%s) { %s } }' % (' '.join(pieces), ' && '.join(conds), write))
        if not own:
            self.wave_points.add(inst.off)
        return True

    def dpp_generic(self, inst, fmt, is_float):
        """v_op_dpp d, a, c of a two-operand table operation (fmt), or v_mov_b32_dpp d, a (fmt = '%s'), through
        dpp_lower. False: the control is not lowered (the caller reports the instruction)."""
        if fmt is None or len(inst.ops) not in (2, 3):
            return False
        if len(inst.ops) == 2:
            return self.dpp_lower(inst, lambda src: src, '0u')
        cur = self.src_u32(inst.ops[2])
        if is_float:
            return self.dpp_lower(inst, lambda src: 'floatBitsToUint(%s)' % (
                fmt % ('uintBitsToFloat(%s)' % src, 'uintBitsToFloat(%s)' % cur)), '0u')
        return self.dpp_lower(inst, lambda src: fmt % (src, cur), '0u')

    def code_table_name(self, start, num):
        """a module-scope const array of the code's dwords [start, start + num) (code_tables)"""
        if not hasattr(self, 'tables_decl'):
            self.tables_decl = {}
        name = 'CT_%x' % start
        if name not in self.tables_decl:
            words = struct.unpack('<%dI' % ((num + 3) // 4), self.code_bytes[start:start + ((num + 3) // 4) * 4].ljust(
                ((num + 3) // 4) * 4, b'\0'))
            self.tables_decl[name] = 'const uint %s[%d] = uint[](%s);' % (name, len(words), ', '.join(
                '0x%xu' % w for w in words))
        return name

    def op_dpp_int(self, inst, op):
        """v_op_dpp d, a, b row_shr:n with an integer op: lane i combines a from lane i-n of its 16-lane row with b of
        lane i; lanes whose source is outside the row keep d (bound_ctrl off)"""
        d, a, c = inst.ops
        shr = int(inst.mods.get('row_shr', '0'))
        if (not shr or inst.mods.get('row_mask', '0xf') != '0xf' or inst.mods.get('bank_mask', '0xf') != '0xf' or
                inst.mods.get('bound_ctrl')):
            cur = self.src_u32(c)
            if not self.dpp_lower(inst, lambda src: '(%s %s %s)' % (src, op, cur), '0u'):
                self.unknown['dpp form %s' % inst.text] += 1
                self.emit('/* UNHANDLED %s */' % inst.text)
            return
        self.emit('{ uint src_ = subgroupShuffleUp(%s, %du); bool ok_ = (gl_SubgroupInvocationID & 15u) >= %du; '
                  'if (EX && ok_) %s = src_ %s %s; }' % (self.src_u32(a), shr, shr, self.reg(d), op, self.src_u32(c)))
        self.wave_points.add(inst.off)

    def op_v_or_b32(self, inst):
        if inst.encoding == 'dpp':
            return self.op_dpp_int(inst, '|')
        d, a, c = inst.ops
        self.write_v_u32(inst, d, '(%s | %s)' % (self.src_int(a, inst, 0), self.src_int(c, inst, 1)))

    def op_v_fmac_f32(self, inst):
        d, a, c = inst.ops
        self.write_v_f32(inst, d, 'fma(%s, %s, uintBitsToFloat(%s))' % (
            self.src_f32(a, inst, 0), self.src_f32(c, inst, 1), self.reg(d)))

    def op_v_cvt_rpi_i32_f32(self, inst):
        d, a = inst.ops
        self.write_v_u32(inst, d, 'uint(cvt_i32_f32(floor(%s + 0.5)))' % self.src_f32(a, inst, 0))

    def op_v_cvt_off_f32_i4(self, inst):
        d, a = inst.ops
        self.write_v_f32(inst, d, '(float(bitfieldExtract(int(%s), 0, 4)) * 0.0625)' % self.src_u32(a))

    def op_v_writelane_b32(self, inst):
        """v_writelane_b32 d, s, lane: lane `lane` of d gets s (exec is ignored); lane pairs: lane l is invocation l & 31,
        half l >> 5"""
        d, a, lane = inst.ops
        l = self.src_u32(lane)
        slot = getattr(self, 'spill_writes', {}).get(inst.off)
        if slot is not None:
            # the thread's own copy of the spilled scalar, as the register holds it (a lane mask: the thread's bit)
            kind = ('mask' if self.mask_kind.get(a.first & ~1) == 'mask' else 'value', a.first & 1)
            old = self.spill_kind.get(slot)
            if old is not None and old != kind:
                self.unknown['a spill lane that holds a lane mask at one place and a value at another'] += 1
            self.spill_kind[slot] = kind
            self.used_s.add(slot)
            self.emit('s%d = %s;' % (slot, self.reg(a)))
        val = self.src_u32(a)
        if re.search(r'\b(?:wave_\w+|subgroup\w+)\(', val):
            # the value is a wave operation (the number of a lane mask: a ballot): EVERY thread takes it, in a statement
            # of its own, and only the lane's thread writes it. Behind the write's `if` only that one thread made the
            # call: in the exact mode an exchange (a barrier) the other threads did not make, so every later exchange
            # of the wave was out of step; in the lane-pair form a ballot of one thread. Found in game 2026-12-05 (a
            # spilled exec mask: two counters and the bounds of a particle header came out wrong).
            self.emit('uint wl_%x_ = %s;' % (inst.off, val))
            val = 'wl_%x_' % inst.off
        if getattr(self, 'exact_wave', False):
            # one lane per thread, thread = lane: only that thread writes
            self.emit('{ uint l_ = %s & 63u; if (LANE0 == l_) %s = %s; }' % (l, self.vname(d, 0, 0), val))
        else:
            self.emit('{ uint l_ = %s & 63u; if (gl_SubgroupInvocationID == (l_ & 31u)) { if (l_ < 32u) %s = %s; else %s = %s; } }'
                      % (l, self.vname(d, 0, 0), val, self.vname(d, 0, 1), val))
        self.wave_points.add(inst.off)

    # --- doubles (a VGPR pair, low dword first)
    def src_f64(self, o):
        if not (o.kind == 'reg' and o.file == 'v' and o.count == 2):
            return None
        e = 'packDouble2x32(uvec2(%s, %s))' % (self.reg(o, 0), self.reg(o, 1))
        if o.abs:
            e = 'abs(%s)' % e
        if o.neg:
            e = '(-%s)' % e
        return e

    def f64_op(self, inst, form, sources):
        d = inst.ops[0]
        args = [self.src_f64(o) for o in sources]
        if any(x is None for x in args) or 'mul' in inst.mods or 'div' in inst.mods or inst.mods.get('clamp') or \
                not (d.kind == 'reg' and d.file == 'v' and d.count == 2):
            self.unknown['%s: operand form' % inst.base] += 1
            self.emit('/* UNHANDLED %s */' % inst.text)
            return
        self.emit('{ uvec2 r_ = unpackDouble2x32(%s); if (EX) { %s = r_.x; %s = r_.y; } }' % (
            form % tuple(args), self.reg(d, 0), self.reg(d, 1)))

    def op_v_cvt_f64_i32(self, inst):
        d, a = inst.ops
        if not (d.kind == 'reg' and d.file == 'v' and d.count == 2):
            self.unknown['%s: operand form' % inst.base] += 1
            return
        self.emit('{ uvec2 r_ = unpackDouble2x32(double(int(%s))); if (EX) { %s = r_.x; %s = r_.y; } }' % (
            self.src_u32(a), self.reg(d, 0), self.reg(d, 1)))

    def op_v_rcp_f64(self, inst):
        self.f64_op(inst, '(1.0lf / %s)', inst.ops[1:2])

    def op_v_mul_f64(self, inst):
        self.f64_op(inst, '(%s * %s)', inst.ops[1:3])

    def op_v_add_f64(self, inst):
        self.f64_op(inst, '(%s + %s)', inst.ops[1:3])

    def op_v_fma_f64(self, inst):
        self.f64_op(inst, 'fma(%s, %s, %s)', inst.ops[1:4])

    def op_v_cvt_f32_f64(self, inst):
        d, a = inst.ops
        x = self.src_f64(a)
        if x is None or d.count != 1:
            self.unknown['%s: operand form' % inst.base] += 1
            return
        # a finite double beyond the float range gives +-FLT_MAX, a denormal result a signed zero (the emulator's
        # ConvertF32F64)
        self.emit('{ double x_ = %s; uint hi_ = unpackDouble2x32(x_).y, ex_ = hi_ & 0x7ff00000u; '
                  'uint b_ = floatBitsToUint(float(x_)); '
                  'if (ex_ > 0x47e00000u && ex_ < 0x7ff00000u) b_ = (hi_ & 0x80000000u) | 0x7f7fffffu; '
                  'if ((b_ & 0x7f800000u) == 0u) b_ &= 0x80000000u; if (EX) %s = b_; }' % (x, self.reg(d)))

    def op_v_mad_i32_i24(self, inst):
        d, a, c, e = inst.ops
        self.write_v_u32(inst, d, '(uint(bitfieldExtract(int(%s), 0, 24) * bitfieldExtract(int(%s), 0, 24)) + %s)' % (
            self.src_u32(a), self.src_u32(c), self.src_u32(e)))

    def op_v_fma_f32(self, inst):
        d, a, c, e = inst.ops
        self.write_v_f32(inst, d, 'fma(%s, %s, %s)' % (self.src_f32(a, inst), self.src_f32(c, inst),
                                                       self.src_f32(e, inst)))

    def op_v_min_f32(self, inst):
        if inst.encoding == 'dpp':
            return self.op_dpp(inst, 'fmin_gcn')
        d, a, c = inst.ops
        self.write_v_f32(inst, d, 'fmin_gcn(%s, %s)' % (self.src_f32(a, inst, 0), self.src_f32(c, inst, 1)))

    def op_v_max_f32(self, inst):
        if inst.encoding == 'dpp':
            return self.op_dpp(inst, 'fmax_gcn')
        d, a, c = inst.ops
        self.write_v_f32(inst, d, 'fmax_gcn(%s, %s)' % (self.src_f32(a, inst, 0), self.src_f32(c, inst, 1)))

    # --- VALU compares
    def write_mask(self, inst, d, cond):
        """VOPC result: thread's bit of the lane mask (0 for inactive lanes)"""
        if d is None:
            d = gcnisa.Operand('vcc')
        if self.mask_dst_overlaps_src(inst, d):
            # a source SGPR is also the destination pair (v_cmp_ge_f32 s[106:107], s107, v1): the hardware reads every
            # lane's sources before it writes the mask, but the halves are emitted one after the other and the first
            # half's write (its bit, and the zeroed high dword) would change what the second half reads. Each half
            # keeps its result in a bool; the last half writes both bits.
            self.set_kind(d, 'mask')
            name = 'MK%x_' % inst.off
            self.emit('bool %s%d = EX && (%s);' % (name, self.h, cond))
            if self.h == self.halves[-1]:
                bits = ' | '.join('(%s%d ? %du : 0u)' % (name, h, 1 << h) for h in self.halves)
                mask = ' | '.join('%du' % (1 << h) for h in self.halves)
                self.emit('%s = (%s & ~(%s)) | %s; %s = 0u;' % (self.reg(d, 0), self.reg(d, 0), mask, bits,
                                                               self.reg(d, 1)))
            return
        self.emit('%s' % self.mask_store(d, 'EX && (%s)' % cond))

    def mask_dst_overlaps_src(self, inst, d):
        """a per-lane mask write whose SGPR destination pair is also read by the instruction"""
        if self.h is None or d.kind != 'reg' or d.file != 's':
            return False
        dst = {d.first, d.first + 1}
        for o in inst.ops:
            if o is d or o.kind != 'reg' or o.file != 's':
                continue
            if dst & set(range(o.first, o.first + max(o.count, 1))):
                return True
        return False

    def mask_store(self, d, cond):
        """per-lane write of a lane mask: this half's bit of the thread's two bits"""
        if d.kind == 'null':
            return ''
        self.set_kind(d, 'mask')
        b = self.lane_bit_const()
        return '%s = (%s & ~%s) | ((%s) ? %s : 0u); %s = 0u;' % (self.reg(d, 0), self.reg(d, 0), b, cond, b,
                                                                 self.reg(d, 1))

    def mask_bit(self, o):
        """a lane mask operand: this half's bit (per-lane instruction), or any of the thread's two (scalar)"""
        if o.kind == 'reg' and o.file == 's' and o.first == 126:
            return 'EX' if self.h is not None else '(EXM != 0u)'
        if o.kind == 'reg' and o.file == 's':
            if self.mask_kind.get(o.first) == 'value':
                if self.h is None:
                    return '(lane_bits2(%s, %s) != 0u)' % (self.reg(o, 0), self.reg(o, 1))
                return 'lane_bit(%s, %s, LANE)' % (self.reg(o, 0), self.reg(o, 1))
            if self.h is None:
                return '(%s != 0u)' % self.reg(o, 0)
            return '((%s & %s) != 0u)' % (self.reg(o, 0), self.lane_bit_const())
        if o.kind == 'const':
            return 'true' if o.value else 'false'
        raise ValueError(o)

    def mask_val(self, o):
        """a lane mask operand of a scalar instruction as the thread's two bits"""
        if o.kind == 'reg' and o.file == 's' and o.first == 126:
            return 'EXM'
        if o.kind == 'reg' and o.file == 's':
            if self.mask_kind.get(o.first) == 'value':
                return 'lane_bits2(%s, %s)' % (self.reg(o, 0), self.reg(o, 1))
            return '(%s & LMASK)' % self.reg(o, 0)
        if o.kind == 'const':
            lo = o.value & 0xffffffff
            hi = 0xffffffff if o.text.startswith('-') else 0
            if lo == 0xffffffff and hi == 0xffffffff:
                return 'LMASK'
            if lo == 0 and hi == 0:
                return '0u'
            return 'lane_bits2(0x%08xu, 0x%08xu)' % (lo, hi)
        raise ValueError(o)

    def set_kind(self, o, kind):
        if o.kind == 'reg' and o.file == 's':
            self.mask_kind[o.first] = kind
            if kind == 'value':
                # every pair the written registers belong to: a wide load (x4, x8, x16) covers several pairs, a
                # single odd register half of one. (Only the first pair was reset before: a value loaded into a
                # later pair that had held a lane mask was still read as that mask's number.)
                for r in range(o.first, o.first + max(o.count, 1)):
                    self.mask_kind[r & ~1] = kind

    def cmp_expr(self, inst, base):
        m = re.match(r'v_cmpx?_(\w+?)_(f32|f16|u32|i32|u16|i16|u64|i64)$', base)
        if not m:
            raise ValueError(base)
        cond, ty = m.group(1), m.group(2)
        a, c = inst.ops[-2], inst.ops[-1]
        if ty == 'f32':
            x, y = self.src_f32(a, inst, 0), self.src_f32(c, inst, 1)
            if self.stage == 'cs':
                # compute: both operands of a float compare with denormals as signed zeros (the emulator's
                # flush_input_denorms: every compute program whose float mode does not keep them, i.e. the default);
                # a constant is flushed here, as the emulator flushes an immediate
                def flushed(o, e, k):
                    plain = not o.abs and not o.neg and (
                        inst.encoding != 'sdwa' or inst.mods.get('src%d_sel' % k, 'DWORD') == 'DWORD')
                    if o.kind == 'const' and plain:
                        bits = o.value & 0xffffffff
                        if (bits & 0x7fffffff) >= 0x00800000:
                            return e
                        return 'uintBitsToFloat(0x80000000u)' if bits & 0x80000000 else '0.0'
                    known = self.const_in_reg(o) if plain else None
                    if known is not None and (known & 0x7fffffff) >= 0x00800000:
                        return e           # the register holds a constant that is no denormal: nothing to flush
                    return 'flush_denorm(%s)' % e
                x, y = flushed(a, x, 0), flushed(c, y, 1)
        elif ty == 'f16':
            sel0 = inst.mods.get('src0_sel', 'DWORD') if inst.encoding == 'sdwa' else 'DWORD'
            sel1 = inst.mods.get('src1_sel', 'DWORD') if inst.encoding == 'sdwa' else 'DWORD'
            x = self.f16_operand(a, 1 if sel0 == 'WORD_1' else 0, inst)
            y = self.f16_operand(c, 1 if sel1 == 'WORD_1' else 0, inst)
        elif ty in ('u64', 'i64'):
            def wide(o):
                if o.kind == 'const':
                    return 'uint64_t(%du)' % o.value if o.value < 65 else 'uint64_t(0x%xul)' % o.value
                if o.kind == 'reg' and o.file == 's':
                    # a scalar pair: a value, or a lane mask as a number (the wave's ballot: mask_number)
                    return 'packUint2x32(uvec2(%s, %s))' % (self.src_u32(o, 0), self.src_u32(o, 1))
                return 'packUint2x32(uvec2(%s, %s))' % (self.reg(o, 0), self.reg(o, 1))
            x, y = wide(a), wide(c)
            if ty == 'i64':
                x, y = 'int64_t(%s)' % x, 'int64_t(%s)' % y
        else:
            x, y = self.src_int(a, inst, 0), self.src_int(c, inst, 1)
            if ty in ('u16', 'i16'):
                x, y = '(%s & 0xffffu)' % x, '(%s & 0xffffu)' % y
                if ty == 'i16':
                    x, y = 'bitfieldExtract(int(%s), 0, 16)' % x, 'bitfieldExtract(int(%s), 0, 16)' % y
            elif ty == 'i32':
                x, y = 'int(%s)' % x, 'int(%s)' % y
        ops = {'eq': '==', 'ne': '!=', 'lg': '!=', 'lt': '<', 'le': '<=', 'gt': '>', 'ge': '>='}
        if cond in ops:
            e = '%s %s %s' % (x, ops[cond], y)
            if ty in ('f32', 'f16') and cond in ('ne', 'lg'):
                e = '(%s %s %s)' % (x, '<', y) + ' || ' + '(%s %s %s)' % (x, '>', y)
            return e
        neg = {'neq': '==', 'nlt': '<', 'nle': '<=', 'ngt': '>', 'nge': '>=', 'nlg': None}
        if cond in neg and neg[cond]:
            return '!(%s %s %s)' % (x, neg[cond], y)
        if cond == 'class':
            return 'cmp_class(%s, %s)' % (x, y)
        raise ValueError(cond)

    def op_vcmp(self, inst):
        if inst.base == 'v_cmp_class_f32':
            return self.op_v_cmp_class_f32(inst)
        d = inst.ops[0] if len(inst.ops) == 3 else gcnisa.Operand('vcc')
        self.write_mask(inst, d, self.cmp_expr(inst, inst.base))

    def op_vcmpx(self, inst):
        if inst.base == 'v_cmpx_class_f32':
            a, m = inst.ops[-2], inst.ops[-1]
            cond = 'cmp_class(%s, %s)' % (self.src_f32(a, inst, 0), self.src_int(m, inst, 1))
        else:
            cond = self.cmp_expr(inst, inst.base.replace('v_cmpx_', 'v_cmp_'))
        self.emit('if (!(EX && (%s))) EXM &= ~%s;' % (cond, self.lane_bit_const()))

    # --- SALU
    def sval(self, o, i=0):
        return self.src_u32(o, i)

    def op_s_mov_b32(self, inst):
        d, a = inst.ops
        self.emit('%s = %s;' % (self.reg(d), self.sval(a)))
        self.set_kind(d, 'value')

    def op_s_movk_i32(self, inst):
        d, a = inst.ops
        v = a.value & 0xffff
        v = v - 0x10000 if v & 0x8000 else v
        self.emit('%s = %du;' % (self.reg(d), v & 0xffffffff))
        self.set_kind(d, 'value')

    def op_s_mov_b64(self, inst):
        d, a = inst.ops
        if d.first == 126:        # exec = mask
            self.emit('EXM = %s;' % self.mask_val(a))
            return
        if a.kind == 'reg' and a.first == 126:
            self.emit('%s = EXM; %s = 0u;' % (self.reg(d, 0), self.reg(d, 1)))
            self.set_kind(d, 'mask')
            return
        if a.kind == 'const':
            v = a.value if not (a.value & 0x80000000 and a.text.startswith('-')) else a.value
            self.emit('%s = %s; %s = %s;' % (self.reg(d, 0), '0x%08xu' % (a.value & 0xffffffff), self.reg(d, 1),
                                             '0xffffffffu' if a.text.startswith('-') else '0u'))
            self.set_kind(d, 'value')
            return
        self.emit('%s = %s; %s = %s;' % (self.reg(d, 0), self.reg(a, 0), self.reg(d, 1), self.reg(a, 1)))
        self.mask_kind[d.first] = self.mask_kind.get(a.first, 'value')

    def logic64(self, inst, fn_bits, fn_mask):
        d, a, c = inst.ops
        ka = 'mask' if (a.kind == 'reg' and (a.first == 126 or self.mask_kind.get(a.first) == 'mask')) else 'value'
        kc = 'mask' if (c.kind == 'reg' and (c.first == 126 or self.mask_kind.get(c.first) == 'mask')) else 'value'
        if a.kind == 'const':
            ka = kc
        if c.kind == 'const':
            kc = ka
        if ka == 'mask' or kc == 'mask':
            if ka != kc:
                self.notes.append('%05x %s mixes a lane mask and a value' % (inst.off, inst.text))
            r = fn_mask(self.mask_val(a), self.mask_val(c))
            if d.first == 126:
                self.emit('{ uint r_ = (%s) & LMASK; EXM = r_; SCC = r_ != 0u; }' % r)
            else:
                self.emit('{ uint r_ = (%s) & LMASK; %s = r_; %s = 0u; SCC = r_ != 0u; }' % (r, self.reg(d, 0),
                                                                                       self.reg(d, 1)))
                self.set_kind(d, 'mask')
            self.scc_note(inst)
            return
        lo = fn_bits(self.sval(a, 0), self.sval(c, 0))
        hi = fn_bits(self.sval(a, 1) if a.kind == 'reg' else ('0xffffffffu' if a.text.startswith('-') else '0u'),
                     self.sval(c, 1) if c.kind == 'reg' else ('0xffffffffu' if c.text.startswith('-') else '0u'))
        self.emit('{ uint lo_ = %s, hi_ = %s; %s = lo_; %s = hi_; SCC = (lo_ | hi_) != 0u; }' % (
            lo, hi, self.reg(d, 0), self.reg(d, 1)))
        self.set_kind(d, 'value')

    def scc_note(self, inst):
        pass

    def op_s_and_b64(self, inst):
        self.logic64(inst, lambda x, y: '(%s & %s)' % (x, y), lambda x, y: '(%s & %s)' % (x, y))

    def op_s_or_b64(self, inst):
        self.logic64(inst, lambda x, y: '(%s | %s)' % (x, y), lambda x, y: '(%s | %s)' % (x, y))

    def op_s_andn2_b64(self, inst):
        self.logic64(inst, lambda x, y: '(%s & ~%s)' % (x, y), lambda x, y: '(%s & ~%s)' % (x, y))

    def op_s_orn2_b64(self, inst):
        self.logic64(inst, lambda x, y: '(%s | ~%s)' % (x, y), lambda x, y: '(%s | ~%s)' % (x, y))

    def op_s_nand_b64(self, inst):
        self.logic64(inst, lambda x, y: '~(%s & %s)' % (x, y), lambda x, y: '~(%s & %s)' % (x, y))

    def op_s_xnor_b64(self, inst):
        self.logic64(inst, lambda x, y: '~(%s ^ %s)' % (x, y), lambda x, y: '~(%s ^ %s)' % (x, y))

    def op_s_nor_b64(self, inst):
        self.logic64(inst, lambda x, y: '~(%s | %s)' % (x, y), lambda x, y: '~(%s | %s)' % (x, y))

    def op_s_not_b64(self, inst):
        d, a = inst.ops
        if d.first == 126:
            # exec = ~mask (a value pair goes through its lanes' bits)
            self.emit('{ uint r_ = ~%s & LMASK; EXM = r_; SCC = r_ != 0u; }' % self.mask_val(a))
            return
        if a.kind == 'reg' and (a.first == 126 or self.mask_kind.get(a.first) == 'mask'):
            self.emit('%s = ~%s & LMASK; %s = 0u; SCC = %s != 0u;' % (self.reg(d, 0), self.mask_val(a),
                                                                  self.reg(d, 1), self.reg(d, 0)))
            self.set_kind(d, 'mask')
            return
        self.emit('%s = ~%s; %s = ~%s; SCC = (%s | %s) != 0u;' % (self.reg(d, 0), self.reg(a, 0), self.reg(d, 1),
                                                                  self.reg(a, 1), self.reg(d, 0), self.reg(d, 1)))
        self.set_kind(d, 'value')

    def saveexec(self, inst, fn):
        d, a = inst.ops
        if a.kind == 'reg' and a.file == 's' and a.first != 126 and abs(a.first - d.first) < 2:
            # the destination pair is also the source (s_and_saveexec_b64 s[2:3], s[2:3]): the hardware reads the
            # source before it writes the old exec to the destination
            self.emit('{ uint old_ = EXM; uint src_ = %s; %s = old_; %s = 0u; EXM = (%s) & LMASK; SCC = EXM != 0u; }' % (
                self.mask_val(a), self.reg(d, 0), self.reg(d, 1), fn('old_', 'src_')))
        else:
            self.emit('{ uint old_ = EXM; %s = old_; %s = 0u; EXM = (%s) & LMASK; SCC = EXM != 0u; }' % (
                self.reg(d, 0), self.reg(d, 1), fn('old_', self.mask_val(a))))
        self.set_kind(d, 'mask')

    def op_s_and_saveexec_b64(self, inst):
        self.saveexec(inst, lambda e, s: '(%s & %s)' % (s, e))

    def op_s_andn1_saveexec_b64(self, inst):       # EXEC = ~S0 & EXEC
        self.saveexec(inst, lambda e, s: '(~%s & %s)' % (s, e))

    def op_s_andn2_saveexec_b64(self, inst):       # EXEC = S0 & ~EXEC
        self.saveexec(inst, lambda e, s: '(%s & ~%s)' % (s, e))

    def op_s_or_saveexec_b64(self, inst):
        self.saveexec(inst, lambda e, s: '(%s | %s)' % (s, e))

    def op_s_orn2_saveexec_b64(self, inst):        # EXEC = S0 | ~EXEC
        self.saveexec(inst, lambda e, s: '(%s | ~%s)' % (s, e))

    def op_s_cselect_b32(self, inst):
        d, a, c = inst.ops
        self.emit('%s = SCC ? %s : %s;' % (self.reg(d), self.sval(a), self.sval(c)))
        self.set_kind(d, 'value')

    def op_s_cselect_b64(self, inst):
        d, a, c = inst.ops
        ka = a.kind == 'reg' and (a.first == 126 or self.mask_kind.get(a.first) == 'mask')
        kc = c.kind == 'reg' and (c.first == 126 or self.mask_kind.get(c.first) == 'mask')
        if ka or kc:
            self.emit('%s = SCC ? %s : %s; %s = 0u;' % (self.reg(d, 0), self.mask_val(a), self.mask_val(c),
                                                        self.reg(d, 1)))
            self.set_kind(d, 'mask')
            return
        self.emit('%s = SCC ? %s : %s; %s = SCC ? %s : %s;' % (
            self.reg(d, 0), self.sval(a, 0), self.sval(c, 0), self.reg(d, 1),
            self.sval(a, 1) if a.kind == 'reg' else '0u', self.sval(c, 1) if c.kind == 'reg' else '0u'))
        self.set_kind(d, 'value')

    def salu2(self, inst, expr, scc=None):
        d, a, c = inst.ops
        self.emit('{ uint r_ = %s; %s%s = r_; }' % (expr % (self.sval(a), self.sval(c)),
                                                   ('SCC = %s; ' % scc) if scc else '', self.reg(d)))
        self.set_kind(d, 'value')

    def op_s_add_i32(self, inst):
        self.salu2(inst, 'uint(int(%s) + int(%s))')

    def op_s_sub_i32(self, inst):
        self.salu2(inst, 'uint(int(%s) - int(%s))')

    def op_s_mul_i32(self, inst):
        self.salu2(inst, '(%s * %s)')

    def op_s_mul_hi_u32(self, inst):
        self.salu2(inst, 'mulhi_u32(%s, %s)')

    def op_s_and_b32(self, inst):
        d, a, c = inst.ops
        self.emit('%s = %s & %s; SCC = %s != 0u;' % (self.reg(d), self.sval(a), self.sval(c), self.reg(d)))
        self.set_kind(d, 'value')

    def op_s_or_b32(self, inst):
        d, a, c = inst.ops
        self.emit('%s = %s | %s; SCC = %s != 0u;' % (self.reg(d), self.sval(a), self.sval(c), self.reg(d)))
        self.set_kind(d, 'value')

    def op_s_xor_b32(self, inst):
        d, a, c = inst.ops
        self.emit('%s = %s ^ %s; SCC = %s != 0u;' % (self.reg(d), self.sval(a), self.sval(c), self.reg(d)))
        self.set_kind(d, 'value')

    def op_s_min_u32(self, inst):
        self.salu2(inst, '(%s < %s ? %s : %s)' % ('%s', '%s', self.sval(inst.ops[1]), self.sval(inst.ops[2])),
                   '%s < %s' % (self.sval(inst.ops[1]), self.sval(inst.ops[2])))

    def op_s_max_u32(self, inst):
        self.salu2(inst, '(%s > %s ? %s : %s)' % ('%s', '%s', self.sval(inst.ops[1]), self.sval(inst.ops[2])),
                   '%s > %s' % (self.sval(inst.ops[1]), self.sval(inst.ops[2])))

    def movrel_regs(self, first):
        """the VGPRs a relative (M0-indexed) access from `first` may reach: up to the program's highest VGPR"""
        regs = list(range(first, max(self.vgpr_limit, first + 1)))
        for n in regs:
            self.used_v.add(n)
        return regs

    def op_v_movrels_b32(self, inst):
        # D = VGPR[S + M0]
        d, a = inst.ops[:2]
        cases = ' '.join('case %du: r_ = v%d_%d; break;' % (n, n, self.h) for n in self.movrel_regs(a.first))
        self.emit('if (EX) { uint r_ = 0u; switch (%du + s124) { %s default: break; } %s = r_; }' % (
            a.first, cases, self.reg(d)))
        self.used_s.add(124)

    def op_v_movreld_b32(self, inst):
        # VGPR[D + M0] = S
        d, a = inst.ops[:2]
        x = self.src_u32(a)
        cases = ' '.join('case %du: v%d_%d = x_; break;' % (n, n, self.h) for n in self.movrel_regs(d.first))
        self.emit('if (EX) { uint x_ = %s; switch (%du + s124) { %s default: break; } }' % (x, d.first, cases))
        self.used_s.add(124)

    def op_v_movrelsd_b32(self, inst):
        # VGPR[D + M0] = VGPR[S + M0]
        d, a = inst.ops[:2]
        reads = ' '.join('case %du: r_ = v%d_%d; break;' % (n, n, self.h) for n in self.movrel_regs(a.first))
        writes = ' '.join('case %du: v%d_%d = r_; break;' % (n, n, self.h) for n in self.movrel_regs(d.first))
        self.emit('if (EX) { uint r_ = 0u; switch (%du + s124) { %s default: break; } switch (%du + s124) { %s '
                  'default: break; } }' % (a.first, reads, d.first, writes))
        self.used_s.add(124)

    def vertex_input(self, inst, d):
        """an embedded vertex fetch as Kyty's vertex input (Translate TranslateEmbeddedFetch): component c of the result
        is the attribute's component (dst_sel - 4) % the format's components, or 0 / 1 for dst_sel 0 / 1 (the V# Kyty
        built the pipeline with, from the record's fetch_resource line); False when the record does not cover it"""
        a = self.fetch_map[inst.off]
        g = self.gfx
        res = next((r for r in g.fetch_resources if r.get('attr') == str(a) and r.get('vsharp')), None)
        inp = next((x for x in g.inputs if x.get('name') == 'in_attr_%d' % a), None)
        if res is None or inp is None or inst.mods.get('d16'):
            return False
        loc = int(inp['location'])
        info = g.interface.get(('in', loc, 0))
        if info is None or info['array'] is not None:
            return False
        w3 = res['vsharp'][3]
        fmt = (w3 >> 12) & 0x7f
        entry = prelude.format_table()[fmt] if fmt < len(prelude.format_table()) else 0
        ncomp = (entry & 7) if entry else (3 if 30 <= fmt <= 43 else (4 if 44 <= fmt <= 55 else 0))
        ftype = (entry >> 9) if entry else (0 if fmt in (36, 43) else ((fmt - 30) % 7 + 1 if fmt <= 43 else
                                                                     (fmt - 44) % 6 + 1))
        integer = ftype in (5, 6)
        if ncomp == 0:
            return False
        comps = len(inst.base.rsplit('_', 1)[1])
        writes = []
        for c in range(comps):
            sel = (w3 >> (3 * c)) & 7
            if sel == 0:
                e = '0u'
            elif sel == 1:
                e = '1u' if integer else '0x3f800000u'
            elif 4 <= sel <= 7:
                m = (sel - 4) % ncomp
                if m >= info['n']:
                    return False
                comp = 'ATTR%d' % a if info['n'] == 1 else 'ATTR%d.%s' % (a, 'xyzw'[m])
                e = 'floatBitsToUint(%s)' % comp if info['type'] == 'float' else 'uint(%s)' % comp
            else:
                return False
            writes.append('%s = %s;' % (self.reg(d, c), e))
        self.vs_inputs[a] = (loc, info)
        self.emit('if (EX) { %s }' % ' '.join(writes))
        return True

    def op_v_bfrev_b32(self, inst):
        d, a = inst.ops[:2]
        self.write_v_u32(inst, d, 'bitfieldReverse(%s)' % self.src_int(a, inst, 0))

    def op_v_sad_u32(self, inst):
        d, a, c, e = inst.ops[:4]
        x, y = self.src_int(a, inst, 0), self.src_int(c, inst, 1)
        self.write_v_u32(inst, d, '((max(%s, %s) - min(%s, %s)) + %s)' % (x, y, x, y, self.src_int(e, inst, 2)))

    def op_s_not_b32(self, inst):
        d, a = inst.ops
        self.emit('%s = ~%s; SCC = %s != 0u;' % (self.reg(d), self.sval(a), self.reg(d)))
        self.set_kind(d, 'value')

    def op_s_nor_b32(self, inst):
        d, a, c = inst.ops
        self.emit('%s = ~(%s | %s); SCC = %s != 0u;' % (self.reg(d), self.sval(a), self.sval(c), self.reg(d)))
        self.set_kind(d, 'value')

    def op_s_nand_b32(self, inst):
        d, a, c = inst.ops
        self.emit('%s = ~(%s & %s); SCC = %s != 0u;' % (self.reg(d), self.sval(a), self.sval(c), self.reg(d)))
        self.set_kind(d, 'value')

    def op_s_andn2_b32(self, inst):
        d, a, c = inst.ops
        self.emit('%s = %s & ~%s; SCC = %s != 0u;' % (self.reg(d), self.sval(a), self.sval(c), self.reg(d)))
        self.set_kind(d, 'value')

    def op_s_bfm_b64(self, inst):
        """s_bfm_b64 d, a, c: d = ((1 << a[5:0]) - 1) << c[5:0] (64 bits)"""
        d, a, c = inst.ops
        if d.kind == 'reg' and d.first == 126:
            # exec = a run of lanes (e.g. s_bfm_b64 exec, 32, 32: the upper half of the wave): the thread's lane bits
            # of the mask. Was written to plain s126/s127 variables until 2026-12-04, which left exec unchanged
            # (found by Kyty's check mode in a 64-lane prefix sum: both halves added the lower half's total)
            self.emit('{ uint64_t m_ = ((1ul << uint64_t(%s & 63u)) - 1ul) << uint64_t(%s & 63u); '
                      'EXM = lane_bits2(uint(m_), uint(m_ >> 32)); }' % (self.sval(a), self.sval(c)))
            return
        self.emit('{ uint64_t m_ = ((1ul << uint64_t(%s & 63u)) - 1ul) << uint64_t(%s & 63u); %s = uint(m_); %s = uint(m_ >> 32); }'
                  % (self.sval(a), self.sval(c), self.reg(d, 0), self.reg(d, 1)))
        self.set_kind(d, 'value')

    def op_s_min_i32(self, inst):
        self.salu2(inst, '(int(%s) < int(%s) ? %s : %s)' % ('%s', '%s', self.sval(inst.ops[1]), self.sval(inst.ops[2])),
                   'int(%s) < int(%s)' % (self.sval(inst.ops[1]), self.sval(inst.ops[2])))

    def op_s_max_i32(self, inst):
        self.salu2(inst, '(int(%s) > int(%s) ? %s : %s)' % ('%s', '%s', self.sval(inst.ops[1]), self.sval(inst.ops[2])),
                   'int(%s) > int(%s)' % (self.sval(inst.ops[1]), self.sval(inst.ops[2])))

    def op_s_abs_i32(self, inst):
        d, a = inst.ops
        self.emit('%s = uint(abs(int(%s))); SCC = %s != 0u;' % (self.reg(d), self.sval(a), self.reg(d)))
        self.set_kind(d, 'value')

    def lshl_add(self, inst, n):
        """s_lshl<n>_add_u32: d = (a << n) + c, SCC = the carry out of 32 bits"""
        d, a, c = inst.ops
        self.emit('{ uint64_t r_ = (uint64_t(%s) << %dul) + uint64_t(%s); SCC = (r_ >> 32) != 0ul; %s = uint(r_); }' % (
            self.sval(a), n, self.sval(c), self.reg(d)))
        self.set_kind(d, 'value')

    def op_s_lshl1_add_u32(self, inst):
        self.lshl_add(inst, 1)

    def op_s_lshl2_add_u32(self, inst):
        self.lshl_add(inst, 2)

    def op_s_lshl3_add_u32(self, inst):
        self.lshl_add(inst, 3)

    def op_s_lshl4_add_u32(self, inst):
        self.lshl_add(inst, 4)

    def op_s_getpc_b64(self, inst):
        """the program counter: only as the base of constant tables in the code, which the translation embeds
        (code_tables); the pair itself is never read otherwise"""
        d = inst.ops[0]
        if inst.off not in getattr(self, 'getpc_ok', set()):
            self.unknown['s_getpc_b64 (other than constant tables)'] += 1
        self.emit('%s = 0u; %s = 0u;' % (self.reg(d, 0), self.reg(d, 1)))
        self.set_kind(d, 'value')

    def op_s_lshl_b32(self, inst):
        d, a, c = inst.ops
        self.emit('%s = %s << (%s & 31u); SCC = %s != 0u;' % (self.reg(d), self.sval(a), self.sval(c), self.reg(d)))
        self.set_kind(d, 'value')

    def op_s_lshl_b64(self, inst):
        d, a, c = inst.ops
        lo = self.sval(a, 0)
        hi = self.sval(a, 1) if a.kind == 'reg' else '0u'
        self.emit('{ uint64_t t_ = packUint2x32(uvec2(%s, %s)) << (%s & 63u); %s = uint(t_); %s = uint(t_ >> 32); '
                  'SCC = t_ != 0ul; }' % (lo, hi, self.sval(c), self.reg(d, 0), self.reg(d, 1)))
        self.set_kind(d, 'value')

    def write_s64(self, d, expr64):
        """a 64-bit scalar result (uint64_t expression); exec takes the thread's lane bits of it"""
        if d.kind == 'reg' and d.first == 126:
            self.emit('{ uint64_t t_ = %s; EXM = lane_bits2(uint(t_), uint(t_ >> 32)); SCC = t_ != 0ul; }' % expr64)
            return
        self.emit('{ uint64_t t_ = %s; %s = uint(t_); %s = uint(t_ >> 32); SCC = t_ != 0ul; }' % (
            expr64, self.reg(d, 0), self.reg(d, 1)))
        self.set_kind(d, 'value')

    def s64(self, o):
        """a 64-bit scalar source as uint64_t (inline constants sign-extend)"""
        if o.kind == 'const':
            hi = 0xffffffff if o.text.startswith('-') else 0
            return '0x%08x%08xul' % (hi, o.value & 0xffffffff)
        if o.kind == 'reg' and o.first == 126:
            raise ValueError('exec as a 64-bit value source')
        return 'packUint2x32(uvec2(%s, %s))' % (self.sval(o, 0), self.sval(o, 1))

    def op_s_lshr_b64(self, inst):
        d, a, c = inst.ops
        self.write_s64(d, '(%s >> (%s & 63u))' % (self.s64(a), self.sval(c)))

    def op_s_bfe_u64(self, inst):
        d, a, c = inst.ops
        # src1: offset [5:0], width [22:16]
        self.write_s64(d, 'bfe_u64(%s, %s)' % (self.s64(a), self.sval(c)))

    def op_s_bfm_b32(self, inst):
        d, a, c = inst.ops
        self.emit('%s = ((1u << (%s & 31u)) - 1u) << (%s & 31u);' % (self.reg(d), self.sval(a), self.sval(c)))
        self.set_kind(d, 'value')

    def op_s_sub_u32(self, inst):
        d, a, c = inst.ops
        self.emit('{ uint x_ = %s, y_ = %s; %s = x_ - y_; SCC = y_ > x_; }' % (self.sval(a), self.sval(c), self.reg(d)))
        self.set_kind(d, 'value')

    def op_s_subb_u32(self, inst):
        d, a, c = inst.ops
        self.emit('{ uint x_ = %s, y_ = %s, b_ = SCC ? 1u : 0u; %s = x_ - y_ - b_; SCC = uint64_t(y_) + b_ > '
                  'uint64_t(x_); }' % (self.sval(a), self.sval(c), self.reg(d)))
        self.set_kind(d, 'value')

    def lane_mask_operand(self, o):
        """an SGPR (or exec) operand that holds a lane mask: (expression of the thread's two bits, word 0/1)"""
        if o.kind != 'reg' or o.file != 's':
            return None
        even = o.first & ~1
        if even == 126:
            return 'EXM', o.first & 1
        if self.mask_kind.get(even) == 'mask':
            return '(%s & LMASK)' % ('s%d' % even), o.first & 1
        return None

    def mbcnt_ballot(self, inst):
        """v_mbcnt with a lane mask operand counts the wave's bits: the ballot runs for every thread (scalar
        statement before the per-half ones)"""
        m = self.lane_mask_operand(inst.ops[1])
        if m is None:
            return
        self.h = None
        self.ballot_uses.add(inst.off)
        self.emit('uvec2 mbm_%x_ = wave_ballot2((%s & 1u) != 0u, (%s & 2u) != 0u);' % (inst.off, m[0], m[0]))

    def mbcnt_word(self, inst, o, word):
        m = self.lane_mask_operand(o)
        if m is not None:
            return 'mbm_%x_.%s' % (inst.off, 'xy'[m[1]])
        if o.kind == 'const':
            v = o.value & 0xffffffff
            if word == 1 and o.text.startswith('-'):
                v = 0xffffffff
            return '0x%08xu' % v
        return self.src_int(o, inst, 0)

    def op_v_mbcnt_lo_u32_b32(self, inst):
        d, m, c = inst.ops
        self.write_v_u32(inst, d, '(uint(bitCount(%s & (LANE < 32u ? ((1u << LANE) - 1u) : 0xffffffffu))) + %s)' % (
            self.mbcnt_word(inst, m, 0), self.src_int(c, inst, 1)))

    def op_v_mbcnt_hi_u32_b32(self, inst):
        d, m, c = inst.ops
        self.write_v_u32(inst, d, '(uint(bitCount(%s & (LANE < 32u ? 0u : ((1u << (LANE - 32u)) - 1u)))) + %s)' % (
            self.mbcnt_word(inst, m, 1), self.src_int(c, inst, 1)))

    def op_s_bcnt1_i32_b64(self, inst):
        d, a = inst.ops
        m = self.lane_mask_operand(a)
        if m is not None:
            self.ballot_uses.add(inst.off)
            self.emit('{ uvec2 b_ = wave_ballot2((%s & 1u) != 0u, (%s & 2u) != 0u); %s = uint(bitCount(b_.x) + '
                      'bitCount(b_.y)); SCC = %s != 0u; }' % (m[0], m[0], self.reg(d), self.reg(d)))
        else:
            hi = self.sval(a, 1) if a.kind == 'reg' else ('0xffffffffu' if a.text.startswith('-') else '0u')
            self.emit('%s = uint(bitCount(%s) + bitCount(%s)); SCC = %s != 0u;' % (
                self.reg(d), self.sval(a, 0), hi, self.reg(d)))
        self.set_kind(d, 'value')

    def op_s_bcnt1_i32_b32(self, inst):
        d, a = inst.ops
        self.emit('%s = uint(bitCount(%s)); SCC = %s != 0u;' % (self.reg(d), self.sval(a), self.reg(d)))
        self.set_kind(d, 'value')

    def op_s_flbit_i32_b32(self, inst):
        # the number of zero bits in front of the highest set bit, -1 for 0
        d, a = inst.ops
        self.emit('{ uint x_ = %s; %s = x_ != 0u ? uint(31 - findMSB(x_)) : 0xffffffffu; }' % (self.sval(a), self.reg(d)))
        self.set_kind(d, 'value')

    def op_v_ffbl_b32(self, inst):
        # the index of the lowest set bit, -1 for 0
        d, a = inst.ops
        self.write_v_u32(inst, d, 'uint(findLSB(%s))' % self.src_u32(a))

    def op_v_ffbh_u32(self, inst):
        # the number of zero bits in front of the highest set bit, -1 for 0
        d, a = inst.ops
        x = self.src_u32(a)
        self.write_v_u32(inst, d, '(%s != 0u ? uint(31 - findMSB(%s)) : 0xffffffffu)' % (x, x))

    def op_s_brev_b32(self, inst):
        d, a = inst.ops
        self.emit('%s = bitfieldReverse(%s);' % (self.reg(d), self.sval(a)))
        self.set_kind(d, 'value')

    def op_s_bitcmp0_b32(self, inst):
        a, c = inst.ops
        self.emit('SCC = ((%s >> (%s & 31u)) & 1u) == 0u;' % (self.sval(a), self.sval(c)))

    def op_s_add_u32(self, inst):
        d, a, c = inst.ops
        self.emit('{ uint x_ = %s, y_ = %s; %s = x_ + y_; SCC = uint64_t(x_) + uint64_t(y_) > 0xfffffffful; }' % (
            self.sval(a), self.sval(c), self.reg(d)))
        self.set_kind(d, 'value')

    def op_s_addc_u32(self, inst):
        d, a, c = inst.ops
        self.emit('{ uint x_ = %s, y_ = %s, c_ = SCC ? 1u : 0u; %s = x_ + y_ + c_; '
                  'SCC = uint64_t(x_) + uint64_t(y_) + uint64_t(c_) > 0xfffffffful; }' % (
                      self.sval(a), self.sval(c), self.reg(d)))
        self.set_kind(d, 'value')

    def op_s_ff1_i32_b64(self, inst):
        d, a = inst.ops
        if a.kind == 'reg' and (a.first == 126 or self.mask_kind.get(a.first) == 'mask'):
            # a lane mask read as data: the wave's 64 bits
            self.ballot_uses.add(inst.off)
            m = self.mask_val(a)
            self.emit('{ uvec2 b_ = wave_ballot2((%s & 1u) != 0u, (%s & 2u) != 0u); %s = b_.x != 0u ? '
                      'uint(findLSB(b_.x)) : (b_.y != 0u ? 32u + uint(findLSB(b_.y)) : 0xffffffffu); }' % (
                          m, m, self.reg(d)))
            self.set_kind(d, 'value')
            return
        self.emit('{ uint lo_ = %s, hi_ = %s; %s = lo_ != 0u ? uint(findLSB(lo_)) : (hi_ != 0u ? 32u + uint(findLSB(hi_)) '
                  ': 0xffffffffu); }' % (self.sval(a, 0), self.sval(a, 1), self.reg(d)))
        self.set_kind(d, 'value')

    def op_s_ff1_i32_b32(self, inst):
        d, a = inst.ops
        self.emit('{ uint x_ = %s; %s = x_ != 0u ? uint(findLSB(x_)) : 0xffffffffu; }' % (self.sval(a), self.reg(d)))
        self.set_kind(d, 'value')

    def op_s_bitset0_b32(self, inst):
        # D.u[S0.u[4:0]] = 0: the other bits of the destination stay
        d, a = inst.ops
        self.emit('%s = %s & ~(1u << (%s & 31u));' % (self.reg(d), self.sval(d), self.sval(a)))
        self.set_kind(d, 'value')

    def s_bitset_b64(self, inst, one):
        d, a = inst.ops
        if d.first == 126 or self.mask_kind.get(d.first & ~1) == 'mask':
            # a lane mask: the bit is a lane's; the thread whose lane it is has it (lane pairs: bit 0 lane j, bit 1
            # lane j + 32)
            name = 'EXM' if d.first == 126 else self.reg(d, 0)
            bit = '((LANE0 == i_ ? 1u : 0u) | (LANE1 == i_ ? 2u : 0u))'
            self.emit('{ uint i_ = %s & 63u; %s = (%s %s) & LMASK; }' % (
                self.sval(a), name, name, ('| %s' % bit) if one else ('& ~%s' % bit)))
            return
        lo, hi = self.reg(d, 0), self.reg(d, 1)
        op = '|= ' if one else '&= ~'
        self.emit('{ uint i_ = %s & 63u; if (i_ < 32u) %s %s(1u << i_); else %s %s(1u << (i_ - 32u)); }' % (
            self.sval(a), lo, op, hi, op))
        self.set_kind(d, 'value')

    def op_s_bitset0_b64(self, inst):
        self.s_bitset_b64(inst, False)

    def op_s_bitset1_b64(self, inst):
        self.s_bitset_b64(inst, True)

    def op_s_bitset1_b32(self, inst):
        d, a = inst.ops
        self.emit('%s = %s | (1u << (%s & 31u));' % (self.reg(d), self.sval(d), self.sval(a)))
        self.set_kind(d, 'value')

    def op_s_bitcmp1_b32(self, inst):
        a, c = inst.ops
        self.emit('SCC = ((%s >> (%s & 31u)) & 1u) != 0u;' % (self.sval(a), self.sval(c)))

    def op_scmp(self, inst):
        m = re.match(r's_cmp_(eq|lg|lt|le|gt|ge)_(u32|i32|u64)$', inst.base)
        a, c = inst.ops
        if m.group(2) == 'u64':
            def w64(o):
                if o.kind == 'const':
                    return '%dul' % ((o.value & 0xffffffff) | ((0xffffffff if o.text.startswith('-') else 0) << 32))
                return 'packUint2x32(uvec2(%s, %s))' % (self.sval(o, 0), self.sval(o, 1))
            x, y = w64(a), w64(c)
        else:
            x, y = self.sval(a), self.sval(c)
        if m.group(2) == 'i32':
            x, y = 'int(%s)' % x, 'int(%s)' % y
        rel = {'eq': '==', 'lg': '!=', 'lt': '<', 'le': '<=', 'gt': '>', 'ge': '>='}[m.group(1)]
        self.emit('SCC = %s %s %s;' % (x, rel, y))

    def op_scmpk(self, inst):
        """s_cmpk_<rel>_<type> s, simm16: SCC = s rel the 16-bit constant (sign-extended for i32, zero for u32)"""
        m = re.match(r's_cmpk_(eq|lg|lt|le|gt|ge)_(u32|i32)$', inst.base)
        if m is None:
            self.unknown[inst.op] += 1
            return
        a, k = inst.ops
        v = k.value & 0xffff
        if m.group(2) == 'i32':
            v = v - 0x10000 if v & 0x8000 else v
            x, y = 'int(%s)' % self.sval(a), '%d' % v
        else:
            x, y = self.sval(a), '%du' % v
        rel = {'eq': '==', 'lg': '!=', 'lt': '<', 'le': '<=', 'gt': '>', 'ge': '>='}[m.group(1)]
        self.emit('SCC = %s %s %s;' % (x, rel, y))

    # --- scalar memory
    def kyty_flat(self, slot):
        """flattened word `slot` of the module's block: a uniform block (declared as 1024 vectors of four words) or,
        when the record says so, a storage block of dwords"""
        if self.kyty is not None and not self.kyty.flat_uniform:
            return 'kflat.w[%du]' % slot
        return 'kflat.v[%du].%s' % (slot >> 2, 'xyzw'[slot & 3])

    def kyty_real_dwords(self, inst, dwords):
        """dwords of this scalar load's destination that hold what the guest memory holds (a flattened word, a
        dword read in the shader): a V# made of such words can be used as a descriptor at run time (kyty_dma)"""
        if not hasattr(self, 'kyty_real'):
            self.kyty_real = set()
        self.kyty_real.update((inst.off, k) for k in dwords)

    def kyty_dma_capable(self):
        k = self.kyty
        return k is not None and 'BdaPagetable' in k.bindings and 'FaultBuffer' in k.bindings and \
            getattr(self, 'kbufmap', None) is not None and not os.environ.get('SHADER_SR_NO_KYTY_DMA')

    def kyty_dma(self, inst):
        """Is this buffer access (vector, or s_buffer_load) one the emulator's module makes by guest address? It
        fits no buffer of the record (kyty_if.BufferMap), the module has the page table, and every word of the V# is
        a value loaded from guest memory (kyty_real_dwords). A code table is not (the access is served from the
        embedded table)."""
        if not self.kyty_dma_capable() or inst.off in self.kbufmap.source or inst.off in self.kbufmap.multi or \
                getattr(self, 'code_tables', {}).get(inst.off) is not None:
            return False
        producers = self.kbufmap.producers.get(inst.off)
        real = getattr(self, 'kyty_real', set())
        return producers is not None and all(p is not None and p in real for p in producers)

    def kyty_unanchored(self, inst):
        """an access of a module with the page table that neither a buffer of the record nor a load by address
        serves: reported (before the page table was used, these went through the handle arithmetic unnoticed)"""
        if self.kyty_dma_capable() and inst.off not in self.kbufmap.source and \
                getattr(self, 'code_tables', {}).get(inst.off) is None and not self.kyty_unbound(inst):
            if inst.off in self.kbufmap.multi:
                self.unknown['%s through a table whose buffers the module picks at run time (%d buffers of the '
                             'record; not built)' % (inst.base, len(self.kbufmap.multi[inst.off]))] += 1
            else:
                self.unknown['%s through a V# that fits no buffer of the record (by guest address: not built)' %
                             inst.base] += 1
            return True
        return False

    def kyty_pointer(self, node):
        """The 64-bit pointer of chain node `node` as two expressions (low, high) the module has at run time, or None:
        a user data pair the module gets as values (the record's user_data_registers; the pair still holds the user
        data where the node is used: scalar_reach), or a pointer loaded through the chains whose two dwords the
        plan gives flattened words (the emulator's module reads the pointer from those words). Only with the
        module's page table bindings."""
        k = self.kyty
        if k is None or node is None or node >= len(self.reach) or 'BdaPagetable' not in k.bindings or \
                'FaultBuffer' not in k.bindings:
            return None
        kind, a, b = self.reach[node][:3]
        if kind == 'user':
            if a in k.user_registers and a + 1 in k.user_registers:
                self.used_s.update((a, a + 1))
                return 's%d' % a, 's%d' % (a + 1)
            return None
        if kind == 'load' and a < len(self.kyty_bases) and self.kyty_bases[a] is not None:
            lo = self.kyty_slots.get(self.kyty_bases[a] + b)
            hi = self.kyty_slots.get(self.kyty_bases[a] + b + 4)
            if lo is not None and hi is not None:
                return self.kyty_flat(lo), self.kyty_flat(hi)
        return None

    def kyty_sload(self, inst):
        """s_load with the emulator module's interface: every dword the load reads is known by its place in the
        scalar load chains; the record's walk gives the guest address of the chain's node, and with it the dword's
        slot: a flattened word (read from the module's block), a word of a buffer descriptor (the four words become
        the buffer's handle), or a pointer the emulator only follows (no value needed: loads through it are resolved
        the same way)"""
        d, base, off = inst.ops
        imm = int(inst.mods.get('offset', '0'), 0)
        node = self.sload_node.get(inst.off)
        base_address = self.kyty_bases[node] if node is not None and node < len(self.kyty_bases) else None
        if off.kind not in ('null', 'const') or base_address is None:
            pointer = self.kyty_pointer(node)
            if pointer is None:
                self.unknown['s_load outside the walked chains'] += 1
                self.emit('/* UNHANDLED %s (no walked chain) */' % inst.text)
                return
            # a table indexed at run time: by guest address through the module's page table, as the emulator's
            # module reads it (spirvEmitterMemory.cpp GuestAddress, a scalar address load: the base's low word, the
            # offset register and the constant each lose their two low bits; one load per dword)
            o = '0u' if off.kind == 'null' else ('%du' % off.value if off.kind == 'const' else self.sval(off))
            stmts = ['uint64_t a_ = packUint2x32(uvec2(%s & ~3u, %s)) + uint64_t(%s & ~3u);' % (pointer[0], pointer[1], o)]
            for k in range(d.count):
                c = (imm + 4 * k) & 0xfffffffc
                c = c - (1 << 32) if c & 0x80000000 else c          # the constant is signed
                stmts.append('uint t%d_ = kdma_load32(a_ %s %dul);' % (k, '+' if c >= 0 else '-', abs(c)))
            stmts += ['%s = t%d_;' % (self.reg(d, k), k) for k in range(d.count)]
            self.emit('{ %s }' % ' '.join(stmts))
            self.kyty_dma_used = True
            self.kyty_real_dwords(inst, range(d.count))
            self.counts['scalar loads by guest address (page table)'] = self.counts.get(
                'scalar loads by guest address (page table)', 0) + 1
            self.set_kind(d, 'value')
            return
        a0 = base_address + imm + (off.value if off.kind == 'const' else 0)
        stmts = []
        for k in range(d.count):
            a = a0 + 4 * k
            word = self.kyty.descriptor_word(a)
            if word is not None and a in self.kyty_slots and getattr(self, 'kbufmap', None) is not None and \
                    (inst.off, k) in self.kbufmap.numeric_loads:
                # a word of a buffer descriptor that the plan also reads as a number (it has a flattened word of its
                # own: the program computes with it, e.g. the element count): the register gets the number, as in
                # the emulator's module; the accesses through this V# take their buffer from the record by first use
                # (mubuf_addr: kyty_raw_buffer)
                stmts.append('%s = %s;' % (self.reg(d, k), self.kyty_flat(self.kyty_slots[a])))
                self.kyty_real_dwords(inst, [k])
                if not hasattr(self, 'raw_loads'):
                    self.raw_loads = set()
                self.raw_loads.add((inst.off, k))
                self.unknown_note('descriptor words the program also reads as numbers')
            elif word is not None:
                # a word of a buffer descriptor: the handle's word (prelude KYTY_MEMORY); the registers may be put
                # together with moves afterwards
                b, w = word
                stmts.append('%s = %s;' % (self.reg(d, k), self.kyty.handle_word(b, w)))
            elif a in self.kyty_pointers:
                # a pointer the emulator follows on the CPU, or a word of an image / sampler descriptor (the module
                # binds those): the translation needs no value, also where the plan gives the word a slot
                stmts.append('%s = 0u;' % self.reg(d, k))
            elif a in self.kyty_slots:
                stmts.append('%s = %s;' % (self.reg(d, k), self.kyty_flat(self.kyty_slots[a])))
                self.kyty_real_dwords(inst, [k])
            elif inst.off in getattr(self, 'sgpr_live_out', {}) and \
                    's%d' % (d.first + k) not in self.sgpr_live_out[inst.off]:
                # no slot in the module's plan, and the program never reads the register again before it writes it
                # (sgpr_live_out): a dword of a wide load that is not used
                stmts.append('%s = 0u;' % self.reg(d, k))
                self.unknown_note('scalar load dwords without a slot that the program never reads')
            else:
                self.unknown['s_load of a dword without a slot'] += 1
                stmts.append('%s = 0u; /* UNHANDLED: no slot for 0x%x */' % (self.reg(d, k), a))
        self.emit(' '.join(stmts))
        self.set_kind(d, 'value')

    def op_sload(self, inst):
        if self.kyty is not None:
            return self.kyty_sload(inst)
        d, base, off = inst.ops
        n = d.count
        # gfx10 SMEM: the offset operand is an immediate or an SGPR (soffset), plus an immediate offset:N modifier
        imm = int(inst.mods.get('offset', '0'), 0)
        if off.kind == 'null':
            offset = '%dul' % imm
        elif off.kind == 'const':
            offset = '%dul' % (off.value + imm)
        else:
            offset = '(uint64_t(%s) + %dul)' % (self.sval(off), imm)
        addr = 'packUint2x32(uvec2(%s, %s & 0xffffu))' % (self.reg(base, 0), self.reg(base, 1))
        # one translation per load (at its first dword: a load does not cross a 16 KB page): through the snapshot
        # entry of the load's reach node (scalar_reach); a pointer the chains do not reach (loaded at a run-time
        # offset, computed) is read through the page table, as the emulator's own translation reads it
        node = getattr(self, 'sload_node', {}).get(inst.off)
        ga = '%s + %s' % (addr, offset)
        if self.stage != 'cs':
            # graphics: one guest lane per invocation, so the scalar address is the same in every invocation of the
            # subgroup (one draw's user data); saying so lets the compiler use uniform loads
            ga = 'uniform64(%s)' % ga
        xl = ('sxlate_k(%du, %s, %du)' % (node, ga, 4 * n) if node is not None else 'xlate(%s)' % ga)
        loads = ' '.join('%s = sld32(d_ == 0ul ? 0ul : d_ + %dul);' % (self.reg(d, k), 4 * k) for k in range(n))
        if self.images is not None and inst.off in self.images.heap_loads:
            loads += ' TADDR_%x = %s + %s;' % (inst.off, addr, offset)
        self.emit('{ uint64_t d_ = %s; %s probe_sload(%s + %s, %s); }' % (
            xl, loads, addr, offset, self.reg(d, 0)))
        self.set_kind(d, 'value')

    def kyty_table_dword(self, sb, off, imm, k):
        """Dword k of an s_buffer_load that the emulator's module reads in the shader (not from the flattened block),
        as that module reads it (spirvEmitterMemory.cpp, scalar buffer load):
          index   = (offset >> 2) + (constant >> 2): the register (or immediate) offset and the constant part are
                    shifted separately
          element = index + (byte offset of the buffer's first byte in its bound range >> 2)
          a buffer with a uniform view: that view while element < 16384 (always, for a constant index below
          16384 - 64), 0 when element >= size >> 2 (no size check for a constant-only buffer); beyond the view, and
          for a buffer without one, the storage view (element clamped to 0x3fffffff for a register offset; the
          device's robust access bounds it)"""
        const = off.kind in ('null', 'const')
        if const:
            number = ((off.value if off.kind == 'const' else 0) >> 2) + ((imm + 4 * k) >> 2)
            index = '%du' % number
        else:
            number = None
            index = '((%s >> 2) + %du)' % (self.sval(off), (imm + 4 * k) >> 2)
        element = '(%s + (%s >> 2))' % (index, self.kyty.offset_expr(sb))
        storage = None
        if sb.descriptor_index >= 0:
            storage = 'kbuf[%d].d[%s]' % (sb.descriptor_index, element if const and number <= 0x3fffffff - 63 else
                                          'min(%s, 0x3fffffffu)' % element)
        if sb.uniform_index < 0:
            return storage
        view = 'kubo[%d].v[%s >> 2][%s & 3u]' % (sb.uniform_index, element, element)
        if not sb.constant_only:
            view = '(%s < (%s >> 2) ? %s : 0u)' % (element, self.kyty.size_expr(sb), view)
        if (const and number < 16384 - 64) or storage is None:
            return view
        return '(%s < 16384u ? %s : %s)' % (element, view, storage)

    def op_sbufload(self, inst):
        d, vs, off = inst.ops
        imm = int(inst.mods.get('offset', '0'), 0)
        if self.kyty is not None:
            if self.images is not None and inst.off in self.images.heap_loads:
                # a T# of the image heap comes from this load: the key of the heap lookup is its byte offset in the
                # table (image_emit_kyty)
                if not hasattr(self, 'heap_keys'):
                    self.heap_keys = {}
                self.heap_keys[inst.off] = imm + (off.value if off.kind == 'const' else 0)
                if off.kind == 'reg':
                    self.emit('TKEY_%x = %s & ~3u;' % (inst.off, self.sval(off)))
            # the emulator flattens constant-offset loads through a descriptor like the s_loads
            node = self.sload_node.get(inst.off)
            base_address = self.kyty_bases[node] if node is not None and node < len(self.kyty_bases) else None
            # the dwords the emulator's plan reads on the CPU for this load (ReadConstBuffer reads): its module takes
            # those from the flattened block, dword by dword, and reads the others of the same load in the shader
            # when the buffer is bound. alias: flattened words filled from the same guest dwords through an address
            # load (the plan's s_load of the same place): used when the module binds no buffer for the load
            bm = getattr(self, 'kbufmap', None)
            slots, alias = [None] * d.count, [None] * d.count
            if off.kind in ('null', 'const'):
                a0 = imm + (off.value if off.kind == 'const' else 0)
                if bm is not None:
                    key = bm.keys.get(inst.off)
                    slots = [self.kyty.const_buffer_flat(key, a0 + 4 * k) for k in range(d.count)]
                if base_address is not None:
                    alias = [self.kyty_slots.get(base_address + a0 + 4 * k) for k in range(d.count)]
            if not (bm is not None and inst.off in bm.source):
                slots = [x if x is not None else y for x, y in zip(slots, alias)]
            if any(x is None for x in slots) and bm is not None and inst.off in bm.source:
                # not flattened, and the record's buffer of the load is known by its first use (kyty_if.BufferMap): a
                # table the module binds as a uniform buffer or as a storage buffer. A dword that is a word of a V#
                # the program takes from the table needs no value (the accesses through that V# name their buffer),
                # unless the plan mirrors it in the flattened block
                sb = bm.source[inst.off]
                soff = '0u' if off.kind == 'null' else ('%du' % off.value if off.kind == 'const' else self.sval(off))
                stmts, reads = [], False
                for k in range(d.count):
                    word = bm.words.get((inst.off, k))
                    if slots[k] is not None:
                        stmts.append('%s = %s;' % (self.reg(d, k), self.kyty_flat(slots[k])))
                    elif word is not None:
                        mirror = self.kyty.descriptor_flat(*word)
                        stmts.append('%s = %s;' % (self.reg(d, k), '0u' if mirror is None else self.kyty_flat(mirror)))
                    elif not sb.live or (sb.uniform_index < 0 and sb.descriptor_index < 0):
                        stmts.append('%s = 0u;' % self.reg(d, k))      # a buffer the module does not bind: unused
                    else:
                        # (through temporaries: the destination may hold the offset register)
                        stmts.append('uint t%d_ = %s;' % (k, self.kyty_table_dword(sb, off, imm, k)))
                        reads = True
                if reads:
                    stmts += ['%s = t%d_;' % (self.reg(d, k), k) for k in range(d.count)
                              if 'uint t%d_ = ' % k in ' '.join(stmts)]
                self.emit('{ %s }' % ' '.join(stmts))
                self.kyty_real_dwords(inst, [k for k in range(d.count) if slots[k] is not None or
                                             'uint t%d_ = ' % k in ' '.join(stmts)])
                self.unknown_note('scalar loads through a buffer matched by first use')
                self.set_kind(d, 'value')
                return
            if any(x is None for x in slots) and self.kyty_dma(inst):
                # the V# is four run-time numbers and names no buffer of the record: by guest address, as the
                # emulator's module reads it (LoadIndirectScalarBuffer); a dword the plan flattens comes from there
                w = [self.reg(vs, k) for k in range(3)]
                soff = '0u' if off.kind == 'null' else ('%du' % off.value if off.kind == 'const' else self.sval(off))
                stmts = []
                for k in range(d.count):
                    if slots[k] is not None:
                        stmts.append('uint t%d_ = %s;' % (k, self.kyty_flat(slots[k])))
                    else:
                        stmts.append('uint t%d_ = kdma_sbuf_load32(%s, %s, %s, %s, %du);' % (
                            k, w[0], w[1], w[2], soff, (imm + 4 * k) & 0xfffffffc))
                stmts += ['%s = t%d_;' % (self.reg(d, k), k) for k in range(d.count)]
                self.emit('{ %s }' % ' '.join(stmts))
                self.kyty_dma_used = True
                self.kyty_real_dwords(inst, range(d.count))
                self.counts['scalar buffer loads by guest address (page table)'] = self.counts.get(
                    'scalar buffer loads by guest address (page table)', 0) + 1
                self.set_kind(d, 'value')
                return
            if any(x is None for x in slots):
                # not flattened: a constant buffer the module binds as a uniform buffer; the V# is the one loaded at
                # the load's chain node (its word 0 names the buffer)
                vsharp = self.reach[node] if node is not None and node < len(self.reach) else None
                found = None
                if vsharp is not None and vsharp[0] == 'vsharp' and vsharp[1] < len(self.kyty_bases):
                    found = self.kyty.descriptor_word(self.kyty_bases[vsharp[1]] + vsharp[2])
                if found is not None and found[1] == 0 and found[0].uniform_index < 0 and \
                        found[0].descriptor_index >= 0 and not os.environ.get('SHADER_SR_NO_SCALAR_STORAGE'):
                    # a scalar table the module binds as a storage buffer (the record's buffer has `scalar` and no
                    # uniform index): record 0 at the byte offset, read through the buffer's handle like a lane load
                    # (the handle's words from the record, not from the V#'s registers)
                    sb = found[0]
                    soff = '0u' if off.kind == 'null' else ('%du' % off.value if off.kind == 'const' else self.sval(off))
                    self.emit('{ BufAddr ba_ = buf_addr(%s, 0u, %s + %du); %s }' % (
                        ', '.join(self.kyty.handle_word(sb, k) for k in range(4)), soff, imm,
                        ' '.join('%s = buf_load32(ba_, %d);' % (self.reg(d, k), 4 * k) for k in range(d.count))))
                    self.kyty_real_dwords(inst, range(d.count))
                    self.counts['scalar loads through a storage buffer'] = self.counts.get(
                        'scalar loads through a storage buffer', 0) + 1
                    self.set_kind(d, 'value')
                    return
                if found is None or found[1] != 0 or found[0].uniform_index < 0:
                    self.unknown['s_buffer_load without flattened words'] += 1
                    self.emit('/* UNHANDLED %s (no flattened words%s) */' % (inst.text, '' if found is not None else (
                        ': no V# at its chain node' if vsharp is None or vsharp[0] != 'vsharp' else ': the V# is no buffer of the record')))
                    return
                ubo = found[0]
                self.emit('{ %s %s }' % (
                    ' '.join('uint t%d_ = %s;' % (k, self.kyty_table_dword(ubo, off, imm, k)) for k in range(d.count)),
                    ' '.join('%s = t%d_;' % (self.reg(d, k), k) for k in range(d.count))))
                self.kyty_real_dwords(inst, range(d.count))
                self.set_kind(d, 'value')
                return
            self.emit(' '.join('%s = %s;' % (self.reg(d, k), self.kyty_flat(x)) for k, x in enumerate(slots)))
            self.kyty_real_dwords(inst, range(d.count))
            self.set_kind(d, 'value')
            return
        if off.kind == 'null':
            soff = '0u'
        elif off.kind == 'const':
            soff = '%du' % off.value
        else:
            soff = self.sval(off)
        w = [self.reg(vs, k) for k in range(4)]
        # the buffer's size in bytes: num_records, times the stride when there is one (a constant buffer V# with a
        # stride counts elements)
        loads = ' '.join('%s = (o_ + %du < l_) ? sld32(d_ == 0ul ? 0ul : d_ + %dul) : 0u;' % (
            self.reg(d, k), 4 * k, 4 * k) for k in range(d.count))
        # one translation per V# (sbuf_xlate: the V#'s snapshot entry or the page table), shared by its loads
        node = getattr(self, 'sload_node', {}).get(inst.off)
        if self.images is not None and inst.off in self.images.heap_loads:
            loads += ' TADDR_%x = packUint2x32(uvec2(%s, %s & 0xffffu)) + uint64_t(o_);' % (inst.off, w[0], w[1])
        if self.stage != 'cs':
            # graphics: the V# and the offset are the same in every invocation of the subgroup (see op_sload)
            w = ['subgroupBroadcastFirst(%s)' % x for x in w]
            soff = 'subgroupBroadcastFirst(%s)' % soff
        self.emit('{ uint o_ = %s + %du; uint st_ = (%s >> 16) & 0x3fffu; uint l_ = st_ != 0u ? %s * st_ : %s; '
                  'uint64_t b_ = sbuf_xlate(%d, %s, %s); uint64_t d_ = (o_ < l_ && b_ != 0ul) ? b_ + uint64_t(o_) : 0ul; '
                  '%s }' % (soff, imm, w[1], w[2], w[2], node if node is not None else -1, w[0], w[1], loads))
        self.set_kind(d, 'value')

    # --- vector memory
    def kyty_table_buffer(self, inst):
        """emulator-interface mode: the record's buffer of an access whose V# an s_buffer_load produced, else None"""
        bm = getattr(self, 'kbufmap', None)
        return bm.table.get(inst.off) if bm is not None and self.kyty is not None else None

    def kyty_unbound(self, inst):
        """such an access to a buffer the module does not bind (the emulator found no live use of it)"""
        tb = self.kyty_table_buffer(inst)
        if tb is None and self.kyty is not None and getattr(self, 'kbufmap', None) is not None:
            # a V# from a constant place: the record's buffer by first use, when the module does not bind it
            sb = self.kbufmap.source.get(inst.off)
            return sb is not None and (sb.descriptor_index < 0 or sb.empty)
        return tb is not None and (not tb.live or tb.descriptor_index < 0 or tb.empty)

    def kyty_empty(self, inst):
        """the access goes through an empty buffer of the record (kyty_if: stride 0, descriptor from a table): the
        emulator's module makes no access there"""
        if self.kyty is None or getattr(self, 'kbufmap', None) is None:
            return False
        sb = self.kbufmap.source.get(inst.off)
        return sb is not None and sb.empty

    def kyty_static_format(self, inst):
        """(format, swizzle) the emulator's module is specialised on for this buffer access: those of the record's
        buffer, when the V# comes from a constant place (kyty_if.BufferMap.source) and not from a table"""
        if self.kyty is None or getattr(self, 'kbufmap', None) is None or self.kyty_table_buffer(inst) is not None:
            return None
        sb = self.kbufmap.source.get(inst.off)
        if sb is None or sb.descriptor_index < 0 or os.environ.get('SHADER_SR_NO_FORMAT_SPEC'):
            return None
        return sb.format & 0x7f, sb.swizzle & 0xfff

    def fmt_function(self, made):
        """registers a function of kfmt.py for the output; its name, or None"""
        if made is None:
            return None
        if not hasattr(self, 'fmt_functions'):
            self.fmt_functions = {}
        self.fmt_functions[made[0]] = made[1]
        return made[0]

    def mubuf_addr(self, inst, vaddr, vs, soff):
        imm = int(inst.mods.get('offset', '0'), 0)
        idx = self.reg(vaddr, 0) if inst.mods.get('idxen') else '0u'
        voff = self.reg(vaddr, 1 if inst.mods.get('idxen') else 0) if inst.mods.get('offen') else '0u'
        so = '0u' if soff.kind in ('const', 'null') and soff.value == 0 else self.src_u32(soff)
        w = [self.reg(vs, k) for k in range(4)]
        tb = self.kyty_table_buffer(inst)
        if tb is None and self.kyty is not None and getattr(self, 'raw_loads', None):
            # a V# one of whose registers holds the descriptor word as a number (kyty_sload): no handle there
            bm = getattr(self, 'kbufmap', None)
            producers = bm.producers.get(inst.off, ()) if bm is not None else ()
            if any(x is not None and x in self.raw_loads for x in producers):
                tb = bm.source.get(inst.off)
                if tb is None:
                    self.unknown['buffer access through a V# the program also reads as numbers, with no first use '
                                 'that names its buffer'] += 1
        if tb is None and self.kyty is not None and getattr(self, 'kbufmap', None) is not None:
            # one descriptor loaded at several places: the buffer of this access's load place (srcpick1); the handle
            # its registers got at the load names the descriptor's first buffer only
            tb = self.kbufmap.picked.get(inst.off)
        if tb is not None:
            # a V# the program loaded from a table: the record's buffer of this access (kyty_if.BufferMap)
            w = [self.kyty.handle_word(tb, k) for k in range(4)]
        if self.stage != 'cs':
            # graphics: the V# and the scalar offset are the same in every invocation of the subgroup (op_sload); the
            # descriptor's translation through the page table becomes a uniform load
            w = ['subgroupBroadcastFirst(%s)' % x for x in w]
            if soff.kind == 'reg':
                so = 'subgroupBroadcastFirst(%s)' % so
        return '%s, %s, %s, %s, %s, %s + %s + %du' % (w[0], w[1], w[2], w[3], idx, voff, so, imm)

    def op_bufload(self, inst):
        d, vaddr, vs, soff = inst.ops
        b = inst.base
        if self.kyty_unbound(inst):
            self.emit('if (EX) { %s }' % ' '.join('%s = 0u;' % self.reg(d, k) for k in range(d.count)))
            self.unknown_note('loads from a buffer the module does not bind (zero)')
            return
        table = getattr(self, 'code_tables', {}).get(inst.off)
        if table is not None:
            # a constant table in the code (code_tables): embedded, bounds as the raw buffer's (stride 0)
            start, num = table
            name = self.code_table_name(start, num)
            sb = self.kbufmap.source.get(inst.off) if self.kyty is not None and getattr(self, 'kbufmap', None) else None
            if sb is not None and sb.descriptor_index >= 0:
                self.unknown_note('code table in place of the record\'s buffer (array element %d)' % sb.descriptor_index)
            imm = int(inst.mods.get('offset', '0'), 0)
            voff = self.reg(vaddr, 0) if inst.mods.get('offen') else '0u'
            so = '0u' if soff.kind in ('const', 'null') and soff.value == 0 else self.src_u32(soff)
            self.emit('if (EX) { uint o_ = %s + %s + %du; %s }' % (voff, so, imm, ' '.join(
                '%s = o_ + %du < %du ? %s[(o_ >> 2) + %du] : 0u;' % (self.reg(d, k), 4 * k + 3, num, name, k)
                for k in range(d.count))))
            return
        if self.kyty_dma(inst):
            # by guest address (the emulator's indirect buffer): index, vector offset + constant, scalar offset
            imm = int(inst.mods.get('offset', '0'), 0)
            idx = self.reg(vaddr, 0) if inst.mods.get('idxen') else '0u'
            voff = self.reg(vaddr, 1 if inst.mods.get('idxen') else 0) if inst.mods.get('offen') else '0u'
            so = '0u' if soff.kind in ('const', 'null') and soff.value == 0 else self.src_u32(soff)
            kb = '%s, %s, %s + %du, %s' % (', '.join(self.reg(vs, k) for k in range(4)), idx, voff, imm, so)
            sub = {'buffer_load_ubyte': '%s = kdma_load_sub(%s, 8u);',
                   'buffer_load_sbyte': '%s = uint(bitfieldExtract(int(kdma_load_sub(%s, 8u)), 0, 8));',
                   'buffer_load_ushort': '%s = kdma_load_sub(%s, 16u);',
                   'buffer_load_sshort': '%s = uint(bitfieldExtract(int(kdma_load_sub(%s, 16u)), 0, 16));'}
            if b.startswith('buffer_load_dword'):
                load = 'kdma_load_dwords_c' if inst.mods.get('glc') or inst.mods.get('dlc') else 'kdma_load_dwords'
                self.emit('if (EX) { uvec4 r_ = %s(%s, %du); %s }' % (load, kb, d.count, ' '.join(
                    '%s = r_.%s;' % (self.reg(d, k), 'xyzw'[k]) for k in range(d.count))))
            elif b in sub:
                self.emit('if (EX) %s' % (sub[b] % (self.reg(d), kb)))
            elif b in ('buffer_load_format_x', 'buffer_load_format_xy', 'buffer_load_format_xyz',
                       'buffer_load_format_xyzw'):
                # the descriptor's format at run time; component k by the selector in bits [3k + 2 : 3k] of word 3
                comps = len(b.rsplit('_', 1)[1])
                self.emit('if (EX) { uvec4 r_ = kdma_load_format(%s, %du); %s }' % (kb, comps, ' '.join(
                    '%s = r_.%s;' % (self.reg(d, k), 'xyzw'[k]) for k in range(comps))))
            else:
                self.unknown['%s by guest address (not built)' % b] += 1
                self.emit('/* UNHANDLED %s (by guest address) */' % inst.text)
                return
            self.kyty_dma_used = True
            self.counts['buffer loads by guest address (page table)'] = self.counts.get(
                'buffer loads by guest address (page table)', 0) + 1
            return
        if self.kyty_unanchored(inst):
            self.emit('/* UNHANDLED %s (no buffer of the record) */' % inst.text)
            return
        a = self.mubuf_addr(inst, vaddr, vs, soff)
        if b.startswith('buffer_load_dword'):
            load = 'buf_load32_glc' if inst.mods.get('glc') or inst.mods.get('dlc') else 'buf_load32'
            self.emit('if (EX) { BufAddr ba_ = buf_addr(%s); %s }' % (a, ' '.join(
                '%s = %s(ba_, %d);' % (self.reg(d, k), load, 4 * k) for k in range(d.count))))
        elif b.startswith('buffer_load_format_') and inst.off in self.fetch_map and self.vertex_input(inst, d):
            pass
        elif b.startswith('buffer_load_format_') and self.kyty_static_format(inst) is not None and \
                self.fmt_function(kfmt.load_function(*self.kyty_static_format(inst))) is not None:
            # the buffer's format is the module's (kfmt.py): the loads and the conversion of that one format
            fmt, swz = self.kyty_static_format(inst)
            name = self.fmt_function(kfmt.load_function(fmt, swz))
            comps = len(b.rsplit('_', 1)[1])
            writes = []
            if '_d16_' not in b:
                writes = ['%s = r_.%s;' % (self.reg(d, k), 'xyzw'[k]) for k in range(comps)]
            for w in range((comps + 1) // 2 if '_d16_' in b else 0):
                odd = comps == 2 * w + 1
                word = kfmt.d16_word(fmt, 'r_.%s' % 'xyzw'[2 * w], None if odd else 'r_.%s' % 'xyzw'[2 * w + 1])
                if '_d16_hi_' in b:
                    writes.append('%s = (%s & 0xffffu) | ((%s & 0xffffu) << 16);' % (self.reg(d), self.reg(d), word))
                elif odd:
                    writes.append('%s = (%s & 0xffff0000u) | (%s & 0xffffu);' % (self.reg(d, w), self.reg(d, w), word))
                else:
                    writes.append('%s = %s;' % (self.reg(d, w), word))
            self.emit('if (EX) { uvec4 r_ = %s(buf_addr(%s)); %s }' % (name, a, ' '.join(writes)))
        elif b.startswith('buffer_load_format_d16_'):
            # 16-bit data: two components per register; an odd count writes only the low half of the last register
            comps = len(b.rsplit('_', 1)[1])
            writes = []
            for w in range((comps + 1) // 2):
                if '_d16_hi_' in b:
                    writes.append('%s = (%s & 0xffffu) | ((h_.x & 0xffffu) << 16);' % (self.reg(d), self.reg(d)))
                elif comps == 2 * w + 1:
                    writes.append('%s = (%s & 0xffff0000u) | (h_.%s & 0xffffu);' % (self.reg(d, w), self.reg(d, w), 'xy'[w]))
                else:
                    writes.append('%s = h_.%s;' % (self.reg(d, w), 'xy'[w]))
            self.emit('if (EX) { uvec2 h_ = buf_load_format_d16(buf_addr(%s), %du); %s }' % (a, comps, ' '.join(writes)))
        elif b.startswith('buffer_load_format_'):
            comps = len(b.rsplit('_', 1)[1])
            self.emit('if (EX) { vec4 f_ = buf_load_format(buf_addr(%s)); %s }' % (a, ' '.join(
                '%s = floatBitsToUint(f_.%s);' % (self.reg(d, k), 'xyzw'[k]) for k in range(comps))))
        elif b == 'buffer_load_short_d16':
            self.emit('if (EX) %s = (%s & 0xffff0000u) | buf_load16(buf_addr(%s));' % (self.reg(d), self.reg(d), a))
        elif b == 'buffer_load_short_d16_hi':
            self.emit('if (EX) %s = (%s & 0xffffu) | (buf_load16(buf_addr(%s)) << 16);' % (self.reg(d), self.reg(d), a))
        elif b == 'buffer_load_sshort':
            self.emit('if (EX) %s = uint(bitfieldExtract(int(buf_load16(buf_addr(%s))), 0, 16));' % (self.reg(d), a))
        elif b == 'buffer_load_ushort':
            self.emit('if (EX) %s = buf_load16(buf_addr(%s));' % (self.reg(d), a))
        elif b == 'buffer_load_ubyte':
            self.emit('if (EX) %s = buf_load8_at(buf_addr(%s), 0);' % (self.reg(d), a))
        elif b == 'buffer_load_sbyte':
            self.emit('if (EX) %s = uint(bitfieldExtract(int(buf_load8_at(buf_addr(%s), 0)), 0, 8));' % (self.reg(d), a))
        else:
            self.unknown[inst.op] += 1
            self.emit('/* UNHANDLED %s */' % inst.text)

    def op_bufstore(self, inst):
        data, vaddr, vs, soff = inst.ops
        if self.kyty_empty(inst):
            self.unknown_note('stores through an empty descriptor (dropped, as in the emulator\'s module)')
            return
        if self.kyty_unbound(inst):
            self.unknown['store to a buffer the module does not bind'] += 1
            self.emit('/* UNHANDLED %s (the module binds no such buffer) */' % inst.text)
            return
        b = inst.base
        if self.kyty_unanchored(inst):
            self.emit('/* UNHANDLED %s (no buffer of the record) */' % inst.text)
            return
        a = self.mubuf_addr(inst, vaddr, vs, soff)
        if b.startswith('buffer_store_format_'):
            # d16: two components per data register
            comps = len(b.rsplit('_', 1)[1])
            d16 = '_d16_' in b
            nreg = (comps + 1) // 2 if d16 else comps
            regs = [self.reg(data, k) if k < nreg else '0u' for k in range(4)]
            if '_d16_hi_' in b:
                regs[0] = '(%s >> 16)' % regs[0]         # the high half of the register is the value
            spec = self.kyty_static_format(inst)
            name = self.fmt_function(kfmt.store_function(spec[0], comps, d16)) if spec is not None else None
            if name is not None:
                self.emit('if (EX) { BufAddr ba_ = buf_addr(%s); probe_store(ba_); %s(ba_, uvec4(%s)); }' % (
                    a, name, ', '.join(regs)))
                return
            self.emit('if (EX) { BufAddr ba_ = buf_addr(%s); probe_store(ba_); buf_store_format(ba_, uvec4(%s), %du, %s); }' % (
                a, ', '.join(regs), comps, 'true' if d16 else 'false'))
            return
        if b.startswith('buffer_store_dword'):
            self.emit('if (EX) { BufAddr ba_ = buf_addr(%s); probe_store(ba_); %s }' % (a, ' '.join(
                'buf_store32(ba_, %d, %s);' % (4 * k, self.reg(data, k)) for k in range(data.count))))
        elif b == 'buffer_store_short':
            self.emit('if (EX) { BufAddr ba_ = buf_addr(%s); probe_store(ba_); buf_store16(ba_, %s & 0xffffu); }' % (
                a, self.reg(data)))
        elif b == 'buffer_store_short_d16_hi':
            self.emit('if (EX) { BufAddr ba_ = buf_addr(%s); probe_store(ba_); buf_store16(ba_, %s >> 16); }' % (
                a, self.reg(data)))
        elif b == 'buffer_store_byte':
            self.emit('if (EX) { BufAddr ba_ = buf_addr(%s); probe_store(ba_); buf_store8(ba_, %s & 0xffu); }' % (
                a, self.reg(data)))
        elif b == 'buffer_store_byte_d16_hi':
            self.emit('if (EX) { BufAddr ba_ = buf_addr(%s); probe_store(ba_); buf_store8(ba_, (%s >> 16) & 0xffu); }' % (
                a, self.reg(data)))
        else:
            self.unknown[inst.op] += 1

    def op_bufatomic(self, inst):
        """buffer_atomic_<op> vdata, vaddr, V#, soffset [glc]: per lane, on the buffer's device memory; glc returns the
        old value in vdata"""
        data, vaddr, vs, soff = inst.ops
        if self.kyty_unbound(inst):
            self.unknown['store to a buffer the module does not bind'] += 1
            self.emit('/* UNHANDLED %s (the module binds no such buffer) */' % inst.text)
            return
        b = inst.base
        if self.kyty_unanchored(inst):
            self.emit('/* UNHANDLED %s (no buffer of the record) */' % inst.text)
            return
        fn = {'buffer_atomic_add': 'atomicAdd', 'buffer_atomic_sub': None, 'buffer_atomic_umin': 'atomicMin',
              'buffer_atomic_umax': 'atomicMax', 'buffer_atomic_and': 'atomicAnd', 'buffer_atomic_or': 'atomicOr',
              'buffer_atomic_xor': 'atomicXor', 'buffer_atomic_swap': 'atomicExchange'}.get(b)
        if b in ('buffer_atomic_fmin', 'buffer_atomic_fmax') and data.count == 1:
            # float min / max (IEEE minNum / maxNum: a NaN operand loses) by compare-swap; the first read may be stale,
            # the swap then fails and returns the current value
            a = self.mubuf_addr(inst, vaddr, vs, soff)
            op = 'fatomic_min' if b.endswith('fmin') else 'fatomic_max'
            ret = ('%s = o_; ' % self.reg(data)) if inst.mods.get('glc') else ''
            self.emit('if (EX) { BufAddr ba_ = buf_addr(%s); probe_store(ba_); uint o_ = 0u; if (ba_.ok) { o_ = MEM32C(ba_); '
                      'for (uint g_ = 0u; g_ < LOOP_LIMIT; g_++) { uint n_ = %s(o_, %s); '
                      'uint p_ = atomicCompSwap(MEM32(ba_), o_, n_); if (p_ == o_) break; o_ = p_; } '
                      '} %s}' % (a, op, self.reg(data), ret))
            return
        if b == 'buffer_atomic_cmpswap' and data.count == 2:
            # data[0]: the value to store, data[1]: the value to compare with; glc: the old value into data[0]
            a = self.mubuf_addr(inst, vaddr, vs, soff)
            # out of range (or a page the cache does not hold): no swap, and glc returns 0 as the hardware does - a
            # compare-swap retry loop then sees 0 == its 0 load and ends instead of spinning to LOOP_LIMIT
            if inst.mods.get('glc'):
                self.emit('if (EX) { BufAddr ba_ = buf_addr(%s); probe_store(ba_); %s = ba_.ok ? atomicCompSwap(MEM32(ba_), '
                          '%s, %s) : 0u; }' % (a, self.reg(data, 0), self.reg(data, 1), self.reg(data, 0)))
            else:
                self.emit('if (EX) { BufAddr ba_ = buf_addr(%s); probe_store(ba_); if (ba_.ok) atomicCompSwap(MEM32(ba_), '
                          '%s, %s); }' % (a, self.reg(data, 1), self.reg(data, 0)))
            return
        if fn is None or data.count != 1:
            self.unknown[inst.op] += 1
            self.emit('/* UNHANDLED %s */' % inst.text)
            return
        a = self.mubuf_addr(inst, vaddr, vs, soff)
        if inst.mods.get('glc'):     # out of range: no operation, glc returns 0
            self.emit('if (EX) { BufAddr ba_ = buf_addr(%s); probe_store(ba_); %s = ba_.ok ? %s(MEM32(ba_), %s) : 0u; }' % (
                a, self.reg(data), fn, self.reg(data)))
        else:
            self.emit('if (EX) { BufAddr ba_ = buf_addr(%s); probe_store(ba_); if (ba_.ok) %s(MEM32(ba_), %s); }' % (
                a, fn, self.reg(data)))

    # --- images (against the images Kyty binds for the program's specialisation, see images.py)
    def img_addr(self, o, k):
        if o.kind == 'vlist':
            return 'v%d_%d' % (o.list[k], self.h)
        return self.reg(o, k)

    def image_emit(self, heap, vec, e, results, srgb=False, implicit=False):
        """the statement of an image read: e reads through var (HV_ for a heap image: Kyty's view lookup, then the
        typed heap array of the slot's kind). implicit: the read takes implicit derivatives (texture, textureQueryLod):
        it runs in every invocation that reaches it, as the hardware's quad computes the derivatives from all four
        lanes whatever their exec (and Kyty's module does), and only the results wait for exec"""
        if srgb:
            e = 'srgb_decode(%s)' % e
        if heap is None:
            if implicit:
                self.emit('{ %s4 r_ = %s; if (EX) { %s } }' % (vec, e, results))
            else:
                self.emit('if (EX) { %s4 r_ = %s; %s }' % (vec, e, results))
            return
        if getattr(self.images, 'kyty_compute', False):
            return self.image_emit_kyty(heap, vec, e, results)
        rank, m = heap['rank'], heap['mapping']
        # the table base Kyty's view uses: the user slot, dwords [64, 96) geometry stage, [96, 128) pixel stage, one
        # uint64 per heap root (rank among the module's roots)
        slot = (64 if self.stage != 'ps' else 96) + 2 * rank
        chain = ' else '.join('if (k_ == %du) r_ = %s;' % (k, e.replace('HV_', 'HEAP_%d[nonuniformEXT(el_)]' % kind['index']))
                              for k, kind in enumerate(heap['kinds']) if kind is not None)
        self.emit(('{ ' if implicit else 'if (EX) { ') + 'UserTable ut_ = UserTable(pc.user_slot); '
                  'uint64_t hb_ = packUint2x32(uvec2(ut_.v[%du], ut_.v[%du])); uint key_ = uint(TADDR_%x + %dul - hb_); '
                  'uint cnt_ = fsrt.w[%du]; uint64_t sl_ = packUint2x32(uvec2(fsrt.w[%du], fsrt.w[%du])); '
                  'uint e_ = (hb_ == 0ul || sl_ == 0ul) ? 0xffffffffu : W32(sl_ + uint64_t(min(key_ >> 2, cnt_)) * 4ul).v; '
                  'uint k_ = e_ >> 20; uint el_ = e_ & 0xfffffu; %s4 r_ = %s4(0); %s %s }' % (
                      slot, slot + 1, heap['load_pc'], 4 * heap['dword'], m, m + 1, m + 2, vec, vec, chain,
                      ('if (EX) { %s }' % results) if implicit else results))
        self.heap_addrs.add(heap['load_pc'])

    def image_emit_kyty(self, heap, vec, e, results):
        """A heap image in a compute module of the emulator, as that module reads it (spirvEmitterMemoryHelpers.cpp
        EmitImageHeapEntry): the flattened block holds {slot count, address of the slots} at the root's mapping offset;
        the key is the byte offset of the T# in the table the program loaded it from, (register offset & ~3) + constant,
        0xffffffff when the sum wraps; slot = slots[min(key >> 2, count)]: bits 0-19 the element of the heap, the
        rest the kind. Every kind is read from its typed array with the sampler variant of its numeric class (an
        integer texture gives its integers as the register's bits); a kind beyond the list is kind 0."""
        inst, img, smp = self.cur_image
        m = heap['mapping']
        keys = getattr(self, 'heap_keys', {})
        if heap['load_pc'] not in keys:
            raise images.Unsupported('%s: heap image whose T# is not loaded from a table by s_buffer_load' % inst)
        const = (keys[heap['load_pc']] + 4 * heap['dword']) & 0xffffffff
        root = img['numeric']
        kdim = images.DIM_SUFFIX[img['dim']]
        pre = {images.NUMERIC_FLOAT: '', images.NUMERIC_UINT: 'u', images.NUMERIC_SINT: 'i'}
        conv = {(images.NUMERIC_FLOAT, images.NUMERIC_UINT): 'uintBitsToFloat(%s)',
                (images.NUMERIC_FLOAT, images.NUMERIC_SINT): 'intBitsToFloat(%s)',
                (images.NUMERIC_UINT, images.NUMERIC_FLOAT): 'floatBitsToUint(%s)',
                (images.NUMERIC_UINT, images.NUMERIC_SINT): 'uvec4(%s)',
                (images.NUMERIC_SINT, images.NUMERIC_FLOAT): 'floatBitsToInt(%s)',
                (images.NUMERIC_SINT, images.NUMERIC_UINT): 'ivec4(%s)'}
        variants = self.images.sampler_variants.get(inst.off, [])
        exprs = []
        for kind in heap['all_kinds']:
            ke = e.replace('HV_', 'HEAP_%d[nonuniformEXT(el_)]' % kind['index'])
            if 'SMPS[' in ke:
                raise images.Unsupported('%s: depth compare on a heap image' % inst)
            if kind['numeric'] != root:
                old = '%ssampler%s(HEAP_' % (pre[root], kdim)
                if ke.count(old) == 1:
                    ke = ke.replace(old, '%ssampler%s(HEAP_' % (pre[kind['numeric']], kdim))
                elif not ke.startswith('texelFetch('):
                    raise images.Unsupported('%s: heap kind %d of another numeric class in %s' % (inst, kind['index'], e))
                ke = conv[(root, kind['numeric'])] % ke
            if smp is not None:
                want_integer = kind['numeric'] != images.NUMERIC_FLOAT
                fit = [x for x in variants if bool(x.get('integer_border')) == want_integer]
                if len(fit) == 1:
                    index = fit[0]['index']
                elif kind['numeric'] == root and not fit:
                    index = smp['index']
                else:
                    raise images.Unsupported('%s: %d sampler variants for heap kind %d' % (inst, len(fit), kind['index']))
                if index != smp['index']:
                    if ke.count('SMP[%d]' % smp['index']) != 1:
                        raise images.Unsupported('%s: sampler of heap kind %d' % (inst, kind['index']))
                    ke = ke.replace('SMP[%d]' % smp['index'], 'SMP[%d]' % index)
            exprs.append(ke)
        if not exprs:
            raise images.Unsupported('%s: heap table without kinds' % inst)
        chain = ''.join('if (k_ == %du) r_ = %s; else ' % (k, x) for k, x in list(enumerate(exprs))[1:])
        chain += 'r_ = %s;' % exprs[0]
        self.emit('if (EX) { uint b_ = TKEY_%x; uint key_ = b_ + %du; if (key_ < b_) key_ = 0xffffffffu; '
                  'uint64_t sl_ = packUint2x32(uvec2(%s, %s)); '
                  'uint e_ = sl_ == 0ul ? 0u : HeapSlots(sl_ + uint64_t(min(key_ >> 2, %s)) * 4ul).v; '
                  'uint k_ = e_ >> 20; uint el_ = e_ & 0xfffffu; %s4 r_; %s %s }' % (
                      heap['load_pc'], const, self.kyty_flat(m + 1), self.kyty_flat(m + 2), self.kyty_flat(m), vec,
                      chain, results))
        self.unknown_note('heap images read through the module\'s table')

    def op_image(self, inst):
        m = self.images.map.get(inst.off) if getattr(self, 'images', None) is not None else None
        if m is None:
            self.unknown[inst.op] += 1
            self.emit('/* UNHANDLED %s */' % inst.text)
            return
        img, smp = m
        self.cur_image = (inst, img, smp)
        b = inst.base
        vdata, vaddr, t, s = images.operands(inst)
        dmask = int(inst.mods.get('dmask', '0x1'), 0)
        d16 = 'd16' in inst.mods
        # a16: the address components are 16-bit, two per VGPR (low half first). Only integer coordinates of loads
        # and stores here: sample / gather / resinfo keep 32-bit extra arguments next to packed f16 ones
        a16 = 'a16' in inst.mods
        dim = inst.mods.get('dim', '')
        if dim not in images.GUEST_DIM:
            raise images.Unsupported('%s: dimension %s' % (inst, dim))
        ncoord, layered = images.GUEST_DIM[dim]
        srgb = False
        if img.get('srgb', 0) and not img.get('conversion', 0) and self.gfx is not None:
            # Kyty's in-shader decode (when its module has it): the texel through the sRGB curve
            if self.gfx.srgb_decode:
                srgb = True
        elif img.get('srgb', 0) == images.SRGB_R8G8 and not img.get('conversion', 0) and \
                os.environ.get('SHADER_SR_R8G8_SRGB_VIEWS', '0') == '0':
            # R8G8_SRGB is not sampled with a filter on this device (the emulator's r8g8_srgb_views is false on the
            # RTX 3090: its module of a program with such an image has the decode - two Pow instructions - while
            # its modules with R8_SRGB images have none): the bound view is UNORM and the texel goes through the curve
            # here, as in the emulator's DecodeSrgb. SHADER_SR_R8G8_SRGB_VIEWS=1: a device that has the views
            srgb = True
        elif (img.get('srgb', 0) in (images.SRGB_R8, images.SRGB_R8G8) and not img.get('conversion', 0) and
              os.environ.get('SHADER_SR_SRGB_VIEWS', '1') != '0'):
            # .res srgb = Kyty's srgb_decode format (k8Srgb 128 / k8_8Srgb 129). Where the device samples R8_SRGB /
            # R8G8_SRGB (Kyty's graphics.r8_srgb_views / r8g8_srgb_views: SamplesFiltered, true on the RTX 3090),
            # Kyty binds an sRGB view and its module does no decode (DecodeSrgb returns the value): the translation
            # reads the same bound view, which decodes. SHADER_SR_SRGB_VIEWS=0: a device without those views
            pass
        elif img.get('conversion', 0) or img.get('srgb', 0):
            raise images.Unsupported('%s: image %d needs a format conversion' % (inst, img['index']))
        heap = self.images.heap.get(inst.off)
        var = 'HV_' if heap is not None else 'IMG%d[%d]' % (img['binding'], img['element'])
        numeric = img['numeric']
        vec = {images.NUMERIC_FLOAT: 'vec', images.NUMERIC_UINT: 'uvec', images.NUMERIC_SINT: 'ivec'}[numeric]
        fam = images.family(b)
        if a16 and fam not in ('load', 'store'):
            raise images.Unsupported('%s: a16 address' % inst)
        comps =[c for c in range(4) if (dmask >> c) & 1]
        swz = img.get('swizzle', 0xfac)
        if img['class'] == images.CLASS_STORAGE and swz != 0xfac:
            raise images.Unsupported('%s: storage image %d with swizzle %#x' % (inst, img['index'], swz))

        def bits(e):
            return {images.NUMERIC_FLOAT: 'floatBitsToUint(%s)', images.NUMERIC_UINT: '%s',
                    images.NUMERIC_SINT: 'uint(%s)'}[numeric] % e

        def results(r):
            """the VGPR writes for the components dmask selects (d16: two per register)"""
            if not d16:
                return ' '.join('%s = %s;' % (self.reg(vdata, k), bits('%s.%s' % (r, 'xyzw'[c])))
                                for k, c in enumerate(comps))
            out = []
            for k in range(0, len(comps), 2):
                pair = comps[k:k + 2]
                if numeric == images.NUMERIC_FLOAT:
                    halves = ['f2h_bits(%s.%s)' % (r, 'xyzw'[c]) for c in pair]
                else:
                    halves = ['(uint(%s.%s) & 0xffffu)' % (r, 'xyzw'[c]) for c in pair]
                e = halves[0] if len(halves) == 1 else '(%s | (%s << 16))' % (halves[0], halves[1])
                out.append('%s = %s;' % (self.reg(vdata, k // 2), e))
            return ' '.join(out)

        kn = images.KYTY_COORDS.get(img['dim'])
        if kn is None or img['dim'] in (images.DIM_2D_MSAA, images.DIM_2D_MSAA_ARRAY):
            raise images.Unsupported('%s: image dimension %d' % (inst, img['dim']))

        def coords(conv, scalar, k0=0, sample=False):
            """the bound image's coordinates from the instruction's address; Kyty's conventions: a 1D image is a 2D
            view of one row (row centre 0.5 when sampled, row 0 when fetched); a cube is a 2D array of faces
            (guest s, t in [1, 2]; guest layer = slice * 8 + face)"""
            if a16:
                if sample or conv != 'int(%s)':
                    raise images.Unsupported('%s: a16 address of a sampling instruction' % inst)
                c = [conv % ('((%s >> %du) & 0xffffu)' % (self.img_addr(vaddr, (k0 + k) // 2), 16 * ((k0 + k) % 2)))
                     if k < ncoord else conv % '0u' for k in range(kn)]
            else:
                c = [conv % self.img_addr(vaddr, k0 + k) if k < ncoord else conv % '0u' for k in range(kn)]
            if img.get('cube') and sample and kn == 3:
                c[0], c[1] = '(%s - 1.0)' % c[0], '(%s - 1.0)' % c[1]
                c[2] = 'float(cube_layer(uint(%s)))' % c[2]
            if img['dim'] in images.ONE_DIMENSIONAL:
                c.insert(1, '0.5' if sample else '0')
            n = len(c)
            return c[0] if n == 1 else '%s%d(%s)' % (scalar, n, ', '.join(c))

        if fam == 'load':
            if b not in ('image_load', 'image_load_mip'):
                raise images.Unsupported('%s' % inst)
            coord = coords('int(%s)', 'ivec')
            level = '0'
            if b == 'image_load_mip':
                if img['class'] != images.CLASS_SAMPLED:
                    raise images.Unsupported('%s: mip level of a storage image' % inst)
                # the level: the address component behind the coordinates (16-bit halves with a16)
                if a16:
                    level = 'int((%s >> %du) & 0xffffu)' % (self.img_addr(vaddr, ncoord // 2), 16 * (ncoord % 2))
                else:
                    level = 'int(%s)' % self.img_addr(vaddr, ncoord)
            if img['class'] == images.CLASS_SAMPLED:
                e = 'texelFetch(%s, %s, %s)' % (var, coord, level)
            else:
                e = 'imageLoad(%s, %s)' % (var, coord)
            self.image_emit(heap, vec, e, results('r_'), srgb)
            return
        if fam == 'store':
            if b != 'image_store':
                raise images.Unsupported('%s' % inst)
            coord = coords('int(%s)', 'ivec')
            val = {images.NUMERIC_FLOAT: 'uintBitsToFloat(%s)', images.NUMERIC_UINT: '%s',
                   images.NUMERIC_SINT: 'int(%s)'}[numeric]
            zero = {images.NUMERIC_FLOAT: '0.0', images.NUMERIC_UINT: '0u', images.NUMERIC_SINT: '0'}[numeric]
            data, k = [], 0
            for ch in range(4):
                if (dmask >> ch) & 1:
                    if not d16:
                        data.append(val % self.reg(vdata, k))
                    else:
                        # d16: two components per VGPR, low half first (f16 for float images, 16-bit integers else)
                        r, sh = self.reg(vdata, k // 2), 16 * (k % 2)
                        data.append({images.NUMERIC_FLOAT: 'unpackHalf2x16(%s).%s' % (r, 'xy'[k % 2]),
                                     images.NUMERIC_UINT: '((%s >> %du) & 0xffffu)' % (r, sh),
                                     images.NUMERIC_SINT: 'bitfieldExtract(int(%s), %d, 16)' % (r, sh)}[numeric])
                    k += 1
                else:
                    data.append(zero)
            self.emit('if (EX) imageStore(%s, %s, %s4(%s));' % (var, coord, vec, ', '.join(data)))
            return
        if b == 'image_get_resinfo':
            # vaddr: mip level; dmask: x width, y height, z depth / layers, w mip count
            if img['class'] != images.CLASS_SAMPLED:
                raise images.Unsupported('%s: size of a storage image' % inst)
            kdim = img['dim']
            n = {images.DIM_1D: 1, images.DIM_1D_ARRAY: 2, images.DIM_2D: 2, images.DIM_2D_ARRAY: 3,
                 images.DIM_3D: 3}.get(kdim)
            if n is None:
                raise images.Unsupported('%s: dimension %d' % (inst, kdim))
            if heap is not None:
                raise images.Unsupported('%s: size of a heap image' % inst)
            size = 'textureSize(%s, int(%s))' % (var, self.img_addr(vaddr, 0))
            vals = ['uint(sz_)' if n == 1 else 'uint(sz_.%s)' % 'xyz'[c] for c in range(n)]
            while len(vals) < 3:
                vals.append('1u')
            vals.append('uint(textureQueryLevels(%s))' % var)
            self.emit('if (EX) { %s sz_ = %s; %s }' % ('int' if n == 1 else 'ivec%d' % n, size, ' '.join(
                '%s = %s;' % (self.reg(vdata, k), vals[c]) for k, c in enumerate(comps))))
            return
        if fam == 'sample':
            # gfx10 address order: offset (_o), bias (_b), z compare (_c), derivatives (_d), coordinates, lod (_l)
            offs = b.endswith('_o')
            core = b[:-2] if offs else b
            if core not in ('image_sample_lz', 'image_sample_l', 'image_gather4_lz', 'image_sample_c_lz',
                            'image_sample', 'image_sample_b', 'image_sample_d', 'image_get_lod',
                            'image_sample_c_l', 'image_gather4_c_lz', 'image_gather4_c_l'):
                raise images.Unsupported('%s' % inst)
            if img['class'] != images.CLASS_SAMPLED:
                raise images.Unsupported('%s: sampling a storage image' % inst)
            k = 0
            offset = None
            ref = None
            bias = None
            grads = None
            if offs:
                # texel offsets: 6-bit signed fields at bits 0, 8, 16 (non-constant: Kyty's Offset operand, allowed
                # by the plug-in's validator and maintenance8)
                o_ = self.img_addr(vaddr, 0)
                nofs = 3 if img['dim'] == images.DIM_3D else (1 if img['dim'] in images.ONE_DIMENSIONAL else 2)
                fields = ['bitfieldExtract(int(%s), %d, 6)' % (o_, 8 * j) for j in range(nofs)]
                # a constant in the register (for every lane that is active here): literal fields, which make the
                # ConstOffset operand as in the emulator's module (PackedOffset with an immediate)
                known = self.const_in_reg(gcnisa.Operand('v%d' % (vaddr.list[0] if vaddr.kind == 'vlist' else vaddr.first)))
                if known is not None:
                    fields = ['%d' % ((((known >> (8 * j)) & 0x3f) ^ 0x20) - 0x20) for j in range(nofs)]
                if img['dim'] in images.ONE_DIMENSIONAL:
                    fields.append('0')
                    nofs = 2
                offset = fields[0] if nofs == 1 else 'ivec%d(%s)' % (nofs, ', '.join(fields))
                k = 1
            if core in ('image_sample_c_lz', 'image_sample_c_l', 'image_gather4_c_lz', 'image_gather4_c_l'):
                ref = 'uintBitsToFloat(%s)' % self.img_addr(vaddr, k)
                k += 1
            if core == 'image_sample_b':
                bias = 'uintBitsToFloat(%s)' % self.img_addr(vaddr, k)
                k += 1
            if core == 'image_sample_d':
                # derivatives (x: ds/dh, dt/dh, y: ds/dv, dt/dv for 2D), then the coordinates
                if img['dim'] not in (images.DIM_2D, images.DIM_2D_ARRAY) or ncoord - (1 if layered else 0) != 2:
                    raise images.Unsupported('%s: gradients of a non-2D image' % inst)
                g_ = ['uintBitsToFloat(%s)' % self.img_addr(vaddr, k + j) for j in range(4)]
                grads = ('vec2(%s, %s)' % (g_[0], g_[1]), 'vec2(%s, %s)' % (g_[2], g_[3]))
                k += 4
            implicit = core in ('image_sample', 'image_sample_b', 'image_get_lod')
            if implicit and self.stage != 'ps':
                raise images.Unsupported('%s: implicit derivatives outside the pixel stage' % inst)
            lod = ('uintBitsToFloat(%s)' % self.img_addr(vaddr, k + ncoord)
                   if core in ('image_sample_l', 'image_sample_c_l') else '0.0')
            kdim = images.DIM_SUFFIX[img['dim']]
            pre = {images.NUMERIC_FLOAT: '', images.NUMERIC_UINT: 'u', images.NUMERIC_SINT: 'i'}[numeric]
            smpvar = 'SMP[%d]' % smp['index']
            if ref is not None:
                # depth compare (Kyty: OpImageSampleDrefExplicitLod with the level-zero / lod operand, OpImageDrefGather
                # without a lod: an explicit gather lod only picks a mip view, which takes the Dynamic mip mode)
                if kdim not in ('2D', '2DArray') or numeric != images.NUMERIC_FLOAT or img.get('cube'):
                    raise images.Unsupported('%s: depth compare on a %s image' % (inst, kdim))
                if core == 'image_gather4_c_l' and img.get('mip') == 1 and img.get('mips', 1) > 1:
                    raise images.Unsupported('%s: gather of a Dynamic-mip image (per-mip views)' % inst)
                if offset is not None and kdim == '2DArray' and core.startswith('image_gather4'):
                    raise images.Unsupported('%s: offset gather of an array image' % inst)
                comb = 'sampler%sShadow(%s, SMPS[%d])' % (kdim, var, smp['index'])
                coord = coords('uintBitsToFloat(%s)', 'vec', k, sample=True)
                n_ = 3 if kdim == '2DArray' else 2
                pref = 'vec%d(%s, %s)' % (n_ + 1, coord, ref)
                if offset is not None:
                    self.needs_offset_ext = True
                if core.startswith('image_gather4'):
                    if len(comps) != 1:
                        raise images.Unsupported('%s: gather of %d components' % (inst, len(comps)))
                    e = ('textureGatherOffset(%s, %s, %s, %s)' % (comb, coord, ref, offset) if offset is not None
                         else 'textureGather(%s, %s, %s)' % (comb, coord, ref))
                    comps = [0, 1, 2, 3]
                else:
                    e = ('vec4(textureLodOffset(%s, %s, %s, %s), 0.0, 0.0, 0.0)' % (comb, pref, lod, offset)
                         if offset is not None else 'vec4(textureLod(%s, %s, %s), 0.0, 0.0, 0.0)' % (comb, pref, lod))
                self.images.shadow = True
                self.image_emit(heap, vec, e, results('r_'), srgb)
                return
            if offset is not None and img.get('cube'):
                raise images.Unsupported('%s: offsets on a cube' % inst)
            comb = '%ssampler%s(%s, %s)' % (pre, kdim, var, smpvar)
            coord = coords('uintBitsToFloat(%s)', 'vec', k, sample=True)
            if offset is not None:
                self.needs_offset_ext = True
            if core == 'image_get_lod':
                # Kyty: OpImageQueryLod, its two components as the first two results
                if offset is not None or numeric != images.NUMERIC_FLOAT:
                    raise images.Unsupported('%s' % inst)
                e = 'vec4(textureQueryLod(%s, %s), 0.0, 0.0)' % (comb, coord)
                comps = [c for c in range(4) if (dmask >> c) & 1]
                self.image_emit(heap, vec, e, results('r_'), implicit=True)
                return
            if core == 'image_gather4_lz':
                if len(comps) != 1:
                    raise images.Unsupported('%s: gather of %d components' % (inst, len(comps)))
                if offset is not None:
                    e = 'textureGatherOffset(%s, %s, %s, %d)' % (comb, coord, offset, comps[0])
                else:
                    e = 'textureGather(%s, %s, %d)' % (comb, coord, comps[0])
                comps = [0, 1, 2, 3]
            elif grads is not None:
                e = ('textureGradOffset(%s, %s, %s, %s, %s)' % (comb, coord, grads[0], grads[1], offset)
                     if offset is not None else 'textureGrad(%s, %s, %s, %s)' % (comb, coord, grads[0], grads[1]))
            elif implicit:
                if offset is not None:
                    e = 'textureOffset(%s, %s, %s%s)' % (comb, coord, offset, ', ' + bias if bias else '')
                else:
                    e = 'texture(%s, %s%s)' % (comb, coord, ', ' + bias if bias else '')
            else:
                e = ('textureLodOffset(%s, %s, %s, %s)' % (comb, coord, lod, offset) if offset is not None
                     else 'textureLod(%s, %s, %s)' % (comb, coord, lod))
            self.image_emit(heap, vec, e, results('r_'), srgb, implicit=implicit and grads is None)
            return
        raise images.Unsupported('%s' % inst)

    def op_globalload(self, inst):
        d, vaddr, saddr = inst.ops
        imm = int(inst.mods.get('offset', '0'), 0)
        # device address accesses: each lane translates its own address, as Kyty's DMA loads do
        if saddr.kind == 'off':
            addr = 'packUint2x32(uvec2(%s, %s))' % (self.reg(vaddr, 0), self.reg(vaddr, 1))
        else:
            addr = '(packUint2x32(uvec2(%s, %s)) + uint64_t(%s))' % (self.reg(saddr, 0), self.reg(saddr, 1),
                                                                    self.reg(vaddr, 0))
        addr = '%s + %dul' % (addr, imm) if imm else addr
        b = inst.base
        if self.kyty is not None:
            # the emulator-interface mode: by guest address through the module's page table, one load per dword at
            # any alignment (the emulator's LoadBda). The base: a user data pair the module gets as values
            key = self.kbufmap.addr_keys.get(inst.off) if self.kyty_dma_capable() else None
            real = key is not None and all(isinstance(x, tuple) and x[0] == 'user' and x[1] in self.kyty.user_registers
                                           for x in key) and key[1][1] == key[0][1] + 1
            # (bits, the register's new value from its old value {d} and the loaded bits {l})
            kinds = {'global_load_ubyte': (8, '{l}'), 'global_load_ushort': (16, '{l}'),
                     'global_load_sbyte': (8, 'uint(bitfieldExtract(int({l}), 0, 8))'),
                     'global_load_sshort': (16, 'uint(bitfieldExtract(int({l}), 0, 16))'),
                     'global_load_short_d16': (16, '(({d} & 0xffff0000u) | {l})'),
                     'global_load_short_d16_hi': (16, '(({d} & 0xffffu) | ({l} << 16))'),
                     'global_load_ubyte_d16': (8, '(({d} & 0xffff0000u) | {l})'),
                     'global_load_ubyte_d16_hi': (8, '(({d} & 0xffffu) | ({l} << 16))'),
                     'global_load_sbyte_d16': (8, '(({d} & 0xffff0000u) | (uint(bitfieldExtract(int({l}), 0, 8)) & 0xffffu))'),
                     'global_load_sbyte_d16_hi': (8, '(({d} & 0xffffu) | (uint(bitfieldExtract(int({l}), 0, 8)) << 16))')}
            if not real or imm < 0 or not (b.startswith('global_load_dword') or b in kinds):
                self.unknown['%s by guest address (%s)' % (b, 'not built' if real else 'the base is no user data pair '
                                                           'of the module')] += 1
                self.emit('/* UNHANDLED %s (by guest address) */' % inst.text)
                return
            a = 'uint64_t a_ = packUint2x32(uvec2(%s, %s)) + uint64_t(%s) + %dul;' % (
                self.reg(saddr, 0), self.reg(saddr, 1), self.reg(vaddr, 0), imm)
            if b.startswith('global_load_dword'):
                self.emit('if (EX) { %s %s }' % (a, ' '.join('%s = kdma_load_any(a_ + %dul, 32u);' % (
                    self.reg(d, k), 4 * k) for k in range(d.count))))
            else:
                bits, form = kinds[b]
                self.emit('if (EX) { %s %s = %s; }' % (a, self.reg(d), form.format(
                    d=self.reg(d), l='kdma_load_any(a_, %du)' % bits)))
            self.kyty_dma_used = True
            self.counts['lane loads by guest address (page table)'] = self.counts.get(
                'lane loads by guest address (page table)', 0) + 1
            return
        tr_ = 'xlate_dma(%s)' % addr
        if b.startswith('global_load_dword'):
            self.emit('if (EX) { uint64_t d_ = %s; %s }' % (tr_, ' '.join(
                '%s = ldd32(d_ == 0ul ? 0ul : d_ + %dul);' % (self.reg(d, k), 4 * k) for k in range(d.count))))
        elif b == 'global_load_short_d16':
            self.emit('if (EX) %s = (%s & 0xffff0000u) | ldd16(%s);' % (self.reg(d), self.reg(d), tr_))
        elif b == 'global_load_short_d16_hi':
            self.emit('if (EX) %s = (%s & 0xffffu) | (ldd16(%s) << 16);' % (self.reg(d), self.reg(d), tr_))
        elif b == 'global_load_ubyte':
            self.emit('if (EX) %s = ldd8(%s);' % (self.reg(d), tr_))
        else:
            self.unknown[inst.op] += 1

    def ds_swizzle(self, inst):
        """ds_swizzle_b32: a lane permutation within each 32 lanes (one half of a lane pair = one warp); the shuffle
        runs for every thread (outside the exec guard), the write only for active lanes"""
        d, src = inst.ops
        off = inst.mods.get('offset', '0')
        m = re.match(r'swizzle\((\w+)(?:,(.*))?\)$', off)
        lane = 'LANE & 31u'
        if m:
            mode, args = m.group(1), [a.strip().strip('"') for a in (m.group(2) or '').split(',') if a.strip()]
            if mode == 'BITMASK_PERM':
                and_m = or_m = xor_m = 0
                for k, ch in enumerate(args[0]):
                    bit = 1 << (4 - k)
                    if ch == '1':
                        or_m |= bit
                    elif ch == 'p':
                        and_m |= bit
                    elif ch == 'i':
                        and_m |= bit
                        xor_m |= bit
                src_lane = '((((%s) & %du) | %du) ^ %du)' % (lane, and_m, or_m, xor_m)
            elif mode == 'SWAP':
                src_lane = '((%s) ^ %du)' % (lane, int(args[0]))
            elif mode == 'REVERSE':
                src_lane = '((%s) ^ %du)' % (lane, int(args[0]) - 1)
            elif mode == 'BROADCAST':
                src_lane = '(((%s) & %du) | %du)' % (lane, ~(int(args[0]) - 1) & 31, int(args[1]))
            elif mode == 'QUAD_PERM':
                q = sum(int(a) << (2 * k) for k, a in enumerate(args))
                src_lane = '(((%s) & 28u) | ((0x%02xu >> (((%s) & 3u) * 2u)) & 3u))' % (lane, q, lane)
            else:
                raise ValueError('ds_swizzle mode %s' % mode)
        else:
            v = int(off, 0)
            if v & 0x8000:
                q = v & 0xff
                src_lane = '(((%s) & 28u) | ((0x%02xu >> (((%s) & 3u) * 2u)) & 3u))' % (lane, q, lane)
            else:
                src_lane = '((((%s) & %du) | %du) ^ %du)' % (lane, v & 31, (v >> 5) & 31, (v >> 10) & 31)
        self.emit('{ uint sw_ = subgroupShuffle(%s, %s); if (EX) %s = sw_; }' % (self.reg(src), src_lane, self.reg(d)),
                  valu=True)
        self.wave_points.add(inst.off)

    def op_ds(self, inst):
        b = inst.base
        if b == 'ds_swizzle_b32':
            self.ds_swizzle(inst)
            return
        o0 = int(inst.mods.get('offset0', '0'), 0)
        o1 = int(inst.mods.get('offset1', '0'), 0)
        off = int(inst.mods.get('offset', '0'), 0)
        self.lds_points.add(inst.off)
        if b in ('ds_read_addtid_b32', 'ds_write_addtid_b32'):
            # address: M0[15:0] + offset + the lane's index in the wave * 4
            a = '((s124 & 0xffffu) + %du + LANE * 4u) >> 2' % off
            if b == 'ds_read_addtid_b32':
                self.emit('if (EX) %s = LDS[%s];' % (self.reg(inst.ops[0]), a))
                self.lds_reads.add(inst.off)
            else:
                self.emit('if (EX) LDS[%s] = %s;' % (a, self.reg(inst.ops[0])))
                self.lds_writes.add(inst.off)
            return
        if b in ('ds_read_b32', 'ds_read_b64', 'ds_read_b96', 'ds_read_b128'):
            d, addr = inst.ops
            n = {'ds_read_b32': 1, 'ds_read_b64': 2, 'ds_read_b96': 3, 'ds_read_b128': 4}[b]
            self.emit('if (EX) { uint a_ = (%s + %du) >> 2; %s }' % (self.reg(addr), off, ' '.join(
                '%s = LDS[a_ + %du];' % (self.reg(d, k), k) for k in range(n))))
            self.lds_reads.add(inst.off)
        elif b in ('ds_read2_b32', 'ds_read2st64_b32'):
            d, addr = inst.ops
            scale = 64 if 'st64' in b else 1
            self.emit('if (EX) { uint a_ = %s >> 2; %s = LDS[a_ + %du]; %s = LDS[a_ + %du]; }' % (
                self.reg(addr), self.reg(d, 0), o0 * scale, self.reg(d, 1), o1 * scale))
            self.lds_reads.add(inst.off)
        elif b in ('ds_write_b32', 'ds_write_b64', 'ds_write_b96', 'ds_write_b128'):
            addr, data = inst.ops
            n = {'ds_write_b32': 1, 'ds_write_b64': 2, 'ds_write_b96': 3, 'ds_write_b128': 4}[b]
            self.emit('if (EX) { uint a_ = (%s + %du) >> 2; %s }' % (self.reg(addr), off, ' '.join(
                'LDS[a_ + %du] = %s;' % (k, self.reg(data, k)) for k in range(n))))
            self.lds_writes.add(inst.off)
        elif b in ('ds_write2_b32', 'ds_write2st64_b32'):
            addr, d0, d1 = inst.ops
            scale = 64 if 'st64' in b else 1
            self.emit('if (EX) { uint a_ = %s >> 2; LDS[a_ + %du] = %s; LDS[a_ + %du] = %s; }' % (
                self.reg(addr), o0 * scale, self.reg(d0), o1 * scale, self.reg(d1)))
            self.lds_writes.add(inst.off)
        elif b.replace('_rtn', '') in LDS_ATOMICS or b in LDS_ATOMICS:
            fn = LDS_ATOMICS.get(b.replace('_rtn', '')) or LDS_ATOMICS[b]
            if '_rtn' in b:
                d, addr, data = inst.ops
                self.emit('if (EX) %s = %s(LDS[(%s + %du) >> 2], %s);' % (self.reg(d), fn, self.reg(addr), off,
                                                                         self.reg(data)))
                self.lds_reads.add(inst.off)
            else:
                addr, data = inst.ops
                self.emit('if (EX) %s(LDS[(%s + %du) >> 2], %s);' % (fn, self.reg(addr), off, self.reg(data)))
            self.lds_writes.add(inst.off)
        elif b in ('ds_or_b64', 'ds_and_b64', 'ds_xor_b64'):
            # bitwise on 64 bits: the two dwords one after the other (their bits do not depend on each other)
            addr, data = inst.ops
            fn = {'ds_or_b64': 'atomicOr', 'ds_and_b64': 'atomicAnd', 'ds_xor_b64': 'atomicXor'}[b]
            self.emit('if (EX) { uint a_ = (%s + %du) >> 2; %s(LDS[a_], %s); %s(LDS[a_ + 1u], %s); }' % (
                self.reg(addr), off, fn, self.reg(data, 0), fn, self.reg(data, 1)))
            self.lds_writes.add(inst.off)
        elif b in ('ds_min_f32', 'ds_max_f32', 'ds_min_i32', 'ds_max_i32'):
            addr, data = inst.ops
            self.emit('if (EX) lds_atomic_%s((%s + %du) >> 2, %s);' % (b[3:], self.reg(addr), off, self.reg(data)))
            self.lds_writes.add(inst.off)
        else:
            self.unknown[inst.op] += 1


# LDS atomics on the uint LDS array (signed min/max are not here: they would need the int view)
LDS_ATOMICS = {'ds_add_u32': 'atomicAdd', 'ds_max_u32': 'atomicMax', 'ds_min_u32': 'atomicMin', 'ds_or_b32': 'atomicOr',
               'ds_and_b32': 'atomicAnd', 'ds_xor_b32': 'atomicXor', 'ds_wrxchg_rtn_b32': 'atomicExchange'}

FLOAT2 = {
    'v_add_f32': '(%s + %s)', 'v_sub_f32': '(%s - %s)', 'v_mul_f32': '(%s * %s)',
}
FLOAT1 = {
    'v_rcp_f32': 'rcp_f32(%s)', 'v_rcp_iflag_f32': 'rcp_iflag_f32(%s)', 'v_rsq_f32': 'rsq_f32(%s)',
    'v_sqrt_f32': 'sqrt_f32(%s)', 'v_exp_f32': 'exp2(%s)', 'v_log_f32': 'log2_f32(%s)',
    'v_sin_f32': 'sin_rev(%s)', 'v_cos_f32': 'cos_rev(%s)', 'v_fract_f32': 'fract_f32(%s)',
    'v_ceil_f32': 'ceil(%s)', 'v_floor_f32': 'floor(%s)', 'v_rndne_f32': 'roundEven(%s)',
    'v_trunc_f32': 'trunc(%s)',
}
INT2 = {
    'v_add_nc_u32': '(%s + %s)', 'v_sub_nc_u32': '(%s - %s)', 'v_and_b32': '(%s & %s)',
    'v_xor_b32': '(%s ^ %s)', 'v_min_u32': 'min(%s, %s)', 'v_max_u32': 'max(%s, %s)',
    'v_bcnt_u32_b32': '(uint(bitCount(%s)) + %s)',
    'v_cvt_pk_u16_u32': '((%s & 0xffffu) | (%s << 16))',
    'v_cvt_pknorm_u16_f32': 'packUnorm2x16(vec2(uintBitsToFloat(%s), uintBitsToFloat(%s)))',
    'v_cvt_pknorm_i16_f32': 'packSnorm2x16(vec2(uintBitsToFloat(%s), uintBitsToFloat(%s)))',
    'v_min_i32': 'uint(min(int(%s), int(%s)))',
    'v_mul_lo_u32': '(%s * %s)',
    'v_mul_u32_u24': '((%s & 0xffffffu) * (%s & 0xffffffu))', 'v_max_i32': 'uint(max(int(%s), int(%s)))',
    'v_mul_i32_i24': 'uint(bitfieldExtract(int(%s), 0, 24) * bitfieldExtract(int(%s), 0, 24))',
}
INT3 = {
    'v_add3_u32': '(%s + %s + %s)', 'v_lshl_add_u32': '((%s << (%s & 31u)) + %s)',
    'v_mad_u32_u24': '((%s & 0xffffffu) * (%s & 0xffffffu) + %s)',
    'v_lshl_or_b32': '((%s << (%s & 31u)) | %s)', 'v_and_or_b32': '((%s & %s) | %s)',
    'v_or3_b32': '(%s | %s | %s)', 'v_add_lshl_u32': '((%s + %s) << (%s & 31u))',
    'v_xad_u32': '((%s ^ %s) + %s)', 'v_med3_u32': 'med3_u32(%s, %s, %s)',
    'v_med3_i32': 'uint(med3_i32(int(%s), int(%s), int(%s)))',
}


def install_reversed(tr):
    """operations whose GLSL form needs the operands in another order"""
    def subrev_f(inst):
        d, a, c = inst.ops
        tr.write_v_f32(inst, d, '(%s - %s)' % (tr.src_f32(c, inst, 1), tr.src_f32(a, inst, 0)))

    def subrev_u(inst):
        d, a, c = inst.ops
        tr.write_v_u32(inst, d, '(%s - %s)' % (tr.src_int(c, inst, 1), tr.src_int(a, inst, 0)))

    def lshlrev(inst):
        d, a, c = inst.ops
        tr.write_v_u32(inst, d, '(%s << (%s & 31u))' % (tr.src_int(c, inst, 1), tr.src_int(a, inst, 0)))

    def lshrrev(inst):
        d, a, c = inst.ops
        tr.write_v_u32(inst, d, '(%s >> (%s & 31u))' % (tr.src_int(c, inst, 1), tr.src_int(a, inst, 0)))

    def ashrrev(inst):
        d, a, c = inst.ops
        tr.write_v_u32(inst, d, 'uint(int(%s) >> (%s & 31u))' % (tr.src_int(c, inst, 1), tr.src_int(a, inst, 0)))

    def shift16(fmt):
        # 16-bit shifts (VOP2 / VOP3 without op_sel): the low half of src1 shifted by src0[3:0]; the result's high half
        # is zero, as the other 16-bit results here
        def op(inst):
            d, a, c = inst.ops
            if 'op_sel' in inst.text:
                tr.unknown[inst.base + ' op_sel'] += 1
                return
            tr.write_v_u32(inst, d, fmt % (tr.src_int(c, inst, 1), tr.src_int(a, inst, 0)))
        return op

    tr.op_v_lshrrev_b16 = shift16('((%s & 0xffffu) >> (%s & 15u))')
    tr.op_v_lshlrev_b16 = shift16('((%s << (%s & 15u)) & 0xffffu)')
    tr.op_v_ashrrev_i16 = shift16('(uint(bitfieldExtract(int(%s), 0, 16) >> (%s & 15u)) & 0xffffu)')
    tr.op_v_subrev_f32 = subrev_f
    tr.op_v_subrev_nc_u32 = subrev_u
    tr.op_v_lshlrev_b32 = lshlrev
    tr.op_v_lshrrev_b32 = lshrrev
    tr.op_v_ashrrev_i32 = ashrrev


# ---------------------------------------------------------------------------------------------------------- structure
LANE_BRANCHES = ('s_cbranch_execz', 's_cbranch_execnz', 's_cbranch_vccz', 's_cbranch_vccnz')
NEVER_SKIP = False

CROSS_LANE = ('v_readlane_b32', 'v_permlanex16_b32', 'v_writelane_b32', 'ds_swizzle_b32', 'ds_bpermute_b32',
              'ds_permute_b32', 's_barrier')


class Structure:
    def __init__(self, insts):
        self.insts = insts
        self.index = {i.off: k for k, i in enumerate(insts)}
        n = len(insts)
        self.loops = {}           # header index -> last latch index
        self.latches = {}         # latch index -> header index
        self.fwd = {}             # branch index -> target index
        for k, i in enumerate(insts):
            if i.target is None:
                continue
            t = self.index.get(i.target, n if i.target >= insts[-1].off + insts[-1].size else None)
            if t is None:
                raise ValueError('branch into the middle of an instruction: %r' % i)
            if t <= k:
                self.loops[t] = max(self.loops.get(t, k), k)
                self.latches[k] = t
            else:
                self.fwd[k] = t
        spans = sorted(self.loops.items())
        for a in spans:
            for b in spans:
                if a[0] < b[0] <= a[1] < b[1]:
                    raise ValueError('overlapping loops %s %s' % (a, b))
        for b, t in self.fwd.items():
            for h, j in self.loops.items():
                if h < t <= j and not (h <= b <= j):
                    raise ValueError('branch %05x enters the loop at %05x..%05x in the middle' % (
                        insts[b].off, insts[h].off, insts[j].off))

    def loop_of(self, k):
        """innermost loop (header, last latch) containing instruction k"""
        best = None
        for h, j in self.loops.items():
            if h <= k <= j and (best is None or h > best[0]):
                best = (h, j)
        return best


def value_defs(inst):
    """SGPRs an instruction writes as wave-uniform values (not lane masks)"""
    b = inst.base
    if b.startswith(('v_cmp', 's_and_saveexec', 's_or_saveexec', 's_andn1_saveexec', 's_andn2_saveexec',
                     's_orn2_saveexec')) or b in ('s_and_b64', 's_or_b64', 's_andn2_b64', 's_orn2_b64', 's_nor_b64',
                                                  's_not_b64', 's_cselect_b64', 's_mov_b64', 'v_add_co_u32',
                                                  'v_add_co_ci_u32'):
        return []
    if not inst.ops or b.startswith(('buffer_', 'global_', 'ds_', 's_cbranch', 's_branch', 's_cmp', 's_bitcmp')):
        return []
    d = inst.ops[0]
    if d.kind == 'reg' and d.file == 's':
        return d.regs()
    return []


def all_sgpr_defs(inst):
    """every SGPR an instruction writes (values and lane masks), including exec"""
    b = inst.base
    out = []
    if b.startswith('v_cmpx') or 'saveexec' in b:
        out += ['s126', 's127']
    if not inst.ops or b.startswith(('buffer_store', 'ds_write', 'ds_min', 'ds_max', 's_cbranch', 's_branch',
                                     's_cmp', 's_bitcmp', 'v_cmpx')):
        return out
    d = inst.ops[0]
    if d.kind == 'reg' and d.file == 's':
        out += d.regs()
    if b in ('v_add_co_u32', 'v_add_co_ci_u32') and len(inst.ops) > 1:
        out += inst.ops[1].regs()
    return out


def uses_of(inst):
    regs = []
    for o in inst.ops[1:] if inst.ops else []:
        regs += o.regs()
    if inst.base.startswith(('buffer_store', 'ds_write', 'ds_min', 'ds_max', 's_cmp', 's_bitcmp')):
        regs += inst.ops[0].regs()
    return regs


SALU_READS_DST = ('s_cmov', 's_bitset', 's_addk', 's_mulk')        # the destination is also a source
SALU_NO_DST = ('s_cmp', 's_bitcmp', 's_cbranch', 's_branch', 's_waitcnt', 's_nop', 's_endpgm', 's_barrier',
               's_inst_prefetch', 's_setpc', 's_swappc', 's_set', 's_trap', 's_version', 's_code_end', 's_clause')


def sgpr_live_out(insts, st):
    """Per instruction: the scalar registers ('s<n>') that may be read after it before they are written again
    (backward over the control flow graph; a loop's back edge also falls through). Reads are over-approximated: every
    scalar operand that is not a whole definition. Writes are under-approximated: the destination of a scalar
    instruction that defines it whole, of a scalar load, of a compare, of a lane read. So a register that is NOT in
    the set is never read. None when the program addresses registers through an index (movrel): nothing is known."""
    n = len(insts)
    use, kill, succ = [], [], []
    for k, i in enumerate(insts):
        b = i.base
        if 'movrel' in b:
            return None
        ops = i.ops or []
        d = ops[0] if ops else None
        whole = False
        if d is not None and d.kind == 'reg' and d.file == 's':
            if b.startswith('s_'):
                whole = not b.startswith(SALU_READS_DST + SALU_NO_DST)
            elif (b.startswith('v_cmp') and not b.startswith('v_cmpx')) or b in ('v_readlane_b32',
                                                                                'v_readfirstlane_b32'):
                whole = True
        u = set()
        for q, o in enumerate(ops):
            if q == 0 and whole:
                continue
            u.update(r for r in o.regs() if r[0] == 's')
        if b.startswith('s_cbranch_vcc'):
            u.update(('s106', 's107'))
        use.append(u)
        kill.append(set(d.regs()) if whole else set())
        if i.op == 's_endpgm':
            succ.append(())
        elif k in st.fwd:
            succ.append((st.fwd[k],) if i.op == 's_branch' else (st.fwd[k], k + 1))
        elif k in st.latches:
            succ.append((st.latches[k], k + 1))
        else:
            succ.append((k + 1,))
    live_in = [frozenset()] * (n + 1)
    out = [frozenset()] * n
    changed = True
    while changed:
        changed = False
        for k in range(n - 1, -1, -1):
            o = set()
            for t in succ[k]:
                o |= live_in[min(t, n)]
            new = frozenset(use[k] | (o - kill[k]))
            out[k] = frozenset(o)
            if new != live_in[k]:
                live_in[k] = new
                changed = True
    return out


def scalar_reach(insts, user_sgprs, hints=None):
    """The guest memory the scalar loads read, as pointer chains from the user data, for the emulator to bring
    CPU-written tables up to date before a dispatch: nodes are 64-bit pointers, a user SGPR pair or a pair loaded by an
    s_load from (node + offset); each node gets the extent read through it. Program order: a pair stops being a
    node once anything else writes it. Returns [(kind, a, b, extent)]: ('user', sgpr, 0, extent) or
    ('load', parent node, offset, extent); unbounded extents (offset in an SGPR) are left to the emulator's own
    tracking. ('vsharp', parent node, offset, 0): a V# that s_buffer_loads read through (its whole range).
    hints (a dict): instruction offset -> the node an s_load reads through, or the V# node of an s_buffer_load (the
    emulator's ScalarTable has one entry per node, so a load finds its snapshot without a search)."""
    nodes = []
    holder = {}        # SGPR -> (node, byte offset) of the dword loaded into it
    bound = {}         # SGPR -> the largest value it can hold (scalar_bound)
    redefined = set()

    def node_of(base):
        if base.kind != 'reg' or base.file != 's' or base.count < 2:
            return None
        r = base.first
        a, b = holder.get(r), holder.get(r + 1)
        if a is not None and b is not None and a[0] == b[0] and b[1] == a[1] + 4:
            key = ('load', a[0], a[1])
        elif r + 1 < user_sgprs and r not in redefined and r + 1 not in redefined:
            key = ('user', r, 0)
        else:
            return None
        for i, n in enumerate(nodes):
            if tuple(n[:3]) == key:
                return i
        nodes.append([key[0], key[1], key[2], 0])
        return len(nodes) - 1

    def vsharp_of(base):
        """a V# in s[r:r+3] loaded by one s_load from (node + offset): ('vsharp', node, offset)"""
        if base.kind != 'reg' or base.file != 's' or base.count != 4:
            return None
        parts = [holder.get(base.first + k) for k in range(4)]
        if any(p is None for p in parts) or any(p[0] != parts[0][0] or p[1] != parts[0][1] + 4 * k
                                                for k, p in enumerate(parts)):
            return None
        key = ('vsharp', parts[0][0], parts[0][1])
        for i, n in enumerate(nodes):
            if tuple(n[:3]) == key:
                return i
        nodes.append([key[0], key[1], key[2], 0])
        return len(nodes) - 1

    for i in insts:
        if i.base.startswith('s_buffer_load_dword'):
            v = vsharp_of(i.ops[1])     # the emulator reads the V# and snapshots its range
            if hints is not None and v is not None:
                hints[i.off] = v
            for r in i.ops[0].regs():
                holder.pop(int(r[1:]), None)
                redefined.add(int(r[1:]))
            continue
        if i.base.startswith('s_load_dword'):
            d, base, off = i.ops
            n = node_of(base)
            if hints is not None and n is not None:
                hints[i.off] = n
            imm = int(i.mods.get('offset', '0'), 0)
            offset = imm if off.kind == 'null' else (off.value + imm if off.kind == 'const' else None)
            reg_bound = bound.get(off.first) if off.kind == 'reg' and off.file == 's' and off.count == 1 else None
            for r in d.regs():
                holder.pop(int(r[1:]), None)
                bound.pop(int(r[1:]), None)
                redefined.add(int(r[1:]))
            if n is not None and offset is None and reg_bound is not None:
                # an SGPR offset with a known bound (a masked table index): the extent up to the bound
                nodes[n][3] = max(nodes[n][3], reg_bound + imm + 4 * d.count)
                continue
            if n is None or offset is None:
                continue
            nodes[n][3] = max(nodes[n][3], offset + 4 * d.count)
            for k in range(d.count):
                holder[d.first + k] = (n, offset + 4 * k)
            continue
        nb = scalar_bound(i, bound)
        for r in all_sgpr_defs(i):
            holder.pop(int(r[1:]), None)
            bound.pop(int(r[1:]), None)
            redefined.add(int(r[1:]))
        if nb is not None:
            bound[nb[0]] = nb[1]
    return [tuple(n) for n in nodes]


def scalar_bound(i, bound):
    """(SGPR, the largest value it can hold) after a scalar instruction whose result has a bound (program order):
    s_and_b32 with a constant, s_bfe_u32, s_lshl_b32 / s_lshr_b32 of a bounded value by a constant, s_mov_b32 of a
    constant; None otherwise"""
    b = i.base
    if not i.ops or i.ops[0].kind != 'reg' or i.ops[0].file != 's' or i.ops[0].count != 1:
        return None
    d = i.ops[0].first

    def val(o):
        if o.kind == 'const':
            return o.value
        if o.kind == 'reg' and o.file == 's' and o.count == 1:
            return bound.get(o.first)
        return None
    if b == 's_mov_b32' and i.ops[1].kind == 'const':
        return d, i.ops[1].value
    if b == 's_and_b32':
        cands = [o.value for o in i.ops[1:3] if o.kind == 'const']
        other = [val(o) for o in i.ops[1:3] if o.kind != 'const']
        if cands:
            return d, min(cands + [x for x in other if x is not None])
        return None
    if b == 's_bfe_u32' and i.ops[2].kind == 'const':
        w = (i.ops[2].value >> 16) & 0x7f
        return (d, (1 << min(w, 32)) - 1) if w < 32 else None
    if b in ('s_lshl_b32', 's_lshr_b32') and i.ops[2].kind == 'const':
        x = val(i.ops[1])
        if x is None:
            return None
        sh = i.ops[2].value & 31
        r = (x << sh) if b == 's_lshl_b32' else (x >> sh)
        return (d, r) if r < (1 << 32) else None
    return None


def reaching_sgpr_defs(insts, user_sgprs):
    """Reaching definitions of the SGPRs over the program's control flow: for each instruction, SGPR -> the set of
    instructions whose write of it may reach the instruction (-1: the user data at entry, -2: undefined). None for a
    program with indirect branches."""
    n = len(insts)
    index = {i.off: k for k, i in enumerate(insts)}
    succ = []
    for k, i in enumerate(insts):
        b = i.base
        if b.startswith(('s_setpc', 's_swappc', 's_rfe')):
            return None
        if b == 's_endpgm':
            succ.append(())
            continue
        out = []
        if i.target is not None:
            t = index.get(i.target)
            if t is not None:
                out.append(t)
            if b == 's_branch':
                succ.append(tuple(out))
                continue
        if k + 1 < n:
            out.append(k + 1)
        succ.append(tuple(out))
    writes = [tuple(set(int(r[1:]) for r in all_sgpr_defs(i))) for i in insts]
    state_in = [None] * n
    state_in[0] = tuple(frozenset([-1]) if r < user_sgprs else frozenset([-2]) for r in range(128))
    work = [0]
    while work:
        k = work.pop()
        out = list(state_in[k])
        for r in writes[k]:
            if r < 128:
                out[r] = frozenset([k])
        out = tuple(out)
        for t in succ[k]:
            cur = state_in[t]
            if cur is None:
                state_in[t] = out
                work.append(t)
                continue
            if all(a <= c for a, c in zip(out, cur)):
                continue
            state_in[t] = tuple(a | c for a, c in zip(out, cur))
            work.append(t)
    return state_in


def code_tables(insts, user_sgprs, code=None):
    """Constant tables in the program's code: buffer loads through a V# built from s_getpc_b64 (base = the address
    after the s_getpc + a constant: s_add_u32 / s_addc_u32 0) and constant words 2-3 (s_mov). Returns
    ({load offset: (table byte offset in the code, num_records)}, {s_getpc offsets whose pair only feeds them}); the
    translation embeds the tables (the code bytes the emulator matches cover them)."""
    state = reaching_sgpr_defs(insts, user_sgprs)
    if state is None:
        return {}, set()
    index = {id(i): k for k, i in enumerate(insts)}

    def single(k, r):
        d = state[k][r]
        return next(iter(d)) if len(d) == 1 else None

    def const_of(k, r):
        """the constant a single s_mov / s_movk wrote into s[r] before instruction k"""
        d = single(k, r)
        if d is None or d < 0:
            return None
        x = insts[d]
        if x.base in ('s_mov_b32', 's_movk_i32') and x.ops[1].kind == 'const':
            v = x.ops[1].value
            if x.base == 's_movk_i32':
                v = v - 0x10000 if v & 0x8000 else v
            return v & 0xffffffff
        return None

    tables, feeding, other = {}, {}, set()
    for k, i in enumerate(insts):
        if not i.base.startswith('buffer_load_dword'):
            continue
        rsrc = i.ops[2]
        if rsrc.kind != 'reg' or rsrc.file != 's' or rsrc.count != 4:
            continue
        lo, hi = single(k, rsrc.first), single(k, rsrc.first + 1)
        if lo is None or hi is None or lo < 0 or hi < 0:
            continue
        add, addc = insts[lo], insts[hi]
        if add.base != 's_add_u32' or addc.base != 's_addc_u32':
            continue
        ca = [o for o in add.ops[1:] if o.kind == 'const']
        ra = [o for o in add.ops[1:] if o.kind == 'reg' and o.file == 's']
        cc = [o for o in addc.ops[1:] if o.kind == 'const']
        rc = [o for o in addc.ops[1:] if o.kind == 'reg' and o.file == 's']
        if len(ca) != 1 or len(ra) != 1 or len(cc) != 1 or cc[0].value != 0 or len(rc) != 1:
            continue
        g_lo, g_hi = single(lo, ra[0].first), single(hi, rc[0].first)
        if g_lo is None or g_lo != g_hi or g_lo < 0 or insts[g_lo].base != 's_getpc_b64':
            continue
        g = insts[g_lo]
        if ra[0].first != g.ops[0].first or rc[0].first != g.ops[0].first + 1:
            continue
        num, w3 = const_of(k, rsrc.first + 2), const_of(k, rsrc.first + 3)
        if num is None or w3 is None or (w3 >> 23) & 1:        # ADD_TID: not a plain table
            continue
        tables[i.off] = (g.off + 4 + ca[0].value, num)
        feeding.setdefault(g.off, set()).update((add.off, addc.off, i.off))
    # an s_getpc whose pair (or the add / addc results) is read anywhere else is not handled
    users = {}
    for k, i in enumerate(insts):
        for o in i.ops[1:] if i.ops else []:
            if o.kind != 'reg' or o.file != 's':
                continue
            for r in range(o.first, o.first + o.count):
                for d in state[k][r]:
                    if d >= 0 and insts[d].base in ('s_getpc_b64', 's_add_u32', 's_addc_u32'):
                        users.setdefault(insts[d].off, set()).add(i.off)
    ok = set()
    for g_off, allowed in feeding.items():
        chain = [o for o in allowed if any(x.off == o and x.base in ('s_add_u32', 's_addc_u32') for x in insts)]
        if users.get(g_off, set()) <= allowed and all(users.get(c, set()) <= allowed for c in chain):
            ok.add(g_off)
    tables = {off: t for off, t in tables.items() if any(off in feeding[g] and g in ok for g in feeding)}
    return tables, ok


def store_vsharps(insts, user_sgprs, loads=False):
    """For the emulator's bypass (<name>.bypass: a dispatch batched without the emulator's own preparation, which must
    still learn what the dispatch writes): where the V# of each buffer store and atomic comes from, as a chain from
    the user data (sgpr, o1, ..., on): p = the pointer in s[sgpr:sgpr+1]; p = *(p + o) & (2^48 - 1) for o1..o(n-1)
    (pointers, and V# bases: a V#'s first qword holds its base); the V# is at p + on. Exact chains only: at the store
    each SGPR of the V# is reached by one definition, the same s_load / s_buffer_load with a constant offset, whose
    base is again such a chain (down to user SGPRs no instruction wrote before). Returns [(instruction offset, chain
    or None)]; None: the program may write where the emulator could not tell (no bypass). loads: the same for the
    V#s the program reads through (None: reads the emulator cannot sync ahead of the dispatch)."""
    state = reaching_sgpr_defs(insts, user_sgprs)

    def single(k, regs):
        if state is None or state[k] is None:
            return None
        ds = set()
        for r in regs:
            d = state[k][r]
            if len(d) != 1:
                return None
            ds |= d
        return next(iter(ds)) if len(ds) == 1 else None

    def const_offset(x, off):
        imm = int(x.mods.get('offset', '0'), 0)
        if off.kind == 'null':
            return imm
        return off.value + imm if off.kind == 'const' else None

    def loaded_from(k, first, count, depth):
        """the chain to the address s[first:first+count) was loaded from (before instruction k): (chain of the
        base pointer, byte offset), or None"""
        d = single(k, range(first, first + count))
        if d is None or d < 0 or depth > 8:
            return None
        x = insts[d]
        if x.base.startswith('s_load_dword'):
            dst, base, off = x.ops
            offset = const_offset(x, off)
            if offset is None or base.kind != 'reg' or base.file != 's' or base.count < 2:
                return None
            chain = pointer(d, base.first, depth + 1)
        elif x.base.startswith('s_buffer_load_dword'):
            dst, vs, off = x.ops
            offset = const_offset(x, off)
            if offset is None or vs.kind != 'reg' or vs.file != 's' or vs.count != 4:
                return None
            at = loaded_from(d, vs.first, 4, depth + 1)          # the V#; its base is the buffer's address
            chain = None if at is None else at[0] + (at[1],)
        else:
            return None
        return None if chain is None else (chain, offset + 4 * (first - dst.first))

    def pointer(k, first, depth=0):
        """the chain of the pointer in s[first:first+1] before instruction k"""
        if single(k, (first, first + 1)) == -1:
            return (first,) if first + 1 < user_sgprs else None
        at = loaded_from(k, first, 2, depth)
        return None if at is None else at[0] + (at[1],)

    def chain_of(k, rsrc):
        at = (loaded_from(k, rsrc.first, 4, 0) if rsrc.kind == 'reg' and rsrc.file == 's' and rsrc.count == 4
              else None)
        return None if at is None else at[0] + (at[1],)

    out = []
    for k, i in enumerate(insts):
        b = i.base
        if loads:
            # what the program reads through the page table: buffer loads (and atomics) through V#s, global loads,
            # and s_buffer_loads (their V#s' ranges; snapshotted when small, see scalar_reach)
            if b.startswith(('buffer_load', 'tbuffer_load', 'buffer_atomic')):
                out.append((i.off, chain_of(k, i.ops[2])))
            elif b.startswith('s_buffer_load'):
                out.append((i.off, chain_of(k, i.ops[1])))
            elif b.startswith(('global_load', 'flat_load', 'global_atomic', 'flat_atomic', 'image_')):
                out.append((i.off, None))
            continue
        if b.startswith(('buffer_store', 'buffer_atomic', 'tbuffer_store')):
            out.append((i.off, chain_of(k, i.ops[2])))
        elif b.startswith(('global_store', 'global_atomic', 'flat_store', 'flat_atomic', 'scratch_store', 's_store',
                           's_buffer_store', 'image_store', 'image_atomic')):
            out.append((i.off, None))
    return out


def classify_lp(tr, st):
    """lane pairs: one guest wave is one warp, so every exec / lane mask branch is decided for the wave with a
    subgroup vote (the guest's own semantics); no branch or loop runs per lane"""
    insts = st.insts
    lane_branch = set(k for k, i in enumerate(insts) if i.op in LANE_BRANCHES and not tr.uniform_branch.get(k) and
                      k not in getattr(tr, 'uniform_votes', ()))
    return set(lane_branch), lane_branch, set()


def classify(tr, st):
    """branches that need the wave's decision; loops whose threads run per lane"""
    insts = st.insts
    n = len(insts)
    wave_point = [False] * n
    for k, i in enumerate(insts):
        if i.base in CROSS_LANE or i.encoding == 'dpp' or k in tr.ballot_index:
            wave_point[k] = True
    lane_branch = set(k for k, i in enumerate(insts) if i.op in LANE_BRANCHES and not tr.uniform_branch.get(k) and
                      k not in getattr(tr, 'uniform_votes', ()))

    def live_after(start, regs):
        pending, found = set(regs), set()
        for i in insts[start:]:
            for r in uses_of(i):
                if r in pending:
                    found.add(r)
                    pending.discard(r)
            for r in all_sgpr_defs(i):
                pending.discard(r)
            if not pending:
                break
        return found

    wave = set()
    for b, t in st.fwd.items():
        if b not in lane_branch:
            continue
        defs = set()
        for i in insts[b + 1:t]:
            defs.update(value_defs(i))
        if defs and live_after(t, defs):
            wave.add(b)
    changed = True
    while changed:
        changed = False
        for b, t in st.fwd.items():
            if b in lane_branch and b not in wave and any(wave_point[k] or k in wave for k in range(b + 1, t)):
                wave.add(b)
                changed = True
        for h, j in st.loops.items():
            if not any(wave_point[k] or k in wave for k in range(h, j + 1)):
                continue
            for k in range(h, j + 1):
                exits = (k in st.fwd and st.fwd[k] > j) or (k in st.latches and st.latches[k] == h)
                if exits and k in lane_branch and k not in wave:
                    wave.add(k)
                    changed = True
    per_lane_loops = set()
    for h, j in st.loops.items():
        for k in range(h, j + 1):
            exits = (k in st.fwd and st.fwd[k] > j) or k in st.latches
            if exits and k in lane_branch and k not in wave:
                per_lane_loops.add(h)
    return wave, lane_branch, per_lane_loops


# --------------------------------------------------------------- exact wave mode: regions a thread skips by its own lane
# What one emitted statement line does to the scalar state of its thread. A scalar register is two parts: 'sN.0', the
# thread's own bit of a lane mask, and 'sN.h', the rest of the dword; then 'SCC' and 'EXM' (exec: the thread's bit).
# GLSL changes a local variable only by an assignment, ++ / -- or an out parameter (no emitted call passes a register
# as one; the built-ins that could are treated as writing every register on their line), so the scan sees every
# write; every other occurrence of a name is a read.
X_IDIOM = re.compile(r'\b(s\d+) = \(\1 & ~(?:1u|LMASK)\) \| ')          # the thread's bit of a mask register
X_BIT0 = re.compile(r'\((s\d+) & (?:LMASK|1u)\)')
X_COMPOUND = re.compile(r'\b(s\d+|SCC|EXM|UM?\d+)\s*(?:[-+*/%&|^]|<<|>>)=')
X_INCDEC = re.compile(r'(?:\+\+|--)\s*(s\d+|SCC|EXM|UM?\d+)\b|\b(s\d+|SCC|EXM|UM?\d+)\s*(?:\+\+|--)')
X_ASSIGN = re.compile(r'\b(s\d+|SCC|EXM|UM?\d+)\s*=(?!=)')
X_TOKEN = re.compile(r'\b(s\d+|SCC|EXM|EXB\d|EX|UM?\d+)\b')
X_OUTPARAM = re.compile(r'\b(?:umulExtended|imulExtended|uaddCarry|usubBorrow|frexp|modf)\s*\(')
X_CONTROL = re.compile(r'\b(?:if|for|while|else|switch|do)\b')


def x_parts(name):
    return (name + '.0', name + '.h') if name[0] == 's' else (name,)


def text_effects1(code, sure):
    """text_effects of one piece of a line; `sure`: the piece runs whenever the line does (its assignments kill)"""
    uses, defs, kills = set(), set(), set()

    def blank(m):
        return ' ' * (m.end() - m.start())

    for m in X_IDIOM.finditer(code):
        defs.add(m.group(1) + '.0')
        if sure:
            kills.add(m.group(1) + '.0')
    code = X_IDIOM.sub(blank, code)
    for m in X_BIT0.finditer(code):
        uses.add(m.group(1) + '.0')
    code = X_BIT0.sub(blank, code)
    for m in X_COMPOUND.finditer(code):
        uses.update(x_parts(m.group(1)))
        defs.update(x_parts(m.group(1)))
    code = X_COMPOUND.sub(blank, code)
    for m in X_INCDEC.finditer(code):
        uses.update(x_parts(m.group(1) or m.group(2)))
        defs.update(x_parts(m.group(1) or m.group(2)))
    code = X_INCDEC.sub(blank, code)
    for m in X_ASSIGN.finditer(code):
        defs.update(x_parts(m.group(1)))
        if sure:
            kills.update(x_parts(m.group(1)))
    code = X_ASSIGN.sub(blank, code)
    for m in X_TOKEN.finditer(code):
        uses.update(('EXM',) if m.group(1).startswith('EX') else x_parts(m.group(1)))
    return uses, defs, kills


def text_effects(text):
    """(uses, defs, kills) of one emitted line. Uses and defs are over-approximated; a kill is certain: an assignment
    with nothing conditional before it in the line, so every thread that reaches the line makes it. The line is read
    as its statements in order (up to the first conditional one, then the rest as one piece): a name read behind a
    certain assignment of it in the same line reads that value, not the one the line came in with. Within one
    statement every name on it counts as read (the right side is evaluated first)."""
    code = text.split('//')[0]
    m = X_CONTROL.search(code)
    certain = m.start() if m else len(code)
    pieces = [(x, True) for x in code[:certain].split(';')]
    if certain < len(code):
        pieces.append((code[certain:], False))
    uses, defs, kills = set(), set(), set()
    for piece, sure in pieces:
        u, d_, k = text_effects1(piece, sure)
        uses |= u - kills
        defs |= d_
        kills |= k
    if X_OUTPARAM.search(text):
        for m in re.finditer(r'\b(s\d+|SCC|EXM)\b', text):
            defs.update(x_parts(m.group(1)))
    return uses, defs, kills


def text_liveness(insts, st, effects):
    """live-in sets (text_effects' names) per instruction, over the instruction-level control flow graph; a loop's
    back edge also falls through (the emitted watchdog)"""
    n = len(insts)
    succ = []
    for k, i in enumerate(insts):
        if i.op == 's_endpgm':
            succ.append(())
        elif k in st.fwd:
            succ.append((st.fwd[k],) if i.op == 's_branch' else (st.fwd[k], k + 1))
        elif k in st.latches:
            succ.append((st.latches[k], k + 1))
        else:
            succ.append((k + 1,))
    live = [frozenset()] * (n + 1)
    changed = True
    while changed:
        changed = False
        for k in range(n - 1, -1, -1):
            out = set()
            for t in succ[k]:
                out |= live[min(t, n)]
            new = frozenset(effects[k][0] | (out - effects[k][2]))
            if new != live[k]:
                live[k] = new
                changed = True
    return live


# the emitted forms of the lane mask instructions (Translator.saveexec, logic64, op_s_not_b64, op_s_mov_b64,
# mask_store, op_vcmpx)
Z_SAVEEXEC = re.compile(r'^\{ uint old_ = EXM; (?:uint src_ = ([^;]+); )?(s\d+) = old_; s\d+ = 0u; '
                        r'EXM = \(([^;]+)\) & LMASK; SCC = (?:EXM != 0u|wave_any\(EXM != 0u\)); \}$')
Z_MASKOP = re.compile(r'^\{ uint r_ = ([^;]+) & LMASK; (EXM|s\d+) = r_; (?:s\d+ = 0u; )?'
                      r'SCC = (?:r_ != 0u|wave_any\(r_ != 0u\)); \}$')
Z_NOT = re.compile(r'^(s\d+) = (~[^;]+) & LMASK; s\d+ = 0u; SCC = (?:\1 != 0u|wave_any\(\1 != 0u\));$')
SCC_OWN = re.compile(r'\bSCC = (r_|EXM|s\d+) != 0u;')


def exact_scc(insts, st, per_inst):
    """Exact wave mode: the SCC of a lane mask operation is the WAVE's "any bit set". The statements compute it from
    the thread's own bit; where a later instruction reads it (liveness of SCC over the statements; a branch on SCC
    reads it), the threads vote instead. Changes per_inst in place; returns the number of instructions changed."""
    n = len(insts)
    use, kill = [False] * n, [False] * n
    for k, i in enumerate(insts):
        killed = False
        for text, _valu, _half in per_inst[k]:
            u, _d, c = text_effects(text)
            if 'SCC' in u and not killed:
                use[k] = True
            if 'SCC' in c:
                killed = True
        if i.op in ('s_cbranch_scc0', 's_cbranch_scc1'):
            use[k] = use[k] or not killed
        kill[k] = killed
    succ = []
    for k, i in enumerate(insts):
        if i.op == 's_endpgm':
            succ.append(())
        elif k in st.fwd:
            succ.append((st.fwd[k],) if i.op == 's_branch' else (st.fwd[k], k + 1))
        elif k in st.latches:
            succ.append((st.latches[k], k + 1))
        else:
            succ.append((k + 1,))
    live = [False] * (n + 1)
    changed = True
    while changed:
        changed = False
        for k in range(n - 1, -1, -1):
            out = any(live[min(t, n)] for t in succ[k])
            new = use[k] or (out and not kill[k])
            if new != live[k]:
                live[k] = new
                changed = True
    count = 0
    for k, i in enumerate(insts):
        if not any(live[min(t, n)] for t in succ[k]):
            continue
        new, hit = [], False
        for text, valu, half in per_inst[k]:
            if Z_MASKOP.match(text) or Z_NOT.match(text) or Z_SAVEEXEC.match(text):
                text, c = SCC_OWN.subn(lambda m: 'SCC = wave_any(%s != 0u);' % m.group(1), text)
                hit = hit or c > 0
            new.append((text, valu, half))
        if hit:
            per_inst[k] = new
            count += 1
    return count
Z_MOVX = re.compile(r'^EXM = ([^;]+);$')
Z_MOVS = re.compile(r'^(s\d+) = EXM; s\d+ = 0u;$')
Z_COPY = re.compile(r'^(s\d+) = (s\d+); s\d+ = s\d+;$')
Z_CMP = re.compile(r'^(s\d+) = \(\1 & ~1u\) \| \(\(EXB0 && \(.*\)\) \? 1u : 0u\); s\d+ = 0u;$')
Z_CMPX = re.compile(r'^if \(!\(EXB0 && \(.*\)\)\) EXM &= ~1u;$')
Z_EXPR = re.compile(r'^[\w\s()&|^~]*$')
Z_NAME = re.compile(r'\b[A-Za-z_]\w*\b')
T_VARS = 10
T_FULL = (1 << (1 << T_VARS)) - 1
T_VAR = []                            # the truth table of variable q: bit i is (i >> q) & 1
for _q in range(T_VARS):
    _t = 0
    for _start in range(0, 1 << T_VARS, 2 << _q):
        _t |= (((1 << (1 << _q)) - 1) << (1 << _q)) << _start
    T_VAR.append(_t)


class TBit:
    """The thread's own bit of a lane mask as a function of its mask bits at a region's entry: a truth table over
    up to T_VARS of them (T_VAR), or None (not known). Python's & | ^ ~ on these evaluate the emitted expressions."""
    __slots__ = ('t',)

    def __init__(self, t):
        self.t = t

    @staticmethod
    def of(x):
        return x if isinstance(x, TBit) else TBit(T_FULL if (x & 1) else 0)

    def __and__(self, o):
        o = TBit.of(o)
        if self.t == 0 or o.t == 0:
            return TBit(0)
        return TBit(None if self.t is None or o.t is None else self.t & o.t)

    def __or__(self, o):
        o = TBit.of(o)
        if self.t == T_FULL or o.t == T_FULL:
            return TBit(T_FULL)
        return TBit(None if self.t is None or o.t is None else self.t | o.t)

    def __xor__(self, o):
        o = TBit.of(o)
        return TBit(None if self.t is None or o.t is None else self.t ^ o.t)

    def __invert__(self):
        return TBit(None if self.t is None else T_FULL ^ self.t)

    __rand__, __ror__, __rxor__ = __and__, __or__, __xor__


def t_eval(expr, get):
    """a lane mask expression of the emitted text (& | ^ ~ over EXM, masked registers, old_, src_, LMASK and
    literals) as a TBit; `get(name)` gives the names' bits. Anything else in the expression: not known."""
    e = X_BIT0.sub(lambda m: ' %s ' % m.group(1), expr)
    e = re.sub(r'\b(0x[0-9a-fA-F]+|\d+)u\b', r'\1', e)
    if not Z_EXPR.match(e):
        return TBit(None)
    env = {}
    for name in set(Z_NAME.findall(e)):
        if name == 'LMASK':
            env[name] = TBit(T_FULL)
        elif re.fullmatch(r's\d+|EXM|old_|src_', name):
            env[name] = get(name)
        else:
            return TBit(None)
    try:
        return TBit.of(eval(e, {'__builtins__': {}}, env))
    except Exception:
        return TBit(None)


def t_transfer(code, state, entry):
    """`state`: mask name (EXM, a register) -> truth table or None, for the names written so far in the region;
    `entry(name)`: a register's bit at the region's entry (a variable's table, or None). Returns the state behind one
    emitted line (`code`: without indent and comment), statement by statement in the line's own order."""
    new = dict(state)

    def get(name):
        return TBit(new[name] if name in new else entry(name))

    m = Z_SAVEEXEC.match(code)
    if m:
        old = get('EXM')
        src = t_eval(m.group(1), get) if m.group(1) is not None else TBit(None)
        new[m.group(2)] = old.t           # the saved exec
        new['EXM'] = t_eval(m.group(3), lambda name: old if name == 'old_' else src if name == 'src_' else get(name)).t
        return new
    m = Z_MASKOP.match(code)
    if m:
        new[m.group(2)] = t_eval(m.group(1), get).t
        return new
    m = Z_NOT.match(code)
    if m:
        new[m.group(1)] = t_eval(m.group(2), get).t
        return new
    m = Z_MOVX.match(code)
    if m:
        new['EXM'] = t_eval(m.group(1), get).t
        return new
    m = Z_MOVS.match(code)
    if m:
        new[m.group(1)] = get('EXM').t
        return new
    m = Z_COPY.match(code)
    if m:
        new[m.group(1)] = get(m.group(2)).t
        return new
    m = Z_CMP.match(code)
    if m:
        new[m.group(1)] = (get('EXM') & TBit(None)).t     # exec && the compare: 0 for an inactive lane
        return new
    if Z_CMPX.match(code):
        new['EXM'] = (get('EXM') & TBit(None)).t          # exec loses bits
        return new
    # any other line: what it writes is not known any more; of the writes of exec only "EXM &= ..." keeps a 0
    for d in text_effects(code)[1]:
        name = d.split('.')[0]
        if name == 'EXM':
            rest = re.sub(r'\bEXM\s*&=', ' ', code)
            new['EXM'] = None if 'EXM' in text_effects(rest)[1] else (get('EXM') & TBit(None)).t
        elif name != 'SCC':
            new[name] = None
    return new


X_WAVE_WORDS = ('wave_', 'subgroup', 'fred_', 'barrier(', 'memoryBarrier', 'LDS[', 'lds_', 'readfirst', 'XS[')


def lane_local_regions(tr, insts, st, lines_of, lane_branch):
    """Exact wave mode: the lane mask branches a thread may take by its OWN lane's exec bit, with no vote of the
    wave. `lines_of[k]`: the emitted lines of instruction k with every lane mask branch decided for the wave
    (program P). Three kinds of branch:
      skip   a forward s_cbranch_execz b -> t that leaves no loop: a thread whose bit is 0 at b jumps to t;
      exit   a forward s_cbranch_execz b -> t out of its innermost loop h..j (t = j + 1): a thread whose bit is 0
             leaves the loop while the wave may go on;
      latch  a loop's s_cbranch_execnz j -> h: a thread whose bit is 0 leaves the loop (t = j + 1).
    The claim is the same for all: P with a thread T going to t when its own bit is 0 does what P does. In P such a T
    goes on with the wave through the "skipped set" (b+1..t-1; for a loop the whole loop h..j, any number of times)
    until the wave gets to t, so the set must be such that this changes nothing but T's own dead state:
      * T's exec bit stays 0 on every way through the set and at t (inactive_bits: every exec written inside is a
        subset of the exec T left with), so no lane statement of T acts (they are exec-guarded; a write whose guard
        the translator dropped is one no inactive lane reads) and T's exec at t is what it has when it gets there;
      * every scalar name written in the set is dead at t (the text's own liveness), so T's stale values are never
        read, or it is T's bit of a mask register that every way through the set leaves as it was for an inactive
        lane (inactive_bits: the bits as truth tables over T's bits where it left; the form `saved &= ~(vcc & exec)`
        of a loop's exit masks);
      * nothing in the set is a wave operation (a vote, a mask as a number, a lane read, a reduction, LDS, a barrier)
        or the program's end, nothing leaves the set but to t or enters it from outside (a loop: at its header), a
        loop inside lies wholly inside, and a lane mask branch inside is itself local. Sets are decided smallest
        first; the lane mask exits and the latch of one loop are decided together.
    The threads that stay run the same statements as in P on the same values: nothing in the set reads another
    thread's state. (What is lost is the barrier of the vote; only LDS data is ordered by barriers in the guest's own
    terms, and LDS is not allowed inside.)
    A loop inside a local set runs a different number of times in each thread; tr.exact_local_sets (branch -> its
    set) lets the caller give those loops a budget of their own, so the wave's loop budget stays the same in every
    thread of the wave (a thread that ran out alone would leave a wave loop alone: threads at different barriers)."""
    import bisect
    n = len(insts)
    effects, zcode, wave_text = [], [], []
    for k in range(n):
        u, d, kl, zc, wt = set(), set(), set(), [], False
        for line in lines_of[k]:
            code = line.split('//')[0].strip()
            a, b_, c = text_effects(code)
            u |= a
            d |= b_
            kl |= c
            if any(x == 'EXM' or x.endswith('.0') for x in b_):
                zc.append(code)
            wt = wt or any(w in code for w in X_WAVE_WORDS)
        effects.append((u, d, kl))
        zcode.append(zc)
        wave_text.append(wt)
    live = text_liveness(insts, st, effects)
    lds = tr.lds_points | tr.lds_reads | tr.lds_writes
    loops_ok = not os.environ.get('SHADER_SR_EXACT_NO_LOOPS')
    # instructions no local set may hold, whatever the branches are (a branch's own vote is judged with the branch)
    never = [i.op == 's_endpgm' or (i.base in CROSS_LANE and i.off not in getattr(tr, 'spill_reads', {})) or
             i.encoding == 'dpp' or k in tr.ballot_index or
             i.off in lds or (wave_text[k] and k not in st.fwd and k not in st.latches) or
             (not loops_ok and (k in st.latches or k in st.loops))
             for k, i in enumerate(insts)]
    never_before = [0]
    for k in range(n):
        never_before.append(never_before[-1] + (1 if never[k] else 0))
    branches = sorted(st.fwd)                                   # forward branches by index
    by_target = sorted((t2, k2) for k2, t2 in st.fwd.items())   # and by target
    latches = sorted(st.latches)
    loops = sorted(st.loops.items())
    local = set()
    local_sets = {}
    why = collections.Counter()

    def succs(k):
        i = insts[k]
        if i.op == 's_endpgm':
            return ()
        if k in st.fwd:
            return (st.fwd[k],) if i.op == 's_branch' else (st.fwd[k], k + 1)
        if k in st.latches:
            return (st.latches[k], k + 1)         # the emitted watchdog also falls through
        return (k + 1,)

    def inactive_bits(start, lo, hi, t):
        """A thread whose lane is inactive where it leaves, run on from `start` through the set lo..hi as P may run
        it (every way, loops to a fixpoint): None when its exec bit may become 1 anywhere in the set or at t, or a way
        leaves the set but to t; else (its mask bits at t for the names written on the way, the entry variables):
        name -> truth table over its bits where it left."""
        slots = {}

        def entry(name):
            if name == 'EXM':
                return 0
            if name not in slots:
                if len(slots) >= T_VARS:
                    return None
                slots[name] = len(slots)
            return T_VAR[slots[name]]

        def merge(x, y):
            out = {}
            for name in set(x) | set(y):
                a = x[name] if name in x else entry(name)
                c = y[name] if name in y else entry(name)
                out[name] = a if a == c else None
            return out

        if start == t:
            return {'EXM': 0}, slots
        if not (lo <= start <= hi):
            return None
        state = {start: {'EXM': 0}}
        work = [start]
        at_t = None
        steps = 0
        while work:
            k = work.pop()
            steps += 1
            if steps > 200 * (hi - lo + 2) + 10000:
                return None
            cur = state[k]
            if cur.get('EXM', 0) != 0:
                return None
            z = cur
            for code in zcode[k]:
                z = t_transfer(code, z, entry)
            for s_ in succs(k):
                if s_ == t:
                    if z.get('EXM', 0) != 0:
                        return None
                    at_t = z if at_t is None else merge(at_t, z)
                elif lo <= s_ <= hi:
                    old = state.get(s_)
                    new = z if old is None else merge(old, z)
                    if new != old:
                        state[s_] = new
                        work.append(s_)
                else:
                    return None
        if at_t is None:
            return None
        return at_t, slots

    def set_ok(lo, hi, t, members, starts, first_target):
        """the skipped set lo..hi, left only to t; `members`: the branches decided with it; `starts`: where P goes on
        behind each member when the wave does not leave; a forward branch from outside may come in only below
        first_target (a loop's header)"""
        if never_before[hi + 1] - never_before[lo]:
            if os.environ.get('SHADER_SR_EXACT_DEBUG'):
                kinds = set()
                for k in range(lo, hi + 1):
                    if not never[k]:
                        continue
                    i = insts[k]
                    kinds.add('loop' if (k in st.latches or k in st.loops) else 'end' if i.op == 's_endpgm' else
                              'readfirstlane' if i.base.startswith('v_readfirstlane') else
                              'readlane' if i.base.startswith('v_readlane') else
                              'lds' if i.off in lds else 'dpp/permute' if (i.encoding == 'dpp' or i.base in CROSS_LANE) else
                              'ballot' if k in tr.ballot_index else 'wave text')
                return 'inside: ' + '+'.join(sorted(kinds))
            return 'wave operation, loop or program end inside'
        for q in range(bisect.bisect_left(by_target, (first_target, -1)), len(by_target)):
            t2, k2 = by_target[q]
            if t2 > hi:
                break
            if not (lo <= k2 <= hi):
                return 'entered from outside'
        for h2, j2 in loops:
            if (lo <= h2 <= hi) != (lo <= j2 <= hi):
                return 'a loop crosses its border'
        for q in range(bisect.bisect_left(branches, lo), len(branches)):
            k = branches[q]
            if k > hi:
                break
            if st.fwd[k] > t:
                return 'branch out of it'
            if k in members:
                continue
            if k in lane_branch:
                if k not in local:
                    return 'wave branch inside'
            elif wave_text[k]:
                return 'wave operation, loop or program end inside'
        for q in range(bisect.bisect_left(latches, lo), len(latches)):
            k = latches[q]
            if k > hi:
                break
            if k in members:
                continue
            if k in lane_branch:
                if k not in local:
                    return 'wave branch inside'
            elif wave_text[k]:
                return 'wave operation, loop or program end inside'
        defs = set()
        for k in range(lo, hi + 1):
            defs |= effects[k][1]
        behind = (defs - {'EXM'}) & live[min(t, n)]
        for start in starts:
            bits = inactive_bits(start, lo, hi, t)
            if bits is None:
                return 'exec may gain lanes'
            bits, slots = bits
            # what the set writes and something behind it reads: only a mask bit that comes out as it went in (the
            # inactive thread's own bit of a mask the set narrows for the active ones)
            stale = set()
            for d in behind:
                name = d.split('.')[0]
                if d.endswith('.0') and name in slots and bits.get(name, T_VAR[slots[name]]) == T_VAR[slots[name]]:
                    continue
                stale.add(d)
            if stale:
                if os.environ.get('SHADER_SR_EXACT_DEBUG'):
                    return 'scalar state live behind it [%05x..%05x: %s]' % (insts[lo].off, insts[min(t, n - 1)].off,
                                                                             ' '.join(sorted(stale)))
                return 'scalar state live behind it'
        return None

    cands = []
    for b, t in st.fwd.items():
        if insts[b].op != 's_cbranch_execz' or b not in lane_branch:
            continue
        if any(h <= b <= j and t > j for h, j in loops):
            if not loops_ok:
                why['leaves a loop'] += 1
            continue                              # a loop's exit: judged with its loop
        cands.append((t - b, b, 'skip', (b, t)))
    if loops_ok:
        for h, j in loops:
            exits = [k for k in range(h, j + 1) if k in lane_branch and
                     ((k in st.fwd and st.fwd[k] > j) or (k in st.latches and st.latches[k] == h))]
            if exits:
                cands.append((j - h + 1, h, 'loop', (h, j, exits)))
    for _span, _first, kind, data in sorted(cands, key=lambda x: (x[0], x[1], x[2])):
        if kind == 'skip':
            b, t = data
            members = [b]
            lo, hi = b + 1, t - 1
            reason = set_ok(lo, hi, t, {b}, [b + 1], b + 1)
        else:
            h, j, members = data
            lo, hi = h, j
            reason, starts = None, []
            for k in members:
                if k in st.fwd:
                    if insts[k].op != 's_cbranch_execz' or st.fwd[k] != j + 1 or \
                            any(h2 <= k <= j2 and (h2, j2) != (h, j) and j2 - h2 < j - h for h2, j2 in loops):
                        reason = 'a loop exit of another kind'
                    starts.append(k + 1)
                else:
                    if insts[k].op != 's_cbranch_execnz':
                        reason = 'a loop exit of another kind'
                    starts.append(h)
            if reason is None:
                reason = set_ok(h, j, j + 1, set(members), starts, h + 1)
        if reason is None:
            local.update(members)
            for b in members:
                local_sets[b] = (lo, hi)
        else:
            why[reason] += len(members)
    tr.exact_local_why = dict(why)
    tr.exact_local_sets = local_sets
    return local


BALLOT_CALL = re.compile(r'wave_ballot2\(\(\(?(EXM|s\d+)(?: & LMASK\))? & 1u\) != 0u, \(\(?(?:EXM|s\d+)(?: & LMASK\))? & 2u\) != 0u\)')
HALVES_LINE = re.compile(r'^(\s*)(v\d+_0 = fred_m(?:in|ax)\(v\d+_0\);) '
                         r'(HV_[0-9a-f]+) = wave_halves\((v\d+_0)\);')
P_SAVEEXEC = re.compile(r'^\{ uint old_ = EXM; (?:uint src_ = [^;]+; )?(s\d+) = old_; s\d+ = 0u; EXM = ')
P_MOVS = re.compile(r'^(s\d+) = EXM; s\d+ = 0u;$')
P_MOVX = re.compile(r'^EXM = \((s\d+) & LMASK\);$')


def exact_wave_postpass(lines):
    """Exact wave mode, on the emitted statements: fewer exchanges without changing a value.
    1. A lane mask's 64-bit number (wave_ballot2) is computed once and reused while the mask is unchanged: repeated
       uses, copies of the mask (s = exec, saveexec's saved exec, exec = s) and the vote of a branch on it share it.
    2. A branch decided for the wave on a mask takes its vote from that number (same price as the vote).
    3. Up to three reductions in a row cross the halves behind one barrier.
    A number is known only while every thread of the wave has run the same statements since it was made: a number
    made inside a block is not used outside it, a loop body starts with nothing known, whatever a block writes is
    forgotten behind it, and a copy counts only as a whole unguarded line. Writes are found by text_effects."""
    out = []
    cache, assigned = {}, set()
    stack = []
    serial = [0]

    def fresh():
        serial[0] += 1
        return 'WB_%d' % serial[0]

    def note_assignments(text):
        for d in text_effects(text)[1]:
            name = d.split('.')[0]
            assigned.add(name)
            cache.pop(name, None)

    k = 0
    while k < len(lines):
        line = lines[k]
        text = line.strip()
        indent = line[:len(line) - len(line.lstrip())]
        # 3. reductions in a row
        m = HALVES_LINE.match(line)
        if m:
            run = [m]
            while len(run) < 3 and k + len(run) < len(lines):
                n = HALVES_LINE.match(lines[k + len(run)])
                if not n:
                    break
                run.append(n)
            for r in run:
                out.append(r.group(1) + r.group(2))
            if len(run) == 1:
                out.append('%s%s = wave_halves(%s);' % (indent, m.group(3), m.group(4)))
            else:
                out.append('%swave_halves%d(%s, %s);' % (indent, len(run), ', '.join(r.group(4) for r in run),
                                                         ', '.join(r.group(3) for r in run)))
            k += len(run)
            continue
        closes = text == '}' or text.startswith('} else {')
        opens = bool(re.search(r'\{\s*(//.*)?$', text)) and not text.startswith('{')
        if closes:
            parent_cache, parent_assigned = stack.pop() if stack else ({}, set())
            inner = assigned
            cache = {key: v for key, v in parent_cache.items() if key not in inner}
            assigned = parent_assigned | inner
            if text.startswith('} else {'):
                stack.append((dict(cache), set(assigned)))
                assigned = set()
            out.append(line)
            k += 1
            continue
        # 2. the vote of a branch on exec / on a mask register
        vote = re.match(r'^if \(!\(!wave_any\((EXM|\(s(\d+) & LMASK\)) != 0u\)\)\) \{(.*)$', text)
        if vote:
            key = 'EXM' if vote.group(1) == 'EXM' else 's%s' % vote.group(2)
            var = cache.get(key)
            if var is None:
                var = fresh()
                src = 'EXM' if key == 'EXM' else '(%s & LMASK)' % key
                out.append('%suvec2 %s = wave_ballot2((%s & 1u) != 0u, false);' % (indent, var, src))
                cache[key] = var
            line = '%sif (!(!((%s.x | %s.y) != 0u))) {%s' % (indent, var, var, vote.group(3))
            text = line.strip()
        # 1. numbers of masks
        if 'wave_ballot2(' in text:
            decl = re.match(r'^uvec2 (\w+) = (wave_ballot2\(.*\));$', text)
            m = BALLOT_CALL.search(text)
            if decl and m and m.group(0) == decl.group(2):
                key = m.group(1)
                if key in cache:
                    line = '%suvec2 %s = %s;' % (indent, decl.group(1), cache[key])
                else:
                    cache[key] = decl.group(1)
            elif not X_CONTROL.search(text.split('//')[0]):
                # (a line with something conditional in it keeps its own calls)
                def use(m):
                    key = m.group(1)
                    if key not in cache:
                        var = fresh()
                        out.append('%suvec2 %s = %s;' % (indent, var, m.group(0)))
                        cache[key] = var
                    return cache[key]
                line = indent + BALLOT_CALL.sub(use, text)
            text = line.strip()
        # copies of a mask keep its number: whole unguarded lines only
        before = dict(cache)
        note_assignments(text)
        code = text.split('//')[0].strip()
        m = P_SAVEEXEC.match(code) or P_MOVS.match(code)
        if m and 'EXM' in before:
            cache[m.group(1)] = before['EXM']
        m = P_MOVX.match(code)
        if m and m.group(1) in before:
            cache['EXM'] = before[m.group(1)]
        if opens:
            stack.append((dict(cache), set(assigned)))
            assigned = set()
            if not text.startswith('if '):
                cache = {}                # a loop (or anything that is not a plain if): nothing known inside
        out.append(line)
        k += 1
    return out


# ---------------------------------------------------------------------------------------------- exec guards
# instructions whose register operands are all read (stores: their data is operand 0; atomics: read conservatively)
GUARD_STORE = ('buffer_store', 'ds_write', 'global_store', 'flat_store', 'scratch_store', 'v_cmp_', 'v_cmpx', 'ds_min',
               'ds_max', 'ds_add', 'ds_sub', 'ds_and', 'ds_or', 'ds_xor', 'ds_inc', 'ds_dec', 'buffer_atomic',
               'global_atomic', 'flat_atomic', 'image_store', 'image_atomic', 'tbuffer_store')


def guard_vregs(o):
    if o is not None and o.kind == 'vlist':
        return list(o.list)
    return [o.first + q for q in range(o.count)] if o is not None and o.kind == 'reg' and o.file == 'v' else []


def guard_vdefs(i):
    """VGPRs an instruction writes per lane"""
    b = i.base
    if not i.ops or b.startswith(GUARD_STORE + ('s_',)) or b.startswith(('v_readlane', 'v_readfirstlane')):
        return []
    return guard_vregs(i.ops[0])


def guard_vuses(i):
    """VGPRs an instruction reads (its destination too when it keeps part of the old value)"""
    b, ops = i.base, i.ops
    if not ops:
        return []
    out = []
    for o in (ops if b.startswith(GUARD_STORE) else ops[1:]):
        out += guard_vregs(o)
    # the destination is read too: multiply-accumulate, 16-bit writes that keep the other half (d16 loads, 16-bit
    # ALU with op_sel), SDWA with UNUSED_PRESERVE, DPP (lanes without a valid source keep the old value)
    if (b.startswith(('v_mac_', 'v_fmac_', 'v_pk_fmac_', 'v_fma_mixlo', 'v_fma_mixhi')) or
            'd16' in b or b.startswith('v_writelane') or 'UNUSED_PRESERVE' in i.text or 'dpp' in i.op or
            (b.endswith(('_f16', '_u16', '_i16', '_b16')) and 'op_sel' in i.text)):
        out += guard_vregs(ops[0])
    return out


def guard_pure_alu(i):
    """a VALU instruction whose write may run for inactive lanes (no memory access, no cross-lane write)"""
    return (i.base.startswith('v_') and not i.base.startswith(('v_readlane', 'v_readfirstlane', 'v_writelane',
                                                                 'v_cmp', 'v_interp')))


UNIFORM_ALU = re.compile(
    r'^v_(mov|add|sub|subrev|mul|mad|fma|fmac|mac|min|max|and|or|xor|xnor|not|lshl|lshr|ashr|lshlrev|lshrrev|ashrrev|'
    r'cvt|bfe|bfi|bfm|bfrev|cndmask|rcp|rsq|sqrt|floor|ceil|trunc|rndne|fract|ffbh|ffbl|flbit|bcnt|frexp|ldexp|sin|'
    r'cos|exp|log|med3|min3|max3|xad|add3|lshl_add|lshl_or|and_or|or3|xor3|sad|msad|mullit|madak|madmk|fmaak|fmamk|'
    r'sext|div_fixup|div_scale|div_fmas)')
UNIFORM_CARRY = re.compile(r'_ci_|_ci$|^v_addc|^v_subb')


SH_PURE = re.compile(
    r'^(?:uintBitsToFloat|floatBitsToUint|intBitsToFloat|floatBitsToInt|fma_unfused|fma|bitfieldExtract|bitfieldInsert|'
    r'max|min|abs|clamp|floor|ceil|trunc|round|roundEven|fract|sqrt|inversesqrt|exp2|log2|bitCount|findLSB|findMSB|'
    r'sign|uint|int|float|bool|fract_f\d+|cvt_[iu]\d+_f\d+|cvt_f\d+_[iu]\d+|sin_rev|cos_rev|rcp_f\d+|rsq_f\d+|cmp_class|'
    r'bfe_i\d+|mulhi_[ui]\d+|U\d+|UM\d+|s\d+)$')
SH_ASSIGN = re.compile(r'^v(\d+)_0 = (.+)$')
SH_VREG = re.compile(r'\bv(\d+)_0\b')
SH_MASKREAD = re.compile(r'\(\((s\d+) & 1u\) != 0u\)')
SH_CMP = re.compile(r'^(s\d+) = \(\1 & ~1u\) \| \(\(EX && \((.*)\)\) \? 1u : 0u\); s\d+ = 0u;$')
SH_CMP2 = re.compile(r'^bool (MK\w+) = EX && \((.*)\); (s\d+) = \(\3 & ~\(1u\)\) \| \(\1 \? 1u : 0u\); s\d+ = 0u;$')
SH_ADDC = re.compile(r'^\{ uint c1_ = 0u, c2_ = 0u; uint t_ = uaddCarry\(([^,;]+), ([^,;]+), c1_\); '
                     r'uint r_ = uaddCarry\(t_, \(\((s\d+) & 1u\) != 0u\) \? 1u : 0u, c2_\); if \(EX\) v(\d+)_0 = r_; '
                     r'(s\d+) = \(\5 & ~1u\) \| \(\(EX && \(c1_ \| c2_\) != 0u\) \? 1u : 0u\); s\d+ = 0u; \}$')
SH_OUT = re.compile(r'^(?:U\d+|UM\d+) = (?:[^;=]|[!<>=]=)*;$')


def shadow_expr(e):
    """an emitted expression over one lane's registers as one over the shadows: (text, VGPRs read, mask pairs read),
    or None when it holds anything but lane registers, the thread's mask bits, scalars, literals and pure functions"""
    srcv = set(int(x) for x in SH_VREG.findall(e))
    srcm = set(int(x[1:]) for x in SH_MASKREAD.findall(e))
    t = SH_MASKREAD.sub(lambda m: '(UM%d != 0u)' % int(m.group(1)[1:]), e)
    t = SH_VREG.sub(lambda m: 'U%s' % m.group(1), t)
    if '=' in t.replace('!=', '').replace('<=', '').replace('>=', '').replace('==', ''):
        return None
    for name in re.findall(r'\b[A-Za-z_]\w*\b', t):
        if not SH_PURE.match(name):
            return None
    return t, srcv, srcm


def shadow_forms(tr, insts, per_inst):
    """per instruction, how its statement reads over the shadows (None: no shadow form):
      ('v', texts, targets, VGPRs read, mask pairs read)      a plain per-lane computation
      ('cmp', text, pair, VGPRs read, mask pairs read)        a compare into a mask pair
      ('one', text, pair)                                     a pair that takes exec
      ('copy', pair, source pair) / ('logic', pair, op, a, b) a pair from pairs (operands: a pair's first register,
                                                              or 'X' for exec); the text is made in uniform_values2"""
    forms = [None] * len(insts)
    for k, i in enumerate(insts):
        b, ops = i.base, i.ops or []
        texts = [t for t, _valu, _half in per_inst[k]]
        if not texts:
            continue
        dst = ops[0] if ops else None
        spair = dst is not None and dst.kind == 'reg' and dst.file == 's' and dst.count == 2 and dst.first != 126
        if b == 'v_add_co_ci_u32' and len(texts) == 1 and len(guard_vdefs(i)) == 1:
            # a + b + (the lane's bit of a mask): the sum has a shadow; the carry out (a mask) gets none
            m = SH_ADDC.match(texts[0])
            ea = shadow_expr(m.group(1)) if m else None
            eb = shadow_expr(m.group(2)) if m else None
            if ea is not None and eb is not None and int(m.group(4)) == guard_vdefs(i)[0]:
                cin = int(m.group(3)[1:])
                forms[k] = ('v', ['U%s = (%s + %s) + ((UM%d != 0u) ? 1u : 0u);' % (m.group(4), ea[0], eb[0], cin)],
                            [int(m.group(4))], ea[1] | eb[1], ea[2] | eb[2] | {cin})
        elif guard_vdefs(i) and UNIFORM_ALU.match(b) and i.encoding != 'dpp' and 'dpp' not in i.op and \
                not UNIFORM_CARRY.search(b) and '_co' not in b:
            out, targets, srcv, srcm, written, ok = [], [], set(), set(), set(), True
            for text in texts:
                for piece in [x.strip() for x in text.strip().rstrip(';').split(';')]:
                    m = SH_ASSIGN.match(piece)
                    e = shadow_expr(m.group(2)) if m else None
                    if e is None:
                        ok = False
                        break
                    srcv |= e[1] - written
                    srcm |= e[2]
                    written.add(int(m.group(1)))
                    targets.append(int(m.group(1)))
                    out.append('U%s = %s;' % (m.group(1), e[0]))
                if not ok:
                    break
            if ok and sorted(set(targets)) == sorted(set(guard_vdefs(i))):
                forms[k] = ('v', out, targets, srcv, srcm)
        elif b.startswith('v_cmp') and not b.startswith('v_cmpx') and spair and len(texts) <= 2:
            # one statement, or (an operand in the destination pair) the compare into a bool and then the mask
            m = SH_CMP.match(texts[0]) if len(texts) == 1 else None
            pair, expr = (m.group(1), m.group(2)) if m else (None, None)
            if m is None:
                m = SH_CMP2.match(' '.join(texts))
                pair, expr = (m.group(3), m.group(2)) if m else (None, None)
            e = shadow_expr(expr) if m else None
            if e is not None and int(pair[1:]) == dst.first:
                forms[k] = ('cmp', 'UM%d = (%s) ? 1u : 0u;' % (dst.first, e[0]), dst.first, e[1], e[2])
        elif b == 's_mov_b64' and spair and len(ops) == 2 and ops[1].kind == 'reg' and ops[1].file == 's' and \
                len(texts) == 1:
            if ops[1].first == 126:
                if Z_MOVS.match(texts[0]):
                    forms[k] = ('one', 'UM%d = 1u;' % dst.first, dst.first)
            elif ops[1].count == 2 and Z_COPY.match(texts[0]):
                forms[k] = ('copy', dst.first, ops[1].first)
        elif 'saveexec' in b and spair and len(texts) == 1:
            m = Z_SAVEEXEC.match(texts[0])
            if m and int(m.group(2)[1:]) == dst.first:
                forms[k] = ('one', 'UM%d = 1u;' % dst.first, dst.first)
        elif b in ('s_and_b64', 's_andn2_b64', 's_or_b64') and spair and len(ops) == 3 and len(texts) == 1:
            m = Z_MASKOP.match(texts[0])
            operands = []
            for o in ops[1:]:
                if o.kind == 'reg' and o.file == 's' and o.count == 2:
                    operands.append('X' if o.first == 126 else o.first)
            if m and m.group(2) == 's%d' % dst.first and len(operands) == 2:
                forms[k] = ('logic', dst.first, b, operands[0], operands[1])
    return forms


def uniform_values2(tr, insts, st, ev, forms):
    """Which lane values are "uniform": the same in every lane of an exec value, and equal to a shadow that every
    thread of the wave computes for itself.

    A fact `r -> v` (VGPR r, exec value v of exec_values) says: every lane of v holds the thread-independent shadow
    U<r>. An instruction with a shadow form (shadow_forms: a pure computation from lane registers, mask bits, scalars)
    whose operands all have facts that cover the exec it runs under (sub(exec, v)) makes one for its result under
    that exec, and its shadow statement (the computation over the shadows, with no exec guard, run by every thread)
    keeps the shadow; any other write of r ends the fact. Scalars are the same in every thread of a wave by the
    translation's own rule, so a shadow is too. Memory is no source: two threads may load at different times.
    A mask fact `p -> (v, exact)`: the bits of v's lanes in the pair equal the shadow UM<p>; exact: all other bits
    are 0 (a compare writes 0 for inactive lanes; exec itself). A set of exec values `nz` known not to be empty: the
    way on from an s_cbranch_execz that is not taken, and from a taken s_cbranch_execnz (for the thread's own lane
    when the branch is taken by it: the fact is about the way, and each thread walks its own).
    Joins: a fact stays when every way in has it with the same value; when each way's fact covers that way's exec it
    becomes a fact for the join's exec (masks: no longer exact).
    Soundness of "the same value id means the same lanes": see exec_values (one definition per value, phis at joins;
    a fact made under a value cannot reach that value's definition again on every way).

    Returns (vdef, mdef, first, votes) or None (no fixpoint): vdef[k]: the VGPR result of k is uniform; mdef[k]: the
    shadow statement of k's mask result, or None; first[k]: a v_readfirstlane at k reads a covered uniform VGPR;
    votes: the s_cbranch_vccz / vccnz whose mask is exact over a value that is not empty."""
    n = len(insts)
    sub = ev.sub
    succ = []
    for k, i in enumerate(insts):
        if i.op == 's_endpgm':
            succ.append([])
        elif k in st.fwd:
            succ.append([(st.fwd[k], 'taken')] if i.op == 's_branch' else [(st.fwd[k], 'taken'), (k + 1, 'fall')])
        elif k in st.latches:
            succ.append([(st.latches[k], 'taken')] if i.op == 's_branch' else [(st.latches[k], 'taken'), (k + 1, 'fall')])
        else:
            succ.append([(k + 1, 'fall')])
    leaders = {0}
    for k, s_ in enumerate(succ):
        if len(s_) != 1 or s_[0][0] != k + 1:
            leaders.update(t for t, _ in s_ if t < n)
            if k + 1 < n:
                leaders.add(k + 1)
    starts = sorted(leaders)
    block_end = {a: (starts[q + 1] if q + 1 < len(starts) else n) for q, a in enumerate(starts)}
    preds = {a: [] for a in starts}                 # block start -> (pred block start, edge kind)
    for a in starts:
        last = block_end[a] - 1
        for t, kind in succ[last]:
            if t in preds:
                preds[t].append((a, kind))

    vdef, mdef, first = [False] * n, [None] * n, [False] * n
    votes = set()

    def transfer(k, vu, mk, nz, final=False):
        i = insts[k]
        b, ops = i.base, i.ops or []
        w = ev.x_in[k]
        if w is None:
            vu.clear()
            mk.clear()
            return
        for v in ev.defined_at[k]:                  # (cannot be there; cheap to make sure)
            for r in [r for r, x in vu.items() if x == v]:
                del vu[r]
            for q in [q for q, x in mk.items() if x[0] == v]:
                del mk[q]

        def vok(r):
            return r in vu and sub(w, vu[r])

        def mok(q):
            return q in mk and sub(w, mk[q][0])

        form = forms[k]
        if final:
            vdef[k], mdef[k], first[k] = False, None, False
            if b.startswith('v_readfirstlane') and len(ops) == 2 and ops[1].kind == 'reg' and ops[1].file == 'v' and \
                    ops[1].count == 1:
                first[k] = vok(ops[1].first)
            if i.op in ('s_cbranch_vccz', 's_cbranch_vccnz') and not tr.uniform_branch.get(k):
                x = mk.get(106)
                what = 'vcc votes: %s' % ('no mask fact' if x is None else 'mask not exact' if not x[1] else
                                          'lanes may be empty' if x[0] not in nz else 'served')
                tr.counts[what] = tr.counts.get(what, 0) + 1
                if x is not None and x[1] and (x[0] in nz or os.environ.get('SHADER_SR_UNIFORM_ASSUME_NZ')):
                    votes.add(k)        # (SHADER_SR_UNIFORM_ASSUME_NZ: a debugging bound, not sound)
        vd = guard_vdefs(i)
        if vd:
            uni = form is not None and form[0] == 'v' and all(vok(r) for r in form[3]) and all(mok(q) for q in form[4])
            for r in vd:
                if uni:
                    vu[r] = w
                else:
                    vu.pop(r, None)
            if final:
                vdef[k] = uni
        # lane masks
        made = None
        if form is not None and form[0] == 'cmp':
            if all(vok(r) for r in form[3]) and all(mok(q) for q in form[4]):
                made = (form[2], (w, True), form[1])
        elif form is not None and form[0] == 'one':
            made = (form[1 + 1], (w, True), form[1])
        elif form is not None and form[0] == 'copy':
            if form[2] in mk:
                made = (form[1], mk[form[2]], 'UM%d = UM%d;' % (form[1], form[2]))
        elif form is not None and form[0] == 'logic':
            _f, dst, op, a_, b_ = form

            def operand(o):
                if o == 'X':
                    return (w, True), '1u'
                return (mk[o], 'UM%d' % o) if o in mk else None

            xa, xb = operand(a_), operand(b_)
            if xa is not None and xb is not None:
                (va, ea), ta = xa
                (vb, eb), tb = xb
                res = None
                if op == 's_and_b64':
                    res = (va, ea) if sub(va, vb) else (vb, eb) if sub(vb, va) else None
                    text = 'UM%d = %s & %s;' % (dst, ta, tb)
                elif op == 's_andn2_b64':
                    res = (va, ea) if sub(va, vb) else (vb, False) if sub(vb, va) else None
                    text = 'UM%d = %s & (%s ^ 1u);' % (dst, ta, tb)
                else:
                    res = (va, ea and eb and va == vb) if sub(va, vb) else (vb, False) if sub(vb, va) else None
                    text = 'UM%d = %s | %s;' % (dst, ta, tb)
                if res is not None:
                    made = (dst, res, text)
        for r in all_sgpr_defs(i):
            ri = int(r[1:])
            mk.pop(ri, None)
            mk.pop(ri - 1, None)
        if '_co' in b and len(ops) > 1 and ops[1].kind == 'reg' and ops[1].file == 's':
            mk.pop(ops[1].first, None)
            mk.pop(ops[1].first - 1, None)
        if made is not None:
            mk.pop(made[0] - 1, None)
            mk.pop(made[0] + 1, None)
            mk[made[0]] = made[1]
            if final:
                mdef[k] = made[2]

    def edge_state(a, kind):
        """the state on the way out of block a by its branch's `kind` edge"""
        st_ = out.get(a)
        if st_ is None:
            return None
        vu, mk, nz = st_
        k = block_end[a] - 1
        i = insts[k]
        x = ev.x_out[k]
        if x is not None and ((i.op == 's_cbranch_execz' and kind == 'fall') or
                              (i.op == 's_cbranch_execnz' and kind == 'taken')):
            nz = nz | {x}
        return vu, mk, nz, x

    def block_in(a):
        ins = [e for e in (edge_state(p_, kind) for p_, kind in preds[a]) if e is not None]
        if a == 0:
            ins.append(({}, {}, frozenset([0]), 0))
        if not ins:
            return None
        xj = ev.x_in[a]
        if xj is None:
            return {}, {}, frozenset()
        phis = set(ev.phis_at[a])
        if len(ins) == 1 and not phis:
            vu, mk, nz, _x = ins[0]
            return dict(vu), dict(mk), nz
        vu, mk = {}, {}
        for r in set.intersection(*(set(e[0]) for e in ins)):
            vals = [e[0][r] for e in ins]
            if any(v in phis for v in vals):
                continue
            if all(v == vals[0] for v in vals):
                vu[r] = vals[0]
            elif all(sub(e[3], e[0][r]) for e in ins):
                vu[r] = xj
        for q in set.intersection(*(set(e[1]) for e in ins)):
            vals = [e[1][q] for e in ins]
            if any(v[0] in phis for v in vals):
                continue
            if all(v[0] == vals[0][0] for v in vals):
                mk[q] = (vals[0][0], all(v[1] for v in vals))
            elif all(sub(e[3], e[1][q][0]) for e in ins):
                mk[q] = (xj, False)
        nz = frozenset.intersection(*(e[2] for e in ins)) - phis
        if all(e[3] in e[2] for e in ins):
            nz = nz | {xj}
        return vu, mk, nz

    out = {}
    changed, rounds = True, 0
    while changed and rounds < 100:
        changed = False
        rounds += 1
        for a in starts:
            st_ = block_in(a)
            if st_ is None:
                continue
            vu, mk, nz = st_
            for k in range(a, block_end[a]):
                transfer(k, vu, mk, nz)
            if out.get(a) != (vu, mk, nz):
                out[a] = (vu, mk, nz)
                changed = True
    if changed:
        return None
    for a in starts:
        st_ = block_in(a)
        if st_ is None:
            continue
        vu, mk, nz = st_
        for k in range(a, block_end[a]):
            transfer(k, vu, mk, nz, final=True)
    return vdef, mdef, first, votes


def uniform_shadows(tr, insts, st, per_inst):
    """One lane per thread, exact wave mode: wave operations on uniform values without an exchange (uniform_values2).
      * v_readfirstlane of a uniform VGPR: the scalar takes the thread's shadow, the value every active lane holds.
        (With no active lane the hardware reads lane 0's stale value; the shadow gives the value the lanes would have:
        no lane acts on it, and every thread takes the same one.)
      * s_cbranch_vccz / vccnz on an exact mask over lanes known not to be empty: the wave's "any bit set" is the
        mask's shadow.
    The shadow statements go in front of their instructions' own statements (they read what the instruction reads,
    before it writes), only where a served operation can still read them (backward liveness of the shadows). Changes per_inst in place; sets tr.uniform_reads (offsets),
    tr.uniform_votes (instruction indices), tr.uniform_decls; returns (reads served, votes served)."""
    tr.uniform_decls, tr.uniform_reads, tr.uniform_votes = [], set(), set()
    try:
        ev = exec_values(insts)
    except RuntimeError as e:
        tr.notes.append('uniform values: %s' % e)
        return 0, 0
    forms = shadow_forms(tr, insts, per_inst)
    result = uniform_values2(tr, insts, st, ev, forms)
    if result is None:
        tr.notes.append('uniform values: no fixpoint')
        return 0, 0
    vdef, mdef, first, votes = result
    n = len(insts)
    reads = set(k for k in range(n) if first[k] and insts[k].off in tr.readfirst_offs and
                len(per_inst[k]) == 1 and 'readfirst(' in per_inst[k][0][0])
    if os.environ.get('SHADER_SR_UNIFORM_NO_VOTES'):
        votes = set()
    if not reads and not votes:
        return 0, 0
    # liveness of the shadows: ('v', r) / ('m', pair)
    uses, defs, kills = [set() for _ in range(n)], [set() for _ in range(n)], [set() for _ in range(n)]
    for k, i in enumerate(insts):
        if k in reads:
            uses[k].add(('v', i.ops[1].first))
        if k in votes:
            uses[k].add(('m', 106))
        form = forms[k]
        if vdef[k]:
            defs[k] |= set(('v', r) for r in form[2])
            uses[k] |= set(('v', r) for r in form[3]) | set(('m', q) for q in form[4])
        else:
            kills[k] |= set(('v', r) for r in guard_vdefs(i))
        for r in all_sgpr_defs(i):
            ri = int(r[1:])
            kills[k] |= {('m', ri), ('m', ri - 1)}
        if mdef[k] is not None:
            pair = int(re.match(r'UM(\d+) = ', mdef[k]).group(1))
            defs[k].add(('m', pair))
            uses[k] |= set(('m', int(x)) for x in re.findall(r'\bUM(\d+)\b', mdef[k].split('=', 1)[1]))
            uses[k] |= set(('v', int(x)) for x in re.findall(r'\bU(\d+)\b', mdef[k].split('=', 1)[1]))
            kills[k] -= defs[k]
    succ = []
    for k, i in enumerate(insts):
        if i.op == 's_endpgm':
            succ.append(())
        elif k in st.fwd:
            succ.append((st.fwd[k],) if i.op == 's_branch' else (st.fwd[k], k + 1))
        elif k in st.latches:
            succ.append((st.latches[k], k + 1))
        else:
            succ.append((k + 1,))
    live = [frozenset()] * (n + 1)
    emit = [False] * n
    changed = True
    while changed:
        changed = False
        for k in range(n - 1, -1, -1):
            lo = set()
            for t in succ[k]:
                lo |= live[min(t, n)]
            e = bool(defs[k] & lo)
            served = set()
            if k in reads:
                served.add(('v', insts[k].ops[1].first))
            if k in votes:
                served.add(('m', 106))
            new = (lo - kills[k] - (defs[k] if e else set())) | (uses[k] if e else set()) | served
            new = frozenset(new)
            if new != live[k] or e != emit[k]:
                live[k], emit[k] = new, e
                changed = True
    if live[0]:
        # a shadow read with no shadow statement on some way: cannot be (the facts hold on every way); nothing is used
        tr.notes.append('uniform values: a shadow is read before it is made (%s): not used' % ' '.join(
            '%s%d' % x for x in sorted(live[0])[:8]))
        return 0, 0
    names = set()
    added = {}
    for k in range(n):
        texts = []
        if emit[k]:
            if vdef[k]:
                texts += forms[k][1]
            if mdef[k] is not None and ('m', int(re.match(r'UM(\d+) = ', mdef[k]).group(1))) in defs[k]:
                texts.append(mdef[k])
        for t in texts:
            if not SH_OUT.match(t):
                tr.notes.append('uniform values: a shadow statement of another form (%s): not used' % t[:60])
                return 0, 0
            names.update(re.findall(r'\b(UM?\d+)\b', t))
        if texts:
            added[k] = texts
    for k, texts in added.items():
        # in front of the instruction's own statements: a shadow is computed from what the instruction reads, and
        # the instruction may write a scalar it reads (v_add_co_ci v, vcc, vcc_lo, ...: the carry out replaces the
        # operand). The instruction's statements read no shadow.
        per_inst[k] = [(t, False, None) for t in texts] + list(per_inst[k])
    for k in reads:
        dreg = insts[k].ops[0]
        per_inst[k] = [('%s = U%d;' % (tr.reg(dreg), insts[k].ops[1].first), False, None)]
        names.add('U%d' % insts[k].ops[1].first)
    if votes:
        names.add('UM106')
    tr.uniform_reads = set(insts[k].off for k in reads)
    tr.uniform_votes = set(votes)
    tr.uniform_decls = ['    uint %s = 0u;' % x for x in sorted(names, key=lambda x: (x[:2] == 'UM', int(x.lstrip('UM'))))]
    return len(reads), len(votes)


def spill_slots(insts):
    """The compiler's SGPR spills into VGPR lanes: `v_writelane_b32 v, s, <lane>` ... `v_readlane_b32 s', v, <lane>`.
    Returns (reads, writes): instruction offset -> slot number (200 and up), for the reads whose lane was, on every
    way to them, last written by such a spill of the same lane (any other write of the VGPR in between ends that:
    the lane may hold a lane value then), and for the spills of those lanes."""
    n = len(insts)
    by_off = {i.off: k for k, i in enumerate(insts)}
    succ = []
    for k, i in enumerate(insts):
        s_ = []
        if i.op != 's_endpgm':
            if i.op != 's_branch' and k + 1 < n:
                s_.append(k + 1)
            if i.target is not None and i.target in by_off:
                s_.append(by_off[i.target])
        succ.append(s_)
    pred = [[] for _ in range(n)]
    for k, s_ in enumerate(succ):
        for t in s_:
            pred[t].append(k)

    def sreg(o):
        return o.kind == 'reg' and o.file == 's' and o.count == 1 and o.first not in (126, 127)

    def spill(i):
        ops = i.ops or []
        if i.base == 'v_writelane_b32' and len(ops) == 3 and ops[2].kind == 'const' and sreg(ops[1]) and \
                ops[0].kind == 'reg' and ops[0].file == 'v' and ops[0].count == 1:
            return ops[0].first, ops[2].value & 63
        return None

    def reload(i):
        ops = i.ops or []
        if i.base == 'v_readlane_b32' and len(ops) == 3 and ops[2].kind == 'const' and sreg(ops[0]) and \
                ops[1].kind == 'reg' and ops[1].file == 'v' and ops[1].count == 1:
            return ops[1].first, ops[2].value & 63
        return None

    state_in, state_out = [None] * n, [None] * n
    work, inq = collections.deque([0]), {0}
    visits = 0
    while work:
        k = work.popleft()
        inq.discard(k)
        visits += 1
        if visits > 80 * n + 100000:
            return {}, {}
        ins = [state_out[q] for q in pred[k] if state_out[q] is not None]
        if k == 0:
            ins.append(frozenset())
        if not ins:
            continue
        sin = ins[0]
        for x in ins[1:]:
            sin = sin & x
        if sin == state_in[k] and state_out[k] is not None:
            continue
        state_in[k] = sin
        i = insts[k]
        w = spill(i)
        if w is not None:
            out = sin | {w}
        else:
            written = set(guard_vdefs(i))
            out = frozenset(x for x in sin if x[0] not in written) if written else sin
        if out != state_out[k]:
            state_out[k] = frozenset(out)
            for t in succ[k]:
                if t not in inq:
                    work.append(t)
                    inq.add(t)
    served = {}
    for k, i in enumerate(insts):
        r = reload(i)
        if r is not None and state_in[k] is not None and r in state_in[k]:
            served[k] = r
    number = {slot: 200 + q for q, slot in enumerate(sorted(set(served.values())))}
    reads = {insts[k].off: number[r] for k, r in served.items()}
    writes = {i.off: number[spill(i)] for i in insts if spill(i) in number}
    return reads, writes


class ExecValues:
    """result of exec_values"""


def exec_values(insts):
    """The lane sets a program's exec takes, as values in SSA form, and which of them lie within which.

    Variables: exec ('X'), the SGPR pairs that hold a lane mask derived from exec, single SGPRs that hold one half of
    such a mask, and the lanes of a VGPR the compiler spills such halves to (v_writelane v, s, <const> /
    v_readlane s, v, <const>). A value has ONE defining place:
      0            every lane (the entry exec, an all-ones constant)
      ('n', k)     instruction k narrows exec: v_cmpx, s_and / s_andn1_saveexec, s_and / s_andn2 into exec; within
                   its operands (deps)
      ('m', k)     instruction k puts s0 & s1 / s0 & ~s1 into a pair; within its operands
      ('or', k)    instruction k makes exec the union of two values (deps); within x when both are
      ('u', k)     instruction k writes exec in a way not followed; within nothing but 0
      ('phi', k, var)  the variable has different values on the ways into instruction k (phi_ops[v]: the value on
                   each way, in the order of pred[k]; 'self': the phi itself, through a loop); within x when all of
                   them are. Two variables of one join with the same value on every way share one phi: a saved copy
                   of exec stays a copy across the join. A loop's phi depends on itself through the loop: the entry
                   values decide (induction over the iterations).
    Copies (a pair saved from exec, exec restored from a pair, a half moved or spilled) keep the value. Because a
    value has one definition and every way into a join is represented, a variable that holds value v at a place holds
    the latest lanes v's definition made, and sub(y, x) holds for the latest lanes of both whenever y is held at that
    place: a definition inside a loop gives new lanes each time, and no value made from the old ones passes the
    loop's header as the same value (the header makes a phi). The old exec_guards_needed kept a tree with parents
    that were changed while the fixpoint ran; a parent could stay from an earlier round.

    Returns an ExecValues: x_in[k] / x_out[k] (exec's value before / behind instruction k, None when not reached),
    state_in[k] / state_out[k] (variable -> (value, half)), names[v], defs[v] = (kind, deps), sub(y, x),
    defined_at[k] (the values instruction k defines), phis_at[k] (the phi values made at k)."""
    n = len(insts)
    by_off = {i.off: k for k, i in enumerate(insts)}
    succ = []
    for k, i in enumerate(insts):
        s_ = []
        if i.op != 's_endpgm':
            if i.op != 's_branch' and k + 1 < n:
                s_.append(k + 1)
            if i.target is not None and i.target in by_off:
                s_.append(by_off[i.target])
        succ.append(s_)
    pred = [[] for _ in range(n)]
    for k, s_ in enumerate(succ):
        for t in s_:
            pred[t].append(k)
    keys = {('top',): 0}
    names = [('top',)]

    def vid(*key):
        if key not in keys:
            keys[key] = len(names)
            names.append(key)
        return keys[key]

    EXEC = 126

    def is_pair(o):
        return o is not None and o.kind == 'reg' and o.file == 's' and o.count == 2

    def is_sreg(o):
        return o is not None and o.kind == 'reg' and o.file == 's' and o.count == 1 and o.first not in (EXEC, EXEC + 1)

    # state: 'X' -> (value, None); pair's first register -> (value, None); ('h', register) -> (value, half): one
    # 32-bit half of a value, moved alone; ('slot', vgpr, lane) -> (value, half): a half spilled into a VGPR lane
    def transfer(k, state, record=None):
        i = insts[k]
        b, ops = i.base, i.ops or []
        dst = ops[0] if ops else None
        x = state['X'][0]
        new = dict(state)

        def val(o):
            if o is None:
                return None
            if o.kind == 'const' and o.value == 0xffffffff:
                return 0
            if is_pair(o):
                if o.first == EXEC:
                    return x
                e = state.get(o.first)
                return e[0] if e is not None else None
            return None

        def half_of(r):
            """the half of a value that single register r holds"""
            e = state.get(('h', r))
            if e is not None:
                return e
            e = state.get(r)
            if e is not None:
                return (e[0], 0)
            e = state.get(r - 1)
            if e is not None:
                return (e[0], 1)
            return None

        def define(kind, deps):
            v = vid(kind, k)
            if record is not None:
                record[v] = (kind, tuple(deps))
            return v

        keep = {}                          # variable -> entry it holds behind the instruction
        wrote_exec = False
        if b.startswith('v_cmpx'):
            new['X'] = (define('n', [x]), None)
            wrote_exec = True
        elif 'saveexec' in b:
            s0 = val(ops[1]) if len(ops) > 1 else None
            if b == 's_and_saveexec_b64':
                nx = define('n', [x] + ([s0] if s0 is not None else []))
            elif b == 's_andn1_saveexec_b64':
                nx = define('n', [x])
            elif b == 's_orn2_saveexec_b64' and s0 is not None and s0 == x:
                nx = 0                      # exec | ~exec: every lane (the whole-wave idiom)
            elif b == 's_or_saveexec_b64' and s0 is not None:
                nx = x if s0 == x else define('or', [s0, x])
            else:
                nx = define('u', [])
            new['X'] = (nx, None)
            wrote_exec = True
            if is_pair(dst) and dst.first != EXEC:
                keep[dst.first] = (x, None)
        elif is_pair(dst) and dst.first == EXEC:
            s0 = val(ops[1]) if len(ops) > 1 else None
            s1 = val(ops[2]) if len(ops) > 2 else None
            if b == 's_mov_b64':
                nx = s0 if s0 is not None else define('u', [])
            elif b == 's_and_b64' and (s0 is not None or s1 is not None):
                nx = define('n', [v for v in (s0, s1) if v is not None])
            elif b == 's_andn2_b64' and s0 is not None:
                nx = define('n', [s0])
            elif b == 's_or_b64' and s0 is not None and s1 is not None:
                nx = s0 if s0 == s1 else define('or', [s0, s1])
            else:
                nx = define('u', [])
            new['X'] = (nx, None)
            wrote_exec = True
        elif is_pair(dst) and b in ('s_mov_b64', 's_and_b64', 's_andn2_b64'):
            s0 = val(ops[1]) if len(ops) > 1 else None
            s1 = val(ops[2]) if b == 's_and_b64' and len(ops) > 2 else None
            if b == 's_mov_b64':
                v = s0
            elif b == 's_and_b64':
                deps = [v_ for v_ in (s0, s1) if v_ is not None]
                v = define('m', deps) if deps else None
            else:
                v = define('m', [s0]) if s0 is not None else None
            if v is not None:
                keep[dst.first] = (v, None)
        elif b == 's_mov_b32' and len(ops) == 2 and is_sreg(dst) and is_sreg(ops[1]):
            e = half_of(ops[1].first)
            if e is not None:
                keep[('h', dst.first)] = e
        elif b == 'v_readlane_b32' and len(ops) == 3 and ops[2].kind == 'const' and ops[1].kind == 'reg' and \
                ops[1].file == 'v' and is_sreg(dst):
            e = state.get(('slot', ops[1].first, ops[2].value))
            if e is not None:
                keep[('h', dst.first)] = e
        # a VGPR written: its spill lanes are gone (v_writelane with a constant lane: that lane only)
        if b == 'v_writelane_b32' and len(ops) == 3 and ops[2].kind == 'const' and is_sreg(ops[1]) and \
                dst.kind == 'reg' and dst.file == 'v':
            e = half_of(ops[1].first)
            slot = ('slot', dst.first, ops[2].value)
            if e is not None:
                new[slot] = e
            else:
                new.pop(slot, None)
        else:
            written = set(guard_vdefs(i))
            if written:
                for var in [var for var in new if isinstance(var, tuple) and var[0] == 'slot' and var[1] in written]:
                    del new[var]
        for r in all_sgpr_defs(i):
            ri = int(r[1:])
            if ri in (EXEC, EXEC + 1):
                if not wrote_exec:
                    new['X'] = (define('u', []), None)
                    wrote_exec = True
                continue
            new.pop(ri, None)
            new.pop(ri - 1, None)
            new.pop(('h', ri), None)
        for var, e in keep.items():
            new[var] = e
            if isinstance(var, int):
                # a whole pair: no half of it is held apart any more
                new.pop(('h', var), None)
                new.pop(('h', var + 1), None)
                new.pop(var - 1, None)
                new.pop(var + 1, None)
        for var in keep:
            # two halves of one value side by side are the pair again (a mask reloaded from its spill)
            if isinstance(var, tuple) and var[0] == 'h':
                for lo in (var[1], var[1] - 1):
                    a_, b_ = new.get(('h', lo)), new.get(('h', lo + 1))
                    if a_ is not None and b_ is not None and a_[0] == b_[0] and a_[1] == 0 and b_[1] == 1:
                        del new[('h', lo)]
                        del new[('h', lo + 1)]
                        new.pop(lo - 1, None)
                        new.pop(lo + 1, None)
                        new[lo] = (a_[0], None)
        return new

    made_phi, dropped = set(), set()

    def join(k, states):
        """states: the out states of the ways in that are reached. A variable that had different values on the ways
        once keeps its phi for the rest of the iteration (and one that was not held on every way stays dropped), so
        the iteration only moves one way; phis that turn out to be trivial are removed afterwards."""
        common = set(states[0])
        for s_ in states[1:]:
            common &= set(s_)
        out = {}
        for var in set().union(*states):
            if var not in common:
                dropped.add((k, var))
        for var in common:
            if (k, var) in dropped:
                continue
            halves = set(s_[var][1] for s_ in states)
            if len(halves) != 1:
                dropped.add((k, var))
                continue
            half = next(iter(halves))
            if (k, var) not in made_phi:
                vals = set(s_[var][0] for s_ in states)
                if len(vals) == 1:
                    out[var] = (next(iter(vals)), half)
                    continue
                made_phi.add((k, var))
            out[var] = (vid('phi', k, var), half)
        return out

    state_in, state_out = [None] * n, [None] * n
    work, inq = collections.deque([0]), {0}
    visits = 0
    while work:
        k = work.popleft()
        inq.discard(k)
        visits += 1
        if visits > 80 * n + 100000:
            raise RuntimeError('exec values: no fixpoint')
        reached = [state_out[q] for q in pred[k] if state_out[q] is not None]
        if k == 0:
            reached.append({'X': (0, None)})
        if not reached:
            continue
        sin = reached[0] if len(reached) == 1 and len(pred[k]) + (1 if k == 0 else 0) == 1 else join(k, reached)
        if sin == state_in[k] and state_out[k] is not None:
            continue
        state_in[k] = sin
        out = transfer(k, sin)
        if out != state_out[k]:
            state_out[k] = out
            for t in succ[k]:
                if t not in inq:
                    work.append(t)
                    inq.add(t)
    # phis that are one value after all (every way gives the same value, or the phi itself through a loop), and
    # phis of one join that get the same value on every way: one value. Until nothing changes.
    fwd = {}

    def resolve(v):
        root = v
        while root in fwd:
            root = fwd[root]
        while v in fwd:
            fwd[v], v = root, fwd[v]
        return root

    phi_ops = {}

    def operands(k, var):
        ops_ = [None if state_out[q] is None or var not in state_out[q] else resolve(state_out[q][var][0])
                for q in pred[k]]
        if k == 0:
            ops_.append(0)
        return ops_

    changed = True
    while changed:
        changed = False
        groups = {}
        for (k, var) in made_phi:
            if state_in[k] is None or var not in state_in[k]:
                continue
            me = keys[('phi', k, var)]
            if resolve(me) != me:
                continue
            ops_ = operands(k, var)
            if None in ops_ and any(state_out[q] is not None and var not in state_out[q] for q in pred[k]):
                continue                      # (cannot be: the variable would have been dropped)
            distinct = set(ops_) - {None, me}
            if len(distinct) == 1:
                fwd[me] = next(iter(distinct))
                changed = True
                continue
            sig = (k, tuple('self' if o == me else o for o in ops_))
            if sig in groups:
                fwd[me] = groups[sig]
                changed = True
            else:
                groups[sig] = me
                phi_ops[me] = sig[1]
    for st_ in (state_in, state_out):
        for k in range(n):
            if st_[k] is not None:
                st_[k] = {var: (resolve(v), half) for var, (v, half) in st_[k].items()}
    # the definitions, from the final states
    record = {}
    defined_at = [[] for _ in range(n)]
    phis_at = [set() for _ in range(n)]
    for k in range(n):
        if state_in[k] is None:
            continue
        before = set(record)
        transfer(k, state_in[k], record)
        defined_at[k] = [v for v in record if v not in before]
        for var, (v, _half) in state_in[k].items():
            key = names[v]
            if key[0] == 'phi' and key[1] == k and v not in record:
                ops_ = tuple('self' if o == v else o for o in operands(k, key[2]))
                phi_ops[v] = ops_
                record[v] = ('phi', tuple(sorted(set(ops_) - {None, 'self'})))
                phis_at[k].add(v)
    for v, (kind, deps) in list(record.items()):
        for d_ in deps:
            if d_ != 0 and d_ not in record:
                raise RuntimeError('exec values: a value made from one with no definition')
    # a cycle of values with no phi on it would make the subset relation below circular: there is none in a program
    # whose loops are entered at their headers; checked, not assumed
    color = {}

    def visit(v):
        stack = [(v, iter(record.get(v, ('u', ()))[1]))]
        color[v] = 1
        while stack:
            node, it = stack[-1]
            for d_ in it:
                if d_ == 0 or record.get(d_, ('u', ()))[0] == 'phi':
                    continue
                if color.get(d_) == 1:
                    raise RuntimeError('exec values: a cycle with no join')
                if d_ not in color:
                    color[d_] = 1
                    stack.append((d_, iter(record.get(d_, ('u', ()))[1])))
                    break
            else:
                color[node] = 2
                stack.pop()

    for v in list(record):
        if v not in color and record[v][0] != 'phi':
            visit(v)
    below = {}

    def within_set(x):
        """the values provably within x: the greatest set closed under the rules (a loop's phi stands by its entry)"""
        got = below.get(x)
        if got is None:
            got = set(record) | {x}
            changed = True
            while changed:
                changed = False
                for v in list(got):
                    if v == x:
                        continue
                    kind, deps = record[v]
                    if kind in ('n', 'm'):
                        ok = any(d_ in got for d_ in deps)
                    elif kind in ('phi', 'or'):
                        ok = bool(deps) and all(d_ in got for d_ in deps)
                    else:
                        ok = False
                    if not ok:
                        got.discard(v)
                        changed = True
            below[x] = got
        return got

    def sub(y, x):
        if y is None or x is None:
            return False
        return y == x or x == 0 or (y != 0 and y in record and y in within_set(x))

    ev = ExecValues()
    ev.x_in = [s_['X'][0] if s_ is not None else None for s_ in state_in]
    ev.x_out = [s_['X'][0] if s_ is not None else None for s_ in state_out]
    ev.state_in, ev.state_out, ev.names, ev.defs, ev.sub = state_in, state_out, names, record, sub
    ev.defined_at, ev.phis_at, ev.succ, ev.pred, ev.phi_ops = defined_at, phis_at, succ, pred, phi_ops
    return ev


def exec_guards_needed2(insts, ev=None, text_uses=None):
    """exec_guards_needed over exec_values: the VGPR writes that must keep the exec guard. A lane that is inactive
    at a write keeps its old value, which matters only if that lane reads the register later before writing it.
    Backward: per register the exec values of the reads still waiting for a write ("pending"). A write under exec x
    serves the readers whose value lies within x; it needs the guard when another reader waits (a cross-lane read
    reads every lane: value 0). Going backward over the place that defines a value, the readers within that value
    are readers within what it was made from (the lanes it names do not exist before); over a join, readers within
    the join's phi are readers within what the way holds."""
    if ev is None:
        ev = exec_values(insts)
    n = len(insts)
    sub = ev.sub

    def lift(pend, sym, to):
        return {r: frozenset(to if sub(y, sym) else y for y in ys) for r, ys in pend.items()}

    defs = [guard_vdefs(i) for i in insts]
    uses = [guard_vuses(i) for i in insts]
    if text_uses is not None:
        uses = [sorted(set(u) | text_uses[k]) for k, u in enumerate(uses)]
    xlane = [i.base.startswith(('v_readlane', 'v_readfirstlane', 'v_permlane', 'ds_swizzle', 'ds_permute',
                                'ds_bpermute')) or 'dpp' in i.op for i in insts]
    pend_in = [dict() for _ in range(n)]
    need = set()
    changed, rounds = True, 0
    while changed:
        changed = False
        rounds += 1
        if rounds > 200:
            raise RuntimeError('exec guards: no fixpoint')
        for k in range(n - 1, -1, -1):
            if ev.x_in[k] is None:
                continue
            acc = collections.defaultdict(set)
            for t in ev.succ[k]:
                if ev.x_in[t] is None:
                    continue
                pd = pend_in[t]
                for v in ev.phis_at[t]:
                    to = ev.phi_ops[v][ev.pred[t].index(k)]
                    if to is None or to == 'self':
                        # (through a loop the phi keeps its own lanes on this way: nothing to rename)
                        continue
                    if to != v:
                        pd = lift(pd, v, to)
                for r, ys in pd.items():
                    acc[r] |= ys
            cur = {r: frozenset(ys) for r, ys in acc.items()}
            for v in ev.defined_at[k]:
                kind, deps = ev.defs[v]
                cur = lift(cur, v, deps[0] if kind in ('n', 'm') and deps else 0)
            x = ev.x_in[k]
            for r in defs[k]:
                ys = cur.get(r, frozenset())
                if any(not sub(y, x) for y in ys):
                    need.add(k)
                cur[r] = frozenset(y for y in ys if not sub(y, x))
            y = 0 if xlane[k] else x
            for r in uses[k]:
                cur[r] = cur.get(r, frozenset()) | {y}
            cur = {r: ys for r, ys in cur.items() if ys}
            if cur != pend_in[k]:
                pend_in[k] = cur
                changed = True
    need.update(k for k in range(n) if ev.x_in[k] is None)
    return need


def text_vuses(per_inst):
    """per instruction, the VGPRs its emitted statements read (a name that is only assigned is not read)"""
    out = []
    for entries in per_inst:
        u = set()
        for text, _valu, _half in entries:
            u.update(int(x) for x in re.findall(r'\bv(\d+)_\d\b', re.sub(r'\bv\d+_\d =(?!=)', ' =', text)))
        out.append(u)
    return out


def exec_guards_needed(insts, text_uses=None):
    """The VGPR writes that must keep the exec guard: a lane that is inactive at the write keeps its old value, which
    matters only if that lane reads the register later before writing it itself.

    Exec values are symbols in a tree (a child's lanes are a subset of its parent's; 0 = the lanes the wave started
    with): a narrowing (v_cmpx, s_and_saveexec, s_and/andn2 into exec) creates a child, a restore from a saved copy
    reuses the saved symbol, control-flow merges of different symbols and unknown exec writes create fresh symbols.
    A symbol created inside a loop stands for different lanes in each iteration, so the backward pass lifts pending
    readers to the parent symbol where it crosses the point that creates their symbol. A write with symbol X covers
    the readers whose symbol lies in X's subtree; it needs the guard when a reader outside remains (cross-lane reads
    read every lane: symbol 0). Returns the set of instruction indices whose VGPR writes need the guard."""
    n = len(insts)
    exec_guards_needed.symbols = None
    by_off = {i.off: k for k, i in enumerate(insts)}
    succ = []
    for k, i in enumerate(insts):
        s = []
        if i.op != 's_endpgm':
            if i.op != 's_branch' and k + 1 < n:
                s.append(k + 1)
            if i.target is not None and i.target in by_off:
                s.append(by_off[i.target])
        succ.append(s)
    pred = [[] for _ in range(n)]
    for k, s in enumerate(succ):
        for t in s:
            pred[t].append(k)
    parent = [None]
    created = [None]
    memo = {}

    def new_sym(key, par, at):
        if key not in memo:
            memo[key] = len(parent)
            parent.append(par)
            created.append(at)
        else:
            parent[memo[key]] = par
        return memo[key]

    def anc(x):
        out = []
        while x is not None:
            out.append(x)
            x = parent[x]
            if len(out) > 100000:
                raise RuntimeError('exec symbol cycle')
        return out

    def within(y, x):
        return x in anc(y)

    def lca(syms):
        common = set(anc(syms[0]))
        for x in syms[1:]:
            common &= set(anc(x))
        for a in anc(syms[0]):
            if a in common:
                return a
        return 0

    def pair_of(o):
        return o.first if o.kind == 'reg' and o.file == 's' and o.count == 2 else None

    EXEC = 126
    ex_in, ex_out, pairs_in, pairs_out = [None] * n, [None] * n, [None] * n, [None] * n
    ex_in[0], pairs_in[0] = 0, {}
    work, inq = collections.deque([0]), {0}
    visits = 0
    while work:
        k = work.popleft()
        inq.discard(k)
        visits += 1
        if visits > 50 * n + 100000:
            raise RuntimeError('exec symbols: no fixpoint')
        if k != 0:
            ins = [q for q in pred[k] if ex_out[q] is not None]
            if not ins:
                continue
            syms = [ex_out[q] for q in ins]
            if all(x == syms[0] for x in syms):
                ex_in[k] = syms[0]
            else:
                m = memo.get(('merge', k))
                par = lca(syms)
                if m is not None and within(par, m):
                    par = 0
                ex_in[k] = new_sym(('merge', k), par, ('merge', k))
            pm = dict(pairs_out[ins[0]])
            for q in ins[1:]:
                pm = {r: x for r, x in pm.items() if pairs_out[q].get(r) == x}
            pairs_in[k] = pm
        ex, pairs = ex_in[k], dict(pairs_in[k])
        i = insts[k]
        b, ops = i.base, i.ops
        dst = ops[0] if ops else None

        def sym_of(o):
            if o is None:
                return None
            if o.kind == 'const' and o.value == 0xffffffff:
                return 0
            if o.kind == 'reg' and o.file == 's' and o.first == EXEC and o.count == 2:
                return ex
            p = pair_of(o)
            return pairs.get(p) if p is not None else None

        nex = ex
        kept = None
        if b.startswith('v_cmpx'):
            nex = new_sym(('n', k, ex), ex, k)
        elif 'saveexec' in b:
            s0 = sym_of(ops[1]) if len(ops) > 1 else None
            if b in ('s_and_saveexec_b64', 's_andn1_saveexec_b64'):
                nex = new_sym(('n', k, ex), ex, k)
            elif b == 's_orn2_saveexec_b64' and s0 is not None and within(ex, s0):
                nex = 0                 # S0 | ~EXEC with EXEC within S0: every lane (the whole-wave idiom)
            elif b == 's_or_saveexec_b64' and s0 is not None:
                nex = s0 if within(ex, s0) else new_sym(('u', k), lca([s0, ex]), k)
            else:
                nex = new_sym(('u', k), 0, k)
            if dst is not None and pair_of(dst) is not None:
                pairs[pair_of(dst)] = ex
                kept = pair_of(dst)
        elif dst is not None and dst.kind == 'reg' and dst.file == 's' and dst.first == EXEC:
            s0 = sym_of(ops[1]) if len(ops) > 1 else None
            s1 = sym_of(ops[2]) if len(ops) > 2 else None
            if b == 's_mov_b64':
                nex = s0 if s0 is not None else new_sym(('u', k), 0, k)
            elif b in ('s_and_b64', 's_andn2_b64'):
                base = s0 if s0 is not None else (s1 if b == 's_and_b64' else None)
                nex = new_sym(('n', k, base), base, k) if base is not None else new_sym(('u', k), 0, k)
            elif b == 's_or_b64' and s0 is not None and s1 is not None:
                nex = s1 if within(s0, s1) else (s0 if within(s1, s0) else new_sym(('u', k), lca([s0, s1]), k))
            else:
                nex = new_sym(('u', k), 0, k)
        elif dst is not None and pair_of(dst) is not None and b in ('s_mov_b64', 's_and_b64', 's_andn2_b64'):
            s0 = sym_of(ops[1]) if len(ops) > 1 else None
            s1 = sym_of(ops[2]) if b == 's_and_b64' and len(ops) > 2 else None
            if b == 's_mov_b64':
                v = s0
            else:
                base = s0 if s0 is not None else s1
                v = new_sym(('m', k, base), base, k) if base is not None else None
            if v is not None:
                pairs[pair_of(dst)] = v
                kept = pair_of(dst)
        for r in all_sgpr_defs(i):
            ri = int(r[1:])
            if ri in (EXEC, EXEC + 1) or (kept is not None and ri in (kept, kept + 1)):
                continue
            for p in (ri, ri - 1):
                pairs.pop(p, None)
        changed = ex_out[k] != nex or pairs_out[k] != pairs
        ex_out[k], pairs_out[k] = nex, pairs
        if changed:
            for t in succ[k]:
                if t not in inq:
                    work.append(t)
                    inq.add(t)

    exec_guards_needed.symbols = (list(ex_in), within)
    exec_guards_needed.debug = (parent, created, memo)

    def lift(pend, sym, to):
        return {r: frozenset(to if within(y, sym) else y for y in ys) for r, ys in pend.items()}

    defs = [guard_vdefs(i) for i in insts]
    uses = [guard_vuses(i) for i in insts]
    if text_uses is not None:
        uses = [sorted(set(u) | text_uses[k]) for k, u in enumerate(uses)]
    xlane = [i.base.startswith(('v_readlane', 'v_readfirstlane', 'v_permlane', 'ds_swizzle', 'ds_permute',
                                'ds_bpermute')) or 'dpp' in i.op for i in insts]
    pend_in = [dict() for _ in range(n)]
    need = set()
    changed, rounds = True, 0
    while changed:
        changed = False
        rounds += 1
        if rounds > 200:
            raise RuntimeError('exec guards: no fixpoint')
        for k in range(n - 1, -1, -1):
            if ex_in[k] is None:
                continue
            acc = collections.defaultdict(set)
            for t in succ[k]:
                p = pend_in[t]
                if ex_in[t] is not None and ex_in[t] != ex_out[k] and created[ex_in[t]] == ('merge', t):
                    p = lift(p, ex_in[t], ex_out[k])
                for r, ys in p.items():
                    acc[r] |= ys
            cur = {r: frozenset(ys) for r, ys in acc.items()}
            if ex_out[k] != ex_in[k] and created[ex_out[k]] == k:
                cur = lift(cur, ex_out[k], parent[ex_out[k]])
            x = ex_in[k]
            for r in defs[k]:
                ys = cur.get(r, frozenset())
                if any(not within(y, x) for y in ys):
                    need.add(k)
                cur[r] = frozenset(y for y in ys if not within(y, x))
            y = 0 if xlane[k] else x
            for r in uses[k]:
                cur[r] = cur.get(r, frozenset()) | {y}
            cur = {r: ys for r, ys in cur.items() if ys}
            if cur != pend_in[k]:
                pend_in[k] = cur
                changed = True
    # unreached instructions keep their guards
    need.update(k for k in range(n) if ex_in[k] is None)
    return need


def exec_known_true(insts, st, lane_branch, wave):
    """per instruction: is the thread's exec bit known to be 1 before it (forward must-analysis over the
    instruction-level control flow; lane masks in SGPR pairs that are known 1 are tracked too, and the pairs known to
    EQUAL exec: `s_orn2_saveexec_b64 d, s` with s == exec sets every lane, the form the compiler uses around a wave
    reduction: exec = active | ~active)"""
    n = len(insts)
    succ = [[] for _ in range(n)]
    for k, i in enumerate(insts):
        if i.op == 's_endpgm':
            continue
        if i.target is not None:
            t = st.index.get(i.target, n)
            succ[k].append((t, 'taken'))
            if i.op != 's_branch':
                succ[k].append((k + 1, 'fall'))
        else:
            succ[k].append((k + 1, 'fall'))
    state_in = [None] * (n + 1)
    state_in[0] = (True, frozenset(), frozenset())
    work = [0]
    queued = {0}

    def transfer(k, ekt, mk, eq):
        """-> exec known 1, the SGPR pairs known 1, the SGPR pairs known equal to exec"""
        i = insts[k]
        b, ops = i.base, i.ops
        mk, eq = set(mk), set(eq)
        d = ops[0] if ops else None
        if b.startswith('v_cmpx'):
            return False, mk, set()
        if 'saveexec' in b:
            src = ops[1]
            src_known = src.kind == 'reg' and src.first in mk
            # (SHADER_SR_ORN2_COPY_ONLY=1: only a saved copy of exec counts, as before ekt1: to tell the rules apart)
            src_exec = src.kind == 'reg' and src.file == 's' and (
                src.first in eq or (src.first == 126 and not os.environ.get('SHADER_SR_ORN2_COPY_ONLY')))
            if ekt:
                mk.add(d.first)
            else:
                mk.discard(d.first)
            if b in ('s_and_saveexec_b64', 's_or_saveexec_b64') and src_exec:
                # exec & exec, exec | exec: exec stays; the destination holds it too
                eq.add(d.first)
                return ekt, mk, eq
            if b == 's_and_saveexec_b64':
                return ekt and src_known, mk, set()
            if b == 's_orn2_saveexec_b64':
                return src_known or src_exec, mk, set()
            return False, mk, set()
        if d is not None and d.kind == 'reg' and d.file == 's' and d.first == 126:
            a = ops[1] if len(ops) > 1 else None
            if b == 's_mov_b64':
                if a.kind == 'const':
                    return a.value != 0 and a.text.startswith('-'), mk, set()
                if a.kind == 'reg' and a.file == 's':
                    return a.first in mk, mk, {a.first}
                return False, mk, set()
            if b == 's_or_b64':
                x, y = ops[1], ops[2]
                known = lambda o: o.kind == 'reg' and (o.first in mk or (o.first == 126 and ekt))
                return known(x) or known(y), mk, set()
            return False, mk, set()
        if b == 's_mov_b64' and d is not None and d.kind == 'reg' and len(ops) > 1 and ops[1].kind == 'reg' and \
                ops[1].first == 126:
            if ekt:
                mk.add(d.first)
            else:
                mk.discard(d.first)
            eq.add(d.first)
            return ekt, mk, eq
        for r in all_sgpr_defs(i):
            idx = int(r[1:])
            mk.discard(idx)
            mk.discard(idx - 1)
            eq.discard(idx)
            eq.discard(idx - 1)
        return ekt, mk, eq

    while work:
        k = work.pop()
        queued.discard(k)
        if k >= n:
            continue
        ekt, mk, eq = state_in[k]
        out_ekt, out_mk, out_eq = transfer(k, ekt, mk, eq)
        i = insts[k]
        for t, kind in succ[k]:
            e = out_ekt
            if k in lane_branch and k not in wave:
                if i.op == 's_cbranch_execz':
                    e = kind == 'fall'
                elif i.op == 's_cbranch_execnz':
                    e = kind == 'taken'
            new = (e, frozenset(out_mk), frozenset(out_eq))
            old = state_in[t] if t <= n else None
            if old is None:
                merged = new
            else:
                merged = (old[0] and new[0], old[1] & new[1], old[2] & new[2])
            if merged != old:
                state_in[t] = merged
                if t not in queued:
                    work.append(t)
                    queued.add(t)
    return [s[0] if s is not None else False for s in state_in[:n]]


def one_block(text, head):
    """is `text` one block `head ... }` (the brace `head` opens closes at the end of the text)?"""
    if not text.startswith(head) or not text.endswith(' }'):
        return False
    depth = 1
    for k in range(len(head), len(text)):
        c = text[k]
        if c == '{':
            depth += 1
        elif c == '}':
            depth -= 1
            if depth == 0:
                return k == len(text) - 1
    return False


REDUCTIONS = {'v_min_f32': 'fred_min', 'v_max_f32': 'fred_max'}     # by keys, the instruction's NaN / zero rule


def reduction_idioms(tr, insts, st, per_inst, ekt):
    """One lane per thread: the reduction over a wave that the PS5 compiler makes from WaveActiveMin / Max in the
    source, lowered as one subgroup reduction instead of lane shuffles.
        v_op_dpp r, r, r row_shr:1 / 2 / 4 / 8      inclusive scan inside each row of 16 lanes
        v_permlanex16_b32 t, r, -1, -1             lane 15 of the other row of the same 32 lanes
        v_op r, r, t                               lanes 15 and 31: the result over the 32 lanes
        v_readlane_b32 s, r, 31 | 63               the two halves' results (combined by scalar code)
    Taken only when every step runs with all lanes active, in straight-line code outside loops, when r is read by
    nothing but those v_readlane until it is written again, and t by nothing after the combine. Then: the scan and
    the permute emit nothing, the combine is the subgroup's reduction (every lane holds the result), and each
    v_readlane is the thread's own value. Returns the number of reductions lowered."""
    n = len(insts)
    edges = set(st.fwd) | set(st.fwd.values()) | set(st.latches) | set(st.loops)
    in_loop = lambda k: any(h <= k <= j for h, j in st.loops.items())
    same = lambda o, r: o.kind == 'reg' and o.file == 'v' and o.count == 1 and o.first == r
    done = 0
    for k, i in enumerate(insts):
        if i.encoding != 'dpp' or i.base not in REDUCTIONS or str(i.mods.get('row_shr')) != '1' or len(i.ops) != 3:
            continue
        d = i.ops[0]
        if d.kind != 'reg' or d.file != 'v' or d.count != 1:
            continue
        r = d.first
        plain = lambda x: (x.mods.get('row_mask', '0xf') == '0xf' and x.mods.get('bank_mask', '0xf') == '0xf' and
                           not x.mods.get('bound_ctrl') and all(same(o, r) for o in x.ops))
        if not plain(i) or in_loop(k):
            continue
        chain, want, perm, comb, t, ok, j = [k], ['2', '4', '8'], None, None, None, True, k + 1
        while j < n:
            x = insts[j]
            if j in edges or x.op == 's_endpgm':
                ok = False
                break
            uses, defs = guard_vuses(x), guard_vdefs(x)
            if (want and x.encoding == 'dpp' and x.base == i.base and len(x.ops) == 3 and
                    str(x.mods.get('row_shr')) == want[0] and plain(x)):
                chain.append(j)
                want.pop(0)
            elif (not want and perm is None and x.base == 'v_permlanex16_b32' and len(x.ops) == 4 and
                  same(x.ops[1], r) and all(o.kind == 'const' and o.value == 0xffffffff for o in x.ops[2:]) and
                  x.ops[0].kind == 'reg' and x.ops[0].file == 'v' and x.ops[0].first != r):
                perm, t = j, x.ops[0].first
            elif (perm is not None and x.base == i.base and x.encoding != 'dpp' and len(x.ops) == 3 and
                  same(x.ops[0], r) and sorted(o.first for o in x.ops[1:] if o.kind == 'reg' and o.file == 'v')
                  == sorted((r, t)) and 'sdwa' not in x.op):
                comb = j
                break
            elif r in uses or r in defs or (t is not None and (t in uses or t in defs)):
                ok = False
                break
            j += 1
        if not ok or comb is None or want or not all(ekt[q] for q in chain + [perm, comb]):
            continue
        reads, r_live, t_live = [], True, True
        for j in range(comb + 1, n):
            x = insts[j]
            uses, defs = guard_vuses(x), guard_vdefs(x)
            if r_live and x.base == 'v_readlane_b32' and same(x.ops[1], r):
                lane = x.ops[2]
                if lane.kind != 'const' or lane.value not in (31, 63):
                    ok = False
                    break
                reads.append(j)
            elif r_live and r in uses:
                ok = False
                break
            if t_live and t in uses:
                ok = False
                break
            if r in defs:
                r_live = False
            if t in defs:
                t_live = False
            if not r_live and not t_live:
                break
        if not ok:
            continue
        for q in chain + [perm]:
            per_inst[q] = []
        if getattr(tr, 'exact_wave', False):
            # exact: each half reduces, the two results cross the halves once; lane 31 is the lower half's, 63 the upper's
            hv = 'HV_%x' % insts[comb].off
            tr.exact_decls.append('    uvec2 %s = uvec2(0u);' % hv)
            per_inst[comb] = [('v%d_0 = %s(v%d_0); %s = wave_halves(v%d_0);  '
                               '// reduction over each half of the wave' % (r, REDUCTIONS[i.base], r, hv, r), False, None)]
            for q in reads:
                per_inst[q] = [('s%d = %s.%s;' % (insts[q].ops[0].first, hv, 'x' if insts[q].ops[2].value == 31 else 'y'),
                                False, None)]
        else:
            per_inst[comb] = [('v%d_0 = %s(v%d_0);  // reduction over the subgroup' % (
                r, REDUCTIONS[i.base], r), False, 0)]
            for q in reads:
                per_inst[q] = [('s%d = v%d_0;' % (insts[q].ops[0].first, r), False, None)]
        done += 1
    return done


def innermost_end_outer(stack):
    """end of the block enclosing the innermost one (where an else-part may extend to)"""
    for blk in reversed(stack[:-1]):
        if blk[0] in ('if', 'else'):
            return blk[1]
        if blk[0] == 'loop':
            return blk[1] + 1
    return 1 << 30


def translate_shader(path, threads, lds_bytes, user_sgprs, tgid_sgpr, probes=False, resources=None, shape=None,
                     tidig=0, stage='cs', gfx_if=None, kyty=None, tgid=(1, 0, 0), lanes=2, kind_coerce=()):
    insts = gcnisa.decode(path)
    if stage != 'cs':
        # graphics: the user SGPRs follow the stage's system SGPRs (s[base, base + count)); the analyses see them all
        # as known at the start
        user_sgprs = gfx_if.user_data_base + user_sgprs
        lds_bytes = 4
    tr = Translator(insts, threads, lds_bytes, user_sgprs, tgid_sgpr)
    tr.kind_coerce, tr.kind_wanted = set(kind_coerce), set()
    tr.vgpr_limit = max([o.first + o.count for i in insts for o in i.ops if o.kind == 'reg' and o.file == 'v'] + [1])
    if stage != 'cs':
        tr.stage, tr.halves, tr.gfx = stage, (0,), gfx_if
    elif lanes == 1:
        # compute with one guest lane per thread: a host subgroup (32 threads) is treated as a wave of its own
        # ("half local"): ballots, counts, first lane, lane reads and row operations are the subgroup's. Exact only
        # for programs whose result does not depend on which 64 lanes form a wave (see DESIGN.md)
        tr.halves = (0,)
        # SHADER_SR_EXACT_WAVE=1: the guest wave is two subgroups and every wave operation is exact (prelude.EXACT_WAVE)
        tr.exact_wave = stage == 'cs' and bool(__import__('os').environ.get('SHADER_SR_EXACT_WAVE'))
        if stage == 'vs' and not __import__('os').environ.get('SHADER_SR_NO_VERTEX_INPUT'):
            tr.fetch_map = embedded_fetches(insts, gfx_if)
    res = images.load_resources(resources) if resources else None
    if res is None and kyty is not None and stage == 'cs':
        # the emulator module's own record names the images, samplers and their pairs with the module's bindings
        res = images.load_resources_gres(kyty.path)
        if not res['images'] and not res['samplers']:
            res = None
    if res is None and gfx_if is not None and (gfx_if.images or gfx_if.samplers):
        res = images.load_resources_gres(gfx_if.path)
    # compute modules of the emulator read heap images through the table in their flattened block (image_emit_kyty)
    kyty_heap = kyty is not None and stage == 'cs' and not __import__('os').environ.get('SHADER_SR_NO_COMPUTE_HEAP')
    tr.images = images.ImageMap(insts, res, all_sgpr_defs, user_sgprs,
                                heap_ok=gfx_if is not None or kyty_heap) if res else None
    if tr.images is not None:
        tr.images.kyty_compute = kyty_heap
    install_reversed(tr)
    tr.wave_points, tr.lds_points, tr.lds_reads, tr.lds_writes = set(), set(), set(), set()
    tr.exact_decls = []
    if not hasattr(tr, 'exact_wave'):
        tr.exact_wave = False
    tr.ballot_index = set()
    tr.uniform_branch = {}
    st = Structure(insts)
    tr.sload_node = {}
    tr.reach = scalar_reach(insts, user_sgprs, tr.sload_node)
    if kyty is not None and kyty.plan is not None:
        # a static record: the module's plan gives the slot of every scalar load by its path from the user data
        tr.kyty = kyty
        tr.kyty_bases, tr.kyty_slots, kyty.desc_at, unneeded, lost = kyty.plan_tables(tr.reach)
        tr.kyty_pointers = set(unneeded)
        for (kind, parent, offset, _extent) in tr.reach:
            if kind == 'load' and parent < len(tr.kyty_bases):
                tr.kyty_pointers.update((tr.kyty_bases[parent] + offset, tr.kyty_bases[parent] + offset + 4))
        tr.notes.append('kyty interface (plan): %d buffers, %d chain nodes, %d flattened words, %d descriptor words, '
                        '%d plan loads outside the chains' % (len(kyty.buffers), len(tr.kyty_bases), len(tr.kyty_slots),
                                                             len(kyty.desc_at), lost))
        # scalar load dwords the program never reads (a wide load of which some dwords are used): no value needed
        live = sgpr_live_out(insts, st) if not __import__('os').environ.get('SHADER_SR_NO_DEAD_LOADS') else None
        tr.sgpr_live_out = {i.off: live[k] for k, i in enumerate(insts)} if live is not None else {}
        if not __import__('os').environ.get('SHADER_SR_NO_TABLE_BUFFERS'):
            # buffers whose V# the program loads from a table (kyty_if.BufferMap)
            tr.kbufmap = kyty_if.BufferMap(insts, kyty, all_sgpr_defs, user_sgprs, images.constant_dwords,
                                           images.relax_offsets)
            tr.notes.append('kyty interface: %d buffer accesses matched to the record\'s buffers by first use, %d of '
                            'them through a V# from a table; %d loaded dwords are words of such V#s' % (
                                len(tr.kbufmap.source), len(tr.kbufmap.table), len(tr.kbufmap.words)))
            for note in tr.kbufmap.notes[:6]:
                tr.notes.append('kyty interface: ' + note)
            if tr.kbufmap.unanchored:
                tr.notes.append('kyty interface: %d buffer accesses fit no first use of the record' % tr.kbufmap.unanchored)
            if tr.kbufmap.unmatched and not tr.kyty_dma_capable():
                tr.unknown['buffer access through a table V# the module has no binding for (%05x %s)' %
                           tr.kbufmap.unmatched[0]] += len(tr.kbufmap.unmatched)
            if tr.kbufmap.value_uses:
                tr.unknown['a word of a table V# read as a number (%05x %s)' % tr.kbufmap.value_uses[0]] += len(
                    tr.kbufmap.value_uses)
    elif kyty is not None:
        tr.kyty = kyty
        tr.kyty_bases = kyty.node_bases(tr.reach)
        # the pointer dwords of the chains (loaded, then only followed) and the plain scalar loads in program order
        tr.kyty_pointers = set()
        for (kind, parent, offset, _extent), base in zip(tr.reach, tr.kyty_bases):
            if kind == 'load' and parent < len(tr.kyty_bases) and tr.kyty_bases[parent] is not None:
                tr.kyty_pointers.update((tr.kyty_bases[parent] + offset, tr.kyty_bases[parent] + offset + 4))
        plain = []
        for i in insts:
            if not i.base.startswith('s_load_dword'):
                continue
            d, base, off = i.ops
            node = tr.sload_node.get(i.off)
            if off.kind not in ('null', 'const') or node is None or tr.kyty_bases[node] is None:
                continue
            a0 = tr.kyty_bases[node] + int(i.mods.get('offset', '0'), 0) + (off.value if off.kind == 'const' else 0)
            for k in range(d.count):
                a = a0 + 4 * k
                if a not in kyty.desc_at and a not in tr.kyty_pointers and a not in plain:
                    plain.append(a)
        slots, why = kyty.scalar_slots(plain)
        tr.kyty_slots = slots or {}
        tr.notes.append('kyty interface: %d buffers, %d of %d chain nodes walked, %d loads in the record, %d plain '
                        'scalar loads%s' % (len(kyty.buffers), sum(1 for x in tr.kyty_bases if x is not None),
                                            len(tr.kyty_bases), len(kyty.loads), len(plain),
                                            '' if why is None else ': SLOTS DO NOT FIT (%s)' % why))
        if why is not None:
            tr.unknown['flattened words do not fit the scalar loads'] += 1
        if kyty.other_descriptor:
            tr.unknown['descriptors that are not buffers (images, samplers)'] += 1
    tr.code_tables, tr.getpc_ok = code_tables(insts, user_sgprs)
    tr.code_bytes = open(path, 'rb').read()
    tr.spill_reads, tr.spill_writes, tr.spill_kind = {}, {}, {}
    flow_succ = []
    for k_, i_ in enumerate(insts):
        s_ = []
        if i_.op != 's_endpgm':
            if i_.op != 's_branch' and k_ + 1 < len(insts):
                s_.append(k_ + 1)
            if i_.target is not None and i_.target in st.index:
                s_.append(st.index[i_.target])
        flow_succ.append(s_)
    tr.flow = (insts, flow_succ, {i_.off: k_ for k_, i_ in enumerate(insts)})
    if tr.exact_wave and not __import__('os').environ.get('SHADER_SR_NO_SPILL_SLOTS'):
        tr.spill_reads, tr.spill_writes = spill_slots(insts)
        if tr.spill_reads:
            tr.notes.append('SGPR spills in VGPR lanes: %d of %d constant-lane reads take the thread\'s own copy '
                            '(%d lanes)' % (len(tr.spill_reads), sum(1 for i in insts if i.base == 'v_readlane_b32' and
                                                                  i.ops[2].kind == 'const'),
                                            len(set(tr.spill_reads.values()))))
    # pass 1: translate every instruction (statements per instruction). The kinds of lane masks follow the control
    # flow: an instruction starts from what its predecessors leave, not from what the instruction in front of it
    # in the code left (kindflow1)
    flow_pred = [[] for _ in insts]
    for k_, s_ in enumerate(flow_succ):
        for t_ in s_:
            flow_pred[t_].append(k_)
    kind_in, kind_out = [None] * len(insts), [None] * len(insts)
    kind_entry = dict(tr.mask_kind)
    reach_out = [None] * len(insts)        # per instruction: SGPR pair -> the definitions (indices) that reach its end

    def kind_class(state, r_):
        v_ = state.get(r_)
        return v_ if v_ in ('mask', 'conflict') else ('value' if v_ == 'value' else None)

    per_inst = []
    for k, i in enumerate(insts):
        tr.cur = []
        states = [kind_out[p_] for p_ in flow_pred[k] if p_ < k and kind_out[p_] is not None]
        if k == 0:
            states = [kind_entry]
        elif not states:
            states = [kind_out[k - 1]]      # reached only from below (or not at all): as the code in front left it
        from_ = [p_ for p_ in flow_pred[k] if p_ < k and kind_out[p_] is not None] or ([k - 1] if k else [])
        reach = {}
        for p_ in from_:
            for r_, defs_ in reach_out[p_].items():
                reach[r_] = reach.get(r_, frozenset()) | defs_
        merged = {}
        for r_ in set().union(*states):
            kinds = set(kind_class(x_, r_) for x_ in states)
            if 'conflict' in kinds or ('mask' in kinds and len(kinds) > 1):
                # the paths disagree. A register nothing reads before it is written again may be anything
                live = tr.sgpr_read_later(i, r_, k) or tr.sgpr_read_later(i, r_ + 1, k)
                merged[r_] = 'conflict' if live else 'value'
                if live and tr.exact_wave and all(r_ in reach_out[p_] for p_ in from_):
                    # every path defines it: the number definitions can take the mask form (kindjoin1). Exact wave
                    # mode only: there the 64 lanes of a wave hold all 64 bits of the number between them, so a
                    # reader that wants the number back gets it from the ballot; a 32-lane wave would lose half
                    tr.kind_wanted.update((insts[d_].off, r_) for d_ in reach[r_]
                                          if kind_class(kind_out[d_], r_) != 'mask')
            elif 'mask' in kinds:
                merged[r_] = 'mask'
            elif 'value' in kinds:
                merged[r_] = 'value'
        tr.mask_kind.clear()
        tr.mask_kind.update(merged)
        kind_in[k] = merged
        if i.op in ('s_cbranch_vccz', 's_cbranch_vccnz'):
            tr.uniform_branch[k] = tr.mask_kind.get(106) == 'value'
        if i.target is None and i.op != 's_endpgm':
            tr.translate(i)
        for name_ in all_sgpr_defs(i):
            r_ = int(name_[1:]) & ~1
            if r_ >= 126:
                continue
            reach[r_] = frozenset((k,))
            if (i.off, r_) in tr.kind_coerce and dict.get(tr.mask_kind, r_) != 'mask':
                # a number that meets a lane mask at a join further on: into the mask form here (kindjoin1)
                tr.used_s.add(r_)
                tr.used_s.add(r_ + 1)
                tr.cur.append(('s%d = lane_bits2(s%d, s%d); s%d = 0u;' % (r_, r_, r_ + 1, r_ + 1), False, None))
                tr.mask_kind[r_] = 'mask'
                tr.unknown_note('numbers turned into the lane mask form where their path meets a mask')
        reach_out[k] = reach
        kind_out[k] = dict(tr.mask_kind)
        per_inst.append(tr.cur)
        if i.off in tr.ballot_uses:
            tr.ballot_index.add(k)
    # a back edge must bring the kinds its target started from, for every register the loop reads before it writes
    # it (the registers of a loop keep their kind in every program seen; this is the guard for one that does not)
    for k, i in enumerate(insts):
        for p_ in flow_pred[k]:
            if p_ < k:
                continue
            for r_ in set(kind_in[k]) | set(kind_out[p_]):
                a_, b_ = kind_class(kind_in[k], r_), kind_class(kind_out[p_], r_)
                if (a_ == 'mask') == (b_ == 'mask') and 'conflict' not in (a_, b_):
                    continue
                if tr.sgpr_read_later(i, r_, k) or tr.sgpr_read_later(i, r_ + 1, k):
                    tr.kind_conflicts.add((i.off, r_))
    # only for a register whose disagreement something reads (kindjoin2): "live" above is the coarse test
    read_ = set(r_ for _off, r_ in tr.kind_conflicts)
    wanted_ = set(w_ for w_ in tr.kind_wanted if w_[1] in read_)
    if wanted_ - tr.kind_coerce:
        raise KindRestart(wanted_ | tr.kind_coerce)
    if tr.kind_conflicts:
        tr.unknown['a scalar register read where it is a lane mask on one path and a number on another (%s)' % ', '.join(
            's%d at 0x%x' % (r_, off_) for off_, r_ in sorted(tr.kind_conflicts)[:4])] += len(tr.kind_conflicts)
    # classify and emit; LDS reads that follow LDS writes inside lane-level regions (cross-lane data through LDS,
    # which the guest wave orders by executing in lockstep) become wave points, then again until none is left
    if tr.exact_wave and not __import__('os').environ.get('SHADER_SR_EXACT_OWN_SCC'):
        # (SHADER_SR_EXACT_OWN_SCC=1: the old statements, to rebuild an older set)
        scc_votes = exact_scc(insts, st, per_inst)
        if scc_votes:
            tr.notes.append('exact wave mode: the condition of %d lane mask operations is read later: voted by the '
                            'wave' % scc_votes)
    per_inst_orig = [list(x) for x in per_inst]
    # VGPR writes that keep the exec guard (SHADER_SR_ALL_GUARDS=1: every write keeps it)
    import os
    # one guard block per run of a lane's statements (shorter code: fewer blocks and phis). On in the one-lane
    # compute mode; SHADER_SR_MERGE_GUARDS=1 for the others (off by default: their modules stay as they were)
    merge_guards = (stage == 'cs' and tr.halves == (0,)) or bool(os.environ.get('SHADER_SR_MERGE_GUARDS'))
    budget = ' && BUDGET_-- != 0u' if os.environ.get('SHADER_SR_LOOP_BUDGET') else ''
    if os.environ.get('SHADER_SR_ALL_GUARDS'):
        guard_need = set(range(len(insts)))
    else:
        try:
            guard_need = exec_guards_needed(
                insts, None if os.environ.get('SHADER_SR_GUARD_OPERANDS_ONLY') else text_vuses(per_inst))
        except RuntimeError as e:
            # the exec symbol analysis did not converge (merge symbols inside loops): every write keeps its guard,
            # which is what the guest does
            tr.notes.append('exec guards: %s, every VGPR write keeps its exec guard' % e)
            guard_need = set(range(len(insts)))
    pure_writes = [k for k, i in enumerate(insts) if guard_vdefs(i) and guard_pure_alu(i)]
    tr.notes.append('exec guards: %d of %d VALU writes need none' % (
        sum(1 for k in pure_writes if k not in guard_need), len(pure_writes)))
    tr.uniform_reads, tr.uniform_decls, tr.uniform_votes = set(), [], set()
    if stage == 'cs' and tr.halves == (0,) and kyty is not None and guard_need is not None and tr.exact_wave and \
            not os.environ.get('SHADER_SR_NO_UNIFORM'):
        served, served_votes = uniform_shadows(tr, insts, st, per_inst_orig)
        tr.notes.append('uniform values: %d of %d readfirstlane and %d votes of vcc branches served by the thread\'s '
                        'own copy (no exchange); %d shadow variables' % (
                            served, len(tr.readfirst_offs), served_votes, len(tr.uniform_decls)))
    notes_before = len(tr.notes)
    # exact wave mode: the branches a thread takes by its own lane (lane_local_regions), found on the first emission
    exact_local, exact_phase, exact_base, exact_why = set(), 0, None, ''
    tr.exact_local_sets = {}
    budget_local_used = False
    for attempt in range(16):
        per_inst = [list(x) for x in per_inst_orig]
        tr.notes[notes_before:] = []
        wave, lane_branch, per_lane_loops = classify_lp(tr, st)
        ekt = exec_known_true(insts, st, lane_branch, wave)
        # readfirstlane where the wave may be partly inactive goes through the wave (a wave point); repeat until stable
        readfirst = [k for k, i in enumerate(insts) if i.off in tr.readfirst_offs and i.off not in tr.uniform_reads]
        while True:
            through_wave = [k for k in readfirst if not ekt[k] and k not in tr.ballot_index]
            if not through_wave:
                break
            tr.ballot_index.update(through_wave)
            wave, lane_branch, per_lane_loops = classify_lp(tr, st)
            ekt = exec_known_true(insts, st, lane_branch, wave)
        for k in readfirst:
            per_inst[k] = [(t.replace('readfirst(', 'own_first(' if ekt[k] else 'wave_readfirst2('), v, hh)
                           for t, v, hh in per_inst[k]]
        tr.notes.append('readfirstlane: %d with the whole wave active, %d through the wave' % (
            sum(1 for k in readfirst if ekt[k]), sum(1 for k in readfirst if not ekt[k])))
        for what in sorted(tr.counts):
            tr.notes.append('%s: %d' % (what, tr.counts[what]))
        if stage == 'cs' and tr.halves == (0,):
            tr.exact_decls = []
            tr.notes.append('%d wave reductions lowered to subgroup reductions' % reduction_idioms(
                tr, insts, st, per_inst, ekt))
        ekt_emit = ekt
        # loops that lie in a set a thread may skip or leave by its own lane: their iterations differ per thread
        local_loops = set()
        if exact_local:
            for lo_, hi_ in set(tr.exact_local_sets.values()):
                local_loops.update(h_ for h_, j_ in st.loops.items() if lo_ <= h_ and j_ <= hi_)
        budget_local_used = bool(budget) and bool(local_loops)
        if tr.exact_wave and local_loops:
            tr.notes.append('exact wave mode: %d of %d loops run per thread (their own loop budget)' % (
                len(local_loops), len(st.loops)))
        if exact_local:
            # second emission: these branches by the thread's own lane. Inside their regions the thread's own bit is
            # known (exec_known_true is per thread); both analyses hold for every thread, so either one drops a
            # guard. The decisions above (readfirstlane, reductions) keep the wave's.
            wave = wave - exact_local
            if not os.environ.get('SHADER_SR_EXACT_NO_EKT2'):
                ekt2 = exec_known_true(insts, st, lane_branch, wave)
                ekt_emit = [x or y for x, y in zip(ekt, ekt2)]
        if tr.exact_wave:
            tr.notes.append('exact wave mode: %d of %d lane-mask branches skip by the thread\'s own lane, %d are '
                            'decided for the wave%s%s' % (
                                len(exact_local), len(lane_branch), len(wave), exact_why,
                                ''.join('; %d not local: %s' % (c, r) for r, c in sorted(
                                    getattr(tr, 'exact_local_why', {}).items(), key=lambda x: -x[1]))))
        tr.notes.append('exec known to be set before %d of %d instructions' % (sum(ekt), len(ekt)))
        tr.notes.append('%d forward branches, %d loops; %d lane-dependent branches, %d of them decided for the wave; '
                        '%d per-lane loops' % (len(st.fwd), len(st.loops), len(lane_branch), len(wave),
                                               len(per_lane_loops)))

        def leaves_loop(k):
            """the forward branch at k jumps out of a loop that contains it"""
            t = st.fwd[k]
            return any(h <= k <= j and t > j for h, j in st.loops.items())

        def cond(k):
            i = insts[k]
            lane = k in lane_branch
            w = k in wave
            if i.op == 's_branch':
                return 'true'
            if i.op == 's_cbranch_scc0':
                return '!SCC'
            if i.op == 's_cbranch_scc1':
                return 'SCC'
            if i.op == 's_cbranch_execz' and w and k in st.fwd and not leaves_loop(k) and NEVER_SKIP:
                # skipping a region when no lane is active is an optimization: compiler code is valid with exec = 0
                # (the compiler leaves short regions unskipped), so the whole wave could run it with no vote. Off: the
                # skipped regions hold loops and scalar loads, and running them costs far more than the vote (game)
                return 'false'
            if i.op in ('s_cbranch_execz', 's_cbranch_execnz'):
                e = 'wave_any(EXM != 0u)' if w else '(EXM != 0u)'
                return ('!' + e) if i.op == 's_cbranch_execz' else e
            if i.op in ('s_cbranch_vccz', 's_cbranch_vccnz'):
                if k in tr.uniform_votes:
                    e = '(UM106 != 0u)'       # an exact mask over lanes that are not all inactive (uniform_shadows)
                elif not lane:
                    e = '((s106 | s107) != 0u)'
                else:
                    e = 'wave_any((s106 & LMASK) != 0u)' if w else '((s106 & LMASK) != 0u)'
                return ('!' + e) if i.op == 's_cbranch_vccz' else e
            raise ValueError(i)

        flag = lambda b: 'F%05x' % insts[b].off
        n = len(insts)
        out = []
        used_flags = set()
        loop_guards = set()
        for h, j in st.loops.items():
            used_flags.update(b for b in st.fwd if h <= b <= j)

        def is_lane(b):
            return b in lane_branch and b not in wave

        class Blk:
            def __init__(self, kind, end, lane, flag=None, header=None, else_to=None):
                self.kind, self.end, self.lane, self.flag, self.header, self.else_to = kind, end, lane, flag, header, else_to

        stack = []
        pending = {}                  # crossing branch index -> target: instructions before the target are skipped

        def put(text, extra=0):
            out.append('    ' * (1 + len(stack) + extra) + text)

        def scope_end():
            for blk in reversed(stack):
                return blk.end if blk.kind != 'loop' else blk.end + 1
            return n + 1

        def loop_blk():
            for blk in reversed(stack):
                if blk.kind == 'loop':
                    return blk
            return None

        def lane_here():
            return any(blk.lane for blk in stack)

        def open_guards(k):
            """guards of pending crossing branches that are not open in the current scope"""
            open_flags = set(blk.flag for blk in stack if blk.kind == 'guard')
            lp = loop_blk()
            for b, t in sorted(pending.items(), key=lambda x: -x[1]):
                if b in open_flags or t <= k:
                    continue
                if lp is not None and t > lp.end and not (lp.header <= b <= lp.end):
                    pass
                end = min(t, scope_end())
                if end <= k:
                    continue
                put('if (!%s) {' % flag(b))
                stack.append(Blk('guard', end, is_lane(b), flag=b))

        dirty = False
        unsynced_reads = []    # LDS reads after a write with no wave-uniform point between (inside lane-level regions)
        owned = [[] for _ in insts]   # instruction -> indices of the lines its statements and its branch are in
        for k, i in enumerate(insts):
            # close blocks ending here (if/else/guard), with if -> else conversion
            while stack and stack[-1].kind != 'loop' and stack[-1].end == k:
                blk = stack.pop()
                if blk.kind == 'if' and blk.else_to is not None:
                    put('} else {')
                    stack.append(Blk('else', blk.else_to, blk.lane))
                else:
                    put('}')
            for b in [b for b, t in pending.items() if t <= k]:
                del pending[b]
            open_guards(k)
            # loop headers (outermost first)
            for h, j in sorted(((h, j) for h, j in st.loops.items() if h == k), key=lambda x: -x[1]):
                per_lane = h in per_lane_loops
                put('LG_%x = 0u;' % insts[h].off)
                loop_guards.add(insts[h].off)
                put('for (;;) {  // loop %05x..%05x%s' % (insts[h].off, insts[j].off, ' (per lane)' if per_lane else ''))
                stack.append(Blk('loop', j, per_lane, header=h))
                inner = [b for b in st.fwd if h <= b <= j]
                if inner:
                    put(' '.join('%s = false;' % flag(b) for b in inner))
                if any(insts[x].off in tr.lds_writes for x in range(h, j + 1)) and not lane_here():
                    put('wave_sync();  // LDS written in this loop')
            if i.off in tr.lds_reads and dirty and not lane_here():
                put('wave_sync();  // LDS written before')
                dirty = False
            elif i.off in tr.lds_reads and dirty:
                unsynced_reads.append(i.off)
            if i.off in tr.lds_writes:
                dirty = True
            for text, valu, half in per_inst[k]:
                if ekt_emit[k]:
                    text = text.replace('if (EX) ', '').replace('EX && ', '')
                    guard = None
                else:
                    guard = 'EXB%d' % half if half is not None else None
                if half is not None:
                    text = re.sub(r'\bEX\b', 'EXB%d' % half, text)
                    text = re.sub(r'\bLANE\b', 'LANE%d' % half, text)
                free = False
                if guard and valu and k not in guard_need and guard_pure_alu(i) and not text.startswith(('if (EXB', '{')):
                    guard = None            # no lane that is inactive here reads the old value (exec_guards_needed)
                    free = merge_guards
                # the open block of this lane's guard, when it is the last line written (nothing between: exec is the
                # same, only register writes are added to a block)
                block = '    ' * (1 + len(stack)) + 'if (EXB%d) { ' % half if half is not None else None
                opened = block is not None and bool(out) and out[-1].startswith(block) and out[-1].endswith(' }')
                if guard and valu and not text.startswith(('if (EXB', '{')):
                    if opened:
                        out[-1] = out[-1][:-2] + ' ' + text + ' }'
                    else:
                        put('if (%s) { %s }' % (guard, text))
                elif free and opened:
                    # a write that needs no guard, behind guarded statements of the same lane: inside their block (an
                    # inactive lane's write is dead either way), so a run of writes stays one block
                    out[-1] = out[-1][:-2] + ' ' + text + ' }'
                elif merge_guards and opened and guard and one_block(text, 'if (%s) { ' % guard):
                    # a statement that carries its own guard (memory access): its body joins the open block, in
                    # braces of its own (it declares locals)
                    out[-1] = out[-1][:-2] + ' { ' + text[len('if (%s) { ' % guard):-2] + ' } }'
                else:
                    put(text)
                if not owned[k] or owned[k][-1] != len(out) - 1:
                    owned[k].append(len(out) - 1)
            first_own = len(out)
            if i.op == 's_barrier':
                put('barrier();')
                # SHADER_SR_STOP_AT=<hex pc>: end the program at this barrier (debugging: the memory state there)
                if os.environ.get('SHADER_SR_STOP_AT') and int(os.environ['SHADER_SR_STOP_AT'], 16) == i.off:
                    put('memoryBarrierBuffer(); return;')
            if k in st.fwd:
                t = st.fwd[k]
                c = cond(k)
                tgt = insts[t].off if t < n else 0
                top = stack[-1] if stack else None
                lp = loop_blk()
                if t == k + 1:
                    pass
                elif i.op == 's_branch' and top is not None and top.kind == 'if' and top.end == k + 1 and \
                        top.else_to is None and t <= (stack[-2].end if len(stack) > 1 and stack[-2].kind != 'loop'
                                                      else (stack[-2].end + 1 if len(stack) > 1 else n + 1)):
                    top.else_to = t                                   # then-part ends: "} else {" up to t
                elif t <= scope_end():
                    if c == 'true':
                        put('if (false) {  // -> %05x' % tgt)
                        stack.append(Blk('if', t, False))
                    else:
                        put('if (!(%s)) {  // -> %05x' % (c, tgt))
                        stack.append(Blk('if', t, is_lane(k)))
                elif lp is not None and t == lp.end + 1 and not any(blk.kind != 'loop' and blk.end > lp.end for blk in
                                                                   stack):
                    put('if (%s) break;  // -> %05x' % (c, tgt))
                else:
                    put('%s = %s;  // -> %05x (crossing)' % (flag(k), c, tgt))
                    used_flags.add(k)
                    pending[k] = t
                    if lp is not None and t > lp.end:
                        put('if (%s) break;' % flag(k))
                    else:
                        end = min(t, scope_end())
                        put('if (!%s) {' % flag(k))
                        stack.append(Blk('guard', end, is_lane(k), flag=k))
            elif k in st.latches:
                put('if ((%s) && ++LG_%x < LOOP_LIMIT%s) continue;  // -> %05x' % (
                    cond(k), insts[st.latches[k]].off,
                    budget.replace('BUDGET_', 'BUDGETL_') if st.latches[k] in local_loops else budget,
                    insts[st.latches[k]].off))
            elif i.op == 's_endpgm':
                put('return;')
            owned[k].extend(range(first_own, len(out)))
            # loop ends (close inner guards first)
            while stack and any(blk.kind == 'loop' and blk.end == k for blk in stack):
                blk = stack.pop()
                if blk.kind != 'loop':
                    put('}')
                    continue
                put('break;', 1)
                put('}')
                outer = loop_blk()
                for b, t in pending.items():
                    if blk.header <= b <= blk.end and outer is not None and t > outer.end:
                        put('if (%s) break;' % flag(b))
        while stack:
            stack.pop()
            put('}')
        if unsynced_reads:
            tr.notes.append('%d LDS reads follow LDS writes inside lane-level regions (no wave sync there): %s' % (
                len(unsynced_reads), ' '.join('%05x' % o for o in unsynced_reads[:12])))
        if tr.exact_wave and not os.environ.get('SHADER_SR_EXACT_NO_LOCAL'):
            emitted = [[out[x].split('//')[0].strip() for x in o] for o in owned]
            if exact_phase == 0 and not unsynced_reads:
                # this emission, every lane mask branch decided for the wave, is the program the analysis reads
                exact_phase, exact_base = 1, emitted
                exact_local = lane_local_regions(tr, insts, st, [[out[x] for x in o] for o in owned], lane_branch)
                if exact_local:
                    continue
            elif exact_phase == 1 and exact_local:
                inside = set(exact_local)
                for lo_, hi_ in set(tr.exact_local_sets.values()):
                    inside.update(range(lo_, hi_ + 1))
                same = all(k in inside or emitted[k] == exact_base[k] for k in range(len(insts)))
                if unsynced_reads or not same:
                    # not the analysed program outside the regions (or an LDS read lost its sync): all for the wave
                    exact_why = ' (the lane-local emission was dropped: %s)' % (
                        'LDS reads without a sync' if unsynced_reads else 'statements outside the regions changed')
                    exact_local, exact_phase = set(), 2
                    tr.exact_local_why = {}
                    tr.exact_local_sets = {}
                    continue
        if not unsynced_reads or attempt == 15:
            break
        index_of = {i.off: k for k, i in enumerate(insts)}
        tr.ballot_index.update(index_of[o] for o in unsynced_reads)
    tr.sim = dict(insts=insts, st=st, per_inst=per_inst, per_inst_orig=per_inst_orig, exact_local=set(exact_local),
                  wave=set(wave), lane_branch=set(lane_branch), ekt_emit=list(ekt_emit), guard_need=set(guard_need),
                  local_sets=dict(getattr(tr, 'exact_local_sets', {})))
    nvgpr = max(tr.max_v, 1)
    if tr.exact_wave and not os.environ.get('SHADER_SR_EXACT_NO_REUSE'):
        out = exact_wave_postpass(out)
    body = '\n'.join(out)
    flags_decl = '\n'.join('    bool %s = false;' % flag(b) for b in sorted(used_flags))
    # loop watchdog (every back edge counts; a loop that would hang the GPU ends after LOOP_LIMIT iterations)
    flags_decl += ''.join('\n    uint LG_%x = 0u;' % off for off in sorted(loop_guards))
    flags_decl += ''.join('\n' + d for d in sorted(set(tr.exact_decls)))
    flags_decl += ''.join('\n' + d for d in getattr(tr, 'uniform_decls', []))
    if budget and loop_guards:
        # SHADER_SR_LOOP_BUDGET=<n>: all loops of one invocation together take at most n back edges (nested loops
        # multiply their own limits; a full-screen dispatch needs a bound per thread that is small in total)
        flags_decl += '\n    uint BUDGET_ = %du;' % int(os.environ['SHADER_SR_LOOP_BUDGET'])
        if budget_local_used:
            flags_decl += '\n    uint BUDGETL_ = %du;' % int(os.environ['SHADER_SR_LOOP_BUDGET'])
    if stage != 'cs':
        return graphics_shader(tr, stage, gfx_if, flags_decl, body, nvgpr, user_sgprs), tr
    # the emulator-interface mode: the format conversion and the 16- / 8-bit views only where the program uses them
    kyty_formats = kyty is not None and any(x in body for x in (
        'buf_load_format', 'buf_store_format', 'buf_store16', 'buf_store8', 'buf_load16', 'buf_load8'))
    lines = [prelude.prelude(threads, tr.lds_dwords, nvgpr, probes, kyty=kyty, lanes=lanes, kyty_formats=kyty_formats,
                             exact=getattr(tr, 'exact_wave', False), kyty_dma=getattr(tr, 'kyty_dma_used', False))]
    if 'nmin_f16(' in body or 'nmax_f16(' in body:
        lines.append(F16_MINMAX)
    for name in sorted(getattr(tr, 'fmt_functions', {})):
        lines.append(tr.fmt_functions[name])
    if tr.images is not None:
        lines.append(tr.images.declarations())
        if tr.images.kyty_compute:
            for off in sorted(tr.images.heap_loads):
                lines.append('uint TKEY_%x = 0u;   // the offset of a heap image\'s T# in its table (load at %05x)' % (
                    off, off))
    for decl in getattr(tr, 'tables_decl', {}).values():
        lines.append(decl)
    if kyty is not None:
        # initial SGPRs: the user data registers the module gets as values (shader data dwords in the record's
        # order; the pointers of the load chains are not among them: the loads are flattened), then the enabled
        # workgroup ids
        lines.append('uint initial_sgpr(uint n) {')
        for position, register in enumerate(kyty.user_registers):
            lines.append('    if (n == %du) return %s;' % (register, kyty.data_expr(position)))
        # a V# the program has inline in its user registers: the handle of that buffer
        for register, (b, w) in sorted(kyty.user_descriptor_words().items()):
            if register not in kyty.user_registers:
                lines.append('    if (n == %du) return %s;' % (register, kyty.handle_word(b, w)))
        k = user_sgprs
        for axis, enabled in zip('xyz', tgid):
            if enabled:
                lines.append('    if (n == %du) return gl_WorkGroupID.%s;' % (k, axis))
                k += 1
        lines.append('    return 0u;')
        lines.append('}')
    else:
        lines.append(COMPUTE_INITIAL_SGPR)
    lines.append(compute_body(tr, threads, shape, tidig, flags_decl, body))
    if kyty is not None:
        lines.append('void main() {')
        lines.append('    body();')
        lines.append('}')
    else:
        lines.append(COMPUTE_MAIN)
    return '\n'.join(lines) + '\n', tr


COMPUTE_INITIAL_SGPR = '''uint initial_sgpr(uint n) {
    uvec3 id = gl_WorkGroupID;
    if (pc.user_table != 0ul) {
        // batched guest dispatches: user data and workgroup id of this workgroup's dispatch
        uint base = WgMap(pc.wg_map).v[gl_WorkGroupID.x] * 24u;
        UserTable t = UserTable(pc.user_table);
        if (n < pc.user_count) return t.v[base + n];
        uint lin = gl_WorkGroupID.x - t.v[base + 16u], gx = max(t.v[base + 17u], 1u), gy = max(t.v[base + 18u], 1u);
        id = uvec3(lin % gx, (lin / gx) % gy, lin / (gx * gy));
    } else if (n < pc.user_count) {
        return pc.user[n];
    }
    uint k = pc.user_count;
    if ((pc.tgid_mask & 1u) != 0u) { if (n == k) return id.x; k++; }
    if ((pc.tgid_mask & 2u) != 0u) { if (n == k) return id.y; k++; }
    if ((pc.tgid_mask & 4u) != 0u) { if (n == k) return id.z; k++; }
    return 0u;
}'''

COMPUTE_MAIN = '''void main() {
    if (pc.pages == 0ul) return;   // a check that could not save the outputs: run nothing
    FAULT_PAGE = NUM_PAGES;
    PROBE_N = 0u;
    SCALARS = pc.scalars;
    if (pc.user_table != 0ul) {
        uint base_ = WgMap(pc.wg_map).v[gl_WorkGroupID.x] * 24u;
        SCALARS = packUint2x32(uvec2(UserTable(pc.user_table).v[base_ + 20u], UserTable(pc.user_table).v[base_ + 21u]));
    }
    body();
    record_faults();
}'''


def compute_body(tr, threads, shape, tidig, flags_decl, body):
    """void body() of a compute translation: the registers as the hardware sets them, then the program"""
    lines = []
    one_lane = tr.halves == (0,)
    lines.append('void body() {')
    exact = getattr(tr, 'exact_wave', False)
    if exact:
        # the thread's place from the subgroup numbers (a wave = subgroups 2w and 2w + 1)
        lines.append('    TID = gl_SubgroupID * 32u + gl_SubgroupInvocationID; HALF = gl_SubgroupID & 1u; '
                     'WAVEX = gl_SubgroupID >> 1u; XPH = 0u;')
        lines.append('    LANE0 = TID & 63u; LANE1 = LANE0;')
    else:
        lines.append('    LANE0 = gl_SubgroupInvocationID; LANE1 = LANE0 + 32u;')
    for n in sorted(tr.used_s):
        lines.append('    uint s%d = %s;' % (n, 'initial_sgpr(%du)' % n if n < 32 else '0u'))
    # the thread id VGPRs as the hardware sets them (COMPUTE_PGM_RSRC2.TIDIG_COMP_CNT): v0 = x, v1 = y (1+), v2 = z (2+)
    # of the lane's position in the workgroup; lanes are numbered x fastest (wave * 64 + lane)
    tx, ty, tz = shape if shape else (threads, 1, 1)

    def tid(n, h):
        flat = ('TID' if exact else 'gl_LocalInvocationIndex') if one_lane else 'gl_SubgroupID * 64u + LANE%d' % h
        if ty == 1 and tz == 1:
            return flat if n == 0 else None
        if n == 0:
            return '(%s) %% %du' % (flat, tx)
        if n == 1 and tidig >= 1:
            return '((%s) / %du) %% %du' % (flat, tx, ty)
        if n == 2 and tidig >= 2:
            return '(%s) / %du' % (flat, tx * ty)
        return None
    for n in sorted(tr.used_v):
        for h in tr.halves:
            lines.append('    uint v%d_%d = %s;' % (n, h, tid(n, h) or '0u'))
    if one_lane:
        lines.append('    EXM = LMASK; SCC = false;')
    elif threads < 64:
        # a workgroup smaller than a wave: one warp, the lanes from the workgroup size on are inactive (the
        # hardware's initial exec)
        lines.append('    EXM = (LANE0 < %du ? 1u : 0u) | (LANE1 < %du ? 2u : 0u); SCC = false;' % (threads, threads))
    else:
        lines.append('    EXM = LMASK; SCC = false;')
    lines.append(flags_decl)
    lines.append(body)
    lines.append('}')
    return '\n'.join(lines)


def embedded_fetches(insts, g):
    """Kyty's embedded vertex fetch (ShaderRecompiler.cpp DetectEmbeddedVertexFetch): the attribute table pointer is
    in s[attrib_reg + 8]; an s_load from it at byte offset R gives attribute (R + 4 k) / 16 for its dword k; the
    buffer_load_format whose V# depends on one attribute's dwords (program order, through scalar instructions and
    SCC) is that attribute's fetch, which Kyty turns into its vertex input. Returns {instruction offset: attribute}."""
    if g is None or g.fetch.get('dynamic_fetch') != '1':
        return {}
    ar = int(g.fetch.get('attrib_reg', '-1'))
    if ar < 0:
        return {}
    tbl = g.user_data_base + ar
    taint, redefined, out = {}, set(), {}
    scc = frozenset()

    def regs_taint(o):
        t = set()
        if o.kind == 'reg' and o.file == 's':
            for k in range(o.count):
                t |= taint.get(o.first + k, frozenset())
        return t
    for i in insts:
        b = i.base
        if b.startswith('s_load_dword') and i.ops and i.ops[0].kind == 'reg':
            d, base, off = i.ops
            imm = int(i.mods.get('offset', '0'), 0)
            if (base.kind == 'reg' and base.first == tbl and tbl not in redefined and tbl + 1 not in redefined and
                    off.kind in ('const', 'null')):
                r = imm + (off.value if off.kind == 'const' else 0)
                for k in range(d.count):
                    taint[d.first + k] = frozenset([(r + 4 * k) // 16])
                    redefined.add(d.first + k)
                continue
            src = regs_taint(base) | regs_taint(off)
            for k in range(d.count):
                taint[d.first + k] = frozenset(src)
                redefined.add(d.first + k)
            continue
        if b.startswith('buffer_load_format_'):
            vs, soff = i.ops[2], i.ops[3]
            src = regs_taint(vs) | regs_taint(soff)
            if len(src) == 1:
                out[i.off] = next(iter(src))
            continue
        if b.startswith('s_'):
            src = set(scc) if b.startswith(('s_cselect', 's_addc', 's_subb', 's_cbranch_scc')) else set()
            for o in i.ops[1:]:
                src |= regs_taint(o)
            if b.startswith(('s_cmp', 's_bitcmp')):
                scc = frozenset(src | regs_taint(i.ops[0]) if i.ops else src)
                continue
            for r in all_sgpr_defs(i):
                n = int(r[1:])
                taint[n] = frozenset(src)
                redefined.add(n)
            continue
        for r in all_sgpr_defs(i):
            n = int(r[1:])
            taint[n] = frozenset()
            redefined.add(n)
    return out


# half-float min / max (the emulator's EmitFPMin16 / EmitFPMax16): NMin / NMax. GLSL has neither: the build
# (nocontract.py) turns the FMin / FMax of THESE functions into them, before the optimiser inlines them
F16_MINMAX = ('float16_t nmin_f16(float16_t a, float16_t b) { return min(a, b); }\n'
              'float16_t nmax_f16(float16_t a, float16_t b) { return max(a, b); }\n'
              '// the packed forms (pkvec1): one vector instruction; then the emulator\'s QuietPackedSnan\n'
              'f16vec2 nmin_f16(f16vec2 a, f16vec2 b) { return min(a, b); }\n'
              'f16vec2 nmax_f16(f16vec2 a, f16vec2 b) { return max(a, b); }\n'
              'uint pk_quiet_lane(uint l, uint r, uint normal) {\n'
              '    bool ls = (l & 0x7e00u) == 0x7c00u && (l & 0x01ffu) != 0u, rs = (r & 0x7e00u) == 0x7c00u && (r & 0x01ffu) != 0u;\n'
              '    return ls ? (l | 0x0200u) : (rs ? (r | 0x0200u) : normal);\n'
              '}\n'
              'uint pk_quiet_snan(uint a, uint b, uint result) {\n'
              '    return pk_quiet_lane(a & 0xffffu, b & 0xffffu, result & 0xffffu) |\n'
              '           (pk_quiet_lane(a >> 16, b >> 16, result >> 16) << 16);\n'
              '}')


def graphics_shader(tr, stage, g, flags_decl, body, nvgpr, user_end):
    """the GLSL of a graphics stage: Kyty's interface of the module (outputs, builtins), the initial registers as Kyty
    sets them (frontend/translate/Translate.cpp, the stage's entry), the body, and the exports"""
    lines = [prelude.prelude(64, 1, nvgpr, False, stage)]
    if 'nmin_f16(' in body or 'nmax_f16(' in body:
        lines.append(F16_MINMAX)
    if tr.images is not None:
        lines.append(tr.images.declarations())
        for off in sorted(tr.images.heap_loads):
            lines.append('uint64_t TADDR_%x = 0ul;   // the guest address of a heap image\'s T# (s_load at %05x)' % (off, off))
    for decl in getattr(tr, 'tables_decl', {}).values():
        lines.append(decl)
    base = g.user_data_base
    if stage == 'vs':
        clip = 'ClipDistance' in g.builtins_out
        lines.append('out gl_PerVertex { vec4 gl_Position;%s };' % (' float gl_ClipDistance[1];' if clip else ''))
        for n, loc in sorted(tr.param_outputs):
            lines.append('layout(location = %d) out vec4 P%d;' % (loc, n))
        for a, (loc, info) in sorted(tr.vs_inputs.items()):
            t = {'float': 'vec', 'uint': 'uvec', 'int': 'ivec'}[info['type']]
            lines.append('layout(location = %d) in %s ATTR%d;' % (
                loc, t + str(info['n']) if info['n'] > 1 else {'vec': 'float', 'uvec': 'uint', 'ivec': 'int'}[t], a))
        # Kyty: a vertex at the origin (all four components 0, the guest's culled vertex) is clipped
        lines.append('void exp_pos0(uvec4 v) {\n    vec4 p = uintBitsToFloat(v);\n    gl_Position = p;%s\n}' % (
            '\n    gl_ClipDistance[0] = all(equal(p, vec4(0.0))) ? -1.0 : 0.0;' if clip else ''))
        user_count, user_inline, user_off = 'pc.geometry_user_count', 'pc.geometry_user', 0
    elif stage == 'ps':
        quals = {'Flat': 'flat', 'NoPerspective': 'noperspective', 'Centroid': 'centroid', 'Sample': 'sample'}
        scalar = {'vec': 'float', 'uvec': 'uint', 'ivec': 'int'}
        for sloc, info in sorted(tr.ps_inputs.items()):
            q = ' '.join(quals[d] for d in sorted(info['decorations']) if d in quals)
            t = {'float': 'vec', 'uint': 'uvec', 'int': 'ivec'}[info['type']]
            if info['array'] is not None:
                lines.append('layout(location = %d) pervertexEXT in %s IN%d[%d];' % (
                    sloc, t + str(info['n']) if info['n'] > 1 else scalar[t], sloc, info['array']))
                continue
            lines.append('layout(location = %d) %sin %s IN%d;' % (sloc, q + ' ' if q else '',
                                                                  t + str(info['n']) if info['n'] > 1 else scalar[t],
                                                                  sloc))
        for n, info in sorted(tr.ps_outputs.items()):
            t = {'float': 'vec', 'uint': 'uvec', 'int': 'ivec'}[info['type']]
            lines.append('layout(location = %d) out %s OUT%d;' % (n, t + str(info['n']) if info['n'] > 1 else
                                                                  scalar[t], n))
        lines.append('bool PS_VALID = true;    // the pixel valid mask (exp ... vm): the lane is killed when false')
        lines.append('uint quad_any(uint b) {\n'
                     '    return (b | subgroupQuadSwapHorizontal(b) | subgroupQuadSwapVertical(b) | '
                     'subgroupQuadSwapDiagonal(b)) & LMASK;\n}')
        user_count, user_inline, user_off = 'pc.pixel_user_count', 'pc.pixel_user', 32
    else:
        raise ValueError('stage %s' % stage)
    # system SGPRs (NGG vertex shader: s2 = wave size << 12, s3 = merged wave info: every lane of the wave a vertex
    # and a primitive (the guest computes its export masks from it), first wave of the group)
    indirect_v, indirect_i = g.indirect_offsets if g.indirect_draw else (255, 255)
    special = ''.join('\n        if (k == %du) return uint(%s);' % (slot, b) for slot, b in
                      ((indirect_v, 'gl_BaseVertex'), (indirect_i, 'gl_BaseInstance')) if slot != 255)
    lines.append('uint initial_sgpr(uint n) {\n'
                 '    if (n >= %du && n - %du < %s) {\n'
                 '        uint k = n - %du;%s\n'
                 '        return k < %du ? %s[k] : UserTable(pc.user_slot).v[%du + k];\n'
                 '    }\n'
                 '%s'
                 '    return 0u;\n'
                 '}' % (base, base, user_count, base, special, 10 if stage == 'vs' else 8, user_inline, user_off,
                        '    if (n == 2u) return 64u << 12;\n    if (n == 3u) return 64u | (1u << 28);\n'
                        if stage == 'vs' else ''))
    lines.append('void body() {')
    lines.append('    LANE0 = gl_SubgroupInvocationID; LANE1 = LANE0 + 32u;')
    for n in sorted(tr.used_s):
        lines.append('    uint s%d = %s;' % (n, 'initial_sgpr(%du)' % n if n < max(user_end, 16) else '0u'))
    vinit = {}
    if stage == 'vs':
        vinit[5] = 'uint(gl_VertexIndex - gl_BaseVertex)' if g.indirect_draw else 'uint(gl_VertexIndex)'
        vinit[8] = 'uint(gl_InstanceIndex - gl_BaseInstance)' if g.indirect_draw else 'uint(gl_InstanceIndex)'
    exm = 'LMASK'
    if stage == 'ps':
        # Translate.cpp: the barycentric pairs (only read by v_interp here, which reads the inputs instead), then from
        # system_input_base: FragCoord x, y, z, 1 / FragCoord.w (the components the program enabled), front face,
        # ancillary; exec starts as the live mask (no helper lanes)
        px = g.pixel
        reg = int(px.get('system_input_base', '0'))
        for c in px.get('pos', ''):
            vinit[reg] = {'x': 'floatBitsToUint(gl_FragCoord.x)', 'y': 'floatBitsToUint(gl_FragCoord.y)',
                          'z': 'floatBitsToUint(gl_FragCoord.z)', 'w': 'floatBitsToUint(1.0 / gl_FragCoord.w)'}[c]
            reg += 1
        exm = '(gl_HelperInvocation ? 0u : 1u)'
    for n in sorted(tr.used_v):
        lines.append('    uint v%d_0 = %s;' % (n, vinit.get(n, '0u')))
        lines.append('    uint v%d_1 = 0u;' % n)
    lines.append('    EXM = %s; SCC = false;' % exm)
    lines.append(flags_decl)
    lines.append(body)
    lines.append('}')
    lines.append('void main() {')
    lines.append('    FAULT_PAGE = NUM_PAGES;')
    lines.append('    PROBE_N = 0u;')
    # the per-draw scalar snapshot (.reach) only with SHADER_SR_SNAPSHOT=1: without it the snapshot lookups are dead
    # code the compiler removes (the light-sync configuration reads every scalar load through the page table)
    snap = ('pc.geometry_scalars' if stage == 'vs' else 'pc.pixel_scalars') \
        if __import__('os').environ.get('SHADER_SR_SNAPSHOT') else '0ul'
    lines.append('    SCALARS = %s;' % snap)
    lines.append('    body();')
    lines.append('    record_faults();')
    if stage == 'ps':
        lines.append('    if (!PS_VALID) discard;')
    lines.append('}')
    return '\n'.join(lines) + '\n'


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('code')
    ap.add_argument('out')
    ap.add_argument('--threads', type=int, default=64)
    ap.add_argument('--lds-bytes', type=int, default=2048)
    ap.add_argument('--user-sgprs', type=int, default=2)
    ap.add_argument('--tgid-sgpr', type=int, default=2)
    ap.add_argument('--reach-out', help='write the scalar load chains (scalar_reach) to this file')
    ap.add_argument('--bypass-out', help="write the emulator's bypass declaration (store_vsharps: every V# the program "
                                         "reads and writes through) to this file, or remove it when the program "
                                         "reaches memory the emulator could not follow")
    ap.add_argument('--probes', action='store_true', help='compile the probes (pc.debug) in')
    ap.add_argument('--resources', help="Kyty's images and samplers of the program's specialisation (.res dump)")
    ap.add_argument('--shape', help='workgroup shape x,y,z (default: threads,1,1)')
    ap.add_argument('--tidig', type=int, default=0, help='thread id components in v0..v2 (TIDIG_COMP_CNT)')
    ap.add_argument('--stage', default='cs', help='cs, vs or ps')
    ap.add_argument('--gres', help="graphics: Kyty's module record (<STAGE>_<hash>_<id>.gres; its .spv beside it)")
    ap.add_argument('--kyty', help="compute: the emulator module's record (CS_<hash>_<id>.gres): the translation "
                                   "declares the module's own interface and replaces it one to one")
    ap.add_argument('--tgid', default='1,0,0', help='compute with --kyty: workgroup id components in SGPRs (x,y,z)')
    ap.add_argument('--lanes', type=int, default=2, help='compute: guest lanes per host thread: 2 = lane pairs (one '
                    'warp is one guest wave, exact), 1 = one lane per thread, every 32-thread subgroup a wave of its own')
    a = ap.parse_args()
    shape = tuple(int(x) for x in a.shape.split(',')) if a.shape else None
    gfx_if = None
    if a.stage != 'cs':
        import gfx
        spv = a.gres[:-5] + '.spv'
        gfx_if = gfx.load(a.gres, spv if os.path.exists(spv) else None)
    kind_coerce = set()
    for attempt in range(6):
        kyty = None
        if a.kyty:
            import kyty_if
            kyty = kyty_if.Record(a.kyty)         # a fresh record for every attempt
        try:
            glsl, tr = translate_shader(a.code, a.threads, a.lds_bytes, a.user_sgprs, a.tgid_sgpr, a.probes,
                                        a.resources, shape, a.tidig, a.stage, gfx_if, kyty,
                                        tuple(int(x) for x in a.tgid.split(',')), a.lanes, kind_coerce)
            break
        except KindRestart as restart:
            # numbers that meet a lane mask at a join: again, with those definitions in the mask form
            if attempt == 5 or restart.coerce <= kind_coerce:
                raise
            kind_coerce = set(restart.coerce)
    open(a.out, 'w').write(glsl)
    if a.reach_out:
        reach = tr.reach
        if gfx_if is not None:
            # graphics: the emulator resolves 'user' roots from the stage's user data (s[user_data_base] on)
            base = gfx_if.user_data_base
            if any(kind == 'user' and x < base for kind, x, off, extent in reach):
                reach = None          # a chain from a system SGPR: no snapshot (the page table serves the loads)
            else:
                reach = [(kind, x - base if kind == 'user' else x, off, extent) for kind, x, off, extent in reach]
        if reach is None:
            if os.path.exists(a.reach_out):
                os.remove(a.reach_out)
        else:
            with open(a.reach_out, 'w') as f:
                for kind, x, off, extent in reach:
                    f.write('%s %d %d %d\n' % (kind, x, off, extent))
    if a.bypass_out:
        insts = gcnisa.decode(a.code)
        stores = store_vsharps(insts, a.user_sgprs)
        loads = store_vsharps(insts, a.user_sgprs, loads=True)
        unknown = [off for off, chain in stores + loads if chain is None]
        if unknown or not stores:
            if os.path.exists(a.bypass_out):
                os.remove(a.bypass_out)
            tr.notes.append('bypass: no (%s)' % ('no stores' if not stores else
                                                 'memory through unknown V#s at ' + ', '.join(
                                                     '0x%x' % off for off in unknown[:4])))
        else:
            writes = sorted(set(chain for off, chain in stores))
            reads = sorted(set(chain for off, chain in loads))
            with open(a.bypass_out, 'w') as f:
                for chain in reads:
                    f.write('read %s\n' % ' '.join(str(x) for x in chain))
                for chain in writes:
                    f.write('write %s\n' % ' '.join(str(x) for x in chain))
            tr.notes.append('bypass: reads through %d V#s, %d stores through %d V#s: %s' % (
                len(reads), len(stores), len(writes),
                ', '.join('s%d%s' % (c[0], ''.join('->+0x%x' % o for o in c[1:])) for c in writes)))
    for n in tr.notes:
        print('note:', n)
    if tr.unknown:
        print('UNHANDLED:', ', '.join('%s x%d' % kv for kv in tr.unknown.most_common()))


import prelude  # noqa: E402

if __name__ == '__main__':
    main()
