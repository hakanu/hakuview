"""Subtitle parsing (.srt/.vtt), timestamp parsing, and video chapter probing."""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
import json
from pathlib import Path
import re
import shutil
import subprocess
from typing import List, Optional, Sequence

from .proc import no_window

SUBTITLE_EXTENSIONS = frozenset({".srt", ".vtt"})

_TAG_RE = re.compile(r"<[^>]+>|\{\\[^}]+\}")
_CUE_TIME_RE = re.compile(
    r"(?:(?P<h1>\d{1,2}):)?(?P<m1>\d{2}):(?P<s1>\d{2})[.,](?P<ms1>\d{1,3})"
    r"\s*-->\s*"
    r"(?:(?P<h2>\d{1,2}):)?(?P<m2>\d{2}):(?P<s2>\d{2})[.,](?P<ms2>\d{1,3})"
)


@dataclass(frozen=True)
class SubtitleCue:
    start_ms: int
    end_ms: int
    text: str


@dataclass(frozen=True)
class Chapter:
    start_ms: int
    end_ms: int
    title: str


def _hms_to_ms(h: Optional[str], m: str, s: str, ms: str) -> int:
    hours = int(h) if h else 0
    mins = int(m)
    secs = int(s)
    millis = int(ms.ljust(3, "0")[:3])
    return ((hours * 3600 + mins * 60 + secs) * 1000) + millis


def is_subtitle_file(path: Path | str) -> bool:
    return Path(path).suffix.lower() in SUBTITLE_EXTENSIONS


def parse_subtitle_text(raw: str) -> List[SubtitleCue]:
    """Parse SRT or WebVTT content into time-sorted SubtitleCues."""
    text = raw.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    blocks = re.split(r"\n{2,}", text)
    cues: List[SubtitleCue] = []
    for block in blocks:
        lines = [line.strip() for line in block.split("\n") if line.strip()]
        if not lines:
            continue
        # Skip WEBVTT header / NOTE / STYLE blocks
        first_upper = lines[0].upper()
        if first_upper.startswith(("WEBVTT", "NOTE", "STYLE", "REGION")):
            continue
        time_idx = -1
        match = None
        for idx, line in enumerate(lines[:2]):
            m = _CUE_TIME_RE.search(line)
            if m:
                time_idx = idx
                match = m
                break
        if match is None or time_idx + 1 >= len(lines):
            continue
        start_ms = _hms_to_ms(match.group("h1"), match.group("m1"), match.group("s1"), match.group("ms1"))
        end_ms = _hms_to_ms(match.group("h2"), match.group("m2"), match.group("s2"), match.group("ms2"))
        if end_ms <= start_ms:
            continue
        body_lines = [_TAG_RE.sub("", line).strip() for line in lines[time_idx + 1 :]]
        body = "\n".join(line for line in body_lines if line)
        if body:
            cues.append(SubtitleCue(start_ms=start_ms, end_ms=end_ms, text=body))
    cues.sort(key=lambda c: (c.start_ms, c.end_ms))
    return cues


def parse_subtitle_file(path: Path) -> List[SubtitleCue]:
    """Read and parse an .srt or .vtt file (UTF-8 with latin-1 fallback)."""
    try:
        data = path.read_bytes()
    except OSError:
        return []
    for enc in ("utf-8-sig", "utf-8", "cp1254", "cp1252", "latin-1"):
        try:
            return parse_subtitle_text(data.decode(enc))
        except UnicodeDecodeError:
            continue
    return []


def find_sidecar_subtitles(video_path: Path) -> List[Path]:
    """Find matching .srt / .vtt sidecar files next to `video_path`, exact stem match first."""
    try:
        parent = video_path.parent
        stem_lower = video_path.stem.lower()
        exact: List[Path] = []
        prefixed: List[Path] = []
        for entry in parent.iterdir():
            if not entry.is_file():
                continue
            if entry.suffix.lower() not in SUBTITLE_EXTENSIONS:
                continue
            entry_stem = entry.stem.lower()
            if entry_stem == stem_lower:
                exact.append(entry)
            elif entry_stem.startswith(stem_lower + "."):
                prefixed.append(entry)
        exact.sort(key=lambda p: p.name.lower())
        prefixed.sort(key=lambda p: p.name.lower())
        return exact + prefixed
    except OSError:
        return []


