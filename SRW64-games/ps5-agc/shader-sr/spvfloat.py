#!/usr/bin/env python3
# spvfloat.py <in.spv> <out.spv> - add "SignedZeroInfNanPreserve 32" to a module's entry points (and the same for 16
# and 64 bits when the module has floats of that width: the emulator's module carries the mode for each width it uses).
#
# Guest code computes with infinities and NaNs on purpose (0x7f800000 * |x| with clamp = "x != 0", min / max that
# drop a NaN operand, compares against +-inf). GLSL has no way to ask for IEEE behaviour, and without the execution
# mode the driver's compiler may assume that no value is an infinity or a NaN: the same GLSL then gives different
# results with and without spirv-opt. The emulator's own modules carry the mode; a translation must too.
# Inserts OpCapability SignedZeroInfNanPreserve after the capabilities and one OpExecutionMode per entry point after
# the entry points (SPIR-V 1.4+: core, no extension needed; glslc --target-env=vulkan1.2 and later emit 1.5+).
import struct
import sys

OP_CAPABILITY, OP_ENTRY_POINT, OP_EXECUTION_MODE, OP_EXTENSION = 17, 15, 16, 10
CAP_SZINP, MODE_SZINP = 4466, 4461


def small_constants(words):
    """capabilities a module needs for its 8- / 16-bit constants and lacks: a module that only stores such values
    declares the storage capability alone; when the optimiser folds a conversion of a constant, a constant of the
    small type appears, which needs Int8 / Int16 / Float16 itself (spirv-val: "Cannot form constants of 8- or 16-bit
    types"). The emulator's device has these features on."""
    caps, small, need = set(), {}, set()
    i = 5
    while i < len(words):
        n, op = words[i] >> 16, words[i] & 0xffff
        if op == OP_CAPABILITY:
            caps.add(words[i + 1])
        elif op == 21 and words[i + 2] in (8, 16):          # OpTypeInt
            small[words[i + 1]] = 39 if words[i + 2] == 8 else 22      # Int8, Int16
        elif op == 22 and words[i + 2] == 16:                # OpTypeFloat
            small[words[i + 1]] = 9                           # Float16
        elif op in (43, 46, 50) and words[i + 1] in small:   # OpConstant, OpConstantNull, OpSpecConstant
            need.add(small[words[i + 1]])
        i += n
    return sorted(need - caps)


def patch(words):
    if words[0] != 0x07230203:
        raise ValueError('not a SPIR-V module')
    out = list(words[:5])
    i, entries, last_cap_end, last_entry_end, has_cap, has_mode = 5, [], 5, None, False, set()
    widths = [32]          # the float widths the mode is asked for: 32 always, 16 / 64 when the module has the type
    insts = []
    while i < len(words):
        n, op = words[i] >> 16, words[i] & 0xffff
        if n == 0:
            raise ValueError('bad instruction at word %d' % i)
        insts.append((op, words[i:i + n]))
        i += n
    for k, (op, w) in enumerate(insts):
        if op == OP_CAPABILITY:
            last_cap_end = k + 1
            has_cap |= w[1] == CAP_SZINP
        elif op == OP_ENTRY_POINT:
            entries.append(w[2])
            last_entry_end = k + 1
        elif op == OP_EXECUTION_MODE:
            last_entry_end = k + 1
            if w[2] == MODE_SZINP:
                has_mode.add((w[1], w[3]))
        elif op == 22 and w[2] in (16, 64) and w[2] not in widths:       # OpTypeFloat 16 / 64 (f16forms1)
            widths.append(w[2])
    result = []
    for k, (op, w) in enumerate(insts):
        if k == last_cap_end and not has_cap:
            result.append([(2 << 16) | OP_CAPABILITY, CAP_SZINP])
        if k == last_cap_end:
            for cap in small_constants(words):
                result.append([(2 << 16) | OP_CAPABILITY, cap])
        if k == last_entry_end:
            for e in entries:
                for width in widths:
                    if (e, width) not in has_mode:
                        result.append([(4 << 16) | OP_EXECUTION_MODE, e, MODE_SZINP, width])
        result.append(list(w))
    for w in result:
        out.extend(w)
    return out


def main():
    data = open(sys.argv[1], 'rb').read()
    words = struct.unpack('<%dI' % (len(data) // 4), data)
    out = patch(words)
    open(sys.argv[2], 'wb').write(struct.pack('<%dI' % len(out), *out))


if __name__ == '__main__':
    main()
