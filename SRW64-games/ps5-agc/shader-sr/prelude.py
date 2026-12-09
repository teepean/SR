import os
# prelude.py - GLSL runtime of gcn2glsl: guest memory through a range table, V# buffer access with format decoding,
# float helpers with GCN semantics, LDS atomics, wave operations of a 64-thread wave made of two 32-thread warps

import re

BUFFER_FORMATS = [
    'Invalid', '8UNorm', '8SNorm', '8UScaled', '8SScaled', '8UInt', '8SInt', '16UNorm', '16SNorm', '16UScaled',
    '16SScaled', '16UInt', '16SInt', '16Float', '8_8UNorm', '8_8SNorm', '8_8UScaled', '8_8SScaled', '8_8UInt',
    '8_8SInt', '32UInt', '32SInt', '32Float', '16_16UNorm', '16_16SNorm', '16_16UScaled', '16_16SScaled',
    '16_16UInt', '16_16SInt', '16_16Float', '11_11_10UNorm', '11_11_10SNorm', '11_11_10UScaled', '11_11_10SScaled',
    '11_11_10UInt', '11_11_10SInt', '11_11_10Float', '10_11_11UNorm', '10_11_11SNorm', '10_11_11UScaled',
    '10_11_11SScaled', '10_11_11UInt', '10_11_11SInt', '10_11_11Float', '2_10_10_10UNorm', '2_10_10_10SNorm',
    '2_10_10_10UScaled', '2_10_10_10SScaled', '2_10_10_10UInt', '2_10_10_10SInt', '10_10_10_2UNorm',
    '10_10_10_2SNorm', '10_10_10_2UScaled', '10_10_10_2SScaled', '10_10_10_2UInt', '10_10_10_2SInt', '8_8_8_8UNorm',
    '8_8_8_8SNorm', '8_8_8_8UScaled', '8_8_8_8SScaled', '8_8_8_8UInt', '8_8_8_8SInt', '32_32UInt', '32_32SInt',
    '32_32Float', '16_16_16_16UNorm', '16_16_16_16SNorm', '16_16_16_16UScaled', '16_16_16_16SScaled',
    '16_16_16_16UInt', '16_16_16_16SInt', '16_16_16_16Float', '32_32_32UInt', '32_32_32SInt', '32_32_32Float',
    '32_32_32_32UInt', '32_32_32_32SInt', '32_32_32_32Float',
]


def format_table():
    """per gfx10 buffer format: component count | bits << 3 | type << 9 (type: 0 float, 1 unorm, 2 snorm, 3 uscaled,
    4 sscaled, 5 uint, 6 sint); 0 for formats this decoder does not handle (packed or mixed component sizes)"""
    types = {'Float': 0, 'UNorm': 1, 'SNorm': 2, 'UScaled': 3, 'SScaled': 4, 'UInt': 5, 'SInt': 6}
    table = []
    for name in BUFFER_FORMATS:
        m = re.match(r'^([\d_]+)(UNorm|SNorm|UScaled|SScaled|UInt|SInt|Float)$', name)
        entry = 0
        if m:
            bits = [int(x) for x in m.group(1).split('_')]
            if all(b in (8, 16, 32) for b in bits) and len(set(bits)) == 1:
                entry = len(bits) | (bits[0] << 3) | (types[m.group(2)] << 9)
        table.append(entry)
    return table


COMPUTE_PUSH = r"""// Kyty's guest memory model (BufferCache): one device address per 16 KB guest page in the BDA page table (0 = the
// page is not cached on the GPU); a miss sets the page's bit in the fault bitmap (fault buffer offset 0), which Kyty
// turns into a cached buffer after the submit. Guest addresses from kExtendedMemoryBase (2^43) are packed after the
// first 2^40 bytes.
layout(push_constant) uniform Push {
    uint64_t pages;         // BDA page table
    uint64_t faults;        // fault buffer
    uint64_t user_table;    // 0: user data in user[]; else batched guest dispatches, 20 dwords each: user data[16],
                            // first workgroup, workgroup counts x, y, z
    uint64_t counters;      // debug counters (0 = none)
    uint64_t wg_map;        // batched: the guest dispatch of each workgroup
    uint64_t scalars;       // ScalarTable of the dispatch (0 = none; batched: per guest dispatch in the user table)
    uint     use_words;     // dword offset of the use bitmap in the fault buffer
    uint     user_count;    // user SGPRs (s0..)
    uint     tgid_mask;     // bit 0/1/2: TGID_X/Y/Z_EN (SGPRs after the user data)
    uint     debug;         // 1: probe this dispatch (counters [3..5] and [16..], see probe_*)
    uint     user[16];
} pc;"""

