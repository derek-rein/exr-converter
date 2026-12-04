from __future__ import annotations

import multiprocessing
import os
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import (
    FIRST_COMPLETED,
    Executor,
    Future,
    ProcessPoolExecutor,
    ThreadPoolExecutor,
    wait,
)
from contextlib import closing
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

import av
import numpy as np
import PyOpenColorIO as OCIO

from .color_tags import ColorTags, apply_to_codec_context, color_tags_for_destination
from .constants import ENCODER_AUTO, OXIDEAV_PRORES_KEYS, video_codec_by_key
from .encoders import (
    EncoderChoice,
    encode_frame,
    open_encoder,
    partial_output_path,
    pick_encoder,
    run_with_fallback,
)
from .errors import ConversionCancelled
from .exr_io import image_has_alpha, image_header_size, read_image, read_image_alpha, write_exr
from .fps import FpsValue, format_fps
from .ocio_utils import (
    apply_packed_rgb,
    export_dest_label,
    get_compositing_space,
    get_interchange_space,
    get_internal_overlay_authoring_space,
    linearize_overlay,
    load_config_from_source_info,
    make_cpu_processor,
    make_export_processor,
)
from .oxideav_prores import is_available as oxideav_prores_available
from .oxideav_prores import open_writer, unavailable_reason, write_rgb48_frame
from .pixel_aspect import (
    SQUARE,
    PixelAspect,
    apply_override,
    apply_stream_sample_aspect,
    aspect_from_still,
    describe,
    merge_for_write,
    pixel_aspect_of,
    tagged_sample_aspect,
)
from .pool import _alpha_over_rgb, process_frame_e2v, process_frame_v2e, quantize_u16
from .sequence import find_exr_sequence
from .yuv import is_ycbcr_pix_fmt, pix_fmt_has_alpha, pix_fmt_without_alpha, rgb48_to_video_frame

ProgressCallback = Callable[[int, int], None]
LogCallback = Callable[[str], None]

_DEFAULT_WORKERS = min(os.cpu_count() or 4, 8)

# Always spawn — forking a Qt multi-threaded process on Linux deadlocks.
_MP_CTX = multiprocessing.get_context("spawn")

# Cap ordered-encode / in-flight decode staging so out-of-order completion
# and large float32 RGB buffers cannot pin multi-GB queues on 4K+ jobs.
_READY_BYTES_BUDGET = 256 * 1024 * 1024  # 256 MiB


def _process_pool(max_workers: int) -> ProcessPoolExecutor:
    return ProcessPoolExecutor(max_workers=max_workers, mp_context=_MP_CTX)


def _thread_pool(max_workers: int) -> ThreadPoolExecutor:
    """Thread pool for Video→EXR (avoids pickling full RGB frames)."""
    return ThreadPoolExecutor(max_workers=max_workers)


def _array_nbytes(arr: np.ndarray | None) -> int:
    if arr is None:
        return 0
    return int(getattr(arr, "nbytes", 0) or 0)


def _ensure_ocio(
    ocio_cfg: OCIO.Config | None,
    config_source: str,
    config_path: str,
) -> OCIO.Config:
    if ocio_cfg is not None:
        return ocio_cfg
    return load_config_from_source_info(config_source, config_path)


# Common non-integer broadcast / film rates → exact rationals for libav.
_FPS_RATIONALS: dict[float, Fraction] = {
    23.976: Fraction(24000, 1001),
    23.98: Fraction(24000, 1001),
    29.97: Fraction(30000, 1001),
    59.94: Fraction(60000, 1001),
}


def _frame_num_from_path(filepath: str) -> int | None:
    """Extract the frame number from a ``name.####.ext`` filename."""
    import re

    # Prefer name.FRAME.ext (canonical).
    m = re.search(r"\.(\d+)\.[A-Za-z0-9]+$", Path(filepath).name)
    if m:
        return int(m.group(1))
    # Legacy trailing digits on stem (should not appear for new writes).
    stem = Path(filepath).stem
    m = re.search(r"(\d+)$", stem)
    if m:
        return int(m.group(1))
    return None


def _fps_to_rate(fps: FpsValue) -> Fraction | int:
    """Return a libav-compatible frame rate (prefer exact rationals).

    A :class:`~fractions.Fraction` (``--fps 24000/1001``) is used as given.
    Decimals snap to the usual NTSC rationals (23.976 → 24000/1001).
    """
    if isinstance(fps, Fraction):
        if fps <= 0:
            return 24
        if fps.denominator == 1:
            return int(fps.numerator)
        if fps.denominator > 1_000_000:
            fps = fps.limit_denominator(1_000_000)
        return fps
    if fps <= 0:
        return 24
    # Exact integer rates.
    if abs(fps - round(fps)) < 1e-6:
        return int(round(fps))
    for key, rat in _FPS_RATIONALS.items():
        if abs(fps - key) < 0.01:
            return rat
    # Approximate any other float as a reduced fraction (cap denominator).
    return Fraction(fps).limit_denominator(1001)


def _video_metadata(
    src_space: str = "",
    dst_space: str = "",
    codec_key: str = "",
) -> dict[str, str]:
    """Build metadata dict for video container."""
    from .constants import APP_NAME, APP_VERSION

    meta: dict[str, str] = {
        "encoder": f"{APP_NAME} {APP_VERSION}",
    }
    if src_space:
        meta["source_colorspace"] = src_space
    if dst_space:
        meta["dest_colorspace"] = dst_space
    if codec_key:
        meta["codec_preset"] = codec_key
    return meta


