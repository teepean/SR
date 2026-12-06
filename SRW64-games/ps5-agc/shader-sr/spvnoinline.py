#!/usr/bin/env python3
# spvnoinline.py <in.spv> <out.spv> <name prefix>...: sets the function control DontInline on every function of a
# SPIR-V module whose name (OpName) starts with one of the prefixes; to be run on the compiler's output BEFORE
# spirv-opt (whose -O inlines every call it may).
# Why: GLSL has no way to say "do not inline". The helpers of the emulator-interface mode that read guest memory by
# address (prelude KYTY_DMA: page table lookup, fault and use marks, bounds by the descriptor) are long, and a
# program calls them hundreds of times: inlined, one module had 254,624 instructions where the emulator's own
# module (which keeps the same helpers as functions) has 28,297.
# Prints the number of functions marked. A module with no such function is written unchanged.
import struct
import sys

OP_NAME, OP_FUNCTION = 5, 54
DONT_INLINE, INLINE = 2, 1


def main():
    data = open(sys.argv[1], 'rb').read()
    words = list(struct.unpack('<%dI' % (len(data) // 4), data))
    prefixes = tuple(sys.argv[3:])
    named = set()
    i = 5
    while i < len(words):
        count, op = words[i] >> 16, words[i] & 0xffff
        if count == 0:
            break
        if op == OP_NAME and count >= 3:
            raw = struct.pack('<%dI' % (count - 2), *words[i + 2:i + count])
            name = raw.split(b'\0', 1)[0].decode('utf-8', 'replace')
            if name.startswith(prefixes):
                named.add(words[i + 1])
        i += count
    marked = 0
    i = 5
    while i < len(words):
        count, op = words[i] >> 16, words[i] & 0xffff
        if count == 0:
            break
        if op == OP_FUNCTION and count >= 5 and words[i + 2] in named:
            words[i + 3] = (words[i + 3] & ~INLINE) | DONT_INLINE
            marked += 1
        i += count
    open(sys.argv[2], 'wb').write(struct.pack('<%dI' % len(words), *words))
    print(marked)


if __name__ == '__main__':
    main()
