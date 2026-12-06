#!/usr/bin/env python3
# spvconstoffset.py <in.spv> <out.spv> - a texel offset that is a constant becomes the ConstOffset image operand.
#
# A sample / fetch / gather with a texel offset (image_sample_*_o: 6-bit signed fields of a register) is written in
# GLSL with a computed offset (GL_EXT_texture_offset_non_const), which glslang turns into the Offset image operand.
# Where the register holds a constant the optimiser leaves `OpCompositeConstruct(OpBitFieldSExtract(const, ..), ..)`
# behind: spirv-opt does not fold a bit field extract. The emulator's own module has the ConstOffset operand with a
# constant vector in that case (spirvEmitterImage.cpp PackedOffset: value.IsImmediate()), and Offset on anything but
# a gather needs VK_KHR_maintenance8. So this pass (on the optimised module) evaluates such an offset and switches
# the operand: same value, the emulator's form, valid without the extension. An offset that is not a constant stays
# as it is (the emulator uses the Offset operand there too).
import collections
import struct
import sys

OP_TYPE_INT, OP_TYPE_VECTOR, OP_CONSTANT, OP_CONSTANT_COMPOSITE, OP_CONSTANT_NULL = 21, 23, 43, 44, 46
OP_FUNCTION, OP_COMPOSITE_CONSTRUCT, OP_BITCAST, OP_SEXTRACT, OP_UEXTRACT = 54, 80, 124, 202, 203
# the image instructions with image operands: opcode -> index of the operand mask
IMAGE_OPS = {87: 5, 88: 5, 89: 6, 90: 6, 91: 5, 92: 5, 93: 6, 94: 6, 95: 5, 96: 6, 97: 6}
BIAS, LOD, GRAD, CONST_OFFSET, OFFSET = 1, 2, 4, 8, 16


def sext(v, bits):
    v &= (1 << bits) - 1
    return v - (1 << bits) if v >> (bits - 1) else v


