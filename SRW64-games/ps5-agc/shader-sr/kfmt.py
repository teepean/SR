#!/usr/bin/env python3
"""kfmt.py: formatted buffer loads and stores for ONE buffer format, as GLSL functions.

The emulator's module is specialised on the format and the swizzle of every buffer it binds (the record's `format`
and `swizzle`), and so is a translation that takes its place: a formatted access is a handful of loads and one
conversion, not the run-time decode of prelude.py's buf_load_format / buf_store_format (which stay for a buffer whose
format is not known when translating). The forms are the emulator's (spirvEmitterMemory.cpp LoadFormattedPrepared,
StoreFormattedPrepared, LoadFormattedComponent; spirvEmitterMemoryHelpers.cpp NormalizeFormatComponent,
EncodeFormattedStoreComponent; BufferFormat.h ResolveFormattedSource):
  - bounds: the element's last byte in the buffer, by the view of the component size (prelude buf_fok)
  - the element's address is aligned down to min(4, element size)
  - output component k: selector 0 -> 0, 1 -> one (integer 1 for integer formats, 1.0 else), 4..7 -> the format's
    component (selector - 4) modulo its component count; out of bounds: the constants, 0 for memory components
  - a store writes every component of the format; one the instruction does not give is 0
Names contain buf_load_format / buf_store_format (the translator's test for "this program needs the 16- / 8-bit
views and the conversion helpers").
"""
import re

import prelude

TYPES = {'Float': 0, 'UNorm': 1, 'SNorm': 2, 'UScaled': 3, 'SScaled': 4, 'UInt': 5, 'SInt': 6}
PACKED = {'11_11_10': [0, 11, 22], '10_11_11': [0, 10, 21], '2_10_10_10': [0, 2, 12, 22], '10_10_10_2': [0, 10, 20, 30]}


def info(fmt):
    """(type, component bits, bit offsets when packed else None, element bytes) or None for a format not handled"""
    if not 0 < fmt < len(prelude.BUFFER_FORMATS):
        return None
    m = re.match(r'^([\d_]+)(UNorm|SNorm|UScaled|SScaled|UInt|SInt|Float)$', prelude.BUFFER_FORMATS[fmt])
    if not m:
        return None
    bits = [int(x) for x in m.group(1).split('_')]
    t = TYPES[m.group(2)]
    if m.group(1) in PACKED:
        return t, bits, PACKED[m.group(1)], 4
    if len(set(bits)) != 1 or bits[0] not in (8, 16, 32):
        return None
    return t, bits, None, len(bits) * bits[0] // 8


def _raw(bits, addr):
    if bits == 8:
        return 'uint(kbuf8[ba.buf].b[%s])' % addr
    if bits == 16:
        return 'uint(kbuf16[ba.buf].w[(%s) >> 1])' % addr
    return 'kbuf[ba.buf].d[(%s) >> 2]' % addr


def _normalize(t, bits, x):
    """the bits of the component as the program sees them, from the raw unsigned value x (an expression)"""
    sx = x if bits == 32 else 'bitfieldExtract(int(%s), 0, %d)' % (x, bits)
    if t == 0:
        if bits == 32:
            return x
        if bits == 16:
            return 'floatBitsToUint(unpackHalf2x16(%s).x)' % x
        return 'floatBitsToUint(small_float(%s, %du))' % (x, bits - 5)
    if t == 1:
        return 'floatBitsToUint(float(%s) / %d.0)' % (x, (1 << bits) - 1)
    if t == 2:
        return 'floatBitsToUint(max(float(int(%s)) / %d.0, -1.0))' % (sx, (1 << (bits - 1)) - 1)
    if t == 3:
        return 'floatBitsToUint(float(%s))' % x
    if t == 4:
        return 'floatBitsToUint(float(int(%s)))' % sx
    if t == 5:
        return x
    return 'uint(%s)' % sx if bits != 32 else x