# The emulator module's interface (kyty_if.py): a translation that declares the module's own bindings replaces it one
# to one. Buffers are the module's array of storage buffers; a V# in SGPRs is a handle made where the descriptor is
# loaded (gcn2glsl kyty_sload): w0 = buffer index | byte offset of the buffer in its bound range << 8, w1 = stride
# << 16, w2 = size in bytes, w3 = 0. Scalar loads read the module's flattened words directly (no address at run time).
KYTY_MEMORY = r"""// ---------------------------------------------------------------- guest memory (the emulator module's bindings)
struct BufAddr { uint buf; uint off; bool ok; uint w1; uint w2; uint w3; };
// A buffer access as the emulator's own modules make it: the byte offset of the buffer's first byte in its bound range
// plus stride x index + offset, with no check against the buffer's size (an access past the bound range is the
// device's robust access: a load reads 0, a store writes nothing). A sum that wraps goes far out of every range.
BufAddr buf_addr(uint w0, uint w1, uint w2, uint w3, uint index, uint offset) {
    uint first = w0 >> 8;
    uint off = first + ((w1 >> 16) & 0x3fffu) * index + offset;
    BufAddr r;
    r.buf = w0 & 0xffu;
    r.off = off >= first ? off : 0xffffff00u;
    r.ok = true;
    r.w1 = w1;
    r.w2 = w2;
    r.w3 = w3;
    return r;
}
// a formatted access checks its element against the buffer's size, as the emulator's modules do
// (PrepareFormattedMemory): the element's last byte must lie in one of the buffer's storage elements - bytes, 16-bit
// words or dwords by the format's component size (shift 0 / 1 / 2), as the view the emulator's module reads through
bool buf_fok(BufAddr b, uint bytes, uint shift) {
    uint end = b.off + bytes - 1u;
    bool nowrap_ = end >= b.off, inside_ = (end >> shift) < (b.w2 >> shift);
    return nowrap_ && inside_;
}
void probe_store(BufAddr b) {}
void probe_sload(uint64_t a, uint v) {}
void record_faults() {}
const uint LOOP_LIMIT = 65536u;     // translated loops end after this many iterations (no GPU hang)
#if KYTY_DMA
// Guest memory by address, as the emulator's own modules read it (its "DMA"): the page table holds one device address
// per 16 KiB guest page (0: the page is not cached on the GPU: the read gives 0 and the page's bit goes into the fault
// bitmap, which the emulator turns into a cached page after the submit); every page read is marked in the use bitmap
// (the buffer cache keeps it). Guest addresses from 2^43 are packed behind the first 2^40 bytes.
uint kdma_page(uint64_t a) {
    uint64_t packed_ = a - 0x70000000000ul;
    uint64_t p = mix(a, packed_, a >= 0x80000000000ul);      // (selhelp1: selects, no branches, in these helpers)
    return uint(p >> 14);
}
// (pagecache1) the device address of a page, its marks set once per page and thread: a cache of the last two pages
uint KPC0_ = 0xffffffffu, KPC1_ = 0xffffffffu;
uint64_t KPD0_ = 0ul, KPD1_ = 0ul;
uint64_t kdma_dev(uint page) {
    if (page == KPC0_) return KPD0_;
    if (page == KPC1_) return KPD1_;
    uint64_t dev = kpages.e[page];
    uint word = (page >> 5) + KYTY_USE_WORDS, bit = 1u << (page & 31u);
    if (dev == 0ul) atomicOr(kmarks.w[page >> 5], bit);
    if ((kmarks.w[word] & bit) == 0u) atomicOr(kmarks.w[word], bit);
    KPC1_ = KPC0_; KPD1_ = KPD0_;
    KPC0_ = page; KPD0_ = dev;
    return dev;
}
uint kdma_load32(uint64_t a) {
    uint64_t dev = kdma_dev(kdma_page(a));
    uint v = 0u;
    if (dev != 0ul) v = W32(dev + (a & 0x3ffful)).v;
    return v;
}
// the device address of a guest address (0: not cached), with the use and fault marks (the emulator's
// get_bda_pointer)
uint64_t kdma_pointer(uint64_t a) {
    uint64_t dev = kdma_dev(kdma_page(a));
    return dev == 0ul ? 0ul : dev + (a & 0x3ffful);
}
// a lane's load of 8, 16 or 32 bits at any byte address (the emulator's LoadBda): the dword that holds the first
// byte and, when the value runs into the next dword, that one too (on the next page: looked up again)
uint kdma_load_any(uint64_t a, uint bits) {
    uint64_t aligned = a & ~3ul;
    uint low = uint(a), byte = low & 3u;
    uint first, second = 0u;
    if (bits == 8u) {
        first = kdma_load32(aligned);
    } else {
        bool crosses = bits == 16u ? byte > 2u : byte != 0u;
        bool next_page = crosses && (low & 0x3ffcu) == 0x3ffcu;
        uint64_t p1 = kdma_pointer(aligned);
        uint64_t p2 = next_page ? kdma_pointer(aligned + 4ul) : ((crosses && p1 != 0ul) ? p1 + 4ul : 0ul);
        first = p1 != 0ul ? W32(p1).v : 0u;
        second = (crosses && p2 != 0ul) ? W32(p2).v : 0u;
    }
    uint merged = (first >> (byte << 3)) | (second << (((4u - byte) & 3u) << 3));
    return bits == 32u ? merged : (merged & (bits == 8u ? 0xffu : 0xffffu));
}
// (glc / dlc: coherent and volatile, as the emulator's coherent variant)
uint kdma_load32c(uint64_t a) {
    uint64_t dev = kdma_dev(kdma_page(a));
    uint v = 0u;
    if (dev != 0ul) v = C32(dev + (a & 0x3ffful)).v;
    return v;
}
// A buffer access through a V# the program holds as four numbers (the emulator's indirect buffer): word 0 and the
// low 16 bits of word 1: base; word 1 [29:16] stride, [31] swizzle (with a stride); word 2: records; word 3 [18:12]
// format (0: no access), [22:21] index stride, [23] add the thread's lane to the index, [29:28] bounds mode.
struct KDmaBuf {
    uint64_t addr; uint off; uint stride; uint records; uint rawrec; uint mode;
    bool swz; bool valid; bool idx_ok; bool s_ok; bool rawidx_ok;
};
KDmaBuf kdma_buf(uint w0, uint w1, uint w2, uint w3, uint index, uint offset, uint soffset) {
    KDmaBuf b;
    b.stride = (w1 >> 16) & 0x3fffu;
    bool stride_ = b.stride != 0u, swzbit_ = (w1 >> 31) != 0u;
    b.swz = stride_ && swzbit_;
    uint idx = index + mix(0u, LANE0, ((w3 >> 23) & 1u) != 0u);
    uint sh = ((w3 >> 21) & 3u) + 3u, n = 1u << sh;
    uint plain_ = idx * b.stride + offset;
    uint swizzled_ = ((idx >> sh) * b.stride + (offset & ~3u)) * n + ((idx & (n - 1u)) << 2) + (offset & 3u);
    uint rel = mix(plain_, swizzled_, b.swz);
    b.addr = packUint2x32(uvec2(w0, w1 & 0xffffu)) + uint64_t(rel + soffset);
    b.off = offset;
    b.records = w2;
    b.rawrec = w2 - soffset;
    b.mode = (w3 >> 28) & 3u;
    b.valid = ((w3 >> 12) & 0x7fu) != 0u;
    b.idx_ok = idx < w2;
    b.s_ok = soffset <= w2;
    b.rawidx_ok = idx < b.rawrec;
    return b;
}
bool kdma_payload(uint size, uint offset, uint bytes) {
    bool fits_ = size >= bytes, inside_ = offset <= size - bytes;
    return fits_ && inside_;
}
// are `bytes` bytes at displacement `disp` of the access inside the buffer, by the descriptor's bounds mode
bool kdma_in(KDmaBuf b, uint disp, uint bytes, bool formatted) {
    uint o = b.off + disp;
    bool element_ = kdma_payload(b.stride, o, bytes), below_ = o < b.stride, whole_ = kdma_payload(b.rawrec, o, bytes);
    bool record_ = mix(below_, element_, formatted);
    bool structured = b.idx_ok && record_;
    bool swizzled_ = b.rawidx_ok && element_;
    bool rawpick_ = mix(whole_, swizzled_, b.swz);
    bool raw = b.s_ok && rawpick_;
    bool any_ = b.records != 0u;
    return mix(mix(mix(raw, any_, b.mode == 2u), b.idx_ok, b.mode == 1u), structured, b.mode == 0u);
}
// The accesses, one function each (they stay functions in the module: spvnoinline.py; the emulator's module has
// one per kind of load too). n dwords of a raw load:
uvec4 kdma_load_dwords(uint w0, uint w1, uint w2, uint w3, uint index, uint offset, uint soffset, uint n) {
    KDmaBuf b = kdma_buf(w0, w1, w2, w3, index, offset, soffset);
    uvec4 r = uvec4(0u);
    uint64_t a = b.addr & ~3ul;
    // which of the n dwords are inside the buffer (kdmalean1: the page of a load is looked up once)
    bool i0_ = kdma_in(b, 0u, 4u, false), i1_ = kdma_in(b, 4u, 4u, false), i2_ = kdma_in(b, 8u, 4u, false),
         i3_ = kdma_in(b, 12u, 4u, false);
    bool n0_ = n > 0u, n1_ = n > 1u, n2_ = n > 2u, n3_ = n > 3u;
    bool v0_ = b.valid && n0_, v1_ = b.valid && n1_, v2_ = b.valid && n2_, v3_ = b.valid && n3_;
    bvec4 in_ = bvec4(v0_ && i0_, v1_ && i1_, v2_ && i2_, v3_ && i3_);
    if ((uint(a) & 0x3fffu) + 4u * n <= 0x4000u) {
        // all dwords on one 16 KiB page: one page-table read, the marks once (they are ORs: the same bitmap)
        if (any(in_)) {
            uint64_t dev = kdma_dev(kdma_page(a));
            if (dev != 0ul) {
                uint64_t q = dev + (a & 0x3ffful);
                if (in_.x) r.x = W32(q).v;
                if (in_.y) r.y = W32(q + 4ul).v;
                if (in_.z) r.z = W32(q + 8ul).v;
                if (in_.w) r.w = W32(q + 12ul).v;
            }
        }
    } else {
        // the dwords cross a page: each one looked up on its own, as before (no loop and no indexed local: the
        // result and the flags stay values, not stack variables)
        if (in_.x) r.x = kdma_load32(a);
        if (in_.y) r.y = kdma_load32(a + 4ul);
        if (in_.z) r.z = kdma_load32(a + 8ul);
        if (in_.w) r.w = kdma_load32(a + 12ul);
    }
    return r;
}
uvec4 kdma_load_dwords_c(uint w0, uint w1, uint w2, uint w3, uint index, uint offset, uint soffset, uint n) {
    KDmaBuf b = kdma_buf(w0, w1, w2, w3, index, offset, soffset);
    uvec4 r = uvec4(0u);
    uint64_t a = b.addr & ~3ul;
    // which of the n dwords are inside the buffer (kdmalean1: the page of a load is looked up once)
    bool i0_ = kdma_in(b, 0u, 4u, false), i1_ = kdma_in(b, 4u, 4u, false), i2_ = kdma_in(b, 8u, 4u, false),
         i3_ = kdma_in(b, 12u, 4u, false);
    bool n0_ = n > 0u, n1_ = n > 1u, n2_ = n > 2u, n3_ = n > 3u;
    bool v0_ = b.valid && n0_, v1_ = b.valid && n1_, v2_ = b.valid && n2_, v3_ = b.valid && n3_;
    bvec4 in_ = bvec4(v0_ && i0_, v1_ && i1_, v2_ && i2_, v3_ && i3_);
    if ((uint(a) & 0x3fffu) + 4u * n <= 0x4000u) {
        // all dwords on one 16 KiB page: one page-table read, the marks once (they are ORs: the same bitmap)
        if (any(in_)) {
            uint64_t dev = kdma_dev(kdma_page(a));
            if (dev != 0ul) {
                uint64_t q = dev + (a & 0x3ffful);
                if (in_.x) r.x = C32(q).v;
                if (in_.y) r.y = C32(q + 4ul).v;
                if (in_.z) r.z = C32(q + 8ul).v;
                if (in_.w) r.w = C32(q + 12ul).v;
            }
        }
    } else {
        // the dwords cross a page: each one looked up on its own, as before (no loop and no indexed local: the
        // result and the flags stay values, not stack variables)
        if (in_.x) r.x = kdma_load32c(a);
        if (in_.y) r.y = kdma_load32c(a + 4ul);
        if (in_.z) r.z = kdma_load32c(a + 8ul);
        if (in_.w) r.w = kdma_load32c(a + 12ul);
    }
    return r;
}
// 8 or 16 bits: the dword that holds them, then the byte (word) the address names
uint kdma_load_sub(uint w0, uint w1, uint w2, uint w3, uint index, uint offset, uint soffset, uint bits) {
    KDmaBuf b = kdma_buf(w0, w1, w2, w3, index, offset, soffset);
    bool in_ = kdma_in(b, 0u, bits >> 3, false);
    bool ok_ = b.valid && in_;
    uint v = ok_ ? kdma_load32(b.addr & ~3ul) : 0u;
    uint byte = uint(b.addr) & (bits == 8u ? 3u : 2u);
    return bitfieldExtract(v, int(byte << 3), int(bits));
}
// s_buffer_load through such a V#: `reg` the offset operand, `c` the constant part of this dword (both lose their
// two low bits); inside while the dword ends at or before max(stride, 1) x records
uint kdma_sbuf_load32(uint w0, uint w1, uint w2, uint reg, uint c) {
    uint64_t size = uint64_t(max((w1 >> 16) & 0x3fffu, 1u)) * uint64_t(w2);
    uint64_t off = uint64_t(reg & ~3u) + uint64_t(c);
    return off + 4ul <= size ? kdma_load32(packUint2x32(uvec2(w0 & ~3u, w1 & 0xffffu)) + off) : 0u;
}
// formatted loads through such a V#: the descriptor's format, decoded at run time
KYTY_FORMAT_TABLES
// 11- and 10-bit unsigned floats (5 exponent bits, 6 or 5 mantissa bits) as f32 bits
uint kdma_ufloat(uint raw, uint mbits) {
    uint mantissa = raw & ((1u << mbits) - 1u), exponent = (raw >> mbits) & 0x1fu;
    uint m32 = mantissa << (23u - mbits);
    float normal = uintBitsToFloat(((exponent + 112u) << 23) | m32);
    float special = uintBitsToFloat(0x7f800000u | m32);
    float subnormal = float(mantissa) * (mbits == 6u ? 9.5367431640625e-07 : 1.9073486328125e-06);   // 2^(-14 - mbits)
    return floatBitsToUint(mix(mix(normal, subnormal, exponent == 0u), special, exponent == 31u));
}
uint kdma_convert(uint format, uint selector, uint component, uint raw) {
    uint e = KFMT_ENT[((format < 78u ? format : 0u) << 2) + (component < 4u ? component : 0u)];
    uint one_ = mix(0x3f800000u, 1u, ((e >> 18) & 1u) != 0u);
    uint value = mix(0u, one_, selector == 1u);
    if (selector >= 4u) {
        int width = int(e & 63u), offset = int((e >> 6) & 31u);
        uint unsigned_ = bitfieldExtract(raw, offset, width), signed_ = uint(bitfieldExtract(int(raw), offset, width));
        uint x = mix(unsigned_, signed_, ((e >> 11) & 1u) != 0u);
        switch ((e >> 12) & 63u) {
KYTY_FORMAT_CASES
        default: value = x; break;
        }
    }
    return mix(value, 0u, ((e >> 19) & 1u) != 0u);
}
// output component with selector `selector` (3 bits of word 3) of a formatted load
uint kdma_format_component(KDmaBuf b, uint format, uint selector) {
    uvec4 g = KFMT_GEO[format < 78u ? format : 0u];
    uint component = (selector - 4u) % g.y;
    uint64_t address = (b.addr & ~uint64_t(g.w)) + uint64_t(component * g.z);
    bool has_ = g.x != 0u, picked_ = selector >= 4u, in_ = kdma_in(b, 0u, g.x, true);
    bool both_ = has_ && picked_;
    bool ok = both_ && in_;
    uint raw = (ok ? kdma_load32(address & ~3ul) : 0u) >> ((uint(address) & 3u) << 3);
    return kdma_convert(format, selector, component, raw);
}
// n output components of a formatted load: component k by the selector in bits [3k + 2 : 3k] of word 3
// (fmtn1: one function per number of components; the count is a literal where the load stands)
uvec4 kdma_load_format_1u(uint w0, uint w1, uint w2, uint w3, uint index, uint offset, uint soffset) {
    KDmaBuf b = kdma_buf(w0, w1, w2, w3, index, offset, soffset);
    uint f = (w3 >> 12) & 0x7fu;
    uint r0 = kdma_format_component(b, f, w3 & 7u);
    return uvec4(r0, 0u, 0u, 0u);
}
uvec4 kdma_load_format_2u(uint w0, uint w1, uint w2, uint w3, uint index, uint offset, uint soffset) {
    KDmaBuf b = kdma_buf(w0, w1, w2, w3, index, offset, soffset);
    uint f = (w3 >> 12) & 0x7fu;
    uint r0 = kdma_format_component(b, f, w3 & 7u);
    uint r1 = kdma_format_component(b, f, (w3 >> 3) & 7u);
    return uvec4(r0, r1, 0u, 0u);
}
uvec4 kdma_load_format_3u(uint w0, uint w1, uint w2, uint w3, uint index, uint offset, uint soffset) {
    KDmaBuf b = kdma_buf(w0, w1, w2, w3, index, offset, soffset);
    uint f = (w3 >> 12) & 0x7fu;
    uint r0 = kdma_format_component(b, f, w3 & 7u);
    uint r1 = kdma_format_component(b, f, (w3 >> 3) & 7u);
    uint r2 = kdma_format_component(b, f, (w3 >> 6) & 7u);
    return uvec4(r0, r1, r2, 0u);
}
uvec4 kdma_load_format_4u(uint w0, uint w1, uint w2, uint w3, uint index, uint offset, uint soffset) {
    KDmaBuf b = kdma_buf(w0, w1, w2, w3, index, offset, soffset);
    uint f = (w3 >> 12) & 0x7fu;
    uint r0 = kdma_format_component(b, f, w3 & 7u);
    uint r1 = kdma_format_component(b, f, (w3 >> 3) & 7u);
    uint r2 = kdma_format_component(b, f, (w3 >> 6) & 7u);
    uint r3 = kdma_format_component(b, f, (w3 >> 9) & 7u);
    return uvec4(r0, r1, r2, r3);
}
#define kdma_load_format(w0, w1, w2, w3, index, offset, soffset, n) kdma_load_format_##n(w0, w1, w2, w3, index, offset, soffset)
#endif
#if KYTY_BUFFERS
#define MEM32(b) kbuf[(b).buf].d[(b).off >> 2]
#define MEM32C(b) kbuf[(b).buf].d[(b).off >> 2]
uint buf_load32(BufAddr b, int extra) { return kbuf[b.buf].d[(b.off + uint(extra)) >> 2]; }
uint buf_load32_glc(BufAddr b, int extra) { return kbuf[b.buf].d[(b.off + uint(extra)) >> 2]; }
void buf_store32(BufAddr b, int extra, uint v) { kbuf[b.buf].d[(b.off + uint(extra)) >> 2] = v; }
#endif
#if KYTY_FORMATS
// 16- and 8-bit loads and stores go through views of the same binding, as the emulator's modules do
// (StorageBufferElementBits): a store is no read-modify-write of the dword, which another lane's store to the
// neighbouring bytes would race with; and a load reaches the last 16-bit word / the last bytes of a buffer whose size
// is no multiple of four (the dword view ends before them and the read gives 0: an index buffer with an odd number of
// 16-bit indices lost its last index that way, found in game 2026-12-06)
uint buf_load16_at(BufAddr b, int extra) { return uint(kbuf16[b.buf].w[(b.off + uint(extra)) >> 1]); }
uint buf_load16(BufAddr b) { return buf_load16_at(b, 0); }
uint buf_load8_at(BufAddr b, int extra) { return uint(kbuf8[b.buf].b[b.off + uint(extra)]); }
void buf_store16(BufAddr b, uint v) { kbuf16[b.buf].w[b.off >> 1] = uint16_t(v); }
void buf_store8(BufAddr b, uint v) { kbuf8[b.buf].b[b.off] = uint8_t(v); }
KYTY_FORMAT_FUNCTIONS
#endif

"""


