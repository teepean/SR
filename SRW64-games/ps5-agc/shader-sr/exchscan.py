#!/usr/bin/env python3
"""exchscan.py <program.comp>... [-v]

Two scans of finished program text of the exact wave mode (one lane per thread, a wave = two subgroups that exchange
through workgroup memory at barriers; DESIGN.md "EVERY thread makes EVERY exchange"). No GPU, no translation: they
read what the compiler will get, so they also cover what the passes behind the statements write.

1. An exchange inside ONE statement that only some threads reach: the call stands behind an `if (...)` whose
   condition is closed in front of it, inside a `?:`, or behind `&&` / `||` (evaluated lazily). The thread that makes
   it alone waits at a barrier the others do not make and its slot-set bit flips alone.
   (A subgroup operation that is no exchange, under a condition, is counted apart: it sees only the threads that
   reach it. The DPP forms read a neighbour's exec bit that way.)
2. The line that opens every block around an exchange. Each must be a decision all threads of the wave share: a
   vote, a scalar condition of the wave, a wave loop. Flagged: an opener that reads the thread's own state (its exec
   bit, a lane value, its lane number) without being a vote itself, and a loop whose latch counts the per-thread
   loop budget (BUDGETL_).

Exit code 1 when either scan flags a line. -v: the opener shapes with counts.
"""
import collections
import re
import sys

EXCHANGE = re.compile(r'\b(wave_\w+|barrier)\(')
SUBGROUP = re.compile(r'\b(subgroup\w+)\(')
OWN = re.compile(r'\bEXM\b|\bEXB\d\b|\bLANE\d\b|\bv\d+_\d\b|\bTID\b|gl_SubgroupInvocationID|gl_LocalInvocation')


def behind_condition(before):
    """the text in front of a call, inside its line: is the call reached only on a condition? Behind an `if (...)`
    whose parentheses are closed; inside a branch of a `?:`; in the right operand of `&&` / `||`. A `?:` or `&&`
    ends where the parentheses around it close: `((c) ? 1u : 0u) | f()` reaches f() always."""
    for m in re.finditer(r'\bif \(', before):
        depth, j = 1, m.end()
        while j < len(before) and depth:
            depth += before[j] == '('
            depth -= before[j] == ')'
            j += 1
        if depth == 0:
            return 'behind if (...)'
    last = before.split(';')[-1]
    depth, open_at = 0, []          # (depth, kind) of every `?` / `&&` / `||` whose enclosing parentheses are open
    k = 0
    while k < len(last):
        ch = last[k]
        if ch in '([':
            depth += 1
        elif ch in ')]':
            depth -= 1
            while open_at and open_at[-1][0] > depth:
                open_at.pop()
        elif ch == '?':
            open_at.append((depth, 'inside ?:'))
        elif last[k:k + 2] in ('&&', '||'):
            open_at.append((depth, 'behind && / ||'))
            k += 1
        k += 1
    return open_at[-1][1] if open_at else None


def scan(path):
    lines = open(path).read().split('\n')
    cond, sub, own = [], collections.Counter(), []
    shapes = collections.Counter()
    start = next((i for i, l in enumerate(lines) if l.startswith('void body')), None)
    if start is None:
        start = next(i for i, l in enumerate(lines) if l.startswith('void main'))
    # 1: every line of the file (the prelude's functions too)
    for n, line in enumerate(lines):
        code = line.split('//')[0]
        for m in EXCHANGE.finditer(code):
            kind = behind_condition(code[:m.start()])
            if kind:
                cond.append((n + 1, kind, code.strip()[:140]))
        for m in SUBGROUP.finditer(code):
            kind = behind_condition(code[:m.start()])
            if kind:
                sub[m.group(1)] += 1
    # 2: the body's blocks
    stack = []          # [opener, line, per-thread loop]
    for n in range(start + 1, len(lines)):
        t = lines[n].split('//')[0].strip()
        if not t:
            continue
        if t == '}' or t.startswith('} else'):
            if not stack:
                break
            top = stack.pop()
            if t.startswith('} else') and t.endswith('{'):
                stack.append(['else of: ' + top[0], n + 1, top[2]])
            continue
        if 'BUDGETL_--' in t:
            for b in reversed(stack):
                if b[0].startswith('for (;;)'):
                    b[2] = True
                    break
        if EXCHANGE.search(t):
            for b in stack:
                shape = re.sub(r'0x[0-9a-f]+u|\b\d+u?\b', 'N', re.sub(r'WB_\d+', 'WB', b[0]))
                shapes[re.sub(r'\bF[0-9a-f]{5}\b', 'F', re.sub(r'\bs\d+\b', 's', shape))[:80]] += 1
                if (OWN.search(b[0]) and not EXCHANGE.search(b[0])) or b[2]:
                    own.append((n + 1, b[1], b[0][:70], t[:100]))
        if t.endswith('{') and not t.startswith('{'):
            stack.append([t, n + 1, False])
    return cond, sub, own, shapes


def main():
    paths = [a for a in sys.argv[1:] if not a.startswith('-')]
    verbose = '-v' in sys.argv
    bad = 0
    all_shapes, all_sub = collections.Counter(), collections.Counter()
    for path in paths:
        cond, sub, own, shapes = scan(path)
        all_shapes.update(shapes)
        all_sub.update(sub)
        name = path.split('/')[-1]
        if cond or own:
            bad += 1
            print('%s: %d exchange(s) only some threads make, %d inside a block a thread enters alone' % (
                name, len(cond), len(own)))
            for n, kind, text in cond[:6]:
                print('    line %d, %s: %s' % (n, kind, text))
            for n, at, opener, text in own[:6]:
                print('    line %d (block at line %d: %s): %s' % (n, at, opener, text))
    print('%d files, %d flagged' % (len(paths), bad))
    if all_sub:
        print('subgroup operations (no exchange) under a condition: %s' % ', '.join(
            '%s x%d' % x for x in all_sub.most_common()))
    if verbose:
        for s, c in all_shapes.most_common():
            print('%8d  %s' % (c, s))
    sys.exit(1 if bad else 0)


if __name__ == '__main__':
    main()
