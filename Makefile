# EXR Converter — build, run, lint, release
#
# Usage:
#   make help
#   make run                              # launch the GUI
#   make bump PART=minor                  # bump pyproject.toml version + uv lock
#   make release PART=patch               # bump + lock + commit + tag + push (triggers Release workflow)
#   make release PUSH=0                   # … local only; push branch + tag yourself to trigger CI

.PHONY: help run lint typecheck fmt test test-unit resources icons bundle clean bump release \
	sync ensure-ocio r3d-bridge r3d-sdk-fetch \
	braw-bridge braw-sdk-fetch oxideav-prores cinemadng

APP_NAME := exr_converter
MACOS_BUNDLE_NAME := EXR Converter
# Reverse-DNS bundle id. A display name with a space is rejected by notarization.
# Keep in sync with macos_codesign.MACOS_BUNDLE_ID and release.yml.
MACOS_BUNDLE_ID := com.vfxtools.exrconverter
APP_VERSION := $(shell python3 scripts/bump_app_version.py show | sed -n 's/^VERSION="\(.*\)"/\1/p')
ENTRY    := main.py
# Drop any inherited VIRTUAL_ENV (e.g. from another activated project) so uv
# silently uses this project's .venv instead of warning about the mismatch.
# unexport, not `env -u`: Windows GNU Make has no env(1).
unexport VIRTUAL_ENV
UV       := uv
PYTHON   := $(UV) run python
# Qt rcc from the PySide6 package (console-script wrappers can point at a stale venv).
RCC      := $(PYTHON) -c "import subprocess,sys; from pathlib import Path; import PySide6; root=Path(PySide6.__file__).resolve().parent; r=next(p for p in (root/'Qt'/'libexec'/'rcc', root/'rcc.exe', root/'rcc') if p.exists()); sys.exit(subprocess.call([str(r),'-g','python',*sys.argv[1:]]))"
BUMP     := python3 scripts/bump_app_version.py
PART     ?= patch
# PUSH=1 (default): push branch + tag so GitHub receives the tag and runs .github/workflows/release.yml
PUSH     ?= 1

export NUITKA_ASSUME_YES_FOR_DOWNLOADS := 1

# ── Help ─────────────────────────────────────────────────────────────────────

help:
	@echo "EXR Converter"
	@echo ""
	@echo "  make run                               # launch the GUI (no private SDK fetch)"
	@echo "  make sync                              # uv sync + ensure OCIO 2.5+ linkage"
	@echo "  make ensure-ocio                       # repair OpenColorIO if runtime is older than 2.5"
	@echo "  make lint / fmt                        # ruff check / format"
	@echo "  make typecheck                         # basedpyright"
	@echo "  make test / make test-unit             # full suite / unit tests only"
	@echo "  make resources                         # regenerate Qt resources"
	@echo "  make bundle                            # Nuitka standalone build"
	@echo "  make clean                             # remove build artifacts"
	@echo "  make r3d-sdk-fetch                     # download private R3D SDK (CI feed / gh auth)"
	@echo "  make r3d-bridge                        # build optional RED R3D bridge (needs SDK)"
	@echo "  make braw-sdk-fetch                    # download private BRAW SDK (CI feed / gh auth)"
	@echo "  make braw-bridge                       # build optional Blackmagic RAW bridge (needs SDK)"
	@echo "  make oxideav-prores                    # build PyO3 oxideav 12-bit ProRes extension"
	@echo "  make cinemadng                         # build the CinemaDNG frame reader"
	@echo ""
	@echo "  make bump PART=patch|minor|major       # bump version (no git)"
	@echo "  make release PART=… PUSH=0             # preferred: bump+commit+tag on release/* branch"
	@echo "  make release PART=…                    # also pushes (fails if main is protected)"
	@echo ""
	@echo "  Docs: docs/*.md → https://vfx.systems/docs/exr-converter"
	@echo "        AGENTS.md          (release/deploy + agent context; main is protected)"
	@echo "        CHANGELOG.md       (user-facing history — update every release)"
	@echo "Current tags: git tag -l 'v*' --sort=-v:refname | head"

# ── Dependencies ─────────────────────────────────────────────────────────────
# Bundled ACES Studio v4 needs OpenColorIO 2.5+. Official OpenImageIO wheels
# do not ship PyOpenColorIO; still verify the independent opencolorio wheel.

sync:
	$(UV) sync
	$(PYTHON) scripts/ensure_ocio.py

ensure-ocio:
	$(PYTHON) scripts/ensure_ocio.py

# Optional RED R3D SDK bridge (proprietary SDK; not required for normal builds).
# Discovers ~/code/r3d-sdk-private/R3DSDKv9_2_1 or R3D_SDK_ROOT.
# CI: make r3d-sdk-fetch then r3d-bridge (needs R3D_SDK_READ_TOKEN / gh auth).
r3d-sdk-fetch:
	$(PYTHON) scripts/fetch_r3d_sdk.py

