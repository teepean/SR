#!/bin/sh
#
# Recompiles a guest library of a PS5 game which a relinker (AnyPS5 / AnyKyty) has converted to a Linux shared
# library (e.g. app0/sce_module/libc.prx.guest.prx: ET_DYN without section headers, exports and imports by NID)
# with SRW64 into a native shared library with the same soname, exports, imports and TLS.
#
# usage: build.sh <converted library> <work directory>
#
# Result: <work directory>/<name>_srw64 -- use it in place of the converted library (same path: the runpath is
# relative to it), e.g. without changing the game directory:
#   bwrap --dev-bind / / --ro-bind <work directory>/<name>_srw64 <game>/app0/sce_module/<name> <launcher>
# The build is checked against the input with SRW64/tests/compare_code.py (all instructions).
#

SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd)
SRW64_DIR=$(cd "$SCRIPT_DIR/../../../SRW64" && pwd)

if [ $# -lt 2 ]; then
    echo "usage: $0 <converted library> <work directory>"
    exit 1
fi

LIB=$1
WORK_DIR=$2
NAME=$(basename "$LIB")

mkdir -p "$WORK_DIR" || exit 1
# no original code is kept: a jump into the original code would crash instead of running it unnoticed
[ -f "$WORK_DIR/SR.cfg" ] || echo "keep_original_code=no" > "$WORK_DIR/SR.cfg"

# -z now: the converted libraries are linked with BIND_NOW
RESULT=$(LDFLAGS_EXTRA="-z now $LDFLAGS_EXTRA" "$SRW64_DIR/tests/roundtrip_elf.sh" "$LIB" "$WORK_DIR") || { echo "$RESULT"; exit 1; }
grep -E "^Warning|^Error|TLS module ID|exported symbols" "$WORK_DIR/srw64.err"

# compare all recompiled instructions with the original (load bias of the library: "Position independent executable: load address")
BIAS=$(sed -n 's/.*Position independent executable: load address \(0x[0-9a-f]*\).*/\1/p' "$WORK_DIR/srw64.err")
python3 "$SRW64_DIR/tests/compare_code.py" "$LIB" "$RESULT" "${BIAS:-0}" | tail -2

echo "$RESULT"
