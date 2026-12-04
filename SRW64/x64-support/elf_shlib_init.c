/**
 *
 *  Copyright (C) 2026 SRW64 authors
 *
 *  Permission is hereby granted, free of charge, to any person obtaining a copy of
 *  this software and associated documentation files (the "Software"), to deal in
 *  the Software without restriction, including without limitation the rights to
 *  use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies
 *  of the Software, and to permit persons to whom the Software is furnished to do
 *  so, subject to the following conditions:
 *
 *  The above copyright notice and this permission notice shall be included in all
 *  copies or substantial portions of the Software.
 *
 *  THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
 *  IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
 *  FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
 *  AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
 *  LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
 *  OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
 *  SOFTWARE.
 *
 */

/*
 * Initialization of a recompiled shared library (SRW64, ELF shared library):
 * GOT slots of the original library which contain the TLS module ID of the library itself
 * (R_X86_64_DTPMOD64 without symbol, local dynamic TLS) get the module ID, then the original
 * DT_INIT function (_init) is called.
 *
 *   gcc -c -O2 -fPIC elf_shlib_init.c -o elf_shlib_init.o
 *   ld -shared ... output.o elf_shlib_init.o -init=srw_shlib_init ...
 */

#define _GNU_SOURCE
#include <link.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>

extern uint64_t srw_tls_modid_count __attribute__((visibility("hidden")));
extern uint64_t srw_tls_modid_slots[] __attribute__((visibility("hidden")));
extern void _init(void);

void srw_shlib_init(void);

static int find_module(struct dl_phdr_info *info, size_t size, void *data)
{
    uintptr_t self;
    int index;

    (void)size;
    self = (uintptr_t)&srw_shlib_init;
    for (index = 0; index < info->dlpi_phnum; index++)
    {
        const ElfW(Phdr) *ph = &(info->dlpi_phdr[index]);
        if (ph->p_type == PT_LOAD && self >= info->dlpi_addr + ph->p_vaddr && self < info->dlpi_addr + ph->p_vaddr + ph->p_memsz)
        {
            *(size_t *)data = info->dlpi_tls_modid;
            return 1;
        }
    }
    return 0;
}

void srw_shlib_init(void)
{
    if (srw_tls_modid_count != 0)
    {
        size_t modid;
        uint64_t index;

        modid = 0;
        dl_iterate_phdr(find_module, &modid);
        if (modid == 0)
        {
            fprintf(stderr, "srw_shlib_init: TLS module ID of the library not found\n");
            abort();
        }
        for (index = 0; index < srw_tls_modid_count; index++)
        {
            *(uint64_t *)(uintptr_t)srw_tls_modid_slots[index] = modid;
        }
    }

    _init();
}
