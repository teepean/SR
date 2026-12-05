#!/usr/bin/env python3
# psrcheck.py (2026-12-05; on top of psr0ee7.py): is the native BLAS refit equal to the guest's
# own refit passes? A check, not a behaviour: off unless asked.
#
# KYTY_PSR_REFIT_CHECK=<n> (unset / 0 = nothing changes): every n-th refit window is a CHECK window:
#   - its passes are NOT replaced: copy_dispatch_args, the fan passes, recover_aabbs and refit_bottom_level run
#     emulated, as without the replacement (the window is still followed: same BLAS and geometry lists);
#   - behind the window's last pass: the first KYTY_PSR_REFIT_CHECK_BLASES (default 24) BLASes of the window are read
#     back (the guest passes' result), then the native refit runs on the same BLASes (the per-geometry slots are back
#     to their +-inf state after the guest's recover pass, the vertices are unchanged, so it recomputes everything the
#     guest passes computed), then they are read back again and compared dword by dword:
#     [kyty-psr-check] window W: B BLASes, D dwords, X differ (Y by more than 4 ulp as floats); first: BLAS 0x.. +0x..
#     guest 0x.. native 0x..; offsets (mod 64) of the differing dwords: ...
#   The game goes on with the native result of that window (equal, if the check says so).
# Cost: two synchronous readbacks of those BLASes per check window; n = 600 is about one check per 40-60 s here.
# Usage: psrcheck.py <tree root containing core/>
import sys
root = sys.argv[1]
G = root + '/core/kyty/graphics/guest_gpu/'
RUN = G + 'graphicsRun.cpp'
HDR = G + 'command_processor/commandProcessor.h'


def rep(path, old, new, count=1):
    s = open(path).read()
    if s.count(new) == count:
        return
    assert s.count(old) == count, (path, old[:80], s.count(old))
    open(path, 'w').write(s.replace(old, new))


rep(HDR, """	bool HleBlasDispatch(uint64_t data_addr);
	void EmitHleRefit();
""", """	bool HleBlasDispatch(uint64_t data_addr);
	void EmitHleRefitCheck();   // psrcheck.py
	void EmitHleRefit();
""")
rep(HDR, """	bool                             m_hle_refit_window   = false;
	size_t                           m_hle_refit_args     = 0;
""", """	bool                             m_hle_refit_window   = false;
	size_t                           m_hle_refit_args     = 0;
	// psrcheck.py: this window's passes run emulated and the native refit is compared with them
	bool                             m_hle_refit_check         = false;
	bool                             m_hle_refit_check_pending = false;
	uint64_t                         m_hle_refit_windows       = 0;
""")

