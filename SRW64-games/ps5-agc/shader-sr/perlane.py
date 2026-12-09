#!/usr/bin/env python3
"""perlane.py <in.comp> <out.comp>: a pass on the GLSL text of an exact-wave-mode translation (before glslc), for wave
loops whose lanes do not talk to each other. Two parts, by environment:

PERLANE_LOOPS=<hex guest offsets of loop heads>  (`// loop XXXXX..` lines)
  The loop runs PER LANE: every thread runs its own copy while its own exec bit is set, without exchanges.
    uvec2 WB_n = wave_ballot2(C, false);  ->  the thread's own bit of C
    wave_any(E)                           ->  E (the thread's own value)
    BUDGET_--                             ->  BUDGETL_-- (the wave's budget stays equal in all threads)
  Every statement stays as it is; a lane runs exactly its own rounds 0 .. its exit, in order. Obligations (the pass
  checks 1 and 2; 3 and 4 are proven per loop): (1) no other cross-lane operation in the loop; (2) ballots are only
  tested for "any bit"; (3) every wave_any is over a value equal in all active lanes; (4) the scalar state the wave
  loop leaves behind that differs per lane now (round counter, VCC, SCC, temporaries) is dead at every exit (the
  translator's SGPR and SCC liveness); lane masks are in the thread's own-bit form (one lane per thread).

PERLANE_TABLE=<subset of the loops>, PERLANE_TABLE_CHUNK=<rounds, default 64>
  A SHARED TABLE of each round's lane-uniform values. Typical case: a search over a list (one list entry per round,
  addressed by the scalar round counter): every lane loads the same entry - index loads by guest address through the
  page table, then loads that depend on them - and that dependent chain is the round's cost. Before the loop the
  threads compute the round-uniform prefix P for the rounds of a chunk in parallel (thread j: rounds j, j+64, ...)
  into shared memory; one barrier; every lane walks the chunk reading the table; a lane that reaches the chunk end
  before its own end pauses before any statement of the round (state untouched) and goes on after the next fill; the
  chunk loop ends when no lane paused (wave_any: an exchange, so the table is free before the next fill).
  A loop gets a table when its round has this shape (checked):
    - the counter compare `SCC = sC < sN;` (sC the round counter, sN the round count: neither written in the round
      except sC's increment at the latch);
    - the prefix P: from `{ uint r_ = (sC * 0x00000003u); s106 = r_; }` to the first line with
      `kdma_load_format(` (inclusive): every vector register P reads is written earlier in P, so P depends only on
      sC and scalars (equal in all threads), and P has no cross-lane operation.
  The table holds the final value of every vector register P writes; the fill runs the same statements with
  sC = round, so a lane gets them bit for bit. Rounds filled that no lane reaches are reads inside the count.
  The table is kept small: chunks of 64 rounds (2.3 KiB for 9 values a round, about the shared memory the emulator's
  own module declares) instead of the whole list.

Measured (one game, two particle-emit programs, one 64-lane group each): per lane alone 6-11 % faster; per lane +
chunked table ~8x faster per dispatch, bit-exact in the in-game compare, frame -1.45 ms. Note for timing such
modules: the emulator's two-stage pipeline runs a fast (DontInline) build until the driver's full compile lands; for
large translated modules that compile took 9-12 minutes, so time them only with the full pipeline cached."""
import os
import re
import sys

src, dst = sys.argv[1], sys.argv[2]
loops = [int(x, 16) for x in os.environ.get('PERLANE_LOOPS', '').split(',') if x.strip()]
tables = {int(x, 16) for x in os.environ.get('PERLANE_TABLE', '').split(',') if x.strip()}
assert tables <= set(loops), 'perlane: a table loop must run per lane too'
CHUNK = int(os.environ.get('PERLANE_TABLE_CHUNK', '64'))
lines = open(src).read().split('\n')
assert any(l.strip() == '#define LMASK 1u' for l in lines[:40]), 'perlane: not an exact-wave-mode text, one lane per thread'

FORBIDDEN = ('wave_readfirst', 'wave_readlane', 'wave_sync', 'barrier(', 'subgroup', 'XS[', 'mbm_', 'wave_lane',
             'readlane', 'wave_ballot2_', 'wave_min', 'wave_max', 'wave_add', 'wave_or', 'wave_and')
BALLOT = re.compile(r'^(\s*)uvec2 (WB_\d+) = wave_ballot2\((.*), false\);$')
VREG = re.compile(r'\bv\d+_0\b')
VWRITE = re.compile(r'\b(v\d+_0) = (?!=)')
SWRITE = re.compile(r'\b(s\d+) = (?!=)')


