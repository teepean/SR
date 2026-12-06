#!/usr/bin/env python3
# dmacount.py <candidate.comp> <emulator.spv>: do the two modules read guest memory BY ADDRESS at the same number of
# places? Static. The emulator's module (spirvEmitterMemory.cpp): one call of a load_indirect_buffer_* function per
# buffer access through a run-time descriptor (functions of 8 uints and a bool), and one call of its page-table
# dword load from the program's body per scalar dword read by address (calls made inside helper functions do not
# count). The candidate (shader-sr, prelude KYTY_DMA): kdma_load_dwords / _c / kdma_load_sub / kdma_load_format per
# buffer access, kdma_load32 / kdma_sbuf_load32 per scalar dword. A per-lane load at any alignment (global_load): the
# emulator's body calls its page-table pointer function once per dword (in a loop that may run twice), the candidate
# calls kdma_load_any once per dword.
# Prints: OK <n> buffer accesses, <m> scalar dwords | DIFF buffer accesses mine a emulator b; scalar dwords ...
# Exit code 1 on a difference. (A count, not a proof: equal numbers of different accesses would pass.)
import re, subprocess, sys
comp, spv = sys.argv[1], sys.argv[2]
text = open(comp).read()
body = text[text.index('void body()'):] if 'void body()' in text else text[text.index('void main'):]
mine_buf = len(re.findall(r'\bkdma_load_(?:dwords|dwords_c|sub|format)\(', body))
mine_scalar = len(re.findall(r'\bkdma_load32\(a_', body)) + len(re.findall(r'\bkdma_sbuf_load32\(', body))
mine_any = len(re.findall(r'\bkdma_load_any\(', body))
dis = subprocess.run(['spirv-dis', spv], capture_output=True, text=True).stdout.split('\n')
types = {}                      # function type id -> parameter type ids
for l in dis:
    m = re.match(r'\s*(%\w+) = OpTypeFunction (%\w+)((?: %\w+)*)', l)
    if m:
        types[m.group(1)] = m.group(3).split()
funcs, current, entry = {}, None, None
calls = {}                      # function -> [callee]
for l in dis:
    m = re.match(r'\s*(%\w+) = OpFunction (%\w+) \w+ (%\w+)', l)
    if m:
        current = m.group(1)
        funcs[current] = (m.group(2), types.get(m.group(3), []))
        calls[current] = []
        continue
    m = re.search(r'OpEntryPoint \w+ (%\w+)', l)
    if m:
        entry = m.group(1)
    m = re.search(r'OpFunctionCall %\w+ (%\w+)', l)
    if m and current is not None:
        calls[current].append(m.group(1))
indirect = set(f for f, (_r, params) in funcs.items() if len(params) == 9 and len(set(params[:8])) == 1 and params[8] == '%bool')
# the page table dword loads: functions (ulong) -> uint and (bool, ulong) -> uint
bda = set(f for f, (r, params) in funcs.items() if r == '%uint' and params in (['%ulong'], ['%bool', '%ulong']))
kyty_buf = sum(1 for c in calls.get(entry, []) if c in indirect)
kyty_scalar = sum(1 for c in calls.get(entry, []) if c in bda)
pointer = set(f for f, (r, params) in funcs.items() if r == '%ulong' and params == ['%ulong'])
kyty_any = sum(1 for c in calls.get(entry, []) if c in pointer)
# (an 8-bit lane load is one page-table dword load in the emulator's body: it counts with the scalar dwords there)
ok = mine_buf == kyty_buf and mine_scalar + mine_any == kyty_scalar + kyty_any
if ok:
    print('OK %d buffer accesses, %d scalar dwords, %d lane dwords by address' % (mine_buf, mine_scalar, mine_any))
else:
    print('DIFF buffer accesses mine %d emulator %d; scalar dwords mine %d emulator %d; lane dwords mine %d emulator %d' % (
        mine_buf, kyty_buf, mine_scalar, kyty_scalar, mine_any, kyty_any))
sys.exit(0 if ok else 1)