def active_cue_text(cues: Sequence[SubtitleCue], position_ms: int, delay_ms: int = 0) -> str:
    """Return all cue texts active at `position_ms` (shifted by `delay_ms`)."""
    if not cues:
        return ""
    effective_ms = position_ms - delay_ms
    starts = [c.start_ms for c in cues]
    idx = bisect_right(starts, effective_ms)
    # Check a small window backwards to catch overlapping cues
    active: List[str] = []
    scan_start = max(0, idx - 6)
    for cue in cues[scan_start:idx]:
        if cue.start_ms <= effective_ms <= cue.end_ms:
            active.append(cue.text)
    return "\n".join(active)


def parse_timestamp_ms(
    text: str,
    *,
    duration_ms: Optional[int] = None,
    current_ms: int = 0,
) -> Optional[int]:
    """Parse user timestamp input into milliseconds.

    Accepts:
      - ``SS`` or ``SS.ms`` (seconds, e.g. ``90``, ``45.5``)
      - ``MM:SS`` or ``HH:MM:SS`` (with optional ``.ms``)
      - ``50%`` (percentage of ``duration_ms``)
      - ``+30s`` / ``-15s`` / ``+1:00`` (relative to ``current_ms``)
    """
    raw = text.strip()
    if not raw:
        return None

    # Percentage jump (e.g. "50%")
    if raw.endswith("%"):
        if not duration_ms or duration_ms <= 0:
            return None
        try:
            pct = float(raw[:-1].strip())
        except ValueError:
            return None
        pct = max(0.0, min(100.0, pct))
        return int(round(duration_ms * (pct / 100.0)))

    # Relative offset (+30s, -10s, +1:30)
    relative = 0
    if raw[0] in ("+", "-"):
        relative = 1 if raw[0] == "+" else -1
        raw = raw[1:].strip()
        if not raw:
            return None

    if raw.lower().endswith("s") and ":" not in raw:
        raw = raw[:-1].strip()

    parts = raw.split(":")
    try:
        if len(parts) == 1:
            total_sec = float(parts[0])
        elif len(parts) == 2:
            total_sec = int(parts[0]) * 60 + float(parts[1])
        elif len(parts) == 3:
            total_sec = int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
        else:
            return None
    except ValueError:
        return None

    if total_sec < 0:
        return None

    ms = int(round(total_sec * 1000))
    if relative != 0:
        ms = current_ms + (relative * ms)
    ms = max(0, ms)
    if duration_ms is not None and duration_ms > 0:
        ms = min(duration_ms, ms)
    return ms


def probe_video_chapters(path: Path) -> List[Chapter]:
    """Read embedded chapters from an MKV/MP4/M4A file via ffprobe."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe or not path.exists():
        return []
    try:
        res = subprocess.run(
            [
                ffprobe,
                "-v",
                "quiet",
                "-print_format",
                "json",
                "-show_chapters",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=3.0,
            **no_window(),
        )
        if res.returncode != 0 or not res.stdout:
            return []
        payload = json.loads(res.stdout)
        chapters: List[Chapter] = []
        for idx, item in enumerate(payload.get("chapters") or [], start=1):
            start_s = float(item.get("start_time", 0.0))
            end_s = float(item.get("end_time", start_s))
            tags = item.get("tags") or {}
            title = str(tags.get("title") or f"Chapter {idx}").strip()
            chapters.append(
                Chapter(
                    start_ms=max(0, int(round(start_s * 1000))),
                    end_ms=max(0, int(round(end_s * 1000))),
                    title=title,
                )
            )
        chapters.sort(key=lambda c: c.start_ms)
        return chapters
    except Exception:
        return []