def matching_paren(text, at):
    depth = 0
    for k in range(at, len(text)):
        if text[k] == '(':
            depth += 1
        elif text[k] == ')':
            depth -= 1
            if depth == 0:
                return k
    raise ValueError('unbalanced parentheses')


def loop_span(off):
    head = re.compile(r'^(\s*)for \(;;\) \{  // loop %05x\.\.([0-9a-f]+)\b' % off)
    hits = [k for k, l in enumerate(lines) if head.match(l)]
    assert len(hits) == 1, ('perlane: loop %05x' % off, len(hits))
    first = hits[0]
    indent = head.match(lines[first]).group(1)
    last = next(k for k in range(first + 1, len(lines)) if lines[k] == indent + '}')
    return first, last, indent


def closed(ptext):
    """every vector register read in ptext is written before (text order)"""
    written = set()
    for m in VREG.finditer(ptext):
        name = m.group(0)
        rest = ptext[m.end():]
        if re.match(r'\s*=(?!=)', rest):
            written.add(name)
        elif name not in written:
            return name
    return None


notes, fills, plan = [], [], []
nw = 0
# --- analyse the table loops first (on the untouched text): spans, counter, count, prefix
for off in loops:
    first, last, indent = loop_span(off)
    if off not in tables:
        continue
    cmp_at = next((k for k in range(first + 1, last) if re.match(r'^\s*SCC = (s\d+) < (s\d+);$', lines[k])), None)
    assert cmp_at is not None, 'perlane: loop %05x has no counter compare' % off
    counter, count = re.match(r'^\s*SCC = (s\d+) < (s\d+);$', lines[cmp_at]).groups()
    p0 = next((k for k in range(cmp_at, last)
               if lines[k].strip() == '{ uint r_ = (%s * 0x00000003u); s106 = r_; }' % counter), None)
    assert p0 is not None, 'perlane: loop %05x has no round prefix' % off
    p1 = next((k for k in range(p0, last) if 'kdma_load_format(' in lines[k]), None)
    assert p1 is not None, 'perlane: loop %05x has no load line' % off
    ptext = '\n'.join(lines[p0:p1 + 1])
    for word in FORBIDDEN + ('wave_ballot2', 'wave_any', 'LANE0', 'LANE1', 'EXM', 'LDS['):
        assert word not in ptext, ('perlane: loop %05x prefix has %s' % (off, word))
    open_read = closed(ptext)
    assert open_read is None, ('perlane: loop %05x prefix reads %s from outside' % (off, open_read))
    body = '\n'.join(lines[first + 1:last])
    writes_counter = [l for l in lines[first + 1:last] if re.search(r'\b%s = ' % counter, l)]
    assert len(writes_counter) == 1 and 'int(%s) + int(0x00000001u)' % counter in writes_counter[0], \
        ('perlane: loop %05x writes its counter otherwise' % off)
    assert not re.search(r'\b%s = ' % count, body), 'perlane: loop %05x writes its count' % off
    wp = []
    for m in VWRITE.finditer(ptext):
        if m.group(1) not in wp:
            wp.append(m.group(1))
    swrites = sorted(set(SWRITE.findall(ptext)))
    nw = max(nw, len(wp))
    plan.append((off, counter, count, p0, p1, wp, swrites))

# --- perlane1: own-bit ballots, own wave_any, local budget (all PERLANE_LOOPS)
for off in loops:
    first, last, indent = loop_span(off)
    text = '\n'.join(lines[first + 1:last])
    for word in FORBIDDEN:
        assert word not in text, ('perlane: loop %05x has %s' % (off, word))
    ballots = []
    for k in range(first + 1, last):
        m = BALLOT.match(lines[k])
        if 'wave_ballot2(' in lines[k]:
            assert m, ('perlane: loop %05x: a ballot of another form' % off, lines[k].strip()[:120])
            ballots.append(m.group(2))
            lines[k] = '%suvec2 %s = uvec2((%s) ? 1u : 0u, 0u);   // perlane: own bit' % (m.group(1), m.group(2),
                                                                                        m.group(3))
    for name in ballots:
        region = '\n'.join(lines[first + 1:last])
        plain = re.findall(r'\(%s\.x \| %s\.y\) != 0u' % (name, name), region)
        every = re.findall(r'\b%s\b' % name, region)
        assert len(every) == 1 + 2 * len(plain), ('perlane: loop %05x: %s is used as a number' % (off, name))
    anys = 0
    for k in range(first + 1, last):
        while 'wave_any(' in lines[k]:
            at = lines[k].index('wave_any(')
            close = matching_paren(lines[k], at + len('wave_any'))
            lines[k] = lines[k][:at] + '(' + lines[k][at + len('wave_any('):close] + ')' + lines[k][close + 1:]
            anys += 1
        lines[k] = lines[k].replace('BUDGET_--', 'BUDGETL_--')
    lines[first] = lines[first] + '   // perlane: runs per lane'
    notes.append('perlane: loop %05x per lane: %d ballots, %d wave_any (obligation: uniform operand, by hand)' % (
        off, len(ballots), anys))

