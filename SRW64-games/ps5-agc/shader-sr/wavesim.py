#!/usr/bin/env python3
"""wavesim.py <record.gres> [--runs N] [--seed S] [--static] [-v]

<record.gres>: the static record of one compute module of the emulator (its .spv beside it); the guest code is
<SHADER_SR_CODE_DIR>/<hash>.code with <hash>.txt. KBUILD_SR: the translator's directory (default: this file's, in the
repository). WAVESIM_TMP: where the translator may write its output file. WAVESIM_STEPS: instructions per run (60000).

Offline check of the exact wave mode's lowering decisions (one lane per thread, a guest wave = 64 threads that
exchange at barriers). No GPU: the translated statements are run on made-up data, two ways at once.

  REFERENCE  the wave as the console runs it: one control flow, scalar registers held once, lane masks as 64-bit
             numbers, lane statements for the active lanes only, wave operations by their hardware meaning.
  THREADS    64 threads as the emitted program runs them: each with its own copy of every scalar register and its
             own bit of every lane mask; branches the translator decided "by the thread's own lane" taken per thread
             (a thread that leaves waits where the wave will come out); VGPR writes whose exec guard was dropped done
             by inactive threads too; uniform values read from the thread's shadows.

Values are uninterpreted: every statement's result is a hash of what it reads (the statement, the values), compares
are random bits of that hash. Only what the analyses rely on is real: copies, the lane mask logic, exec, selects by a
mask bit through the hash, the wave operations. So a run follows some path a real input might never take, and any
difference it shows is a hole in an analysis' claim (each claims to hold on every path).

What counts as a difference (a thread's values may differ silently as long as nothing shows):
  wave-away     a wave operation (an exchange: all 64 threads meet at a barrier) while a thread is away
  contribution  a thread brings a wrong value to an exchange (its exec bit, mask bit, lane value)
  branch        a thread's own decision at a scalar / served branch is not the wave's way
  own-bit       at a branch by the thread's own lane, its exec bit is not its lane's
  store         a memory write differs (made or not made, or its operands)
  served        a served v_readfirstlane (the thread's shadow) is not the first active lane's value
  active-away   a lane statement acts on a lane whose thread is away
  left-behind   a thread still waits at the program's end
  cond-exchange (no run needed; --static: only this) a statement with an exchange that only some threads make: the
                call stands behind an `if`, inside a `?:`, behind `&&` / `||`, or in a statement the emitter puts
                under the exec guard. Such a thread makes a barrier the others do not and its phase bit flips alone:
                every later exchange of the wave is out of step. (Found in game, not by a run: the model's threads
                meet at wave operations by construction, so this is checked on the statements' text.)

Not modelled: memory (loads are hashes of their operands; stores are only compared), LDS, the ballot reuse of the
post pass, the statements' arithmetic. Statement forms the model does not know are listed ("unsupported").
"""
import collections
import contextlib
import io
import os
import re
import struct
import sys

DEFAULT_SR = os.path.dirname(os.path.abspath(__file__))                 # the translator's directory
DEFAULT_CODE = '.'                                                      # <hash>.code / <hash>.txt of the programs
DEFAULT_TMP = '.'                                                       # a place for the translator's output file
SR = os.environ.get('KBUILD_SR') or DEFAULT_SR
sys.path.insert(0, SR)
D = os.environ.get('SHADER_SR_CODE_DIR') or DEFAULT_CODE
M32 = 0xffffffff
M64 = 0xffffffffffffffff
WATCH = int(os.environ['WAVESIM_WATCH']) if os.environ.get('WAVESIM_WATCH') else None   # an SGPR (128: SCC) to watch
EXEC = 126


def hh(*a):
    return hash(a) & M32