def _scaled_dims(w: int, h: int, scale: float) -> tuple[int, int]:
    """Return even-dimensioned (w, h) after applying scale."""
    if scale >= 1.0:
        return w, h
    sw = max(2, int(w * scale + 0.5))
    sh = max(2, int(h * scale + 0.5))
    sw -= sw % 2
    sh -= sh % 2
    return sw, sh


def default_codec_opts(codec_key: str) -> dict[str, str]:
    """Built-in codec options when the caller does not supply any."""
    from .constants import (
        DEFAULT_CINEFORM_QUALITY,
        DNXHR_PROFILE,
        PRORES_KS_PROFILE,
        PRORES_VT_PROFILE,
    )

    if codec_key in PRORES_KS_PROFILE:
        return {"profile": PRORES_KS_PROFILE[codec_key], "vendor": "apl0"}
    if codec_key in PRORES_VT_PROFILE:
        # VideoToolbox accepts numeric profile 0–5 (same ladder as prores_ks).
        return {"profile": PRORES_VT_PROFILE[codec_key]}
    if codec_key in DNXHR_PROFILE:
        return {"profile": DNXHR_PROFILE[codec_key]}
    if codec_key == "h264":
        return {"crf": "18", "preset": "medium"}
    if codec_key in ("hevc", "hevc_8", "hevc_12"):
        return {"crf": "18", "preset": "medium"}
    if codec_key in ("cineform", "cineform_rgb"):
        return {"quality": DEFAULT_CINEFORM_QUALITY}
    if codec_key in ("ffv1", "ffv1_12"):
        return {"slicecrc": "1"}
    return {}


# Backward-compatible private alias (tests / older call sites).
_default_codec_opts = default_codec_opts


def _software_codec_opts(codec_key: str, codec_opts: dict[str, str] | None) -> dict[str, str]:
    """Defaults for *codec_key*, overridden by *codec_opts* (from GUI/CLI)."""
    opts = dict(default_codec_opts(codec_key))
    if codec_opts:
        opts.update({str(k): str(v) for k, v in codec_opts.items()})
    return opts


def _configure_stream(
    stream,
    codec_key: str,
    codec_opts: dict[str, str] | None = None,
) -> None:
    """Set codec-specific options on a PyAV output stream.

    *codec_opts* (from GUI/CLI) overrides the defaults for the given *codec_key*.
    """
    opts = _software_codec_opts(codec_key, codec_opts)
    if opts:
        stream.options = opts


def _cancel_pool(pool: Executor, pending: dict) -> None:
    """Best-effort cancel of in-flight pool work."""
    for fut in list(pending):
        fut.cancel()
    pending.clear()
    try:
        pool.shutdown(wait=False, cancel_futures=True)
    except TypeError:
        # Older Python without cancel_futures (not expected on 3.13).
        pool.shutdown(wait=False)


def _bake_slate_to_display(
    slate_rgba_srgb: np.ndarray,
    ocio_cfg: OCIO.Config,
    overlay_authoring_space: str,
    working_space: str,
    dst_space: str,
    slate_overlay_working: np.ndarray | None,
) -> np.ndarray:
    """Take a sRGB-encoded slate (float32 RGBA) through the working-space pipeline.

    Steps mirror the per-frame worker:

    1. sRGB paint → working via app-anchor linearise (not the user config)
    2. composite the slate-watermark overlay (already in working space)
    3. working → display on the **user** config

    Returns float32 RGB in display space, ready for ``rgb48le`` encoding.
    """
    import numpy as np

    from .ocio_utils import linearize_overlay

    # Keep float precision (no uint8 round-trip). linearize_overlay accepts
    # float32 RGBA in 0–1 sRGB authoring encoding.
    slate = np.asarray(slate_rgba_srgb, dtype=np.float32)
    if slate.shape[-1] == 3:
        a = np.ones(slate.shape[:2] + (1,), dtype=np.float32)
        slate = np.concatenate([slate, a], axis=-1)
    lin = linearize_overlay(
        ocio_cfg,
        slate,
        src_space=overlay_authoring_space,
        working_space=working_space,
    )
    rgb = np.ascontiguousarray(lin[..., :3], dtype=np.float32)
    h, w = rgb.shape[:2]

    if slate_overlay_working is not None and slate_overlay_working.shape[:2] == (h, w):
        rgb = _alpha_over_rgb(rgb, slate_overlay_working)
        rgb = np.ascontiguousarray(rgb, dtype=np.float32)

    cpu_to_display = make_export_processor(ocio_cfg, working_space, dst_space)
    apply_packed_rgb(cpu_to_display, rgb)
    return rgb


def _resize_u16(arr: np.ndarray, ow: int, oh: int) -> np.ndarray:
    """Resize HxWx3 (rgb48le) or HxW (gray16le) uint16 with swscale."""
    fmt = "rgb48le" if arr.ndim == 3 else "gray16le"
    vf = av.VideoFrame.from_ndarray(np.ascontiguousarray(arr), format=fmt)
    vf = vf.reformat(width=ow, height=oh)
    return np.ascontiguousarray(vf.to_ndarray(format=fmt))


