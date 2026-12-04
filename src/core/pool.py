"""Parallel OCIO + EXR I/O helpers for process *and* thread pools.

Process workers lazily initialize their own OCIO CPUProcessor on first use
since OCIO.Config objects cannot be pickled across process boundaries.
Thread workers share a process-wide cache protected by a lock (Video→EXR
uses a thread pool so decoded frames are not pickled).
"""

from __future__ import annotations

import threading

import numpy as np
import PyOpenColorIO as OCIO

from .exr_io import read_image, read_image_alpha, write_exr
from .ocio_utils import apply_packed_rgb, load_config_from_source_info, make_export_processor
from .pixel_aspect import PixelAspect

# Workers cache up to two CPUProcessors: one for src→working (OCIO load
# stage) and one for working→display (OCIO display stage).  Each is keyed
# on (config_source, config_path, src, dst) so they only rebuild when the
# args change.
_worker_cpus: dict[tuple[str, str, str, str], OCIO.CPUProcessor] = {}
_worker_export_cpus: dict[tuple[str, str, str, str], OCIO.CPUProcessor] = {}
_worker_cpus_lock = threading.Lock()


def _ensure_cpu(
    config_source: str, config_path: str, src_space: str, dst_space: str
) -> OCIO.CPUProcessor:
    """Return a cached ColorSpaceTransform CPUProcessor, rebuilding when args change."""
    key = (config_source, config_path, src_space, dst_space)
    with _worker_cpus_lock:
        cached = _worker_cpus.get(key)
        if cached is not None:
            return cached

    # Prefer the shared loader so version-mismatch errors include the fix hint
    # (Nuitka / a stale venv can leave PyOpenColorIO on a library older than 2.5).
    cfg = load_config_from_source_info(config_source, config_path)
    proc = cfg.getProcessor(src_space, dst_space).getDefaultCPUProcessor()

    with _worker_cpus_lock:
        # Another thread may have won the race; reuse theirs if so.
        existing = _worker_cpus.get(key)
        if existing is not None:
            return existing
        _worker_cpus[key] = proc
        return proc


def _ensure_export_cpu(
    config_source: str, config_path: str, src_space: str, dst_space: str
) -> OCIO.CPUProcessor:
    """Cached EXR→Video dest processor (display/view when *dst_space* is a display)."""
    key = (config_source, config_path, src_space, dst_space)
    with _worker_cpus_lock:
        cached = _worker_export_cpus.get(key)
        if cached is not None:
            return cached

    cfg = load_config_from_source_info(config_source, config_path)
    proc = make_export_processor(cfg, src_space, dst_space)

    with _worker_cpus_lock:
        existing = _worker_export_cpus.get(key)
        if existing is not None:
            return existing
        _worker_export_cpus[key] = proc
        return proc


def quantize_u16(values: np.ndarray) -> np.ndarray:
    """0..1 float → uint16 codes, rounded to nearest (not truncated)."""
    return np.clip(np.rint(values * 65535.0), 0.0, 65535.0).astype(np.uint16)


def _alpha_over_rgb(bg_rgb: np.ndarray, fg_rgba: np.ndarray) -> np.ndarray:
    """Composite *fg_rgba* over *bg_rgb* (both float32, working space)."""
    a = fg_rgba[..., 3:4]
    fg = fg_rgba[..., :3]
    return fg * a + bg_rgb * (1.0 - a)


def process_frame_v2e(
    idx: int,
    rgb: np.ndarray,
    out_path: str,
    compression: str,
    config_source: str,
    config_path: str,
    src_space: str,
    dst_space: str,
    exr_opts: dict[str, str] | None = None,
    extra_attrs: dict[str, str] | None = None,
    aspect: PixelAspect | None = None,
) -> int:
    """OCIO transform + write one EXR frame. Returns frame index."""
    cpu = _ensure_cpu(config_source, config_path, src_space, dst_space)
    h, w = rgb.shape[:2]
    buf = np.ascontiguousarray(rgb[:, :, :3], dtype=np.float32)
    apply_packed_rgb(cpu, buf, threaded=False)
    write_exr(
        out_path,
        buf,
        compression=compression,
        src_space=src_space,
        dst_space=dst_space,
        exr_opts=exr_opts,
        extra_attrs=extra_attrs,
        aspect=aspect,
    )
    return idx


def process_frame_e2v(
    idx: int,
    path: str,
    config_source: str,
    config_path: str,
    src_space: str,
    working_space: str,
    dst_space: str,
    overlay_working: np.ndarray | None = None,
    with_alpha: bool = False,
) -> tuple[int, np.ndarray]:
    """Read one still (EXR/PNG/JPG/…), run working-space comp, return (idx, rgb_u16).

    With *with_alpha* the array is H×W×4: the source alpha (clipped to 0..1,
    opaque when the frame has none) is appended as a fourth uint16 channel.

    Pipeline:

    1. read image (in *src_space*)
    2. OCIO src→working (scene-linear)
    3. composite *overlay_working* (alpha-over) if provided — ``overlay_working``
       is a float32 RGBA buffer **already linearised into the working space**
    4. OCIO working→display
    5. quantise to uint16

    Raises
    ------
    RuntimeError
        If the frame cannot be read.
    """
    rgb = read_image(path)
    h, w = rgb.shape[:2]
    if overlay_working is not None and overlay_working.shape[:2] == (h, w):
        cpu_to_working = _ensure_cpu(config_source, config_path, src_space, working_space)
        cpu_to_display = _ensure_export_cpu(config_source, config_path, working_space, dst_space)
        apply_packed_rgb(cpu_to_working, rgb, threaded=False)
        rgb = _alpha_over_rgb(rgb, overlay_working)
        rgb = np.ascontiguousarray(rgb, dtype=np.float32)
        apply_packed_rgb(cpu_to_display, rgb, threaded=False)
    else:
        cpu_direct = _ensure_export_cpu(config_source, config_path, src_space, dst_space)
        apply_packed_rgb(cpu_direct, rgb, threaded=False)

    rgb_u16 = quantize_u16(rgb)
    if with_alpha:
        alpha = read_image_alpha(path)
        if alpha is None or alpha.shape[:2] != (h, w):
            a_u16 = np.full((h, w, 1), 65535, dtype=np.uint16)
        else:
            a_u16 = quantize_u16(alpha)[..., None]
        rgb_u16 = np.ascontiguousarray(np.concatenate([rgb_u16, a_u16], axis=-1))
    return idx, rgb_u16
