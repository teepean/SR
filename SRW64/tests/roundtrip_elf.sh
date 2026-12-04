#! /bin/sh
#
# Recompiles 64-bit Linux executable (ELF64, statically or dynamically linked, PIE) or shared library
# with SRW64 into new Linux executable (shared library).
#
# usage: roundtrip_elf.sh <executable> <work directory>
#
# The work directory may contain SCI files (they are used by SRW64).
# SRW64 writes linker script <name>.ld, which places the original sections (except code)
# at their original addresses and the recompiled code at a new address.
# Dynamically linked executables are linked with stub libraries created by mkstubs_elf.py
# from file <name>.imports (the real libraries are used at runtime).
#
# Result: <work directory>/<name>_srw64
#
# Environment variables:
#   SRW64 - path to SRW64 executable (default: ../SRW64.exe relative to this script)
#   LD    - linker (default: ld)
#   LDFLAGS_EXTRA - additional linker arguments after the object file (e.g. objects or libraries with replacement code:
#           "hooks.o" or "-L/path -lname -rpath \$ORIGIN/dir")
#

TESTS_DIR=$(cd "$(dirname "$0")" && pwd)
SRW64_DIR=$(dirname "$TESTS_DIR")
SRW64=${SRW64:-$SRW64_DIR/SRW64.exe}
LD=${LD:-ld}
SUPPORT_DIR=$SRW64_DIR/x64-support
REPAIR=$SRW64_DIR/../SRW64-games/template/repair_short_jumps.py

if [ $# -lt 2 ]; then
    echo "usage: $0 <executable> <work directory>"
    exit 1
fi

EXE_PATH=$1
WORK_DIR=$2
NAME=$(basename "$EXE_PATH")

mkdir -p "$WORK_DIR" || exit 1
cp "$EXE_PATH" "$WORK_DIR/$NAME" || exit 1
cd "$WORK_DIR" || exit 1

[ -f misc.inc ] || : > misc.inc
[ -f extern.inc ] || : > extern.inc

# recompile
"$SRW64" "$NAME" "$NAME.asm" > srw64.out 2> srw64.err || { echo "SRW64 failed:"; tail -5 srw64.err; exit 1; }

# assemble (short jumps which are out of range are repaired)
cp "$REPAIR" . || exit 1
PASS=0
while :; do
    nasm -f elf64 -O1 -w-number-overflow -i"$SUPPORT_DIR/" "$NAME.asm" -o "$NAME.o" 2> a.a && break
    if grep "error" a.a | grep -q -v "short jump is out of range"; then
        echo "NASM failed:"
        grep "error" a.a | head -5
        exit 1
    fi
    PASS=$((PASS + 1))
    if [ $PASS -ge 10 ]; then
        echo "NASM failed (short jumps)"
        exit 1
    fi
    python3 repair_short_jumps.py
done

# symbols which aren't valid in assembler get their names
if [ -f "$NAME.symrename" ]; then
    objcopy @"$NAME.symrename" "$NAME.o" || { echo "renaming of symbols failed"; exit 1; }
fi

# link (sections are placed by the generated linker script)
# (--eh-frame-hdr: the unwinder finds the new .eh_frame of the recompiled code using PT_GNU_EH_FRAME)
if grep -q "^	Shared library" srw64.err; then
    # shared library: linked again as shared library (same soname), the initialization wrapper fills TLS module IDs
    # (x64-support/elf_shlib_init.c) and calls the original DT_INIT function
    LINK_ARGS=$(python3 "$TESTS_DIR/mkstubs_elf.py" "$NAME.imports" stubs | sed 's/-dynamic-linker [^ ]*//') || { echo "creating stub libraries failed"; exit 1; }
    SONAME=$(readelf -dW "$NAME" | sed -n 's/.*(SONAME).*\[\(.*\)\]/\1/p')
    ${CC:-gcc} -c -O2 -fPIC "$SUPPORT_DIR/elf_shlib_init.c" -o elf_shlib_init.o || { echo "compiling elf_shlib_init.c failed"; exit 1; }
    # shellcheck disable=SC2086
    "$LD" -shared -z noexecstack ${SONAME:+-soname "$SONAME"} $LINK_ARGS --eh-frame-hdr -T "$NAME.ld" "$NAME.o" elf_shlib_init.o -init=srw_shlib_init $LDFLAGS_EXTRA -o "${NAME}_srw64" 2> ld.err || { cat ld.err; echo "linking failed"; exit 1; }
elif [ -f "$NAME.imports" ]; then
    # dynamically linked executable: stub libraries with imported symbols (the real libraries are used at runtime)
    LINK_ARGS=$(python3 "$TESTS_DIR/mkstubs_elf.py" "$NAME.imports" stubs) || { echo "creating stub libraries failed"; exit 1; }
    # shellcheck disable=SC2086
    "$LD" $LINK_ARGS -E --eh-frame-hdr -T "$NAME.ld" "$NAME.o" $LDFLAGS_EXTRA -o "${NAME}_srw64" 2> ld.err || { cat ld.err; echo "linking failed"; exit 1; }
else
    # shellcheck disable=SC2086
    "$LD" -static --eh-frame-hdr -T "$NAME.ld" "$NAME.o" $LDFLAGS_EXTRA -o "${NAME}_srw64" 2> ld.err || { cat ld.err; echo "linking failed"; exit 1; }
fi

# post-link fixups: objects copied from shared libraries (COPY relocations) stay at their original addresses,
# program headers of the original executable which the linker doesn't create
FIXUP_FILES=""
if [ -f "$NAME.imports" ] && grep -q "^copy " "$NAME.imports"; then
    FIXUP_FILES="$NAME.imports"
fi
if [ -f "$NAME.phdrs" ]; then
    FIXUP_FILES="$FIXUP_FILES $NAME.phdrs"
fi
if [ -n "$FIXUP_FILES" ]; then
    # shellcheck disable=SC2086
    python3 "$TESTS_DIR/fixup_elf.py" "${NAME}_srw64" $FIXUP_FILES > fixup.log || { cat fixup.log; echo "post-link fixups failed"; exit 1; }
fi
if [ -s ld.err ]; then
    cat ld.err >&2
fi

echo "$WORK_DIR/${NAME}_srw64"
