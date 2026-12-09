# kyty_if.py - the interface of one emulator module of a compute program (a module record, <STAGE>_<hash>_<id>.gres)
#
# The emulator translates a guest program into one module per resource specialisation and binds the program's
# resources to it: the buffers the program reaches through descriptors as an array of storage buffers, the dwords its
# scalar loads read as a block of "flattened" words that the emulator fills on the CPU for every dispatch, and a block
# of push data (per buffer: the byte offset of the buffer's first byte in its bound range, its size, its stride).
# A translation that declares the same interface can replace the module one to one.
#
# The record names the bindings and, for one dispatch of the module, lists every load of the emulator's own walk of
# the program's scalar load chains: guest address, value and the slot the dword goes to (a flattened word, a word of a
# buffer descriptor, or nothing for a pointer that is only followed). Together with the dispatch's user data this ties
# the chains the translator finds in the code (gcn2glsl.scalar_reach: user pointer -> loaded pointer -> ...) to the
# emulator's slots: the address a chain node has in that dispatch is computed from the logged values, and the slot of
# a load is the slot logged for its address.
import re

DESCRIPTOR_SLOT = 0x80000000      # slot of a descriptor word: DESCRIPTOR_SLOT | source << 3 | word
NO_SLOT = 0xffffffff              # a load that is only followed (a pointer)
ZERO_TEST_SLOT = 0xfffffffe
UNREAD_SLOT = 0x40000000          # a flattened word the module does not read
RUNTIME_STRIDE = 0x3fff


def _fields(text):
    """'a 1 b 0x2 c 3+4' -> {'a': '1', 'b': '0x2', 'c': '3+4'} (name value pairs of a record line)"""
    parts = text.split()
    return {parts[k]: parts[k + 1] for k in range(0, len(parts) - 1, 2)}


# --- the module's resource plan as text (record lines srtread / dsource; the emulator's IR values)
# expression: Opcode(arg,...) | Opcode{key:value,...}(arg,...) | #hex | s<n> | v<n> | void | null | imm:<type> | ...
# "@k=" in front of an instruction names it at its first use in the record, "@k" refers to it again.
# Parsed nodes: ['op', name, [args], {attributes}], ('imm', value), ('reg', 's' | 'v', n), ('other', text)
_IDENT = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')


def parse_plan_expr(text, pos, names):
    """-> (node, position after it); names: {k: node} of the record so far"""
    c = text[pos]
    if c == '#':
        m = re.compile(r'[0-9a-fA-F]+').match(text, pos + 1)
        return ('imm', int(m.group(0), 16)), m.end()
    if text.startswith('...', pos):
        return ('other', '...'), pos + 3
    if c == '@':
        m = re.compile(r'\d+').match(text, pos + 1)
        k, pos = int(m.group(0)), m.end()
        if pos < len(text) and text[pos] == '=':
            node = ['op', '', [], {}]
            names[k] = node                 # known before its arguments: a phi can reach itself
            inner, pos = parse_plan_expr(text, pos + 1, names)
            node[1:] = inner[1:] if inner[0] == 'op' else ['?', [inner], {}]
            return node, pos
        return names.get(k, ('other', '@%d' % k)), pos
    if text.startswith('imm:', pos):
        m = _IDENT.match(text, pos + 4)
        return ('other', text[pos:m.end()]), m.end()
    m = re.compile(r'([sv])(\d+)(?![A-Za-z0-9_({])').match(text, pos)
    if m:
        return ('reg', m.group(1), int(m.group(2))), m.end()
    m = _IDENT.match(text, pos)
    if not m:
        raise ValueError('plan expression: %r at %d' % (text, pos))
    name, pos = m.group(0), m.end()
    if name in ('void', 'null'):
        return ('other', name), pos
    attributes = {}
    if pos < len(text) and text[pos] == '{':
        end = text.index('}', pos)
        for item in text[pos + 1:end].split(','):
            key, _, value = item.partition(':')
            attributes[key] = int(value, 0)
        pos = end + 1
    args = []
    if pos < len(text) and text[pos] == '(':
        pos += 1
        while text[pos] != ')':
            arg, pos = parse_plan_expr(text, pos, names)
            args.append(arg)
            if text[pos] == ',':
                pos += 1
        pos += 1
    return ['op', name, args, attributes], pos