# the window: opened as before; a check window does not replace its passes
rep(RUN, """	if (base515 && m_hle_refit_window && shader != Shader::QbvhFanRefitCopyDispatchArgs) {
		EmitHleRefitArgs();
	}
""", """	if (base515 && m_hle_refit_window && !m_hle_refit_check && shader != Shader::QbvhFanRefitCopyDispatchArgs) {
		EmitHleRefitArgs();
	}
""")
rep(RUN, """		m_hle_refit_window = true;
		m_hle_refit_blases.clear();
		m_hle_refit_geometries.clear();
		m_hle_refit_finished = 0;
		m_hle_refit_args     = 0;
	}
""", """		m_hle_refit_window = true;
		m_hle_refit_blases.clear();
		m_hle_refit_geometries.clear();
		m_hle_refit_finished = 0;
		m_hle_refit_args     = 0;
		static const uint64_t check_period = [] {   // psrcheck.py
			const char* value = std::getenv("KYTY_PSR_REFIT_CHECK");
			return value != nullptr ? std::strtoull(value, nullptr, 10) : 0ull;
		}();
		m_hle_refit_windows++;
		m_hle_refit_check = check_period != 0 && m_hle_refit_windows % check_period == 0;
	}
""")
rep(RUN, """	} else if (shader == Shader::QbvhRefitBottomLevel &&
	           ++m_hle_refit_finished == m_hle_refit_blases.size()) {
		m_hle_refit_window = false;
		EmitHleRefit();
	}
	return true;
}
""", """	} else if (shader == Shader::QbvhRefitBottomLevel &&
	           ++m_hle_refit_finished == m_hle_refit_blases.size()) {
		m_hle_refit_window = false;
		if (m_hle_refit_check) {
			// psrcheck.py: this pass is still to be emitted by the caller; the check goes behind it
			m_hle_refit_check_pending = true;
		} else {
			EmitHleRefit();
		}
	}
	return !m_hle_refit_check;   // psrcheck.py: a check window's passes run emulated
}

// psrcheck.py: behind the last pass of a check window
void CommandProcessor::EmitHleRefitCheck() {
	if (!m_hle_refit_check_pending) {
		return;
	}
	m_hle_refit_check_pending = false;
	m_hle_refit_check         = false;
	static const size_t limit = [] {
		const char* value = std::getenv("KYTY_PSR_REFIT_CHECK_BLASES");
		return static_cast<size_t>(value != nullptr ? std::strtoull(value, nullptr, 10) : 24ull);
	}();
	struct Snapshot {
		std::vector<uint64_t>              blases;
		std::vector<std::vector<uint32_t>> words;
	};
	auto snapshot = std::make_shared<Snapshot>();
	for (const auto blas: m_hle_refit_blases) {
		if (blas != 0 && snapshot->blases.size() < limit &&
		    std::find(snapshot->blases.begin(), snapshot->blases.end(), blas) == snapshot->blases.end()) {
			snapshot->blases.push_back(blas);
		}
	}
	// 1. the guest passes' result
	EmitHostCommand([this, snapshot] {
		auto& cache = m_renderer.GetBufferCache();
		for (const auto blas: snapshot->blases) {
			const uint32_t size = ReadRefitBlasSize(blas);
			std::vector<uint32_t> words;
			if (size > RayTracing::HleRefitBlasHeaderBytes && size <= (64u << 20u)) {
				cache.ReadMemory(blas, size);
				words.resize(size / 4u);
				std::memcpy(words.data(), reinterpret_cast<const void*>(blas), words.size() * 4u);
			}
			snapshot->words.push_back(std::move(words));
		}
	});
	// 2. the native refit of the whole window, on the state the guest passes left
	m_hle_refit_args = 0;
	EmitHleRefit();
	// 3. its result against the guest's
	EmitHostCommand([this, snapshot, window = m_hle_refit_windows] {
		auto&    cache = m_renderer.GetBufferCache();
		uint64_t total = 0, differ = 0, far = 0, first_blas = 0;
		uint32_t first_offset = 0, first_guest = 0, first_native = 0;
		std::array<uint32_t, 16> by_offset {};
		for (size_t i = 0; i < snapshot->blases.size() && i < snapshot->words.size(); i++) {
			const auto& guest = snapshot->words[i];
			if (guest.empty()) {
				continue;
			}
			const auto blas = snapshot->blases[i];
			cache.ReadMemory(blas, guest.size() * 4u);
			const auto* native = reinterpret_cast<const uint32_t*>(blas);
			for (size_t w = 0; w < guest.size(); w++) {
				total++;
				const uint32_t a = guest[w], b = native[w];
				if (a == b) {
					continue;
				}
				if (differ++ == 0) {
					first_blas   = blas;
					first_offset = static_cast<uint32_t>(w * 4u);
					first_guest  = a;
					first_native = b;
				}
				by_offset[w & 15u]++;
				const uint32_t gap = a > b ? a - b : b - a;
				far += ((a ^ b) & 0x80000000u) != 0 || gap > 4u ? 1u : 0u;
			}
		}
		std::string offsets;
		for (uint32_t k = 0; k < by_offset.size(); k++) {
			if (by_offset[k] != 0) {
				offsets += fmt::format(" +{}:{}", k * 4u, by_offset[k]);
			}
		}
		std::fprintf(stderr,
		             "[kyty-psr-check] window %llu: %zu BLASes, %llu dwords, %llu differ (%llu by more than 4 ulp as floats); "
		             "first: BLAS 0x%llx +0x%x guest 0x%08x native 0x%08x; differing dwords by offset mod 64:%s\\n",
		             static_cast<unsigned long long>(window), snapshot->blases.size(), static_cast<unsigned long long>(total),
		             static_cast<unsigned long long>(differ), static_cast<unsigned long long>(far),
		             static_cast<unsigned long long>(first_blas), first_offset, first_guest, first_native,
		             offsets.empty() ? " none" : offsets.c_str());
	});
}
""")

# behind the dispatch that closed a check window (both dispatch paths call the same pair)
s = open(RUN).read()
old = """	Emit(std::move(operation));
	EmitPsrBlasBuilt();
}
"""
new = """	Emit(std::move(operation));
	EmitHleRefitCheck();   // psrcheck.py
	EmitPsrBlasBuilt();
}
"""
if s.count(new) == 0:
    assert s.count(old) >= 2, s.count(old)
    open(RUN, 'w').write(s.replace(old, new))
print('ok')
