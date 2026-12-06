"""Fast image loading, background preloading cache, and non-destructive rotate/flip/crop operations."""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
import importlib.util
import io
import math
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
from typing import Any, List, Optional, Tuple

from PySide6.QtCore import QBuffer, QIODevice, QObject, QPointF, QRect, QRectF, QRunnable, QSize, QStandardPaths, QThreadPool, Qt, Signal
from PySide6.QtGui import QColor, QFont, QImage, QImageReader, QImageWriter, QPainter, QPainterPath, QPen, QPolygonF, QTransform

from .formatting import human_size
from .proc import no_window

_PIL_LOADED = False
Image: Any = None
ImageFilter: Any = None
ImageOps: Any = None
JpegImagePlugin: Any = None


_HEIF_EXTENSIONS = frozenset({".heic", ".heif", ".hif"})


def _ensure_pil() -> None:
    """Lazy-import Pillow and register pillow-heif on first use so photo launches skip ~35ms of boot cost."""
    global _PIL_LOADED, Image, ImageFilter, ImageOps, JpegImagePlugin
    if _PIL_LOADED:
        return
    from PIL import (
        Image as _Image,
        ImageFilter as _ImageFilter,
        ImageOps as _ImageOps,
        JpegImagePlugin as _JpegImagePlugin,
    )

    Image = _Image
    ImageFilter = _ImageFilter
    ImageOps = _ImageOps
    JpegImagePlugin = _JpegImagePlugin
    _PIL_LOADED = True
    try:
        import pillow_heif  # type: ignore[import-not-found]

        pillow_heif.register_heif_opener()
    except Exception:
        pass


def describe_load_failure(path: Path | str) -> str:
    """Human-readable reason an image couldn't be decoded, for the canvas message."""
    p = Path(path)
    try:
        size = p.stat().st_size
    except OSError as exc:
        return f"The file can't be read: {exc.strerror or exc}."
    if size == 0:
        return "The file is empty (0 bytes)."
    ext = p.suffix.lower()
    if ext in _HEIF_EXTENSIONS:
        if importlib.util.find_spec("pillow_heif") is None:
            return (
                "HEIC/HEIF images need the 'pillow-heif' package.\n"
                "Reinstall HakuView or run:  pip install pillow-heif"
            )
    _ensure_pil()
    try:
        with Image.open(p) as im:
            im.load()
    except Exception as exc:
        detail = str(exc).strip() or type(exc).__name__
        if "cannot identify image file" in detail:
            return "This doesn't look like a valid image (unknown format or corrupted file)."
        return f"The image is damaged or unsupported: {detail}"
    return "The image could not be decoded."


def load_qimage_fast(path: Path | str) -> Optional[QImage]:
    """Load a QImage rapidly using Qt's native C++ QImageReader with Pillow fallback."""
    file_path = str(path)
    reader = QImageReader(file_path)
    reader.setAutoTransform(True)  # Respect EXIF orientation tags automatically
    image = reader.read()
    if not image.isNull():
        return image

    # Fallback to Pillow for exotic formats (e.g. certain TIFF/WebP/AVIF/HEIC/ICO files)
    _ensure_pil()
    try:
        with Image.open(file_path) as pil_img:
            pil_img = ImageOps.exif_transpose(pil_img)
            if pil_img.mode not in ("RGB", "RGBA"):
                pil_img = pil_img.convert("RGBA" if "A" in pil_img.getbands() else "RGB")
            data = pil_img.tobytes("raw", pil_img.mode)
            fmt = (
                QImage.Format.Format_RGBA8888
                if pil_img.mode == "RGBA"
                else QImage.Format.Format_RGB888
            )
            bytes_per_line = pil_img.width * (4 if pil_img.mode == "RGBA" else 3)
            qimg = QImage(data, pil_img.width, pil_img.height, bytes_per_line, fmt)
            return qimg.copy()  # Detach from temporary buffer
    except Exception:
        return None


_ANIMATABLE_EXTENSIONS = frozenset({".gif", ".webp", ".apng"})


def is_animated_image(path: Path | str) -> bool:
    """True if the file holds more than one frame (animated GIF / WebP / APNG)."""
    if Path(path).suffix.lower() not in _ANIMATABLE_EXTENSIONS:
        return False
    reader = QImageReader(str(path))
    return reader.supportsAnimation() and reader.imageCount() > 1


def rotate_qimage(image: QImage, degrees: int) -> QImage:
    """Rotate a QImage by 90, -90, or 180 degrees."""
    transform = QTransform()
    transform.rotate(degrees)
    return image.transformed(transform, Qt.TransformationMode.SmoothTransformation)


def flip_qimage(image: QImage, horizontal: bool = False, vertical: bool = False) -> QImage:
    """Flip a QImage horizontally and/or vertically."""
    if not (horizontal or vertical):
        return image
    if not hasattr(image, "flipped"):  # Qt < 6.9 only has the (now deprecated) mirrored()
        return image.mirrored(horizontal, vertical)
    if horizontal and vertical:
        return image.flipped(Qt.Orientation.Horizontal | Qt.Orientation.Vertical)
    return image.flipped(Qt.Orientation.Horizontal if horizontal else Qt.Orientation.Vertical)


def crop_qimage(image: QImage, rect: QRect) -> QImage:
    """Crop a QImage to a bounded rectangle inside the image dimensions."""
    bounded = rect.intersected(image.rect())
    if bounded.isEmpty() or bounded.width() < 2 or bounded.height() < 2:
        return image
    return image.copy(bounded)


def paint_overlay_on_painter(
    painter: QPainter,
    overlay: QImage,
    target_rect: QRectF,
    *,
    opacity: int = 255,
    rounded_pct: int = 0,
    border: bool = False,
) -> None:
    """Paint `overlay` inside `target_rect` with optional opacity, rounded corners, and photo frame + shadow."""
    if overlay is None or overlay.isNull() or target_rect.isEmpty():
        return
    alpha = max(0, min(255, int(opacity))) / 255.0
    if alpha <= 0.0:
        return

    min_side = min(target_rect.width(), target_rect.height())
    radius = min_side * (max(0, min(50, int(rounded_pct))) / 100.0)

    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)

    if border:
        shadow_off = max(2.0, min_side * 0.022)
        shadow_rect = target_rect.translated(shadow_off, shadow_off)
        painter.setOpacity(alpha * 0.55)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(0, 0, 0, 180))
        if radius > 0.5:
            painter.drawRoundedRect(shadow_rect, radius, radius)
        else:
            painter.drawRect(shadow_rect)

    painter.setOpacity(alpha)
    if radius > 0.5:
        clip = QPainterPath()
        clip.addRoundedRect(target_rect, radius, radius)
        painter.save()
        painter.setClipPath(clip)
        painter.drawImage(target_rect, overlay, QRectF(overlay.rect()))
        painter.restore()
    else:
        painter.drawImage(target_rect, overlay, QRectF(overlay.rect()))

    if border:
        pen_w = max(1.5, min_side * 0.012)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor(255, 255, 255, 235), pen_w))
        if radius > 0.5:
            painter.drawRoundedRect(target_rect, radius, radius)
        else:
            painter.drawRect(target_rect)

    painter.restore()