def _is_op(node, name):
    return isinstance(node, list) and node[0] == 'op' and node[1] == name


def plan_pointer_path(node):
    """the place a pointer's low word comes from: (user register,) or the path of the dword that holds it"""
    if _is_op(node, 'GetUserData') and node[2] and node[2][0][0] == 'reg':
        return (node[2][0][2],)
    if _is_op(node, 'LoadAddressU32'):
        return plan_load_path(node)
    return None


def plan_load_path(node):
    """LoadAddressU32{off:o}(GetAddressResource(low, high), 0, ...): the dword at [pointer] + o, as the path
    (user register, offset, offset, ..., o): the same key gcn2glsl.scalar_reach gives a load (node path + offset)"""
    if not _is_op(node, 'LoadAddressU32') or len(node[2]) < 2 or 'off' not in node[3]:
        return None
    handle, register_offset = node[2][0], node[2][1]
    if not _is_op(handle, 'GetAddressResource') or not handle[2] or register_offset != ('imm', 0):
        return None
    base = plan_pointer_path(handle[2][0])
    return None if base is None else base + (node[3]['off'],)


class Buffer:
    def __init__(self, index, f):
        self.index = index
        self.pc = int(f['pc'], 0)
        self.source = int(f['source'])
        self.descriptor_index = int(f['descriptor_index'])
        self.uniform_index = int(f['uniform_index'])
        self.max_byte_extent = int(f['max_byte_extent'])
        self.packed_stride = int(f['stride'], 0)
        self.format = int(f['format'])
        self.swizzle = int(f['swizzle'], 0)
        self.read, self.written, self.atomic = int(f['read']), int(f['written']), int(f['atomic'])
        self.formatted, self.scalar, self.live = int(f['formatted']), int(f['scalar']), int(f['live'])
        self.constant_only = int(f['constant_only'])
        self.indirect_root = int(f['indirect_root'])
        self.runtime_stride = (self.packed_stride & RUNTIME_STRIDE) == RUNTIME_STRIDE
        self.stride_slot = None           # push dword of the stride (buffers with a run-time stride)
        self.descriptor = []              # the descriptor's dwords in the recorded dispatch