# --- tables in chunks: rewrite from the last loop to the first so line numbers of earlier loops stay valid
for (off, counter, count, p0, p1, wp, swrites) in sorted(plan, key=lambda x: -x[3]):
    first, last, indent = loop_span(off)
    base, end, pause = 'PLT_BASE_%05x' % off, 'PLT_END_%05x' % off, 'PLT_PAUSE_%05x' % off
    plines = lines[p0:p1 + 1]
    pind = re.match(r'^(\s*)', plines[0]).group(1)
    scalar_only = [l for l in plines if not VWRITE.search(l)]
    reads = ' '.join('%s = PLT[%du * PLT_CHUNK + (%s - %s)];' % (w, k, counter, base) for k, w in enumerate(wp))
    new_p = ['%s// perlane: the round-uniform values from the table chunk' % pind] + scalar_only + \
            ['%sif (EXB0) { %s }' % (pind, reads)]
    lines[p0:p1 + 1] = new_p
    # the pause, first thing in the block the lane's own exec bit opens at the loop top
    first, last, indent = loop_span(off)
    top = next(k for k in range(first + 1, last) if BALLOT.match(lines[k]) or 'perlane: own bit' in lines[k])
    assert 'EXM & 1u' in lines[top], ('perlane: loop %05x: the first ballot is not the exec bit' % off)
    opener = lines[top + 1]
    assert re.match(r'^\s*if \(!\(!\(\((WB_\d+)\.x \| \1\.y\) != 0u\)\)\) \{', opener), ('perlane: loop %05x' % off)
    oind = re.match(r'^(\s*)', opener).group(1)
    lines[top + 2:top + 2] = ['%s    if (%s >= %s && %s < %s) { %s = true; break; }   // perlane: wait for the next chunk' % (
        oind, counter, end, end, count, pause)]
    first, last, indent = loop_span(off)
    # the chunk loop around the loop (and its LG_ reset)
    at = first
    if re.match(r'^\s*LG_[0-9a-f]+ = 0u;$', lines[first - 1]):
        at = first - 1
    fill_body = [l.replace('EXB0', 'true') for l in plines]
    shadows = ['uint %s = plt_r;' % counter] + ['uint %s = 0u;' % s for s in swrites if s != counter] + \
              ['uint %s = 0u;' % w for w in wp]
    headl = ['%suint %s = 0u;   // perlane: first round of the table chunk of loop %05x' % (indent, base, off),
             '%sfor (;;) {   // perlane: chunks of PLT_CHUNK rounds (wave-uniform)' % indent,
             '%s    uint %s = min(%s + PLT_CHUNK, %s);' % (indent, end, base, count),
             '%s    for (uint plt_r = %s + LANE0; plt_r < %s; plt_r += 64u) {' % (indent, base, end),
             '%s        %s' % (indent, ' '.join(shadows))]
    headl += ['%s        %s' % (indent, l.strip()) for l in fill_body]
    headl += ['%s        %s' % (indent, ' '.join('PLT[%du * PLT_CHUNK + (plt_r - %s)] = %s;' % (k, base, w)
                                                 for k, w in enumerate(wp))),
              '%s    }' % indent,
              '%s    barrier();   // perlane: the chunk is in the table for every thread' % indent,
              '%s    bool %s = false;' % (indent, pause)]
    taill = ['%s    if (!wave_any(%s)) break;   // perlane: no lane waits (an exchange: the table is free)' % (indent, pause),
             '%s    %s += PLT_CHUNK;' % (indent, base),
             '%s}' % indent]
    lines[last + 1:last + 1] = taill
    lines[at:at] = headl
    notes.append('perlane: loop %05x table in chunks of %d: round %s < %s, %d values per round (%s)' % (
        off, CHUNK, counter, count, len(wp), ' '.join(wp)))

if plan:
    decl = next(k for k, l in enumerate(lines) if l.startswith('shared uint LDS['))
    lines[decl + 1:decl + 1] = ['const uint PLT_CHUNK = %du;   // perlane: rounds per table chunk' % CHUNK,
                                'shared uint PLT[%du * PLT_CHUNK];   // perlane: round-uniform values' % nw]
open(dst, 'w').write('\n'.join(lines))
print('\n'.join(notes))