def kyty_has_barrier(path):
    data = open(path, 'rb').read()
    words = struct.unpack('<%dI' % (len(data) // 4), data[:len(data) // 4 * 4])
    k = 5
    while k < len(words):
        count, op = words[k] >> 16, words[k] & 0xffff
        if op == 224:
            return True
        if count == 0:
            break
        k += count
    return False


def translate(rec):
    """the dry translator on one record, as kbuild.py calls it; returns (module, Translator) or (module, None)"""
    name = os.path.basename(rec)[:-5]
    _, h, _mid = name.split('_')
    fields = {}
    for line in open(rec):
        if line.startswith('compute '):
            w = line.split()
            fields = {'threads': [int(x) for x in w[2:5]], 'wave': int(w[6]), 'lds': int(w[8]),
                      'gid': w[w.index('group_id') + 1:w.index('group_id') + 4],
                      'tids': int(w[w.index('thread_ids') + 1]), 'wreg': int(w[w.index('workgroup_register') + 1])}
            break
    code = '%s/%s.code' % (D, h)
    if not fields or not os.path.exists(code) or fields['wave'] != 64:
        return None, None, 'no code / not wave64'
    user = 2
    for l in open('%s/%s.txt' % (D, h)):
        if l.startswith('user_sgpr'):
            user = int(l.split()[1])
    mode = os.environ.get('KBUILD_WAVE', 'auto')
    if mode == 'auto':
        mode = 'exact' if kyty_has_barrier(rec[:-5] + '.spv') else 'half'
    if mode != 'exact':
        return None, None, 'half-local module (no exchange)'
    os.environ['SHADER_SR_EXACT_WAVE'] = '1'
    import gcn2glsl as g
    keep = {}
    orig = g.translate_shader

    def spy(*a, **kw):
        r = orig(*a, **kw)
        keep['tr'] = r[1]
        return r

    g.translate_shader = spy
    t = fields['threads']
    out = (os.environ.get('WAVESIM_TMP') or DEFAULT_TMP) + '/wavesim-%d.comp' % os.getpid()
    argv = sys.argv
    sys.argv = ['gcn2glsl.py', code, out, '--kyty', rec, '--lanes', '1', '--threads', str(t[0] * t[1] * t[2]),
                '--shape', '%d,%d,%d' % tuple(t), '--tidig', str(max(fields['tids'] - 1, 0)), '--lds-bytes',
                str(fields['lds'] * 4), '--user-sgprs', str(user), '--tgid-sgpr', str(fields['wreg']), '--tgid',
                ','.join(fields['gid'])]
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            try:
                g.main()
            except SystemExit:
                pass
    finally:
        sys.argv = argv
        g.translate_shader = orig
        if os.path.exists(out):
            os.unlink(out)
    text = buf.getvalue()
    if 'tr' not in keep or not hasattr(keep['tr'], 'sim'):
        return g, None, 'translator: ' + (text.strip().split('\n')[-1][:120] if text.strip() else 'no result')
    if any(l.startswith('UNHANDLED') for l in text.split('\n')):
        return g, None, 'unhandled instructions'
    return g, keep['tr'], ''


VTOK = re.compile(r'\bv(\d+)_0\b')
VASSIGN = re.compile(r'^(?:if \(EXB0\) )?v(\d+)_0 = (.*)$')
UTOK = re.compile(r'\bU(\d+)\b')
UMTOK = re.compile(r'\bUM(\d+)\b')
SHADOW = re.compile(r'^(UM?)(\d+) = (.*);$')
SERVED = re.compile(r'^s(\d+) = U(\d+);$')
CMP1 = re.compile(r'^(s\d+) = \(\1 & ~1u\) \| \(\(EXB0 && \((.*)\)\) \? 1u : 0u\); s\d+ = 0u;$')
CMP2 = re.compile(r'^bool (MK\w+) = EXB0 && \((.*)\); (s\d+) = \(\3 & ~\(1u\)\) \| \(\1 \? 1u : 0u\); s\d+ = 0u;$')
CMPX = re.compile(r'^if \(!\(EXB0 && \((.*)\)\)\) EXM &= ~1u;$')
STORE_WORDS = ('buf_store', 'atomic', 'imageStore', 'image_store', 'probe_store', 'mem_store', 'lds_store')
LOGIC = {'s_and_b64': lambda a, b: a & b, 's_or_b64': lambda a, b: a | b, 's_xor_b64': lambda a, b: a ^ b,
         's_andn2_b64': lambda a, b: a & ~b, 's_orn2_b64': lambda a, b: a | ~b, 's_nand_b64': lambda a, b: ~(a & b),
         's_nor_b64': lambda a, b: ~(a | b), 's_xnor_b64': lambda a, b: ~(a ^ b)}
SAVEEXEC = {'s_and_saveexec_b64': lambda s, x: s & x, 's_or_saveexec_b64': lambda s, x: s | x,
            's_xor_saveexec_b64': lambda s, x: s ^ x, 's_andn1_saveexec_b64': lambda s, x: ~s & x,
            's_andn2_saveexec_b64': lambda s, x: s & ~x, 's_orn1_saveexec_b64': lambda s, x: ~s | x,
            's_orn2_saveexec_b64': lambda s, x: s | ~x, 's_nand_saveexec_b64': lambda s, x: ~(s & x),
            's_nor_saveexec_b64': lambda s, x: ~(s | x), 's_xnor_saveexec_b64': lambda s, x: ~(s ^ x)}


BARRIER_CALL = re.compile(r'\b(wave_\w+|barrier)\(')


def conditional_exchange(text):
    """an exchange (a call with a barrier) that only some threads reach: behind an `if (...)` whose parentheses are
    closed, inside a branch of a `?:`, or in the right operand of `&&` / `||` (evaluated lazily) in the same
    statement. A `?:` or `&&` ends where the parentheses around it close. The condition of an `if` itself is reached
    by all."""
    for piece in text.split(';'):
        for m in BARRIER_CALL.finditer(piece):
            before = piece[:m.start()]
            for im in re.finditer(r'\bif \(', before):
                depth, j = 1, im.end()
                while j < len(before) and depth:
                    depth += before[j] == '('
                    depth -= before[j] == ')'
                    j += 1
                if depth == 0:
                    return True
            depth, open_at, k = 0, [], 0
            while k < len(before):
                ch = before[k]
                if ch in '([':
                    depth += 1
                elif ch in ')]':
                    depth -= 1
                    while open_at and open_at[-1] > depth:
                        open_at.pop()
                elif ch == '?':
                    open_at.append(depth)
                elif before[k:k + 2] in ('&&', '||'):
                    open_at.append(depth)
                    k += 1
                k += 1
            if open_at:
                return True
    return False


class Model:
    def __init__(self, g, tr):
        self.g, self.tr = g, tr
        sim = tr.sim
        self.insts, self.st = sim['insts'], sim['st']
        self.local, self.wave, self.lane_branch = sim['exact_local'], sim['wave'], sim['lane_branch']
        self.votes = set(getattr(tr, 'uniform_votes', ()))
        self.unsupported = collections.Counter()
        self.unsupported_text = {}
        # statements with an exchange only some threads make (the threads fall out of step): found without a run
        self.static = []
        for k, entries in enumerate(sim['per_inst']):
            for t, valu, _half in entries:
                guarded = bool(valu) and not sim['ekt_emit'][k] and not t.startswith('{')
                if conditional_exchange(t) or (guarded and BARRIER_CALL.search(t)):
                    self.static.append((self.insts[k].off, t[:150]))
        self.prog = [self.statements(k, sim) for k in range(len(self.insts))]

    # ------------------------------------------------------------------ the statements of one instruction
    def op64(self, o):
        if o.kind == 'const':
            return ('c', (o.value & M32) | ((M32 << 32) if o.text.startswith('-') else 0))
        if o.kind == 'reg' and o.file == 's' and o.count == 2:
            return ('p', o.first)
        return None

    def reads(self, text):
        """(VGPRs read, scalars read whole, mask pairs whose own bit is read, exec bit read, SCC read) of a text"""
        u, _d, _k = self.g.text_effects(text)
        full = sorted(int(x[1:-2]) for x in u if x.endswith('.h'))
        mbit = sorted(int(x[1:-2]) for x in u if x.endswith('.0') and x[:-2] + '.h' not in u)
        return sorted(set(int(x) for x in VTOK.findall(text))), full, mbit, 'EXM' in u, 'SCC' in u

    def statements(self, k, sim):
        g, i = self.g, self.insts[k]
        b, ops = i.base, i.ops or []
        entries = sim['per_inst'][k]
        ekt = sim['ekt_emit'][k]
        out = []
        if not entries:
            return out
        # (LDS reads and writes are lane statements with a sync, not cross-lane operations)
        xlane = b in g.CROSS_LANE or i.encoding == 'dpp' or 'dpp' in i.op or b.startswith(('v_permlane',))
        if xlane and not b.startswith(('v_readlane', 'v_writelane')):
            return [('xlane', g.guard_vdefs(i), g.guard_vuses(i), [int(r[1:]) for r in g.all_sgpr_defs(i)])]
        texts = [(re.sub(r'\((s\d+|EXM|\(s\d+ & LMASK\)) & 2u\) != 0u', 'false', re.sub(r'\bEX\b', 'EXB0', t)), valu)
                 for t, valu, _half in entries]
        own = [(t, v) for t, v in texts if not SHADOW.match(t)]
        joined = ' '.join(t for t, _ in own)
        wavey = any(w in joined for w in g.X_WAVE_WORDS)
        dst = ops[0] if ops else None
        handled = False
        # the lane mask forms
        if len(own) == 1:
            t = own[0][0]
            m = g.Z_SAVEEXEC.match(t)
            if m and b in SAVEEXEC:
                out.append(('saveexec', b, dst.first, self.op64(ops[1]), 'wave_any' in t))
                handled = True
            m = None if handled else g.Z_MASKOP.match(t)
            if m and (b in LOGIC or b == 's_not_b64') and len(ops) >= 2:
                a_, c_ = self.op64(ops[1]), (self.op64(ops[2]) if len(ops) > 2 else None)
                out.append(('logic', b, 'X' if m.group(2) == 'EXM' else dst.first, a_, c_, 'wave_any' in t))
                handled = True
            m = None if handled else g.Z_NOT.match(t)
            if m and b == 's_not_b64':
                out.append(('logic', b, dst.first, self.op64(ops[1]), None, 'wave_any' in t))
                handled = True
            # a lane's bit of a mask set / cleared by its number (s_bitset0_b64 / s_bitset1_b64 on a lane mask)
            m = None if handled else re.fullmatch(
                r'\{ uint i_ = s(\d+) & 63u; (EXM|s(\d+)) = \(\2 (& ~|\| )\(\(LANE0 == i_ \? 1u : 0u\) \| '
                r'\(LANE1 == i_ \? 2u : 0u\)\)\) & LMASK; \}', t)
            if m and b in ('s_bitset0_b64', 's_bitset1_b64'):
                out.append(('bitset', 'X' if m.group(2) == 'EXM' else int(m.group(3)), int(m.group(1)), m.group(4) == '| '))
                handled = True
            # whole quads of a mask in a compute program (s_wqm_b64): a ballot inside the subgroup
            m = None if handled else g.Z_MASKOP.match(t)
            if m and b == 's_wqm_b64' and 'subgroupBallot(' in t and len(ops) == 2:
                out.append(('wqm', 'X' if m.group(2) == 'EXM' else dst.first, self.op64(ops[1]), 'wave_any' in t))
                handled = True
            if not handled and b == 's_bfm_b64' and len(ops) == 3 and dst.first == EXEC and ops[1].kind == 'const' and \
                    ops[2].kind == 'const' and 'lane_bits2(uint(m_), uint(m_ >> 32))' in t:
                out.append(('copy64', 'X', ('c', (((1 << (ops[1].value & 63)) - 1) << (ops[2].value & 63)) & M64)))
                handled = True
            if not handled and b == 's_mov_b64' and len(ops) == 2 and ops[1].kind == 'reg' and ops[1].file == 's':
                if g.Z_MOVX.match(t) and dst.first == EXEC and re.fullmatch(r'EXM = \(s\d+ & LMASK\);', t):
                    out.append(('copy64', 'X', ('p', ops[1].first)))
                    handled = True
                elif g.Z_MOVS.match(t) and ops[1].first == EXEC:
                    out.append(('copy64', dst.first, ('p', EXEC)))
                    handled = True
                elif g.Z_COPY.match(t):
                    out.append(('copy64', dst.first, ('p', ops[1].first)))
                    handled = True
            if not handled and b == 's_mov_b64' and len(ops) == 2 and dst.first == EXEC:
                # exec from a constant, or from a pair that holds the mask as a number (the thread takes its lane's bit)
                if ops[1].kind == 'const' and t == 'EXM = LMASK;' and ops[1].text.startswith('-'):
                    out.append(('copy64', 'X', ('c', M64)))
                    handled = True
                elif ops[1].kind == 'reg' and re.fullmatch(r'EXM = lane_bits2\(s%d, s%d\);' % (ops[1].first, ops[1].first + 1), t):
                    # exec from a pair that holds the mask as a number: the thread takes its lane's bit
                    out.append(('copy64', 'X', ('p', ops[1].first)))
                    handled = True
        if not handled and b == 's_cselect_b64' and len(own) == 1:
            # a lane mask or nothing, by the scalar condition
            mm = re.fullmatch(r'(s\d+) = SCC \? (?:\((s\d+) & LMASK\)|EXM) : 0u; s\d+ = 0u;', own[0][0])
            if mm and int(mm.group(1)[1:]) == dst.first:
                out.append(('cselect', dst.first, ('p', int(mm.group(2)[1:]) if mm.group(2) else EXEC)))
                handled = True
        if not handled and b.startswith('v_cmp') and not b.startswith('v_cmpx') and wavey and dst is not None and \
                dst.kind == 'reg' and dst.file == 's' and dst.count == 2:
            # a compare that reads a lane mask as a number: the ballot(s) into temporaries, then the compare
            ball, rest = [], []
            for t, _v in own:
                mm = re.fullmatch(r'uvec2 mkn_\w+ = wave_ballot2\(\((s\d+) & 1u\) != 0u, false\);', t)
                if mm and not rest:
                    ball.append(int(mm.group(1)[1:]))
                else:
                    rest.append(t)
            mm = (CMP1.match(rest[0]) if len(rest) == 1 else CMP2.match(' '.join(rest))) if rest else None
            if mm and ball and not any(w in ' '.join(rest) for w in g.X_WAVE_WORDS):
                out.append(('cmpnum', dst.first) + self.reads(mm.group(2))[:3] + (ekt, tuple(ball)))
                handled = True
        if not handled and b.startswith('v_cmp') and dst is not None and not wavey:
            m = CMP1.match(joined) if len(own) == 1 else CMP2.match(joined)
            if b.startswith('v_cmpx'):
                m = CMPX.match(joined) if len(own) == 1 else None
                if m:
                    out.append(('cmpx',) + self.reads(m.group(1))[:3] + (ekt,))
                    handled = True
            elif m and dst.kind == 'reg' and dst.file == 's' and dst.count == 2:
                out.append(('cmp', dst.first) + self.reads(m.group(2))[:3] + (ekt,))
                handled = True
        if not handled and b.startswith('v_readfirstlane') and len(own) == 1:
            t = own[0][0]
            m = SERVED.match(t)
            if m:
                out.append(('served', int(m.group(1)), int(m.group(2)), ops[1].first))
            else:
                out.append(('readfirst', dst.first, ops[1].first, 'own' if 'own_first(' in t else 'wave'))
            handled = True
        if not handled and b.startswith('v_readlane') and dst.kind == 'reg' and dst.file == 's':
            mm = re.fullmatch(r's(\d+) = s(\d+);', own[0][0]) if len(own) == 1 else None
            if mm and int(mm.group(2)) >= 200 and ops[2].kind == 'const':
                # a spilled scalar taken back from the thread's own copy
                out.append(('reload', dst.first, int(mm.group(2)), ops[1].first, ops[2].value & 63))
            else:
                lane = ('c', ops[2].value) if ops[2].kind == 'const' else ('s', ops[2].first)
                out.append(('readlane', dst.first, ops[1].first, lane))
            handled = True
        if not handled and b.startswith('v_writelane'):
            src = ops[1]
            if ops[2].kind == 'const' and src.kind == 'reg' and src.file == 's' and src.count == 1 and 1 <= len(own) <= 3:
                # [the thread's own copy of a spilled scalar;] [the value, taken by every thread;] the lane's write
                mm = re.fullmatch(r's(\d+) = s%d;' % src.first, own[0][0])
                rest = own[1:] if mm else own
                if rest and all(re.match(r'uint wl_\w+ = |\{ uint l_ = ', t_) for t_, _v in rest):
                    out.append(('writelane', dst.first, ops[2].value & 63, src.first, int(mm.group(1)) if mm else None,
                                wavey))
                    handled = True
            if not handled:
                out.append(('xlane', g.guard_vdefs(i), g.guard_vuses(i), []))
                handled = True
        if not handled:
            for sidx, (t, valu) in enumerate(own):
                u, d, _kl = g.text_effects(t)
                targets = [int(x) for x in re.findall(r'\bv(\d+)_0 =(?!=)', t)]
                store = any(w in t for w in STORE_WORDS)
                lane = bool(valu) or bool(targets) or store or 'EXM' in u
                vr, full, mbit, _ex, scc_use = self.reads(t)
                # (a VGPR that is only assigned is not read)
                vr = sorted(set(int(x) for x in VTOK.findall(re.sub(r'\bv\d+_0 =(?!=)', ' =', t))))
                sdefs = sorted(set(int(x[1:-2]) for x in d if x[0] == 's' and x.endswith('.h')))
                mdefs = sorted(set(int(x[1:-2]) for x in d if x[0] == 's' and x.endswith('.0')) - set(sdefs))
                wave_t = any(w in t for w in g.X_WAVE_WORDS)
                if lane and not wave_t:
                    # the masks a lane statement writes: the thread's bit (the idiom); the pair's high word is zeroed
                    mdefs = sorted(set(int(x[1:]) for x in g.X_IDIOM.findall(t)))
                    plain = set(int(x) for x in re.findall(r'\bs(\d+) = (?!\(s\d+ & ~)', g.X_IDIOM.sub(' ', t)))
                    if (plain - set(q + 1 for q in mdefs)) or re.search(r'\b(SCC|EXM)\s*[-+*/%&|^]?=(?!=)', t):
                        self.unsupported['a lane statement that writes a scalar: ' + b] += 1
                    unguarded = ekt or (bool(valu) and k not in sim['guard_need'] and g.guard_pure_alu(i) and
                                        not t.startswith(('if (EXB', '{')))
                    simple = bool(targets) and all(VASSIGN.match(x.strip()) for x in t.rstrip(';').split(';'))
                    pieces = None
                    if simple and not store and not mdefs:
                        pieces = []
                        for x in t.rstrip(';').split(';'):
                            mm = VASSIGN.match(x.strip())
                            pieces.append((int(mm.group(1)),) + self.reads(mm.group(2))[:3])
                    out.append(('lane', sidx, targets, vr, full, mbit, store, mdefs, unguarded, pieces))
                elif re.fullmatch(r's(\d+) = wave_ballot2\(\(s(\d+) & 1u\) != 0u, false\)\.([xy]);', t) and \
                        int(re.match(r's(\d+)', t).group(1)) == int(re.search(r'\(s(\d+) & 1u\)', t).group(1)) + 'xy'.index(t[-2]):
                    out.append(('halfnumber', int(re.match(r's(\d+)', t).group(1)),
                                int(re.search(r'\(s(\d+) & 1u\)', t).group(1))))
                elif wave_t:
                    # an exchange in a statement: a lane mask as a number, a vote, a reduction: trusted, by its reads
                    if 'EXM' in d or mdefs:
                        self.unsupported['an exchange that writes a lane mask: %s' % b] += 1
                    out.append(('number', sidx, targets, sdefs, 'SCC' in d, vr, full, mbit, scc_use))
                else:
                    if mbit or vr or mdefs or 'EXM' in d or 'EXM' in u:
                        self.unsupported['a scalar statement with a lane read or exec: %s' % b] += 1
                        self.unsupported_text.setdefault('a scalar statement with a lane read or exec: %s' % b,
                                                         '%05x %s | %s' % (i.off, i.text[:50], t[:160]))
                    out.append(('scalar', sidx, sdefs, 'SCC' in d, full, scc_use))
        # the shadows of the instruction: in front of or behind its own statements, as the program has them
        own_out, out = out, []
        for t, _v in texts:
            m = SHADOW.match(t)
            if not m:
                continue
            kind, num, expr = m.group(1), int(m.group(2)), m.group(3)
            us, ums = sorted(set(int(x) for x in UTOK.findall(expr))), sorted(set(int(x) for x in UMTOK.findall(expr)))
            ss = sorted(set(int(x) for x in re.findall(r'\bs(\d+)\b', expr)))
            if kind == 'U':
                out.append(('shadow_v', num, us, ss, ums))
            elif expr == '1u':
                out.append(('shadow_m', num, 'one'))
            elif re.fullmatch(r'UM\d+', expr):
                out.append(('shadow_m', num, 'copy', ums[0]))
            elif re.fullmatch(r'(UM\d+|1u) (&|\|) (UM\d+|1u|\(UM\d+ \^ 1u\))', expr):
                a_, op_, c_ = re.fullmatch(r'(UM\d+|1u) (&|\|) (UM\d+|1u|\(UM\d+ \^ 1u\))', expr).groups()
                out.append(('shadow_m', num, 'logic', a_, op_, c_))
            elif expr.endswith('? 1u : 0u'):
                out.append(('shadow_m', num, 'cmp', us, ss, ums))
            else:
                self.unsupported['a shadow statement: ' + t[:40]] += 1
        return out + own_out if texts and SHADOW.match(texts[0][0]) else own_out + out


class Violation(Exception):
    pass


class Run:
    def __init__(self, model, seed, pbit, limit):
        self.m, self.seed, self.pbit, self.limit = model, seed, pbit, limit
        self.found = []

    def flag(self, kind, k, thread, detail=''):
        i = self.m.insts[k]
        self.found.append((kind, i.off, thread, detail))
        raise Violation()

    def bit(self, *a):
        return 1 if ((hash((self.seed,) + a) >> 7) % 1000) < self.pbit else 0

    def go(self):
        try:
            return self.walk()
        except Violation:
            return 'violation'

    def walk(self):
        m, seed = self.m, self.seed
        insts, st = m.insts, m.st
        n = len(insts)
        # reference state
        hs = [hh(seed, 's', r) for r in range(512)]      # (200 and up: the threads' copies of spilled scalars)
        hs[EXEC], hs[EXEC + 1] = M32, M32
        hv = collections.defaultdict(lambda: None)
        scc = 0

        def hvreg(r):
            x = hv[r]
            if x is None:
                x = hv[r] = [hh(seed, 'v', r, lane) for lane in range(64)]
            return x

        def hpair(first):
            return hs[first] | (hs[first + 1] << 32)

        def hset(first, v):
            hs[first], hs[first + 1] = v & M32, (v >> 32) & M32

        # threads: copies of the scalars (a mask copy: only the thread's own bit means anything), own lane's VGPRs
        ts = [list(hs) for _ in range(64)]
        tv = [dict() for _ in range(64)]
        tscc = [0] * 64
        tu = [dict() for _ in range(64)]
        tw = [dict() for _ in range(64)]        # thread, VGPR -> offset of the statement that wrote the thread's copy
        hw = {}                                 # (VGPR, lane) -> offset of the statement that wrote the reference's
        sw_t = [dict() for _ in range(64)]      # thread, SGPR -> offset
        sw_h = {}
        tum = [dict() for _ in range(64)]
        parked = [None] * 64

        def tvreg(t, r):
            x = tv[t].get(r)
            if x is None:
                x = tv[t][r] = hh(seed, 'v', r, t)
            return x

        def tpair(t, first):
            return ts[t][first] | (ts[t][first + 1] << 32)

        def tset(t, first, v):
            ts[t][first], ts[t][first + 1] = v & M32, (v >> 32) & M32

        def tbit(t, first):
            return (tpair(t, first) >> t) & 1

        def val64_h(o):
            return o[1] if o[0] == 'c' else hpair(o[1])

        def val64_t(t, o):
            return o[1] if o[0] == 'c' else tpair(t, o[1])

        pc, steps = 0, 0
        while True:
            if pc >= n:
                break
            k = pc
            i = insts[k]
            steps += 1
            if steps > self.limit:
                return 'steps'
            for t in range(64):
                if parked[t] == k:
                    parked[t] = None
            here = [t for t in range(64) if parked[t] is None]
            away = [t for t in range(64) if parked[t] is not None]
            hexec = hpair(EXEC)

            def all_here(what):
                if away:
                    self.flag('wave-away', k, away[0], what)

            def exec_contribution():
                for t in here:
                    if tbit(t, EXEC) != (hexec >> t) & 1:
                        self.flag('contribution', k, t, 'exec bit')

            for stm in m.prog[k]:
                kind = stm[0]
                hexec = hpair(EXEC)
                if kind == 'saveexec' or kind == 'logic':
                    if kind == 'saveexec':
                        _, b, dfirst, src, wscc = stm
                        new = SAVEEXEC[b](val64_h(src), hexec) & M64
                        if wscc:
                            all_here('SCC of saveexec')
                        for t in here:
                            old_t = tpair(t, EXEC)
                            nt = SAVEEXEC[b](val64_t(t, src), old_t) & M64
                            tset(t, dfirst, old_t)
                            tset(t, EXEC, nt)
                            tscc[t] = (1 if new else 0) if wscc else (nt >> t) & 1
                            if wscc and (nt >> t) & 1 != (new >> t) & 1:
                                self.flag('contribution', k, t, 'mask bit to the vote')
                        hset(dfirst, hexec)
                        hset(EXEC, new)
                        scc = 1 if new else 0
                    else:
                        _, b, dfirst, a_, c_, wscc = stm
                        if b == 's_not_b64':
                            new = ~val64_h(a_) & M64
                        else:
                            new = LOGIC[b](val64_h(a_), val64_h(c_)) & M64
                        if wscc:
                            all_here('SCC of a lane mask operation')
                        for t in here:
                            if b == 's_not_b64':
                                nt = ~val64_t(t, a_) & M64
                            else:
                                nt = LOGIC[b](val64_t(t, a_), val64_t(t, c_)) & M64
                            tset(t, EXEC if dfirst == 'X' else dfirst, nt)
                            tscc[t] = (1 if new else 0) if wscc else (nt >> t) & 1
                            if wscc and (nt >> t) & 1 != (new >> t) & 1:
                                self.flag('contribution', k, t, 'mask bit to the vote')
                        hset(EXEC if dfirst == 'X' else dfirst, new)
                        scc = 1 if new else 0
                elif kind == 'bitset':
                    _, dfirst, ireg, one = stm
                    reg = EXEC if dfirst == 'X' else dfirst
                    bit_h = 1 << (hs[ireg] & 63)
                    cur_h = hpair(reg)
                    for t in here:
                        # the thread acts on its own bit, when the number names its lane
                        cur_t = tpair(t, reg)
                        if (ts[t][ireg] & 63) == t:
                            cur_t = (cur_t | (1 << t)) if one else (cur_t & ~(1 << t))
                        tset(t, reg, cur_t)
                    hset(reg, ((cur_h | bit_h) if one else (cur_h & ~bit_h)) & M64)
                elif kind == 'wqm':
                    _, dfirst, src, wscc = stm
                    reg = EXEC if dfirst == 'X' else dfirst
                    src_h = val64_h(src)
                    new = 0
                    for q in range(16):
                        if (src_h >> (4 * q)) & 0xf:
                            new |= 0xf << (4 * q)
                    # a subgroup ballot: every thread of the quad must be here, with its own bit
                    all_here('a ballot inside the subgroup (whole quads)')
                    bits = {t: (val64_t(t, src) >> t) & 1 for t in here}
                    for t in here:
                        if bits[t] != (src_h >> t) & 1:
                            self.flag('contribution', k, t, 'mask bit to a quad')
                    for t in here:
                        base = t & ~3
                        quad = any(bits.get(u, 0) for u in range(base, base + 4))
                        nt = (tpair(t, reg) & ~(1 << t)) | ((1 << t) if quad else 0)
                        tset(t, reg, nt)
                        tscc[t] = (1 if new else 0) if wscc else (nt >> t) & 1
                    hset(reg, new)
                    scc = 1 if new else 0
                elif kind == 'cselect':
                    _, dfirst, src = stm
                    for t in here:
                        tset(t, dfirst, val64_t(t, src) if tscc[t] else 0)
                    hset(dfirst, val64_h(src) if scc else 0)
                elif kind == 'copy64':
                    _, dfirst, src = stm
                    for t in here:
                        tset(t, EXEC if dfirst == 'X' else dfirst, val64_t(t, src))
                    hset(EXEC if dfirst == 'X' else dfirst, val64_h(src))
                elif kind == 'cmpnum':
                    _, dfirst, vr, full, mbit, ung, ball = stm
                    all_here('ballot for a compare')
                    exec_contribution()
                    for t in here:
                        for q in ball:
                            if tbit(t, q) != (hpair(q) >> t) & 1:
                                self.flag('contribution', k, t, 'mask bit of s%d' % q)
                    hball = tuple(hpair(q) for q in ball)
                    hfull = tuple(hs[r] for r in full)
                    mask = 0
                    for lane in range(64):
                        if (hexec >> lane) & 1:
                            mask |= self.bit(k, 'cmp', tuple(hvreg(r)[lane] for r in vr), hfull,
                                             tuple((hpair(q) >> lane) & 1 for q in mbit), hball) << lane
                    for t in here:
                        act = ung or tbit(t, EXEC)
                        bt = self.bit(k, 'cmp', tuple(tvreg(t, r) for r in vr), tuple(ts[t][r] for r in full),
                                      tuple(tbit(t, q) for q in mbit), hball) if act else 0
                        tset(t, dfirst, bt << t)
                    hset(dfirst, mask)
                elif kind in ('cmp', 'cmpx'):
                    if kind == 'cmp':
                        _, dfirst, vr, full, mbit, ung = stm
                    else:
                        _, vr, full, mbit, ung = stm
                    mask = 0
                    hfull = tuple(hs[r] for r in full)
                    for lane in range(64):
                        if (hexec >> lane) & 1:
                            mask |= self.bit(k, 'cmp', tuple(hvreg(r)[lane] for r in vr), hfull,
                                             tuple((hpair(q) >> lane) & 1 for q in mbit)) << lane
                    for t in here:
                        act = ung or tbit(t, EXEC)
                        bt = self.bit(k, 'cmp', tuple(tvreg(t, r) for r in vr), tuple(ts[t][r] for r in full),
                                      tuple(tbit(t, q) for q in mbit)) if act else 0
                        if kind == 'cmp':
                            tset(t, dfirst, bt << t)
                        elif not bt:
                            tset(t, EXEC, tpair(t, EXEC) & ~(1 << t))
                    if kind == 'cmp':
                        hset(dfirst, mask)
                    else:
                        hset(EXEC, hexec & mask)
                elif kind == 'lane':
                    _, sidx, targets, vr, full, mbit, store, mdefs, ung, pieces = stm
                    hfull = tuple(hs[r] for r in full)
                    new_h = {}
                    heff = {}
                    hmask = dict((q, 0) for q in mdefs)
                    for lane in range(64):
                        if not (hexec >> lane) & 1:
                            continue
                        if parked[lane] is not None:
                            self.flag('active-away', k, lane, 'lane statement')
                        if pieces is not None:
                            env = {}
                            for d, pvr, pfull, pmbit in pieces:
                                env[d] = hh(seed, k, d, tuple(env[r] if r in env else hvreg(r)[lane] for r in pvr),
                                            tuple(hs[r] for r in pfull), tuple((hpair(q) >> lane) & 1 for q in pmbit))
                            for d, x in env.items():
                                new_h[(d, lane)] = x
                        else:
                            ins = (tuple(hvreg(r)[lane] for r in vr), hfull, tuple((hpair(q) >> lane) & 1 for q in mbit))
                            for d in targets:
                                new_h[(d, lane)] = hh(seed, k, d, *ins)
                            if store:
                                heff[lane] = hh(seed, k, sidx, 'store', ins)
                            for q in mdefs:
                                hmask[q] |= self.bit(k, sidx, 'm', q, ins) << lane
                    for t in here:
                        act = ung or tbit(t, EXEC)
                        hact = (hexec >> t) & 1
                        if not act:
                            if store and hact:
                                self.flag('store', k, t, 'not made')
                            for q in mdefs:
                                tset(t, q, 0)
                            continue
                        if pieces is not None:
                            env = {}
                            for d, pvr, pfull, pmbit in pieces:
                                env[d] = hh(seed, k, d, tuple(env[r] if r in env else tvreg(t, r) for r in pvr),
                                            tuple(ts[t][r] for r in pfull), tuple(tbit(t, q) for q in pmbit))
                            tv[t].update(env)
                            for d in env:
                                tw[t][d] = (i.off, 'inactive' if not hact else '')
                        else:
                            ins = (tuple(tvreg(t, r) for r in vr), tuple(ts[t][r] for r in full),
                                   tuple(tbit(t, q) for q in mbit))
                            for d in targets:
                                tv[t][d] = hh(seed, k, d, *ins)
                                tw[t][d] = (i.off, 'inactive' if not hact else '')
                            if store:
                                if not hact:
                                    self.flag('store', k, t, 'made by an inactive lane')
                                if hh(seed, k, sidx, 'store', ins) != heff[t]:
                                    bad = ['v%d (thread: written at %s; wave: at %s)' % (
                                        r, '%05x %s' % tw[t].get(r, (0, 'start')), '%05x' % hw.get((r, t), 0))
                                        for r in vr if tvreg(t, r) != hvreg(r)[t]]
                                    bad += ['s%d (thread: %05x; wave: %05x)' % (r, sw_t[t].get(r, 0), sw_h.get(r, 0))
                                            for r in full if ts[t][r] != hs[r]]
                                    bad += ['bit of s%d' % q for q in mbit if tbit(t, q) != (hpair(q) >> t) & 1]
                                    self.flag('store', k, t, 'operands: ' + '; '.join(bad))
                            for q in mdefs:
                                tset(t, q, self.bit(k, sidx, 'm', q, ins) << t)
                    if store:
                        for t in away:
                            if (hexec >> t) & 1:
                                self.flag('store', k, t, 'not made (thread away)')
                    for (d, lane), x in new_h.items():
                        hvreg(d)[lane] = x
                        hw[(d, lane)] = i.off
                    for q in mdefs:
                        hset(q, hmask[q])
                elif kind == 'scalar':
                    _, sidx, sdefs, scc_def, full, scc_use = stm
                    ins = (tuple(hs[r] for r in full), scc if scc_use else 0)
                    for t in here:
                        tin = (tuple(ts[t][r] for r in full), tscc[t] if scc_use else 0)
                        for d in sdefs:
                            ts[t][d] = hh(seed, k, sidx, d, tin)
                            sw_t[t][d] = i.off
                        if scc_def:
                            tscc[t] = hh(seed, k, sidx, 'scc', tin) & 1
                    for d in sdefs:
                        sw_h[d] = i.off
                    for d in sdefs:
                        hs[d] = hh(seed, k, sidx, d, ins)
                    if scc_def:
                        scc = hh(seed, k, sidx, 'scc', ins) & 1
                elif kind == 'halfnumber':
                    _, dreg, pair = stm
                    all_here('ballot for half of a lane mask')
                    for t in here:
                        if tbit(t, pair) != (hpair(pair) >> t) & 1:
                            self.flag('contribution', k, t, 'mask bit of s%d' % pair)
                        ts[t][dreg] = hs[dreg]
                elif kind == 'number':
                    # an exchange inside a statement: the reference computes from whole masks; the threads get its results
                    _, sidx, targets, sdefs, scc_def, vr, full, mbit, scc_use = stm
                    all_here('exchange')
                    exec_contribution()
                    for t in here:
                        for q in mbit:
                            if tbit(t, q) != (hpair(q) >> t) & 1:
                                self.flag('contribution', k, t, 'mask bit of s%d' % q)
                        for r in full:
                            if ts[t][r] != hs[r]:
                                self.flag('contribution', k, t, 'scalar s%d' % r)
                        if (hexec >> t) & 1:
                            for r in vr:
                                if tvreg(t, r) != hvreg(r)[t]:
                                    self.flag('contribution', k, t, 'lane value v%d' % r)
                    ins = (tuple(hs[r] for r in full), tuple(hpair(q) for q in mbit), scc if scc_use else 0, hexec)
                    for d in sdefs:
                        hs[d] = hh(seed, k, sidx, d, ins)
                    if scc_def:
                        scc = hh(seed, k, sidx, 'scc', ins) & 1
                    for d in targets:
                        col = hvreg(d)
                        for lane in range(64):
                            if (hexec >> lane) & 1:
                                col[lane] = hh(seed, k, sidx, d, ins, tuple(hvreg(r)[lane] for r in vr))
                    for t in here:
                        for d in sdefs:
                            ts[t][d] = hs[d]
                        if scc_def:
                            tscc[t] = scc
                        for d in targets:
                            if (hexec >> t) & 1:
                                tv[t][d] = hvreg(d)[t]
                elif kind == 'readfirst' or kind == 'served':
                    if kind == 'served':
                        _, dreg, ureg, vsrc = stm
                    else:
                        _, dreg, vsrc, mode = stm
                    first = (hexec & -hexec).bit_length() - 1 if hexec else 0
                    value = hvreg(vsrc)[first]
                    if kind == 'served':
                        for t in here:
                            x = tu[t].get(ureg)
                            if x != value and hexec:
                                self.flag('served', k, t, 'U%d is not the first active lane\'s v%d' % (ureg, vsrc))
                            ts[t][dreg] = x if x is not None else hh(seed, 'undef', k, t)
                        hs[dreg] = value
                    elif mode == 'own':
                        for t in here:
                            ts[t][dreg] = tvreg(t, vsrc)
                        hs[dreg] = value
                    else:
                        all_here('readfirstlane')
                        exec_contribution()
                        if hexec and tvreg(first, vsrc) != value:
                            self.flag('contribution', k, first, 'lane value v%d' % vsrc)
                        for t in here:
                            ts[t][dreg] = value
                        hs[dreg] = value
                elif kind == 'writelane':
                    # the lane gets the scalar (exec is ignored); the thread's own copy of a spilled scalar beside it
                    _, vdst, ln, sreg_, slot, wv = stm
                    if wv:
                        all_here('ballot for a spilled lane mask')
                        for t in here:
                            if tbit(t, sreg_ & ~1) != (hpair(sreg_ & ~1) >> t) & 1:
                                self.flag('contribution', k, t, 'mask bit of s%d' % (sreg_ & ~1))
                    if slot is not None:
                        for t in here:
                            ts[t][slot] = ts[t][sreg_]
                        hs[slot] = hs[sreg_]
                    if parked[ln] is None:
                        tv[ln][vdst] = hs[sreg_] if wv else ts[ln][sreg_]
                    hvreg(vdst)[ln] = hs[sreg_]
                elif kind == 'reload':
                    _, dreg, slot, vsrc, ln = stm
                    if hs[slot] != hvreg(vsrc)[ln]:
                        self.flag('spill', k, ln, 'lane %d of v%d was written between the spill and the read' % (ln, vsrc))
                    for t in here:
                        ts[t][dreg] = ts[t][slot]
                    hs[dreg] = hs[slot]
                elif kind == 'readlane':
                    _, dreg, vsrc, lane = stm
                    all_here('readlane')
                    ln = (lane[1] if lane[0] == 'c' else hs[lane[1]]) & 63
                    if lane[0] == 's':
                        for t in here:
                            if ts[t][lane[1]] != hs[lane[1]]:
                                self.flag('contribution', k, t, 'lane index s%d' % lane[1])
                    value = hvreg(vsrc)[ln]
                    if tvreg(ln, vsrc) != value:
                        self.flag('contribution', k, ln, 'lane value v%d' % vsrc)
                    for t in here:
                        ts[t][dreg] = value
                    hs[dreg] = value
                elif kind == 'xlane':
                    _, vdefs, vuses, sdefs = stm
                    all_here('cross-lane operation')
                    for t in here:
                        for r in vuses:
                            if tvreg(t, r) != hvreg(r)[t]:
                                self.flag('contribution', k, t, 'lane value v%d' % r)
                    snap = [tuple(hvreg(r)[lane] for r in vuses) for lane in range(64)]
                    for j, d in enumerate(vdefs):
                        col = hvreg(d)
                        for lane in range(64):
                            col[lane] = hh(seed, k, 'x', j, snap[lane], snap[(lane - 1) & 63], hexec)
                        for t in here:
                            tv[t][d] = col[t]
                    for d in sdefs:
                        hs[d] = hh(seed, k, 'xs', d, tuple(snap), hexec)
                        for t in here:
                            ts[t][d] = hs[d]
                elif kind == 'shadow_v':
                    _, num, us, ss, ums = stm
                    for t in here:
                        tu[t][num] = hh(seed, k, num, tuple(tu[t].get(r, hh(seed, 'undefU', r, t)) for r in us),
                                        tuple(ts[t][r] for r in ss), tuple(tum[t].get(q, 0) for q in ums))
                elif kind == 'shadow_m':
                    num, how = stm[1], stm[2]
                    for t in here:
                        if how == 'one':
                            x = 1
                        elif how == 'copy':
                            x = tum[t].get(stm[3], 0)
                        elif how == 'cmp':
                            x = self.bit(k, 'cmp', tuple(tu[t].get(r, hh(seed, 'undefU', r, t)) for r in stm[3]),
                                         tuple(ts[t][r] for r in stm[4]), tuple(tum[t].get(q, 0) for q in stm[5]))
                        else:
                            def um(e):
                                if e == '1u':
                                    return 1
                                if e.startswith('('):
                                    return tum[t].get(int(UMTOK.search(e).group(1)), 0) ^ 1
                                return tum[t].get(int(e[2:]), 0)
                            x = (um(stm[3]) & um(stm[5])) if stm[4] == '&' else (um(stm[3]) | um(stm[5]))
                        tum[t][num] = x
            if WATCH is not None:
                for t in here:
                    if (ts[t][WATCH] != hs[WATCH]) if WATCH < 128 else (tscc[t] != scc):
                        print('    watch: thread %d differs behind %05x %s | %s' % (
                            t, i.off, i.text[:50], str(m.prog[k])[:300]))
                        self.flag('watch', k, t, '')
            # the branch
            hexec = hpair(EXEC)
            nxt = k + 1
            if i.op == 's_endpgm':
                break
            if i.target is not None:
                tgt = st.fwd[k] if k in st.fwd else st.latches[k]
                op = i.op
                if op == 's_branch':
                    take = True
                elif op in ('s_cbranch_scc0', 's_cbranch_scc1'):
                    take = (scc == 1) == (op == 's_cbranch_scc1')
                    for t in here:
                        if tscc[t] != scc:
                            self.flag('branch', k, t, 'SCC')
                elif op in ('s_cbranch_execz', 's_cbranch_execnz'):
                    take = (hexec == 0) == (op == 's_cbranch_execz')
                    if k in m.local:
                        for t in here:
                            own = tbit(t, EXEC)
                            if own != (hexec >> t) & 1:
                                self.flag('own-bit', k, t, 'exec')
                            if op == 's_cbranch_execz' and own == 0 and not take:
                                parked[t] = tgt          # leaves: waits where the wave comes out
                            elif op == 's_cbranch_execnz' and own == 0 and take:
                                parked[t] = k + 1
                    else:
                        all_here('vote on exec')
                        exec_contribution()
                else:
                    vcc = hpair(106)
                    take = (vcc == 0) == (op == 's_cbranch_vccz')
                    if k in m.votes:
                        for t in here:
                            if (tum[t].get(106, 0) != 0) != (vcc != 0):
                                self.flag('branch', k, t, 'served vote: UM106 against the wave\'s vcc')
                    elif k in m.lane_branch:
                        all_here('vote on vcc')
                        for t in here:
                            if tbit(t, 106) != (vcc >> t) & 1:
                                self.flag('contribution', k, t, 'vcc bit')
                    else:
                        for t in here:
                            if (tpair(t, 106) != 0) != (vcc != 0):
                                self.flag('branch', k, t, 'vcc as a value')
                if take:
                    nxt = tgt
            pc = nxt
        for t in range(64):
            if parked[t] is not None and parked[t] != pc:
                self.flag('left-behind', min(pc, n - 1), t, 'waits at %05x' % insts[parked[t]].off)
        return 'end'


def main():
    args = [a for a in sys.argv[1:] if not a.startswith('-')]
    runs = int(sys.argv[sys.argv.index('--runs') + 1]) if '--runs' in sys.argv else 24
    seed0 = int(sys.argv[sys.argv.index('--seed') + 1]) if '--seed' in sys.argv else 1
    if '--runs' in sys.argv:
        args.remove(sys.argv[sys.argv.index('--runs') + 1])
    if '--seed' in sys.argv:
        args.remove(sys.argv[sys.argv.index('--seed') + 1])
    if '--static' in sys.argv:
        runs = 0        # only the checks that need no run (an exchange only some threads make)
    rec = args[0]
    name = os.path.basename(rec)[:-5]
    g, tr, why = translate(rec)
    if tr is None:
        print('%s\tskip\t%s' % (name, why))
        return
    model = Model(g, tr)
    ends = collections.Counter()
    found = collections.Counter()
    first = {}
    steps_limit = int(os.environ.get('WAVESIM_STEPS', '60000'))
    for r in range(runs):
        run = Run(model, seed0 * 1000 + r, (500, 800, 950, 200, 990, 650)[r % 6], steps_limit)
        ends[run.go()] += 1
        for kind, off, thread, detail in run.found:
            key = (kind, off, detail)
            found[key] += 1
            first.setdefault(key, (seed0 * 1000 + r, thread))
    if model.static:
        found[('cond-exchange', model.static[0][0], 'an exchange only some threads make: ' + model.static[0][1][:90])] += len(model.static)
        first[('cond-exchange', model.static[0][0], 'an exchange only some threads make: ' + model.static[0][1][:90])] = (0, 0)
    status = 'FAIL' if found else ('ok' if not model.unsupported else 'ok?')
    print('%s\t%s\truns %s\tlocal branches %d, served reads %d, votes %d\t%s' % (
        name, status, ' '.join('%s:%d' % x for x in sorted(ends.items())), len(model.local),
        len(getattr(tr, 'uniform_reads', ())), len(model.votes),
        '; '.join('%s x%d' % x for x in model.unsupported.most_common(4))))
    if '-v' in sys.argv:
        for key, t in model.unsupported_text.items():
            print('    unsupported: %s' % t)
    for (kind, off, detail), c in sorted(found.items(), key=lambda x: -x[1])[:12]:
        print('    %-12s at %05x  %s  (%d runs; seed %d thread %d)  %s' % (
            kind, off, detail, c, first[(kind, off, detail)][0], first[(kind, off, detail)][1],
            next(i.text for i in model.insts if i.off == off)[:60]))


if __name__ == '__main__':
    main()