def _encode_rgb_u16(
    stream,
    container,
    rgb_u16: np.ndarray,
    pix_fmt: str,
    ow: int,
    oh: int,
    alpha_u16: np.ndarray | None = None,
    watermark: Any = None,
) -> None:
    """Encode one full-range RGB48 frame (optional HxW alpha) as *pix_fmt*.

    *watermark* (a TrustMark ``FrameWatermark``) marks the RGB at output size.

    Y'CbCr conversion is done by :func:`~src.core.yuv.rgb48_to_video_frame`
    (BT.709, rounded) instead of the encoder's implicit swscale step.
    """
    if rgb_u16.ndim == 3 and rgb_u16.shape[2] == 4:
        if alpha_u16 is None:
            alpha_u16 = rgb_u16[..., 3]
        rgb_u16 = rgb_u16[..., :3]
    h, w = rgb_u16.shape[:2]
    if (w, h) != (ow, oh):
        rgb_u16 = _resize_u16(rgb_u16, ow, oh)
        if alpha_u16 is not None:
            alpha_u16 = _resize_u16(alpha_u16, ow, oh)
    if watermark is not None:
        rgb_u16 = watermark.apply_u16(np.ascontiguousarray(rgb_u16))
    vf = rgb48_to_video_frame(rgb_u16, pix_fmt, alpha_u16)
    container.mux(encode_frame(stream, vf))


def _select_software_pix_fmt(
    pix_fmt_out: str, first_path: str, log: LogCallback | None
) -> tuple[str, bool]:
    """Return ``(pix_fmt, carry_alpha)``: drop the alpha plane when the source has none."""
    if not pix_fmt_has_alpha(pix_fmt_out):
        return pix_fmt_out, False
    try:
        has_alpha = image_has_alpha(first_path)
    except Exception:
        has_alpha = False
    if has_alpha:
        if log:
            log(f"Source has alpha: writing it to the {pix_fmt_out} alpha plane")
        return pix_fmt_out, True
    no_alpha = pix_fmt_without_alpha(pix_fmt_out)
    if log and no_alpha != pix_fmt_out:
        log(f"Source has no alpha: writing {no_alpha} (no alpha plane)")
    return no_alpha, False


def _setup_video_stream(
    container,
    encoder: EncoderChoice,
    rate,
    width: int,
    height: int,
    tags: ColorTags,
    sample_aspect: float = 1.0,
):
    stream = container.add_stream(encoder.libav_codec, rate=rate)
    stream.width = width
    stream.height = height
    encoder.configure(stream)
    apply_stream_sample_aspect(stream, sample_aspect)
    if is_ycbcr_pix_fmt(encoder.pix_fmt):
        apply_to_codec_context(stream.codec_context, tags)
    return stream


def _e2v_encoder(
    codec_key: str,
    video_codec: str,
    pix_fmt: str,
    codec_opts: dict[str, str] | None,
    mode: str,
    width: int,
    height: int,
) -> EncoderChoice:
    """Encoder for EXR → Video. Hardware takes only ``crf`` / ``preset`` from the options."""
    opts = _software_codec_opts(codec_key, codec_opts)
    software = EncoderChoice(video_codec, pix_fmt, opts)
    spec = video_codec_by_key(codec_key)
    if spec is None or spec.libav_codec != video_codec:
        return software
    try:
        crf = int(opts.get("crf", 18))
    except ValueError:
        crf = 18
    return pick_encoder(
        software,
        codec_key=codec_key,
        bit_depth=spec.bit_depth,
        mode=mode,
        crf=crf,
        preset=opts.get("preset", "medium"),
        width=width,
        height=height,
    )


def _open_output_container(output_video: Path, pix_fmt: str):
    """Open the output; MOV/MP4 always get a ``colr`` atom for Y'CbCr video.

    FFmpeg's muxer skips ``colr`` unless primaries, transfer and matrix are
    all known. ACEScct and other log masters leave primaries / transfer
    unspecified, but players still need the BT.709 matrix tag.
    """
    options: dict[str, str] = {}
    if Path(output_video).suffix.lower() in (".mov", ".mp4", ".m4v") and is_ycbcr_pix_fmt(pix_fmt):
        options["movflags"] = "+write_colr"
    return av.open(str(output_video), mode="w", options=options)


def _log_color_tags(log: LogCallback | None, tags: ColorTags) -> None:
    if not log:
        return
    if tags.is_unspecified:
        log(
            "Colour tags: matrix BT.709, primaries and transfer unspecified "
            "(no H.273 code for the destination)"
        )
    else:
        log(
            f"Colour tags: matrix {tags.matrix}, primaries {tags.primaries}, "
            f"transfer {tags.transfer} (H.273)"
        )


def _encode_slate_video_frame(
    slate_rgb_display: np.ndarray,
    stream,
    container,
    ow: int,
    oh: int,
    pix_fmt: str = "",
    watermark: Any = None,
) -> None:
    """Encode a slate (float32 RGB **already in display space**) as a video frame.

    Resizes when the slate is not *ow* × *oh*.
    """
    rgb_u16 = quantize_u16(slate_rgb_display)
    _encode_rgb_u16(
        stream, container, rgb_u16, pix_fmt or str(stream.pix_fmt), ow, oh, watermark=watermark
    )


def _fps_num_den(fps: FpsValue) -> tuple[int, int]:
    rate = _fps_to_rate(fps)
    if isinstance(rate, Fraction):
        return int(rate.numerator), int(rate.denominator)
    return int(rate), 1


def _check_cancel(cancel_check: Callable[[], bool] | None) -> None:
    if cancel_check and cancel_check():
        raise ConversionCancelled()