r3d-bridge:
	$(PYTHON) scripts/build_r3d_bridge.py

# Optional Blackmagic RAW SDK bridge (proprietary SDK; not required for normal builds).
# Discovers BRAW_SDK_ROOT, ~/.braw-sdk, or /usr/lib64/blackmagic/BlackmagicRAWSDK.
# CI: make braw-sdk-fetch then braw-bridge (needs BRAW_SDK_READ_TOKEN / gh auth).
braw-sdk-fetch:
	$(PYTHON) scripts/fetch_braw_sdk.py

braw-bridge:
	$(PYTHON) scripts/build_braw_bridge.py

# Optional true 12-bit ProRes (oxideav-prores via PyO3). Needs Rust + maturin.
oxideav-prores:
	$(PYTHON) scripts/build_oxideav_prores.py

# CinemaDNG frame reader. One C file, libc only. Not the Adobe DNG SDK.
cinemadng:
	$(PYTHON) scripts/build_cinemadng.py

# ── Run ──────────────────────────────────────────────────────────────────────

# Private SDKs (R3D, BRAW, ARRI, camera RAW) and native extras (CinemaDNG,
# oxideav) are fetched/built on GitHub Actions. Local run is Python + OCIO.
run: ensure-ocio
	$(PYTHON) $(ENTRY)

# ── Lint & Format ────────────────────────────────────────────────────────────

lint:
	$(UV) run ruff check src/ main.py tests/

typecheck:
	$(UV) run basedpyright src/ main.py

fmt:
	$(UV) run ruff format src/ main.py tests/
	$(UV) run ruff check --fix src/ main.py tests/

# ── Tests ────────────────────────────────────────────────────────────────────

test: cinemadng
	QT_QPA_PLATFORM=offscreen $(UV) run pytest

test-unit: cinemadng
	QT_QPA_PLATFORM=offscreen $(UV) run pytest -m "not integration"

# ── Qt Resources ─────────────────────────────────────────────────────────────

resources: src/rc_resources.py

# Rasterise resources/icons/lucide/*.svg to PNG (release builds have no QtSvg).
icons:
	$(PYTHON) scripts/build_icons.py