def kyty_format_functions(memory):
    """the default memory model's format conversion (buf_store_format, buf_load_format and their helpers), rewritten
    for the module's buffers: a byte offset in the bound buffer instead of a device address"""
    text = memory[memory.index('const uint FORMATS[78]'):]

    def sub(old, new, count=1):
        nonlocal text
        assert text.count(old) == count, (old, text.count(old))
        text = text.replace(old, new)
    sub('    if (n == 0u && pc.counters != 0ul) atomicAdd(Counters(pc.counters).v[1], 1u);\n', '')
    sub('    } else if (n == 0u && pc.counters != 0ul) atomicAdd(Counters(pc.counters).v[1], 1u);\n', '    }\n')
    sub('uint64_t a = ba.dev + uint64_t(k * (bits >> 3));', 'uint a = ba.off + k * (bits >> 3);', 2)
    sub('if (bits == 32u) W32(a).v = raw;', 'if (bits == 32u) kbuf[ba.buf].d[a >> 2] = raw;')
    sub('else if (bits == 16u) W16(a).v = uint16_t(raw);', 'else if (bits == 16u) kbuf16[ba.buf].w[a >> 1] = uint16_t(raw);')
    sub('else W8(a).v = uint8_t(raw);', 'else kbuf8[ba.buf].b[a] = uint8_t(raw);')
    sub('uint raw = ba.ok ? W32(ba.dev).v : 0u;', 'uint raw = ba.ok ? kbuf[ba.buf].d[ba.off >> 2] : 0u;')
    text = text.replace('ba.ok', 'buf_fok(ba, fbytes, fshift)')   # the size check of formatted accesses (the element)
    sub('uint raw = bits == 32u ? W32(a).v : (bits == 16u ? uint(W16(a).v) : uint(W8(a).v));',
        'uint raw = bits == 32u ? kbuf[ba.buf].d[a >> 2] : (bits == 16u ? uint(kbuf16[ba.buf].w[a >> 1]) : '
        'uint(kbuf8[ba.buf].b[a]));')
    # (fmtsel1) loads: read, then pick by the element test - no branch around the reads of a bound buffer
    sub('        uint raw = buf_fok(ba, fbytes, fshift) ? kbuf[ba.buf].d[ba.off >> 2] : 0u;\n',
        '        bool pin_ = buf_fok(ba, fbytes, fshift);\n'
        '        uint praw_ = kbuf[ba.buf].d[ba.off >> 2];\n'
        '        uint raw = mix(0u, praw_, pin_);\n')
    sub('''    if (n > 0u && (fmt < 30u || fmt > 55u) && buf_fok(ba, fbytes, fshift)) {
        c0 = buf_fmt_plain(ba, 0u, bits, type);
        if (n > 1u) c1 = buf_fmt_plain(ba, 1u, bits, type);
        if (n > 2u) c2 = buf_fmt_plain(ba, 2u, bits, type);
        if (n > 3u) c3 = buf_fmt_plain(ba, 3u, bits, type);
    }
''', '''    bool in_ = buf_fok(ba, fbytes, fshift);
    if (n > 0u && (fmt < 30u || fmt > 55u)) {
        c0 = mix(0.0, buf_fmt_plain(ba, 0u, bits, type), in_);
        if (n > 1u) c1 = mix(0.0, buf_fmt_plain(ba, 1u, bits, type), in_);
        if (n > 2u) c2 = mix(0.0, buf_fmt_plain(ba, 2u, bits, type), in_);
        if (n > 3u) c3 = mix(0.0, buf_fmt_plain(ba, 3u, bits, type), in_);
    }
''')
    assert 'W32(' not in text and 'W16(' not in text and 'W8(' not in text and 'pc.' not in text and '.dev' not in text
    return text


KYTY_USE_WORDS = 6291456      # BufferCache::USE_BITMAP_OFFSET / 4: the use bitmap's first word in the fault buffer