def _ordered_results(
    pool: Executor,
    fn: Callable[..., tuple[int, np.ndarray]],
    jobs: Iterable[tuple[Any, ...]],
    *,
    max_inflight: int,
    item_bytes: int,
    cancel_check: Callable[[], bool] | None,
) -> Iterator[np.ndarray]:
    """Run ``fn(*job)`` on *pool* and yield each result's array in job order.

    At most *max_inflight* jobs run at once, and submitting pauses while the
    arrays waiting to be yielded plus *item_bytes* per running job would pass
    ``_READY_BYTES_BUDGET``. Unfinished jobs are cancelled if the consumer
    stops early or a job fails.
    """
    job_iter = iter(jobs)
    pending: dict[Future, int] = {}
    ready: dict[int, np.ndarray] = {}
    ready_bytes = 0
    submitted = next_out = 0
    exhausted = False
    try:
        while True:
            while (
                not exhausted
                and len(pending) < max_inflight
                and ready_bytes + len(pending) * item_bytes < _READY_BYTES_BUDGET
            ):
                _check_cancel(cancel_check)
                job = next(job_iter, None)
                if job is None:
                    exhausted = True
                else:
                    pending[pool.submit(fn, *job)] = submitted
                    submitted += 1
            if not pending:
                return
            _check_cancel(cancel_check)
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for fut in done:
                arr = fut.result()[1]
                ready[pending.pop(fut)] = arr
                ready_bytes += _array_nbytes(arr)
            while next_out in ready:
                arr = ready.pop(next_out)
                ready_bytes -= _array_nbytes(arr)
                next_out += 1
                yield arr
    finally:
        if pending:
            _cancel_pool(pool, pending)


@dataclass
class _DisplayFrames:
    """An image sequence through OCIO (src → working → overlay → display) as uint16 RGB.

    Frames run on a process pool when the config can be rebuilt from its source
    and the overlay is shared by every frame; otherwise in this process.
    """

    paths: list[str]
    ocio_cfg: OCIO.Config
    src_space: str
    working_space: str
    dst_space: str
    config_source: str
    config_path: str
    workers: int
    source_size: tuple[int, int]
    burnin_working: np.ndarray | None = None
    overlay_provider: Callable[[int | None], np.ndarray | None] | None = None
    overlay_auth_space: str = ""

    @property
    def pooled(self) -> bool:
        return (
            self.overlay_provider is None
            and self.workers > 1
            and bool(self.config_source or self.config_path)
        )

    def log_ocio(self, log: LogCallback | None, how: str = "") -> None:
        if not log:
            return
        how = how or (f"{self.workers} workers" if self.pooled else "in-process")
        dest = export_dest_label(self.ocio_cfg, self.working_space, self.dst_space)
        log(f"OCIO: {self.src_space} \u2192 {self.working_space} \u2192 {dest}  ({how})")

    def iter(
        self, *, with_alpha: bool, cancel_check: Callable[[], bool] | None
    ) -> Iterator[np.ndarray]:
        """Each frame as H×W×3 uint16, or H×W×4 with the source alpha when *with_alpha*."""
        if self.pooled:
            return self._iter_pooled(with_alpha, cancel_check)
        return self._iter_serial(with_alpha, cancel_check)

    def _iter_pooled(
        self, with_alpha: bool, cancel_check: Callable[[], bool] | None
    ) -> Iterator[np.ndarray]:
        w, h = self.source_size
        jobs = (
            (
                idx,
                path,
                self.config_source,
                self.config_path,
                self.src_space,
                self.working_space,
                self.dst_space,
                self.burnin_working,
                with_alpha,
            )
            for idx, path in enumerate(self.paths, 1)
        )
        with _process_pool(self.workers) as pool:
            yield from _ordered_results(
                pool,
                process_frame_e2v,
                jobs,
                max_inflight=self.workers * 2,
                item_bytes=max(1, w * h * (4 if with_alpha else 3) * 2),
                cancel_check=cancel_check,
            )

    def _iter_serial(
        self, with_alpha: bool, cancel_check: Callable[[], bool] | None
    ) -> Iterator[np.ndarray]:
        cfg = self.ocio_cfg
        cpu_to_working = make_cpu_processor(cfg, self.src_space, self.working_space)
        cpu_to_display = make_export_processor(cfg, self.working_space, self.dst_space)
        auth_space = self.overlay_auth_space or get_internal_overlay_authoring_space()
        for path in self.paths:
            _check_cancel(cancel_check)
            rgb = read_image(path)
            frame_buf = np.ascontiguousarray(rgb[:, :, :3], dtype=np.float32)
            fh, fw = frame_buf.shape[:2]
            apply_packed_rgb(cpu_to_working, frame_buf)

            # Per-frame tokens (e.g. <frame>) require re-rendering + re-linearising
            # the overlay each frame; otherwise reuse the shared pre-baked buffer.
            overlay = self.burnin_working
            if self.overlay_provider is not None:
                overlay_u8 = self.overlay_provider(_frame_num_from_path(path))
                overlay = (
                    linearize_overlay(
                        cfg, overlay_u8, src_space=auth_space, working_space=self.working_space
                    )
                    if overlay_u8 is not None
                    else None
                )
            if overlay is not None and overlay.shape[:2] == (fh, fw):
                frame_buf = np.ascontiguousarray(
                    _alpha_over_rgb(frame_buf, overlay), dtype=np.float32
                )

            apply_packed_rgb(cpu_to_display, frame_buf)
            rgb_u16 = quantize_u16(frame_buf)
            if with_alpha:
                alpha = read_image_alpha(path)
                if alpha is not None and alpha.shape[:2] == (fh, fw):
                    a_u16 = quantize_u16(alpha)[..., None]
                else:
                    a_u16 = np.full((fh, fw, 1), 65535, dtype=np.uint16)
                rgb_u16 = np.ascontiguousarray(np.concatenate([rgb_u16, a_u16], axis=-1))
            yield rgb_u16