class Record:
    def __init__(self, path):
        self.path = path
        self.module, self.push, self.compute, self.flags = {}, {}, {}, {}
        self.bindings = {}                # kind name -> (binding, count)
        self.buffers, self.user, self.flat = [], [], []
        self.user_registers = []          # SGPRs whose values the module gets, in shader data order (dwords 0..)
        self.loads = []                   # (address, value, slot) of the recorded walk
        self.walk_ok = False
        # the static record (computegres2): the module's resource plan
        self.plan = None                  # fields of the srtplan line (None: a record with a recorded walk instead)
        self.plan_reads = []              # (flat offset, pc, node)
        self.plan_sources = {}            # descriptor source index -> [node of each descriptor word]
        self.indirect_sources = set()     # descriptor sources the program reads from a table at run time
        self.descriptor_word_flat = []
        names = {}
        for line in open(path):
            line = line.rstrip('\n')
            if not line:
                continue
            head, _, rest = line.partition(' ')
            if head == 'module':
                self.module = _fields(rest)
            elif head == 'push_data':
                self.push = _fields(rest)
            elif head == 'binding':
                f = _fields(rest)
                self.bindings[f['kind']] = (int(f['binding']), int(f.get('count', '1')))
            elif head == 'flags':
                self.flags = {k: int(v) for k, v in _fields(rest).items()}
            elif head == 'buffer':
                index, _, fields = rest.partition(' ')
                self.buffers.append(Buffer(int(index), _fields(fields)))
            elif head == 'compute':
                m = re.match(r'threads (\d+) (\d+) (\d+) wave (\d+) lds_dwords (\d+) lds_storage (\d+)', rest)
                self.compute = {'threads': tuple(int(m.group(k)) for k in (1, 2, 3)), 'wave': int(m.group(4)),
                                'lds_dwords': int(m.group(5)), 'lds_storage': int(m.group(6))}
            elif head == 'user_data_registers':
                self.user_registers = [int(x) for x in rest.split()]
            elif head == 'user':
                self.user = [int(x, 16) for x in rest.split()]
            elif head == 'flat':
                self.flat = [int(x, 16) for x in rest.split()]
            elif head == 'bufval':
                parts = rest.split()
                self.buffers[int(parts[0])].descriptor = [int(x, 16) for x in parts[1:]]
            elif head == 'srtwalk':
                self.walk_ok = rest.startswith('ok 1')
            elif head == 'srtload':
                parts = rest.split()
                self.loads.append((int(parts[0], 16), int(parts[1], 16), int(parts[3], 16)))
            elif head == 'srtplan':
                self.plan = _fields(rest) if not rest.startswith('none') else None
            elif head == 'srtread':
                flat, _, more = rest.partition(' pc ')
                pc, _, expression = more.partition(' ')
                self.plan_reads.append((int(flat), int(pc, 0), parse_plan_expr(expression, 0, names)[0]))
            elif head == 'dsource':
                first, *words = rest.split(' ; ')
                self.plan_sources[int(first.split()[0])] = [parse_plan_expr(w, 0, names)[0] for w in words]
                fields = first.split()
                if 'indirect' in fields and fields[fields.index('indirect') + 1] == '1':
                    self.indirect_sources.add(int(fields[0]))
            elif head == 'dwflat':
                self.descriptor_word_flat = [int(x, 16) for x in rest.split()]
        # an empty buffer: specialised stride 0 and a descriptor the program takes from a table at run time: the
        # emulator's module makes no access through it (a load gives 0, a store does nothing)
        for b in self.buffers:
            b.empty = b.packed_stride == 0 and b.source in self.indirect_sources
        mo = int(self.push.get('memory_offset', '0'))
        self.memory_offset_dword = mo
        self.memory_size_dword = int(self.push.get('memory_size', '0'))
        stride_start, stride_count = (int(x) for x in self.push.get('strides', '0+0').split('+'))
        # the module's shader data (user data, buffer offsets, sizes, strides): dwords of the push constants from
        # push_data_start on, or a storage buffer of its own (binding ShaderData) when the record says -1
        self.push_start = int(self.module.get('push_data_start', '0'))
        # the flattened block is a uniform buffer or a storage buffer (the descriptor type must match the module's)
        self.flat_uniform = self.push.get('flattened_srt_uniform', '1') == '1'
        # a buffer with a run-time stride has its stride at the stride dwords' start + its descriptor index
        for b in self.buffers:
            if b.runtime_stride and b.descriptor_index < stride_count:
                b.stride_slot = stride_start + b.descriptor_index
        self.value_at = {}                # guest address -> dword value (recorded dispatch)
        self.slot_at = {}                 # guest address -> slots of the dword
        for address, value, slot in self.loads:
            self.value_at[address] = value
            self.slot_at.setdefault(address, [])
            if slot not in self.slot_at[address]:
                self.slot_at[address].append(slot)
        self.by_source = {b.source: b for b in self.buffers}
        # the four words of every walked buffer descriptor (the walk marks words 0 and 1 with the descriptor's
        # source; the words behind them belong to it too)
        self.desc_at = {}                 # guest address -> (buffer, word)
        self.other_descriptor = False     # a marked descriptor that is no buffer (image, sampler)
        for address, _value, slot in self.loads:
            if slot in (NO_SLOT, ZERO_TEST_SLOT) or not slot & DESCRIPTOR_SLOT:
                continue
            source, word = (slot & ~DESCRIPTOR_SLOT) >> 3, slot & 7
            b = self.by_source.get(source)
            if b is None:
                self.other_descriptor = True
            elif word == 0:
                for w in range(4):
                    self.desc_at[address + 4 * w] = (b, w)

    # --- the static plan: scalar loads and descriptor words by their path from the user data
    def plan_paths(self):
        """({path: flat offset} of the plain scalar loads, {path: (source index, word)} of the descriptor words that
        are loaded dwords, [flat offsets whose load has no such path]). A path is (user register, offset, ..., offset):
        the pointer in user registers r, r + 1; each offset but the last loads the next pointer; the last one is the
        dword itself."""
        flat, unknown = {}, []
        self.user_buffer_flat = {}        # (first user register of an inline V#, byte offset) -> flat offset
        self.const_flat_by_path = {}      # path of a constant buffer dword through a loaded V# -> flat offset
        for offset, _pc, node in self.plan_reads:
            path = plan_load_path(node)
            if path is None and _is_op(node, 'ReadConstBuffer') and 'off' in node[3] and len(node[2]) >= 2 and \
                    node[2][1] == ('imm', 0) and _is_op(node[2][0], 'GetBufferResource') and len(node[2][0][2]) == 4:
                # a dword of a constant buffer at a constant offset. Its V# is four loaded dwords: the same path as
                # an address load through the V#'s base (gcn2glsl.scalar_reach's 'vsharp' node, then the offset);
                # or the V# is inline in four user registers
                words = node[2][0][2]
                base = plan_load_path(words[0])
                if base is not None:
                    path = base + (node[3]['off'],)
                    self.const_flat_by_path.setdefault(path, offset)
                elif all(_is_op(w, 'GetUserData') and w[2] and w[2][0][0] == 'reg' for w in words) and \
                        [w[2][0][2] for w in words] == list(range(words[0][2][0][2], words[0][2][0][2] + 4)):
                    self.user_buffer_flat.setdefault((words[0][2][0][2], node[3]['off']), offset)
                    continue
            if path is None:
                unknown.append(offset)
            else:
                flat.setdefault(path, offset)
        words = {}
        for source, nodes in self.plan_sources.items():
            for word, node in enumerate(nodes):
                path = plan_load_path(node)
                if path is not None:
                    words.setdefault(path, (source, word))
        self.flat_by_path = flat          # (user register, offset, ..., offset) -> flat offset
        return flat, words, unknown

    def const_buffer_flat(self, key, offset):
        """the flattened word of the dword at `offset` of a constant buffer whose V# registers have the value
        numbers `key` (BufferMap.keys): a V# inline in four user registers, or four dwords loaded through a pointer
        chain from the user data. None: the plan does not read that dword on the CPU."""
        def pointer_path(src):
            lo = src[0] if src else None
            if not isinstance(lo, tuple):
                return None
            if lo[0] == 'user':
                return (lo[1],)
            if lo[0] == 'load' and not lo[1] and isinstance(lo[3], tuple) and lo[3][0] == 'imm':
                base = pointer_path(lo[2])
                return None if base is None else base + (lo[3][1] + lo[4],)
            return None
        if key is None or len(key) != 4 or not all(isinstance(e, tuple) for e in key):
            return None
        if all(e[0] == 'user' for e in key) and [e[1] for e in key] == list(range(key[0][1], key[0][1] + 4)):
            return self.user_buffer_flat.get((key[0][1], offset))
        first = key[0]
        if first[0] == 'load' and not first[1] and isinstance(first[3], tuple) and first[3][0] == 'imm' and \
                all(e[:4] == first[:4] and e[4] == first[4] + 4 * w for w, e in enumerate(key)):
            base = pointer_path(first[2])
            if base is not None:
                return self.const_flat_by_path.get(base + (first[3][1] + first[4], offset))
        return None

    def plan_tables(self, nodes):
        """The static record's plan in the shape the translator keys its loads by: every chain node (gcn2glsl.
        scalar_reach) gets a made-up base address of its own, a dword of the plan becomes that base + its offset.
        Returns (base per node, {address: flat slot}, {address: (buffer, word)} for buffer descriptors, the set of
        addresses whose dwords the translation does not need: descriptor words of images and samplers, and the
        number of plan loads that have no node in the translator's chains)."""
        paths, bases, index = [], [], {}
        for kind, a, b, _extent in nodes:
            if kind == 'user':
                path = (a,)
            else:                         # 'load' and 'vsharp': reached through the dwords at parent + offset
                parent = paths[a] if a < len(paths) else None
                path = None if parent is None else parent + (b,)
            paths.append(path)
            bases.append((len(bases) + 1) << 36)
            if path is not None:
                index.setdefault(path, len(bases) - 1)
        flat, words, _unknown = self.plan_paths()

        def address(path):
            node = index.get(path[:-1])
            return None if node is None else bases[node] + path[-1]
        slots, descriptors, unneeded, lost = {}, {}, set(), 0
        for path, slot in flat.items():
            a = address(path)
            if a is None:
                lost += 1
            else:
                slots[a] = slot
        for path, (source, word) in words.items():
            a = address(path)
            if a is None:
                continue
            b = self.by_source.get(source)
            if b is None:
                unneeded.add(a)
            else:
                descriptors[a] = (b, word)
        return bases, slots, descriptors, unneeded, lost

    # --- chain nodes (gcn2glsl.scalar_reach) in the recorded dispatch
    def pointer_at(self, address):
        lo, hi = self.value_at.get(address), self.value_at.get(address + 4)
        if lo is None or hi is None:
            return None
        return lo | ((hi & 0xffff) << 32)

    def node_bases(self, nodes):
        """the guest address of every chain node in the recorded dispatch (None: not walked)"""
        bases = []
        for kind, a, b, _extent in nodes:
            if kind == 'user':
                bases.append(self.user[a] | ((self.user[a + 1] & 0xffff) << 32) if a + 1 < len(self.user) else None)
            else:                         # 'load' and 'vsharp': a pointer / a descriptor's base at parent + offset
                parent = bases[a] if a < len(bases) else None
                bases.append(self.pointer_at(parent + b) if parent is not None else None)
        return bases

    def descriptor_word(self, address):
        """(buffer, word) when the dword at a guest address is a word of a buffer descriptor"""
        return self.desc_at.get(address)

    def scalar_slots(self, addresses):
        """The flattened words of the plain scalar loads. The emulator numbers the flattened words in two passes:
        first the descriptor and pointer words of the resources its memory operations use, then the scalar loads in
        program order, equal loads once. `addresses`: the guest addresses (recorded dispatch) of the program's scalar
        load dwords that are neither descriptor words nor followed pointers, in program order, each once. They take
        the last len(addresses) flattened words. Checked against the record: every word must hold the value the walk
        read at its address. Returns ({address: slot}, None) or (None, the reason it does not fit)."""
        first = len(self.flat) - len(addresses)
        if first < 0:
            return None, '%d scalar loads for %d flattened words' % (len(addresses), len(self.flat))
        slots = {}
        for k, address in enumerate(addresses):
            value = self.value_at.get(address)
            if value is None:
                return None, 'the walk did not read 0x%x' % address
            if self.flat[first + k] != value:
                return None, 'flattened word %d is %08x, the load at 0x%x read %08x' % (
                    first + k, self.flat[first + k], address, value)
            slots[address] = first + k
        return slots, None

    # --- declarations
    def buffer_count(self):
        return self.bindings.get('Buffers', (0, 0))[1]

    def handle_word(self, buffer, word):
        """the GLSL expression of word 0..3 of the handle the translation keeps in the SGPRs of a V#: buffer index
        and the offset of its first byte, stride, size in bytes, swizzle and format"""
        if buffer.descriptor_index < 0:
            return '0u'             # a buffer the module does not bind: no access goes through this handle
        if word == 0:
            return '%du | (%s << 8)' % (buffer.descriptor_index, self.offset_expr(buffer))
        if word == 1:
            return '%s << 16' % self.stride_expr(buffer)
        if word == 2:
            return self.size_expr(buffer)
        return '0x%xu' % self.descriptor_word3(buffer)

    def user_descriptor_words(self):
        """{user register: (buffer, word)}: buffer descriptor words the program has inline in its user data (a V# in
        user registers), from the plan's descriptor sources"""
        out = {}
        for source, nodes in self.plan_sources.items():
            b = self.by_source.get(source)
            if b is None:
                continue
            for word, node in enumerate(nodes):
                if _is_op(node, 'GetUserData') and node[2] and node[2][0][0] == 'reg' and word < 4:
                    out[node[2][0][2]] = (b, word)
        return out

    def descriptor_flat(self, buffer, word):
        """the flattened word that mirrors word `word` of the buffer's descriptor for the module (the plan's
        descriptor_word_flat, indexed by source * 8 + word), or None"""
        k = buffer.source * 8 + word
        if 0 <= k < len(self.descriptor_word_flat) and self.descriptor_word_flat[k] != NO_SLOT:
            return self.descriptor_word_flat[k]
        return None

    def descriptor_word3(self, buffer):
        """word 3 of the buffer's descriptor as far as the module is specialised on it: the swizzle and the format"""
        return (buffer.swizzle & 0xfff) | ((buffer.format & 0x7f) << 12)

    def data_expr(self, dword):
        """shader data dword k as the module reads it"""
        if self.push_start >= 0:
            return 'pc.w[%du]' % (self.push_start + dword)
        return 'kdata.d[%du]' % dword

    def offset_expr(self, buffer):
        """byte offset of the buffer's first byte in its bound range (8 bits per buffer, four per dword)"""
        k = buffer.descriptor_index
        return '((%s >> %du) & 0xffu)' % (self.data_expr(self.memory_offset_dword + k // 4), 8 * (k % 4))

    def size_expr(self, buffer):
        return self.data_expr(self.memory_size_dword + buffer.descriptor_index)

    def stride_expr(self, buffer):
        if buffer.stride_slot is not None:
            return self.data_expr(buffer.stride_slot)
        return '%du' % (buffer.packed_stride & RUNTIME_STRIDE)


class BufferMap:
    """Which of the module's buffers an access goes to, for the buffers whose descriptor the program loads with an
    s_buffer_load: a V# kept in a table that the program indexes at run time (the plan's "indirect" descriptor
    sources: no path from the user data names their words). The emulator finds such a buffer on the CPU for every
    dispatch and binds it like any other, so the module only has to know which binding an access uses.

    The record names every buffer's first use (pc). The emulator merges uses by the source of the descriptor's
    dwords; value numbers of the scalar registers in program order follow that (user data, loads keyed by the value
    numbers of their base and offset, copies; any other write is a value of its own), as images.ImageMap does for
    images: an access whose V# registers have the value numbers of a first use's V# goes to that first use's buffer.

      source[offset]     the buffer an access instruction (vector buffer access or s_buffer_load) goes to
      table[offset]      the same, only for accesses whose V# an s_buffer_load produced (the others keep the handle
                         their registers got at the load of their descriptor)
      words[(offset, k)] dword k of a scalar load's destination is word w of such a table V#: (buffer, w). The
                         translation needs no value there unless the plan mirrors the word in the flattened block.
      value_uses         [(offset, text)] instructions that read such a word as a number without a mirrored word
      notes              what was left unmatched
    """

    def __init__(self, insts, record, all_sgpr_defs, user_sgprs, constant_dwords, relax_offsets):
        self.source, self.table, self.words, self.value_uses, self.notes = {}, {}, {}, [], []
        self.keys = {}                    # access instruction offset -> value numbers of its V#'s four registers
        self.producers = {}               # access instruction offset -> per V# word: (scalar load offset, dword) or None
        loaded = {}                       # SGPR -> (scalar load offset, dword index) of the load that wrote it
        self.unmatched = []               # [(offset, text)] accesses through a table V# that fit no buffer of the record
        self.multi = {}                   # access offset -> the record's buffers of its table field, when several fit
        self.addr_keys = {}               # global_load / global_store offset -> value numbers of its SGPR base pair
        self.unanchored = 0               # accesses of any kind that fit no first use
        self.picked = {}                  # access offset -> buffer, of several with the same V# numbers (srcpick1)
        vn = {r: ('user', r) for r in range(user_sgprs)}
        keys, dests, order = {}, {}, []

        def number(r):
            return vn.get(r, ('undef', r))

        def access_vsharp(i):
            b = i.base
            if b.startswith(('buffer_load', 'buffer_store', 'buffer_atomic')) and len(i.ops) >= 3:
                return i.ops[2]
            if b.startswith('s_buffer_load_dword') and len(i.ops) >= 2:
                return i.ops[1]
            return None

        snapshots = {}                    # instruction offset -> value numbers of its scalar sources before it
        for i in insts:
            b = i.base
            vs = access_vsharp(i)
            if vs is not None and vs.kind == 'reg' and vs.file == 's':
                keys[i.off] = tuple(number(vs.first + k) for k in range(4))
                self.producers[i.off] = tuple(loaded.get(vs.first + k) for k in range(4))
            if b.startswith(('global_load', 'global_store')) and len(i.ops) >= 3 and i.ops[2].kind == 'reg' and \
                    i.ops[2].file == 's' and i.ops[2].count >= 2:
                self.addr_keys[i.off] = (number(i.ops[2].first), number(i.ops[2].first + 1))
            # the scalar sources: every operand but the first, and the first too where it is read (compares)
            sources = list(i.ops[1:]) if i.ops else []
            if i.ops and b.startswith(('s_cmp', 's_bitcmp', 'buffer_store', 'ds_write')):
                sources.append(i.ops[0])
            snapshots[i.off] = [(o, [number(o.first + k) for k in range(o.count)]) for o in sources
                                if o.kind == 'reg' and o.file == 's']
            defs = [int(r[1:]) for r in all_sgpr_defs(i)]
            new = {}
            if b.startswith(('s_load_dword', 's_buffer_load_dword')) and i.ops and i.ops[0].kind == 'reg':
                d, base, off = i.ops[0], i.ops[1], i.ops[2]
                imm = int(i.mods.get('offset', '0'), 0)
                if off.kind == 'const':
                    o = ('imm', off.value + imm)
                elif off.kind == 'null':
                    o = ('imm', imm)
                else:
                    o = ('reg', number(off.first), imm)
                src = tuple(number(base.first + k) for k in range(base.count))
                for k in range(d.count):
                    new[d.first + k] = ('load', b.startswith('s_buffer'), src, o, 4 * k)
                dests[i.off] = [new[d.first + k] for k in range(d.count)]
            elif b in ('s_mov_b32', 's_mov_b64') and len(i.ops) == 2 and i.ops[0].kind == 'reg' and \
                    i.ops[1].kind == 'reg' and i.ops[1].file == 's':
                for k in range(i.ops[0].count):
                    new[i.ops[0].first + k] = number(i.ops[1].first + k)
            elif i.ops and i.ops[0].kind == 'reg' and constant_dwords(i) is not None:
                for k, v in enumerate(constant_dwords(i)):
                    new[i.ops[0].first + k] = ('const', v)
            copies = {}
            if b in ('s_mov_b32', 's_mov_b64') and len(i.ops) == 2 and i.ops[0].kind == 'reg' and \
                    i.ops[1].kind == 'reg' and i.ops[1].file == 's':
                copies = {i.ops[0].first + k: loaded.get(i.ops[1].first + k) for k in range(i.ops[0].count)}
            for r in defs:
                vn[r] = new.get(r, ('def', i.off, r))
                loaded.pop(r, None)
                if copies.get(r) is not None:
                    loaded[r] = copies[r]
            if b.startswith(('s_load_dword', 's_buffer_load_dword')) and i.ops and i.ops[0].kind == 'reg':
                for k in range(i.ops[0].count):
                    loaded[i.ops[0].first + k] = (i.off, k)
            order.append(i)

        def from_table(key):
            """(table V# numbers, offset key, byte offset of word 0) when the four words are consecutive dwords of
            one s_buffer_load's value"""
            first = key[0]
            if not (isinstance(first, tuple) and len(first) == 5 and first[0] == 'load' and first[1]):
                return None
            for w in range(1, 4):
                e = key[w]
                if not (isinstance(e, tuple) and len(e) == 5 and e[:4] == first[:4] and e[4] == first[4] + 4 * w):
                    return None
            return first[2], first[3], first[4]

        # anchors: the record's buffers by the V# of their first use
        anchors, relaxed = {}, {}
        for b in record.buffers:
            key = keys.get(b.pc)
            if key is None:
                self.notes.append('buffer %d: its first use (pc %#x) is no buffer access of the program' % (b.index, b.pc))
                continue
            anchors.setdefault(key, []).append(b)
            relaxed.setdefault(relax_offsets(key), []).append(b)
        by_offset = {i.off: i for i in order}

        def pick(candidates, inst):
            """one buffer of several with the same V#: the emulator keeps a resource per kind of use"""
            if len(candidates) <= 1:
                return candidates[0] if candidates else None
            scalar = inst.base.startswith('s_buffer_load')
            formatted = 'format' in inst.base
            fit = [b for b in candidates if bool(b.scalar) == scalar and (scalar or bool(b.formatted) == formatted)]
            return fit[0] if len(fit) == 1 else None

        self.keys = keys
        signatures, loose = {}, {}        # (table numbers, offset key, offset of word 0) -> buffer
        for off, key in keys.items():
            inst = by_offset[off]
            candidates = anchors.get(key)
            if candidates is not None:
                b = pick(candidates, inst)
                if b is None and len(candidates) > 1:
                    # one descriptor loaded at several places: the emulator keeps a buffer per load place (its
                    # descriptor sources are the loads' captures); the buffer whose first use took its V# from the
                    # same load instructions as this access (srcpick1)
                    mine = self.producers.get(off)
                    same = [c for c in candidates if mine and None not in mine and self.producers.get(c.pc) == mine]
                    b = same[0] if len(same) == 1 else (pick(same, inst) if len(same) > 1 else None)
                    if b is not None:
                        self.picked[off] = b
                    else:
                        self.multi[off] = list(candidates)
            else:
                # no first use with these numbers: the emulator merges the uses of one table field whatever the
                # record index, so the buffer whose first use took the same field; only when it is the only one
                candidates = relaxed.get(relax_offsets(key), [])
                b = candidates[0] if len(candidates) == 1 else None
                if len(candidates) > 1:
                    self.multi[off] = list(candidates)
            if b is None:
                self.unanchored += 1
                if from_table(key) is not None:
                    # the module has no binding for it: the emulator's module reads such a buffer by its guest
                    # address (through the page table), which this interface does not have yet
                    self.unmatched.append((off, inst.text))
                    self.notes.append('%05x %s: %d buffers of the record fit its table V#' % (
                        off, inst.text, len(candidates)))
                continue
            self.source[off] = b
            produced = from_table(key)
            if produced is not None:
                self.table[off] = b
                if off in self.picked:
                    continue        # the signature of such a load names two buffers: words by producers below
                for store, sig in ((signatures, produced), (loose, relax_offsets(produced))):
                    old = store.get(sig)
                    store[sig] = b if old is None or old is b else False       # False: two buffers, not used

        # the dwords of scalar loads that are words of those descriptors
        for off, numbers in dests.items():
            for k, e in enumerate(numbers):
                if not e[1]:
                    continue
                for w in range(4):
                    sig = (e[2], e[3], e[4] - 4 * w)
                    b = signatures.get(sig)
                    if b is None:
                        b = loose.get(relax_offsets(sig))
                    if b:
                        self.words[(off, k)] = (b, w)
                        break
        # the words of table V#s whose buffer was picked by load place (srcpick1): by the access's producers
        for off, b in self.picked.items():
            if off in self.table:
                for w, p in enumerate(self.producers.get(off) or ()):
                    if p is not None:
                        self.words[p] = (b, w)
        # scalar load dwords the program computes with: read by an instruction as anything but the V# of an access, the
        # pointer of a scalar load, the descriptors of an image instruction or the source of a copy
        numeric = set()
        for i in order:
            if i.base in ('s_mov_b32', 's_mov_b64'):
                continue
            skip = [access_vsharp(i)]
            if i.base.startswith('s_load_dword') and len(i.ops) >= 2:
                skip.append(i.ops[1])
            if i.base.startswith('image_'):
                skip += list(i.ops[2:4])
            for o, numbers in snapshots[i.off]:
                if any(o is x for x in skip):
                    continue
                numeric.update(e for e in numbers if isinstance(e, tuple) and e[0] == 'load')
        self.numeric_loads = set((off, k) for off, numbers in dests.items() for k, e in enumerate(numbers)
                                 if e in numeric)
        # a word of such a descriptor read as a number (not as the V# of an access, not copied on): the module would
        # need its value
        marked = {}
        for (off, k), bw in self.words.items():
            marked[dests[off][k]] = bw
        for i in order:
            vs = access_vsharp(i)
            if i.base in ('s_mov_b32', 's_mov_b64'):
                continue
            for o, numbers in snapshots[i.off]:
                if o is vs:
                    continue
                for e in numbers:
                    bw = marked.get(e)
                    if bw is not None and record.descriptor_flat(bw[0], bw[1]) is None:
                        self.value_uses.append((i.off, i.text))
