#!/usr/bin/env python3
# hostfuncs.py <converted library> <work dir> <name>... : functions of a converted guest library (exports by NID) which
# jump to the host's C library instead (same System V ABI: the first instructions of the guest function are replaced
# by "jmp <name> wrt ..plt"; calls from the game and from inside the library go to the host function).
# Writes <work dir>/instruction_replacements.sci and <work dir>/extern.inc for SRW64 (build.sh links -lc -lm then).
# Names: C names; the NID is computed from the name. Groups: @mem (memcpy memset memmove memcmp), @math (float math).
# Load bias of the library in SRW64: 0x410000 (labels loc_<address + bias>).
import base64, hashlib, os, struct, subprocess, sys

GROUPS = {
    '@mem': 'memcpy memset memmove memcmp bcmp memchr'.split(),
    '@str': 'strlen strcmp strncmp strchr strrchr strcpy strncpy strnlen strstr strspn'.split(),
    '@math': ('sinf cosf tanf sincosf asinf acosf atanf atan2f sinhf coshf tanhf asinhf acoshf atanhf expf exp2f logf log2f '
              'log10f powf fmodf modff ldexpf nextafterf erff erfcf sin cos tan sincos exp atan2 modf').split(),
}
KEY = bytes.fromhex('518D64A635DED8C1E6B039B1C3E55230')
BIAS = 0x410000


def nid(name):
    return base64.b64encode(hashlib.sha1(name.encode() + KEY).digest()[:8][::-1]).decode().rstrip('=').replace('/', '-')


def load(path):
    data = open(path, 'rb').read()
    phoff, phnum = struct.unpack_from('<Q', data, 0x20)[0], struct.unpack_from('<H', data, 0x38)[0]
    loads, dyn = [], None
    for i in range(phnum):
        p_type, flags, off, va, pa, filesz, memsz, align = struct.unpack_from('<IIQQQQQQ', data, phoff + 56 * i)
        if p_type == 1: loads.append((va, off, filesz))
        if p_type == 2: dyn = (off, filesz)

    def at(va, n):
        for s, off, size in loads:
            if s <= va and va + n <= s + size: return data[off + va - s:off + va - s + n]
        raise ValueError(hex(va))
    tags = {}
    for k in range(dyn[1] // 16):
        tag, val = struct.unpack_from('<qQ', data, dyn[0] + 16 * k)
        if tag == 0: break
        tags.setdefault(tag, val)
    nchain = struct.unpack('<II', at(tags[4], 8))[1]
    symbols = {}
    for i in range(nchain):
        name, info, other, shndx, value, size = struct.unpack('<IBBHQQ', at(tags[6] + 24 * i, 24))
        if shndx == 0 or info & 15 != 2: continue
        s = at(tags[5] + name, 64).split(b'\0')[0].decode()
        symbols[s.split('#')[0]] = value
    return at, symbols


def first_instructions(at, address):
    code = at(address, 32)
    tmp = os.path.join(sys.argv[2], 'hostfuncs.bin')
    open(tmp, 'wb').write(code)
    out = subprocess.run(['objdump', '-D', '-b', 'binary', '-mi386:x86-64', '--adjust-vma=%#x' % address, tmp],
                         capture_output=True, text=True).stdout
    length = 0
    for line in out.splitlines():
        parts = line.split('\t')
        if len(parts) < 2 or not parts[0].strip().endswith(':'): continue
        length += len(parts[1].split())
        if length >= 5: return length
    raise ValueError(hex(address))


def main():
    lib, work = sys.argv[1], sys.argv[2]
    names = []
    for arg in sys.argv[3:]:
        names += GROUPS.get(arg, [arg])
    at, symbols = load(lib)
    sci, ext = [], []
    for name in names:
        n = nid(name)
        if n not in symbols:
            print('not exported by the library:', name, n, file=sys.stderr)
            continue
        address = symbols[n]
        length = first_instructions(at, address)
        sci.append('loc_%X,%d,jmp %s wrt ..plt' % (address + BIAS, length, name))
        ext.append('extern %s' % name)
        print('%-12s %s loc_%X (%d bytes)' % (name, n, address + BIAS, length))
    open(os.path.join(work, 'instruction_replacements.sci'), 'w').write('\n'.join(sci) + '\n')
    open(os.path.join(work, 'extern.inc'), 'w').write('\n'.join(ext) + '\n')


main()
