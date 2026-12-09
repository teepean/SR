#!/usr/bin/env python3
# nocontract.py <in.spv> <out.spv> [--prepare] - the float marks of a module, as the emulator's modules carry them.
#
# GCN/RDNA round v_mul_f32 and v_add_f32 separately (only v_fma / v_fmac are fused), while a driver may fuse a
# multiply and an add that are not marked NoContraction. The emulator marks exactly (spirvEmitterInternal.h
# EmitNative, f32_product_no_contraction):
#   - an f32 add or subtract with an operand that comes from a product: an OpFMul result, or an OpFNegate / OpBitcast
#     / OpSelect of one (the register moves between the multiply and the add),
#   - the product and the sum of v_mad_f32 (here: the `precise` values of the helper fma_unfused, marked by glslang),
#   - the result of an Fma.
# It marks NO plain multiply, NO division and no add of two values that are not products. That matters: a device
# compiles an unmarked multiply chain its own way (`c1 * (c2 * x)` as `(c1 * c2) * x`; seen as last-bit differences
# against the emulator's module while every multiply here was marked), and it must get the same freedom in both
# modules to give the same bits. So this script marks what the emulator marks, and nothing else:
#   - taint: every scalar-float OpFMul result; through OpFNegate, OpBitcast, OpSelect, OpCopyObject and OpPhi (the
#     last two because registers here are locals whose masked writes become a phi where the emulator has a select:
#     a superset at real joins of control flow, the safe side)
#   - NoContraction on every scalar-float OpFAdd / OpFSub with a tainted operand, and on every GLSL.std.450 Fma
# spirv-opt must not fold float arithmetic either (its rules are not the device's): the module carries the
# SignedZeroInfNanPreserve capability before the optimiser runs (spvfloat.py), which switches all of that off.
#
# --prepare (on the module as glslc made it, before spirv-opt): only the instruction rewrites GLSL cannot express -
# the FClamp inside the function named nclamp_f32 becomes NClamp (the emulator's clamp modifier and float -> int),
# the FMin / FMax inside nmin_f16 / nmax_f16 become NMin / NMax (its half-float min / max). No marks.
import struct
import sys

OP_DECORATE = 71
DECORATION_NO_CONTRACTION = 42
TYPE_OPS = set(range(19, 40)) | {322, 327, 4456, 5341}
ANNOTATION_OPS = {71, 72, 73, 74, 75, 332, 5632, 5633}   # OpDecorate, OpMemberDecorate, groups, DecorateId, ...
OP_FMUL, OP_FADD, OP_FSUB, OP_FNEGATE, OP_BITCAST, OP_SELECT, OP_COPY, OP_PHI = 133, 129, 131, 127, 124, 169, 83, 245
OP_FDIV = 136


def name_of(inst):
    return b''.join(struct.pack('<I', w) for w in inst[2:]).split(b'\0')[0]


def main():
    prepare = '--prepare' in sys.argv
    args = [a for a in sys.argv[1:] if not a.startswith('--')]
    data = open(args[0], 'rb').read()
    words = list(struct.unpack('<%dI' % (len(data) // 4), data))
    header, body = words[:5], words[5:]
    insts = []
    i = 0
    while i < len(body):
        count = body[i] >> 16
        insts.append(body[i:i + count])
        i += count
    decorated, glsl, renamed, floats, rewrites = set(), None, set(), set(), 0
    halves, doubles = set(), set()          # f16 types (scalar and vectors of them), f64 scalar (f16forms1)
    for inst in insts:
        op = inst[0] & 0xffff
        if op == OP_DECORATE and len(inst) >= 3 and inst[2] == DECORATION_NO_CONTRACTION:
            decorated.add(inst[1])
        elif op == 11 and name_of(inst) == b'GLSL.std.450':        # OpExtInstImport
            glsl = inst[1]
        elif op == 5 and name_of(inst).startswith((b'nclamp_f32(', b'nmin_f16(', b'nmax_f16(')):     # OpName
            renamed.add(inst[1])
        elif op == 22 and inst[2] == 32:                            # OpTypeFloat 32
            floats.add(inst[1])
        elif op == 22 and inst[2] == 16:                            # OpTypeFloat 16
            halves.add(inst[1])
        elif op == 22 and inst[2] == 64:                            # OpTypeFloat 64
            doubles.add(inst[1])
        elif op == 23 and inst[2] in halves:                        # OpTypeVector of f16
            halves.add(inst[1])
    targets = []
    if prepare:
        inside = False
        for inst in insts:
            op = inst[0] & 0xffff
            if op == 54:                      # OpFunction
                inside = inst[2] in renamed
            elif op == 56:                    # OpFunctionEnd
                inside = False
            elif op == 12 and inside and glsl is not None and inst[3] == glsl and inst[4] in (43, 37, 40):
                inst[4] = {43: 81, 37: 79, 40: 80}[inst[4]]       # FClamp -> NClamp, FMin -> NMin, FMax -> NMax
                rewrites += 1
    else:
        tainted = set(inst[2] for inst in insts if (inst[0] & 0xffff) == OP_FMUL and inst[1] in floats)
        through = [inst for inst in insts if (inst[0] & 0xffff) in (OP_FNEGATE, OP_BITCAST, OP_SELECT, OP_COPY, OP_PHI)]
        changed = True
        while changed:
            changed = False
            for inst in through:
                op = inst[0] & 0xffff
                if inst[2] in tainted:
                    continue
                operands = inst[3::2] if op == OP_PHI else (inst[4:] if op == OP_SELECT else inst[3:])
                if any(x in tainted for x in operands):
                    tainted.add(inst[2])
                    changed = True
        for inst in insts:
            op = inst[0] & 0xffff
            if op in (OP_FADD, OP_FSUB) and inst[1] in floats and inst[2] not in decorated and \
                    (inst[3] in tainted or inst[4] in tainted):
                targets.append(inst[2])
            elif op == 12 and glsl is not None and len(inst) >= 5 and inst[3] == glsl and inst[4] == 50 and \
                    inst[2] not in decorated:                      # Fma
                targets.append(inst[2])
            elif op in (OP_FADD, OP_FSUB, OP_FMUL) and inst[1] in halves and inst[2] not in decorated:
                # 16-bit: every native add / subtract / multiply (the emulator's HalfOperation / PackedF16Operation)
                targets.append(inst[2])
            elif (op in (OP_FMUL, OP_FDIV) or (op == 12 and len(inst) >= 5 and inst[3] == glsl and inst[4] != 59)) and \
                    inst[1] in doubles and inst[2] not in decorated:
                # 64-bit: every multiply, division and extended instruction (the emulator's EmitNative); not
                # PackDouble2x32 (59), which only moves bits here (the emulator keeps doubles as two words)
                targets.append(inst[2])
        at = None
        for k, inst in enumerate(insts):
            op = inst[0] & 0xffff
            if op in ANNOTATION_OPS:
                at = k + 1
            elif op in TYPE_OPS and at is None:
                at = k
                break
            elif op in TYPE_OPS:
                break
        insts[at:at] = [[(3 << 16) | OP_DECORATE, rid, DECORATION_NO_CONTRACTION] for rid in targets]
    out = header + [w for inst in insts for w in inst]
    with open(args[1], 'wb') as f:
        f.write(struct.pack('<%dI' % len(out), *out))
    if prepare:
        print('%s: %d NClamp / NMin / NMax' % (args[1], rewrites))
    else:
        print('%s: NoContraction on %d adds / subtracts of a product, Fma, f16 and f64 arithmetic (%d already marked)' % (
            args[1], len(targets), len(decorated)))


if __name__ == '__main__':
    main()
