#!/usr/bin/env python3
# psr0ee7.py (2026-12-05, for an AnyKyty tree of early December 2026): the ray tracing library build with compiler revision
# 0ee78208 is recognised by its code, as a build of generation Base515 without registered names.
#
# Found in the heavy scene of an open-world title: ~490 BLAS refits per frame run emulated, as ~2,750 small compute
# dispatches (qbvh_fan_refit_copy_dispatch_args, qbvh_fan_refit_recover_aabbs, the fan passes, ...), 31-37 ms of an
# 82 ms frame. The library is linked into the executable (588 shader binaries there carry revision 0ee78208) and no
# shader name is registered, so neither the name path (Base515) nor the code tables (Base460 / Base252 / Base148 by
# revision) knew it: every pass ran emulated.
# Its refit passes have exactly the code fingerprints of Base515's (computed with the emulator's own CodeFingerprint,
# the function built stand-alone from the tree's decoder sources): copy_dispatch_args a2d5a06017eb9c03, shader_mesh c416e109a7bbc897, recover_aabbs
# ba9376f980d9e6c6, refit_bottom_level 688fc60a8000d2ed; qbvh_fan_refit_async has Base460's 5c0c36710d7acd02 (same
# user data: geometry table V# s[0:3], BLAS s[4:5], geometry index s8; table stride 120, vertices V# at +8, matrix at
# +56). The BLAS header offsets its passes use (+64, +80, +108, +120, +124) are header layout 2 / 0.
#
# KYTY_PSR_CODE_0EE7=1 (unset = nothing changes): revision 0ee78208 is accepted; its passes are found in a code table
# of 82 fingerprints: the five refit passes with their roles, psr_morton_capture_memory, the kTrinity passes as
# Trinity (the replacement stops if the game builds such BVHs, as for the other generations), and every other pass of
# the library that the existing tables know by code as Other (inside a refit window an Other pass stops the
# replacement, exactly as a named Base515 pass outside the replaced four does). Engine shaders of the executable that
# are not library code stay unknown (None), as game shaders are.
# The generation becomes Base515, so HleBlasDispatch / EmitHleRefit run their Base515 path (header layout 2).
# Usage: psr0ee7.py <tree root containing core/>
import os, sys
root = sys.argv[1]
G = root + '/core/kyty/graphics/guest_gpu/'
INC = G + 'psrShaderCodes.inc'
CPP = G + 'psrShaders.cpp'
TABLE = """    {0x027dddabfa7bcd58ull, Shader::Other},
    {0x03a2e515939b31d7ull, Shader::Other},
    {0x0574e8d375a591f1ull, Shader::Other},
    {0x05f920144484e461ull, Shader::Trinity},
    {0x061e9833a4268ff8ull, Shader::Trinity},
    {0x0655bb3216af6795ull, Shader::Other},
    {0x0ca68e2d3683dc6aull, Shader::Other},
    {0x13ca62503b6a7f2eull, Shader::Other},
    {0x14cca6c28d3e6138ull, Shader::Other},
    {0x1c3091a33f2b59bdull, Shader::Other},
    {0x1e533e5133f7b190ull, Shader::Other},
    {0x22fbb33e738f346cull, Shader::Trinity},
    {0x28a2172710e54afcull, Shader::Other},
    {0x29c4fdf58da8f18cull, Shader::Other},
    {0x2efc88a6f7effa9dull, Shader::Other},
    {0x34b6f9935a21215full, Shader::Other},
    {0x3512810d3aa1c27cull, Shader::Other},
    {0x37d8808b02645bf4ull, Shader::Other},
    {0x3c389da2e49491c5ull, Shader::Other},
    {0x3d47e7134fab4ff9ull, Shader::Other},
    {0x3f93e762c41fc714ull, Shader::Other},
    {0x56bb616f43007e9cull, Shader::Other},
    {0x56cbb1e6e907ed4aull, Shader::Other},
    {0x572a5597e668a843ull, Shader::Other},
    {0x5786530fc5bf92d1ull, Shader::Trinity},
    {0x5c0c36710d7acd02ull, Shader::QbvhFanRefitAsync},
    {0x5dd7594f1779e988ull, Shader::Other},
    {0x5e4b7b95733c9fa2ull, Shader::Other},
    {0x610644745f690df1ull, Shader::Other},
    {0x657a725e7e52a9c2ull, Shader::Other},
    {0x688fc60a8000d2edull, Shader::QbvhRefitBottomLevel},
    {0x6fd08baebcc6add5ull, Shader::Other},
    {0x785501519ff2e8b2ull, Shader::Other},
    {0x795b8ad1612ddb3full, Shader::Other},
    {0x7a926c2bb304d444ull, Shader::Other},
    {0x817094ff2b40b914ull, Shader::Other},
    {0x858252df1594e665ull, Shader::Other},
    {0x871e12484e1c9c6eull, Shader::Other},
    {0x8970ed434e793d9cull, Shader::Other},
    {0x8c4bffb68da0a095ull, Shader::Other},
    {0x8d790a387b9f4bb3ull, Shader::Other},
    {0x8e2de4de4a7ea15aull, Shader::Other},
    {0x8ed009479ec3fcbdull, Shader::Other},
    {0x8f837c84e70ae836ull, Shader::Other},
    {0x91380aef3a3710d7ull, Shader::Other},
    {0x93dba95f908f5d93ull, Shader::MortonCaptureMemory},
    {0x959521b779ec0fdcull, Shader::Other},
    {0x99cd09da4c2f563cull, Shader::Other},
    {0xa0d9d7b2b254bc90ull, Shader::Other},
    {0xa11850031990e82eull, Shader::Other},
    {0xa1a4e23a9c2ca74full, Shader::Other},
    {0xa2d5a06017eb9c03ull, Shader::QbvhFanRefitCopyDispatchArgs},
    {0xa92001ae9acdc2fcull, Shader::Other},
    {0xaa7ed49bc443589dull, Shader::Other},
    {0xac689e403cd729f9ull, Shader::Trinity},
    {0xb0014f4eb5b74cffull, Shader::Trinity},
    {0xb2a349e360dc699dull, Shader::Trinity},
    {0xb373d17e0dacf454ull, Shader::Other},
    {0xba9376f980d9e6c6ull, Shader::QbvhFanRefitRecoverAabbs},
    {0xbf0e66a2f75535f7ull, Shader::Other},
    {0xc416e109a7bbc897ull, Shader::QbvhFanRefitAsyncShaderMesh},
    {0xc4abd38694dca393ull, Shader::Other},
    {0xc91cb6ec5effc4c7ull, Shader::Other},
    {0xc9d4c00802be36bbull, Shader::Other},
    {0xcd73228d0b4c8ddeull, Shader::Other},
    {0xd0f064ed9c018da5ull, Shader::Other},
    {0xd4658dbb3d69d98eull, Shader::Other},
    {0xdad43c9082b1e9edull, Shader::Other},
    {0xdd265f924ebdc200ull, Shader::Other},
    {0xdeabb3c5bd6530fdull, Shader::Other},
    {0xe0874a8ef4dbde4bull, Shader::Other},
    {0xe39d07d72a663e8aull, Shader::Other},
    {0xe8801bd351322b2full, Shader::Trinity},
    {0xe93c7fc69b01dd68ull, Shader::Other},
    {0xea820f1826afe6e7ull, Shader::Other},
    {0xeaaf1111b723b388ull, Shader::Other},
    {0xf08e861217e7e591ull, Shader::Other},
    {0xf1224c954af8c59eull, Shader::Other},
    {0xf3f2ae8709f7f39eull, Shader::Other},
    {0xf5745acc628c533eull, Shader::Other},
    {0xf5e44770aa63a829ull, Shader::Other},
    {0xf92662655715b651ull, Shader::Other},
"""
assert TABLE.count('Shader::') == 82, TABLE.count('Shader::')