def load_function(fmt, swizzle):
    """(name, GLSL text) of `uvec4 name(BufAddr ba)`: the bits of the four output components; None when the format
    is not handled or a selector is reserved"""
    fi = info(fmt)
    if fi is None:
        return None
    t, bits, offs, size = fi
    n = len(bits)
    one = '1u' if t in (5, 6) else '0x3f800000u'
    consts, mem = [], {}
    for k in range(4):
        sel = (swizzle >> (3 * k)) & 7
        if sel == 0:
            consts.append('0u')
        elif sel == 1:
            consts.append(one)
        elif 4 <= sel <= 7:
            consts.append('0u')
            mem[k] = (sel - 4) % n
        else:
            return None
    name = 'buf_load_format_s%d_%03x' % (fmt, swizzle & 0xfff)
    shift = 2 if offs is not None else {8: 0, 16: 1, 32: 2}[bits[0]]
    out = ['// %s, dst_sel 0x%03x' % (prelude.BUFFER_FORMATS[fmt], swizzle & 0xfff),
           'uvec4 %s(BufAddr ba) {' % name,
           '    uvec4 r = uvec4(%s);' % ', '.join(consts)]
    if mem:
        # (fmtsel1) read, then pick by the element test: no branch (a read past the buffer is the device's robust
        # access, its value is dropped)
        out.append('    bool in_ = buf_fok(ba, %du, %du);' % (size, shift))
        out.append('    uint a = ba.off & ~%du;' % (min(4, size) - 1))
        if offs is not None:
            out.append('    uint raw = kbuf[ba.buf].d[a >> 2];')
        for k in sorted(mem):
            c = mem[k]
            if offs is not None:
                x = 'bitfieldExtract(raw, %d, %d)' % (offs[c], bits[c])
            else:
                x = _raw(bits[c], 'a + %du' % (c * bits[c] // 8) if c else 'a')
            out.append('    uint m%d_ = %s;' % (k, _normalize(t, bits[c], x)))
            out.append('    r.%s = mix(r.%s, m%d_, in_);' % ('xyzw'[k], 'xyzw'[k], k))
    out += ['    return r;', '}']
    return name, '\n'.join(out)


def d16_word(fmt, lo, hi):
    """the dword of a d16 load from two output components (expressions of their bits; None: not asked for)"""
    t = info(fmt)[0]

    def half(e):
        if e is None:
            return None
        if t == 5:
            return 'min(%s, 0xffffu)' % e
        if t == 6:
            return '(uint(clamp(int(%s), -32768, 32767)) & 0xffffu)' % e
        return 'f2h_bits(uintBitsToFloat(%s))' % e
    a, b = half(lo), half(hi)
    if b is None:
        return a
    if t not in (5, 6):
        # one PackHalf2x16 of the pair, as the emulator's module
        return 'packHalf2x16(vec2(uintBitsToFloat(%s), uintBitsToFloat(%s)))' % (lo, hi)
    return '(%s | (%s << 16))' % (a, b)


def store_function(fmt, ncomp, d16):
    """(name, GLSL text) of `void name(BufAddr ba, uvec4 data)`; None when the format is not handled (packed ones
    and the scaled types stay with the run-time function)"""
    fi = info(fmt)
    if fi is None or fi[2] is not None or fi[0] in (3, 4):
        return None
    t, bits, _, size = fi
    b = bits[0]
    n = len(bits)
    name = 'buf_store_format_s%d_%d%s' % (fmt, ncomp, 'h' if d16 else '')
    mask = (1 << b) - 1
    out = ['// %s, %d component(s) given%s' % (prelude.BUFFER_FORMATS[fmt], ncomp, ', 16-bit data' if d16 else ''),
           'void %s(BufAddr ba, uvec4 data) {' % name,
           '    if (!buf_fok(ba, %du, %du)) return;' % (size, {8: 0, 16: 1, 32: 2}[b]),
           '    uint a = ba.off & ~%du;' % (min(4, size) - 1)]
    for k in range(n):
        if k >= ncomp:
            x = '0u'
        elif d16:
            x = 'data.%s' % 'xy'[k >> 1] if k % 2 == 0 else '(data.%s >> 16)' % 'xy'[k >> 1]
        else:
            x = 'data.%s' % 'xyzw'[k]
        if d16:
            if t == 5:
                x = '(%s & 0xffffu)' % x
            elif t == 6:
                x = 'uint(bitfieldExtract(int(%s), 0, 16))' % x
            else:
                x = 'floatBitsToUint(unpackHalf2x16(%s & 0xffffu).x)' % x
        f = 'uintBitsToFloat(%s)' % x
        if t == 0:
            raw = x if b == 32 else '(packHalf2x16(vec2(%s, 0.0)) & 0xffffu)' % f
        elif t == 1:
            raw = 'uint(roundEven(clamp(mix(%s, 0.0, isnan(%s)), 0.0, 1.0) * %d.0))' % (f, f, mask)
        elif t == 2:
            raw = '(uint(int(roundEven(clamp(mix(%s, 0.0, isnan(%s)), -1.0, 1.0) * %d.0))) & 0x%xu)' % (
                f, f, (1 << (b - 1)) - 1, mask)
        elif t == 6 and b < 32:
            raw = '(uint(clamp(int(%s), %d, %d)) & 0x%xu)' % (x, -(1 << (b - 1)), (1 << (b - 1)) - 1, mask)
        else:
            raw = x if b == 32 else '(%s & 0x%xu)' % (x, mask)
        addr = 'a + %du' % (k * b // 8) if k else 'a'
        if b == 32:
            out.append('    kbuf[ba.buf].d[(%s) >> 2] = %s;' % (addr, raw))
        elif b == 16:
            out.append('    kbuf16[ba.buf].w[(%s) >> 1] = uint16_t(%s);' % (addr, raw))
        else:
            out.append('    kbuf8[ba.buf].b[%s] = uint8_t(%s);' % (addr, raw))
    out.append('}')
    return name, '\n'.join(out)


if __name__ == '__main__':
    for fmt, sw in ((71, 0xfac), (5, 0x204), (56, 0xfac), (51, 0xfac), (27, 0x22c), (74, 0x3ac), (36, 0x3ac)):
        print(load_function(fmt, sw)[1])
    for fmt, n, h in ((71, 4, True), (18, 2, False), (22, 1, False), (65, 4, False), (6, 1, False)):
        print(store_function(fmt, n, h)[1])