def kyty_format_tables():
    """The emulator's buffer formats (BufferFormat.h GetFormatInfo; ids of the guest's buffer format enumeration,
    0 = invalid .. 77) as two GLSL tables and the conversion switch of its run-time format decode:
      KFMT_GEO[f]      (bytes of an element, components (at least 1), bytes of a component (0: bit fields), mask of
                       the element's alignment: min(4, bytes) - 1)
      KFMT_ENT[4f + c] component c: width | bit offset << 6 | signed << 11 | conversion << 12 | integer "one" << 18
                       | unknown << 19"""
    six = ('unorm', 'snorm', 'uscaled', 'sscaled', 'uint', 'sint')
    seven = six + ('float',)
    three = ('uint', 'sint', 'float')
    layouts = [('8', six, 1, 1, [8], [0], False), ('16', seven, 1, 2, [16], [0], False),
               ('8_8', six, 2, 2, [8, 8], [0, 8], False), ('32', three, 1, 4, [32], [0], False),
               ('16_16', seven, 2, 4, [16, 16], [0, 16], False),
               ('11_11_10', seven, 3, 4, [11, 11, 10], [0, 11, 22], True),
               ('10_11_11', seven, 3, 4, [10, 11, 11], [0, 10, 21], True),
               ('2_10_10_10', six, 4, 4, [2, 10, 10, 10], [0, 2, 12, 22], True),
               ('10_10_10_2', six, 4, 4, [10, 10, 10, 2], [0, 10, 20, 30], True),
               ('8_8_8_8', six, 4, 4, [8, 8, 8, 8], [0, 8, 16, 24], False),
               ('32_32', three, 2, 8, [32, 32], [0, 32], False),
               ('16_16_16_16', seven, 4, 8, [16, 16, 16, 16], [0, 16, 32, 48], False),
               ('32_32_32', three, 3, 12, [32, 32, 32], [0, 32, 64], False),
               ('32_32_32_32', three, 4, 16, [32, 32, 32, 32], [0, 32, 64, 96], False)]
    formats = [None]                      # 0: invalid
    for _name, types, count, size, bits, offsets, packed in layouts:
        for t in types:
            formats.append((t, count, size, bits, offsets, packed))
    assert len(formats) == 78
    conversions = []
    geo, ent = [], []
    for f in formats:
        if f is None:
            geo.append((0, 1, 0, 0))
            ent += [1 << 19] * 4
            continue
        t, count, size, bits, offsets, packed = f
        geo.append((size, max(1, count), 0 if packed else bits[0] // 8, min(4, size) - 1))
        for c in range(4):
            source = c if packed and c < count else 0
            b = bits[source]
            key = (t, b if t in ('unorm', 'snorm', 'float') else 0)
            if key not in conversions:
                conversions.append(key)
            width = b if packed else (32 if b == 32 else 8 if b == 8 else 16)
            ent.append(width | ((offsets[source] if packed else 0) << 6) |
                       ((1 if t in ('sint', 'snorm', 'sscaled') else 0) << 11) | (conversions.index(key) << 12) |
                       ((1 if t in ('uint', 'sint') else 0) << 18))
    cases = []
    for k, (t, b) in enumerate(conversions):
        if t in ('uint', 'sint'):
            e = 'x'
        elif t == 'uscaled':
            e = 'floatBitsToUint(float(x))'
        elif t == 'sscaled':
            e = 'floatBitsToUint(float(int(x)))'
        elif t == 'unorm':
            e = 'floatBitsToUint(float(x) / %d.0)' % ((1 << b) - 1)
        elif t == 'snorm':
            e = 'floatBitsToUint(max(float(int(x)) / %d.0, -1.0))' % ((1 << (b - 1)) - 1)
        elif b == 32:
            e = 'x'
        elif b == 16:
            e = 'floatBitsToUint(unpackHalf2x16(x).x)'
        else:
            e = 'kdma_ufloat(x, %du)' % (6 if b == 11 else 5)
        cases.append('        case %du: value = %s; break;' % (k, e))
    return ('const uvec4 KFMT_GEO[78] = uvec4[78](%s);\nconst uint KFMT_ENT[312] = uint[312](%s);' % (
        ', '.join('uvec4(%du, %du, %du, %du)' % g for g in geo), ', '.join('0x%xu' % e for e in ent)),
        '\n'.join(cases))


def kyty_declarations(record, formats=False, dma=False):
    """the bindings of the emulator module that the translation uses (kyty_if.Record)"""
    out = ['// the emulator module\'s interface: shader data in the push constants, its buffers, its flattened scalar words',
           'layout(push_constant) uniform Push { uint w[32]; } pc;']
    if 'Buffers' in record.bindings:
        binding, count = record.bindings['Buffers']
        out.append('layout(set = 0, binding = %d) coherent buffer KBuf { uint d[]; } kbuf[%d];' % (binding, count))
        if formats:
            # the same buffers as 16- and 8-bit arrays (formatted loads and stores, 16- and 8-bit stores)
            out.append('layout(set = 0, binding = %d) coherent buffer KBuf16 { uint16_t w[]; } kbuf16[%d];' % (binding, count))
            out.append('layout(set = 0, binding = %d) coherent buffer KBuf8 { uint8_t b[]; } kbuf8[%d];' % (binding, count))
    if 'FlattenedSrt' in record.bindings:
        if record.flat_uniform:
            # 4096 packed dwords; declared as vectors so the block needs no scalar layout (word k = v[k >> 2][k & 3])
            out.append('layout(std140, set = 0, binding = %d) uniform KFlat { uvec4 v[1024]; } kflat;' %
                       record.bindings['FlattenedSrt'][0])
        else:
            # the module has the block as a storage buffer: the descriptor type must be the same
            out.append('layout(std430, set = 0, binding = %d) readonly buffer KFlat { uint w[]; } kflat;' %
                       record.bindings['FlattenedSrt'][0])
    if 'UniformBuffers' in record.bindings:
        # constant buffers the module binds as uniform buffers (64 KiB each; vectors for the same reason)
        binding, count = record.bindings['UniformBuffers']
        out.append('layout(std140, set = 0, binding = %d) uniform KUbo { uvec4 v[4096]; } kubo[%d];' % (binding, count))
    if record.push_start < 0 and 'ShaderData' in record.bindings:
        out.append('layout(set = 0, binding = %d) readonly buffer KData { uint d[]; } kdata;' %
                   record.bindings['ShaderData'][0])
    if dma:
        # the page table and the fault buffer (fault bitmap, use bitmap), for reads by guest address
        out.append('layout(std430, set = 0, binding = %d) readonly buffer KPages { uint64_t e[]; } kpages;' %
                   record.bindings['BdaPagetable'][0])
        out.append('layout(std430, set = 0, binding = %d) coherent buffer KMarks { uint w[]; } kmarks;' %
                   record.bindings['FaultBuffer'][0])
    return '\n'.join(out)


# Kyty's graphics plug-in (pipeline/graphicsTranslated.h): push-constant bytes 128..255 of a draw with a translated
# stage; Kyty's own push data stays in bytes 0..127 (not used by the translations)
GRAPHICS_PUSH = r"""// Kyty's guest memory model (BufferCache) as in the compute translations: the BDA page table, the fault buffer
layout(push_constant) uniform Push {
    layout(offset = 128) uint64_t pages;   // BDA page table
    uint64_t faults;                        // fault buffer
    uint64_t user_slot;                     // dwords [0, 32): geometry-stage user SGPRs, [32, 64): pixel-stage ones
    uint     use_words;                     // dword offset of the use bitmap in the fault buffer
    uint     geometry_user_count;
    uint     pixel_user_count;
    uint     flags;                         // bit 0: geometry stage translated, bit 1: pixel stage translated
    uint     geometry_user[10];             // the first user SGPRs of each stage, inline (bytes 168..207)
    uint     pixel_user[8];                 // (bytes 208..239)
    uint64_t pixel_scalars;                 // ScalarTable of the pixel stage's s_load chains (.reach; 0 = none)
    uint64_t geometry_scalars;              // ScalarTable of the geometry stage
} pc;
uint64_t GFX_COUNTERS = 0ul;   // no debug counters or probes in graphics stages
uint GFX_DEBUG = 0u;"""


# One guest lane per thread with EXACT wave semantics: a guest wave of 64 lanes is two warps (subgroups 2w and 2w + 1 of
# the workgroup, thread number = subgroup * 32 + lane in the subgroup: the numbering the emulator's own split modules
# use, which does not rely on how the driver maps local invocation indices to subgroups). Everything inside a half is
# a subgroup operation; a value that crosses the halves (a 64-bit lane mask as a number, a lane read, a branch decided
# for the wave) is published by one thread of each half in workgroup memory and read behind one barrier. Two slot
# sets alternate, so a thread that is ahead cannot overwrite what another thread of its wave still reads.
EXACT_WAVE = r'''
// ---------------------------------------------------------------- wave operations (one guest wave = two warps, exact)
shared uint XS[XS_SLOTS];
uint XPH = 0u;              // exchange phase (0 / 1)
uint TID, HALF, WAVEX;      // thread number in the workgroup, half of its wave (0 / 1), wave of the workgroup
uint xslot(uint hf, uint k) { return ((WAVEX * 2u + XPH) * 2u + hf) * 4u + k; }
void wave_sync() { barrier(); }
// the wave's 64-bit mask of a per-lane condition
uvec2 wave_ballot2(bool c0, bool c1) {
    uint b = subgroupBallot(c0).x;
    if (gl_SubgroupInvocationID == 0u) XS[xslot(HALF, 0u)] = b;
    barrier();
    uvec2 r = uvec2(XS[xslot(0u, 0u)], XS[xslot(1u, 0u)]);
    XPH ^= 1u;
    return r;
}
bool wave_any(bool b) {
    bool a = subgroupAny(b);
    if (gl_SubgroupInvocationID == 0u) XS[xslot(HALF, 0u)] = a ? 1u : 0u;
    barrier();
    bool r = (XS[xslot(0u, 0u)] | XS[xslot(1u, 0u)]) != 0u;
    XPH ^= 1u;
    return r;
}
// a value that is the same for the lanes of each half: (lower half's, upper half's)
uvec2 wave_halves(uint x) {
    if (gl_SubgroupInvocationID == 0u) XS[xslot(HALF, 0u)] = x;
    barrier();
    uvec2 r = uvec2(XS[xslot(0u, 0u)], XS[xslot(1u, 0u)]);
    XPH ^= 1u;
    return r;
}
// several such values behind one barrier
void wave_halves2(uint a, uint b, out uvec2 ra, out uvec2 rb) {
    if (gl_SubgroupInvocationID == 0u) { XS[xslot(HALF, 0u)] = a; XS[xslot(HALF, 1u)] = b; }
    barrier();
    ra = uvec2(XS[xslot(0u, 0u)], XS[xslot(1u, 0u)]);
    rb = uvec2(XS[xslot(0u, 1u)], XS[xslot(1u, 1u)]);
    XPH ^= 1u;
}
void wave_halves3(uint a, uint b, uint c, out uvec2 ra, out uvec2 rb, out uvec2 rc) {
    if (gl_SubgroupInvocationID == 0u) { XS[xslot(HALF, 0u)] = a; XS[xslot(HALF, 1u)] = b; XS[xslot(HALF, 2u)] = c; }
    barrier();
    ra = uvec2(XS[xslot(0u, 0u)], XS[xslot(1u, 0u)]);
    rb = uvec2(XS[xslot(0u, 1u)], XS[xslot(1u, 1u)]);
    rc = uvec2(XS[xslot(0u, 2u)], XS[xslot(1u, 2u)]);
    XPH ^= 1u;
}
uint wave_readlane2(uint x0, uint x1, uint lane) {
    uint v = subgroupShuffle(x0, lane & 31u);
    if (gl_SubgroupInvocationID == 0u) XS[xslot(HALF, 0u)] = v;
    barrier();
    uint r = XS[xslot((lane >> 5u) & 1u, 0u)];
    XPH ^= 1u;
    return r;
}
uint own_first(uint x0, uint x1) { return x0; }   // readfirstlane of a wave-uniform value, whole wave active
// v_readfirstlane_b32 where lanes may be inactive: the value of the first lane with exec set (lane 0 when none is)
uint wave_readfirst2(uint x0, uint x1) {
    uint b = subgroupBallot(EXB0).x;
    uint first_ = uint(findLSB(b));
    uint v = subgroupShuffle(x0, mix(0u, first_, b != 0u));
    if (gl_SubgroupInvocationID == 0u) { XS[xslot(HALF, 0u)] = b; XS[xslot(HALF, 1u)] = v; }
    barrier();
    uint mask_lo_ = XS[xslot(0u, 0u)], mask_hi_ = XS[xslot(1u, 0u)], value_lo_ = XS[xslot(0u, 1u)], value_hi_ = XS[xslot(1u, 1u)];
    bool in_lo_ = mask_lo_ != 0u, none_hi_ = mask_hi_ == 0u;
    uint r = mix(value_hi_, value_lo_, in_lo_ || none_hi_);
    XPH ^= 1u;
    return r;
}
// v_permlanex16_b32 with both lane selects 0xffffffff: every lane reads lane 15 of the other 16-lane row (same half)
uint permlanex16_ff(uint x) { return subgroupShuffle(x, gl_SubgroupInvocationID < 16u ? 31u : 15u); }
'''


def prelude(threads, lds_dwords, nvgpr, probes=False, stage='cs', kyty=None, lanes=2, kyty_formats=False, exact=False,
            kyty_dma=False):
    text = r'''#version 460
// generated by gcn2glsl.py (SR64 shader-sr): PS5 gfx1013 wave64 compute shader, one guest lane per thread
#define PROBES PROBES_ON
#define GRAPHICS GRAPHICS_ON
// lane bits of the thread: compute runs lane pairs (bit 0 lane j, bit 1 lane j + 32), graphics one lane per invocation
#define LMASK LMASK_BITS
#define SOFT_SIN SOFT_SIN_ON
#define NO_HANDSHAKE NO_HANDSHAKE_ON
#extension GL_EXT_buffer_reference : require
#extension GL_EXT_shader_explicit_arithmetic_types_int64 : require
#extension GL_EXT_shader_explicit_arithmetic_types_int16 : require
#extension GL_EXT_shader_explicit_arithmetic_types_int8 : require
#extension GL_EXT_shader_explicit_arithmetic_types_float16 : require
#extension GL_EXT_samplerless_texture_functions : require
#extension GL_EXT_texture_shadow_lod : require
#extension GL_EXT_shader_image_load_formatted : require
#extension GL_EXT_shader_16bit_storage : require
#extension GL_EXT_shader_8bit_storage : require
#extension GL_KHR_shader_subgroup_basic : require
#extension GL_KHR_shader_subgroup_ballot : require
#extension GL_KHR_shader_subgroup_shuffle : require
#extension GL_KHR_shader_subgroup_shuffle_relative : require
#extension GL_KHR_shader_subgroup_vote : require
ARITHMETIC_EXTENSIONQUAD_EXTENSION


// lane pairs: a host thread runs guest lanes j and j + 32 of its warp's guest wave (one guest wave = one warp)
LOCAL_SIZE_DECL

layout(buffer_reference, std430, buffer_reference_align = 4) buffer W32 { uint v; };
layout(buffer_reference, std430, buffer_reference_align = 2) buffer W16 { uint16_t v; };
layout(buffer_reference, std430, buffer_reference_align = 1) buffer W8 { uint8_t v; };
// scalar loads (s_load, s_buffer_load): read-only for the dispatch, as on the GPU, where the scalar cache does not see
// the dispatch's own vector stores; lets the compiler reuse and hoist descriptor/table loads
layout(buffer_reference, std430, buffer_reference_align = 4) readonly restrict buffer RO32 { uint v; };
// glc / dlc loads (the guest bypasses the non-coherent caches: spin and compare-swap loops read what other waves'
// atomics wrote): coherent, and volatile so the compiler neither hoists nor merges them
layout(buffer_reference, std430, buffer_reference_align = 4) coherent volatile buffer C32 { uint v; };
layout(buffer_reference, std430, buffer_reference_align = 4) buffer Counters { uint v[]; };
layout(buffer_reference, std430, buffer_reference_align = 8) readonly restrict buffer BdaTable { uint64_t e[]; };
layout(buffer_reference, std430, buffer_reference_align = 4) coherent buffer Bitmap { uint w[]; };
layout(buffer_reference, std430, buffer_reference_align = 4) readonly restrict buffer UserTable { uint v[]; };
layout(buffer_reference, std430, buffer_reference_align = 4) readonly restrict buffer WgMap { uint v[]; };
// CPU snapshot of the tables the scalar loads read (the emulator resolves the s_load chains of the dispatch on the
// CPU, as its own shader translation does): guest range [lo, lo + size) at device address dev; entry k is reach node k
// (gcn2glsl.scalar_reach), size 0 when the node's memory is read through the page table (GPU-written or large)
struct ScalarRange { uint64_t lo; uint64_t dev; uint size; uint pad0; uint64_t pad1; };
layout(buffer_reference, std430, buffer_reference_align = 8) readonly restrict buffer ScalarTable {
    uint count; uint pad0; uint64_t pad1; ScalarRange e[];
};

PUSH_BLOCK

const uint64_t EXTENDED_BASE = 0x080000000000ul;
const uint64_t LOWER_SIZE    = 0x010000000000ul;
const uint     NUM_PAGES     = 0x6000000u;      // (2^40 + 512 GB) >> 14

#if !GRAPHICS
shared uint LDS[LDS_DWORDS];
#endif
uint EXM;           // exec of the thread's two lanes: bit 0 lane j, bit 1 lane j + 32
#define EXB0 ((EXM & 1u) != 0u)
#define EXB1 ((EXM & 2u) != 0u)
bool SCC;
uint LANE0, LANE1;  // the thread's guest lanes in the wave (j, j + 32)
uint FAULT_PAGE;    // one missing page per thread, recorded at the end (NUM_PAGES = none)
uint PROBE_N;       // probed scalar loads so far (workgroup 0, thread 0)
uint64_t SCALARS;   // ScalarTable of this workgroup's guest dispatch

// ---------------------------------------------------------------- guest memory
uint guest_page(uint64_t a) {
    uint64_t packed = a >= EXTENDED_BASE ? a - (EXTENDED_BASE - LOWER_SIZE) : a;
    uint64_t page = packed >> 14;
    return page < uint64_t(NUM_PAGES) ? uint(page) : NUM_PAGES;
}
// guest address -> device address (0 when the page is not cached); free of side effects so the compiler can reuse
// translations; the missing page is kept in FAULT_PAGE
uint64_t xlate(uint64_t a) {
    uint page = guest_page(a);
    uint64_t base = page < NUM_PAGES ? BdaTable(pc.pages).e[page] : 0ul;
    FAULT_PAGE = (base == 0ul && page < NUM_PAGES) ? page : FAULT_PAGE;
    return base == 0ul ? 0ul : base + (a & 0x3ffful);
}
// as xlate, for device address (DMA) accesses: also marks the page as used, as Kyty's own DMA loads do, so the
// buffer cache keeps it
uint64_t xlate_dma(uint64_t a) {
    uint64_t d = xlate(a);
    if (d != 0ul) {
        uint page = guest_page(a);
        Bitmap b = Bitmap(pc.faults);
        uint word = pc.use_words + (page >> 5), bit = 1u << (page & 31u);
        if ((b.w[word] & bit) == 0u) atomicOr(b.w[word], bit);
    }
    return d;
}
// probes (pc.debug): counters[3] buffer stores of active lanes, [4] of them dropped (bounds or no page), [5] threads
// with a missing page, [16 + 3 i] address lo/hi and first dword of the i-th scalar load of workgroup 0 thread 0
void probe_sload(uint64_t a, uint v) {
#if PROBES
    if (pc.debug != 0u && gl_WorkGroupID.x == 0u && gl_LocalInvocationIndex == 0u && pc.counters != 0ul) {
        uint i = PROBE_N++;
        if (i < 24u) {
            Counters c = Counters(pc.counters);
            c.v[16u + 3u * i] = uint(a);
            c.v[17u + 3u * i] = uint(a >> 32);
            c.v[18u + 3u * i] = v;
        }
    }
#endif
}
void record_faults() {
    if (pc.debug != 0u && pc.counters != 0ul && FAULT_PAGE < NUM_PAGES) atomicAdd(Counters(pc.counters).v[5], 1u);
    if (FAULT_PAGE < NUM_PAGES) atomicOr(Bitmap(pc.faults).w[FAULT_PAGE >> 5], 1u << (FAULT_PAGE & 31u));
}
#if GRAPHICS
// branchless (uniform loads): a missing page reads a valid dummy address (the page table) and yields 0
uint sld32(uint64_t d) { uint v = RO32(d != 0ul ? d : pc.pages).v; return d != 0ul ? v : 0u; }
#else
uint sld32(uint64_t d) { return d == 0ul ? 0u : RO32(d).v; }
#endif
// a 64-bit value the same in every invocation of the subgroup, as the compiler should see it
uint64_t uniform64(uint64_t x) {
    return packUint2x32(uvec2(subgroupBroadcastFirst(uint(x)), subgroupBroadcastFirst(uint(x >> 32))));
}
// scalar load address: the CPU snapshot when it holds [a, a + bytes), else the page table
uint64_t sxlate(uint64_t a, uint bytes) {
    if (SCALARS != 0ul) {
        ScalarTable t = ScalarTable(SCALARS);
        uint n = min(t.count, 32u);
        for (uint i = 0u; i < n; i++) {
            uint64_t lo = t.e[i].lo;
            if (a >= lo && a - lo + uint64_t(bytes) <= uint64_t(t.e[i].size)) return t.e[i].dev + (a - lo);
        }
    }
    return xlate(a);
}
// an s_load through reach node k: the node's snapshot entry when it holds [a, a + bytes) (no search: the hot loops
// issue dozens of scalar loads per iteration), the page table for a node without a snapshot; an address outside the
// node's range (a chain the analysis followed in program order, changed in a loop) searches every snapshot
uint64_t sxlate_k(uint k, uint64_t a, uint bytes) {
    if (SCALARS != 0ul) {
        ScalarTable t = ScalarTable(SCALARS);
        if (k < t.count) {
            uint size = t.e[k].size;
            if (size == 0u) return xlate(a);
            uint64_t lo = t.e[k].lo;
            if (a >= lo && a - lo + uint64_t(bytes) <= uint64_t(size)) return t.e[k].dev + (a - lo);
        }
    }
    return sxlate(a, bytes);
}
// the device address of an s_buffer_load V#'s range, one translation per V# shared by its loads: the snapshot of the
// V#'s reach node k (k < 0: none) when it is this V#'s range, else the page table (one device buffer holds the range)
uint64_t sbuf_xlate(int k, uint w0, uint w1) {
    uint64_t base = packUint2x32(uvec2(w0, w1 & 0xffffu));
    if (k >= 0 && SCALARS != 0ul) {
        ScalarTable t = ScalarTable(SCALARS);
        if (uint(k) < t.count && t.e[k].size != 0u && t.e[k].lo == base) return t.e[k].dev;
    }
    return xlate(base);
}
uint ldd32(uint64_t d) { return d == 0ul ? 0u : W32(d).v; }
uint ldd16(uint64_t d) { return d == 0ul ? 0u : uint(W16(d).v); }
uint ldd8(uint64_t d) { return d == 0ul ? 0u : uint(W8(d).v); }
void std32(uint64_t d, uint v) { if (d != 0ul) W32(d).v = v; }
void std16(uint64_t d, uint v) { if (d != 0ul) W16(d).v = uint16_t(v); }

// V# (buffer descriptor): base 48 bits, stride 14 bits, num_records, word 3 (dst_sel, format); one translation per
// instruction (a buffer access stays inside one device buffer)
struct BufAddr { uint64_t dev; bool ok; uint w1; uint w3; };
void probe_store(BufAddr b) {
#if PROBES
    if (pc.debug != 0u && pc.counters != 0ul) {
        Counters c = Counters(pc.counters);
        atomicAdd(c.v[3], 1u);
        if (!b.ok) atomicAdd(c.v[4], 1u);
        if ((b.w1 >> 30) != 0u || ((b.w3 >> 23) & 1u) != 0u) atomicAdd(c.v[6], 1u);   // swizzled / ADD_TID
        c.v[8] = b.w1;
        c.v[9] = b.w3;
    }
#endif
}
BufAddr buf_addr(uint w0, uint w1, uint w2, uint w3, uint index, uint offset) {
    uint64_t base = packUint2x32(uvec2(w0, w1 & 0xffffu));
    uint stride = (w1 >> 16) & 0x3fffu;
    BufAddr r;
    // the descriptor's base is translated (one device buffer holds the whole guest buffer): one translation per
    // descriptor, shared by all accesses through it
    uint64_t dbase = xlate(base);
    r.ok = (stride != 0u ? index < w2 : offset < w2) && dbase != 0ul;
    r.dev = dbase + uint64_t(stride * index + offset);
    r.w1 = w1;
    r.w3 = w3;
    return r;
}
// the dword at a buffer address (atomics, compare-swap loops)
#define MEM32(b) W32((b).dev).v
#define MEM32C(b) C32((b).dev).v
uint buf_load32(BufAddr b, int extra) { return b.ok ? W32(b.dev + uint64_t(extra)).v : 0u; }
const uint LOOP_LIMIT = 65536u;     // translated loops end after this many iterations (no GPU hang)
uint buf_load32_glc(BufAddr b, int extra) { return b.ok ? C32(b.dev + uint64_t(extra)).v : 0u; }
uint buf_load16(BufAddr b) { return b.ok ? uint(W16(b.dev).v) : 0u; }
uint buf_load16_at(BufAddr b, int extra) { return b.ok ? uint(W16(b.dev + uint64_t(extra)).v) : 0u; }
uint buf_load8_at(BufAddr b, int extra) { return b.ok ? uint(W8(b.dev + uint64_t(extra)).v) : 0u; }
void buf_store32(BufAddr b, int extra, uint v) { if (b.ok) W32(b.dev + uint64_t(extra)).v = v; }
void buf_store16(BufAddr b, uint v) { if (b.ok) W16(b.dev).v = uint16_t(v); }
void buf_store8(BufAddr b, uint v) { if (b.ok) W8(b.dev).v = uint8_t(v); }
const uint FORMATS[78] = uint[78](FORMAT_TABLE);
// UNORM / SNORM conversion as the emulator's NormalizeFormatComponent: the integer as a float, divided by the
// constant 2^n - 1 (2^(n-1) - 1): one division by a constant per width, not marked NoContraction, so the device
// compiles it as it compiles the emulator module's (a division by a constant may become a multiply by its inverse)
// (a switch: one division runs)
float unorm_exact(uint raw, uint bits) {
    float x = float(raw);
    switch (bits) {
    case 8u: return x / 255.0;
    case 16u: return x / 65535.0;
    case 10u: return x / 1023.0;
    case 11u: return x / 2047.0;
    case 2u: return x / 3.0;
    default: return x / 4294967295.0;
    }
}
float snorm_exact(int sraw, uint bits) {
    float x = float(sraw);
    switch (bits) {
    case 8u: return x / 127.0;
    case 16u: return x / 32767.0;
    case 10u: return x / 511.0;
    case 11u: return x / 1023.0;
    case 2u: return x / 1.0;
    default: return x / 2147483647.0;
    }
}
// buffer_store_format_*: the V#'s data / number format applied to the store data (the VGPRs' bits: floats for the
// float and normalized formats, integers for the integer ones), components beyond the format's are dropped
// (the emulator's StoreFormattedPrepared / EncodeFormattedStoreComponent: EVERY component of the format is written,
// one the instruction does not give is 0; a signed integer saturates to the component's range; d16: the data is two
// 16-bit values per dword - integers as they are, the others halves that become floats first)
void buf_fmt_store1(BufAddr ba, uint k, uint x, uint bits, uint type, bool d16) {
    uint64_t a = ba.dev + uint64_t(k * (bits >> 3));
    if (d16) {
        if (type == 5u) x &= 0xffffu;
        else if (type == 6u) x = uint(bitfieldExtract(int(x), 0, 16));
        else x = floatBitsToUint(unpackHalf2x16(x & 0xffffu).x);
    }
    float f = uintBitsToFloat(x);
    uint mask = bits == 32u ? 0xffffffffu : (1u << bits) - 1u;
    uint raw;
    if (type == 0u) raw = bits == 32u ? x : (packHalf2x16(vec2(f, 0.0)) & 0xffffu);
    else if (type == 1u) raw = uint(roundEven(clamp(isnan(f) ? 0.0 : f, 0.0, 1.0) * float(mask)));
    else if (type == 2u) {
        float maxs = bits == 32u ? 2147483647.0 : float((1u << (bits - 1u)) - 1u);
        raw = uint(int(roundEven(clamp(isnan(f) ? 0.0 : f, -1.0, 1.0) * maxs))) & mask;
    } else if (type == 6u && bits < 32u) {
        int top = int(mask >> 1);
        raw = uint(clamp(int(x), -top - 1, top)) & mask;
    } else raw = x & mask;
    if (bits == 32u) W32(a).v = raw;
    else if (bits == 16u) W16(a).v = uint16_t(raw);
    else W8(a).v = uint8_t(raw);
}
// (fmtline1: straight code over the components, no loop: component k of the format is written when k < n; its data
// is the instruction's component k when that exists (d16: two 16-bit values per dword), else 0)
void buf_store_format(BufAddr ba, uvec4 data, uint ncomp, bool d16) {
    uint fmt = (ba.w3 >> 12) & 0x7fu;
    uint info = fmt < 78u ? FORMATS[fmt] : 0u;
    uint n = info & 7u, bits = (info >> 3) & 63u, type = info >> 9;
    uint fbytes = n * (bits >> 3);                                       // the element's size
    uint fshift = bits == 8u ? 0u : (bits == 16u ? 1u : 2u);
    if (n == 0u && pc.counters != 0ul) atomicAdd(Counters(pc.counters).v[1], 1u);
    if (n > 0u && ba.ok) {
        buf_fmt_store1(ba, 0u, ncomp > 0u ? data.x : 0u, bits, type, d16);
        if (n > 1u) buf_fmt_store1(ba, 1u, ncomp > 1u ? (d16 ? data.x >> 16 : data.y) : 0u, bits, type, d16);
        if (n > 2u) buf_fmt_store1(ba, 2u, ncomp > 2u ? (d16 ? data.y : data.z) : 0u, bits, type, d16);
        if (n > 3u) buf_fmt_store1(ba, 3u, ncomp > 3u ? (d16 ? data.y >> 16 : data.w) : 0u, bits, type, d16);
    }
}
// unsigned small floats of the packed float formats: 5-bit exponent, 6 (11-bit) or 5 (10-bit) mantissa bits
// (the emulator's EmitUFloatToF32Bits: bits, no exp2; a NaN keeps its mantissa)
float small_float(uint x, uint mbits) {
    uint mantissa = x & ((1u << mbits) - 1u), exponent = (x >> mbits) & 0x1fu;
    uint m32 = mantissa << (23u - mbits);
    float normal = uintBitsToFloat(((exponent + 112u) << 23) | m32);
    float special = uintBitsToFloat(0x7f800000u | m32);
    float subnormal = float(mantissa) * (mbits == 6u ? 9.5367431640625e-07 : 1.9073486328125e-06);   // 2^(-14 - mbits)
    return mix(mix(normal, subnormal, exponent == 0u), special, exponent == 31u);
}
// (fmtline1) one component of a packed format: the bit field (offset bo, b bits) of the dword as a float
float buf_fmt_packed(uint raw, uint bo, uint b, uint type) {
    uint x = bitfieldExtract(raw, int(bo), int(b));
    int sx = bitfieldExtract(int(raw), int(bo), int(b));
    float val;
    if (type == 0u) val = small_float(x, b - 5u);
    else if (type == 1u) val = unorm_exact(x, b);
    else if (type == 2u) val = max(snorm_exact(sx, b), -1.0);
    else if (type == 3u) val = float(x);
    else if (type == 4u) val = float(sx);
    else if (type == 5u) val = uintBitsToFloat(x);
    else val = uintBitsToFloat(uint(sx));
    return val;
}
// (fmtline1) component k of a plain format: its bits from the buffer, as a float
float buf_fmt_plain(BufAddr ba, uint k, uint bits, uint type) {
    uint64_t a = ba.dev + uint64_t(k * (bits >> 3));
    uint raw = bits == 32u ? W32(a).v : (bits == 16u ? uint(W16(a).v) : uint(W8(a).v));
    int sraw = bits == 32u ? int(raw) : bitfieldExtract(int(raw), 0, int(bits));
    float v;
    if (type == 0u) v = bits == 32u ? uintBitsToFloat(raw) : unpackHalf2x16(raw).x;
    else if (type == 1u) v = unorm_exact(raw, bits);
    else if (type == 2u) v = max(snorm_exact(sraw, bits), -1.0);
    else if (type == 3u) v = float(raw);
    else if (type == 4u) v = float(sraw);
    else if (type == 5u) v = uintBitsToFloat(raw);
    else v = uintBitsToFloat(uint(sraw));
    return v;
}
// (fmtline1) dst_sel: 0 -> 0, 1 -> 1, 4..7 -> x..w; a component the format lacks reads 0 (w: 1)
float buf_fmt_pick(uint sel, uint n, float one, float c0, float c1, float c2, float c3) {
    uint i = sel - 4u;
    float c = mix(mix(mix(c3, c2, i == 2u), c1, i == 1u), c0, i == 0u);
    float lacking = mix(0.0, one, sel == 7u);
    float low = mix(0.0, one, sel == 1u);
    return mix(low, mix(lacking, c, i < n), sel >= 4u);
}
// (fmtline1: straight code, no loop over the components and no local array - with a format that is known where the
// load stands, as it is for a bound buffer, this folds to that format's loads and conversions)
vec4 buf_load_format(BufAddr ba) {
    uint fmt = (ba.w3 >> 12) & 0x7fu;
    uint info = fmt < 78u ? FORMATS[fmt] : 0u;
    uint n = info & 7u, bits = (info >> 3) & 63u, type = info >> 9;
    uint fbytes = (fmt >= 30u && fmt <= 55u) ? 4u : n * (bits >> 3);      // the element's size
    uint fshift = (fmt >= 30u && fmt <= 55u) ? 2u : (bits == 8u ? 0u : (bits == 16u ? 1u : 2u));
    float c0 = 0.0, c1 = 0.0, c2 = 0.0, c3 = 0.0;
    if (fmt >= 30u && fmt <= 55u) {
        // packed formats, one dword (Kyty's BufferFormat.h layouts): 11_11_10 x11 y11 z10, 10_11_11 x10 y11 z11,
        // 2_10_10_10 x2 y10 z10 w10, 10_10_10_2 x10 y10 z10 w2 (from bit 0); variants UNorm, SNorm, UScaled, SScaled,
        // UInt, SInt (, Float)
        uint fam = fmt <= 36u ? 0u : (fmt <= 43u ? 1u : (fmt <= 49u ? 2u : 3u));
        uint v = fmt - (fam == 0u ? 30u : (fam == 1u ? 37u : (fam == 2u ? 44u : 50u)));
        type = v == 6u ? 0u : v + 1u;
        uvec4 bw = fam == 0u ? uvec4(11u, 11u, 10u, 0u) : (fam == 1u ? uvec4(10u, 11u, 11u, 0u) :
                   (fam == 2u ? uvec4(2u, 10u, 10u, 10u) : uvec4(10u, 10u, 10u, 2u)));
        uvec4 bo = fam == 0u ? uvec4(0u, 11u, 22u, 0u) : (fam == 1u ? uvec4(0u, 10u, 21u, 0u) :
                   (fam == 2u ? uvec4(0u, 2u, 12u, 22u) : uvec4(0u, 10u, 20u, 30u)));
        n = fam < 2u ? 3u : 4u;
        uint raw = ba.ok ? W32(ba.dev).v : 0u;
        c0 = buf_fmt_packed(raw, bo.x, bw.x, type);
        c1 = buf_fmt_packed(raw, bo.y, bw.y, type);
        c2 = buf_fmt_packed(raw, bo.z, bw.z, type);
        if (n > 3u) c3 = buf_fmt_packed(raw, bo.w, bw.w, type);
    } else if (n == 0u && pc.counters != 0ul) atomicAdd(Counters(pc.counters).v[1], 1u);
    if (n > 0u && (fmt < 30u || fmt > 55u) && ba.ok) {
        c0 = buf_fmt_plain(ba, 0u, bits, type);
        if (n > 1u) c1 = buf_fmt_plain(ba, 1u, bits, type);
        if (n > 2u) c2 = buf_fmt_plain(ba, 2u, bits, type);
        if (n > 3u) c3 = buf_fmt_plain(ba, 3u, bits, type);
    }
    float one = (type == 5u || type == 6u) ? uintBitsToFloat(1u) : 1.0;
    return vec4(buf_fmt_pick(ba.w3 & 7u, n, one, c0, c1, c2, c3), buf_fmt_pick((ba.w3 >> 3) & 7u, n, one, c0, c1, c2, c3),
                buf_fmt_pick((ba.w3 >> 6) & 7u, n, one, c0, c1, c2, c3), buf_fmt_pick((ba.w3 >> 9) & 7u, n, one, c0, c1, c2, c3));
}
// the number type of a buffer format: 0 float, 1 unorm, 2 snorm, 3 uscaled, 4 sscaled, 5 uint, 6 sint
uint buf_format_type(uint fmt) {
    if (fmt >= 30u && fmt <= 55u) {
        uint v = fmt - (fmt <= 36u ? 30u : (fmt <= 43u ? 37u : (fmt <= 49u ? 44u : 50u)));
        return v == 6u ? 0u : v + 1u;
    }
    return (fmt < 78u ? FORMATS[fmt] : 0u) >> 9;
}
// buffer_load_format_d16_*: n components as 16-bit values, two per dword (the emulator's LoadFormattedPrepared with
// 16-bit data): an unsigned integer saturates at 0xffff, a signed one to the 16-bit range, the other formats go
// through PackHalf2x16; a component beyond n is 0
uint buf_fmt_d16(float f, uint type) {
    uint x = floatBitsToUint(f);
    if (type == 5u) return min(x, 0xffffu);
    if (type == 6u) return uint(clamp(int(x), -32768, 32767)) & 0xffffu;
    return packHalf2x16(vec2(f, 0.0)) & 0xffffu;
}
uvec2 buf_load_format_d16(BufAddr ba, uint n) {
    vec4 f = buf_load_format(ba);
    uint type = buf_format_type((ba.w3 >> 12) & 0x7fu);
    // (fmtline1: straight code; a component beyond n is 0)
    uint h0 = 0u, h1 = 0u, h2 = 0u, h3 = 0u;
    if (n > 0u) h0 = buf_fmt_d16(f.x, type);
    if (n > 1u) h1 = buf_fmt_d16(f.y, type);
    if (n > 2u) h2 = buf_fmt_d16(f.z, type);
    if (n > 3u) h3 = buf_fmt_d16(f.w, type);
    return uvec2(h0 | (h1 << 16), h2 | (h3 << 16));
}

// ---------------------------------------------------------------- float helpers with GCN semantics
float fma_unfused(float a, float b, float c) { precise float t = a * b; precise float r = t + c; return r; }
uint med3_u32(uint a, uint b, uint c) { return max(min(a, b), min(max(a, b), c)); }
int med3_i32(int a, int b, int c) { return max(min(a, b), min(max(a, b), c)); }
float fmin_ieee(float a, float b) { return isnan(a) ? b : (isnan(b) ? a : min(a, b)); }
float fmax_ieee(float a, float b) { return isnan(a) ? b : (isnan(b) ? a : max(a, b)); }
// ---- float forms as the emulator emits them (spirvEmitterAlu.cpp / spirvEmitterAluHelpers.cpp; the profile of a GPU
// without native NaN-aware min / max, floats not relaxed). The in-game compare is bit for bit: a form that is equal in
// value on ordinary numbers is not enough, zeros of both signs, NaN operands, infinities and denormals must take the
// same path.
// a denormal is a signed zero (EmitFlushF32DenormToSignedZero): |x| < FLT_MIN gives x * 0
// (mix(a, b, bool) is one OpSelect; a `?:` with an expression as an operand compiles to a branch and a phi)
float flush_denorm(float x) { return mix(x, x * 0.0, abs(x) < uintBitsToFloat(0x00800000u)); }
// v_min_f32 / v_max_f32 (EmitMinMaxF32): rhs NaN -> lhs; both zero -> the OR (min) / AND (max) of the bits; else
// lhs < rhs ? lhs : rhs (min), lhs >= rhs ? lhs : rhs (max)
float fmin_gcn(float a, float b) {
    uint either = floatBitsToUint(a) | floatBitsToUint(b);
    float ordered = mix(b, a, a < b);
    float numeric = mix(ordered, uintBitsToFloat(either), (either & 0x7fffffffu) == 0u);
    return mix(numeric, a, isnan(b));
}
float fmax_gcn(float a, float b) {
    uint ab = floatBitsToUint(a), bb = floatBitsToUint(b);
    float ordered = mix(b, a, a >= b);
    float numeric = mix(ordered, uintBitsToFloat(ab & bb), ((ab | bb) & 0x7fffffffu) == 0u);
    return mix(numeric, a, isnan(b));
}
float fmin3_gcn(float a, float b, float c) { return fmin_gcn(fmin_gcn(a, b), c); }
float fmax3_gcn(float a, float b, float c) { return fmax_gcn(fmax_gcn(a, b), c); }
// v_med3_f32 (EmitFPMedTri32): with any NaN input min(c, min(b, a)) (med3(15.0, NaN, 0.0) = 0.0, not 15.0); else the
// larger of the two inputs that are not the maximum
float med3(float a, float b, float c) {
    float min3 = fmin_gcn(c, fmin_gcn(b, a));
    float max3 = fmax_gcn(fmax_gcn(a, b), c);
    bool a_is_max = max3 == a, b_is_max = max3 == b;
    float x = mix(a, b, a_is_max);
    float y = mix(b, c, a_is_max || b_is_max);
    float median = fmax_gcn(x, y);
    bool nan_a_ = isnan(a), nan_b_ = isnan(b), nan_c_ = isnan(c);
    bool nan_ab_ = nan_a_ || nan_b_;
    return mix(median, min3, nan_ab_ || nan_c_);
}
float rcp_f32(float x) { return 1.0 / flush_denorm(x); }           // v_rcp_f32 (EmitFPRecip32)
float rcp_iflag_f32(float x) { return 1.0 / x; }                   // v_rcp_iflag_f32 (EmitFPRecipIFlag32): no flush
float rsq_f32(float x) { return inversesqrt(flush_denorm(x)); }    // v_rsq_f32 (EmitFPRecipSqrt32)
float sqrt_f32(float x) { return sqrt(flush_denorm(x)); }          // v_sqrt_f32 (EmitFPSqrt)
float log2_f32(float x) { return log2(flush_denorm(x)); }          // v_log_f32 (EmitFPLog2); v_exp_f32 is exp2(x)
// buffer_atomic_fmin / fmax (EmitFloatAtomicReplacement): the new value replaces the old one when neither is a NaN,
// not both are zeros, and its key in the total order of the bits is below (min) / above (max) the old one's
uint fatomic_key(uint b) { return mix(b ^ 0x80000000u, ~b, (b & 0x80000000u) != 0u); }
FRED_HELPERSbool fatomic_unordered(uint old, uint src) {
    bool nan_src_ = (src & 0x7fffffffu) > 0x7f800000u, nan_old_ = (old & 0x7fffffffu) > 0x7f800000u;
    bool zeros_ = ((src | old) & 0x7fffffffu) == 0u;
    bool nan_ = nan_src_ || nan_old_;
    return nan_ || zeros_;
}
uint fatomic_min(uint old, uint src) { bool lt = fatomic_key(src) < fatomic_key(old); return mix(old, src, !fatomic_unordered(old, src) && lt); }
uint fatomic_max(uint old, uint src) { bool gt = fatomic_key(src) > fatomic_key(old); return mix(old, src, !fatomic_unordered(old, src) && gt); }
// ds_min_f32 / ds_max_f32 (EmitDsFloatAtomicReplacement): denormals order as the smallest positive value / as -0, an
// old NaN gives the new value, a new NaN keeps the old one, a signalling NaN comes back quiet
uint fds_key(uint b) {
    uint a = b & 0x7fffffffu, s = b & 0x80000000u;
    uint small = mix(s, 1u, s == 0u && a != 0u);
    return fatomic_key(mix(b, small, a < 0x00800000u));
}
uint fds_replace(uint old, uint src, bool mx) {
    bool on = (old & 0x7fffffffu) > 0x7f800000u, sn = (src & 0x7fffffffu) > 0x7f800000u;
    uint ks = fds_key(src), ko = fds_key(old);
    bool choose = mx ? ks > ko : ks <= ko;
    uint r = mix(old, src, choose);
    r = mix(r, src, on);
    r = mix(r, old, sn);
    r = mix(r, src | 0x00400000u, sn && (src & 0x00400000u) == 0u);
    r = mix(r, old | 0x00400000u, on && (old & 0x00400000u) == 0u);
    return r;
}
// NClamp: GLSL has none. The build (nocontract.py) turns the FClamp of THIS function into it, before the optimiser
// inlines it. Keep the body one clamp().
float nclamp_f32(float x, float lo, float hi) { return clamp(x, lo, hi); }
// the clamp modifier (EmitFPSaturate32): NClamp(x, 0, 1)
float sat_f32(float x) { return nclamp_f32(x, 0.0, 1.0); }
// float -> half float bits as the emulator's ConvertF16F32: PackHalf2x16 of (x, 0), the low half
uint f2h_bits(float x) { return packHalf2x16(vec2(x, 0.0)) & 0xffffu; }
#if SOFT_SIN
// debugging (SHADER_SR_SOFT_SIN=1): a software sin of 2*pi*x from multiplies and adds only, so two compiled shaders
// give bit-identical results (the driver's sin depends on how it optimises the surrounding code)
float sin_rev(float x) {
    float r = x - floor(x + 0.5);                       // [-0.5, 0.5] revolutions
    float a = r * 6.28318530717958647692;
    float a2 = a * a;
    float p = -2.39e-08;
    p = p * a2 + 2.7526e-06;
    p = p * a2 - 1.98409e-04;
    p = p * a2 + 8.3333315e-03;
    p = p * a2 - 1.6666666e-01;
    return a + a * (a2 * p);
}
float cos_rev(float x) { return sin_rev(x + 0.25); }
#else
// v_sin_f32 / v_cos_f32 as Kyty emits them (spirvEmitterAlu.cpp EmitFPSin / EmitFPCos, EmitTrigCycleF32): GLSL sin /
// cos of fract(x) * 2pi (float 0x40c90fdb); sin keeps x when it is +-0. Without the fract a large argument (hashes like
// fract(sin(dot(p, k)) * 43758.5)) gives another value, and every placement that depends on it differs.
float sin_rev(float x) {
    float r = mix(fract(x), x, (floatBitsToUint(x) & 0x7fffffffu) == 0u);
    return sin(r * uintBitsToFloat(0x40c90fdbu));
}
float cos_rev(float x) { return cos(fract(x) * uintBitsToFloat(0x40c90fdbu)); }
#endif
// v_fract_f32 (Translator::V_FRACT): fract(x), and 0x3f7fffff when that is above it (so an infinity or a NaN gives
// what the device's fract gives, as in the emulator's module)
float fract_f32(float x) { float r = fract(x); return mix(r, uintBitsToFloat(0x3f7fffffu), r > uintBitsToFloat(0x3f7fffffu)); }
// v_cvt_u32_f32 / v_cvt_i32_f32 (EmitF32ToU32): NClamp to the range, convert, the maximum from 2^32 / 2^31 up, 0 for NaN
uint cvt_u32_f32(float x) {
    uint c = uint(nclamp_f32(x, 0.0, uintBitsToFloat(0x4f7fffffu)));
    uint h = mix(c, 0xffffffffu, x >= uintBitsToFloat(0x4f800000u));
    return mix(h, 0u, isnan(x));
}
uint mulhi_u32(uint a, uint b) { uint hi, lo; umulExtended(a, b, hi, lo); return hi; }
// float -> int with GCN's saturation (NaN -> 0)
int cvt_i32_f32(float x) {
    int c = int(nclamp_f32(x, uintBitsToFloat(0xcf000000u), uintBitsToFloat(0x4effffffu)));
    int h = mix(c, 0x7fffffff, x >= uintBitsToFloat(0x4f000000u));
    return mix(h, 0, isnan(x));
}
int cvt_flr_i32_f32(float x) { return cvt_i32_f32(floor(x)); }
// bitfield extract with GCN's operands (offset and width masked to 5 bits; width 0 -> 0)
uint bfe_u32(uint a, uint o, uint w) {
    o &= 31u; w &= 31u;
    bool inside_ = o + w < 32u;
    uint width_ = mix(0u, w, inside_);     // (the field is only asked for when it lies inside the 32 bits)
    uint field_ = bitfieldExtract(a, int(o), int(width_)), top_ = a >> o;
    uint x_ = mix(top_, field_, inside_);
    return mix(x_, 0u, w == 0u);
}
// s_bfe_u64: src1 [5:0] offset, [22:16] width
uint64_t bfe_u64(uint64_t a, uint c) {
    uint o = c & 63u, w = (c >> 16) & 127u;
    uint64_t x = a >> o;
    return w == 0u ? 0ul : (w >= 64u ? x : x & ((1ul << w) - 1ul));
}
uint bfe_i32(uint a, uint o, uint w) {
    o &= 31u; w &= 31u;
    bool inside_ = o + w < 32u;
    uint width_ = mix(0u, w, inside_);
    int field_ = bitfieldExtract(int(a), int(o), int(width_)), top_ = int(a) >> o;
    int x_ = mix(top_, field_, inside_);
    return mix(uint(x_), 0u, w == 0u);
}
// cube map helpers (v_cubeid / sc / tc / ma): the major axis is z, then y, then x
float cube_id(float x, float y, float z) {
    float ax = abs(x), ay = abs(y), az = abs(z);
    return (az >= ax && az >= ay) ? (z < 0.0 ? 5.0 : 4.0) : ((ay >= ax) ? (y < 0.0 ? 3.0 : 2.0) : (x < 0.0 ? 1.0 : 0.0));
}
float cube_sc(float x, float y, float z) {
    float ax = abs(x), ay = abs(y), az = abs(z);
    return (az >= ax && az >= ay) ? (z < 0.0 ? -x : x) : ((ay >= ax) ? x : (x < 0.0 ? z : -z));
}
float cube_tc(float x, float y, float z) {
    float ax = abs(x), ay = abs(y), az = abs(z);
    return (az >= ax && az >= ay) ? -y : ((ay >= ax) ? (y < 0.0 ? -z : z) : -y);
}
float cube_ma(float x, float y, float z) {
    float ax = abs(x), ay = abs(y), az = abs(z);
    return (az >= ax && az >= ay) ? 2.0 * z : ((ay >= ax) ? 2.0 * y : 2.0 * x);
}
// a cube image as Kyty binds it: a 2D array of faces; the guest's layer coordinate is slice * 8 + face
uint cube_layer(uint guest) { return guest - ((guest >> 3) << 1); }
// f32 -> f16 bits rounding toward zero (v_cvt_pkrtz_f16_f32)
uint f2h_rtz(float f) {
    uint x = floatBitsToUint(f);
    uint sign = (x >> 16) & 0x8000u, e = (x >> 23) & 0xffu, m = x & 0x7fffffu;
    int ue = int(e) - 112;
    uint payload_ = 0x200u | (m >> 13);
    uint special_ = sign | 0x7c00u | mix(0u, payload_, m != 0u);
    uint big_ = sign | 0x7bffu;
    uint shift_ = uint(clamp(14 - ue, 0, 31));          // 14 .. 24 where it is used (-10 <= ue <= 0)
    uint denormal_ = sign | ((m | 0x800000u) >> shift_);
    uint small_ = mix(denormal_, sign, ue < -10);
    uint normal_ = sign | (uint(ue) << 10) | (m >> 13);
    uint finite_ = mix(mix(normal_, small_, ue <= 0), big_, ue >= 31);
    return mix(finite_, special_, e == 0xffu);
}
// Kyty's sRGB decode of a texel (spirvEmitterImage.cpp DecodeSrgb)
vec4 srgb_decode(vec4 v) {
    // (1 / 1.055 as the emulator's float division gives it: 0x3f72a76f; a GLSL constant expression is folded in
    // double and gives 0x3f72a76e)
    vec4 curve = pow((v + vec4(0.055)) * vec4(uintBitsToFloat(0x3f72a76fu)), vec4(2.4));
    return mix(curve, v * vec4(1.0 / 12.92), lessThanEqual(v, vec4(0.04045)));
}
bool cmp_class(float x, uint mask) {
    uint bits = floatBitsToUint(x);
    uint neg = bits >> 31, e = (bits >> 23) & 0xffu, m = bits & 0x7fffffu;
    bool neg_ = neg != 0u;                 // (selhelp2: selects, no branch)
    uint nan = mix(0u, 1u, (m & 0x400000u) != 0u);
    uint inf_ = mix(9u, 2u, neg_), zero_ = mix(6u, 5u, neg_), denormal_ = mix(7u, 4u, neg_), normal_ = mix(8u, 3u, neg_);
    uint special = mix(inf_, nan, m != 0u);
    uint zero = mix(denormal_, zero_, m == 0u);
    uint small_ = mix(normal_, zero, e == 0u);
    uint cls = mix(small_, special, e == 0xffu);
    return ((mask >> cls) & 1u) != 0u;
}
bool lane_bit(uint lo, uint hi, uint lane) {
    uint low_ = lo >> (lane & 31u), high_ = hi >> (lane & 31u);      // lane - 32 = lane & 31 for lanes 32 .. 63
    return (mix(high_, low_, lane < 32u) & 1u) != 0u;
}
// a 64-bit lane mask held as a value -> the thread's two bits
uint lane_bits2(uint lo, uint hi) {
    return ((lane_bit(lo, hi, LANE0) ? 1u : 0u) | (lane_bit(lo, hi, LANE1) ? 2u : 0u)) & LMASK;
}

#if !GRAPHICS
// ---------------------------------------------------------------- LDS atomics
void lds_atomic_min_f32(uint a, uint v) {
    uint old = LDS[a];
    for (;;) {
        uint n = fds_replace(old, v, false);
        if (n == old) break;
        uint prev = atomicCompSwap(LDS[a], old, n);
        if (prev == old) break;
        old = prev;
    }
}
void lds_atomic_min_i32(uint a, uint v) {
    uint old = LDS[a];
    for (uint g = 0u; g < 65536u; g++) {
        if (int(old) <= int(v)) break;
        uint prev = atomicCompSwap(LDS[a], old, v);
        if (prev == old) break;
        old = prev;
    }
}
void lds_atomic_max_i32(uint a, uint v) {
    uint old = LDS[a];
    for (uint g = 0u; g < 65536u; g++) {
        if (int(old) >= int(v)) break;
        uint prev = atomicCompSwap(LDS[a], old, v);
        if (prev == old) break;
        old = prev;
    }
}
void lds_atomic_max_f32(uint a, uint v) {
    uint old = LDS[a];
    for (;;) {
        uint n = fds_replace(old, v, true);
        if (n == old) break;
        uint prev = atomicCompSwap(LDS[a], old, n);
        if (prev == old) break;
        old = prev;
    }
}

// ---------------------------------------------------------------- wave operations (one guest wave = one warp)
// LDS written by other lanes of the wave: the warp's shared memory accesses are ordered by a subgroup barrier
void wave_sync() {
    subgroupMemoryBarrierShared();
    subgroupBarrier();
}
#endif
bool wave_any(bool b) { return subgroupAny(b); }
// the wave's 64-bit mask of a per-lane condition (lanes j: c0, lanes j + 32: c1)
uvec2 wave_ballot2(bool c0, bool c1) { return uvec2(subgroupBallot(c0).x, subgroupBallot(c1).x); }
uint wave_readlane2(uint x0, uint x1, uint lane) {
    uint a = subgroupShuffle(x0, lane & 31u), b = subgroupShuffle(x1, lane & 31u);
    return (lane & 63u) < 32u ? a : b;
}
uint own_first(uint x0, uint x1) { return x0; }   // readfirstlane of a wave-uniform value, whole wave active
// v_readfirstlane_b32 where lanes may be inactive: the value of the first lane with exec set
uint wave_readfirst2(uint x0, uint x1) {
    uvec2 b = wave_ballot2(EXB0, EXB1);
    uint l = b.x != 0u ? uint(findLSB(b.x)) : (b.y != 0u ? 32u + uint(findLSB(b.y)) : 0u);
    return wave_readlane2(x0, x1, l);
}
// v_permlanex16_b32 with both lane selects 0xffffffff: every lane reads lane 15 of the other 16-lane row
uint permlanex16_ff(uint x) { return subgroupShuffle(x, gl_SubgroupInvocationID < 16u ? 31u : 15u); }
'''
    graphics = stage != 'cs'
    if exact and lanes == 1 and not graphics:
        # the wave operations of the exact one-lane mode replace the one-warp ones
        a = text.index('// ---------------------------------------------------------------- wave operations (one guest wave = one warp)')
        b = text.index('#endif\nbool wave_any(bool b)', a)
        c = text.index('uint permlanex16_ff(uint x)', b)
        c = text.index('\n', c) + 1
        text = text[:a] + EXACT_WAVE.strip('\n').replace('XS_SLOTS', '%du' % (16 * max(1, (threads + 63) // 64))) + '\n#endif\n' + text[c:]
    if kyty is not None:
        # the emulator module's own interface (kyty_if.py) instead of the page-table memory model
        a = text.index('// ---------------------------------------------------------------- guest memory')
        b = text.index('// ---------------------------------------------------------------- float helpers with GCN semantics')
        functions = kyty_format_functions(text[a:b])
        memory = KYTY_MEMORY
        a2, b2 = memory.index('#if KYTY_DMA\n'), memory.index('#if KYTY_BUFFERS')
        if kyty_dma:
            # (the block's own #if / #endif lines go: a module without such reads keeps its text as it was)
            block = memory[a2 + len('#if KYTY_DMA\n'):b2]
            block = block[:block.rindex('#endif\n')].replace('KYTY_USE_WORDS', '%du' % KYTY_USE_WORDS)
            tables, cases = kyty_format_tables()
            block = block.replace('KYTY_FORMAT_TABLES', tables).replace('KYTY_FORMAT_CASES', cases)
            memory = memory[:a2] + block + memory[b2:]
        else:
            memory = memory[:a2] + memory[b2:]
        text = text[:a] + memory.replace('KYTY_FORMAT_FUNCTIONS', functions) + text[b:]
        text = text.replace('PUSH_BLOCK', kyty_declarations(kyty, kyty_formats, kyty_dma))
        text = text.replace('#if KYTY_BUFFERS', '#if %d' % (1 if 'Buffers' in kyty.bindings else 0)).replace(
            '#if KYTY_FORMATS', '#if %d' % (1 if kyty_formats and 'Buffers' in kyty.bindings else 0))
    text = text.replace('PUSH_BLOCK', GRAPHICS_PUSH if graphics else COMPUTE_PUSH)
    text = text.replace('LOCAL_SIZE_DECL', '' if graphics else 'layout(local_size_x = HOST_THREADS) in;')
    gfx_ext = ('#extension GL_EXT_nonuniform_qualifier : enable\n#extension GL_EXT_scalar_block_layout : enable\n'
               '#extension GL_EXT_texture_offset_non_const : enable\n' if graphics else '')
    text = text.replace('QUAD_EXTENSION', gfx_ext + ('#extension GL_KHR_shader_subgroup_quad : require\n'
                        '#extension GL_EXT_fragment_shader_barycentric : enable' if stage == 'ps' else (
                            '#extension GL_EXT_nonuniform_qualifier : enable\n'
                            '#extension GL_EXT_texture_offset_non_const : enable' if kyty is not None and not graphics
                            else '')))
    text = text.replace('GRAPHICS_ON', '1' if graphics else '0').replace(
        'LMASK_BITS', '1u' if graphics or lanes == 1 else '3u')
    if lanes == 1 and not graphics:
        text = text.replace('HOST_THREADS', str(threads))
    # the wave reduction of v_min_f32 / v_max_f32 by keys (fred1): needs the subgroup arithmetic, so in that
    # mode only
    text = text.replace('FRED_HELPERS', FRED_HELPERS if lanes == 1 and not graphics else '')
    # subgroup reductions: only the one-lane-per-thread compute mode lowers wave reductions to them
    text = text.replace('ARITHMETIC_EXTENSION', '#extension GL_KHR_shader_subgroup_arithmetic : require\n'
                        if lanes == 1 and not graphics else '')
    if graphics:
        # no debug counters or probes in the graphics push block
        # (variables, not constants: glslang's constant folding of a buffer reference made from 0ul asserts)
        text = text.replace('pc.counters', 'GFX_COUNTERS').replace('pc.debug', 'GFX_DEBUG')
        probes = False
    return text.replace('PROBES_ON', '1' if probes else '0').replace('SOFT_SIN_ON', '1' if os.environ.get('SHADER_SR_SOFT_SIN') else '0').replace('NO_HANDSHAKE_ON', '1' if os.environ.get('SHADER_SR_NO_HANDSHAKE') else '0').replace('HOST_THREADS', str(threads // 2 if threads >= 64 else 32)).replace('THREADS', str(threads)).replace('LDS_DWORDS', str(lds_dwords)).replace(
        'NVGPR', str(nvgpr)).replace('FORMAT_TABLE', ', '.join('%du' % v for v in format_table()))


FRED_HELPERS = "// the wave reduction of v_min_f32 / v_max_f32 over this subgroup's lanes by the instruction's own pairwise rule: a\n// NaN loses against a number, -0 is below +0 (a float subgroupMin / subgroupMax leaves both to the implementation).\n// Keys: unsigned, in float order; real keys lie in [0x007fffff, 0xff800000], so 0 and 0xffffffff are free for NaN.\nuint fred_unkey(uint k) { return mix(~k, k ^ 0x80000000u, k >= 0x80000000u); }\nuint fred_min(uint b) {\n    uint k = subgroupMin(mix(fatomic_key(b), 0xffffffffu, (b & 0x7fffffffu) > 0x7f800000u));\n    return mix(fred_unkey(k), 0x7fc00000u, k == 0xffffffffu);\n}\nuint fred_max(uint b) {\n    uint k = subgroupMax(mix(fatomic_key(b), 0u, (b & 0x7fffffffu) > 0x7f800000u));\n    return mix(fred_unkey(k), 0x7fc00000u, k == 0u);\n}\n"