src/rc_resources.py: resources.qrc resources/icons/icon.png resources/style.qss \
		$(wildcard resources/images/*.png) $(wildcard resources/icons/ui/*.png)
	$(RCC) --compress-algo zlib resources.qrc -o src/rc_resources.py

# ── Bundle with Nuitka ───────────────────────────────────────────────────────
# macOS: dist/"EXR Converter.app"   Linux: dist/exr_converter   Windows: dist/exr_converter.exe

ICON ?= resources/icons/icon.icns

# Shared Nuitka strip flags must stay aligned with .github/workflows/release.yml
# (LTO + Qt noinclude set). Local target is macOS-oriented; CI is multi-OS.
bundle: resources
	$(UV) sync --group bundle
	$(PYTHON) scripts/ensure_ocio.py
	# Optional R3D: build bridge when SDK is present (local stash or prior fetch).
	-@$(PYTHON) scripts/build_r3d_bridge.py
	# Optional BRAW: build bridge when Blackmagic RAW SDK is present.
	-@$(PYTHON) scripts/build_braw_bridge.py
	# Optional oxideav 12-bit ProRes PyO3 extension (skip quietly if no Rust).
	-@$(PYTHON) scripts/build_oxideav_prores.py
	# CinemaDNG reader (uncompressed / lossless JPEG). libc only.
	$(PYTHON) scripts/build_cinemadng.py
	# Optional camera RAW plugin (skipped when its read token is unset).
	$(PYTHON) scripts/camera_raw_plugin.py prepare
	# Optional ARRI plugin (skipped when ARRI_SDK_READ_TOKEN is unset).
	$(PYTHON) scripts/arri_plugin.py prepare
	# macOS: align libonnxruntime's install id with its filename before Nuitka.
	$(PYTHON) scripts/prepare_macos_onnxruntime.py
	# PyAV ships Cython sources beside its extensions. Hide those, then
	# pass one --include-module per compiled extension.
	$(PYTHON) scripts/prepare_nuitka_av.py
	$(PYTHON) -m nuitka \
		--standalone \
		--output-dir=dist \
		--output-filename=$(APP_NAME) \
		--assume-yes-for-downloads \
		--python-flag=-OO \
		--lto=yes \
		--enable-plugin=pyside6 \
		--macos-create-app-bundle \
		--macos-app-name="EXR Converter" \
		--macos-signed-app-name=$(MACOS_BUNDLE_ID) \
		--macos-app-version=$(APP_VERSION) \
		--macos-app-icon=$(ICON) \
		--nofollow-import-to=tkinter \
		--nofollow-import-to=unittest \
		--nofollow-import-to=pydoc \
		--nofollow-import-to=PIL \
		--nofollow-import-to='PySide6.QtWebEngine*' \
		--noinclude-qt-translations \
		--noinclude-qt-plugins=printsupport,mediaservice,iconengines \
		--noinclude-dlls='*Qt6WebEngine*' \
		--noinclude-dlls='*Qt6Svg*' \
		--noinclude-dlls='*Qt6Pdf*' \
		--noinclude-dlls='*Qt6Positioning*' \
		--noinclude-dlls='*Qt6PrintSupport*' \
		--include-package-data=av \
		--include-package=OpenImageIO \
		--include-package-data=OpenImageIO \
		--include-package=PyOpenColorIO \
		--include-package-data=PyOpenColorIO \
		--include-package=fileseq \
		--include-package=OpenGL \
		--include-package=onnxruntime \
		--include-package-data=onnxruntime \
		--include-data-dir=resources/ocio=resources/ocio \
		--include-data-files=resources/trustmark/encoder_Q.onnx=resources/trustmark/encoder_Q.onnx \
		--include-data-files=pyproject.toml=pyproject.toml \
		--include-data-files=LICENSE=LICENSE \
		--include-data-files=EULA.txt=EULA.txt \
		--include-data-files=THIRD_PARTY_NOTICES.md=THIRD_PARTY_NOTICES.md \
		--include-module=ssl \
		--include-module=exr_prores \
		$$( { $(PYTHON) scripts/prepare_nuitka_av.py nuitka-flags; $(PYTHON) scripts/camera_raw_plugin.py nuitka-flags; $(PYTHON) scripts/arri_plugin.py nuitka-flags; } | sort -u ) \
		$(ENTRY)
	mv dist/main.app "dist/$(MACOS_BUNDLE_NAME).app"
	# Nuitka can rewrite PyOpenColorIO away from the 2.5 library; put 2.5 back.
	$(PYTHON) scripts/fix_bundle_ocio.py "dist/$(MACOS_BUNDLE_NAME).app"
	# Optional R3D runtime (bridge + RED Redistributable only) into private app dir.
	-$(PYTHON) scripts/install_r3d_into_bundle.py "dist/$(MACOS_BUNDLE_NAME).app"
	# Optional BRAW runtime (bridge + Blackmagic Libraries only) into private app dir.
	-$(PYTHON) scripts/install_braw_into_bundle.py "dist/$(MACOS_BUNDLE_NAME).app"
	# Optional camera RAW plugin runtime and notices (no-op without a build).
	$(PYTHON) scripts/camera_raw_plugin.py install "dist/$(MACOS_BUNDLE_NAME).app"
	# Optional ARRI runtime and notices (no-op without a build).
	$(PYTHON) scripts/arri_plugin.py install "dist/$(MACOS_BUNDLE_NAME).app"
	# CinemaDNG reader sits next to the executable so macOS codesign sees it.
	$(PYTHON) scripts/install_cinemadng_into_bundle.py "dist/$(MACOS_BUNDLE_NAME).app"
	# Quick Look + Finder thumbnail appexes (macOS). Release re-signs them.
	$(PYTHON) scripts/build_quicklook_appex.py --app "dist/$(MACOS_BUNDLE_NAME).app"

clean:
	rm -rf dist build *.build *.dist *.onefile-build __pycache__

# ── Version bump (no git) ────────────────────────────────────────────────────

bump:
	@$(BUMP) bump $(PART)
	@$(UV) lock
	@echo "Done. Review diff, then: make release PART=$(PART)  (or commit manually)"

# ── Release: bump + commit + tag (+ optional push) ──────────────────────────

release:
	@set -e; \
	$(BUMP) bump $(PART); \
	$(UV) lock; \
	eval $$($(BUMP) show); \
	if [ -z "$${TAG}" ]; then echo "ERROR: TAG is empty — bump show failed"; exit 1; fi; \
	git add pyproject.toml uv.lock; \
	if git diff --staged --quiet; then echo "No changes to commit."; exit 1; fi; \
	git commit -m "release: $${VERSION}"; \
	git tag -a "$${TAG}" -m "release: $${VERSION}"; \
	echo "Created commit + annotated tag $${TAG}"; \
	if [ "$(PUSH)" = "1" ]; then \
	  git push origin HEAD; \
	  git push origin "$${TAG}"; \
	  echo "Pushed branch and tag $${TAG} (Release workflow runs on tag push)."; \
	  echo "NOTE: under protected main prefer PUSH=0 + PR; Auto-tag dispatches Release after merge."; \
	  echo "Do NOT also re-push the same tag after merge — Auto-tag handles that path."; \
	else \
	  echo "PUSH=0: tag is local only. Preferred path: push branch → PR → merge → Auto-tag dispatches Release."; \
	  echo "Manual fallback if Auto-tag is disabled: git push origin HEAD && git push origin $${TAG}"; \
	fi