def rep(path, old, new, count=1):
    s = open(path).read()
    if s.count(new) == count:
        return
    assert s.count(old) == count, (path, old[:80], s.count(old))
    open(path, 'w').write(s.replace(old, new))


rep(INC, """constexpr uint32_t DisabledRevisions[] = {0xb8263deeu};
""", """// psr0ee7.py: a Base515 build without registered names (compiler revision 0ee78208), found by its code
constexpr uint32_t Base515CodeRevisions[] = {0x0ee78208u};
constexpr CodeEntry Base515CodeTable[] = {
""" + TABLE + """};
constexpr uint32_t DisabledRevisions[] = {0xb8263deeu};
""")

rep(CPP, """#if defined(ANYPS5_KYTY)
    GenerationCodes {Generation::Base148, Base148Codes, Base148Revisions},
#endif
};
""", """#if defined(ANYPS5_KYTY)
    GenerationCodes {Generation::Base148, Base148Codes, Base148Revisions},
#endif
    GenerationCodes {Generation::Base515, Base515CodeTable, Base515CodeRevisions},   // psr0ee7.py
};
""")

# the switch: without KYTY_PSR_CODE_0EE7=1 the revision is not accepted (the build stays emulated, as before)
rep(CPP, """static bool AcceptedRevision(uint32_t revision) {
	return std::ranges::any_of(KnownCodes, [&](const GenerationCodes& generation) {
""", """static bool AcceptedRevision(uint32_t revision) {
	static const bool code_0ee7 = [] {   // psr0ee7.py
		const char* value = std::getenv("KYTY_PSR_CODE_0EE7");
		return value != nullptr && value[0] == '1';
	}();
	if (!code_0ee7 && std::ranges::find(Base515CodeRevisions, revision) != std::end(Base515CodeRevisions)) {
		return false;
	}
	return std::ranges::any_of(KnownCodes, [&](const GenerationCodes& generation) {
""")
rep(CPP, """#include <cstring>
#include <iterator>
""", """#include <cstdlib>
#include <cstring>
#include <iterator>
""")
# what the build does is visible in the run's own log (LOGF is silent in play runs): one line when the library is
# recognised by its code, one when the replacement stops
rep(CPP, """		g_generation_known.store(true, std::memory_order_release);
#if defined(ANYPS5_KYTY)
		if (match.generation == Generation::Base148) {
""", """		g_generation_known.store(true, std::memory_order_release);
		std::fprintf(stderr, "[kyty-psr] library generation %s, recognised by its code (compiler revision %08x)\\n",
		             GenerationName(match.generation), revision);   // psr0ee7.py
#if defined(ANYPS5_KYTY)
		if (match.generation == Generation::Base148) {
""")
rep(CPP, """	if (!g_replacement_stopped.exchange(true, std::memory_order_acq_rel)) {
		LOGF("Psr: %s (%s): its BVH builds and refits are emulated from now on\\n", reason,
""", """	if (!g_replacement_stopped.exchange(true, std::memory_order_acq_rel)) {
		std::fprintf(stderr, "[kyty-psr] replacement stopped: %s (%s): BVH builds and refits are emulated from now on\\n",
		             reason, shader_name != nullptr ? shader_name : "?");   // psr0ee7.py
		LOGF("Psr: %s (%s): its BVH builds and refits are emulated from now on\\n", reason,
""")
rep(CPP, """#include <cstdlib>
#include <cstring>
""", """#include <cstdio>
#include <cstdlib>
#include <cstring>
""")
# a counter line every 10 s: what the native refit replaced
RUN = G + 'graphicsRun.cpp'
rep(RUN, """void CommandProcessor::EmitHleRefit() {
	const auto     generation    = Psr::LibraryGeneration();
""", """void CommandProcessor::EmitHleRefit() {
	{   // psr0ee7.py
		static uint64_t windows = 0, blases = 0, geometries = 0;
		static auto     next    = std::chrono::steady_clock::now() + std::chrono::seconds(10);
		windows++;
		blases += m_hle_refit_blases.size();
		geometries += m_hle_refit_geometries.size();
		if (const auto now = std::chrono::steady_clock::now(); now >= next) {
			next = now + std::chrono::seconds(10);
			std::fprintf(stderr, "[kyty-psr] native BLAS refits so far: %llu windows, %llu BLASes, %llu geometries\\n",
			             static_cast<unsigned long long>(windows), static_cast<unsigned long long>(blases),
			             static_cast<unsigned long long>(geometries));
		}
	}
	const auto     generation    = Psr::LibraryGeneration();
""")
print('ok')
