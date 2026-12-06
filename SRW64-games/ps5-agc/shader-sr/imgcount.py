#!/usr/bin/env python3
"""imgcount.py <candidate.spv> <emulator module.spv> [-v]: the image operations of both modules, by kind.

Like floatcount.py for images: a program's two modules should use the same KINDS of image instructions (sample with
an explicit lod, with a depth compare, fetch, gather, read, write, size / lod queries) and of their image operands
(Lod, Bias, Grad, ConstOffset, Offset, Sample). A kind one module has and the other has not is a form that is not
mirrored (exit code 1). Counts need not be equal (split waves, merged expressions); -v lists every count that
differs, as kind mine/emulator."""
import collections
import re
import subprocess
import sys


def counts(path):
    text = subprocess.run(['spirv-dis', path], capture_output=True, text=True).stdout
    c = collections.Counter()
    for line in text.split('\n'):
        m = re.search(r'= (OpImage\w+|OpSampledImage) (.*)', line)
        if not m:
            continue
        op = m.group(1)
        if op in ('OpSampledImage', 'OpImage'):
            continue
        c[op] += 1
        for operand in ('Lod', 'Bias', 'Grad', 'ConstOffset', 'Offset', 'ConstOffsets', 'Sample', 'MinLod'):
            if re.search(r' %s( |\||$)|\|%s( |\||$)' % (operand, operand), m.group(2)):
                c[op + ' ' + operand] += 1
    for line in text.split('\n'):
        m = re.search(r'OpImageWrite ', line)
        if m and '= ' not in line:
            c['OpImageWrite'] += 1
    return c


def main():
    mine, emu = counts(sys.argv[1]), counts(sys.argv[2])
    kinds = sorted(set(mine) | set(emu))
    bad = ['%s %d/%d' % (k, mine[k], emu[k]) for k in kinds if (mine[k] == 0) != (emu[k] == 0)]
    rest = ['%s %d/%d' % (k, mine[k], emu[k]) for k in kinds if mine[k] != emu[k] and (mine[k] == 0) == (emu[k] == 0)]
    print(('DIFF ' + ', '.join(bad)) if bad else 'OK', ('| ' + ', '.join(rest)) if '-v' in sys.argv and rest else '')
    sys.exit(1 if bad else 0)


if __name__ == '__main__':
    main()