def _fit_u16(rgb_u16: np.ndarray, ow: int, oh: int, watermark: Any = None) -> np.ndarray:
    """HxWx3 uint16 at *ow* × *oh*, watermarked when *watermark* is set."""
    if rgb_u16.shape[:2] != (oh, ow):
        rgb_u16 = _resize_u16(rgb_u16, ow, oh)
    rgb_u16 = np.ascontiguousarray(rgb_u16)
    if watermark is not None:
        rgb_u16 = watermark.apply_u16(rgb_u16)
    return rgb_u16


def _e2v_oxideav(
    frames: _DisplayFrames,
    output_video: Path,
    *,
    fps: FpsValue,
    codec_key: str,
    out_size: tuple[int, int],
    slate_display: np.ndarray | None,
    watermark: Any,
    progress: ProgressCallback | None,
    cancel_check: Callable[[], bool] | None,
    log: LogCallback | None,
) -> None:
    """EXR→video via in-process oxideav-prores PyO3 bindings (RDD-36)."""
    if not oxideav_prores_available():
        raise RuntimeError(unavailable_reason())

    ow, oh = out_size
    fps_num, fps_den = _fps_num_den(fps)
    output_video = Path(output_video)
    if output_video.suffix.lower() != ".mov":
        output_video = output_video.with_suffix(".mov")
    output_video.parent.mkdir(parents=True, exist_ok=True)

    frames.log_ocio(log, f"oxideav-prores {codec_key}, in-process")
    tags = color_tags_for_destination(frames.ocio_cfg, frames.working_space, frames.dst_space)
    _log_color_tags(log, tags)
    tmp = partial_output_path(output_video)
    writer = open_writer(tmp, ow, oh, fps_num, fps_den, codec_key, color_tags=tags)
    total = len(frames.paths)
    finished = 0
    try:
        try:
            if slate_display is not None:
                write_rgb48_frame(writer, _fit_u16(quantize_u16(slate_display), ow, oh, watermark))
                if log:
                    log("Slate frame encoded as first video frame (oxideav)")
            with closing(frames.iter(with_alpha=False, cancel_check=cancel_check)) as it:
                for rgb_u16 in it:
                    write_rgb48_frame(writer, _fit_u16(rgb_u16, ow, oh, watermark))
                    finished += 1
                    if progress:
                        progress(finished, total)
        finally:
            writer.close()
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    os.replace(tmp, output_video)

    if log:
        log(f"Wrote {output_video} ({finished} frames, {format_fps(fps)} fps, oxideav)")


def _e2v_libav(
    frames: _DisplayFrames,
    output_video: Path,
    *,
    fps: FpsValue,
    video_codec: str,
    pix_fmt_out: str,
    codec_key: str,
    codec_opts: dict[str, str] | None,
    encoder_mode: str,
    out_size: tuple[int, int],
    slate_display: np.ndarray | None,
    watermark: Any,
    progress: ProgressCallback | None,
    cancel_check: Callable[[], bool] | None,
    log: LogCallback | None,
    sample_aspect: float = 1.0,
) -> None:
    """EXR→video through a PyAV (FFmpeg) encoder, software or hardware."""
    ow, oh = out_size
    output_video = Path(output_video)
    output_video.parent.mkdir(parents=True, exist_ok=True)
    frames.log_ocio(log)

    pix_fmt_out, carry_alpha = _select_software_pix_fmt(pix_fmt_out, frames.paths[0], log)
    encoder = _e2v_encoder(codec_key, video_codec, pix_fmt_out, codec_opts, encoder_mode, ow, oh)
    if log and encoder.hardware:
        log(f"Encoder: {encoder.label}")
    tags = color_tags_for_destination(frames.ocio_cfg, frames.working_space, frames.dst_space)
    if is_ycbcr_pix_fmt(encoder.pix_fmt):
        _log_color_tags(log, tags)
    rate = _fps_to_rate(fps)
    total = len(frames.paths)

    tmp = partial_output_path(output_video)

    def attempt(enc: EncoderChoice) -> None:
        container = _open_output_container(tmp, enc.pix_fmt)
        container.metadata.update(_video_metadata(frames.src_space, frames.dst_space, codec_key))
        try:
            stream = _setup_video_stream(
                container, enc, rate, ow, oh, tags, sample_aspect=sample_aspect
            )
            open_encoder(stream)
            if slate_display is not None:
                _encode_slate_video_frame(
                    slate_display, stream, container, ow, oh, enc.pix_fmt, watermark=watermark
                )
                if log:
                    log("Slate frame encoded as first video frame")
            with closing(frames.iter(with_alpha=carry_alpha, cancel_check=cancel_check)) as it:
                for idx, rgb_u16 in enumerate(it, 1):
                    _encode_rgb_u16(
                        stream, container, rgb_u16, enc.pix_fmt, ow, oh, watermark=watermark
                    )
                    if progress:
                        progress(idx, total)
            container.mux(encode_frame(stream, None))
        finally:
            container.close()

    try:
        run_with_fallback(encoder, attempt, log)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    os.replace(tmp, output_video)
    if log:
        log(f"Wrote {output_video} ({total} frames, {format_fps(fps)} fps)")