def main():
    data = open(sys.argv[1], 'rb').read()
    words = list(struct.unpack('<%dI' % (len(data) // 4), data))
    header, body = words[:5], words[5:]
    insts = []
    i = 0
    while i < len(body):
        count = body[i] >> 16
        insts.append(body[i:i + count])
        i += count
    ints, vectors, consts, composites, defs = {}, {}, {}, {}, {}
    first_function = None
    for k, inst in enumerate(insts):
        op = inst[0] & 0xffff
        if op == OP_TYPE_INT:
            ints[inst[1]] = (inst[2], inst[3])
        elif op == OP_TYPE_VECTOR:
            vectors[inst[1]] = (inst[2], inst[3])
        elif op == OP_CONSTANT and inst[1] in ints and ints[inst[1]][0] == 32:
            consts[inst[2]] = inst[3]
        elif op == OP_CONSTANT_NULL and inst[1] in ints:
            consts[inst[2]] = 0
        elif op == OP_CONSTANT_COMPOSITE:
            composites[inst[2]] = (inst[1], tuple(inst[3:]))
        elif op == OP_FUNCTION and first_function is None:
            first_function = k
        if op in (OP_COMPOSITE_CONSTRUCT, OP_BITCAST, OP_SEXTRACT, OP_UEXTRACT):
            defs[inst[2]] = inst

    def value(rid, depth=0):
        """the 32-bit value of a scalar integer id that is a constant, or None"""
        if rid in consts:
            return consts[rid] & 0xffffffff
        inst = defs.get(rid)
        if inst is None or depth > 8:
            return None
        op = inst[0] & 0xffff
        if op == OP_BITCAST and inst[1] in ints:
            return value(inst[3], depth + 1)
        if op in (OP_SEXTRACT, OP_UEXTRACT):
            base, offset, count = (value(x, depth + 1) for x in inst[3:6])
            if base is None or offset is None or count is None or count == 0 or offset + count > 32:
                return None
            field = (base >> offset) & ((1 << count) - 1)
            return (sext(field, count) if op == OP_SEXTRACT else field) & 0xffffffff
        return None

    new_insts, bound, switched = [], header[3], 0
    candidates = set()
    int_consts = {}                    # (type, value) -> id, the module's own and the new ones
    for inst in insts:
        if (inst[0] & 0xffff) == OP_CONSTANT and inst[1] in ints and ints[inst[1]][0] == 32:
            int_consts.setdefault((inst[1], inst[3]), inst[2])
    vec_consts = {(t, c): rid for rid, (t, c) in composites.items()}
    for inst in insts:
        op = inst[0] & 0xffff
        at = IMAGE_OPS.get(op)
        if at is None or len(inst) <= at or not inst[at] & OFFSET or inst[at] & CONST_OFFSET:
            continue
        mask = inst[at]
        k = at + 1 + bool(mask & BIAS) + bool(mask & LOD) + 2 * bool(mask & GRAD)
        rid = inst[k]
        if rid in composites:              # already a constant vector: only the operand kind is wrong
            inst[at] = (mask & ~OFFSET) | CONST_OFFSET
            switched += 1
            continue
        if rid in consts:
            inst[at] = (mask & ~OFFSET) | CONST_OFFSET
            switched += 1
            continue
        d = defs.get(rid)
        if d is None:
            continue
        if (d[0] & 0xffff) == OP_COMPOSITE_CONSTRUCT and d[1] in vectors and vectors[d[1]][0] in ints:
            scalar = vectors[d[1]][0]
            parts = [value(x) for x in d[3:]]
            if any(p is None for p in parts) or len(parts) != vectors[d[1]][1]:
                continue
            ids = []
            for p in parts:
                key = (scalar, p)
                if key not in int_consts:
                    int_consts[key] = bound
                    new_insts.append([(4 << 16) | OP_CONSTANT, scalar, bound, p])
                    bound += 1
                ids.append(int_consts[key])
            key = (d[1], tuple(ids))
            if key not in vec_consts:
                vec_consts[key] = bound
                new_insts.append([((3 + len(ids)) << 16) | OP_CONSTANT_COMPOSITE, d[1], bound] + ids)
                bound += 1
            inst[k] = vec_consts[key]
            candidates.add(rid)
            for x in d[3:]:
                while x in defs:
                    candidates.add(x)
                    x = defs[x][3]
        else:
            v = value(rid)                 # a one-component offset
            if v is None:
                continue
            scalar = d[1]
            if scalar not in ints:
                continue
            key = (scalar, v)
            if key not in int_consts:
                int_consts[key] = bound
                new_insts.append([(4 << 16) | OP_CONSTANT, scalar, bound, v])
                bound += 1
            inst[k] = int_consts[key]
            x = rid
            while x in defs:
                candidates.add(x)
                x = defs[x][3]
        inst[at] = (mask & ~OFFSET) | CONST_OFFSET
        switched += 1
    removed = 0
    if switched:
        # what computed the offsets is dead now: remove those instructions when nothing reads them any more
        # (a use count over all operand words: a literal that equals an id only keeps an instruction)
        while True:
            uses = collections.Counter(w for inst in insts for w in inst[1:])
            dead = set(id(inst) for inst in insts if (inst[0] & 0xffff) in (
                OP_COMPOSITE_CONSTRUCT, OP_BITCAST, OP_SEXTRACT, OP_UEXTRACT) and inst[2] in candidates and
                uses[inst[2]] == 1)
            if not dead:
                break
            removed += len(dead)
            insts = [inst for inst in insts if id(inst) not in dead]
        first_function = next(k for k, inst in enumerate(insts) if (inst[0] & 0xffff) == OP_FUNCTION)
        insts[first_function:first_function] = new_insts
        header[3] = bound
    out = header + [w for inst in insts for w in inst]
    with open(sys.argv[2], 'wb') as f:
        f.write(struct.pack('<%dI' % len(out), *out))
    print('%s: %d constant texel offsets (%d new constants, %d instructions removed)' % (
        sys.argv[2], switched, len(new_insts), removed))


if __name__ == '__main__':
    main()
