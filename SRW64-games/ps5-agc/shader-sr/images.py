# images.py - image instructions of a guest program, translated against the images and samplers the emulator (Kyty)
# binds for the program's specialisation.
#
# Kyty's dump (KYTY_TRANSLATED_DUMP, <hash>.<key>.res) lists, per specialisation, every image of the program: the
# guest PC of its first use, its class (sampled / storage), numeric class, dimension, depth compare, and where Kyty
# binds it: set 0, binding = descriptor kind, array element = descriptor_index; samplers: binding 51, element = the
# sampler's index. The translated pipeline uses Kyty's layout and Kyty commits the descriptors, so the translation
# declares the same bindings and indexes the same elements.
#
# Matching an instruction to Kyty's image: Kyty merges image uses by descriptor source (+ class, dimension, mip mode,
# depth compare). The first use of every Kyty image is one of our instructions; another instruction uses the same image
# when the registers holding its descriptor have the same defining instructions (program order) and it has the same
# dimension and compare mode (and the class its operation family has in this program).
import collections
import re

CLASS_SAMPLED, CLASS_STORAGE = 1, 2
NUMERIC_FLOAT, NUMERIC_UINT, NUMERIC_SINT = 1, 2, 3
# .res srgb: Kyty's srgb_decode (Prospero::BufferFormat k8Srgb / k8_8Srgb, the formats Vulkan has optional sRGB views of)
SRGB_R8, SRGB_R8G8 = 128, 129
# Kyty's Decoder::ImageDimension
DIM_1D, DIM_1D_ARRAY, DIM_2D, DIM_3D, DIM_2D_ARRAY, DIM_2D_MSAA, DIM_2D_MSAA_ARRAY = 1, 2, 3, 4, 5, 6, 7
# as Kyty declares them (spirvEmitterInternal.h ImageDimensions): 1D images are 2D views of one row
DIM_SUFFIX = {DIM_1D: '2D', DIM_1D_ARRAY: '2DArray', DIM_2D: '2D', DIM_3D: '3D', DIM_2D_ARRAY: '2DArray',
              DIM_2D_MSAA: '2DMS', DIM_2D_MSAA_ARRAY: '2DMSArray'}
ONE_DIMENSIONAL = (DIM_1D, DIM_1D_ARRAY)
# coordinates of the image as bound (Kyty takes the dimension from the T#, which may differ from the instruction's)
KYTY_COORDS = {DIM_1D: 1, DIM_1D_ARRAY: 2, DIM_2D: 2, DIM_3D: 3, DIM_2D_ARRAY: 3, DIM_2D_MSAA: 2, DIM_2D_MSAA_ARRAY: 3}
# guest coordinates of the image as bound; a one-dimensional image gets a row coordinate after x
# guest dim modifier -> (address components of the instruction, layer component)
GUEST_DIM = {
    'SQ_RSRC_IMG_1D': (1, False), 'SQ_RSRC_IMG_1D_ARRAY': (2, True), 'SQ_RSRC_IMG_2D': (2, False),
    'SQ_RSRC_IMG_2D_ARRAY': (3, True), 'SQ_RSRC_IMG_3D': (3, False), 'SQ_RSRC_IMG_CUBE': (3, True),
    'SQ_RSRC_IMG_2D_MSAA': (3, False), 'SQ_RSRC_IMG_2D_MSAA_ARRAY': (4, True),
}


class Unsupported(Exception):
    pass


def relax_offsets(v):
    """a value number with the register parts of load offsets left out (('reg', number, imm) -> ('reg', '*', imm))"""
    if isinstance(v, tuple):
        if len(v) == 3 and v[0] == 'reg' and isinstance(v[2], int):
            return ('reg', '*', v[2])
        return tuple(relax_offsets(x) for x in v)
    return v