# ---- video -> exr ----------------------------------------------------------


def run_video_to_exr(
    video_path: str,
    output_dir: Path,
    ocio_cfg: OCIO.Config | None,
    src_space: str,
    dst_space: str,
    progress: ProgressCallback | None = None,
    cancel_check: Callable[[], bool] | None = None,
    log: LogCallback | None = None,
    compression: str = "dwaa",
    workers: int = 0,
    config_source: str = "",
    config_path: str = "",
    scale: float = 1.0,
    padding: int = 4,
    start_frame: int = 1001,
    frame_set: set[int] | None = None,
    exr_opts: dict[str, str] | None = None,
    deinterlace: str = "auto",
    output_name: str = "",
    pixel_aspect: float | None = None,
) -> None:
    """Decode video / R3D / BRAW / CinemaDNG → OCIO → EXR sequence (ingest).

    Files are always written as ``{output_name}.{frame:0N}.ext`` (dot pad only).
    *output_name* defaults to the video stem when empty. Slate / burn-in /
    watermark are **never** applied on this path.

    RED R3D / Nikon N-RAW (``.r3d`` / ``.nev``) and Blackmagic RAW (``.braw``)
    use optional SDK bridges when available (see ``docs/r3d.md``,
    ``docs/braw.md``); other formats use PyAV. All share the same OCIO + EXR
    write loop via :func:`open_ingest_source`.
    """
    from .frame_source import open_ingest_source

    ocio_cfg = _ensure_ocio(ocio_cfg, config_source, config_path)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    stem = (output_name or Path(video_path).stem).strip()
    stem = Path(stem).name
    if not stem:
        stem = Path(video_path).stem

    with open_ingest_source(
        video_path,
        scale=scale,
        deinterlace=deinterlace,
        log_fn=log,
    ) as src:
        if not output_name:
            # Sources may suggest a better default stem (e.g. frame-per-file RAW).
            hint = Path(str(getattr(src, "output_stem", "") or "")).name.strip()
            if hint:
                stem = hint
        info = src.info
        ow, oh = src.output_size
        base_aspect = apply_override(pixel_aspect_of(src), pixel_aspect)
        total = info.frame_count
        render_total = len(frame_set) if frame_set else total
        if log:
            res_info = (
                f"{info.width}x{info.height}"
                if scale >= 1.0
                else (f"{info.width}x{info.height} \u2192 {ow}x{oh}")
            )
            range_info = f", range trimmed to {render_total}" if frame_set else ""
            log(f"Input: {video_path}  ({res_info}, ~{total} frames{range_info})")
            src.log_header(log)
            nuke_pat = "#" * max(1, int(padding))
            log(f"Output sequence: {output_dir / f'{stem}.{nuke_pat}.exr'}")

        n_workers = workers if workers > 0 else _DEFAULT_WORKERS
        use_pool = n_workers > 1 and bool(config_source or config_path)

        if not use_pool:
            _v2e_serial_from_source(
                src,
                output_dir,
                ocio_cfg,
                src_space,
                dst_space,
                progress,
                cancel_check,
                log,
                compression,
                padding,
                start_frame,
                frame_set,
                exr_opts=exr_opts,
                output_name=stem,
                render_total=render_total,
                aspect=base_aspect,
            )
            return

        if log:
            log(f"OCIO: {src_space} \u2192 {dst_space}  ({n_workers} workers)")

        _v2e_parallel_from_source(
            src,
            output_dir,
            src_space,
            dst_space,
            progress,
            cancel_check,
            log,
            compression,
            n_workers,
            config_source,
            config_path,
            padding,
            start_frame,
            frame_set,
            exr_opts=exr_opts,
            output_name=stem,
            render_total=render_total,
            aspect=base_aspect,
        )


def _v2e_serial_from_source(
    src,
    output_dir: Path,
    ocio_cfg: OCIO.Config,
    src_space: str,
    dst_space: str,
    progress: ProgressCallback | None,
    cancel_check: Callable[[], bool] | None,
    log: LogCallback | None,
    compression: str,
    padding: int,
    start_frame: int,
    frame_set: set[int] | None,
    *,
    exr_opts: dict[str, str] | None = None,
    output_name: str = "",
    render_total: int = 0,
    aspect: object | None = None,
) -> None:
    cpu = make_cpu_processor(ocio_cfg, src_space, dst_space)
    if log:
        log(f"OCIO: {src_space} \u2192 {dst_space}  (in-process)")

    stem = output_name
    fmt = f"0{padding}d"
    written = 0
    base = aspect if isinstance(aspect, PixelAspect) else None
    logged = False
    for idx_1based, rgb, extra_attrs in src.iter_frames(frame_set, cancel_check=cancel_check):
        h, w = rgb.shape[:2]
        buf = np.ascontiguousarray(rgb, dtype=np.float32)
        apply_packed_rgb(cpu, buf)
        frame_num = start_frame + idx_1based - 1
        out_path = output_dir / f"{stem}.{frame_num:{fmt}}.exr"
        final_aspect = merge_for_write(base, extra_attrs)
        if log and not logged:
            log(describe(final_aspect))
            logged = True
        write_exr(
            str(out_path),
            buf,
            compression=compression,
            src_space=src_space,
            dst_space=dst_space,
            exr_opts=exr_opts,
            extra_attrs=extra_attrs or None,
            aspect=final_aspect,
        )
        written += 1
        if progress:
            progress(written, render_total or written)

    if written == 0:
        raise RuntimeError("No frames decoded from the input file.")
    if log:
        nuke_pat = "#" * padding
        log(f"Wrote {written} EXR frames \u2192 {output_dir / f'{stem}.{nuke_pat}.exr'}")


