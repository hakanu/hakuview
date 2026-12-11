"""Lightweight Qt6 hardware-accelerated video player widget for HakuView."""

from __future__ import annotations

from pathlib import Path
import re
import shutil
import subprocess
from typing import Dict, List, Optional, Tuple

from PySide6.QtCore import QObject, QPointF, QRect, QRectF, QSize, QSizeF, QThread, QThreadPool, QTimer, Qt, QUrl, Signal
from PySide6.QtGui import QColor, QImage, QMouseEvent, QPainter, QPen, QPixmap, QWheelEvent
from PySide6.QtMultimedia import QAudioOutput, QMediaMetaData, QMediaPlayer, QVideoFrame, QVideoSink
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (
    QColorDialog,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QStackedWidget,
    QStyle,
    QStyleOptionSlider,
    QToolTip,
    QVBoxLayout,
    QWidget,
)


from .image_ops import _next_variant_path, apply_color_lut, color_lut, color_lut_params
from .proc import no_window
from .subtitles import (
    Chapter,
    SubtitleCue,
    active_cue_text,
    find_sidecar_subtitles,
    parse_subtitle_file,
    probe_video_chapters,
)


PLAYBACK_SPEEDS = (0.25, 0.5, 0.75, 1.0, 1.25, 1.5, 2.0, 3.0)

# WhatsApp Web media limit is 16 MB for standard video clips; targeting <= 15 MiB with a capped
# H.264 bitrate ensures fast uploads and universal playback across desktop and mobile clients.
WHATSAPP_MAX_MB = 15.0
WHATSAPP_DEFAULT_MAXRATE_KBPS = 1800
WHATSAPP_MIN_VIDEO_KBPS = 250
WHATSAPP_AUDIO_KBPS = 128

VIDEO_SIZE_PRESETS: tuple[tuple[str, str, int, int], ...] = (
    ("16:9_1080p", "16:9 Landscape — 1920 × 1080 (Full HD)", 1920, 1080),
    ("16:9_720p", "16:9 Landscape — 1280 × 720 (HD)", 1280, 720),
    ("9:16_1080p", "9:16 Vertical — 1080 × 1920 (Reels / Shorts / TikTok)", 1080, 1920),
    ("1:1_1080", "1:1 Square — 1080 × 1080 (Instagram / Feed)", 1080, 1080),
    ("4:5_1080", "4:5 Portrait — 1080 × 1350 (Social Post)", 1080, 1350),
    ("4:3_1080", "4:3 Classic — 1440 × 1080", 1440, 1080),
    ("21:9_1080", "21:9 Ultrawide — 2560 × 1080", 2560, 1080),
    ("custom", "Custom Resolution (W × H)", 0, 0),
)

VIDEO_BG_STYLES: tuple[tuple[str, str], ...] = (
    ("dominant_blur", "✨ Dominant Color + Blurred Video (CapCut Style)"),
    ("ambient_glow", "🌈 Living Dominant Glow (Dynamic 4-Corner Gradient)"),
    ("video_blur", "🌫 Pure Blurred Video Backdrop"),
    ("dominant_solid", "🎨 Dominant Color Solid Fill"),
    ("crop", "🔍 Zoom & Center-Crop to Fill (No Bars)"),
)


def _format_ms(ms: int) -> str:
    total_sec = max(0, ms // 1000)
    m, s = divmod(total_sec, 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h:d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def _format_ffmpeg_timestamp(ms: int) -> str:
    total_sec = max(0, ms) // 1000
    millis = max(0, ms) % 1000
    h = total_sec // 3600
    m = (total_sec % 3600) // 60
    s = total_sec % 60
    return f"{h:02d}:{m:02d}:{s:02d}.{millis:03d}"


def detect_video_codec(path: Path) -> Optional[str]:
    """Rapidly probe video stream codec name (e.g. 'av1', 'vp9', 'h264') using ffprobe."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None
    try:
        res = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=codec_name",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=1.5,
            check=False,
            **no_window(),
        )
        return res.stdout.strip().lower() or None
    except Exception:
        return None


def probe_video_duration_sec(path: Path) -> Optional[float]:
    """Probe container duration in seconds via ffprobe."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None
    try:
        res = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
            **no_window(),
        )
        val = float(res.stdout.strip())
        return val if val > 0 else None
    except Exception:
        return None


def whatsapp_target_bitrate_kbps(src_path: Path, duration_sec: Optional[float] = None) -> tuple[int, int]:
    """Compute (video_maxrate_kbps, audio_kbps) to lower bitrate and fit under WhatsApp Web's limit."""
    if duration_sec is None or duration_sec <= 0:
        duration_sec = probe_video_duration_sec(src_path)

    audio_kbps = 96 if (duration_sec and duration_sec > 180) else WHATSAPP_AUDIO_KBPS
    target_v_kbps = WHATSAPP_DEFAULT_MAXRATE_KBPS

    if duration_sec and duration_sec > 0:
        # 1. Cap total bitrate so the entire output stays safely under WHATSAPP_MAX_MB (15 MiB)
        total_budget_kbps = int((WHATSAPP_MAX_MB * 1024 * 8) / duration_sec)
        size_cap_v_kbps = max(WHATSAPP_MIN_VIDEO_KBPS, total_budget_kbps - audio_kbps)
        target_v_kbps = min(target_v_kbps, size_cap_v_kbps)

        # 2. Also lower the bitrate relative to the source file (~65% of source total bitrate)
        try:
            src_bytes = src_path.stat().st_size
            if src_bytes > 0:
                src_total_kbps = (src_bytes * 8.0) / (1000.0 * duration_sec)
                reduced_v_kbps = int(src_total_kbps * 0.65) - audio_kbps
                target_v_kbps = min(target_v_kbps, max(WHATSAPP_MIN_VIDEO_KBPS, reduced_v_kbps))
        except OSError:
            pass

    return max(WHATSAPP_MIN_VIDEO_KBPS, target_v_kbps), audio_kbps


class _CodecProbeSignals(QObject):
    """Carries an async ffprobe result (path, codec name) back to the UI thread."""

    detected = Signal(str, str)


_FFMPEG_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_FFMPEG_TIME_RE = re.compile(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)")


class _FfmpegJob(QObject):
    """Runs one or more ffmpeg attempts in a worker thread; cancel() kills the running process.

    Each attempt is (command, min_output_bytes); the first that exits 0 and produces a large
    enough file wins. `done` is always emitted last so the owning QThread can quit, even when
    the job was cancelled (cancellation emits neither `finished` nor `failed`).
    """

    progress = Signal(int)
    finished = Signal(Path)
    failed = Signal(str)
    done = Signal()

    label = "FFmpeg job"

    def __init__(self, src_path: Path, dest_path: Path, expected_duration_sec: Optional[float] = None) -> None:
        super().__init__()
        self.src_path = src_path
        self.dest_path = dest_path
        self.expected_duration_sec = expected_duration_sec
        self._proc: Optional[subprocess.Popen] = None
        self._cancelled = False

    def _attempts(self, ffmpeg: str) -> list[tuple[list[str], int]]:
        raise NotImplementedError

    def cancel(self) -> None:
        self._cancelled = True
        proc = self._proc
        if proc is not None and proc.poll() is None:
            proc.kill()

    def run(self) -> None:
        try:
            self._run()
        finally:
            self.done.emit()

    def _run(self) -> None:
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            self.failed.emit("ffmpeg is not installed on this system.")
            return
        err_msg = ""
        self.progress.emit(0)
        try:
            for cmd, min_bytes in self._attempts(ffmpeg):
                if self._cancelled:
                    break
                self._proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, **no_window())
                tail = ""
                total_sec = float(self.expected_duration_sec) if (self.expected_duration_sec and self.expected_duration_sec > 0) else 0.0
                last_pct = 0
                if self._proc.stderr is not None:
                    while True:
                        chunk = (
                            self._proc.stderr.read1(512)
                            if hasattr(self._proc.stderr, "read1")
                            else self._proc.stderr.read(512)
                        )
                        if not chunk:
                            break
                        text = chunk.decode("utf-8", errors="replace")
                        tail = (tail + text)[-1200:]
                        if total_sec <= 0:
                            dm = _FFMPEG_DURATION_RE.search(tail)
                            if dm:
                                total_sec = int(dm.group(1)) * 3600 + int(dm.group(2)) * 60 + float(dm.group(3))
                        if total_sec > 0:
                            for tm in _FFMPEG_TIME_RE.finditer(text):
                                cur_sec = int(tm.group(1)) * 3600 + int(tm.group(2)) * 60 + float(tm.group(3))
                                pct = max(1, min(99, int(round((cur_sec / total_sec) * 100.0))))
                                if pct != last_pct:
                                    last_pct = pct
                                    self.progress.emit(pct)
                self._proc.wait()
                if (
                    self._proc.returncode == 0
                    and self.dest_path.exists()
                    and self.dest_path.stat().st_size > min_bytes
                ):
                    self.progress.emit(100)
                    self.finished.emit(self.dest_path)
                    return
                err_msg = tail[-300:]
        except Exception as exc:
            err_msg = str(exc)
        if self._cancelled:
            self.dest_path.unlink(missing_ok=True)
            return
        self.failed.emit(f"{self.label} failed:\n{err_msg}")


class _TranscodeWorker(_FfmpegJob):
    """Re-encodes a video to H.264 MP4 (for streams the GPU/Qt backend can't decode)."""

    label = "Transcoding"

    def _attempts(self, ffmpeg: str) -> list[tuple[list[str], int]]:
        cmd = [
            ffmpeg, "-y", "-i", str(self.src_path),
            "-c:v", "libx264", "-preset", "fast", "-crf", "22",
            "-c:a", "copy",
            str(self.dest_path),
        ]
        return [(cmd, 0)]


class _TrimWorker(_FfmpegJob):
    """Cuts [start_ms, end_ms] out of a video: stream copy first, re-encode as fallback.

    Stream copy is instant and lossless but can only cut on keyframes, so the clip may start
    slightly before the In-point.
    """

    label = "Trimming"

    def __init__(self, src_path: Path, dest_path: Path, start_ms: int, end_ms: int) -> None:
        clip_sec = max(0.0, (end_ms - start_ms) / 1000.0) if end_ms > start_ms else None
        super().__init__(src_path, dest_path, expected_duration_sec=clip_sec)
        self.start_ms = start_ms
        self.end_ms = end_ms

    def _attempts(self, ffmpeg: str) -> list[tuple[list[str], int]]:
        cut = [
            ffmpeg, "-y",
            "-ss", _format_ffmpeg_timestamp(self.start_ms),
            "-to", _format_ffmpeg_timestamp(self.end_ms),
            "-i", str(self.src_path),
        ]
        stream_copy = cut + ["-c", "copy", "-avoid_negative_ts", "make_zero", str(self.dest_path)]
        reencode = cut + [
            "-c:v", "libx264", "-crf", "18", "-preset", "ultrafast",
            "-c:a", "copy",
            str(self.dest_path),
        ]
        # A near-empty stream-copy output means the container rejected the cut.
        return [(stream_copy, 1000), (reencode, 0)]


class _ColorExportWorker(_FfmpegJob):
    """Re-encodes a video with the same brightness/contrast LUT the live preview uses."""

    label = "Color export"

    def __init__(self, src_path: Path, dest_path: Path, brightness: int, contrast: int) -> None:
        super().__init__(src_path, dest_path)
        self.brightness = brightness
        self.contrast = contrast

    def lut_expression(self) -> str:
        """ffmpeg lutrgb expression equal to image_ops.color_lut() for these settings."""
        factor, offset = color_lut_params(self.brightness, self.contrast)
        # Quoted so the commas inside clip() aren't read as filter-graph separators.
        return f"'clip(round({factor:.6f}*(val-128+{offset:.4f})+128),0,255)'"

    def _attempts(self, ffmpeg: str) -> list[tuple[list[str], int]]:
        expr = self.lut_expression()
        encode = [
            ffmpeg, "-y", "-i", str(self.src_path),
            "-vf", f"lutrgb=r={expr}:g={expr}:b={expr},format=yuv420p",
            "-c:v", "libx264", "-crf", "18", "-preset", "medium",
            "-movflags", "+faststart",
        ]
        # Copying the audio is lossless, but MP4 rejects some codecs (e.g. Vorbis); then use AAC.
        return [
            (encode + ["-c:a", "copy", str(self.dest_path)], 0),
            (encode + ["-c:a", "aac", "-b:a", "192k", str(self.dest_path)], 0),
        ]


class _WhatsAppWorker(_FfmpegJob):
    """Re-encodes a video into a WhatsApp Web friendly H.264 + AAC MP4 with lowered bitrate."""

    label = "WhatsApp export"

    def __init__(self, src_path: Path, dest_path: Path, duration_sec: Optional[float] = None) -> None:
        super().__init__(src_path, dest_path, expected_duration_sec=duration_sec)
        self.duration_sec = duration_sec

    def _attempts(self, ffmpeg: str) -> list[tuple[list[str], int]]:
        v_kbps, a_kbps = whatsapp_target_bitrate_kbps(self.src_path, self.duration_sec)
        buf_kbps = v_kbps * 2
        vf = (
            "scale='if(gt(iw,ih),min(1280,iw),-2)':'if(gt(iw,ih),-2,min(1280,ih))',"
            "scale=trunc(iw/2)*2:trunc(ih/2)*2,"
            "format=yuv420p"
        )
        cmd = [
            ffmpeg, "-y", "-i", str(self.src_path),
            "-vf", vf,
            "-c:v", "libx264", "-profile:v", "main", "-preset", "fast",
            "-crf", "26",
            "-maxrate", f"{v_kbps}k",
            "-bufsize", f"{buf_kbps}k",
            "-c:a", "aac", "-b:a", f"{a_kbps}k", "-ac", "2",
            "-movflags", "+faststart",
            str(self.dest_path),
        ]
        return [(cmd, 0)]


class _GifExportWorker(_FfmpegJob):
    """Exports a video (or marked [In, Out] trim range) as a high-quality palette-optimized animated GIF."""

    label = "GIF export"

    def __init__(
        self,
        src_path: Path,
        dest_path: Path,
        start_ms: int = 0,
        end_ms: Optional[int] = None,
        fps: int = 15,
        max_width: int = 540,
    ) -> None:
        clip_dur: Optional[float] = None
        if end_ms is not None and end_ms > start_ms:
            clip_dur = (end_ms - start_ms) / 1000.0
        super().__init__(src_path, dest_path, expected_duration_sec=clip_dur)
        self.start_ms = max(0, int(start_ms))
        self.end_ms = int(end_ms) if end_ms is not None else None
        self.fps = max(5, min(30, int(fps)))
        self.max_width = max(160, min(1280, int(max_width)))

    def filter_expression(self) -> str:
        return (
            f"fps={self.fps},scale='min({self.max_width},iw)':-1:flags=lanczos,"
            "split[s0][s1];[s0]palettegen=max_colors=192:stats_mode=diff[p];"
            "[s1][p]paletteuse=dither=bayer:bayer_scale=5:diff_mode=rectangle"
        )

    def _attempts(self, ffmpeg: str) -> list[tuple[list[str], int]]:
        seek_args: list[str] = []
        if self.start_ms > 0:
            seek_args += ["-ss", f"{self.start_ms / 1000.0:.3f}"]
        dur_args: list[str] = []
        if self.end_ms is not None and self.end_ms > self.start_ms:
            dur_args += ["-t", f"{(self.end_ms - self.start_ms) / 1000.0:.3f}"]
        else:
            # Cap untrimmed GIF exports at 15 seconds so long videos stay snappy
            dur_args += ["-t", "15.0"]

        palette_cmd = [
            ffmpeg, "-y", *seek_args, "-i", str(self.src_path), *dur_args,
            "-vf", self.filter_expression(),
            "-loop", "0",
            str(self.dest_path),
        ]
        fallback_cmd = [
            ffmpeg, "-y", *seek_args, "-i", str(self.src_path), *dur_args,
            "-vf", f"fps={self.fps},scale='min({self.max_width},iw)':-1:flags=lanczos",
            "-loop", "0",
            str(self.dest_path),
        ]
        return [(palette_cmd, 0), (fallback_cmd, 0)]