def constant_dwords(inst):
    """the dwords a scalar instruction writes when they are constants (s_mov_b32 / s_movk_i32 / s_mov_b64 / s_bfm_b32
    of immediates), else None. A 64-bit move of a 32-bit literal with bit 31 set has an unknown high dword (zero- or
    sign-extension) and is left out."""
    ops = inst.ops
    if len(ops) < 2 or any(o.kind != 'const' for o in ops[1:]):
        return None
    vals = [o.value for o in ops[1:]]
    if inst.base == 's_mov_b32' and len(vals) == 1:
        return [vals[0] & 0xffffffff]
    if inst.base == 's_movk_i32' and len(vals) == 1:
        v = vals[0] & 0xffff
        return [(v - 0x10000 if v & 0x8000 else v) & 0xffffffff]
    if inst.base == 's_mov_b64' and len(vals) == 1:
        v = vals[0]
        if v < 0 or v >= 1 << 32:
            v &= (1 << 64) - 1
            return [v & 0xffffffff, v >> 32]
        if v & 0x80000000:
            return None
        return [v, 0]
    if inst.base == 's_bfm_b32' and len(vals) == 2:
        return [(((1 << (vals[0] & 31)) - 1) << (vals[1] & 31)) & 0xffffffff]
    return None


def load_resources(path):
    """the .res file: {'images': [dict], 'samplers': [dict], 'pairs': [(image, sampler)], 'key': str}"""
    res = {'images': [], 'samplers': [], 'pairs': [], 'key': None}
    for line in open(path):
        words = line.split()
        if not words:
            continue
        if words[0] == 'hash':
            res['key'] = words[3]
            continue
        if words[0] in ('image', 'sampler'):
            d = {'index': int(words[1])}
            for k in range(2, len(words) - 1, 2):
                v = words[k + 1]
                d[words[k]] = int(v, 0) if re.match(r'^-?(0x[0-9a-fA-F]+|\d+)$', v) else v
            res[words[0] + 's'].append(d)
        elif words[0] == 'pair':
            res['pairs'].append((int(words[2]), int(words[4])))
    return res


def load_resources_gres(path):
    """a graphics module record (.gres, Kyty's graphics plug-in): the same image / sampler / pair lines as a .res, with
    the stage's Vulkan binding of each image (vk_binding; graphics stages offset Kyty's descriptor kinds) and the
    stage's sampler binding (the 'binding ... kind Samplers' line)"""
    res = {'images': [], 'samplers': [], 'pairs': [], 'key': None, 'sampler_binding': None, 'srt_binding': None,
           'srt_uniform': False}
    for line in open(path):
        words = line.split()
        if not words:
            continue
        if words[0] == 'binding' and 'kind' in words:
            d = dict(zip(words[1::2], words[2::2]))
            if d.get('kind') == 'Samplers':
                res['sampler_binding'] = int(d['binding'])
            elif d.get('kind') == 'FlattenedSrt':
                res['srt_binding'] = int(d['binding'])
        elif words[0] == 'push_data' and 'flattened_srt_uniform' in words:
            res['srt_uniform'] = words[words.index('flattened_srt_uniform') + 1] == '1'
        elif words[0] in ('image', 'sampler'):
            d = {'index': int(words[1])}
            for k in range(2, len(words) - 1, 2):
                v = words[k + 1]
                d[words[k]] = int(v, 0) if re.match(r'^-?(0x[0-9a-fA-F]+|\d+)$', v) else v
            if words[0] == 'image' and 'vk_binding' in d:
                d['kind_binding'] = d['binding']
                d['binding'] = d['vk_binding']
            res[words[0] + 's'].append(d)
        elif words[0] == 'pair':
            res['pairs'].append((int(words[2]), int(words[4])))
    return res


def family(base):
    if base.startswith('image_sample') or base.startswith('image_gather') or base == 'image_get_lod':
        return 'sample'
    if base.startswith('image_store'):
        return 'store'
    if base.startswith('image_atomic'):
        return 'atomic'
    if base.startswith('image_load'):
        return 'load'
    return 'other'


def operands(inst):
    """(vdata, vaddr, T#, S# or None)"""
    ops = inst.ops
    if family(inst.base) == 'sample':
        return ops[0], ops[1], ops[2], ops[3]
    return ops[0], ops[1], ops[2], None


