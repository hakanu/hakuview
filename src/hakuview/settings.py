"""Persisted user preferences (QSettings: HakuView/HakuView)."""

from __future__ import annotations

import json
from typing import Dict, List, Optional

from PySide6.QtCore import QByteArray, QSettings

from .folder_scanner import SORT_MODES
from .image_ops import COMPRESSION_MODES
from .theme import THEME_MODES

WHEEL_ACTIONS = ("zoom", "navigate")
SLIDESHOW_VIDEO_MODES = ("finish", "interval")
MAX_RECENT_FOLDERS = 8


def _setting(key: str, default, kind, choices=None):
    """A typed property backed by QSettings; invalid stored values fall back to the default."""

    def getter(self):
        value = self._s.value(key, default, type=kind)
        return value if choices is None or value in choices else default

    def setter(self, value) -> None:
        self._s.setValue(key, value)

    return property(getter, setter)


class AppSettings:
    def __init__(self, settings: Optional[QSettings] = None) -> None:
        self._s = settings or QSettings("HakuView", "HakuView")

    theme = _setting("appearance/theme", "dark", str, THEME_MODES)  # dark = HakuView's classic look
    wheel_action = _setting("view/wheel_action", "zoom", str, WHEEL_ACTIONS)
    sort_mode = _setting("view/sort_mode", "name", str, tuple(SORT_MODES))
    compression_mode = _setting("edit/compression_mode", COMPRESSION_MODES[0][1], str, tuple(m for _, m in COMPRESSION_MODES))
    slideshow_interval = _setting("slideshow/interval", 3.0, float)
    slideshow_shuffle = _setting("slideshow/shuffle", False, bool)
    slideshow_video_mode = _setting("slideshow/video_mode", "finish", str, SLIDESHOW_VIDEO_MODES)
    video_loop = _setting("video/loop", True, bool)
    video_volume = _setting("video/volume", 80, int)
    video_muted = _setting("video/muted", False, bool)
    remember_session = _setting("session/remember", True, bool)
    last_folder = _setting("session/last_folder", "", str)

    @property
    def recent_folders(self) -> List[str]:
        """Most recent first, without duplicates."""
        value = self._s.value("session/recent_folders", [])
        if isinstance(value, str):  # QSettings collapses a one-item list to a string on some backends
            value = [value]
        return [str(v) for v in (value or []) if v][:MAX_RECENT_FOLDERS]

    @recent_folders.setter
    def recent_folders(self, folders: List[str]) -> None:
        self._s.setValue("session/recent_folders", list(folders)[:MAX_RECENT_FOLDERS])

    def add_recent_folder(self, folder: str) -> None:
        self.recent_folders = [folder] + [f for f in self.recent_folders if f != folder]

    @property
    def window_geometry(self) -> Optional[QByteArray]:
        value = self._s.value("session/geometry")
        return value if isinstance(value, QByteArray) and not value.isEmpty() else None

    @window_geometry.setter
    def window_geometry(self, value: QByteArray) -> None:
        self._s.setValue("session/geometry", value)

    def get_bookmarks(self, media_key: str) -> List[Dict[str, object]]:
        """Return saved bookmarks ``[{"ms": int, "label": str}, ...]`` for a media file/URL."""
        all_bm = self._load_all_bookmarks()
        raw = all_bm.get(media_key, [])
        result: List[Dict[str, object]] = []
        for item in raw:
            if isinstance(item, dict) and isinstance(item.get("ms"), (int, float)):
                result.append({"ms": int(item["ms"]), "label": str(item.get("label") or "")})
        result.sort(key=lambda b: int(b["ms"]))
        return result

    def set_bookmarks(self, media_key: str, bookmarks: List[Dict[str, object]]) -> None:
        all_bm = self._load_all_bookmarks()
        cleaned = sorted(
            [{"ms": int(b["ms"]), "label": str(b.get("label") or "")} for b in bookmarks],
            key=lambda b: b["ms"],
        )
        if cleaned:
            all_bm[media_key] = cleaned
            # Keep QSettings compact: retain most recent 200 media keys
            if len(all_bm) > 200:
                keys = list(all_bm.keys())[-200:]
                all_bm = {k: all_bm[k] for k in keys}
        else:
            all_bm.pop(media_key, None)
        self._s.setValue("video/bookmarks", json.dumps(all_bm))

    def _load_all_bookmarks(self) -> Dict[str, List[Dict[str, object]]]:
        raw = self._s.value("video/bookmarks", "")
        if not raw:
            return {}
        try:
            data = json.loads(str(raw))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def sync(self) -> None:
        self._s.sync()
