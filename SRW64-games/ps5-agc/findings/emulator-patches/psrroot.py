#!/usr/bin/env python3
# psrroot.py (2026-12-05; on top of psr0ee7.py and psrcheck.py): the native BLAS refit without the
# root margin for the library build recognised by its code (compiler revision 0ee78208).
#
# Found by the check (psrcheck.py): after a native refit exactly 30 dwords per BLAS differ from the guest
# passes' result: the four child boxes of the root node (node 0x25, 24 floats) and the header box at +152 (6 floats,
# the union of those four); every other node dword is equal. The native pass pads the root's child boxes by
# extent / 256 + 1e-6 in its generation-Base515 path (hle_blas_refit.comp); this build's qbvh_refit_bottom_level has
# no float arithmetic at all (only min / max; its last step stores the union of the root's child boxes to +152), so
# the guest boxes are not padded. (Where the margin of the named Base515 path comes from is not known here: it came
# with the import; that path is left as it is.)
# Change: bit 8 of the header-layout push constant = "no root margin"; set for a library recognised through the
# code table of psr0ee7.py (Psr::PlainRootBoxes()), clear otherwise, so nothing changes for the other generations.
# Usage: psrroot.py <tree root containing core/>
import sys
root = sys.argv[1]
K = root + '/core/kyty/graphics/'
SH = K + 'host_gpu/shaders/hle_blas_refit.comp'
RUN = K + 'guest_gpu/graphicsRun.cpp'
CPP = K + 'guest_gpu/psrShaders.cpp'
HDR = K + 'guest_gpu/psrShaders.h'


def rep(path, old, new, count=1):
    s = open(path).read()
    if s.count(new) == count:
        return
    assert s.count(old) == count, (path, old[:80], s.count(old))
    open(path, 'w').write(s.replace(old, new))


# the shader: the layout number is the low byte; bit 8 switches the root margin off
rep(SH, """	const uint     hl          = min(pc.header_layout, 2u);
""", """	const uint     hl          = min(pc.header_layout & 0xffu, 2u);
""")
rep(SH, """	const bool     base515 = pc.header_layout == 2u;
""", """	const bool     base515 = (pc.header_layout & 0xffu) == 2u;
	const bool     root_margin = (pc.header_layout & 0x100u) == 0u;
""")
rep(SH, """		s_size = min(LoadGuestU32(blas + kHeaderOffsets[min(pc.header_layout, 2u)][5]) + 1u, 1u << 20);
""", """		s_size = min(LoadGuestU32(blas + kHeaderOffsets[min(pc.header_layout & 0xffu, 2u)][5]) + 1u, 1u << 20);
""")
rep(SH, """				} else if (base515 && node == 0x25u) {
""", """				} else if (base515 && root_margin && node == 0x25u) {
""")

rep(HDR, """[[nodiscard]] bool ReplacementEnabled();
""", """[[nodiscard]] bool ReplacementEnabled();
// psrroot.py: the library was recognised through the code table of a build whose bottom-level refit leaves the
// root's child boxes unpadded
[[nodiscard]] bool PlainRootBoxes();
""")
rep(CPP, """std::atomic<bool>       g_unknown_build_logged {false};
""", """std::atomic<bool>       g_unknown_build_logged {false};
std::atomic<bool>       g_plain_root_boxes {false};   // psrroot.py
""")
rep(CPP, """	const auto match = IdentifyCode(revision, CodeFingerprint(binary));
	if (match.generation == Generation::Unknown) {
		return Shader::None;
	}
""", """	const auto match = IdentifyCode(revision, CodeFingerprint(binary));
	if (match.generation == Generation::Unknown) {
		return Shader::None;
	}
	if (match.generation == Generation::Base515) {   // psrroot.py: only the code table of psr0ee7.py gives this
		g_plain_root_boxes.store(true, std::memory_order_release);
	}
""")
rep(CPP, """bool ReplacementEnabled() {
""", """bool PlainRootBoxes() {   // psrroot.py
	return g_plain_root_boxes.load(std::memory_order_acquire);
}

bool ReplacementEnabled() {
""")
rep(RUN, """		context.GetRayTracing()->RecordHleRefit(command.Handle(), refit, geometries, header_layout);
""", """		// psrroot.py: bit 8 = no root margin (a build whose guest refit does not pad the root's child boxes)
		context.GetRayTracing()->RecordHleRefit(command.Handle(), refit, geometries,
		                                        header_layout | (Psr::PlainRootBoxes() ? 0x100u : 0u));
""")
print('ok')