def _v2e_parallel_from_source(
    src,
    output_dir: Path,
    src_space: str,
    dst_space: str,
    progress: ProgressCallback | None,
    cancel_check: Callable[[], bool] | None,
    log: LogCallback | None,
    compression: str,
    n_workers: int,
    config_source: str,
    config_path: str,
    padding: int,
    start_frame: int,
    frame_set: set[int] | None,
    *,
    exr_opts: dict[str, str] | None = None,
    output_name: str = "",
    render_total: int = 0,
    aspect: object | None = None,
) -> None:
    """Parallel Video→EXR using a thread pool (no RGB frame pickling)."""
    stem = output_name
    fmt = f"0{padding}d"
    max_inflight = n_workers * 2
    finished = 0
    pending_bytes = 0
    base = aspect if isinstance(aspect, PixelAspect) else None
    logged = False

    # Threads share memory with the decoder — OCIO apply releases the GIL.
    with _thread_pool(n_workers) as pool:
        pending: dict = {}
        with closing(src.iter_frames(frame_set, cancel_check=cancel_check)) as frame_iter:
            all_submitted = False

            def _submit_batch() -> None:
                nonlocal all_submitted, pending_bytes, logged
                if all_submitted:
                    return
                while len(pending) < max_inflight and pending_bytes < _READY_BYTES_BUDGET:
                    try:
                        idx_1based, rgb, extra_attrs = next(frame_iter)
                    except StopIteration:
                        all_submitted = True
                        return
                    if cancel_check and cancel_check():
                        _cancel_pool(pool, pending)
                        raise ConversionCancelled()
                    frame_num = start_frame + idx_1based - 1
                    out_path = str(output_dir / f"{stem}.{frame_num:{fmt}}.exr")
                    final_aspect = merge_for_write(base, extra_attrs)
                    if log and not logged:
                        log(describe(final_aspect))
                        logged = True
                    nbytes = _array_nbytes(rgb)
                    fut = pool.submit(
                        process_frame_v2e,
                        idx_1based,
                        rgb,
                        out_path,
                        compression,
                        config_source,
                        config_path,
                        src_space,
                        dst_space,
                        exr_opts,
                        extra_attrs or None,
                        final_aspect,
                    )
                    pending[fut] = nbytes
                    pending_bytes += nbytes

            try:
                _submit_batch()
                while pending:
                    if cancel_check and cancel_check():
                        _cancel_pool(pool, pending)
                        raise ConversionCancelled()
                    done_set, _ = wait(pending, return_when=FIRST_COMPLETED)
                    for done in done_set:
                        done.result()
                        pending_bytes -= int(pending.pop(done) or 0)
                        finished += 1
                        if progress:
                            progress(finished, render_total or finished)
                    _submit_batch()
            finally:
                if pending:
                    _cancel_pool(pool, pending)

    if finished == 0:
        raise RuntimeError("No frames decoded from the input file.")
    if log:
        nuke_pat = "#" * padding
        log(f"Wrote {finished} EXR frames \u2192 {output_dir / f'{stem}.{nuke_pat}.exr'}")


# ---- exr -> video ----------------------------------------------------------


def _open_frame_watermark(text: str, strength: float, log: LogCallback | None) -> Any:
    """Build the TrustMark encoder for *text*, or ``None`` when it is empty."""
    if not (text or "").strip():
        return None
    from .trustmark.embed import FrameWatermark

    wm = FrameWatermark(text, strength, log=log)
    if log:
        log(f"Invisible watermark: {wm.text!r} at strength {wm.strength:.2f}")
    return wm