def extract_dominant_color(image: Optional[QImage]) -> QColor:
    """Extract a rich dominant color from a video frame, weighting saturated non-border pixels."""
    default = QColor("#1e293b")
    if image is None or image.isNull():
        return default
    sample = image.scaled(40, 40, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
    sample = sample.convertToFormat(QImage.Format.Format_RGB888)
    buckets: dict[tuple[int, int, int], list[float]] = {}
    for y in range(sample.height()):
        for x in range(sample.width()):
            c = sample.pixelColor(x, y)
            r, g, b = c.red(), c.green(), c.blue()
            luma = 0.299 * r + 0.587 * g + 0.114 * b
            if luma < 16 or luma > 242:
                continue  # skip letterbox black bars and blown highlights
            sat = c.hsvSaturationF()
            weight = 0.35 + 1.65 * max(0.0, sat)
            key = (r // 32, g // 32, b // 32)
            acc = buckets.get(key)
            if acc is None:
                buckets[key] = [weight, r * weight, g * weight, b * weight]
            else:
                acc[0] += weight
                acc[1] += r * weight
                acc[2] += g * weight
                acc[3] += b * weight
    if not buckets:
        return default
    best = max(buckets.values(), key=lambda item: item[0])
    w_sum = max(1e-6, best[0])
    out = QColor(round(best[1] / w_sum), round(best[2] / w_sum), round(best[3] / w_sum))
    # Keep lightness in a pleasing deep studio range so the foreground video always pops
    h, s, l, a = out.getHslF()
    clamped_l = max(0.16, min(0.45, l))
    boosted_s = min(1.0, s * 1.15) if s > 0.08 else s
    return QColor.fromHslF(max(0.0, h), boosted_s, clamped_l, a)


def build_resize_vf(
    width: int,
    height: int,
    bg_style: str = "dominant_blur",
    dominant_hex: str = "#1e293b",
    blur_sigma: int = 32,
    fg_scale_pct: int = 100,
) -> str:
    """Build an FFmpeg -vf filtergraph that reframes/resizes a video with a CapCut-style backdrop."""
    W = max(64, int(width) - (int(width) % 2))
    H = max(64, int(height) - (int(height) % 2))
    hex_rgb = dominant_hex.lstrip("#")
    if len(hex_rgb) != 6:
        hex_rgb = "1e293b"
    sigma = max(2, min(80, int(blur_sigma)))
    pct = max(60, min(100, int(fg_scale_pct)))
    fg_w = max(32, int(round(W * pct / 100.0)) // 2 * 2)
    fg_h = max(32, int(round(H * pct / 100.0)) // 2 * 2)

    if bg_style == "crop":
        return f"scale={W}:{H}:force_original_aspect_ratio=increase:flags=lanczos,crop={W}:{H},format=yuv420p"

    if bg_style == "dominant_solid":
        return (
            f"scale={fg_w}:{fg_h}:force_original_aspect_ratio=decrease:flags=lanczos,"
            f"pad={W}:{H}:(ow-iw)/2:(oh-ih)/2:color=0x{hex_rgb},format=yuv420p"
        )

    fg_chain = (
        f"[fg]scale={fg_w}:{fg_h}:force_original_aspect_ratio=decrease:flags=lanczos,"
        f"scale=trunc(iw/2)*2:trunc(ih/2)*2[fg_out]"
    )

    if bg_style == "ambient_glow":
        bg_chain = (
            f"[bg]scale=4:4:flags=area,"
            f"scale={W}:{H}:flags=bicubic,"
            f"gblur=sigma={sigma}:steps=3,"
            f"drawbox=x=0:y=0:w=iw:h=ih:color=0x{hex_rgb}@0.28:t=fill,"
            f"eq=brightness=-0.06:saturation=1.3[bg_out]"
        )
    elif bg_style == "video_blur":
        bg_chain = (
            f"[bg]scale={W}:{H}:force_original_aspect_ratio=increase,"
            f"crop={W}:{H},"
            f"gblur=sigma={sigma}:steps=3,"
            f"eq=brightness=-0.10:saturation=1.15[bg_out]"
        )
    else:  # "dominant_blur" (default CapCut style)
        bg_chain = (
            f"[bg]scale={W}:{H}:force_original_aspect_ratio=increase,"
            f"crop={W}:{H},"
            f"gblur=sigma={sigma}:steps=3,"
            f"drawbox=x=0:y=0:w=iw:h=ih:color=0x{hex_rgb}@0.38:t=fill,"
            f"eq=brightness=-0.08:saturation=1.2[bg_out]"
        )

    return f"split=2[bg][fg];{bg_chain};{fg_chain};[bg_out][fg_out]overlay=(W-w)/2:(H-h)/2,format=yuv420p"


def render_resize_preview(
    frame: Optional[QImage],
    width: int,
    height: int,
    bg_style: str = "dominant_blur",
    dominant_color: Optional[QColor] = None,
    blur_sigma: int = 32,
    fg_scale_pct: int = 100,
    max_preview_side: int = 440,
) -> QImage:
    """Render a fast live preview QImage matching build_resize_vf() for VideoResizeDialog."""
    W = max(64, int(width))
    H = max(64, int(height))
    scale_factor = min(max_preview_side / max(W, H), 1.0)
    pw = max(48, round(W * scale_factor))
    ph = max(48, round(H * scale_factor))

    dom = dominant_color if (dominant_color is not None and dominant_color.isValid()) else extract_dominant_color(frame)
    canvas = QImage(pw, ph, QImage.Format.Format_ARGB32_Premultiplied)
    canvas.fill(dom)

    if frame is None or frame.isNull():
        return canvas

    painter = QPainter(canvas)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)

    if bg_style == "crop":
        covered = frame.scaled(pw, ph, Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation)
        cx = max(0, (covered.width() - pw) // 2)
        cy = max(0, (covered.height() - ph) // 2)
        painter.drawImage(0, 0, covered, cx, cy, pw, ph)
        painter.end()
        return canvas

    if bg_style in ("dominant_blur", "video_blur", "ambient_glow"):
        # Downscale-then-upscale approximates Gaussian blur at zero CPU cost for live slider dragging
        if bg_style == "ambient_glow":
            tiny_w, tiny_h = 4, 4
        else:
            div = max(4, int(blur_sigma * 0.7))
            tiny_w = max(4, pw // div)
            tiny_h = max(4, ph // div)
        covered = frame.scaled(pw, ph, Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation)
        cx = max(0, (covered.width() - pw) // 2)
        cy = max(0, (covered.height() - ph) // 2)
        cropped_bg = covered.copy(cx, cy, pw, ph)
        blurred = cropped_bg.scaled(tiny_w, tiny_h, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation).scaled(
            pw, ph, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation
        )
        painter.drawImage(0, 0, blurred)
        if bg_style in ("dominant_blur", "ambient_glow"):
            tint = QColor(dom)
            tint.setAlpha(105 if bg_style == "dominant_blur" else 80)
            painter.fillRect(0, 0, pw, ph, tint)
        painter.fillRect(0, 0, pw, ph, QColor(0, 0, 0, 32))

    # Draw foreground video frame centered at fg_scale_pct
    pct = max(60, min(100, int(fg_scale_pct))) / 100.0
    fg_box = QSize(max(16, round(pw * pct)), max(16, round(ph * pct)))
    fg_img = frame.scaled(fg_box, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
    fx = (pw - fg_img.width()) // 2
    fy = (ph - fg_img.height()) // 2

    # Subtle drop shadow when background is visible around the foreground frame
    if fg_img.width() < pw or fg_img.height() < ph:
        painter.fillRect(fx - 2, fy - 2, fg_img.width() + 4, fg_img.height() + 4, QColor(0, 0, 0, 85))
    painter.drawImage(fx, fy, fg_img)
    painter.end()
    return canvas


class _ResizeWorker(_FfmpegJob):
    """Reframes/resizes a video to (width, height) with a blurred/dominant-color backdrop."""

    label = "Video resize"

    def __init__(
        self,
        src_path: Path,
        dest_path: Path,
        width: int,
        height: int,
        bg_style: str = "dominant_blur",
        dominant_hex: str = "#1e293b",
        blur_sigma: int = 32,
        fg_scale_pct: int = 100,
    ) -> None:
        super().__init__(src_path, dest_path)
        self.width = max(64, int(width) - (int(width) % 2))
        self.height = max(64, int(height) - (int(height) % 2))
        self.bg_style = bg_style
        self.dominant_hex = dominant_hex
        self.blur_sigma = blur_sigma
        self.fg_scale_pct = fg_scale_pct

    def vf_expression(self) -> str:
        return build_resize_vf(
            self.width,
            self.height,
            self.bg_style,
            self.dominant_hex,
            self.blur_sigma,
            self.fg_scale_pct,
        )

    def _attempts(self, ffmpeg: str) -> list[tuple[list[str], int]]:
        vf = self.vf_expression()
        encode = [
            ffmpeg, "-y", "-i", str(self.src_path),
            "-vf", vf,
            "-c:v", "libx264", "-crf", "20", "-preset", "fast",
            "-movflags", "+faststart",
        ]
        return [
            (encode + ["-c:a", "copy", str(self.dest_path)], 0),
            (encode + ["-c:a", "aac", "-b:a", "192k", str(self.dest_path)], 0),
        ]


VIDEO_TRANSFORMS: dict[str, tuple[str, str, str]] = {
    "rot_right": ("transpose=1,scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p", "rot90", "Rotate 90° right"),
    "rot_left": ("transpose=2,scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p", "rot270", "Rotate 90° left"),
    "flip_h": ("hflip,scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p", "fliph", "Flip horizontal"),
    "flip_v": ("vflip,scale=trunc(iw/2)*2:trunc(ih/2)*2,format=yuv420p", "flipv", "Flip vertical"),
}


class _TransformVideoWorker(_FfmpegJob):
    """Rotates (90° left/right) or flips (horizontal/vertical) a video via FFmpeg."""

    def __init__(self, src_path: Path, dest_path: Path, transform: str) -> None:
        super().__init__(src_path, dest_path)
        vf, _tag, label = VIDEO_TRANSFORMS[transform]
        self.transform = transform
        self.vf = vf
        self.label = label

    def _attempts(self, ffmpeg: str) -> list[tuple[list[str], int]]:
        encode = [
            ffmpeg, "-y", "-i", str(self.src_path),
            "-vf", self.vf,
            "-c:v", "libx264", "-crf", "18", "-preset", "fast",
            "-movflags", "+faststart",
        ]
        return [
            (encode + ["-c:a", "copy", str(self.dest_path)], 0),
            (encode + ["-c:a", "aac", "-b:a", "192k", str(self.dest_path)], 0),
        ]


class _StripAudioWorker(_FfmpegJob):
    """Losslessly strips the audio track from a video (-c:v copy -an), with re-encode fallback."""

    label = "Strip audio"

    def _attempts(self, ffmpeg: str) -> list[tuple[list[str], int]]:
        copy_cmd = [
            ffmpeg, "-y", "-i", str(self.src_path),
            "-c:v", "copy", "-an",
            "-movflags", "+faststart",
            str(self.dest_path),
        ]
        reencode_cmd = [
            ffmpeg, "-y", "-i", str(self.src_path),
            "-c:v", "libx264", "-crf", "18", "-preset", "fast", "-an",
            "-movflags", "+faststart",
            str(self.dest_path),
        ]
        return [(copy_cmd, 500), (reencode_cmd, 0)]


def _probe_video_dimensions(path: Path) -> Optional[tuple[int, int]]:
    """Return `(width, height)` of the primary video stream using ffprobe, or None."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return None
    try:
        res = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height",
                "-of",
                "csv=s=x:p=0",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=2.5,
            **no_window(),
        )
        if res.returncode == 0 and res.stdout.strip():
            line = res.stdout.strip().splitlines()[0]
            w_str, h_str = line.split("x", 1)
            w, h = int(w_str), int(h_str)
            if w > 0 and h > 0:
                return w, h
    except Exception:
        pass
    return None


class _CaptionVideoWorker(_FfmpegJob):
    """Burns a QPainter-rendered transparent PNG caption overlay onto a video via FFmpeg."""

    label = "Video caption"

    def __init__(
        self,
        src_path: Path,
        dest_path: Path,
        spec,
        *,
        fallback_size: tuple[int, int] = (1280, 720),
        trim_range_ms: Optional[tuple[int, int]] = None,
    ) -> None:
        super().__init__(src_path, dest_path)
        self.spec = spec
        self.fallback_size = fallback_size
        self.trim_range_ms = trim_range_ms
        self._overlay_path = dest_path.with_name(f".{dest_path.stem}_caption_ovl.png")

    def run(self) -> None:
        try:
            super().run()
        finally:
            self._overlay_path.unlink(missing_ok=True)

    def _attempts(self, ffmpeg: str) -> list[tuple[list[str], int]]:
        from .caption_dialog import render_caption_overlay

        w, h = _probe_video_dimensions(self.src_path) or self.fallback_size
        w = max(64, int(w) - (int(w) % 2))
        h = max(64, int(h) - (int(h) % 2))
        ovl = render_caption_overlay(w, h, self.spec)
        ovl.save(str(self._overlay_path), "PNG")

        enable_expr = ""
        if self.trim_range_ms is not None:
            in_ms, out_ms = self.trim_range_ms
            if out_ms > in_ms:
                enable_expr = f":enable='between(t,{in_ms / 1000.0:.3f},{out_ms / 1000.0:.3f})'"

        fc = f"[0:v]scale={w}:{h}[base];[base][1:v]overlay=0:0{enable_expr},format=yuv420p[v]"
        encode = [
            ffmpeg,
            "-y",
            "-i",
            str(self.src_path),
            "-i",
            str(self._overlay_path),
            "-filter_complex",
            fc,
            "-map",
            "[v]",
            "-map",
            "0:a?",
            "-c:v",
            "libx264",
            "-crf",
            "18",
            "-preset",
            "fast",
            "-movflags",
            "+faststart",
        ]
        return [
            (encode + ["-c:a", "copy", str(self.dest_path)], 0),
            (encode + ["-c:a", "aac", "-b:a", "192k", str(self.dest_path)], 0),
        ]


class _EraseVideoRegionWorker(_FfmpegJob):
    """Erases / blurs / pixelates / heals a rectangular region on a video via FFmpeg."""

    label = "Video region erase"

    def __init__(
        self,
        src_path: Path,
        dest_path: Path,
        spec,
        *,
        frame_size: tuple[int, int] = (1280, 720),
        surround_hex: str = "#000000",
        trim_range_ms: Optional[tuple[int, int]] = None,
    ) -> None:
        super().__init__(src_path, dest_path)
        self.spec = spec
        self.frame_size = frame_size
        self.surround_hex = surround_hex
        self.trim_range_ms = trim_range_ms

    def _attempts(self, ffmpeg: str) -> list[tuple[list[str], int]]:
        from .erase_dialog import build_erase_video_vf

        vw, vh = _probe_video_dimensions(self.src_path) or self.frame_size
        fw, fh = max(1, self.frame_size[0]), max(1, self.frame_size[1])
        r = self.spec.rect
        if (fw, fh) != (vw, vh):
            sx, sy = vw / fw, vh / fh
            r = QRect(
                round(r.x() * sx),
                round(r.y() * sy),
                max(4, round(r.width() * sx)),
                max(4, round(r.height() * sy)),
            )

        vf = build_erase_video_vf(
            r,
            vw,
            vh,
            style=self.spec.style,
            strength=self.spec.strength,
            surround_hex=self.surround_hex,
            trim_range_ms=self.trim_range_ms,
        )
        encode = [
            ffmpeg,
            "-y",
            "-i",
            str(self.src_path),
            "-vf",
            vf,
            "-c:v",
            "libx264",
            "-crf",
            "18",
            "-preset",
            "fast",
            "-movflags",
            "+faststart",
        ]
        return [
            (encode + ["-c:a", "copy", str(self.dest_path)], 0),
            (encode + ["-c:a", "aac", "-b:a", "192k", str(self.dest_path)], 0),
        ]


class VideoResizeDialog(QDialog):
    """Interactive dialog for reframing/resizing a video with CapCut-style blurred dominant color fill."""

    def __init__(self, frame: Optional[QImage] = None, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("settingsDialog")  # inherits HakuView's dark/light dialog styling
        self.setWindowTitle("Reframe & Resize Video — HakuView")
        self.setMinimumWidth(500)

        self._frame = frame
        self._auto_color = extract_dominant_color(frame)
        self._dominant_color = QColor(self._auto_color)
        self._updating_preset = False

        root = QVBoxLayout(self)
        root.setSpacing(10)

        # Live Preview Box
        preview_group = QGroupBox("Live Canvas Preview", self)
        preview_layout = QVBoxLayout(preview_group)
        self.lbl_preview = QLabel(self)
        self.lbl_preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_preview.setMinimumSize(440, 250)
        preview_layout.addWidget(self.lbl_preview)
        self.lbl_summary = QLabel("", self)
        self.lbl_summary.setAlignment(Qt.AlignmentFlag.AlignCenter)
        preview_layout.addWidget(self.lbl_summary)
        root.addWidget(preview_group)

        # Target Size / Aspect Ratio Group
        size_group = QGroupBox("Target Resolution && Aspect Ratio", self)
        size_form = QFormLayout(size_group)

        self.combo_preset = QComboBox(self)
        for preset_id, label, w, h in VIDEO_SIZE_PRESETS:
            self.combo_preset.addItem(label, (preset_id, w, h))
        size_form.addRow("Size preset", self.combo_preset)

        dims_row = QHBoxLayout()
        self.spin_width = QSpinBox(self)
        self.spin_width.setRange(64, 3840)
        self.spin_width.setSingleStep(2)
        self.spin_width.setSuffix(" px")
        self.spin_width.setValue(1920)
        self.spin_height = QSpinBox(self)
        self.spin_height.setRange(64, 3840)
        self.spin_height.setSingleStep(2)
        self.spin_height.setSuffix(" px")
        self.spin_height.setValue(1080)
        self.btn_swap = QPushButton("⇄ Swap W/H", self)
        self.btn_swap.setToolTip("Swap Width and Height (e.g. 1920×1080 ↔ 1080×1920)")
        self.btn_swap.clicked.connect(self.swap_dimensions)
        dims_row.addWidget(QLabel("W:", self))
        dims_row.addWidget(self.spin_width, stretch=1)
        dims_row.addWidget(QLabel("×  H:", self))
        dims_row.addWidget(self.spin_height, stretch=1)
        dims_row.addWidget(self.btn_swap)
        size_form.addRow("Dimensions", dims_row)
        root.addWidget(size_group)

        # Background Fill Group
        bg_group = QGroupBox("Background Fill (CapCut Canvas Style)", self)
        bg_form = QFormLayout(bg_group)

        self.combo_bg = QComboBox(self)
        for style_id, label in VIDEO_BG_STYLES:
            self.combo_bg.addItem(label, style_id)
        bg_form.addRow("Fill style", self.combo_bg)

        color_row = QHBoxLayout()
        self.btn_pick_color = QPushButton(self)
        self.btn_pick_color.setToolTip("Click to customize the dominant background color")
        self.btn_pick_color.clicked.connect(self._choose_color)
        self.btn_auto_color = QPushButton("Auto from Video", self)
        self.btn_auto_color.setToolTip("Reset to the dominant color automatically extracted from the video")
        self.btn_auto_color.clicked.connect(self._reset_auto_color)
        color_row.addWidget(self.btn_pick_color, stretch=1)
        color_row.addWidget(self.btn_auto_color)
        bg_form.addRow("Dominant color", color_row)

        blur_row = QHBoxLayout()
        self.slider_blur = QSlider(Qt.Orientation.Horizontal, self)
        self.slider_blur.setRange(6, 64)
        self.slider_blur.setValue(32)
        self.lbl_blur = QLabel("32", self)
        self.lbl_blur.setFixedWidth(32)
        blur_row.addWidget(self.slider_blur, stretch=1)
        blur_row.addWidget(self.lbl_blur)
        bg_form.addRow("Blur strength", blur_row)

        scale_row = QHBoxLayout()
        self.slider_fg_scale = QSlider(Qt.Orientation.Horizontal, self)
        self.slider_fg_scale.setRange(70, 100)
        self.slider_fg_scale.setValue(100)
        self.lbl_fg_scale = QLabel("100%", self)
        self.lbl_fg_scale.setFixedWidth(40)
        scale_row.addWidget(self.slider_fg_scale, stretch=1)
        scale_row.addWidget(self.lbl_fg_scale)
        bg_form.addRow("Foreground fit", scale_row)
        root.addWidget(bg_group)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel, self)
        ok_btn = buttons.button(QDialogButtonBox.StandardButton.Ok)
        if ok_btn is not None:
            ok_btn.setText("🎬 Export Resized Video")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)

        # Connections
        self.combo_preset.currentIndexChanged.connect(self._on_preset_changed)
        self.spin_width.valueChanged.connect(self._on_dims_edited)
        self.spin_height.valueChanged.connect(self._on_dims_edited)
        self.combo_bg.currentIndexChanged.connect(self._refresh_preview)
        self.slider_blur.valueChanged.connect(self._on_blur_changed)
        self.slider_fg_scale.valueChanged.connect(self._on_fg_scale_changed)

        self._update_color_button()
        self._refresh_preview()

    @property
    def target_width(self) -> int:
        val = self.spin_width.value()
        return max(64, val - (val % 2))

    @property
    def target_height(self) -> int:
        val = self.spin_height.value()
        return max(64, val - (val % 2))

    @property
    def bg_style(self) -> str:
        return str(self.combo_bg.currentData() or "dominant_blur")

    @property
    def dominant_color(self) -> QColor:
        return QColor(self._dominant_color)

    @property
    def dominant_hex(self) -> str:
        return self._dominant_color.name()

    @property
    def blur_sigma(self) -> int:
        return int(self.slider_blur.value())

    @property
    def fg_scale_pct(self) -> int:
        return int(self.slider_fg_scale.value())

    def swap_dimensions(self) -> None:
        w, h = self.spin_width.value(), self.spin_height.value()
        self.spin_width.blockSignals(True)
        self.spin_height.blockSignals(True)
        self.spin_width.setValue(h)
        self.spin_height.setValue(w)
        self.spin_width.blockSignals(False)
        self.spin_height.blockSignals(False)
        self._sync_preset_to_dims()
        self._refresh_preview()

    def _on_preset_changed(self, index: int) -> None:
        if self._updating_preset:
            return
        data = self.combo_preset.itemData(index)
        if not data:
            return
        _preset_id, w, h = data
        if w > 0 and h > 0:
            self._updating_preset = True
            self.spin_width.setValue(w)
            self.spin_height.setValue(h)
            self._updating_preset = False
            self._refresh_preview()

    def _on_dims_edited(self) -> None:
        if self._updating_preset:
            return
        self._sync_preset_to_dims()
        self._refresh_preview()

    def _sync_preset_to_dims(self) -> None:
        w, h = self.target_width, self.target_height
        self._updating_preset = True
        matched_idx = self.combo_preset.count() - 1  # default to "custom"
        for i in range(self.combo_preset.count()):
            data = self.combo_preset.itemData(i)
            if data and data[1] == w and data[2] == h:
                matched_idx = i
                break
        self.combo_preset.setCurrentIndex(matched_idx)
        self._updating_preset = False

    def _on_blur_changed(self, value: int) -> None:
        self.lbl_blur.setText(str(value))
        self._refresh_preview()

    def _on_fg_scale_changed(self, value: int) -> None:
        self.lbl_fg_scale.setText(f"{value}%")
        self._refresh_preview()

    def _choose_color(self) -> None:
        chosen = QColorDialog.getColor(self._dominant_color, self, "Select Dominant Background Color")
        if chosen.isValid():
            self._dominant_color = chosen
            self._update_color_button()
            self._refresh_preview()

    def _reset_auto_color(self) -> None:
        self._dominant_color = QColor(self._auto_color)
        self._update_color_button()
        self._refresh_preview()

    def _update_color_button(self) -> None:
        hex_code = self._dominant_color.name().upper()
        luma = (
            0.299 * self._dominant_color.red()
            + 0.587 * self._dominant_color.green()
            + 0.114 * self._dominant_color.blue()
        )
        fg = "#0f172a" if luma > 140 else "#f8fafc"
        self.btn_pick_color.setText(f"🎨 {hex_code}")
        self.btn_pick_color.setStyleSheet(
            f"background-color: {hex_code}; color: {fg}; font-weight: bold; border-radius: 4px; padding: 4px 10px;"
        )

    def _refresh_preview(self) -> None:
        style = self.bg_style
        uses_blur = style in ("dominant_blur", "ambient_glow", "video_blur")
        uses_color = style in ("dominant_blur", "ambient_glow", "dominant_solid")
        self.slider_blur.setEnabled(uses_blur)
        self.btn_pick_color.setEnabled(uses_color)
        self.btn_auto_color.setEnabled(uses_color)
        self.slider_fg_scale.setEnabled(style != "crop")

        preview_img = render_resize_preview(
            self._frame,
            self.target_width,
            self.target_height,
            bg_style=style,
            dominant_color=self._dominant_color,
            blur_sigma=self.blur_sigma,
            fg_scale_pct=self.fg_scale_pct,
        )
        self.lbl_preview.setPixmap(QPixmap.fromImage(preview_img))
        src_info = (
            f"{self._frame.width()} × {self._frame.height()} px  →  "
            if (self._frame is not None and not self._frame.isNull())
            else ""
        )
        self.lbl_summary.setText(f"{src_info}{self.target_width} × {self.target_height} px  ({self.dominant_hex.upper()})")


class ClickableSlider(QSlider):
    """QSlider that jumps directly to the clicked mouse position on arbitrary points."""

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            opt = QStyleOptionSlider()
            self.initStyleOption(opt)
            style = self.style()
            hr = style.subControlRect(
                QStyle.ComplexControl.CC_Slider, opt, QStyle.SubControl.SC_SliderHandle, self
            )
            half_hw = hr.width() // 2
            span = max(1, self.width() - hr.width())
            x = int(event.position().x())
            val = style.sliderValueFromPosition(
                self.minimum(), self.maximum(), x - half_hw, span, self.invertedAppearance()
            )
            clamped = max(self.minimum(), min(self.maximum(), val))
            self.setValue(clamped)
            self.sliderMoved.emit(clamped)
        super().mousePressEvent(event)


class TrimSeekSlider(ClickableSlider):
    """QSlider that renders In/Out trim markers, chapter/bookmark ticks, and hover time tooltips."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(Qt.Orientation.Horizontal, parent)
        self.setMouseTracking(True)
        self.trim_in_pos: Optional[int] = None
        self.trim_out_pos: Optional[int] = None
        self.chapters: List[Chapter] = []
        self.bookmarks: List[Dict[str, object]] = []

    def value_at_x(self, x: float) -> int:
        style = self.style()
        opt = QStyleOptionSlider()
        self.initStyleOption(opt)
        hr = style.subControlRect(QStyle.ComplexControl.CC_Slider, opt, QStyle.SubControl.SC_SliderHandle, self)
        half_hw = hr.width() // 2
        span = max(1, self.width() - hr.width())
        val = style.sliderValueFromPosition(
            self.minimum(), self.maximum(), int(x) - half_hw, span, self.invertedAppearance()
        )
        return max(self.minimum(), min(self.maximum(), val))

    def hover_label_for_ms(self, pos_ms: int) -> str:
        label = _format_ms(pos_ms)
        for ch in self.chapters:
            if ch.start_ms <= pos_ms <= max(ch.end_ms, ch.start_ms):
                return f"{label} — {ch.title}"
        return label

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self.maximum() > self.minimum():
            pos_ms = self.value_at_x(event.position().x())
            QToolTip.showText(event.globalPosition().toPoint(), self.hover_label_for_ms(pos_ms), self)
        super().mouseMoveEvent(event)

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        if self.maximum() <= self.minimum():
            return
        has_trim = self.trim_in_pos is not None or self.trim_out_pos is not None
        if not has_trim and not self.chapters and not self.bookmarks:
            return

        opt = QStyleOptionSlider()
        self.initStyleOption(opt)
        groove = self.style().subControlRect(
            QStyle.ComplexControl.CC_Slider, opt, QStyle.SubControl.SC_SliderGroove, self
        )
        if groove.width() <= 0:
            return

        min_val = self.minimum()
        max_val = self.maximum()
        val_range = max_val - min_val
        if val_range <= 0:
            return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        # Subtle chapter ticks (warm amber)
        if self.chapters:
            painter.setPen(QPen(QColor(251, 191, 36, 200), 1.5))
            for ch in self.chapters:
                if min_val < ch.start_ms < max_val:
                    cx = groove.x() + int((ch.start_ms - min_val) / val_range * groove.width())
                    painter.drawLine(cx, groove.y() - 2, cx, groove.y() + groove.height() + 2)

        # Bookmark ticks (emerald)
        if self.bookmarks:
            painter.setPen(QPen(QColor(52, 211, 153, 235), 2))
            for bm in self.bookmarks:
                bm_ms = int(bm.get("ms", 0))
                if min_val <= bm_ms <= max_val:
                    bx = groove.x() + int((bm_ms - min_val) / val_range * groove.width())
                    painter.drawLine(bx, groove.y() - 4, bx, groove.y() + groove.height() + 4)

        if has_trim:
            in_val = self.trim_in_pos if self.trim_in_pos is not None else min_val
            out_val = self.trim_out_pos if self.trim_out_pos is not None else max_val

            in_x = groove.x() + int((in_val - min_val) / val_range * groove.width())
            out_x = groove.x() + int((out_val - min_val) / val_range * groove.width())

            # Highlight span between In and Out
            if in_x < out_x:
                highlight_rect = QRect(in_x, groove.y(), out_x - in_x, groove.height())
                painter.fillRect(highlight_rect, QColor(2, 132, 199, 140))

            # Draw In marker tick (cyan left bracket)
            if self.trim_in_pos is not None:
                pen = QPen(QColor(56, 189, 248), 2)
                painter.setPen(pen)
                painter.drawLine(in_x, groove.y() - 3, in_x, groove.y() + groove.height() + 3)
                painter.drawLine(in_x, groove.y() - 3, in_x + 3, groove.y() - 3)
                painter.drawLine(in_x, groove.y() + groove.height() + 3, in_x + 3, groove.y() + groove.height() + 3)

            # Draw Out marker tick (cyan right bracket)
            if self.trim_out_pos is not None:
                pen = QPen(QColor(56, 189, 248), 2)
                painter.setPen(pen)
                painter.drawLine(out_x, groove.y() - 3, out_x, groove.y() + groove.height() + 3)
                painter.drawLine(out_x, groove.y() - 3, out_x - 3, groove.y() - 3)
                painter.drawLine(out_x, groove.y() + groove.height() + 3, out_x - 3, groove.y() + groove.height() + 3)

        painter.end()


class ClickableTimeLabel(QLabel):
    """Time readout label that toggles elapsed vs. remaining time when clicked."""

    clicked = Signal()

    def __init__(self, text: str = "00:00 / 00:00", parent: Optional[QWidget] = None) -> None:
        super().__init__(text, parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setToolTip("Click to toggle elapsed / remaining time")

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
            event.accept()
            return
        super().mousePressEvent(event)


class _ClickToPlayMixin:
    """Left click emits `clicked` (delayed so a double click can cancel it); double click emits `doubleClicked`.

    The host class must declare `clicked` and `doubleClicked` signals and call `_init_click_timer()`.
    """

    def _init_click_timer(self) -> None:
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._click_timer = QTimer(self)
        self._click_timer.setSingleShot(True)
        self._click_timer.setInterval(220)
        self._click_timer.timeout.connect(self.clicked.emit)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._click_timer.start()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._click_timer.stop()
            self.doubleClicked.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


class ClickableVideoWidget(_ClickToPlayMixin, QVideoWidget):
    """Hardware-accelerated video output used when no color adjustment or zoom is active."""

    clicked = Signal()
    doubleClicked = Signal()
    wheelScrolled = Signal(int, bool, QPointF)  # (angle_delta_y, ctrl_held, position)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._init_click_timer()

    def wheelEvent(self, event: QWheelEvent) -> None:
        delta = event.angleDelta().y()
        if delta != 0:
            ctrl = bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier)
            self.wheelScrolled.emit(delta, ctrl, event.position())
            event.accept()
            return
        super().wheelEvent(event)


class AdjustedVideoView(_ClickToPlayMixin, QWidget):
    """Video output that supports live brightness/contrast LUT and interactive zoom & pan.

    QVideoWidget renders on its own native/GPU surface, so nothing painted on top of it can
    change the video's pixels or zoom/pan the viewport. This view instead receives decoded
    frames from its own QVideoSink, optionally runs them through the color LUT, and paints
    them with QPainter. It costs CPU, so the player only routes video here while a color
    adjustment or zoom (> 1.0x) is active.
    """

    clicked = Signal()
    doubleClicked = Signal()
    wheelScrolled = Signal(int, bool, QPointF)  # (angle_delta_y, ctrl_held, position)

    MIN_ZOOM = 1.0
    MAX_ZOOM = 8.0

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._init_click_timer()
        self.sink = QVideoSink(self)
        self.sink.videoFrameChanged.connect(self._on_frame)
        self._lut: Optional[List[int]] = None
        self._source: Optional[QImage] = None  # latest frame, scaled to the view, before the LUT
        self._image: Optional[QImage] = None  # what gets painted
        self._pending: Optional[QVideoFrame] = None
        self._zoom: float = 1.0
        self._pan_offset: QPointF = QPointF(0.0, 0.0)
        self._press_pos: Optional[QPointF] = None
        self._press_pan: QPointF = QPointF(0.0, 0.0)
        self._is_panning: bool = False
        # Frames arrive faster than we may process them; coalesce so only the newest is converted.
        self._process_timer = QTimer(self)
        self._process_timer.setSingleShot(True)
        self._process_timer.setInterval(0)
        self._process_timer.timeout.connect(self._process_pending)

    @property
    def zoom(self) -> float:
        return self._zoom

    @property
    def pan_offset(self) -> QPointF:
        return QPointF(self._pan_offset)

    def _fit_size(self) -> Optional[QSizeF]:
        if self._image is None or self._image.isNull():
            return None
        return self._image.deviceIndependentSize().scaled(QSizeF(self.size()), Qt.AspectRatioMode.KeepAspectRatio)

    def _clamp_pan(self, pan: QPointF) -> QPointF:
        if self._zoom <= 1.0:
            return QPointF(0.0, 0.0)
        fit = self._fit_size()
        if fit is None:
            draw_w = self.width() * self._zoom
            draw_h = self.height() * self._zoom
        else:
            draw_w = fit.width() * self._zoom
            draw_h = fit.height() * self._zoom
        max_x = max(0.0, (draw_w - self.width()) / 2.0)
        max_y = max(0.0, (draw_h - self.height()) / 2.0)
        return QPointF(
            max(-max_x, min(max_x, pan.x())),
            max(-max_y, min(max_y, pan.y())),
        )

    def _update_cursor(self) -> None:
        if self._zoom > 1.0:
            self.setCursor(Qt.CursorShape.ClosedHandCursor if self._is_panning else Qt.CursorShape.OpenHandCursor)
        else:
            self.setCursor(Qt.CursorShape.PointingHandCursor)

    def set_zoom(self, zoom: float, anchor: Optional[QPointF] = None) -> float:
        new_zoom = max(self.MIN_ZOOM, min(self.MAX_ZOOM, float(zoom)))
        if new_zoom <= 1.01:
            new_zoom = 1.0
        old_zoom = self._zoom
        self._zoom = new_zoom
        if new_zoom <= 1.0:
            self._pan_offset = QPointF(0.0, 0.0)
            self._press_pos = None
            self._is_panning = False
        else:
            ratio = new_zoom / max(1e-6, old_zoom)
            center = QRectF(self.rect()).center()
            pt = anchor if anchor is not None else center
            new_pan = (pt - center) - (pt - center - self._pan_offset) * ratio
            self._pan_offset = self._clamp_pan(new_pan)
        self._update_cursor()
        if new_zoom > old_zoom:
            cur_frame = self.sink.videoFrame()
            if cur_frame.isValid():
                self._pending = cur_frame
                self._process_pending()
        self.update()
        return self._zoom

    def set_pan_offset(self, pan: QPointF) -> QPointF:
        self._pan_offset = self._clamp_pan(pan)
        self.update()
        return QPointF(self._pan_offset)

    def reset_zoom(self) -> None:
        self.set_zoom(1.0)

    def set_lut(self, lut: Optional[List[int]]) -> None:
        self._lut = lut
        self._render()

    def show_frame(self, frame: QVideoFrame) -> None:
        """Seed the view with a frame (e.g. the paused frame when switching into this view)."""
        self._pending = frame
        self._process_pending()

    def clear(self) -> None:
        self._pending = None
        self._source = None
        self._image = None
        self._press_pos = None
        self._is_panning = False
        self.update()

    def _on_frame(self, frame: QVideoFrame) -> None:
        self._pending = frame
        if not self._process_timer.isActive():
            self._process_timer.start()

    def _process_pending(self) -> None:
        frame, self._pending = self._pending, None
        if frame is None or not frame.isValid():
            return
        image = frame.toImage()
        if image.isNull():
            return
        target = self.size() * self.devicePixelRatioF()
        if self._zoom > 1.0:
            # Preserve higher source detail while zoomed in so the magnified viewport stays sharp.
            zoom_cap = min(self._zoom, 4.0)
            target = QSize(max(1, int(target.width() * zoom_cap)), max(1, int(target.height() * zoom_cap)))
        if image.width() > target.width() or image.height() > target.height():
            image = image.scaled(target, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        self._source = image
        self._render()

    def _render(self) -> None:
        if self._source is not None:
            self._image = apply_color_lut(self._source, self._lut) if self._lut else self._source
        self.update()

    def wheelEvent(self, event: QWheelEvent) -> None:
        delta = event.angleDelta().y()
        if delta != 0:
            ctrl = bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier)
            self.wheelScrolled.emit(delta, ctrl, event.position())
            event.accept()
            return
        super().wheelEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._zoom > 1.0:
            self._press_pos = event.position()
            self._press_pan = QPointF(self._pan_offset)
            self._is_panning = False
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if (
            self._zoom > 1.0
            and self._press_pos is not None
            and (event.buttons() & Qt.MouseButton.LeftButton)
        ):
            delta = event.position() - self._press_pos
            if not self._is_panning and delta.manhattanLength() >= 4.0:
                self._is_panning = True
                self._click_timer.stop()
            if self._is_panning:
                self._pan_offset = self._clamp_pan(self._press_pan + delta)
                self.update()
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._press_pos is not None:
            was_panning = self._is_panning
            self._press_pos = None
            self._is_panning = False
            self._update_cursor()
            if not was_panning:
                self._click_timer.start()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_pos = None
            self._is_panning = False
            self._update_cursor()
        super().mouseDoubleClickEvent(event)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self._zoom > 1.0:
            self._pan_offset = self._clamp_pan(self._pan_offset)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), Qt.GlobalColor.black)
        if self._image is not None and not self._image.isNull():
            fit = self._fit_size()
            if fit is not None:
                draw_size = QSizeF(fit.width() * self._zoom, fit.height() * self._zoom)
                self._pan_offset = self._clamp_pan(self._pan_offset)
                target = QRectF(QPointF(0, 0), draw_size)
                target.moveCenter(QRectF(self.rect()).center() + self._pan_offset)
                painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
                painter.drawImage(target, self._image)
        painter.end()


class AudioNowPlayingView(_ClickToPlayMixin, QWidget):
    """Minimal, clean audio-only stage shown when playing .mp3/.flac/.wav/.m4a/.ogg files."""

    clicked = Signal()
    doubleClicked = Signal()
    wheelScrolled = Signal(int, bool, QPointF)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._init_click_timer()
        self.setObjectName("audioStage")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet("#audioStage { background-color: #111318; }")
        layout = QVBoxLayout(self)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.setSpacing(10)

        self.icon_label = QLabel("🎵", self)
        self.icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.icon_label.setStyleSheet("font-size: 64px; color: #38bdf8; background: transparent;")
        layout.addWidget(self.icon_label)

        self.title_label = QLabel("", self)
        self.title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.title_label.setWordWrap(True)
        self.title_label.setStyleSheet("font-size: 20px; font-weight: 600; color: #f1f5f9; background: transparent;")
        layout.addWidget(self.title_label)

        self.subtitle_label = QLabel("", self)
        self.subtitle_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.subtitle_label.setWordWrap(True)
        self.subtitle_label.setStyleSheet("font-size: 13px; color: #94a3b8; background: transparent;")
        layout.addWidget(self.subtitle_label)

    def set_track_info(self, title: str, subtitle: str = "") -> None:
        self.title_label.setText(title)
        self.subtitle_label.setText(subtitle)
        self.subtitle_label.setVisible(bool(subtitle))

    def wheelEvent(self, event: QWheelEvent) -> None:
        delta = event.angleDelta().y()
        if delta != 0:
            ctrl = bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier)
            self.wheelScrolled.emit(delta, ctrl, event.position())
            event.accept()
            return
        super().wheelEvent(event)


class _ChapterProbeSignals(QObject):
    probed = Signal(str, object)  # (path_str, list[Chapter])


class VideoPlayerWidget(QWidget):
    """Embedded video/audio player with transport controls, subtitles, chapters, bookmarks, and transcode tools."""

    videoFinished = Signal()
    doubleClicked = Signal()
    transcodeCompleted = Signal(Path)
    trimCompleted = Signal(Path)
    whatsappCompleted = Signal(Path)
    gifCompleted = Signal(Path)
    resizeCompleted = Signal(Path)
    transformCompleted = Signal(Path, str)
    stripAudioCompleted = Signal(Path)
    captionCompleted = Signal(Path)
    eraseCompleted = Signal(Path)
    videoCropCompleted = Signal(Path)
    storyboardCompleted = Signal(Path)
    speedExportCompleted = Signal(Path)
    videoConvertCompleted = Signal(Path)
    colorExportCompleted = Signal(Path)
    colorExportFailed = Signal(str)
    jobStarted = Signal(str)
    jobProgress = Signal(str, int)
    jobEnded = Signal()
    jobCancelled = Signal(str)
    playbackFailed = Signal(str)  # user-facing message
    infoRequested = Signal()
    screencapRequested = Signal()
    zoomChanged = Signal(float)
    volumeStepped = Signal(int, bool)  # (volume 0..100, muted)
    bookmarksChanged = Signal(str, list)  # (media_key, list[dict])

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._in_slideshow: bool = False
        self.loop: bool = True  # replay at the end when not in a slideshow
        self.ab_loop: bool = False  # loop strictly between [trim_in_ms, trim_out_ms]
        self._slider_dragging: bool = False
        self._color_active: bool = False
        self._is_audio_only: bool = False
        self._show_remaining_time: bool = False
        self._vol_wheel_accum: int = 0
        self.trim_in_ms: Optional[int] = None
        self.trim_out_ms: Optional[int] = None
        self._current_url: Optional[str] = None
        self._sidecar_files: List[Path] = []
        self._sidecar_path: Optional[Path] = None
        self._sidecar_cues: List[SubtitleCue] = []
        self._subtitle_mode: str = "off"  # "off" | "sidecar" | "embedded"
        self._subtitle_delay_ms: int = 0
        self.chapters: List[Chapter] = []
        self.bookmarks: List[Dict[str, object]] = []

        self.player = QMediaPlayer(self)
        self.audio = QAudioOutput(self)
        self.audio.setVolume(0.8)
        self.player.setAudioOutput(self.audio)

        self.video_widget = ClickableVideoWidget(self)
        self.video_widget.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.video_widget.clicked.connect(self.toggle_play_pause)
        self.video_widget.doubleClicked.connect(self.doubleClicked.emit)
        self.video_widget.wheelScrolled.connect(self._on_video_wheel)
        self.player.setVideoOutput(self.video_widget)

        self.adjusted_view = AdjustedVideoView(self)
        self.adjusted_view.clicked.connect(self.toggle_play_pause)
        self.adjusted_view.doubleClicked.connect(self.doubleClicked.emit)
        self.adjusted_view.wheelScrolled.connect(self._on_video_wheel)

        self.audio_view = AudioNowPlayingView(self)
        self.audio_view.clicked.connect(self.toggle_play_pause)
        self.audio_view.doubleClicked.connect(self.doubleClicked.emit)
        self.audio_view.wheelScrolled.connect(self._on_video_wheel)

        # Normal playback uses the GPU-backed QVideoWidget; color adjustments switch to AdjustedVideoView.
        self.video_stack = QStackedWidget(self)
        self.video_stack.addWidget(self.video_widget)
        self.video_stack.addWidget(self.adjusted_view)
        self.video_stack.addWidget(self.audio_view)

        # Floating translucent OSD pill (top-right of video viewport)
        self._osd_label = QLabel("", self.video_stack)
        self._osd_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._osd_label.setStyleSheet(
            "background-color: rgba(15, 23, 42, 205); color: #f8fafc; "
            "border: 1px solid rgba(148, 163, 184, 90); border-radius: 8px; "
            "padding: 6px 12px; font-size: 13px; font-weight: 600;"
        )
        self._osd_label.hide()
        self._osd_timer = QTimer(self)
        self._osd_timer.setSingleShot(True)
        self._osd_timer.timeout.connect(self._osd_label.hide)

        # Floating sidecar subtitle overlay (bottom-center of video viewport)
        self._subtitle_label = QLabel("", self.video_stack)
        self._subtitle_label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self._subtitle_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._subtitle_label.setWordWrap(True)
        self._subtitle_label.setStyleSheet(
            "background-color: rgba(0, 0, 0, 185); color: #ffffff; "
            "border-radius: 6px; padding: 6px 14px; font-size: 18px; font-weight: 600;"
        )
        self._subtitle_label.hide()

        # Transport bar
        self.controls_bar = QWidget(self)
        self.controls_bar.setObjectName("videoControls")  # styled by theme.APP_QSS
        self.controls_bar.setMinimumWidth(0)
        self.controls_bar.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        bar_layout = QHBoxLayout(self.controls_bar)
        bar_layout.setContentsMargins(8, 5, 8, 5)
        bar_layout.setSpacing(5)

        self.play_btn = QPushButton("⏸ Pause")
        self.play_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.play_btn.clicked.connect(self.toggle_play_pause)
        bar_layout.addWidget(self.play_btn)

        self.time_label = ClickableTimeLabel("00:00 / 00:00", self)
        self.time_label.clicked.connect(self.toggle_remaining_time)
        bar_layout.addWidget(self.time_label)

        self.seek_slider = TrimSeekSlider(self)
        self.seek_slider.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.seek_slider.setRange(0, 0)
        self.seek_slider.sliderPressed.connect(self._on_slider_pressed)
        self.seek_slider.sliderReleased.connect(self._on_slider_released)
        self.seek_slider.sliderMoved.connect(self._on_slider_moved)
        bar_layout.addWidget(self.seek_slider, stretch=1)

        # Trimming controls
        self.btn_set_in = QPushButton("[ In (I)")
        self.btn_set_in.setToolTip("Mark In-point (start) at current position (Shortcut: [ or I)")
        self.btn_set_in.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_set_in.clicked.connect(lambda: self.set_trim_in())
        bar_layout.addWidget(self.btn_set_in)

        self.btn_set_out = QPushButton("Out ] (O)")
        self.btn_set_out.setToolTip("Mark Out-point (end) at current position (Shortcut: ] or O)")
        self.btn_set_out.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_set_out.clicked.connect(lambda: self.set_trim_out())
        bar_layout.addWidget(self.btn_set_out)

        self.btn_trim = QPushButton("✂ Trim")
        self.btn_trim.setToolTip("Export trimmed video clip via instant lossless stream copy (Shortcut: T)")
        self.btn_trim.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_trim.setEnabled(False)
        self.btn_trim.clicked.connect(self.execute_trim)
        bar_layout.addWidget(self.btn_trim)

        self.btn_ab_loop = QPushButton("🔁 A-B")
        self.btn_ab_loop.setToolTip("Loop playback seamlessly between marked [In, Out] points")
        self.btn_ab_loop.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_ab_loop.setCheckable(True)
        self.btn_ab_loop.setVisible(False)
        self.btn_ab_loop.toggled.connect(self.set_ab_loop)
        bar_layout.addWidget(self.btn_ab_loop)

        self.btn_clear_trim = QPushButton("✕")
        self.btn_clear_trim.setToolTip("Clear trim markers (Shortcut: Esc)")
        self.btn_clear_trim.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_clear_trim.setFixedWidth(26)
        self.btn_clear_trim.setVisible(False)
        self.btn_clear_trim.clicked.connect(self.clear_trim)
        bar_layout.addWidget(self.btn_clear_trim)

        self.btn_whatsapp = QPushButton("📱 WhatsApp")
        self.btn_whatsapp.setToolTip(
            "Export a WhatsApp Web friendly MP4 (lowered bitrate, H.264 + AAC, under 16 MB limit) (Shortcut: K)"
        )
        self.btn_whatsapp.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_whatsapp.clicked.connect(self.export_whatsapp)
        bar_layout.addWidget(self.btn_whatsapp)

        self.btn_gif = QPushButton("🎞️ GIF")
        self.btn_gif.setToolTip(
            "Export clip (or marked [In, Out] range) as a high-quality animated GIF (Shortcut: G)"
        )
        self.btn_gif.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_gif.clicked.connect(self.export_gif)
        bar_layout.addWidget(self.btn_gif)

        self.btn_resize = QPushButton("📐 Resize")
        self.btn_resize.setToolTip(
            "Reframe & Resize Video: convert vertical ↔ landscape with CapCut-style blurred dominant color backdrop"
        )
        self.btn_resize.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_resize.clicked.connect(self.open_resize_dialog)
        bar_layout.addWidget(self.btn_resize)

        self.btn_screencap = QPushButton("📸")
        self.btn_screencap.setToolTip(
            "Take Screencap to Screenshots or ~/Pictures/Screencaps folder (Shortcut: B)"
        )
        self.btn_screencap.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_screencap.setFixedWidth(32)
        self.btn_screencap.clicked.connect(self.screencapRequested.emit)
        bar_layout.addWidget(self.btn_screencap)

        self.mute_btn = QPushButton("🔊")
        self.mute_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.mute_btn.setFixedWidth(32)
        self.mute_btn.clicked.connect(self.toggle_mute)
        bar_layout.addWidget(self.mute_btn)

        self.volume_slider = ClickableSlider(Qt.Orientation.Horizontal)
        self.volume_slider.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.volume_slider.setRange(0, 100)
        self.volume_slider.setValue(80)
        self.volume_slider.setFixedWidth(68)
        self.volume_slider.valueChanged.connect(self._on_volume_changed)
        bar_layout.addWidget(self.volume_slider)

        self.speed_combo = QComboBox()
        self.speed_combo.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        for rate in PLAYBACK_SPEEDS:
            self.speed_combo.addItem(f"{rate:g}x", rate)
        self.speed_combo.setCurrentIndex(PLAYBACK_SPEEDS.index(1.0))
        self.speed_combo.currentIndexChanged.connect(self._on_speed_changed)
        bar_layout.addWidget(self.speed_combo)

        self.btn_tracks = QPushButton("💬")
        self.btn_tracks.setToolTip("Subtitles & Audio Tracks (Shift+V / Shift+U)")
        self.btn_tracks.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_tracks.setFixedWidth(30)
        self.btn_tracks.clicked.connect(self.show_tracks_menu)
        bar_layout.addWidget(self.btn_tracks)

        self.btn_bookmarks = QPushButton("🔖")
        self.btn_bookmarks.setToolTip("Chapters & Bookmarks (Ctrl+B)")
        self.btn_bookmarks.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_bookmarks.setFixedWidth(30)
        self.btn_bookmarks.clicked.connect(self.show_bookmarks_menu)
        bar_layout.addWidget(self.btn_bookmarks)

        self.btn_info = QPushButton("ℹ")
        self.btn_info.setToolTip("Media Inspector: Bitrate, Codec, Compression & Tech Specs (Ctrl+I)")
        self.btn_info.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_info.setFixedWidth(28)
        self.btn_info.clicked.connect(self.infoRequested.emit)
        bar_layout.addWidget(self.btn_info)

        # AV1 compatibility banner
        self.banner = QWidget(self)
        self.banner.setVisible(False)
        self.banner.setObjectName("av1Banner")  # styled by theme.APP_QSS
        banner_layout = QHBoxLayout(self.banner)
        banner_layout.setContentsMargins(12, 6, 12, 6)
        self.lbl_banner = QLabel("⚠️ AV1 video stream: playing audio only (GPU lacks hardware AV1 decoder).", self.banner)
        self.btn_transcode = QPushButton("⚡ Convert to MP4 (H.264)", self.banner)
        self.btn_transcode.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_transcode.clicked.connect(self._on_transcode_clicked)
        banner_layout.addWidget(self.lbl_banner, stretch=1)
        banner_layout.addWidget(self.btn_transcode)

        self._current_path: Optional[Path] = None
        # At most one ffmpeg job (trim, transcode, WhatsApp, resize, color) runs at a time.
        self._job: Optional[_FfmpegJob] = None
        self._job_thread: Optional[QThread] = None
        self._job_desc: str = ""
        self._finished_emitted: bool = False
        self._codec_probe = _CodecProbeSignals(self)
        self._codec_probe.detected.connect(self._on_codec_detected)
        self._chapter_probe = _ChapterProbeSignals(self)
        self._chapter_probe.probed.connect(self._on_chapters_probed)

        # Background job progress strip (shown above transport controls while FFmpeg is working)
        self.job_bar = QWidget(self)
        self.job_bar.setObjectName("videoJobBar")
        self.job_bar.setVisible(False)
        job_layout = QHBoxLayout(self.job_bar)
        job_layout.setContentsMargins(10, 4, 10, 4)
        job_layout.setSpacing(8)
        self.lbl_job = QLabel("", self.job_bar)
        self.job_progress = QProgressBar(self.job_bar)
        self.job_progress.setTextVisible(False)
        self.job_progress.setFixedHeight(8)
        self.lbl_job_pct = QLabel("", self.job_bar)
        self.lbl_job_pct.setObjectName("jobPctLabel")
        self.lbl_job_pct.setFixedWidth(44)
        self.lbl_job_pct.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.btn_cancel_job = QPushButton("✕ Cancel", self.job_bar)
        self.btn_cancel_job.setToolTip("Cancel the running video export")
        self.btn_cancel_job.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_cancel_job.clicked.connect(self.cancel_active_job)
        job_layout.addWidget(self.lbl_job)
        job_layout.addWidget(self.job_progress, stretch=1)
        job_layout.addWidget(self.lbl_job_pct)
        job_layout.addWidget(self.btn_cancel_job)

        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)
        root_layout.addWidget(self.banner)
        root_layout.addWidget(self.video_stack, stretch=1)
        root_layout.addWidget(self.job_bar)
        root_layout.addWidget(self.controls_bar)

        # Signals
        self.player.positionChanged.connect(self._on_position_changed)
        self.player.durationChanged.connect(self._on_duration_changed)
        self.player.playbackStateChanged.connect(self._on_state_changed)
        self.player.mediaStatusChanged.connect(self._on_media_status_changed)
        self.player.errorOccurred.connect(self._on_player_error)
        self.player.metaDataChanged.connect(self._on_metadata_changed)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._position_overlays()

    def _position_overlays(self) -> None:
        w = self.video_stack.width()
        h = self.video_stack.height()
        if w <= 0 or h <= 0:
            return
        if self._osd_label.isVisible():
            self._osd_label.adjustSize()
            self._osd_label.move(max(12, w - self._osd_label.width() - 16), 16)
            self._osd_label.raise_()
        if self._subtitle_label.isVisible():
            max_w = max(120, int(w * 0.86))
            self._subtitle_label.setMaximumWidth(max_w)
            self._subtitle_label.adjustSize()
            sub_x = max(12, (w - self._subtitle_label.width()) // 2)
            sub_y = max(12, h - self._subtitle_label.height() - 24)
            self._subtitle_label.move(sub_x, sub_y)
            self._subtitle_label.raise_()

    def show_osd(self, text: str, duration_ms: int = 1500) -> None:
        """Show a brief translucent HUD badge in the top-right corner of the video stage."""
        if not text:
            self._osd_label.hide()
            return
        self._osd_label.setText(text)
        self._osd_label.show()
        self._position_overlays()
        self._osd_timer.start(max(300, int(duration_ms)))

    @property
    def media_key(self) -> str:
        if self._current_path is not None:
            return str(self._current_path)
        return self._current_url or ""

    def _set_audio_only_ui(self, is_audio: bool) -> None:
        self._is_audio_only = is_audio
        for btn in (self.btn_whatsapp, self.btn_gif, self.btn_resize, self.btn_screencap):
            btn.setVisible(not is_audio)

    def load_video(
        self,
        path: Path,
        slideshow_active: bool = False,
        *,
        is_audio: bool = False,
        bookmarks: Optional[List[Dict[str, object]]] = None,
    ) -> None:
        self._current_path = path
        self._current_url = None
        self._in_slideshow = slideshow_active
        self._finished_emitted = False
        self._set_audio_only_ui(is_audio)
        self.clear_trim()
        self.set_color_scaling(0, 0)
        self.reset_zoom()
        self._vol_wheel_accum = 0
        self.banner.setVisible(False)
        self._osd_label.hide()

        # Reset chapters & bookmarks
        self.chapters = []
        self.seek_slider.chapters = []
        self.bookmarks = list(bookmarks or [])
        self.seek_slider.bookmarks = list(self.bookmarks)
        self.seek_slider.update()

        # Reset and auto-load sidecar subtitles for videos
        self._sidecar_files = [] if is_audio else find_sidecar_subtitles(path)
        self._sidecar_path = None
        self._sidecar_cues = []
        self._subtitle_mode = "off"
        self._subtitle_delay_ms = 0
        self._subtitle_label.hide()
        if self._sidecar_files:
            self.load_subtitle_file(self._sidecar_files[0], announce=False)

        if is_audio:
            self.audio_view.set_track_info(path.stem, path.suffix.upper().lstrip("."))
            self.video_stack.setCurrentWidget(self.audio_view)
        else:
            self.video_stack.setCurrentWidget(self.video_widget)
            self.player.setVideoOutput(self.video_widget)

        # Probe for AV1 streams off the UI thread (ffprobe can take a second or more);
        # the banner is shown when the result arrives, if this file is still current.
        if not is_audio and path.suffix.lower() in (".webm", ".mkv"):
            probe = self._codec_probe
            QThreadPool.globalInstance().start(
                lambda: probe.detected.emit(str(path), detect_video_codec(path) or "")
            )

        # Probe embedded chapters off the UI thread for containers that support chapters.
        if path.suffix.lower() in (".mkv", ".mp4", ".m4v", ".mov", ".m4a", ".webm"):
            cprobe = self._chapter_probe
            QThreadPool.globalInstance().start(
                lambda: cprobe.probed.emit(str(path), probe_video_chapters(path))
            )

        self.player.stop()
        self.player.setSource(QUrl.fromLocalFile(str(path)))
        self.player.play()

    def load_url(
        self,
        url: str,
        slideshow_active: bool = False,
        *,
        bookmarks: Optional[List[Dict[str, object]]] = None,
    ) -> None:
        """Play a network video/audio stream URL directly via QtMultimedia."""
        self._current_path = None
        self._current_url = url
        self._in_slideshow = slideshow_active
        self._finished_emitted = False
        self._set_audio_only_ui(False)
        self.clear_trim()
        self.set_color_scaling(0, 0)
        self.reset_zoom()
        self._vol_wheel_accum = 0
        self.banner.setVisible(False)
        self._osd_label.hide()
        self._sidecar_files = []
        self._sidecar_path = None
        self._sidecar_cues = []
        self._subtitle_mode = "off"
        self._subtitle_delay_ms = 0
        self._subtitle_label.hide()
        self.chapters = []
        self.seek_slider.chapters = []
        self.bookmarks = list(bookmarks or [])
        self.seek_slider.bookmarks = list(self.bookmarks)
        self.seek_slider.update()
        self.video_stack.setCurrentWidget(self.video_widget)
        self.player.setVideoOutput(self.video_widget)
        self.player.stop()
        self.player.setSource(QUrl(url))
        self.player.play()
        self.show_osd("🌐 Loading stream...", 2000)

    def _on_metadata_changed(self) -> None:
        if not self._is_audio_only:
            return
        meta = self.player.metaData()
        title = meta.stringValue(QMediaMetaData.Key.Title) or (self._current_path.stem if self._current_path else "")
        artist = meta.stringValue(QMediaMetaData.Key.ContributingArtist) or meta.stringValue(QMediaMetaData.Key.AlbumArtist)
        album = meta.stringValue(QMediaMetaData.Key.AlbumTitle)
        parts = [p for p in (artist, album) if p]
        if not parts and self._current_path is not None:
            parts = [self._current_path.suffix.upper().lstrip(".")]
        self.audio_view.set_track_info(title, " — ".join(parts))

    def _on_chapters_probed(self, path_str: str, chapters: object) -> None:
        if self._current_path is None or str(self._current_path) != path_str:
            return
        self.chapters = list(chapters) if isinstance(chapters, list) else []
        self.seek_slider.chapters = list(self.chapters)
        self.seek_slider.update()

    # ------------------------------------------------------------------
    # Subtitles, Audio Tracks, Chapters & Bookmarks
    # ------------------------------------------------------------------

    def load_subtitle_file(self, path: Path, *, announce: bool = True) -> bool:
        cues = parse_subtitle_file(path)
        if not cues:
            if announce:
                self.show_osd(f"💬 No subtitles found in {path.name}", 2000)
            return False
        if path not in self._sidecar_files:
            self._sidecar_files.append(path)
        self._sidecar_path = path
        self._sidecar_cues = cues
        self._subtitle_mode = "sidecar"
        try:
            self.player.setActiveSubtitleTrack(-1)
        except Exception:
            pass
        self._update_subtitle_overlay(self.player.position())
        if announce:
            self.show_osd(f"💬 Subtitles: {path.name}", 1800)
        return True

    def disable_subtitles(self, *, announce: bool = True) -> None:
        self._subtitle_mode = "off"
        self._subtitle_label.hide()
        try:
            self.player.setActiveSubtitleTrack(-1)
        except Exception:
            pass
        if announce:
            self.show_osd("💬 Subtitles: Off", 1500)

    def embedded_subtitle_tracks(self) -> List[Tuple[int, str]]:
        tracks: List[Tuple[int, str]] = []
        try:
            for idx, meta in enumerate(self.player.subtitleTracks()):
                lang = meta.stringValue(QMediaMetaData.Key.Language)
                title = meta.stringValue(QMediaMetaData.Key.Title)
                label = " — ".join(p for p in (title, lang) if p) or f"Track {idx + 1}"
                tracks.append((idx, label))
        except Exception:
            pass
        return tracks

    def set_embedded_subtitle_track(self, index: int, *, announce: bool = True) -> None:
        self._subtitle_mode = "embedded"
        self._subtitle_label.hide()
        try:
            self.player.setActiveSubtitleTrack(index)
        except Exception:
            pass
        if announce:
            tracks = dict(self.embedded_subtitle_tracks())
            self.show_osd(f"💬 Subtitles: {tracks.get(index, f'Track {index + 1}')}", 1800)

    def cycle_subtitle_track(self) -> str:
        """Cycle through Off → sidecar files → embedded subtitle tracks → Off."""
        options: List[Tuple[str, object, str]] = [("off", None, "Off")]
        for p in self._sidecar_files:
            options.append(("sidecar", p, p.name))
        for idx, label in self.embedded_subtitle_tracks():
            options.append(("embedded", idx, label))
        if len(options) <= 1:
            self.show_osd("💬 No subtitle tracks", 1500)
            return "Off"
        cur_idx = 0
        for i, (kind, val, _label) in enumerate(options):
            if kind == self._subtitle_mode:
                if kind == "off":
                    cur_idx = i
                    break
                if kind == "sidecar" and val == self._sidecar_path:
                    cur_idx = i
                    break
                if kind == "embedded" and val == self.player.activeSubtitleTrack():
                    cur_idx = i
                    break
        next_kind, next_val, next_label = options[(cur_idx + 1) % len(options)]
        if next_kind == "off":
            self.disable_subtitles(announce=True)
        elif next_kind == "sidecar":
            self.load_subtitle_file(next_val, announce=True)
        else:
            self.set_embedded_subtitle_track(int(next_val), announce=True)
        return next_label

    def adjust_subtitle_delay(self, delta_ms: int) -> int:
        self._subtitle_delay_ms += int(delta_ms)
        if self._subtitle_mode == "sidecar":
            self._update_subtitle_overlay(self.player.position())
        sign = "+" if self._subtitle_delay_ms > 0 else ""
        self.show_osd(f"💬 Subtitle delay: {sign}{self._subtitle_delay_ms} ms", 1600)
        return self._subtitle_delay_ms

    def _update_subtitle_overlay(self, pos_ms: int) -> None:
        if self._subtitle_mode != "sidecar" or not self._sidecar_cues:
            if self._subtitle_label.isVisible():
                self._subtitle_label.hide()
            return
        text = active_cue_text(self._sidecar_cues, pos_ms, self._subtitle_delay_ms)
        if text:
            if self._subtitle_label.text() != text or not self._subtitle_label.isVisible():
                self._subtitle_label.setText(text)
                self._subtitle_label.show()
                self._position_overlays()
        elif self._subtitle_label.isVisible():
            self._subtitle_label.hide()

    def audio_tracks(self) -> List[Tuple[int, str]]:
        tracks: List[Tuple[int, str]] = []
        try:
            for idx, meta in enumerate(self.player.audioTracks()):
                lang = meta.stringValue(QMediaMetaData.Key.Language)
                title = meta.stringValue(QMediaMetaData.Key.Title)
                codec = meta.stringValue(QMediaMetaData.Key.AudioCodec)
                label = " — ".join(p for p in (title, lang, codec) if p) or f"Track {idx + 1}"
                tracks.append((idx, label))
        except Exception:
            pass
        return tracks

    def set_audio_track(self, index: int, *, announce: bool = True) -> None:
        try:
            self.player.setActiveAudioTrack(index)
        except Exception:
            pass
        if announce:
            tracks = dict(self.audio_tracks())
            self.show_osd(f"🔊 Audio: {tracks.get(index, f'Track {index + 1}')}", 1800)

    def cycle_audio_track(self) -> Optional[int]:
        tracks = self.audio_tracks()
        if len(tracks) <= 1:
            self.show_osd("🔊 Only 1 audio track", 1500)
            return None
        cur = self.player.activeAudioTrack()
        next_idx = (cur + 1) % len(tracks) if cur >= 0 else 0
        self.set_audio_track(next_idx, announce=True)
        return next_idx

    def open_subtitle_file_dialog(self) -> None:
        start_dir = str(self._current_path.parent) if self._current_path is not None else ""
        chosen, _ = QFileDialog.getOpenFileName(
            self,
            "Load Subtitle File",
            start_dir,
            "Subtitle Files (*.srt *.vtt);;All Files (*)",
        )
        if chosen:
            self.load_subtitle_file(Path(chosen), announce=True)

    def show_tracks_menu(self) -> None:
        menu = QMenu(self)
        sub_menu = menu.addMenu("💬 Subtitles")
        off_act = sub_menu.addAction("Off", lambda: self.disable_subtitles(announce=True))
        off_act.setCheckable(True)
        off_act.setChecked(self._subtitle_mode == "off")
        for p in self._sidecar_files:
            act = sub_menu.addAction(p.name, lambda path=p: self.load_subtitle_file(path, announce=True))
            act.setCheckable(True)
            act.setChecked(self._subtitle_mode == "sidecar" and self._sidecar_path == p)
        emb_subs = self.embedded_subtitle_tracks()
        cur_emb = self.player.activeSubtitleTrack()
        for idx, label in emb_subs:
            act = sub_menu.addAction(f"Embedded: {label}", lambda i=idx: self.set_embedded_subtitle_track(i))
            act.setCheckable(True)
            act.setChecked(self._subtitle_mode == "embedded" and cur_emb == idx)
        sub_menu.addSeparator()
        sub_menu.addAction("📂 Load Subtitle File (.srt / .vtt)...", self.open_subtitle_file_dialog)
        sub_menu.addAction("⏪ Delay -100 ms (Alt+G)", lambda: self.adjust_subtitle_delay(-100))
        sub_menu.addAction("⏩ Delay +100 ms (Alt+H)", lambda: self.adjust_subtitle_delay(100))
        if self._subtitle_delay_ms != 0:
            sub_menu.addAction(
                f"Reset Delay ({self._subtitle_delay_ms:+d} ms)",
                lambda: self.adjust_subtitle_delay(-self._subtitle_delay_ms),
            )

        audio_menu = menu.addMenu("🔊 Audio Track")
        a_tracks = self.audio_tracks()
        if not a_tracks:
            none_act = audio_menu.addAction("Default Audio Track")
            none_act.setEnabled(False)
        else:
            cur_a = self.player.activeAudioTrack()
            for idx, label in a_tracks:
                act = audio_menu.addAction(label, lambda i=idx: self.set_audio_track(i))
                act.setCheckable(True)
                act.setChecked(cur_a == idx)

        menu.exec(self.btn_tracks.mapToGlobal(self.btn_tracks.rect().topLeft()))

    def add_bookmark(self, label: Optional[str] = None) -> Dict[str, object]:
        pos = max(0, int(self.player.position()))
        bm_label = (label or "").strip() or f"Bookmark {_format_ms(pos)}"
        entry: Dict[str, object] = {"ms": pos, "label": bm_label}
        self.bookmarks.append(entry)
        self.bookmarks.sort(key=lambda b: int(b["ms"]))
        self.seek_slider.bookmarks = list(self.bookmarks)
        self.seek_slider.update()
        if self.media_key:
            self.bookmarksChanged.emit(self.media_key, list(self.bookmarks))
        self.show_osd(f"🔖 Saved: {bm_label}", 1600)
        return entry

    def remove_bookmark(self, index: int) -> None:
        if 0 <= index < len(self.bookmarks):
            removed = self.bookmarks.pop(index)
            self.seek_slider.bookmarks = list(self.bookmarks)
            self.seek_slider.update()
            if self.media_key:
                self.bookmarksChanged.emit(self.media_key, list(self.bookmarks))
            self.show_osd(f"🗑 Removed: {removed.get('label', 'Bookmark')}", 1500)

    def jump_marker(self, direction: int) -> Optional[int]:
        """Jump to the next (+1) or previous (-1) chapter or bookmark."""
        markers: List[Tuple[int, str]] = []
        for ch in self.chapters:
            markers.append((ch.start_ms, f"📑 {ch.title}"))
        for bm in self.bookmarks:
            markers.append((int(bm["ms"]), f"🔖 {bm.get('label') or _format_ms(int(bm['ms']))}"))
        markers.sort(key=lambda m: m[0])
        if not markers:
            self.show_osd("🔖 No chapters or bookmarks", 1500)
            return None
        pos = self.player.position()
        target: Optional[Tuple[int, str]] = None
        if direction > 0:
            for ms, title in markers:
                if ms > pos + 500:
                    target = (ms, title)
                    break
        else:
            for ms, title in reversed(markers):
                if ms < pos - 1500:
                    target = (ms, title)
                    break
            if target is None:
                target = markers[0]
        if target is None:
            return None
        self.player.setPosition(target[0])
        self.show_osd(f"{target[1]} ({_format_ms(target[0])})", 1800)
        return target[0]

    def show_bookmarks_menu(self) -> None:
        menu = QMenu(self)
        menu.addAction("➕ Add Bookmark at Current Time (Ctrl+B)", self.add_bookmark)
        menu.addAction("✏️ Add Named Bookmark...", self._prompt_named_bookmark)
        if self.chapters:
            menu.addSeparator()
            ch_header = menu.addAction(f"Chapters ({len(self.chapters)})")
            ch_header.setEnabled(False)
            for ch in self.chapters:
                menu.addAction(
                    f"📑 {_format_ms(ch.start_ms)} — {ch.title}",
                    lambda ms=ch.start_ms, title=ch.title: (
                        self.player.setPosition(ms),
                        self.show_osd(f"📑 {title}", 1600),
                    ),
                )
        if self.bookmarks:
            menu.addSeparator()
            bm_header = menu.addAction(f"Bookmarks ({len(self.bookmarks)})")
            bm_header.setEnabled(False)
            for idx, bm in enumerate(self.bookmarks):
                ms = int(bm["ms"])
                label = str(bm.get("label") or _format_ms(ms))
                menu.addAction(
                    f"🔖 {_format_ms(ms)} — {label}",
                    lambda m=ms, lbl=label: (
                        self.player.setPosition(m),
                        self.show_osd(f"🔖 {lbl}", 1600),
                    ),
                )
            rem_menu = menu.addMenu("🗑 Remove Bookmark")
            for idx, bm in enumerate(self.bookmarks):
                ms = int(bm["ms"])
                label = str(bm.get("label") or _format_ms(ms))
                rem_menu.addAction(f"{_format_ms(ms)} — {label}", lambda i=idx: self.remove_bookmark(i))
        menu.exec(self.btn_bookmarks.mapToGlobal(self.btn_bookmarks.rect().topLeft()))

    def _prompt_named_bookmark(self) -> None:
        pos = max(0, int(self.player.position()))
        text, ok = QInputDialog.getText(
            self,
            "Add Bookmark",
            f"Label for bookmark at {_format_ms(pos)}:",
            text=f"Bookmark {_format_ms(pos)}",
        )
        if ok:
            self.add_bookmark(text)

    def toggle_remaining_time(self) -> None:
        self._show_remaining_time = not self._show_remaining_time
        self._refresh_time_label(self.player.position(), self.player.duration())

    def _refresh_time_label(self, pos: int, dur: int) -> None:
        if self._show_remaining_time and dur > 0:
            rem = max(0, dur - pos)
            self.time_label.setText(f"-{_format_ms(rem)} / {_format_ms(dur)}")
        else:
            self.time_label.setText(f"{_format_ms(pos)} / {_format_ms(dur)}")

    def _on_codec_detected(self, path_str: str, codec: str) -> None:
        if codec != "av1" or self._current_path is None or str(self._current_path) != path_str:
            return
        self.lbl_banner.setText("⚠️ AV1 video stream: playing audio only (GPU lacks hardware AV1 decoder).")
        self.btn_transcode.setEnabled(self._job is None)
        self.btn_transcode.setText("⚡ Convert to MP4 (H.264)")
        self.banner.setVisible(True)

    # ------------------------------------------------------------------
    # Background ffmpeg jobs
    # ------------------------------------------------------------------

    def is_job_running(self) -> bool:
        return self._job is not None

    def _start_job(self, job: _FfmpegJob, on_success, on_failure) -> bool:
        if self._job is not None:
            QMessageBox.information(self, "Busy", "Another video export is still running. Please wait for it to finish.")
            return False
        if job.expected_duration_sec is None and self.player.duration() > 0:
            job.expected_duration_sec = self.player.duration() / 1000.0
        self._job_desc = f"{job.label}: {job.dest_path.name}"
        self.lbl_job.setText(f"⏳ {self._job_desc}")
        self.lbl_job_pct.setText("...")
        self.job_progress.setRange(0, 0)  # pulsing indeterminate bar until the first percentage arrives
        self.job_bar.setVisible(True)

        thread = QThread(self)
        job.moveToThread(thread)
        thread.started.connect(job.run)
        job.progress.connect(self._on_job_progress)
        job.finished.connect(on_success)
        job.failed.connect(on_failure)
        job.done.connect(thread.quit)
        thread.finished.connect(self._on_job_thread_finished)
        thread.finished.connect(job.deleteLater)
        thread.finished.connect(thread.deleteLater)
        self._job, self._job_thread = job, thread
        self.jobStarted.emit(self._job_desc)
        thread.start()
        return True

    def _on_job_progress(self, pct: int) -> None:
        if pct <= 0:
            self.job_progress.setRange(0, 0)
            self.lbl_job_pct.setText("...")
        else:
            self.job_progress.setRange(0, 100)
            self.job_progress.setValue(pct)
            self.lbl_job_pct.setText(f"{pct}%")
        self.jobProgress.emit(self._job_desc, pct)

    def _on_job_thread_finished(self) -> None:
        self._job = None
        self._job_thread = None
        self.job_bar.setVisible(False)
        self.jobEnded.emit()

    def _restore_job_buttons(self) -> None:
        self.btn_whatsapp.setEnabled(True)
        self.btn_whatsapp.setText("📱 WhatsApp")
        self.btn_gif.setEnabled(True)
        self.btn_gif.setText("🎞️ GIF")
        self.btn_resize.setEnabled(True)
        self.btn_resize.setText("📐 Resize")
        self.btn_transcode.setEnabled(True)
        self.btn_transcode.setText("⚡ Convert to MP4 (H.264)")
        self._update_trim_ui()

    def cancel_active_job(self) -> bool:
        """Cancel the currently running background FFmpeg job and restore button states."""
        job, thread = self._job, self._job_thread
        if job is None or thread is None:
            return False
        label = job.label
        job.cancel()
        thread.quit()
        thread.wait(3000)
        self._job = None
        self._job_thread = None
        self.job_bar.setVisible(False)
        self._restore_job_buttons()
        self.jobEnded.emit()
        self.jobCancelled.emit(label)
        return True

    def shutdown(self) -> None:
        """Cancel any running ffmpeg job and wait for its thread (call before the app exits)."""
        job, thread = self._job, self._job_thread
        if job is not None and thread is not None:
            job.cancel()
            thread.quit()
            thread.wait(5000)
        self._job = None
        self._job_thread = None
        self.job_bar.setVisible(False)

    def _on_transcode_clicked(self) -> None:
        if self._current_path is None:
            return
        dest_path = self._current_path.parent / f"{self._current_path.stem}.mp4"
        counter = 2
        while dest_path.exists():
            dest_path = self._current_path.parent / f"{self._current_path.stem}_{counter}.mp4"
            counter += 1

        job = _TranscodeWorker(self._current_path, dest_path)
        if self._start_job(job, self._on_transcode_success, self._on_transcode_failed):
            self.btn_transcode.setEnabled(False)
            self.btn_transcode.setText("⏳ Converting...")

    def _on_transcode_success(self, new_path: Path) -> None:
        self.banner.setVisible(False)
        self.transcodeCompleted.emit(new_path)

    def _on_transcode_failed(self, error: str) -> None:
        self.lbl_banner.setText(f"❌ {error}")
        self.btn_transcode.setEnabled(True)
        self.btn_transcode.setText("Retry")

    # ------------------------------------------------------------------
    # Video Trimming (In / Out points & FFmpeg Stream Copy)
    # ------------------------------------------------------------------

    def has_trim_points(self) -> bool:
        return self.trim_in_ms is not None or self.trim_out_ms is not None

    def set_trim_in(self, ms: Optional[int] = None) -> None:
        dur = self.player.duration()
        pos = self.player.position() if ms is None else ms
        if dur > 0:
            pos = max(0, min(dur, pos))
        self.trim_in_ms = pos
        if self.trim_out_ms is not None and self.trim_out_ms <= self.trim_in_ms:
            self.trim_out_ms = None
        self._update_trim_ui()

    def set_trim_out(self, ms: Optional[int] = None) -> None:
        dur = self.player.duration()
        pos = self.player.position() if ms is None else ms
        if dur > 0:
            pos = max(0, min(dur, pos))
        self.trim_out_ms = pos
        if self.trim_in_ms is not None and self.trim_in_ms >= self.trim_out_ms:
            self.trim_in_ms = None
        self._update_trim_ui()

    def set_ab_loop(self, enabled: bool) -> bool:
        """Enable or disable seamless A-B looping between `[trim_in_ms, trim_out_ms]`."""
        active = bool(enabled and self.has_trim_points())
        self.ab_loop = active
        self.btn_ab_loop.blockSignals(True)
        self.btn_ab_loop.setChecked(active)
        self.btn_ab_loop.blockSignals(False)
        if active and self.trim_in_ms is not None:
            pos = self.player.position()
            end_ms = self.trim_out_ms if self.trim_out_ms is not None else self.player.duration()
            if pos < self.trim_in_ms or (end_ms > 0 and pos >= end_ms):
                self.player.setPosition(self.trim_in_ms)
        return active

    def clear_trim(self) -> None:
        self.trim_in_ms = None
        self.trim_out_ms = None
        self.set_ab_loop(False)
        self._update_trim_ui()

    def _update_trim_ui(self) -> None:
        self.seek_slider.trim_in_pos = self.trim_in_ms
        self.seek_slider.trim_out_pos = self.trim_out_ms
        self.seek_slider.update()

        dur = self.player.duration()
        in_str = f"[{_format_ms(self.trim_in_ms)}" if self.trim_in_ms is not None else "[ In (I)"
        out_str = f"{_format_ms(self.trim_out_ms)}]" if self.trim_out_ms is not None else "Out ] (O)"
        self.btn_set_in.setText(in_str)
        self.btn_set_out.setText(out_str)

        has_any = self.has_trim_points()
        self.btn_ab_loop.setVisible(has_any)
        self.btn_clear_trim.setVisible(has_any)

        if has_any:
            start_ms = self.trim_in_ms if self.trim_in_ms is not None else 0
            end_ms = self.trim_out_ms if self.trim_out_ms is not None else dur
            clip_len = max(0, end_ms - start_ms)
            self.btn_trim.setEnabled(clip_len > 0)
            self.btn_trim.setText(f"✂ Trim ({_format_ms(clip_len)})")
            self.btn_trim.setObjectName("btn_trim_ready")
        else:
            self.btn_trim.setEnabled(False)
            self.btn_trim.setText("✂ Trim")
            self.btn_trim.setObjectName("")

        self.btn_trim.style().polish(self.btn_trim)

    def execute_trim(self) -> None:
        if self._current_path is None:
            return
        dur = self.player.duration()
        start_ms = self.trim_in_ms if self.trim_in_ms is not None else 0
        end_ms = self.trim_out_ms if self.trim_out_ms is not None else dur
        if end_ms <= start_ms:
            return

        dest_path = _next_variant_path(self._current_path, "trim", self._current_path.suffix)

        job = _TrimWorker(self._current_path, dest_path, start_ms, end_ms)
        if self._start_job(job, self._on_trim_success, self._on_trim_failed):
            self.btn_trim.setEnabled(False)
            self.btn_trim.setText("⏳ Trimming...")

    def _on_trim_success(self, new_path: Path) -> None:
        self.clear_trim()
        self.trimCompleted.emit(new_path)

    def _on_trim_failed(self, error: str) -> None:
        self._update_trim_ui()
        QMessageBox.warning(self, "Trim Error", error)

    def export_whatsapp(self) -> Optional[Path]:
        """Export a WhatsApp Web friendly MP4 (<name>_whatsapp.mp4) with lowered bitrate."""
        if self._current_path is None:
            return None
        dest_path = _next_variant_path(self._current_path, "whatsapp", ".mp4")
        dur_ms = self.player.duration()
        duration_sec = (dur_ms / 1000.0) if dur_ms > 0 else None
        job = _WhatsAppWorker(self._current_path, dest_path, duration_sec=duration_sec)
        if not self._start_job(job, self._on_whatsapp_success, self._on_whatsapp_failed):
            return None
        self.btn_whatsapp.setEnabled(False)
        self.btn_whatsapp.setText("⏳ WhatsApp...")
        return dest_path

    def _on_whatsapp_success(self, new_path: Path) -> None:
        self.btn_whatsapp.setEnabled(True)
        self.btn_whatsapp.setText("📱 WhatsApp")
        self.whatsappCompleted.emit(new_path)

    def _on_whatsapp_failed(self, error: str) -> None:
        self.btn_whatsapp.setEnabled(True)
        self.btn_whatsapp.setText("📱 WhatsApp")
        QMessageBox.warning(self, "WhatsApp Export Error", error)

    def export_gif(self) -> Optional[Path]:
        """Export the video (or marked [In, Out] trim range) as a palette-optimized animated GIF (<name>_clip.gif)."""
        if self._current_path is None:
            return None
        dest_path = _next_variant_path(self._current_path, "clip", ".gif")
        start_ms = self.trim_in_ms if self.trim_in_ms is not None else 0
        end_ms = self.trim_out_ms
        job = _GifExportWorker(self._current_path, dest_path, start_ms=start_ms, end_ms=end_ms)
        if not self._start_job(job, self._on_gif_success, self._on_gif_failed):
            return None
        self.btn_gif.setEnabled(False)
        self.btn_gif.setText("⏳ GIF...")
        return dest_path

    def _on_gif_success(self, new_path: Path) -> None:
        self.btn_gif.setEnabled(True)
        self.btn_gif.setText("🎞️ GIF")
        self.gifCompleted.emit(new_path)

    def _on_gif_failed(self, error: str) -> None:
        self.btn_gif.setEnabled(True)
        self.btn_gif.setText("🎞️ GIF")
        QMessageBox.warning(self, "GIF Export Error", error)

    def open_resize_dialog(self) -> Optional[Path]:
        """Open the interactive CapCut-style video resize/reframe dialog and start export if accepted."""
        if self._current_path is None:
            return None
        frame = self.grab_current_frame()
        dlg = VideoResizeDialog(frame=frame, parent=self.window() or self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return None
        return self.export_resized(
            width=dlg.target_width,
            height=dlg.target_height,
            bg_style=dlg.bg_style,
            dominant_hex=dlg.dominant_hex,
            blur_sigma=dlg.blur_sigma,
            fg_scale_pct=dlg.fg_scale_pct,
        )

    def export_resized(
        self,
        width: int,
        height: int,
        bg_style: str = "dominant_blur",
        dominant_hex: str = "#1e293b",
        blur_sigma: int = 32,
        fg_scale_pct: int = 100,
    ) -> Optional[Path]:
        """Start writing <name>_<W>x<H>.mp4 with the chosen backdrop in a background FFmpeg job."""
        if self._current_path is None:
            return None
        w = max(64, int(width) - (int(width) % 2))
        h = max(64, int(height) - (int(height) % 2))
        dest_path = _next_variant_path(self._current_path, f"{w}x{h}", ".mp4")
        job = _ResizeWorker(
            self._current_path,
            dest_path,
            width=w,
            height=h,
            bg_style=bg_style,
            dominant_hex=dominant_hex,
            blur_sigma=blur_sigma,
            fg_scale_pct=fg_scale_pct,
        )
        if not self._start_job(job, self._on_resize_success, self._on_resize_failed):
            return None
        self.btn_resize.setEnabled(False)
        self.btn_resize.setText("⏳ Resizing...")
        return dest_path

    def _on_resize_success(self, new_path: Path) -> None:
        self.btn_resize.setEnabled(True)
        self.btn_resize.setText("📐 Resize")
        self.resizeCompleted.emit(new_path)

    def _on_resize_failed(self, error: str) -> None:
        self.btn_resize.setEnabled(True)
        self.btn_resize.setText("📐 Resize")
        QMessageBox.warning(self, "Video Resize Error", error)

    def transform_video(self, transform: str) -> Optional[Path]:
        """Rotate or flip the current video (rot_right, rot_left, flip_h, flip_v) and save as <name>_<tag>.mp4."""
        if self._current_path is None or transform not in VIDEO_TRANSFORMS:
            return None
        _vf, tag, label = VIDEO_TRANSFORMS[transform]
        dest_path = _next_variant_path(self._current_path, tag, ".mp4")
        job = _TransformVideoWorker(self._current_path, dest_path, transform=transform)
        if not self._start_job(
            job,
            lambda p, lbl=label: self.transformCompleted.emit(p, lbl),
            lambda err: QMessageBox.warning(self, "Video Transform Error", err),
        ):
            return None
        return dest_path

    def strip_audio(self) -> Optional[Path]:
        """Losslessly strip the audio track from the current video and save as <name>_muted.<ext>."""
        if self._current_path is None:
            return None
        ext = self._current_path.suffix if self._current_path.suffix else ".mp4"
        dest_path = _next_variant_path(self._current_path, "muted", ext)
        job = _StripAudioWorker(self._current_path, dest_path)
        if not self._start_job(
            job,
            self.stripAudioCompleted.emit,
            lambda err: QMessageBox.warning(self, "Strip Audio Error", err),
        ):
            return None
        return dest_path

    def trim_range_bounds_ms(self) -> Optional[tuple[int, int]]:
        """Return `(start_ms, end_ms)` when at least one trim point is marked on a known-duration video."""
        if not self.has_trim_points():
            return None
        dur = self.player.duration()
        start_ms = self.trim_in_ms if self.trim_in_ms is not None else 0
        end_ms = self.trim_out_ms if self.trim_out_ms is not None else (dur if dur > 0 else 0)
        if end_ms > start_ms:
            return start_ms, end_ms
        return None

    def export_captioned_video(self, spec, *, fallback_size: tuple[int, int] = (1280, 720)) -> Optional[Path]:
        """Burn `spec` (CaptionSpec) onto the current video and save as <name>_caption.mp4."""
        if self._current_path is None or not getattr(spec, "text", "").strip():
            return None
        dest_path = _next_variant_path(self._current_path, "caption", ".mp4")
        trim_bounds = self.trim_range_bounds_ms() if getattr(spec, "only_trim_range", False) else None
        job = _CaptionVideoWorker(
            self._current_path,
            dest_path,
            spec,
            fallback_size=fallback_size,
            trim_range_ms=trim_bounds,
        )
        if not self._start_job(
            job,
            self.captionCompleted.emit,
            lambda err: QMessageBox.warning(self, "Video Caption Error", err),
        ):
            return None
        return dest_path

    def export_erased_video(
        self,
        spec,
        *,
        frame_size: tuple[int, int] = (1280, 720),
        surround_hex: str = "#000000",
    ) -> Optional[Path]:
        """Erase/redact `spec.rect` across the current video and save as <name>_redacted.mp4."""
        if self._current_path is None or getattr(spec, "rect", QRect()).isEmpty():
            return None
        dest_path = _next_variant_path(self._current_path, "redacted", ".mp4")
        trim_bounds = self.trim_range_bounds_ms() if getattr(spec, "only_trim_range", False) else None
        job = _EraseVideoRegionWorker(
            self._current_path,
            dest_path,
            spec,
            frame_size=frame_size,
            surround_hex=surround_hex,
            trim_range_ms=trim_bounds,
        )
        if not self._start_job(
            job,
            self.eraseCompleted.emit,
            lambda err: QMessageBox.warning(self, "Video Erase Error", err),
        ):
            return None
        return dest_path

    def export_color_adjusted(self, brightness: int, contrast: int) -> Optional[Path]:
        """Start writing <name>_color.mp4 with the adjustment baked in. Returns the target path if started."""
        if self._current_path is None or (brightness == 0 and contrast == 0):
            return None
        dest_path = _next_variant_path(self._current_path, "color", ".mp4")
        job = _ColorExportWorker(self._current_path, dest_path, brightness, contrast)
        if not self._start_job(job, self.colorExportCompleted.emit, self.colorExportFailed.emit):
            return None
        return dest_path

    def export_cropped_video(
        self,
        crop_rect: QRect,
        frame_size: tuple[int, int],
        *,
        only_trim_range: bool = False,
    ) -> Optional[Path]:
        """Start spatial crop export (`<name>_crop.mp4`) using lazy-loaded `_CropVideoWorker`."""
        if self._current_path is None or crop_rect.isEmpty():
            return None
        from .video_tools import _CropVideoWorker

        dest_path = _next_variant_path(self._current_path, "crop", ".mp4")
        trim_bounds = self.trim_range_bounds_ms() if only_trim_range else None
        job = _CropVideoWorker(
            self._current_path,
            dest_path,
            crop_rect,
            frame_size=frame_size,
            trim_range_ms=trim_bounds,
        )
        if not self._start_job(
            job,
            self.videoCropCompleted.emit,
            lambda err: QMessageBox.warning(self, "Video Crop Error", err),
        ):
            return None
        return dest_path

    def export_storyboard_sheet(self, cols: int = 4, rows: int = 4) -> Optional[Path]:
        """Generate an MPC-HC / BS.Player 4x4 timestamped storyboard contact sheet PNG."""
        if self._current_path is None:
            return None
        from .video_tools import _StoryboardWorker

        dest_path = _next_variant_path(self._current_path, "storyboard", ".png")
        job = _StoryboardWorker(self._current_path, dest_path, cols=cols, rows=rows)
        if not self._start_job(
            job,
            self.storyboardCompleted.emit,
            lambda err: QMessageBox.warning(self, "Storyboard Error", err),
        ):
            return None
        return dest_path

    def export_speed_video(
        self,
        speed: float,
        *,
        mute_audio: bool = False,
        only_trim_range: bool = False,
    ) -> Optional[Path]:
        """Export a speed-ramped / timelapse MP4 (`<name>_2x.mp4`, etc.)."""
        if self._current_path is None:
            return None
        from .video_tools import _SpeedRampWorker

        tag = f"{speed:g}x".replace(".", "_")
        dest_path = _next_variant_path(self._current_path, tag, ".mp4")
        trim_bounds = self.trim_range_bounds_ms() if only_trim_range else None
        dur_s = (self.player.duration() / 1000.0) if self.player.duration() > 0 else None
        job = _SpeedRampWorker(
            self._current_path,
            dest_path,
            speed,
            mute_audio=mute_audio,
            trim_range_ms=trim_bounds,
            source_duration_sec=dur_s,
        )
        if not self._start_job(
            job,
            self.speedExportCompleted.emit,
            lambda err: QMessageBox.warning(self, "Speed Export Error", err),
        ):
            return None
        return dest_path

    def export_converted_video(self, dest_path: Path) -> Optional[Path]:
        """Convert the current video to `dest_path` (e.g. .mpeg -> .mp4, .mkv, .webm, .gif) in the background."""
        if self._current_path is None:
            return None
        from .video_tools import _ConvertVideoWorker

        dest = Path(dest_path).expanduser().resolve()
        dest.parent.mkdir(parents=True, exist_ok=True)
        dur_s = (self.player.duration() / 1000.0) if self.player.duration() > 0 else None
        job = _ConvertVideoWorker(
            self._current_path,
            dest,
            source_duration_sec=dur_s,
        )
        if not self._start_job(
            job,
            self.videoConvertCompleted.emit,
            lambda err: QMessageBox.warning(self, "Video Conversion Error", err),
        ):
            return None
        return dest

    def stop(self) -> None:
        self.banner.setVisible(False)
        self.clear_trim()
        self.set_color_scaling(0, 0)
        self.reset_zoom()
        self._vol_wheel_accum = 0
        self.player.stop()
        self.player.setSource(QUrl())

    def set_slideshow_mode(self, active: bool) -> None:
        self._in_slideshow = active
        if active and self.player.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
            self.player.play()

    def toggle_play_pause(self) -> None:
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.player.pause()
        else:
            self.player.play()

    def seek_relative_ms(self, delta_ms: int) -> Optional[int]:
        dur = self.player.duration()
        if dur <= 0:
            return None
        new_pos = max(0, min(dur, self.player.position() + delta_ms))
        self.player.setPosition(new_pos)
        delta_s = delta_ms // 1000
        arrow = "⏩" if delta_ms >= 0 else "⏪"
        sign = "+" if delta_s >= 0 else ""
        self.show_osd(f"{arrow} {_format_ms(new_pos)} ({sign}{delta_s}s)", 1200)
        return new_pos

    def toggle_mute(self) -> None:
        self.set_muted(not self.audio.isMuted())
        self.show_osd("🔇 Muted" if self.audio.isMuted() else f"🔊 {self.volume}%", 1200)

    def set_muted(self, muted: bool) -> None:
        self.audio.setMuted(muted)
        self.mute_btn.setText("🔇" if muted else "🔊")

    @property
    def volume(self) -> int:
        return self.volume_slider.value()

    def set_volume(self, value: int) -> None:
        self.volume_slider.setValue(max(0, min(100, int(value))))

    def step_volume(self, delta: int) -> int:
        """Adjust volume by `delta` percentage points (clamped 0..100), unmuting on positive steps."""
        if delta > 0 and self.audio.isMuted():
            self.set_muted(False)
        new_val = max(0, min(100, self.volume + int(delta)))
        self.set_volume(new_val)
        if new_val == 0 and not self.audio.isMuted():
            self.mute_btn.setText("🔇")
        elif new_val > 0 and not self.audio.isMuted():
            self.mute_btn.setText("🔊")
        self.volumeStepped.emit(new_val, self.audio.isMuted())
        self.show_osd("🔇 0%" if new_val == 0 or self.audio.isMuted() else f"🔊 {new_val}%", 1200)
        return new_val

    def _on_volume_changed(self, value: int) -> None:
        self.audio.setVolume(value / 100.0)
        if value > 0 and self.audio.isMuted():
            self.audio.setMuted(False)
            self.mute_btn.setText("🔊")
        elif value == 0 and not self.audio.isMuted():
            self.mute_btn.setText("🔇")
        elif value > 0 and not self.audio.isMuted():
            self.mute_btn.setText("🔊")

    def _on_video_wheel(self, delta: int, ctrl: bool, pos: QPointF) -> None:
        if ctrl:
            if delta > 0:
                self.zoom_in(1.18, anchor=pos)
            else:
                self.zoom_out(1.18, anchor=pos)
            return
        self._vol_wheel_accum += delta
        step = 0
        while abs(self._vol_wheel_accum) >= 120:
            if self._vol_wheel_accum > 0:
                step += 5
                self._vol_wheel_accum -= 120
            else:
                step -= 5
                self._vol_wheel_accum += 120
        if step != 0:
            self.step_volume(step)

    @property
    def zoom_factor(self) -> float:
        return self.adjusted_view.zoom

    @property
    def is_zoomed(self) -> bool:
        return self.adjusted_view.zoom > 1.0

    @property
    def color_adjusting(self) -> bool:
        return self._color_active

    @property
    def _using_custom_view(self) -> bool:
        return self.video_stack.currentWidget() is self.adjusted_view

    def _sync_video_output(self) -> None:
        if self._is_audio_only:
            return
        needs_custom = self._color_active or self.is_zoomed
        if needs_custom and not self._using_custom_view:
            paused_frame = self.video_widget.videoSink().videoFrame()
            self.player.setVideoSink(self.adjusted_view.sink)
            self.video_stack.setCurrentWidget(self.adjusted_view)
            self.adjusted_view.show_frame(paused_frame)
        elif not needs_custom and self._using_custom_view:
            self.player.setVideoOutput(self.video_widget)
            self.video_stack.setCurrentWidget(self.video_widget)
            self.adjusted_view.clear()

    def set_zoom(self, zoom: float, anchor: Optional[QPointF] = None) -> float:
        old_zoom = self.adjusted_view.zoom
        new_zoom = self.adjusted_view.set_zoom(zoom, anchor=anchor)
        self._sync_video_output()
        if abs(new_zoom - old_zoom) > 1e-4:
            self.zoomChanged.emit(new_zoom)
            self.show_osd("🔍 100%" if new_zoom <= 1.001 else f"🔍 {int(round(new_zoom * 100))}%", 1200)
        return new_zoom

    def zoom_in(self, factor: float = 1.25, anchor: Optional[QPointF] = None) -> float:
        return self.set_zoom(self.adjusted_view.zoom * factor, anchor=anchor)

    def zoom_out(self, factor: float = 1.25, anchor: Optional[QPointF] = None) -> float:
        return self.set_zoom(self.adjusted_view.zoom / factor, anchor=anchor)

    def reset_zoom(self) -> None:
        self.set_zoom(1.0)

    def set_color_scaling(self, brightness: int, contrast: int) -> None:
        """Apply brightness/contrast to live playback (0, 0 returns to the hardware video path when unzoomed)."""
        active = brightness != 0 or contrast != 0
        self._color_active = active
        self.adjusted_view.set_lut(color_lut(brightness, contrast) if active else None)
        self._sync_video_output()

    def grab_current_frame(self) -> Optional[QImage]:
        """Extract the current video frame as a high-resolution QImage."""
        try:
            sink = self.adjusted_view.sink if self._using_custom_view else self.video_widget.videoSink()
            if sink:
                frame = sink.videoFrame()
                if frame.isValid():
                    img = frame.toImage()
                    if not img.isNull():
                        return img
        except Exception:
            pass

        cur = self._current_path
        if not cur or not cur.exists():
            return None
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            return None
        try:
            pos_sec = max(0.0, self.player.position() / 1000.0)
            cmd = [
                ffmpeg,
                "-ss",
                str(pos_sec),
                "-i",
                str(cur),
                "-vframes",
                "1",
                "-f",
                "image2pipe",
                "-vcodec",
                "png",
                "-",
            ]
            res = subprocess.run(cmd, capture_output=True, timeout=2.5, **no_window())
            if res.returncode == 0 and res.stdout:
                img = QImage()
                if img.loadFromData(res.stdout):
                    return img
        except Exception:
            pass
        return None

    def step_speed(self, direction: int) -> float:
        """Next faster (+1) / slower (-1) playback speed; returns the new rate."""
        index = max(0, min(self.speed_combo.count() - 1, self.speed_combo.currentIndex() + direction))
        self.speed_combo.setCurrentIndex(index)
        return float(self.speed_combo.itemData(index))

    def step_frame(self, direction: int) -> None:
        """Pause and move one frame forward (+1) or back (-1)."""
        self.player.pause()
        fps = self.player.metaData().value(QMediaMetaData.Key.VideoFrameRate)
        try:
            frame_ms = 1000.0 / float(fps) if fps and float(fps) > 0 else 1000.0 / 30
        except (TypeError, ValueError):
            frame_ms = 1000.0 / 30
        new_pos = self.player.position() + direction * max(1, round(frame_ms))
        dur = self.player.duration()
        self.player.setPosition(max(0, min(dur, new_pos) if dur > 0 else new_pos))

    def _on_speed_changed(self, index: int) -> None:
        rate = self.speed_combo.itemData(index)
        if rate:
            self.player.setPlaybackRate(float(rate))
            self.show_osd(f"⏩ {float(rate):g}x", 1200)

    def _on_slider_pressed(self) -> None:
        self._slider_dragging = True
        self.player.setPosition(self.seek_slider.value())
        dur = self.player.duration()
        self._refresh_time_label(self.seek_slider.value(), dur)

    def _on_slider_released(self) -> None:
        self._slider_dragging = False
        self.player.setPosition(self.seek_slider.value())

    def _on_slider_moved(self, pos: int) -> None:
        dur = self.player.duration()
        self._refresh_time_label(pos, dur)

    def _on_position_changed(self, pos: int) -> None:
        if self.ab_loop and self.has_trim_points() and not self._slider_dragging:
            dur = self.player.duration()
            start_ms = self.trim_in_ms if self.trim_in_ms is not None else 0
            end_ms = self.trim_out_ms if self.trim_out_ms is not None else dur
            if end_ms > start_ms and (pos >= end_ms or pos < start_ms - 300):
                self.player.setPosition(start_ms)
                return
        if not self._slider_dragging:
            self.seek_slider.setValue(pos)
            dur = self.player.duration()
            self._refresh_time_label(pos, dur)
        self._update_subtitle_overlay(pos)

    def _on_duration_changed(self, dur: int) -> None:
        self.seek_slider.setRange(0, dur)
        pos = self.player.position()
        self._refresh_time_label(pos, dur)

    def _on_state_changed(self, state: QMediaPlayer.PlaybackState) -> None:
        if state == QMediaPlayer.PlaybackState.PlayingState:
            self.play_btn.setText("⏸ Pause")
        else:
            self.play_btn.setText("▶ Play")

    def _on_media_status_changed(self, status: QMediaPlayer.MediaStatus) -> None:
        if status == QMediaPlayer.MediaStatus.EndOfMedia:
            if self.ab_loop and self.has_trim_points():
                self.player.setPosition(self.trim_in_ms or 0)
                self.player.play()
            elif self._in_slideshow:
                self._emit_finished_once()
            elif self.loop:
                self.player.setPosition(0)
                self.player.play()
        elif status == QMediaPlayer.MediaStatus.InvalidMedia:
            # Never loop on a file that can't be played: replaying it fails again forever.
            if self._in_slideshow:
                self._emit_finished_once()

    def _on_player_error(self, error: QMediaPlayer.Error, error_string: str) -> None:
        name = self._current_path.name if self._current_path else "video"
        self.playbackFailed.emit(f"Can't play {name}: {error_string or 'unsupported or damaged file'}")
        if self._in_slideshow:
            self._emit_finished_once()

    def _emit_finished_once(self) -> None:
        # A broken file reports both InvalidMedia and errorOccurred; advance the slideshow only once.
        if not self._finished_emitted:
            self._finished_emitted = True
            self.videoFinished.emit()
