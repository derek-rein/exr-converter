---
title: RED R3D / N-RAW support
weight: 40
description: Optional RED R3D SDK integration for .R3D and Nikon N-RAW
---

**EXR Converter** can decode **RED R3D** (`.r3d`) and **Nikon N-RAW** (`.nev`)
clips when built against the official **RED R3D Software Developer’s Kit**.
Without the SDK bridge, those extensions are recognized in the UI but conversion
fails with a clear “SDK missing” message.

Related: [CLI](./cli.md) · [GUI](./gui.md) · [AGENTS.md](https://github.com/derek-rein/exr-converter/blob/main/AGENTS.md)

---

## What you get

| Item | Behavior |
|------|----------|
| Formats | `.r3d` (classic multi-part + R3D NE), `.nev` (N-RAW) |
| Decode | R3D SDK IPP2 **Primary Development** → **REDWideGamutRGB + Log3G10** |
| OCIO | Source space is Log3G10 / RWG whenever the active config has it, whatever the tab's input space is set to (the SDK always decodes to that encoding) |
| Output | Same video→EXR pipeline (EXR compression, scale ladder, frame range, workers) |
| Pixel aspect | When the clip metadata includes an anamorphic or pixel-aspect key (`anamorphic`, `pixel_aspect_ratio`, `lens_squeeze_factor`, and the same names with spaces), that factor is the OpenEXR `pixelAspectRatio`. SDK 9.2.1 is what this app pins. Newer pixel-aspect items from later SDKs are used only if that bridge already returns them under those keys. |
| GPU | **macOS Metal**. **Windows / Linux:** CUDA if an NVIDIA device is present, otherwise OpenCL. On macOS, clips the GPU cannot decompress (Nikon N-RAW, Nikon R3D NE, RED ONE) decompress on the CPU and still debayer on Metal. Full CPU decode only when GPU init fails. Convert, Transcode and Proxy share this path; the log line `R3D decode: Metal GPU` confirms it. Force CPU with `EXR_CONVERTER_R3D_CPU=1`. Linux release packages do not include the RED runtime (see below), so `.r3d` and `.nev` are unavailable there. |
| Preview | Sequence player + video browser (half-res decode for scrub) |
| Thumbnails | Grid thumbs via sixteenth-res decode (fast ID, not full premium) |
| Inspect | Video-browser Inspect reads clip metadata through the SDK, not PyAV |
| Metadata | Clip + per-frame timecode written to EXR as ``exrconverter:r3d:*`` attrs |

Scale maps to the SDK resolution ladder (full / half / quarter / …) for faster
proxies; odd scale factors may apply a small software resize after decode.

The SDK is cross-platform, but GPU APIs are not one path: **Metal** on macOS
(GPU decompress where the SDK supports it, else CPU decompress; debayer and IPP2
always on the GPU), **CUDA then OpenCL** on Windows and Linux via managed
`R3DDecoder` (CPU decompress + GPU IPP2). CUDA needs an NVIDIA driver and the
CUDA runtime (`cudart`) on the library path; OpenCL needs a GPU ICD. No extra
compile-time CUDA/OpenCL SDK is required to build the bridge.

Linux release packages (AppImage, tarball, and RPM) are built on Rocky Linux 8
and leave the RED runtime out. `REDDecoder-x64.so`, `REDCuda-x64.so`, and
`REDOpenCL-x64.so` need glibc 2.29, so they cannot ship in a build that still
runs on RHEL 8. The release build drops any `r3d/` folder whose libraries need
a newer glibc than 2.28. macOS and Windows packages still include the runtime.
A source checkout on a newer Linux can still build and use the bridge
(`make r3d-bridge`).

---

## License (read this)

The R3D SDK is **proprietary** (RED.COM / Nikon). Terms live in the
**SDK License Agreement** shipped with the SDK package. Always verify the
copy you downloaded.

Summary of constraints that affect this project (not a substitute for the legal text):

- **Royalty-free** use to build applications that add significant functionality.
- You may redistribute **only** the **Redistributable** dynamic libraries (+ LUTs
  in original form) in a **private (non-shared) directory** used only by your app.
- You must **not** redistribute: headers, static libraries, sample source, or
  documentation.
- End-user distribution must include required **EULA** language protecting RED
  (no reverse engineering, ownership, disclaimers, liability limits, etc.).
- Release binaries ship [`EULA.txt`](https://github.com/derek-rein/exr-converter/blob/main/EULA.txt),
  the end-user agreement RED's SDK License Agreement section 1.4 requires:
  limited right to use with no redistribution outside the user's organization,
  no reverse engineering, other RED software under its own EULA, supplier
  ownership, supplier warranty disclaimer, and a supplier liability limit, plus
  export and U.S. Government terms. The Windows installer shows it for
  acceptance. The source stays under the EXR Converter Community License
  (`LICENSE`). Check `EULA.txt` against the current RED agreement on each SDK
  upgrade.

**Do not commit the R3D SDK tree into the public git repository.** The R3D bridge source is **not** in this public repo: it is proprietary
(Medeu Global LLC) and lives in the private `derek-rein/r3d-sdk-private` repo
(`bridge/`), fetched at build time by `scripts/build_r3d_bridge.py`. This repo
only contains the build wrapper and Python ctypes glue (`src/core/r3d/`).

Contact RED for edge cases: `RED-r3dsdk@nikon.com`.

---

## Where the full SDK lives (maintainers)

| Location | Purpose |
|----------|---------|
| `~/code/r3d-sdk-private/R3DSDKv9_2_1/` | Local full SDK unpack (headers + static + redistributable) |
| Private GitHub repo [`derek-rein/r3d-sdk-private`](https://github.com/derek-rein/r3d-sdk-private) | README + package script only (**no SDK blobs in git**) |
| Private Release tag `sdk-9.2.1` asset `R3DSDKv9_2_1-full.tar.gz` | **CI build-time feed** for public `exr-converter` Releases |

Public **GitHub Release artifacts** for EXR Converter may include only:

- `libr3d_bridge.{dylib,so,dll}`
- RED `Redistributable/*` dynamic libraries

…under a private app folder (`…/r3d/`), never headers or static libs.

### Refresh the private CI feed

```bash
# After unpacking a new official SDK under ~/code/r3d-sdk-private/R3DSDKv9_*
cd ~/code/r3d-sdk-private
./scripts/package_release.sh
# retags/uploads R3DSDKv9_2_1-full.tar.gz to release sdk-9.2.1
```

---

## Developer setup (local)

```bash
# Full SDK already at the recommended path:
#   ~/code/r3d-sdk-private/R3DSDKv9_2_1

cd ~/code/exr-converter
make r3d-bridge
# → build/r3d/libr3d_bridge.* + build/r3d/redistributable/

# Or pull the same tarball CI uses (needs gh auth or R3D_SDK_READ_TOKEN):
make r3d-sdk-fetch   # → .r3d-sdk/R3DSDKv9_2_1 (gitignored)
make r3d-bridge
```

Override discovery:

| Env var | Meaning |
|---------|---------|
| `R3D_SDK_ROOT` | Unpacked SDK root for **building** the bridge |
| `EXR_CONVERTER_R3D_BRIDGE` | Path to `libr3d_bridge.*` (or its directory) |
| `EXR_CONVERTER_R3D_LIBS` / `R3D_SDK_LIBS` | Folder containing `REDR3D.*` redistributables |
| `EXR_CONVERTER_R3D_CPU` | Set to `1` to skip GPU decode (CPU only) |
| `R3D_SDK_READ_TOKEN` | PAT that can download the private Release asset |

Convert:

```bash
exr_converter video2exr -i /path/clip.R3D -o /tmp/exr_out \
  --src "Log3G10 REDWideGamutRGB" --dst ACEScg
```

On Linux and on Windows with **Add EXR Converter to PATH**, the command is
`exr-converter`. From a source checkout, see
[Running from source](./cli.md#running-from-source).

---

## CI / GitHub Release builds

The **Release** workflow (Nuitka multi-OS):

1. If secret **`R3D_SDK_READ_TOKEN`** is set → download `sdk-9.2.1` / `R3DSDKv9_2_1-full.tar.gz` from the private repo.
2. Build `libr3d_bridge` (macOS / Linux / Windows + MSVC).
3. After Nuitka, copy **bridge + Redistributable only** into `…/r3d/` next to the executable.
4. Refuse the build if headers / `.a` / `.lib` appear under that folder.
5. Linux (Rocky Linux 8): drop RED GPU libraries over the glibc 2.28 floor,
   then the whole `r3d/` folder if the decoder still needs a newer glibc.

If the secret is missing, Release still publishes the app **without** R3D support.

```bash
# Set or rotate the secret (fine-grained PAT with read on r3d-sdk-private is ideal)
gh secret set R3D_SDK_READ_TOKEN --repo derek-rein/exr-converter
```

---

## Packaging layout (shipped)

```text
macOS:  EXR Converter.app/Contents/MacOS/r3d/
Linux:  <dist>/r3d/        (source builds; release packages omit it)
Windows:<dist>/r3d/
          libr3d_bridge.*
          REDR3D.*  REDDecoder.*  …   # original Redistributable names only
```

---

## Troubleshooting

| Symptom | Fix |
|---------|-----|
| `R3D is unavailable in this build` | Expected from source. Use a Release binary, or `make r3d-bridge` / set `EXR_CONVERTER_R3D_BRIDGE` |
| `RED Redistributable libraries not found` | Set `EXR_CONVERTER_R3D_LIBS` or rebuild bridge (copies redistributables) |
| `R3D bridge init failed` | Wrong folder (must contain `REDR3D.*`); SDK version mismatch |
| CI skips R3D | Secret `R3D_SDK_READ_TOKEN` not set or cannot read private release |
| `.r3d` unavailable in a Linux release package | Expected. The RED runtime needs glibc 2.29 and is left out of the Rocky Linux 8 build. Use macOS or Windows, or build from source on a newer Linux |
| Wrong colors | Use Log3G10 / RWG source (auto-detect). The primary pipeline is not display Rec.709 |
| Multi-part classic R3D | Point at any part (e.g. `…_001.R3D`); the SDK loads siblings |
| `._….R3D` in browser | macOS AppleDouble metadata next to the real clip, hidden from the video browser (not media) |
| `.RMD` next to clip | RED metadata recipe sidecar, not listed as video (open the `.R3D`) |
| Convert log says `CPU` on a KOMODO `.R3D` | GPU init failed (Metal / CUDA / OpenCL). Rebuild `make r3d-bridge`. CUDA needs a NVIDIA driver + `cudart` next to the RED libs; OpenCL needs a GPU ICD. Force CPU with `EXR_CONVERTER_R3D_CPU=1` to compare. |

Sample clips (from RED / Nikon, not this repo):

- https://www.red.com/sample-r3d-files  
- Nikon N-RAW / R3D NE sample downloads (see SDK `Readme.txt`)

## Bridge source location

`scripts/build_r3d_bridge.py` finds the confidential bridge source via
`R3D_BRIDGE_SRC`, `~/code/r3d-sdk-private/bridge`, or by downloading the
`derek-rein/r3d-sdk-private` tarball at `R3D_BRIDGE_REF` (default `bridge-v2`)
using `R3D_SDK_READ_TOKEN` / `gh auth`. Without access, builds skip the bridge
and the app reports the format as unavailable.

The build hides compiler and linker output, because public CI logs are
world-readable and diagnostics can quote the confidential source. It prints
only success or the exit code. Set `PRIVATE_BUILD_VERBOSE=1` on a private
machine to see the full output.