class ImageMap:
    """instruction offset -> (Kyty image dict, Kyty sampler dict or None)"""

    def __init__(self, insts, res, all_sgpr_defs, user_sgprs=16, heap_ok=False):
        """heap_ok: images from Kyty's image heap are supported (the translation gets the heap table bases): the
        instruction's T# address (captured at its s_load, heap_loads) - the table base indexes the view's slots"""
        self.res = res
        self.shadow = False   # depth-compare sampling (gcn2glsl): the samplers get a samplerShadow alias
        self.heap = {}           # instruction offset -> heap lookup (root, mapping offset, kind images, load pc)
        self.heap_loads = set()  # s_load offsets whose address the heap lookups need
        # the emulator-interface compute mode (set by the translator): every kind of a heap table is read, with the
        # sampler variant of its numeric class, and the flattened block is the prelude's
        self.kyty_compute = False
        self.sampler_variants = {}   # heap sampling instruction -> the samplers of its S# (the emulator's variants)
        # value numbers of the scalar registers (program order): user data, loads (pointer value numbers + offset),
        # copies; any other write is a value of its own. Kyty merges image uses by the source of the descriptor dwords,
        # which these numbers follow: a descriptor loaded again from the same place has the same numbers
        vn = {r: ('user', r) for r in range(user_sgprs)}
        tkey, skey = {}, {}
        loadpc, tload = {}, {}       # SGPR -> the s_load that wrote it; image instruction -> the T#'s one s_load
        for i in insts:
            if i.base.startswith('image_'):
                _, _, t, s = operands(i)
                # the T# from one scalar load: (its offset, the T#'s first dword in it)
                parts = [loadpc.get(t.first + k) for k in range(t.count)]
                ok = all(p_ is not None and p_[0] == parts[0][0] and p_[1] == parts[0][1] + k
                         for k, p_ in enumerate(parts)) if parts and parts[0] is not None else False
                tload[i.off] = parts[0] if ok else None
                tkey[i.off] = tuple(vn.get(t.first + k, ('undef', t.first + k)) for k in range(t.count))
                skey[i.off] = (tuple(vn.get(s.first + k, ('undef', s.first + k)) for k in range(s.count))
                               if s is not None else None)
            defs = [int(r[1:]) for r in all_sgpr_defs(i)]
            new = {}
            if i.base.startswith(('s_load_dword', 's_buffer_load_dword')) and i.ops and i.ops[0].kind == 'reg':
                d, base, off = i.ops[0], i.ops[1], i.ops[2]
                imm = int(i.mods.get('offset', '0'), 0)
                if off.kind == 'const':
                    o = ('imm', off.value + imm)
                elif off.kind == 'null':
                    o = ('imm', imm)
                else:
                    o = ('reg', vn.get(off.first, ('undef', off.first)), imm)
                src = tuple(vn.get(base.first + k, ('undef', base.first + k)) for k in range(base.count))
                for k in range(d.count):
                    new[d.first + k] = ('load', i.base.startswith('s_buffer'), src, o, 4 * k)
            elif i.base in ('s_mov_b32', 's_mov_b64') and i.ops[0].kind == 'reg' and i.ops[1].kind == 'reg':
                for k in range(i.ops[0].count):
                    new[i.ops[0].first + k] = vn.get(i.ops[1].first + k, ('undef', i.ops[1].first + k))
            elif i.ops and i.ops[0].kind == 'reg' and constant_dwords(i) is not None:
                # a descriptor built from constants (e.g. a sampler: s_movk_i32 / s_bfm_b32 / s_mov_b64 literals):
                # Kyty lowers its dwords to immediates and merges equal ones, so equal constants are one source
                for k, v in enumerate(constant_dwords(i)):
                    new[i.ops[0].first + k] = ('const', v)
            for r in defs:
                vn[r] = new.get(r, ('def', i.off, r))
                if i.base.startswith(('s_load_dword', 's_buffer_load_dword')) and i.ops and i.ops[0].kind == 'reg':
                    loadpc[r] = (i.off, r - i.ops[0].first)
                else:
                    loadpc.pop(r, None)
        self.insts = {i.off: i for i in insts}
        by_pc = {i.off: i for i in insts if i.base.startswith('image_')}
        # anchors: the first use of each Kyty image / sampler is one of our instructions
        anchors = collections.defaultdict(list)       # (tkey, dim, depth) -> [image]
        family_class = {}
        # the typed heap arrays of a heap root (its indirect_resources after the root itself) are not uses of their own
        kind_images = set()
        for img in res['images']:
            ids = [x for x in str(img.get('indirect_resources', '')).split(',') if x.strip()]
            kind_images.update(int(x) for x in ids[1:])
        for img in res['images']:
            if img['index'] in kind_images:
                continue
            if img.get('table_capacity') or (img.get('heap') and not heap_ok):
                raise Unsupported('image %d comes from a descriptor table / the image heap' % img['index'])
            a = by_pc.get(img['pc'])
            if a is None:
                raise Unsupported('first use of image %d (pc %#x) is not an image instruction' % (img['index'], img['pc']))
            anchors[self.image_key(a, tkey)].append(img)
            family_class.setdefault(family(a.base), img['class'])
        sampler_anchors = collections.defaultdict(list)
        for smp in res['samplers']:
            if smp.get('indirect_root', -1) not in (-1, 0xffffffff):
                raise Unsupported('sampler %d is indexed' % smp['index'])
            a = by_pc.get(smp['pc'])
            if a is None or skey.get(a.off) is None:
                raise Unsupported('first use of sampler %d (pc %#x) is not a sampling instruction' % (
                    smp['index'], smp['pc']))
            sampler_anchors[skey[a.off]].append(smp)
        self.map = {}
        relaxed = None
        for off, i in by_pc.items():
            cands = anchors.get(self.image_key(i, tkey), [])
            if not cands:
                # a T# a buffer load fetched at a register offset (a record index computed by the program): Kyty
                # merges the uses by the buffer and the field offset whatever the index, so match without the index
                if relaxed is None:
                    relaxed = collections.defaultdict(list)
                    for key, imgs in anchors.items():
                        relaxed[relax_offsets(key)] += imgs
                cands = relaxed.get(relax_offsets(self.image_key(i, tkey)), [])
            fam = family(i.base)
            want = family_class.get(fam, CLASS_SAMPLED if fam == 'sample' else CLASS_STORAGE)
            cands = [c for c in cands if c['class'] == want] if len(cands) > 1 else cands
            if len(cands) > 1 and tload.get(off) is not None:
                # Kyty keeps a descriptor loaded again by another s_load as another image (no merge across those
                # loads): the image whose first use took its T# from the same s_load
                same = [c for c in cands if tload.get(c['pc']) == tload[off]]
                cands = same or cands
            if len(cands) != 1:
                if __import__('os').environ.get('SHADER_SR_IMAGE_DEBUG'):
                    # the instruction's descriptor key next to the anchors' (the first use of each Kyty image)
                    print('image key of %s:\n  %s' % (i, self.image_key(i, tkey)))
                    for key, imgs in anchors.items():
                        print('  anchor %s: %s' % ([x['index'] for x in imgs], key))
                raise Unsupported('%s: %d matching images' % (i, len(cands)))
            smp = None
            if fam == 'sample':
                sc = sampler_anchors.get(skey[off], [])
                if len(sc) > 1:
                    # several samplers from the same S# (Kyty's variants for the kinds of a heap table): the one the
                    # record pairs with the instruction's image
                    paired = set(sm for im, sm in res['pairs'] if im == cands[0]['index'])
                    sc = [x for x in sc if x['index'] in paired] or sc
                if len(sc) != 1:
                    raise Unsupported('%s: %d matching samplers' % (i, len(sc)))
                smp = sc[0]
            self.map[off] = (cands[0], smp)
            if cands[0].get('heap'):
                self.heap[off] = self.heap_lookup(i, cands[0], tload.get(off))
                self.sampler_variants[off] = list(sampler_anchors.get(skey[off], [])) if fam == 'sample' else []

    def heap_lookup(self, inst, img, load_pc):
        """a heap image: Kyty's view of the root's table (spirvEmitterMemoryHelpers.cpp EmitImageHeapEntry): the
        flattened SRT holds {slot count, slots BDA} at mapping_offset; the root's indirect_resources list the typed
        heap arrays, kind k -> indirect_resources[k + 1]"""
        if load_pc is None:
            raise Unsupported('%s: heap image whose T# is not one s_load' % inst)
        root_index = img.get('indirect_root', -1)
        root = next((x for x in self.res['images'] if x['index'] == root_index), None)
        # the table base's place in the plug-in's user slot: the root's rank among the module's heap roots
        roots = sorted(x['index'] for x in self.res['images'] if x.get('heap') and x.get('indirect_root') == x['index'])
        rank = roots.index(root_index) if root_index in roots else -1
        if root is None or rank < 0 or rank >= 16:
            raise Unsupported('%s: heap root %s (rank %d)' % (inst, root_index, rank))
        kinds_text = str(root.get('indirect_resources', ''))
        ids = [int(x) for x in kinds_text.split(',') if x.strip()] if kinds_text else []
        kinds, all_kinds = [], []
        for rid in ids[1:]:
            k = next((x for x in self.res['images'] if x['index'] == rid), None)
            if k is None:
                raise Unsupported('%s: heap kind image %d missing' % (inst, rid))
            if k['dim'] != img['dim'] or k['class'] != CLASS_SAMPLED:
                raise Unsupported('%s: heap kind %d of another dimension' % (inst, rid))
            # a kind of another numeric class (an integer texture in a table the instruction samples as float): not
            # read (zeros)
            kinds.append(k if k['numeric'] == img['numeric'] else None)
            all_kinds.append(k)
        if self.res.get('srt_binding') is None:
            raise Unsupported('%s: no flattened SRT binding' % inst)
        self.heap_loads.add(load_pc[0])
        return {'root': root_index, 'rank': rank, 'mapping': img.get('mapping_offset', 0), 'kinds': kinds,
                'all_kinds': all_kinds, 'load_pc': load_pc[0],
                'dword': load_pc[1]}

    @staticmethod
    def image_key(inst, tkey):
        depth = inst.base.startswith(('image_sample_c', 'image_gather4_c'))
        return tkey[inst.off], inst.mods.get('dim', ''), depth

    # ------------------------------------------------------------------------------------------- declarations
    def declarations(self):
        """GLSL declarations of the bindings the program's images use (Kyty's layout: set 0)"""
        by_binding = {}
        heap_kinds = {}
        for off, (img, _) in self.map.items():
            if off in self.heap:
                for k in self.heap[off]['all_kinds' if self.kyty_compute else 'kinds']:
                    if k is not None:
                        heap_kinds[k['index']] = k
                continue
            b = img['binding']
            if b < 0:
                raise Unsupported('image %d has no binding' % img['index'])
            n = img['element'] + max(img.get('mips', 1), 1)
            t = glsl_type(img)
            old = by_binding.get(b)
            if old is not None and old[0] != t:
                raise Unsupported('binding %d holds %s and %s' % (b, old[0], t))
            by_binding[b] = (t, max(n, old[1] if old else 0))
        lines = []
        for b, (t, n) in sorted(by_binding.items()):
            lines.append('layout(set = 0, binding = %d) uniform %s IMG%d[%d];' % (b, t, b, n))
        for idx, k in sorted(heap_kinds.items()):
            # Kyty's image heap: set 1, binding 0, one array per image type aliasing the binding
            lines.append('layout(set = 1, binding = 0) uniform %s HEAP_%d[65536];' % (glsl_type(k), idx))
        if self.heap and self.kyty_compute:
            # the slots of a heap table (the address is in the flattened block)
            lines.append('layout(buffer_reference, std430, buffer_reference_align = 4) readonly buffer HeapSlots '
                         '{ uint v; };')
        elif self.heap:
            b = self.res['srt_binding']
            if self.res.get('srt_uniform'):
                lines.append('layout(set = 0, binding = %d, scalar) uniform FlattenedSrt { uint w[16384]; } fsrt;' % b)
            else:
                lines.append('layout(set = 0, binding = %d, std430) readonly buffer FlattenedSrt { uint w[]; } fsrt;' % b)
        nsmp = max((s['index'] + 1 for _, s in self.map.values() if s is not None), default=0)
        if self.kyty_compute:
            for variants in self.sampler_variants.values():
                nsmp = max([nsmp] + [x['index'] + 1 for x in variants])
        if nsmp:
            sb = self.res.get('sampler_binding')
            lines.append('layout(set = 0, binding = %d) uniform sampler SMP[%d];' % (51 if sb is None else sb, nsmp))
            if self.shadow:
                lines.append('layout(set = 0, binding = %d) uniform samplerShadow SMPS[%d];' % (51 if sb is None else sb,
                                                                                               nsmp))
        return '\n'.join(lines)


def glsl_type(img):
    dim = DIM_SUFFIX.get(img['dim'])
    if dim is None:
        raise Unsupported('image %d: dimension %d' % (img['index'], img['dim']))
    prefix = {NUMERIC_FLOAT: '', NUMERIC_UINT: 'u', NUMERIC_SINT: 'i'}.get(img['numeric'])
    if prefix is None:
        raise Unsupported('image %d: numeric class %d' % (img['index'], img['numeric']))
    if img['class'] == CLASS_SAMPLED:
        return '%stexture%s' % (prefix, dim)
    if img['class'] == CLASS_STORAGE:
        if img.get('atomic'):
            raise Unsupported('image %d: atomics' % img['index'])
        return '%simage%s' % (prefix, dim)
    raise Unsupported('image %d: class %d' % (img['index'], img['class']))