def run_exr_to_video(
    input_spec: str,
    output_video: Path,
    ocio_cfg: OCIO.Config | None,
    src_space: str,
    dst_space: str,
    fps: FpsValue,
    progress: ProgressCallback | None = None,
    cancel_check: Callable[[], bool] | None = None,
    log: LogCallback | None = None,
    video_codec: str = "libx264",
    pix_fmt_out: str = "yuv420p",
    workers: int = 0,
    config_source: str = "",
    config_path: str = "",
    scale: float = 1.0,
    codec_key: str = "h264",
    frame_set: set[int] | None = None,
    slate_frame: np.ndarray | None = None,
    burnin_overlay: np.ndarray | None = None,
    slate_overlay: np.ndarray | None = None,
    overlay_provider: Callable[[int | None], np.ndarray | None] | None = None,
    codec_opts: dict[str, str] | None = None,
    watermark_text: str = "",
    watermark_strength: float = 1.0,
    encoder: str = ENCODER_AUTO,
    pixel_aspect: float | None = None,
) -> None:
    """Encode an image sequence (EXR/PNG/JPG/… with optional slate / overlays) to video.

    The encode pipeline runs in a scene-linear *working space*:

    1. image src → working (per-worker)
    2. composite *burnin_overlay* (linearised into working space) on every frame
    3. working → display
    4. quantise to uint16 → video stream

    The slate uses the same pipeline but runs in the main process so the
    parallel worker pool stays full of shot frames.

    Parameters
    ----------
    slate_frame
        Raw float32 RGBA slate **in the overlay-authoring space**
        (sRGB).  ``run_exr_to_video`` will OCIO-transform it; do **not**
        pre-transform it.
    burnin_overlay
        Combined burn-in + watermark RGBA overlay (uint8) in sRGB.
        Composited onto every shot frame in working space.
    slate_overlay
        Watermark RGBA overlay (uint8) in sRGB.  Composited onto the
        slate frame only.
    overlay_provider
        Optional callback ``fn(frame_num) -> uint8 RGBA | None`` returning a
        freshly rendered burn-in + watermark overlay (sRGB authoring space) for
        a given frame number.  Used only when a field contains a per-frame
        token such as ``<frame>``; it forces the in-process path and
        re-renders + re-linearises the overlay for every frame.  When ``None``
        the static *burnin_overlay* is reused for all frames (the fast path).
    codec_opts
        Optional libav codec options (e.g. ``{"crf": "18", "preset": "medium"}``).
    watermark_text
        Invisible TrustMark payload (1–8 printable ASCII). Empty means off.
        Every encoded frame, slate included, is marked at output size after
        the display transform.
    encoder
        ``"auto"`` uses NVENC / QSV / AMF / VideoToolbox for 8- and 10-bit
        H.264 / HEVC when the machine can open it, falling back to software if
        the hardware encoder fails; ``"software"`` always uses libav's encoder.
    """
    ocio_cfg = _ensure_ocio(ocio_cfg, config_source, config_path)
    paths, basename = find_exr_sequence(input_spec)

    if frame_set:
        paths = [p for p in paths if _frame_num_from_path(p) in frame_set]

    total = len(paths)
    if total == 0:
        raise RuntimeError("No image frames to encode.")

    w, h = image_header_size(paths[0])
    if w <= 0 or h <= 0:
        first = read_image(paths[0])
        h, w = first.shape[:2]
    ow, oh = _scaled_dims(w, h, scale)
    try:
        detected = aspect_from_still(paths[0])
    except Exception:
        detected = SQUARE
    sequence_aspect = apply_override(detected, pixel_aspect)
    sample_aspect = tagged_sample_aspect(sequence_aspect, w, h, ow, oh)
    if log:
        res_info = f"{w}x{h}" if scale >= 1.0 else f"{w}x{h} \u2192 {ow}x{oh}"
        log(f"Sequence: {basename} ({total} frames, {res_info})")
        log(describe(sequence_aspect))

    # Resolve compositing colorspace and pre-linearise overlays --------------
    # User frames: ocio_cfg src → working → dst (user config only).
    # App paint (slate/burn-in/watermark): always linearised on the app-anchor
    # OCIO config (guaranteed texture_paint + aces_interchange), then bridged
    # into *working_space* via interchange when the user config supports it.
    working_space = get_compositing_space(ocio_cfg)
    overlay_auth = get_internal_overlay_authoring_space()
    if log:
        log(f"Compositing space: {working_space}  (overlay auth on app anchor: {overlay_auth})")
        if not get_interchange_space(ocio_cfg):
            log(
                "User OCIO config has no aces_interchange; overlay bridge is "
                "best-effort (prefer an ACES CG/Studio config for exact joins)."
            )

    burnin_working: np.ndarray | None = None
    if burnin_overlay is not None:
        burnin_working = linearize_overlay(ocio_cfg, burnin_overlay, working_space=working_space)
    slate_overlay_working: np.ndarray | None = None
    if slate_overlay is not None:
        slate_overlay_working = linearize_overlay(
            ocio_cfg, slate_overlay, working_space=working_space
        )

    watermark = _open_frame_watermark(watermark_text, watermark_strength, log)
    frames = _DisplayFrames(
        paths=paths,
        ocio_cfg=ocio_cfg,
        src_space=src_space,
        working_space=working_space,
        dst_space=dst_space,
        config_source=config_source,
        config_path=config_path,
        workers=workers if workers > 0 else _DEFAULT_WORKERS,
        source_size=(w, h),
        burnin_working=burnin_working,
        overlay_provider=overlay_provider,
        overlay_auth_space=overlay_auth,
    )
    slate_display: np.ndarray | None = None
    if slate_frame is not None:
        slate_display = _bake_slate_to_display(
            slate_frame,
            ocio_cfg,
            overlay_auth,
            working_space,
            dst_space,
            slate_overlay_working,
        )

    if codec_key in OXIDEAV_PRORES_KEYS:
        if log and abs(sample_aspect - 1.0) > 0.005:
            log(
                "12-bit oxideav ProRes does not write a pixel-aspect tag. "
                "Use a PyAV ProRes preset when the tag has to travel with the file."
            )
        _e2v_oxideav(
            frames,
            output_video,
            fps=fps,
            codec_key=codec_key,
            out_size=(ow, oh),
            slate_display=slate_display,
            watermark=watermark,
            progress=progress,
            cancel_check=cancel_check,
            log=log,
        )
        return
    _e2v_libav(
        frames,
        output_video,
        fps=fps,
        video_codec=video_codec,
        pix_fmt_out=pix_fmt_out,
        codec_key=codec_key,
        codec_opts=codec_opts,
        encoder_mode=encoder,
        out_size=(ow, oh),
        slate_display=slate_display,
        watermark=watermark,
        progress=progress,
        cancel_check=cancel_check,
        log=log,
        sample_aspect=sample_aspect,
    )
