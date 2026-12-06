#!/usr/bin/env python3
"""floatcount.py <candidate.spv> <emulator module.spv> [-v]: the float operations of both modules, by kind.

A static cross-check of the float forms (DESIGN.md "float forms"): where the translator emits what the emulator
emits, a program's two modules use the same KINDS of rounding / special-value operations. The counts need not be
equal: the emulator's module of a split wave has every lane instruction twice, both sides drop dead code and merge
equal expressions in their own way, a helper function is one copy here and many inline there.
Printed: "OK", or "DIFF" and the kinds one module has and the other has not at all (exit code 1): a form that is not
mirrored (Sqrt, InverseSqrt, Sin, Cos, Exp2, Log2, Fract, Fma, NClamp, PackHalf2x16, Ldexp, OpFDiv, FClamp, FMin, FMax,
NMin, NMax, Pow, Exp, Log). -v: every kind whose counts differ, as kind mine/emulator.
"""
import collections
import re
import subprocess
import sys

STRICT = ('Sqrt', 'InverseSqrt', 'Sin', 'Cos', 'Exp2', 'Log2', 'Fract', 'Fma', 'NClamp', 'PackHalf2x16', 'Ldexp',
          'OpFDiv', 'FClamp', 'FMin', 'FMax', 'NMin', 'NMax', 'Pow', 'Exp', 'Log')


def counts(path):
    text = subprocess.run(['spirv-dis', path], capture_output=True, text=True).stdout
    c = collections.Counter()
    for line in text.split('\n'):
        m = re.search(r'= OpExtInst %\w+ %\w+ (\w+)', line)
        if m:
            c[m.group(1)] += 1
            continue
        m = re.search(r'= (Op(?:F\w+|IsNan|IsInf|ConvertFToS|ConvertFToU|ConvertSToF|ConvertUToF)) %(\w+)', line)
        if m and not m.group(1).startswith(('OpFunction', 'OpFConvert')):
            c[m.group(1)] += 1
        elif m:
            c[m.group(1)] += 1 if m.group(1) == 'OpFConvert' else 0
    return c


def main():
    mine, emu = counts(sys.argv[1]), counts(sys.argv[2])
    verbose = '-v' in sys.argv
    bad = ['%s %d/%d' % (k, mine[k], emu[k]) for k in STRICT if (mine[k] == 0) != (emu[k] == 0)]
    rest = ['%s %d/%d' % (k, mine[k], emu[k]) for k in sorted(set(mine) | set(emu))
            if mine[k] != emu[k] and '%s %d/%d' % (k, mine[k], emu[k]) not in bad]
    print(('DIFF ' + ', '.join(bad)) if bad else 'OK', ('| ' + ', '.join(rest)) if verbose and rest else '')
    sys.exit(1 if bad else 0)


if __name__ == '__main__':
    main()