def composite_overlay_image(
    base: QImage,
    overlay: QImage,
    rect: QRect,
    *,
    opacity: int = 255,
    rounded_pct: int = 0,
    border: bool = False,
) -> QImage:
    """Return a copy of `base` with `overlay` stamped onto `rect`."""
    if base is None or base.isNull() or overlay is None or overlay.isNull() or rect.isEmpty():
        return base
    out = base.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
    painter = QPainter(out)
    paint_overlay_on_painter(
        painter,
        overlay,
        QRectF(rect),
        opacity=opacity,
        rounded_pct=rounded_pct,
        border=border,
    )
    painter.end()
    if base.format() in (QImage.Format.Format_RGB32, QImage.Format.Format_ARGB32):
        return out.convertToFormat(base.format())
    return out


def stitch_images(base: QImage, other: QImage, direction: str = "horizontal") -> QImage:
    """Stitch `other` next to (`horizontal`) or below (`vertical`) `base`, matching edge length."""
    if base is None or base.isNull() or other is None or other.isNull():
        return base
    bw, bh = base.width(), base.height()
    ow, oh = max(1, other.width()), max(1, other.height())
    if direction == "vertical":
        new_ow = bw
        new_oh = max(1, round(oh * (bw / ow)))
        scaled = other.scaled(QSize(new_ow, new_oh), Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
        canvas = QImage(bw, bh + new_oh, QImage.Format.Format_ARGB32_Premultiplied)
        canvas.fill(Qt.GlobalColor.transparent)
        painter = QPainter(canvas)
        painter.drawImage(0, 0, base)
        painter.drawImage(0, bh, scaled)
        painter.end()
    else:
        new_oh = bh
        new_ow = max(1, round(ow * (bh / oh)))
        scaled = other.scaled(QSize(new_ow, new_oh), Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
        canvas = QImage(bw + new_ow, bh, QImage.Format.Format_ARGB32_Premultiplied)
        canvas.fill(Qt.GlobalColor.transparent)
        painter = QPainter(canvas)
        painter.drawImage(0, 0, base)
        painter.drawImage(bw, 0, scaled)
        painter.end()
    if base.format() in (QImage.Format.Format_RGB32, QImage.Format.Format_ARGB32):
        return canvas.convertToFormat(base.format())
    return canvas


@dataclass
class DrawStroke:
    """A single freehand or geometric annotation stroke in image pixel coordinates."""

    tool: str = "pen"  # "pen", "highlighter", "arrow", "rect", "ellipse", "line", "step", "loupe", "spotlight"
    color: str = "#ef4444"
    size: int = 6
    points: List[QPointF] = field(default_factory=list)
    label: str = ""


def render_draw_stroke(
    painter: QPainter,
    stroke: DrawStroke,
    *,
    scale: float = 1.0,
    offset: QPointF = QPointF(0.0, 0.0),
    source_image: Optional[QImage] = None,
    canvas_bounds: Optional[QRectF] = None,
) -> None:
    """Render `stroke` onto `painter`, optionally mapped from image pixels via `offset + pt * scale`."""
    if not stroke.points:
        return

    def _map(pt: QPointF) -> QPointF:
        return QPointF(offset.x() + pt.x() * scale, offset.y() + pt.y() * scale)

    pts = [_map(p) for p in stroke.points]
    c = QColor(stroke.color) if QColor(stroke.color).isValid() else QColor("#ef4444")
    pen_w = max(1.5, float(stroke.size) * scale)

    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

    if stroke.tool == "highlighter":
        c.setAlpha(95)
        pen = QPen(c, pen_w * 2.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        if len(pts) == 1:
            painter.drawPoint(pts[0])
        else:
            path = QPainterPath(pts[0])
            for p in pts[1:]:
                path.lineTo(p)
            painter.drawPath(path)

    elif stroke.tool == "pen":
        pen = QPen(c, pen_w, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        if len(pts) == 1:
            painter.setBrush(c)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawEllipse(pts[0], pen_w / 2.0, pen_w / 2.0)
        else:
            path = QPainterPath(pts[0])
            for p in pts[1:]:
                path.lineTo(p)
            painter.drawPath(path)

    elif stroke.tool == "line":
        p0, p1 = pts[0], pts[-1]
        pen = QPen(c, pen_w, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.drawLine(p0, p1)

    elif stroke.tool == "arrow":
        p0, p1 = pts[0], pts[-1]
        dx = p1.x() - p0.x()
        dy = p1.y() - p0.y()
        length = math.hypot(dx, dy)
        pen = QPen(c, pen_w, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        if length < 2.0:
            painter.drawPoint(p0)
        else:
            head_len = max(12.0 * scale, min(length * 0.65, pen_w * 3.6))
            head_angle = math.radians(28.0)
            angle = math.atan2(dy, dx)
            # Draw shaft slightly inset so it doesn't poke through the arrowhead tip
            shaft_end = QPointF(
                p1.x() - math.cos(angle) * (head_len * 0.55),
                p1.y() - math.sin(angle) * (head_len * 0.55),
            )
            painter.drawLine(p0, shaft_end)
            left_wing = QPointF(
                p1.x() - head_len * math.cos(angle - head_angle),
                p1.y() - head_len * math.sin(angle - head_angle),
            )
            right_wing = QPointF(
                p1.x() - head_len * math.cos(angle + head_angle),
                p1.y() - head_len * math.sin(angle + head_angle),
            )
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(c)
            painter.drawPolygon(QPolygonF([p1, left_wing, right_wing]))

    elif stroke.tool in ("rect", "ellipse"):
        p0, p1 = pts[0], pts[-1]
        rect = QRectF(
            min(p0.x(), p1.x()),
            min(p0.y(), p1.y()),
            abs(p1.x() - p0.x()),
            abs(p1.y() - p0.y()),
        )
        pen = QPen(c, pen_w, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        if stroke.tool == "ellipse":
            painter.drawEllipse(rect)
        else:
            rad = min(rect.width(), rect.height()) * 0.08
            painter.drawRoundedRect(rect, rad, rad)

    elif stroke.tool == "step":
        center = pts[-1]
        radius = max(13.0 * scale, pen_w * 2.1)
        # Drop shadow
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(0, 0, 0, 125))
        painter.drawEllipse(QPointF(center.x() + 1.5 * scale, center.y() + 2.0 * scale), radius, radius)
        # Colored badge + crisp white border
        painter.setBrush(c)
        painter.setPen(QPen(QColor(255, 255, 255, 240), max(1.6, 2.2 * scale)))
        painter.drawEllipse(center, radius, radius)
        # High-contrast bold number
        luma = 0.299 * c.red() + 0.587 * c.green() + 0.114 * c.blue()
        painter.setPen(QColor("#0f172a" if luma > 165 else "#ffffff"))
        font = QFont("Sans Serif")
        font.setPixelSize(max(10, int(round(radius * 1.18))))
        font.setBold(True)
        painter.setFont(font)
        text_rect = QRectF(center.x() - radius, center.y() - radius, radius * 2.0, radius * 2.0)
        painter.drawText(text_rect, Qt.AlignmentFlag.AlignCenter, stroke.label or "1")

    elif stroke.tool == "loupe":
        p0, p1 = pts[0], pts[-1]
        dist = math.hypot(p1.x() - p0.x(), p1.y() - p0.y())
        radius = max(34.0 * scale, dist if dist >= 8.0 * scale else 54.0 * scale)
        lens_rect = QRectF(p0.x() - radius, p0.y() - radius, radius * 2.0, radius * 2.0)
        # Subtle lens shadow
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(0, 0, 0, 125))
        painter.drawEllipse(lens_rect.translated(2.0 * scale, 3.0 * scale))
        if source_image is not None and not source_image.isNull():
            img_center = stroke.points[0]
            img_radius = radius / max(1e-4, scale)
            half_src = max(2.0, img_radius / 2.0)  # 2x magnification
            src_rect = QRectF(
                img_center.x() - half_src,
                img_center.y() - half_src,
                half_src * 2.0,
                half_src * 2.0,
            )
            clip = QPainterPath()
            clip.addEllipse(lens_rect)
            painter.save()
            painter.setClipPath(clip)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            painter.fillRect(lens_rect, QColor(15, 23, 42))
            painter.drawImage(lens_rect, source_image, src_rect)
            painter.restore()
        # Outer white halo + inner colored lens ring
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor(255, 255, 255, 230), max(2.0, pen_w * 0.85)))
        painter.drawEllipse(lens_rect)
        painter.setPen(QPen(c, max(1.5, pen_w * 0.55)))
        painter.drawEllipse(lens_rect.adjusted(1.5, 1.5, -1.5, -1.5))

    elif stroke.tool == "spotlight":
        p0, p1 = pts[0], pts[-1]
        w = abs(p1.x() - p0.x())
        h = abs(p1.y() - p0.y())
        if w < 8.0 * scale and h < 8.0 * scale:
            spot_rect = QRectF(p0.x() - 48.0 * scale, p0.y() - 32.0 * scale, 96.0 * scale, 64.0 * scale)
        else:
            spot_rect = QRectF(min(p0.x(), p1.x()), min(p0.y(), p1.y()), max(8.0, w), max(8.0, h))
        rad = min(spot_rect.width(), spot_rect.height()) * 0.14
        if canvas_bounds is not None and not canvas_bounds.isEmpty():
            outer = QPainterPath()
            outer.addRect(canvas_bounds)
            inner = QPainterPath()
            inner.addRoundedRect(spot_rect, rad, rad)
            painter.fillPath(outer.subtracted(inner), QColor(0, 0, 0, 145))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(c, max(1.8, pen_w * 0.75)))
        painter.drawRoundedRect(spot_rect, rad, rad)

    painter.restore()


def apply_draw_strokes(base: QImage, strokes: List[DrawStroke]) -> QImage:
    """Return a copy of `base` with all `strokes` rendered onto it."""
    if base is None or base.isNull() or not strokes:
        return base
    out = base.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
    bounds = QRectF(0.0, 0.0, float(out.width()), float(out.height()))
    painter = QPainter(out)
    for s in strokes:
        snap = out.copy() if s.tool == "loupe" else base
        render_draw_stroke(
            painter,
            s,
            scale=1.0,
            offset=QPointF(0.0, 0.0),
            source_image=snap,
            canvas_bounds=bounds,
        )
    painter.end()
    if base.format() in (QImage.Format.Format_RGB32, QImage.Format.Format_ARGB32):
        return out.convertToFormat(base.format())
    return out


def resize_qimage(
    image: QImage,
    width: int,
    height: int,
    *,
    mode: str = "scale",
    resample: str = "lanczos",
    bg_color: str = "#0f172a",
    blur_sigma: int = 28,
) -> QImage:
    """Resize or reframe `image` to `(width, height)`.

    Modes:
    - "scale": Direct resample to `(width, height)` using `resample` ("lanczos", "bilinear", "nearest").
    - "pad_blur": Aspect-fit inside `(width, height)` over a Gaussian-blurred + dominant-tinted backdrop.
    - "pad_solid": Aspect-fit inside `(width, height)` over a solid `bg_color` canvas.
    - "crop_fill": Aspect-expand to cover `(width, height)` and center-crop.
    """
    if image is None or image.isNull():
        return image
    tw = max(1, int(width))
    th = max(1, int(height))
    pil_src = _qimage_to_pil(image)

    resample_map = {
        "lanczos": Image.Resampling.LANCZOS,
        "bilinear": Image.Resampling.BILINEAR,
        "nearest": Image.Resampling.NEAREST,
    }
    pil_filter = resample_map.get(resample, Image.Resampling.LANCZOS)

    if mode == "scale":
        resized = pil_src.resize((tw, th), resample=pil_filter)
    elif mode == "crop_fill":
        src_w, src_h = max(1, pil_src.width), max(1, pil_src.height)
        scale = max(tw / src_w, th / src_h)
        sw = max(tw, int(round(src_w * scale)))
        sh = max(th, int(round(src_h * scale)))
        scaled = pil_src.resize((sw, sh), resample=pil_filter)
        left = max(0, (sw - tw) // 2)
        top = max(0, (sh - th) // 2)
        resized = scaled.crop((left, top, left + tw, top + th))
    elif mode in ("pad_blur", "pad_solid"):
        src_w, src_h = max(1, pil_src.width), max(1, pil_src.height)
        fit_scale = min(tw / src_w, th / src_h)
        fw = max(1, min(tw, int(round(src_w * fit_scale))))
        fh = max(1, min(th, int(round(src_h * fit_scale))))
        fg = pil_src.resize((fw, fh), resample=pil_filter)

        qc = QColor(bg_color) if QColor(bg_color).isValid() else QColor("#0f172a")
        if mode == "pad_solid":
            bg = Image.new("RGBA", (tw, th), (qc.red(), qc.green(), qc.blue(), 255))
        else:
            # CapCut-style blurred cover backdrop tinted with bg_color
            cov_scale = max(tw / src_w, th / src_h)
            cw = max(tw, int(round(src_w * cov_scale)))
            ch = max(th, int(round(src_h * cov_scale)))
            bg_cov = pil_src.convert("RGB").resize((cw, ch), resample=Image.Resampling.BILINEAR)
            bx = max(0, (cw - tw) // 2)
            by = max(0, (ch - th) // 2)
            bg_crop = bg_cov.crop((bx, by, bx + tw, by + th))
            sigma = max(4, min(80, int(blur_sigma)))
            blurred = bg_crop.filter(ImageFilter.GaussianBlur(radius=sigma * 0.45))
            tint = Image.new("RGB", (tw, th), (qc.red(), qc.green(), qc.blue()))
            bg = Image.blend(blurred, tint, alpha=0.28).convert("RGBA")

        ox = (tw - fw) // 2
        oy = (th - fh) // 2
        bg.paste(fg, (ox, oy), fg)
        resized = bg
    else:
        resized = pil_src.resize((tw, th), resample=pil_filter)

    rgba_bytes = resized.convert("RGBA").tobytes("raw", "RGBA")
    out = QImage(rgba_bytes, tw, th, tw * 4, QImage.Format.Format_RGBA8888).copy()
    if image.format() in (QImage.Format.Format_RGB32, QImage.Format.Format_ARGB32):
        return out.convertToFormat(image.format())
    return out


def save_qimage_atomic(image: QImage, target_path: Path | str, quality: int = 95) -> None:
    """Atomically write QImage to disk so a crash or interruption never corrupts the file."""
    dest = Path(target_path).expanduser().resolve()
    dest.parent.mkdir(parents=True, exist_ok=True)
    suffix = dest.suffix if dest.suffix else ".png"

    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.stem}_tmp_", suffix=suffix, dir=str(dest.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)

    try:
        writer = QImageWriter(str(tmp_path))
        if quality >= 0:
            writer.setQuality(quality)
        ok = writer.write(image)
        if not ok:
            # Fallback to Pillow writer
            _ensure_pil()
            buffer_img = image.convertToFormat(QImage.Format.Format_RGBA8888)
            ptr = buffer_img.constBits()
            pil_img = Image.frombuffer(
                "RGBA",
                (buffer_img.width(), buffer_img.height()),
                bytes(ptr),
                "raw",
                "RGBA",
                0,
                1,
            )
            ext_lower = suffix.lower()
            if ext_lower in (".jpg", ".jpeg", ".bmp"):
                pil_img = pil_img.convert("RGB")
            elif ext_lower in _HEIF_EXTENSIONS and not image.hasAlphaChannel():
                pil_img = pil_img.convert("RGB")
            save_kwargs: dict[str, Any] = {"quality": quality}
            if ext_lower in _HEIF_EXTENSIONS:
                save_kwargs["format"] = "HEIF"
            pil_img.save(str(tmp_path), **save_kwargs)

        # Preserve original file permissions if overwriting
        if dest.exists():
            try:
                st = dest.stat()
                os.chmod(tmp_path, st.st_mode)
            except OSError:
                pass

        os.replace(str(tmp_path), str(dest))
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def _qimage_to_pil(image: QImage) -> Image.Image:
    """Convert a QImage into a detached Pillow RGBA Image."""
    _ensure_pil()
    rgba = image.convertToFormat(QImage.Format.Format_RGBA8888)
    width, height = rgba.width(), rgba.height()
    bpl = rgba.bytesPerLine()
    raw = bytes(rgba.constBits())
    pil_img = Image.frombuffer("RGBA", (width, height), raw, "raw", "RGBA", bpl, 1).copy()
    return pil_img


def _pil_to_qimage(pil_img: Image.Image) -> QImage:
    """Convert a Pillow Image into a detached ARGB32 QImage."""
    rgba = pil_img.convert("RGBA")
    w, h = rgba.size
    raw = rgba.tobytes("raw", "RGBA")
    qimg = QImage(raw, w, h, w * 4, QImage.Format.Format_RGBA8888)
    return qimg.copy().convertToFormat(QImage.Format.Format_ARGB32)


def apply_quick_filter(image: QImage, filter_name: str) -> QImage:
    """Apply a 1-click non-destructive filter ('grayscale', 'invert', 'sharpen', 'auto_levels', 'sepia')."""
    if image is None or image.isNull():
        return image
    kind = filter_name.strip().lower()
    pil_rgba = _qimage_to_pil(image)
    r, g, b, a = pil_rgba.split()
    rgb = Image.merge("RGB", (r, g, b))

    if kind == "grayscale":
        gray = ImageOps.grayscale(rgb)
        out_rgb = Image.merge("RGB", (gray, gray, gray))
    elif kind == "invert":
        out_rgb = ImageOps.invert(rgb)
    elif kind == "sharpen":
        out_rgb = rgb.filter(ImageFilter.UnsharpMask(radius=1.6, percent=145, threshold=2))
    elif kind == "auto_levels":
        out_rgb = ImageOps.autocontrast(rgb, cutoff=1)
    elif kind == "sepia":
        gray = ImageOps.grayscale(rgb)
        sepia_lut: List[int] = []
        r_lut = [min(255, int(v * 1.08 + 22)) for v in range(256)]
        g_lut = [min(255, int(v * 0.92 + 10)) for v in range(256)]
        b_lut = [min(255, int(v * 0.74)) for v in range(256)]
        sepia_lut.extend(r_lut + g_lut + b_lut)
        out_rgb = Image.merge("RGB", (gray, gray, gray)).point(sepia_lut)
    elif kind == "doc_scan":
        from PIL import ImageChops

        gray = ImageOps.grayscale(rgb)
        w, h = max(1, gray.width), max(1, gray.height)
        # Estimate uneven paper illumination at 1/8th scale (ultra-fast C blur, < 5ms even on 12MP)
        small_bg = gray.resize((max(1, w // 8), max(1, h // 8)), Image.Resampling.BILINEAR)
        small_bg = small_bg.filter(ImageFilter.GaussianBlur(radius=6))
        bg = small_bg.resize((w, h), Image.Resampling.BILINEAR)
        # Normalize ink against local paper brightness: (255 - bg) + gray -> uniform bright background
        leveled = ImageChops.add(gray, ImageOps.invert(bg), scale=1.0, offset=10)
        stretched = ImageOps.autocontrast(leveled, cutoff=1)
        # Crisp white-paper + dark-ink S-curve LUT
        scan_lut: List[int] = []
        for v in range(256):
            if v >= 205:
                scan_lut.append(255)
            elif v <= 55:
                scan_lut.append(max(0, int(v * 0.45)))
            else:
                norm = (v - 55.0) / 150.0
                curved = int(round(25.0 + (norm ** 0.85) * 230.0))
                scan_lut.append(max(0, min(255, curved)))
        cleaned = stretched.point(scan_lut).filter(
            ImageFilter.UnsharpMask(radius=1.2, percent=135, threshold=3)
        )
        out_rgb = Image.merge("RGB", (cleaned, cleaned, cleaned))
    else:
        return image.copy()

    nr, ng, nb = out_rgb.split()
    return _pil_to_qimage(Image.merge("RGBA", (nr, ng, nb, a)))


def strip_image_metadata(doc: "ImageDocument", in_place: bool = False) -> Tuple[Path, int]:
    """Save a clean copy of `doc.current` with all EXIF, GPS, XMP & comment metadata stripped.

    Returns `(output_path, stripped_tag_count)`.
    """
    _ensure_pil()
    src_path = doc.path
    tag_count = 0
    try:
        with Image.open(src_path) as im:
            exif = im.getexif()
            tag_count += len(exif)
            # Count GPS or IFD sub-blocks if present
            for ifd_id in (0x8769, 0x8825, 0xA005):
                try:
                    tag_count += len(exif.get_ifd(ifd_id))
                except Exception:
                    pass
            for k in im.info:
                if k.lower() in ("exif", "xmp", "xml:com.adobe.xmp", "comment", "icc_profile"):
                    tag_count += 1
    except Exception:
        pass

    ext = src_path.suffix or ".png"
    target = src_path if in_place else _next_variant_path(src_path, "clean", ext)
    if ext.lower() in (".jpg", ".jpeg") and src_path.exists():
        save_jpeg_matching_source(doc.current, src_path, target)
    else:
        save_qimage_atomic(doc.current, target)
    return target, tag_count


def color_lut_params(brightness: int, contrast: int) -> Tuple[float, float]:
    """(contrast factor, brightness offset) for: out = clip(round(factor * (x - 128 + offset) + 128))."""
    c = max(-99, min(99, int(contrast))) * 2.55
    factor = (259.0 * (c + 255.0)) / (255.0 * (259.0 - c))
    return factor, float(brightness) * 1.28


def color_lut(brightness: int, contrast: int) -> List[int]:
    """256-entry lookup table for brightness (-100..100) and contrast (-100..100), 0 = neutral."""
    factor, offset = color_lut_params(brightness, contrast)
    return [max(0, min(255, int(round(factor * (x - 128.0 + offset) + 128.0)))) for x in range(256)]


_IDENTITY_LUT = list(range(256))


def apply_color_lut(image: QImage, lut: List[int]) -> QImage:
    """Map R, G and B through `lut` (alpha untouched). Fast enough for live video frames."""
    _ensure_pil()
    rgba = image.convertToFormat(QImage.Format.Format_RGBA8888)
    w, h = rgba.width(), rgba.height()
    pil_img = Image.frombuffer("RGBA", (w, h), rgba.constBits(), "raw", "RGBA", rgba.bytesPerLine(), 1)
    mapped = pil_img.point(lut * 3 + _IDENTITY_LUT)
    # Paste straight into the result QImage's memory: half the cost of tobytes() + QImage.copy().
    out = QImage(w, h, QImage.Format.Format_RGBA8888)
    target = Image.frombuffer("RGBA", (w, h), out.bits(), "raw", "RGBA", out.bytesPerLine(), 1)
    target.readonly = 0  # write into the buffer instead of copy-on-write
    target.paste(mapped)
    return out


def adjust_qimage_color(image: QImage, brightness: int, contrast: int) -> QImage:
    """Return `image` with brightness/contrast applied (the same image if both are 0)."""
    if brightness == 0 and contrast == 0:
        return image
    return apply_color_lut(image, color_lut(brightness, contrast))


def _next_variant_path(source_path: Path, tag: str, ext: str) -> Path:
    """Generate a unique variant filename in the same folder without overwriting existing files."""
    if not ext.startswith("."):
        ext = f".{ext}"
    parent = source_path.parent
    stem = source_path.stem
    candidate = parent / f"{stem}_{tag}{ext}"
    counter = 2
    while candidate.exists():
        candidate = parent / f"{stem}_{tag}_{counter}{ext}"
        counter += 1
    return candidate


def resolve_screencap_folder(home: Optional[Path | str] = None) -> Path:
    """Return the system's existing Screenshots folder if available, else create `$HOME/Pictures/Screencaps`."""
    if home is not None:
        base_home = Path(home)
        pictures_candidates = [base_home / "Pictures"]
    else:
        base_home = Path.home()
        pictures_candidates = []
        std_pic = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.PicturesLocation)
        if std_pic:
            pictures_candidates.append(Path(std_pic))
        xdg_pic = os.environ.get("XDG_PICTURES_DIR", "").strip().strip('"')
        if xdg_pic:
            pictures_candidates.append(Path(xdg_pic.replace("$HOME", str(base_home))))
        pictures_candidates.append(base_home / "Pictures")
        onedrive = os.environ.get("OneDrive", "").strip()
        if onedrive:
            pictures_candidates.append(Path(onedrive) / "Pictures")

    # 1. Use an existing default Screenshots folder if present
    seen: set[Path] = set()
    for pic_dir in pictures_candidates:
        for sub in ("Screenshots", "Screenshot"):
            cand = pic_dir / sub
            if cand not in seen:
                seen.add(cand)
                if cand.is_dir():
                    return cand
    home_screenshots = base_home / "Screenshots"
    if home_screenshots.is_dir():
        return home_screenshots

    # 2. Fallback: create $HOME/Pictures/Screencaps (or localized Pictures/Screencaps)
    if (base_home / "Pictures").is_dir() or home is not None:
        fallback = base_home / "Pictures" / "Screencaps"
    elif pictures_candidates and pictures_candidates[0].is_dir():
        fallback = pictures_candidates[0] / "Screencaps"
    else:
        fallback = base_home / "Pictures" / "Screencaps"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback


def next_deduped_paste_path(
    folder: Path | str,
    ext: str = ".png",
    *,
    prefix: str = "pasted",
    now: Optional[datetime] = None,
) -> Path:
    """Return a guaranteed non-existing file path `<folder>/<prefix>_YYYYMMDD_HHMMSS[_N].<ext>`."""
    target_dir = Path(folder)
    if not ext.startswith("."):
        ext = f".{ext}"
    ts = (now or datetime.now()).strftime("%Y%m%d_%H%M%S")
    candidate = target_dir / f"{prefix}_{ts}{ext}"
    counter = 2
    while candidate.exists():
        candidate = target_dir / f"{prefix}_{ts}_{counter}{ext}"
        counter += 1
    return candidate


class CompressionError(Exception):
    """A compression preset can't produce a useful variant; the message is user-facing."""


def _jpegtran_optimize(src_path: Path, out_path: Path) -> None:
    """Truly lossless JPEG re-pack (optimized Huffman tables + progressive), keeping metadata."""
    jpegtran = shutil.which("jpegtran")
    if not jpegtran:
        raise CompressionError(
            "Lossless JPEG optimization needs the 'jpegtran' tool, which isn't installed.\n\n"
            "Ubuntu/Debian:  sudo apt install libjpeg-turbo-progs\n"
            "Windows:  install libjpeg-turbo and add jpegtran to PATH.\n\n"
            "Re-encoding instead would lose quality, so no variant was saved."
        )
    # -copy all keeps EXIF (notably Orientation, so the variant isn't shown rotated).
    res = subprocess.run(
        [jpegtran, "-copy", "all", "-optimize", "-progressive", "-outfile", str(out_path), str(src_path)],
        check=False,
        capture_output=True,
        **no_window(),
    )
    if res.returncode != 0 or not out_path.exists():
        out_path.unlink(missing_ok=True)
        err = res.stderr.decode("utf-8", errors="replace").strip()[-300:]
        raise CompressionError(f"jpegtran failed:\n{err}")


def _save_jpeg_like_source(image: Image.Image, src_path: Optional[Path], out_target) -> None:
    """Encode `image` as JPEG with the same quantization tables/subsampling as `src_path`."""
    _ensure_pil()
    kwargs: dict = {"quality": 95}
    if src_path is not None:
        try:
            with Image.open(src_path) as src:
                if src.format == "JPEG":
                    kwargs = {"qtables": src.quantization}
                    sampling = JpegImagePlugin.get_sampling(src)
                    if sampling >= 0:
                        kwargs["subsampling"] = sampling
        except OSError:
            pass
    dest = str(out_target) if isinstance(out_target, Path) else out_target
    image.convert("RGB").save(dest, format="JPEG", optimize=True, progressive=True, **kwargs)


def encode_qimage_bytes(
    image: QImage,
    source_path: Optional[Path | str] = None,
    *,
    ext: Optional[str] = None,
    quality: int = -1,
) -> bytes:
    """Encode `image` in memory using the exact format/quality rules HakuView uses on save."""
    if image is None or image.isNull():
        return b""
    src = Path(source_path) if source_path is not None else None
    suffix = (ext or (src.suffix if src is not None else ".jpg") or ".png").lower()
    if not suffix.startswith("."):
        suffix = f".{suffix}"

    if suffix in (".jpg", ".jpeg"):
        pil_rgb = _qimage_to_pil(image).convert("RGB")
        buf = io.BytesIO()
        if quality > 0:
            q = max(1, min(100, int(quality)))
            pil_rgb.save(buf, format="JPEG", quality=q, optimize=True, progressive=True)
        else:
            _save_jpeg_like_source(pil_rgb, src if (src is not None and src.exists()) else None, buf)
        return buf.getvalue()

    if suffix == ".webp":
        pil_img = _qimage_to_pil(image)
        out_img = pil_img if image.hasAlphaChannel() else pil_img.convert("RGB")
        buf = io.BytesIO()
        q = max(1, min(100, int(quality))) if quality > 0 else 90
        out_img.save(buf, format="WEBP", quality=q, method=4)
        return buf.getvalue()

    if suffix in _HEIF_EXTENSIONS:
        pil_img = _qimage_to_pil(image)
        out_img = pil_img if image.hasAlphaChannel() else pil_img.convert("RGB")
        buf = io.BytesIO()
        q = max(1, min(100, int(quality))) if quality > 0 else 90
        out_img.save(buf, format="HEIF", quality=q)
        return buf.getvalue()

    qbuf = QBuffer()
    qbuf.open(QIODevice.OpenModeFlag.WriteOnly)
    fmt = suffix.lstrip(".").encode("ascii", errors="ignore") or b"png"
    writer = QImageWriter(qbuf, fmt)
    writer.setQuality(max(0, min(100, int(quality))) if quality >= 0 else 95)
    if writer.write(image):
        return bytes(qbuf.data())

    # Pillow fallback for exotic extensions
    pil_img = _qimage_to_pil(image)
    if suffix in (".bmp",):
        pil_img = pil_img.convert("RGB")
    buf = io.BytesIO()
    pil_img.save(buf, format=suffix.lstrip(".").upper() or "PNG")
    return buf.getvalue()


def estimate_encoded_size(
    image: QImage,
    source_path: Optional[Path | str] = None,
    *,
    ext: Optional[str] = None,
    quality: int = -1,
) -> int:
    """Return the exact encoded byte size of `image` when saved with `(ext, quality)`."""
    return len(encode_qimage_bytes(image, source_path=source_path, ext=ext, quality=quality))


def save_encoded_qimage_atomic(
    image: QImage,
    target_path: Path | str,
    *,
    source_path: Optional[Path | str] = None,
    quality: int = -1,
) -> int:
    """Atomically write `image` to `target_path` using `encode_qimage_bytes` so disk bytes match estimates."""
    dest = Path(target_path).expanduser().resolve()
    dest.parent.mkdir(parents=True, exist_ok=True)
    suffix = dest.suffix if dest.suffix else ".png"
    payload = encode_qimage_bytes(image, source_path=source_path, ext=suffix, quality=quality)

    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.stem}_tmp_", suffix=suffix, dir=str(dest.parent))
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        tmp_path.write_bytes(payload)
        if dest.exists():
            try:
                os.chmod(tmp_path, dest.stat().st_mode)
            except OSError:
                pass
        os.replace(str(tmp_path), str(dest))
        return len(payload)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


COMPRESSION_MODES = [
    ("Lossless (Auto)", "lossless"),
    ("Lossless WebP", "lossless_webp"),
    ("Smart Balanced (Q85)", "smart"),
    ("Compact WebP (Q80)", "webp_q80"),
]


def compress_image_as_variant(
    doc: "ImageDocument",
    mode: str = "lossless",
) -> Tuple[Path, int, int]:
    """Compress the current image and save it as a new variant file in the same directory.

    Returns:
        Tuple of (variant_path, original_size_bytes, new_size_bytes).
    """
    src_path = doc.path
    try:
        orig_bytes = src_path.stat().st_size
    except OSError:
        orig_bytes = 0

    orig_ext = src_path.suffix.lower() or ".png"
    pil_img = _qimage_to_pil(doc.current)
    has_alpha = doc.current.hasAlphaChannel()

    if mode == "lossless_webp":
        out_path = _next_variant_path(src_path, "lossless", ".webp")
        out_img = pil_img if has_alpha else pil_img.convert("RGB")
        out_img.save(str(out_path), format="WEBP", lossless=True, quality=100, method=6)

    elif mode == "webp_q80":
        out_path = _next_variant_path(src_path, "q80", ".webp")
        out_img = pil_img if has_alpha else pil_img.convert("RGB")
        out_img.save(str(out_path), format="WEBP", lossless=False, quality=80, method=6)

    elif mode == "smart":
        target_ext = orig_ext if orig_ext in (".jpg", ".jpeg", ".png", ".webp") else ".jpg"
        out_path = _next_variant_path(src_path, "q85", target_ext)
        if target_ext in (".jpg", ".jpeg"):
            pil_img.convert("RGB").save(
                str(out_path), format="JPEG", quality=85, optimize=True, progressive=True
            )
        elif target_ext == ".webp":
            out_img = pil_img if has_alpha else pil_img.convert("RGB")
            out_img.save(str(out_path), format="WEBP", quality=85, method=6)
        else:
            # PNG smart quantization (256-color adaptive palette + max deflate)
            quantized = pil_img.quantize(colors=256, method=Image.Quantize.FASTOCTREE)
            quantized.save(str(out_path), format="PNG", optimize=True, compress_level=9)

    else:
        # Default: "lossless" (same format or PNG for raw bitmaps)
        if orig_ext in (".jpg", ".jpeg"):
            out_path = _next_variant_path(src_path, "lossless", orig_ext)
            if doc.modified:
                # Edited pixels have to be re-encoded; reuse the source's quantization tables and
                # chroma subsampling so the variant keeps the original quality instead of inflating it.
                _save_jpeg_like_source(pil_img, src_path, out_path)
            else:
                _jpegtran_optimize(src_path, out_path)
        elif orig_ext == ".webp":
            out_path = _next_variant_path(src_path, "lossless", ".webp")
            out_img = pil_img if has_alpha else pil_img.convert("RGB")
            out_img.save(str(out_path), format="WEBP", lossless=True, quality=100, method=6)
        elif orig_ext in (".tif", ".tiff"):
            out_path = _next_variant_path(src_path, "lossless", orig_ext)
            out_img = pil_img if has_alpha else pil_img.convert("RGB")
            out_img.save(str(out_path), format="TIFF", compression="tiff_adobe_deflate")
        else:
            # PNG or uncompressed formats (.bmp, .ppm, etc.) -> lossless max-deflate PNG
            out_path = _next_variant_path(src_path, "lossless", ".png")
            out_img = pil_img if has_alpha else pil_img.convert("RGB")
            out_img.save(str(out_path), format="PNG", optimize=True, compress_level=9)

    new_bytes = out_path.stat().st_size if out_path.exists() else 0
    if orig_bytes and new_bytes >= orig_bytes:
        # A "compressed" copy that is larger than the original is useless; don't leave it behind.
        out_path.unlink(missing_ok=True)
        label = dict((mode_id, name) for name, mode_id in COMPRESSION_MODES).get(mode, mode)
        raise CompressionError(
            f"{label} would not make this file smaller "
            f"({human_size(orig_bytes)} → {human_size(new_bytes)}), so no variant was saved.\n\n"
            "The image is probably already well compressed. Try a different preset."
        )
    return out_path, orig_bytes, new_bytes


LOSSLESS_JPEG_TRANSFORMS = ("rot90", "rot180", "rot270", "flip_h", "flip_v", "transpose", "transverse")
_JPEGTRAN_ARGS = {
    "rot90": ["-rotate", "90"],
    "rot180": ["-rotate", "180"],
    "rot270": ["-rotate", "270"],
    "flip_h": ["-flip", "horizontal"],
    "flip_v": ["-flip", "vertical"],
    "transpose": ["-transpose"],
    "transverse": ["-transverse"],
}


class ImageDocument:
    """Tracks the currently displayed image, its undo stack, and modified flag.

    `ops` records the edits since the last save ("rotate_left", "flip_h", "crop", ...) so a
    rotate/flip-only edit of a JPEG can be saved losslessly with jpegtran.
    """

    MAX_UNDO = 10

    def __init__(self, path: Path, image: QImage, *, unsaved_new: bool = False) -> None:
        self.path: Path = path
        self.original: QImage = image
        self.current: QImage = image
        self.undo_stack: List[QImage] = []
        self.ops: List[str] = []
        self.unsaved_new: bool = unsaved_new
        self.modified: bool = bool(unsaved_new)
        self.target_save_quality: int = -1

    def _push_undo(self, op: str) -> None:
        self.undo_stack.append(self.current)
        self.ops.append(op)
        if len(self.undo_stack) > self.MAX_UNDO:
            self.undo_stack.pop(0)
        self.modified = True

    def rotate_left(self) -> None:
        self._push_undo("rotate_left")
        self.current = rotate_qimage(self.current, -90)

    def rotate_right(self) -> None:
        self._push_undo("rotate_right")
        self.current = rotate_qimage(self.current, 90)

    def flip_horizontal(self) -> None:
        self._push_undo("flip_h")
        self.current = flip_qimage(self.current, horizontal=True, vertical=False)

    def flip_vertical(self) -> None:
        self._push_undo("flip_v")
        self.current = flip_qimage(self.current, horizontal=False, vertical=True)

    def crop(self, rect: QRect) -> bool:
        bounded = rect.intersected(self.current.rect())
        if bounded.isEmpty() or bounded.width() < 2 or bounded.height() < 2:
            return False
        if bounded == self.current.rect():
            return False
        self._push_undo("crop")
        self.current = crop_qimage(self.current, bounded)
        return True

    def apply_caption(self, spec) -> bool:
        from .caption_dialog import apply_caption_to_image

        if not getattr(spec, "text", "").strip():
            return False
        self._push_undo("caption")
        self.current = apply_caption_to_image(self.current, spec)
        return True

    def stamp_overlay(
        self,
        overlay: QImage,
        rect: QRect,
        *,
        opacity: int = 255,
        rounded_pct: int = 0,
        border: bool = False,
    ) -> bool:
        if overlay is None or overlay.isNull() or rect.isEmpty() or rect.width() < 2 or rect.height() < 2:
            return False
        self._push_undo("stamp")
        self.current = composite_overlay_image(
            self.current,
            overlay,
            rect,
            opacity=opacity,
            rounded_pct=rounded_pct,
            border=border,
        )
        return True

    def stitch_with(self, other: QImage, direction: str = "horizontal") -> bool:
        if other is None or other.isNull():
            return False
        self._push_undo("stitch")
        self.current = stitch_images(self.current, other, direction=direction)
        return True

    def erase_region(self, rect: QRect, style: str = "blur", strength: int = 60) -> bool:
        from .erase_dialog import erase_image_region

        bounded = rect.intersected(self.current.rect())
        if bounded.isEmpty() or bounded.width() < 2 or bounded.height() < 2:
            return False
        self._push_undo("erase")
        self.current = erase_image_region(self.current, bounded, style=style, strength=strength)
        return True

    def resize_image(
        self,
        width: int,
        height: int,
        *,
        mode: str = "scale",
        resample: str = "lanczos",
        bg_color: str = "#0f172a",
        blur_sigma: int = 28,
        quality: int = -1,
    ) -> bool:
        tw, th = max(1, int(width)), max(1, int(height))
        same_dims = mode == "scale" and tw == self.current.width() and th == self.current.height()
        if same_dims and quality <= 0:
            return False
        self._push_undo("resize")
        if quality > 0:
            self.target_save_quality = int(quality)
        if not same_dims:
            self.current = resize_qimage(
                self.current,
                tw,
                th,
                mode=mode,
                resample=resample,
                bg_color=bg_color,
                blur_sigma=blur_sigma,
            )
        return True

    def apply_annotations(self, strokes: List[DrawStroke]) -> bool:
        if not strokes:
            return False
        self._push_undo("annotate")
        self.current = apply_draw_strokes(self.current, strokes)
        return True

    def apply_filter(self, filter_name: str) -> bool:
        """Apply a 1-click filter ('grayscale', 'invert', 'sharpen', 'auto_levels', 'sepia') onto the undo stack."""
        if self.current.isNull():
            return False
        self._push_undo(f"filter:{filter_name}")
        self.current = apply_quick_filter(self.current, filter_name)
        return True

    def undo(self) -> bool:
        if not self.undo_stack:
            return False
        self.current = self.undo_stack.pop()
        if self.ops:
            self.ops.pop()
        self.modified = bool(self.undo_stack) or self.unsaved_new
        if not self.undo_stack:
            self.target_save_quality = -1
        return True

    def reset(self) -> bool:
        if not self.modified:
            return False
        self.current = self.original
        self.undo_stack.clear()
        self.ops.clear()
        self.unsaved_new = False
        self.modified = False
        self.target_save_quality = -1
        return True

    def mark_saved(self, new_path: Optional[Path] = None) -> None:
        if new_path is not None:
            self.path = new_path
        self.original = self.current
        self.undo_stack.clear()
        self.ops.clear()
        self.unsaved_new = False
        self.modified = False
        self.target_save_quality = -1

    def net_transform(self) -> Optional[str]:
        """The single jpegtran transform equal to all edits so far, "identity", or None if lossy.

        Rotations and flips compose into one of 8 orientations; rather than doing the group
        algebra by hand, apply the same ops to a tiny asymmetric image and see which
        candidate transform produces the same pixels.
        """
        if any(op not in ("rotate_left", "rotate_right", "flip_h", "flip_v") for op in self.ops):
            return None
        probe = QImage(3, 2, QImage.Format.Format_RGB32)
        for i, (x, y) in enumerate((x, y) for y in range(2) for x in range(3)):
            probe.setPixel(x, y, 0xFF000000 | (i * 40 << 16) | (255 - i * 40))
        edited = probe
        for op in self.ops:
            edited = {
                "rotate_left": lambda im: rotate_qimage(im, -90),
                "rotate_right": lambda im: rotate_qimage(im, 90),
                "flip_h": lambda im: flip_qimage(im, horizontal=True),
                "flip_v": lambda im: flip_qimage(im, vertical=True),
            }[op](edited)
        candidates = {
            "identity": probe,
            "rot90": rotate_qimage(probe, 90),
            "rot180": rotate_qimage(probe, 180),
            "rot270": rotate_qimage(probe, -90),
            "flip_h": flip_qimage(probe, horizontal=True),
            "flip_v": flip_qimage(probe, vertical=True),
            "transpose": flip_qimage(rotate_qimage(probe, 90), horizontal=True),
            "transverse": flip_qimage(rotate_qimage(probe, -90), horizontal=True),
        }
        return next((name for name, im in candidates.items() if im == edited), None)


def _exif_orientation(path: Path) -> int:
    _ensure_pil()
    try:
        with Image.open(path) as im:
            return int(im.getexif().get(0x0112, 1) or 1)
    except Exception:
        return 1


def jpegtran_lossless_save(src: Path, dest: Path, transform: str) -> bool:
    """Rotate/flip a JPEG without re-encoding (atomic). False if not possible -> caller re-encodes.

    Requires jpegtran, a file whose stored pixels match what's displayed (EXIF Orientation 1),
    and -perfect: dimensions must be whole MCU blocks, otherwise jpegtran would have to drop
    or garble the edge pixels.
    """
    jpegtran = shutil.which("jpegtran")
    if not jpegtran or transform not in _JPEGTRAN_ARGS or _exif_orientation(src) != 1:
        return False
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.stem}_tmp_", suffix=dest.suffix, dir=str(dest.parent))
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        res = subprocess.run(
            [jpegtran, "-perfect", "-copy", "all", *_JPEGTRAN_ARGS[transform], "-outfile", str(tmp), str(src)],
            capture_output=True,
            check=False,
            **no_window(),
        )
        if res.returncode != 0 or tmp.stat().st_size == 0:
            return False
        if dest.exists():
            os.chmod(tmp, dest.stat().st_mode)
        os.replace(tmp, dest)
        return True
    finally:
        tmp.unlink(missing_ok=True)


def save_jpeg_matching_source(image: QImage, src: Path, dest: Path) -> None:
    """Re-encode an edited JPEG with the source's quantization tables (atomic).

    Saving at a fixed quality 95 roughly doubles already-compressed photos (e.g. from
    messaging apps); matching the source keeps the size and quality where they were.
    """
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.stem}_tmp_", suffix=dest.suffix, dir=str(dest.parent))
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        _save_jpeg_like_source(_qimage_to_pil(image), src, tmp)
        if dest.exists():
            os.chmod(tmp, dest.stat().st_mode)
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


class _PreloadSignals(QObject):
    loaded = Signal(str, QImage)


class _PreloadTask(QRunnable):
    def __init__(self, path: Path, signals: _PreloadSignals) -> None:
        super().__init__()
        self.path = path
        self.signals = signals

    def run(self) -> None:
        qimg = load_qimage_fast(self.path)
        if qimg is not None and not qimg.isNull():
            self.signals.loaded.emit(str(self.path), qimg)


class ImagePreloadCache(QObject):
    """Thread-safe LRU cache that pre-decodes neighboring images in a background thread."""

    def __init__(self, max_items: int = 8) -> None:
        super().__init__()
        self.max_items = max_items
        self._cache: OrderedDict[Tuple[str, int], QImage] = OrderedDict()
        self._in_flight: set[str] = set()
        self._lock = threading.Lock()
        self._pool = QThreadPool()
        self._pool.setMaxThreadCount(2)
        self._signals = _PreloadSignals()
        self._signals.loaded.connect(self._on_preload_finished)

    @staticmethod
    def _mtime_ns(path: Path) -> int:
        try:
            return path.stat().st_mtime_ns
        except OSError:
            return 0

    def get(self, path: Path) -> Optional[QImage]:
        key = (str(path), self._mtime_ns(path))
        with self._lock:
            img = self._cache.get(key)
            if img is not None:
                self._cache.move_to_end(key)
                return img
        # Load synchronously on cache miss and store
        img = load_qimage_fast(path)
        if img is not None:
            self.put(path, img)
        return img

    def put(self, path: Path, image: QImage) -> None:
        key = (str(path), self._mtime_ns(path))
        with self._lock:
            self._cache[key] = image
            self._cache.move_to_end(key)
            while len(self._cache) > self.max_items:
                self._cache.popitem(last=False)

    def invalidate(self, path: Path) -> None:
        target = str(path)
        with self._lock:
            keys_to_remove = [k for k in self._cache if k[0] == target]
            for k in keys_to_remove:
                del self._cache[k]

    def preload_neighbors(self, paths: List[Path]) -> None:
        for path in paths:
            p_str = str(path)
            key = (p_str, self._mtime_ns(path))
            with self._lock:
                if key in self._cache or p_str in self._in_flight:
                    continue
                self._in_flight.add(p_str)
            task = _PreloadTask(path, self._signals)
            self._pool.start(task)

    def _on_preload_finished(self, path_str: str, image: QImage) -> None:
        path = Path(path_str)
        with self._lock:
            self._in_flight.discard(path_str)
        self.put(path, image)
