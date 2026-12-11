"""Main HakuView window implementing IrfanView-style navigation, editing, and slideshow."""

from __future__ import annotations

from datetime import datetime
import sys
import time
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QEvent, QFile, QFileSystemWatcher, QPoint, QProcess, QRect, QSize, Qt, QThreadPool, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QGuiApplication,
    QAction,
    QActionGroup,
    QColor,
    QDesktopServices,
    QDragEnterEvent,
    QDropEvent,
    QIcon,
    QImage,
    QKeyEvent,
    QKeySequence,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QInputDialog,
    QLineEdit,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QProgressDialog,
    QPushButton,
    QStackedWidget,
    QStatusBar,
    QToolBar,
    QToolButton,
    QVBoxLayout,
    QWidget,
    QWidgetAction,
)

from . import __app_name__, __version__, dialogs, display_version
from .canvas import ImageCanvas
from .color_bar import ColorAdjustBar, DrawAnnotateBar, PasteOverlayBar
from .folder_scanner import SORT_MODES, SUPPORTED_EXTENSIONS, FolderNavigator, is_audio_file, is_playable_media, is_video_file
from .subtitles import is_subtitle_file, parse_timestamp_ms
from .formatting import format_ms as _format_ms, human_size
from .image_ops import (
    COMPRESSION_MODES,
    CompressionError,
    ImageDocument,
    ImagePreloadCache,
    _next_variant_path,
    adjust_qimage_color,
    crop_qimage,
    describe_load_failure,
    compress_image_as_variant,
    estimate_encoded_size,
    is_animated_image,
    jpegtran_lossless_save,
    load_qimage_fast,
    next_deduped_paste_path,
    resize_qimage,
    resolve_screencap_folder,
    save_encoded_qimage_atomic,
    save_jpeg_matching_source,
    save_qimage_atomic,
    strip_image_metadata,
)
from .installer import ensure_hakuview_ico
from .proc import gui_python
from .settings import SLIDESHOW_VIDEO_MODES, AppSettings
from . import theme
from .updater import RELEASES_URL, UpdateChecker, UpdateRunner, UpdateSettings, can_self_update, is_newer
from .widgets import FullscreenControls, chevron_icon, menu_position_under, three_dots_icon


_OPEN_WINDOWS: set["HakuViewWindow"] = set()


class HakuViewWindow(QMainWindow):
    """Lightweight, keyboard-driven desktop viewer for images and videos."""

    _colorRendered = Signal(int, object)  # generation, full-resolution adjusted QImage (from a worker thread)

    def __init__(
        self,
        initial_path: Optional[Path | str] = None,
        pick_random: bool = False,
        start_slideshow: bool = False,
        slideshow_interval: Optional[float] = None,
        start_fullscreen: bool = False,
        check_updates: bool = False,
        default_save_dir: Optional[Path | str] = None,
    ) -> None:
        super().__init__()

        self.app_settings = AppSettings()
        self.update_settings = UpdateSettings()
        self.navigator = FolderNavigator(sort_mode=self.app_settings.sort_mode)
        self.cache = ImagePreloadCache(max_items=10)
        self.document: Optional[ImageDocument] = None
        self.current_is_video: bool = False
        self.current_is_audio: bool = False
        self._current_stream_url: Optional[str] = None
        self._always_on_top: bool = False
        self._minimal_mode: bool = False
        self._fs_ui_hidden: bool = False
        self._fs_idle_timer = QTimer(self)
        self._fs_idle_timer.setSingleShot(True)
        self._fs_idle_timer.setInterval(2500)
        self._fs_idle_timer.timeout.connect(self._on_fs_idle_timeout)
        self._info_visible: bool = False
        self._prompt_unsaved: bool = True
        self._default_save_dir: Optional[Path] = Path(default_save_dir) if default_save_dir is not None else None

        # Slideshow state (an explicit --interval wins over the saved preference)
        self.slideshow_active: bool = False
        self.slideshow_random: bool = False
        self.slideshow_video_mode: str = self.app_settings.slideshow_video_mode
        interval = slideshow_interval if slideshow_interval is not None else self.app_settings.slideshow_interval
        self.slideshow_interval_sec: float = max(0.5, float(interval))
        self.slideshow_timer = QTimer(self)
        self.slideshow_timer.timeout.connect(self._on_slideshow_tick)

        theme.set_theme(self.app_settings.theme)
        self._video_view = None
        self._build_ui()
        self._build_shortcuts()
        self.apply_settings()
        # Follow the desktop's light/dark switch live when the theme is "system".
        QGuiApplication.styleHints().colorSchemeChanged.connect(self._on_system_color_scheme_changed)
        app_inst = QApplication.instance()
        if app_inst is not None:
            app_inst.installEventFilter(self)

        self.setWindowTitle(__app_name__)
        self.setWindowIcon(QIcon(str(ensure_hakuview_ico())))
        self.resize(1180, 780)
        geometry = self.app_settings.window_geometry if self.app_settings.remember_session else None
        if geometry is not None:
            self.restoreGeometry(geometry)
        self.setAcceptDrops(True)

        self._ignore_watch_until = 0.0
        # Live brightness/contrast: each slider step recolours a screen-sized preview on the UI
        # thread; the full-resolution result is rendered in the background once the slider rests.
        self._color_generation = 0
        self._color_proxy: Optional[tuple] = None  # (source cacheKey, size, scaled QImage)
        self._color_full_timer = QTimer(self, singleShot=True, interval=150)
        self._color_full_timer.timeout.connect(self._render_full_color)
        self._colorRendered.connect(self._on_full_color_rendered)
        self.watcher = QFileSystemWatcher(self)
        self.watcher.fileChanged.connect(self._on_watched_file_changed)
        self.watcher.directoryChanged.connect(self._on_watched_dir_changed)
        # Debounced: editors write files in several steps, downloads create many events.
        self._file_reload_timer = QTimer(self, singleShot=True, interval=300)
        self._file_reload_timer.timeout.connect(self._reload_changed_file)
        self._dir_rescan_timer = QTimer(self, singleShot=True, interval=500)
        self._dir_rescan_timer.timeout.connect(self._rescan_changed_folder)

        self.update_checker = UpdateChecker(self)
        self.update_checker.finished.connect(self._on_update_check_finished)
        self._update_check_manual = False
        self._update_runner: Optional[UpdateRunner] = None
        self._last_caption_spec = None
        self._last_erase_style: str = "blur"
        self._last_erase_strength: int = 60
        self._est_doc_cache: tuple[int, int, str, int] = (0, -1, "", 0)
        self._crop_size_timer = QTimer(self)
        self._crop_size_timer.setSingleShot(True)
        self._crop_size_timer.setInterval(40)
        self._crop_size_timer.timeout.connect(self._compute_crop_selection_size_exact)

        if initial_path is not None:
            self.open_path(Path(initial_path), pick_random=pick_random)

        if start_fullscreen and not self.isFullScreen():
            self.toggle_fullscreen()

        if start_slideshow and self.navigator.count > 0:
            self.set_slideshow(True)

        if check_updates and self.update_settings.startup_check_due():
            # Let the first image paint before touching the network.
            QTimer.singleShot(2500, self, lambda: self.check_for_updates(manual=False))

    # ------------------------------------------------------------------
    # Settings & theme
    # ------------------------------------------------------------------

    def apply_settings(self) -> None:
        """Push AppSettings into the UI (startup and after the Settings dialog)."""
        s = self.app_settings
        self.apply_theme()
        self.canvas.wheel_navigates = s.wheel_action == "navigate"
        if self.navigator.sort_mode != s.sort_mode:
            self.navigator.set_sort_mode(s.sort_mode)
            self._update_ui_state()
        self.set_compression_mode(s.compression_mode)
        self.spin_interval.setValue(self.slideshow_interval_sec)
        self.chk_shuffle.setChecked(s.slideshow_shuffle)
        self.set_slideshow_video_mode(s.slideshow_video_mode, persist=False)
        if self._video_view is not None:
            self._video_view.loop = s.video_loop

    def apply_theme(self) -> None:
        theme.set_theme(self.app_settings.theme)
        self.setStyleSheet(theme.app_qss())
        # Hand-drawn icons and the canvas read the palette when created / painted.
        self.btn_more.setIcon(three_dots_icon(size=22))
        self.fs_overlay.btn_more.setIcon(three_dots_icon(size=20))
        if self._overflow_button is not None:
            self._overflow_button.setIcon(chevron_icon())
        self.canvas.update()

    def _on_system_color_scheme_changed(self, _scheme) -> None:
        if self.app_settings.theme == "system":
            self.apply_theme()

    def show_settings_dialog(self) -> None:
        from .settings_dialog import SettingsDialog

        dlg = SettingsDialog(self.app_settings, self.update_settings, self)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.slideshow_interval_sec = self.app_settings.slideshow_interval
            self.apply_settings()
            self.status.showMessage("Settings saved.", 2500)

    def set_sort_mode(self, mode: str) -> None:
        self.app_settings.sort_mode = mode
        self.navigator.set_sort_mode(mode)
        self._update_ui_state()
        self.status.showMessage(f"Sorted by {SORT_MODES[mode].lower()}.", 2500)

    def _save_session(self) -> None:
        s = self.app_settings
        if self._video_view is not None:
            s.video_volume = self._video_view.volume
            s.video_muted = self._video_view.audio.isMuted()
        s.slideshow_interval = self.slideshow_interval_sec
        s.slideshow_shuffle = self.slideshow_random
        s.slideshow_video_mode = self.slideshow_video_mode
        if s.remember_session:
            s.window_geometry = self.saveGeometry()
            if self.navigator.folder is not None:
                s.last_folder = str(self.navigator.folder)
        s.sync()

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------

    @property
    def video_view(self):
        """Lazily import QtMultimedia and construct VideoPlayerWidget on first video access (~130ms boot win)."""
        if self._video_view is None:
            from .video_view import VideoPlayerWidget

            vv = VideoPlayerWidget(self)
            vv.set_volume(self.app_settings.video_volume)
            vv.set_muted(self.app_settings.video_muted)
            vv.loop = self.app_settings.video_loop
            vv.doubleClicked.connect(self.toggle_fullscreen)
            vv.videoFinished.connect(self._on_video_finished_in_slideshow)
            vv.transcodeCompleted.connect(self._on_video_transcoded)
            vv.trimCompleted.connect(self._on_video_trimmed)
            vv.whatsappCompleted.connect(self._on_video_whatsapp_done)
            vv.gifCompleted.connect(self._on_video_gif_done)
            vv.resizeCompleted.connect(self._on_video_resized)
            vv.transformCompleted.connect(self._on_video_transformed)
            vv.stripAudioCompleted.connect(self._on_video_audio_stripped)
            vv.captionCompleted.connect(self._on_video_captioned)
            vv.eraseCompleted.connect(self._on_video_erased)
            vv.videoCropCompleted.connect(self._on_video_cropped)
            vv.storyboardCompleted.connect(self._on_video_storyboard_done)
            vv.speedExportCompleted.connect(self._on_video_speed_done)
            vv.videoConvertCompleted.connect(self._on_video_converted)
            vv.colorExportCompleted.connect(self._on_color_export_done)
            vv.colorExportFailed.connect(self._on_color_export_failed)
            vv.jobStarted.connect(self._on_bg_job_started)
            vv.jobProgress.connect(self._on_bg_job_progress)
            vv.jobEnded.connect(self._on_bg_job_ended)
            vv.jobCancelled.connect(self._on_bg_job_cancelled)
            vv.infoRequested.connect(self.show_media_info_dialog)
            vv.screencapRequested.connect(self.save_video_screencap)
            vv.zoomChanged.connect(self._on_video_zoom_changed)
            vv.volumeStepped.connect(self._on_video_volume_stepped)
            vv.bookmarksChanged.connect(self._on_bookmarks_changed)
            vv.playbackFailed.connect(lambda msg: self.status.showMessage(f"⚠ {msg}", 8000))
            self.stack.addWidget(vv)
            self._video_view = vv
        return self._video_view

    def _build_ui(self) -> None:
        # Central stacked widget switching between ImageCanvas and lazy VideoPlayerWidget
        self.stack = QStackedWidget(self)
        self.canvas = ImageCanvas(self)
        self.stack.addWidget(self.canvas)

        self.color_bar = ColorAdjustBar(self)
        self.color_bar.changed.connect(self._on_color_changed)
        self.color_bar.saveRequested.connect(self.save_adjusted_image)
        self.color_bar.saveVideoRequested.connect(self.export_adjusted_video)
        self.color_bar.closeRequested.connect(self.toggle_color_bar)

        self.paste_bar = PasteOverlayBar(self)
        self.paste_bar.styleChanged.connect(self._on_paste_style_changed)
        self.paste_bar.stitchRequested.connect(self.stitch_paste_overlay)
        self.paste_bar.stampRequested.connect(self.stamp_paste_overlay)
        self.paste_bar.cancelRequested.connect(self.cancel_paste_overlay)

        self.draw_bar = DrawAnnotateBar(self)
        self.draw_bar.styleChanged.connect(self.canvas.set_draw_style)
        self.draw_bar.undoStrokeRequested.connect(self._on_undo_draw_stroke)
        self.draw_bar.applyRequested.connect(self.apply_draw_annotations)
        self.draw_bar.cancelRequested.connect(self.cancel_draw_annotations)

        central_container = QWidget(self)
        c_layout = QVBoxLayout(central_container)
        c_layout.setContentsMargins(0, 0, 0, 0)
        c_layout.setSpacing(0)
        c_layout.addWidget(self.color_bar)
        c_layout.addWidget(self.paste_bar)
        c_layout.addWidget(self.draw_bar)
        c_layout.addWidget(self.stack, stretch=1)
        self.setCentralWidget(central_container)

        self.canvas.zoomChanged.connect(self._on_zoom_changed)
        self.canvas.selectionChanged.connect(self._on_selection_changed)
        self.canvas.overlayChanged.connect(self._on_overlay_active_changed)
        self.canvas.drawModeChanged.connect(self._on_draw_mode_changed)
        self.canvas.colorPicked.connect(self._on_color_picked)
        self.canvas.doubleClicked.connect(self.toggle_fullscreen)
        self.canvas.wheelNavigate.connect(lambda step: self.next_item() if step > 0 else self.prev_item())

        # Compact Top Toolbar
        # Top bar = main toolbar (stretches; extra buttons go to its » overflow popup when the
        # window is narrow) + the ⋯ button in a fixed slot on the right, so it is always reachable.
        self.top_bar = QWidget(self)
        self.top_bar.setObjectName("topBar")
        self.top_bar.setMinimumWidth(0)
        top_layout = QHBoxLayout(self.top_bar)
        top_layout.setContentsMargins(0, 0, 6, 0)
        top_layout.setSpacing(0)
        self.toolbar = QToolBar("Main Toolbar", self.top_bar)
        self.toolbar.setMovable(False)
        self.toolbar.setFloatable(False)
        self.toolbar.setMinimumWidth(0)
        top_layout.addWidget(self.toolbar, stretch=1)
        self.setMenuWidget(self.top_bar)

        # File ▾ : top-left File menu with Open, New Window, Save, Save As / Convert Format (image & video), Rename, Trash, Info, Exit.
        self.file_menu = QMenu(self)
        self.act_file_open = self.file_menu.addAction("📂  Open File...   (O / Ctrl+O)", self.open_file_dialog)
        self.act_file_open_url = self.file_menu.addAction("🌐  Open Stream / URL...   (Ctrl+U)", self.open_url_dialog)
        self.act_file_new = self.file_menu.addAction("📄  New Empty Window   (Ctrl+N)", self.new_empty_window)
        self.file_menu.addSeparator()
        self.act_file_save = self.file_menu.addAction("💾  Save   (Ctrl+S)", self.save_current)
        self.act_file_save_as = self.file_menu.addAction(
            "💾  Save As / Convert Format...   (Ctrl+Shift+S)", self.save_as_dialog
        )
        self.act_file_export_pdf = self.file_menu.addAction(
            "📄  Export to PDF / Passport ID Sheet...   (Ctrl+P)", self.open_pdf_export_dialog
        )
        self.file_menu.addSeparator()
        self.act_file_rename = self.file_menu.addAction("✏️  Rename...   (F2)", self.rename_current_file)
        self.act_file_trash = self.file_menu.addAction("🗑  Move to Trash   (Shift+Del)", self.move_current_to_trash)
        self.act_file_info = self.file_menu.addAction("ℹ  Media Info   (I)", self.show_media_info_dialog)
        self.file_menu.addSeparator()
        self.act_file_exit = self.file_menu.addAction("❌  Exit   (Q / Esc)", self.close)
        self.btn_file = self._add_tb_dropdown(
            "File", "File menu: Open, Save, Save As / Convert image or video format", self.file_menu, "fileMenuButton"
        )
        self.btn_open = self._add_tb_button("Open", self.open_file_dialog, "Open an image or video file", "O")
        self.btn_prev = self._add_tb_button("◀ Prev", self.prev_item, "Previous file in folder", "←")
        self.btn_next = self._add_tb_button("Next ▶", self.next_item, "Next file in folder", "→")
        self.toolbar.addSeparator()

        # Edit ▾ : caption, draw, resize, paste overlay, rotate / flip (and video audio/resize tools) live in one dropdown to keep the toolbar short.
        self.edit_menu = QMenu(self)
        self.act_caption = self.edit_menu.addAction("💬  Add Caption / Text...   (A)", self.open_caption_dialog)
        self.act_draw = self.edit_menu.addAction("✏️  Draw && Annotate   (D)", self.toggle_draw_bar)
        self.act_erase_region = self.edit_menu.addAction("🧹  Erase / Redact Region...   (X / Del)", self.open_erase_region_dialog)
        self.act_resize_image = self.edit_menu.addAction("📐  Resize / Resample Image...   (Ctrl+R)", self.open_resize_dialog)
        self.act_paste_overlay = self.edit_menu.addAction("📋  Paste Image Overlay   (Ctrl+V)", self.paste_image_overlay)
        self.act_insert_overlay = self.edit_menu.addAction(
            "🖼  Insert Image Overlay from File...   (Ctrl+Shift+V)", self.insert_overlay_from_file_dialog
        )
        self.act_eyedropper = self.edit_menu.addAction(
            "🎨  Pick Pixel Color (Eyedropper)   (P / Alt+Click)", self.toggle_eyedropper
        )
        self.filter_menu = self.edit_menu.addMenu("✨  Quick Filters")
        self.filter_menu.addAction("📄  Clean Document / Receipt Scan   (Shift+D)", lambda: self.apply_image_filter("doc_scan"))
        self.filter_menu.addAction("⚡  Auto-Levels (Stretch Contrast)   (Shift+A)", lambda: self.apply_image_filter("auto_levels"))
        self.filter_menu.addAction("🔍  Sharpen (Unsharp Mask)   (Shift+S)", lambda: self.apply_image_filter("sharpen"))
        self.filter_menu.addAction("⚫  Grayscale   (Shift+G)", lambda: self.apply_image_filter("grayscale"))
        self.filter_menu.addAction("🌗  Invert Colors   (Shift+N)", lambda: self.apply_image_filter("invert"))
        self.filter_menu.addAction("📜  Vintage Sepia", lambda: self.apply_image_filter("sepia"))
        self.act_export_pdf = self.edit_menu.addAction(
            "📄  Export to PDF / Passport ID Sheet...   (Ctrl+P)", self.open_pdf_export_dialog
        )
        self.act_strip_exif = self.edit_menu.addAction(
            "🔒  Strip EXIF / GPS Metadata (Clean Copy)", self.strip_current_metadata
        )
        self.edit_menu.addSeparator()
        self.edit_menu.addAction("↺  Rotate Left 90°   (L)", self.rotate_left)
        self.edit_menu.addAction("↻  Rotate Right 90°   (R)", self.rotate_right)
        self.edit_menu.addAction("⇆  Flip Horizontal   (H)", self.flip_horizontal)
        self.edit_menu.addAction("⇅  Flip Vertical   (V)", self.flip_vertical)
        self._edit_video_sep = self.edit_menu.addSeparator()
        self.act_crop_video = self.edit_menu.addAction("✂️  Crop Video Area...   (C)", self.open_video_crop_dialog)
        self.act_storyboard = self.edit_menu.addAction(
            "🎞️  Save Storyboard Sheet (4×4)...   (Shift+S)", self.export_video_storyboard
        )
        self.act_speed_video = self.edit_menu.addAction(
            "⏩  Export Speed-Ramped / Timelapse Video...", self.open_speed_export_dialog
        )
        self.act_strip_audio = self.edit_menu.addAction("🔇  Strip Audio (Lossless)", self.strip_video_audio)
        self.act_export_gif = self.edit_menu.addAction("🎞️  Export Animated GIF...   (G)", self.export_gif_video)
        self.act_resize_video = self.edit_menu.addAction("📐  Resize && Reframe Video...", self.resize_video_dialog)
        self.btn_edit = self._add_tb_dropdown("Edit", "Add caption, rotate and flip image or video", self.edit_menu, "editMenuButton")
        self.btn_caption = self._add_tb_button(
            "💬 Text",
            self.open_caption_dialog,
            "Add caption text with background, font & size to image or video",
            "A",
        )
        self.btn_caption.setEnabled(False)
        self.btn_draw = self._add_tb_button(
            "✏️ Draw",
            self.toggle_draw_bar,
            "Draw & Annotate: Pen, Highlighter, Arrow, Box, Circle & Line",
            "D",
            checkable=True,
        )
        self.btn_draw.setEnabled(False)
        self.btn_erase = self._add_tb_button(
            "🧹 Erase",
            self.open_erase_region_dialog,
            "Erase, blur, pixelate or smart-heal a region on image or video",
            "X",
        )
        self.btn_erase.setEnabled(False)
        self.btn_resize = self._add_tb_button(
            "📐 Resize",
            self.open_resize_dialog,
            "Resize / resample image by pixels or %, or CapCut-style video reframe",
            "Ctrl+R",
        )
        self.btn_resize.setEnabled(False)
        self.btn_paste = self._add_tb_button(
            "📋 Paste",
            self.paste_image_overlay,
            "Paste image from clipboard as a movable/resizable floating overlay",
            "Ctrl+V",
        )
        self.btn_paste.setEnabled(False)
        self.btn_rot_left = self._add_tb_button(
            "↺",
            self.rotate_left,
            "Rotate 90° Counter-Clockwise",
            "L",
        )
        self.btn_rot_left.setEnabled(False)
        self.btn_rot_right = self._add_tb_button(
            "↻",
            self.rotate_right,
            "Rotate 90° Clockwise",
            "R",
        )
        self.btn_rot_right.setEnabled(False)
        self.btn_crop = self._add_tb_button(
            "✂ Crop",
            self.trigger_crop_action,
            "Show border crop handles (or drag a box), then press C or Enter to apply the crop",
            "C",
        )
        self.btn_crop.setEnabled(False)
        self.btn_color = self._add_tb_button(
            "Color", self.toggle_color_bar, "Adjust brightness & contrast for images and videos", "B", checkable=True
        )
        self.btn_undo = self._add_tb_button("Undo", self.undo_edit, "Undo last image edit", "Ctrl+Z")
        self.btn_undo.setEnabled(False)
        self.btn_save = self._add_tb_button("Save", self.save_current, "Save changes (Ctrl+Shift+S for Save As)", "Ctrl+S")
        self.btn_save.setEnabled(False)

        # Compress ▾ : click = compress with the current preset; arrow = choose the preset.
        self.compress_mode: str = COMPRESSION_MODES[0][1]
        self.compress_menu = QMenu(self)
        self._compress_group = QActionGroup(self.compress_menu)
        self._compress_actions = {}
        for label, mode_id in COMPRESSION_MODES:
            act = self.compress_menu.addAction(label, lambda m=mode_id: self.set_compression_mode(m))
            act.setCheckable(True)
            self._compress_group.addAction(act)
            self._compress_actions[mode_id] = act
        self.btn_compress = self._add_tb_dropdown(
            "Compress", "", self.compress_menu, "compressButton", slot=self.compress_current_variant
        )
        self.btn_compress.setEnabled(False)
        self.toolbar.addSeparator()

        # Slideshow ▾ : click = start/stop; arrow = interval & shuffle.
        self.slideshow_menu = QMenu(self)
        options = QWidget(self.slideshow_menu)
        options_layout = QHBoxLayout(options)
        options_layout.setContentsMargins(12, 6, 12, 6)
        options_layout.addWidget(QLabel("Interval", options))
        self.spin_interval = QDoubleSpinBox(options)
        self.spin_interval.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.spin_interval.setRange(0.5, 120.0)
        self.spin_interval.setSingleStep(0.5)
        self.spin_interval.setDecimals(1)
        self.spin_interval.setSuffix(" s")
        self.spin_interval.setValue(self.slideshow_interval_sec)
        self.spin_interval.valueChanged.connect(self._on_interval_changed)
        options_layout.addWidget(self.spin_interval)
        self.chk_shuffle = QCheckBox("Shuffle", options)
        self.chk_shuffle.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.chk_shuffle.toggled.connect(self._on_shuffle_toggled)
        options_layout.addWidget(self.chk_shuffle)
        options_action = QWidgetAction(self.slideshow_menu)
        options_action.setDefaultWidget(options)
        self.slideshow_menu.addAction(options_action)
        self.slideshow_menu.addSeparator()
        self._slideshow_video_group = QActionGroup(self.slideshow_menu)
        self._slideshow_video_actions = {}
        for mode_id, label in (
            ("finish", "Videos: Wait until video ends"),
            ("interval", "Videos: Preview for interval"),
        ):
            act = self.slideshow_menu.addAction(label, lambda m=mode_id: self.set_slideshow_video_mode(m))
            act.setCheckable(True)
            self._slideshow_video_group.addAction(act)
            self._slideshow_video_actions[mode_id] = act
        self.btn_slideshow = self._add_tb_dropdown(
            "▶ Slideshow", "Start/stop the slideshow  (W / F5) — arrow: interval, shuffle & video mode",
            self.slideshow_menu, "slideshowButton", slot=self.toggle_slideshow, checkable=True,
        )
        self.btn_shuffle_jump = self._add_tb_button(
            "🎲 Random",
            self.random_item,
            "Jump to a random file in the current folder",
            "Ctrl+M",
        )
        self.btn_shuffle_jump.setEnabled(False)
        self.btn_goto = self._add_tb_button(
            "🔎 Go To",
            self.show_goto_dialog,
            "Go to file by index number or name",
            "Ctrl+G",
        )
        self.btn_goto.setEnabled(False)
        self.toolbar.addSeparator()

        self.btn_fit = self._add_tb_button("Fit", self._on_key_zero, "Fit image to window / reset video zoom", "0")
        self.btn_actual = self._add_tb_button("1:1", self.canvas.zoom_actual, "Actual pixel size (100%)", "1")
        self.btn_fullscreen = self._add_tb_button("⛶", self.toggle_fullscreen, "Toggle fullscreen", "F / F11")
        self.btn_info = self._add_tb_button(
            "Info", self.show_media_info_dialog, "Media Inspector: compression ratio, bitrate, codec, EXIF & tech specs", "I / Ctrl+I"
        )
        self.btn_info.setEnabled(False)
        self.btn_settings = self._add_tb_button(
            "⚙",
            self.show_settings_dialog,
            "Settings: theme, mouse wheel, sorting & defaults",
            "Ctrl+,",
        )

        # Responsive toolbar priority lists:
        # `_anchor_tb_buttons` stay visible even on compact windows;
        # `_responsive_tb_buttons` are shown progressively as window width increases and fold into `⋯` when narrow.
        self._anchor_tb_buttons = [
            self.btn_file,
            self.btn_open,
            self.btn_prev,
            self.btn_next,
            self.btn_edit,
            self.btn_crop,
            self.btn_save,
        ]
        self._responsive_tb_buttons = [
            # Tier 1: Default window buttons (fit comfortably at 1180px)
            self.btn_undo,
            self.btn_caption,
            self.btn_color,
            self.btn_compress,
            self.btn_slideshow,
            self.btn_fit,
            self.btn_actual,
            self.btn_fullscreen,
            self.btn_info,
            # Tier 2: Wide-screen buttons promoted from the ⋯ / Edit menus
            self.btn_draw,
            self.btn_erase,
            self.btn_resize,
            self.btn_paste,
            self.btn_rot_left,
            self.btn_rot_right,
            self.btn_shuffle_jump,
            self.btn_goto,
            self.btn_settings,
        ]

        # Spacer & 3-dots More Options button
        self.btn_more = QPushButton(self.top_bar)
        self.btn_more.setObjectName("moreButton")
        self.btn_more.setIcon(three_dots_icon(size=22))
        self.btn_more.setIconSize(QSize(20, 20))
        self.btn_more.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_more.setToolTip("More Options (3 dots menu)")
        self.btn_more.clicked.connect(lambda: self.show_more_options_menu(self.btn_more))
        top_layout.addWidget(self.btn_more)

        self._overflow_button = self.toolbar.findChild(QToolButton, "qt_toolbar_ext_button")
        if self._overflow_button is not None:
            self._overflow_button.setIcon(chevron_icon())
            self._overflow_button.setToolTip("More toolbar buttons")

        # Floating top-right controls for fullscreen mode
        self.fs_overlay = FullscreenControls(self)
        self.fs_overlay.moreClicked.connect(lambda: self.show_more_options_menu(self.fs_overlay.btn_more))
        self.fs_overlay.restoreClicked.connect(self.toggle_fullscreen)
        self.fs_overlay.closeClicked.connect(self.close)

        # Status Bar
        self.status = QStatusBar(self)
        self.setStatusBar(self.status)

        self.lbl_position = QLabel("[0 / 0]")
        self.lbl_filename = QLabel("No file loaded")
        self.lbl_dimensions = QLabel("")
        self.lbl_zoom = QLabel("")
        self.lbl_modified = QLabel("")
        self.lbl_modified.setObjectName("modifiedLabel")
        self.lbl_progress = QLabel("")
        self.lbl_progress.setObjectName("modifiedLabel")
        self.lbl_progress.setVisible(False)
        self.status_progress = QProgressBar(self.status)
        self.status_progress.setTextVisible(False)
        self.status_progress.setFixedSize(120, 8)
        self.status_progress.setVisible(False)

        self.status.addWidget(self.lbl_position)
        self.status.addWidget(self.lbl_filename, 1)
        self.status.addPermanentWidget(self.lbl_progress)
        self.status.addPermanentWidget(self.status_progress)
        self.status.addPermanentWidget(self.lbl_modified)
        self.status.addPermanentWidget(self.lbl_dimensions)
        self.status.addPermanentWidget(self.lbl_zoom)
        self._relayout_responsive_toolbar()

    def _relayout_responsive_toolbar(self) -> None:
        """Progressively show or hide toolbar buttons based on window width so wide screens
        expose extra tools from the ⋯ menu and narrower screens fold buttons cleanly into ⋯."""
        if not hasattr(self, "_responsive_tb_buttons"):
            return
        anchor_w = sum(max(44, b.sizeHint().width()) + 6 for b in self._anchor_tb_buttons) + 76
        avail = max(0, self.width() - anchor_w)
        used = 0
        for btn in self._responsive_tb_buttons:
            act = getattr(btn, "_tb_action", None)
            if act is None:
                continue
            bw = max(44, btn.sizeHint().width()) + 6
            if used + bw <= avail:
                act.setVisible(True)
                used += bw
            else:
                act.setVisible(False)

    def toggle_color_bar(self) -> None:
        """Toggle visibility of the brightness/contrast bar."""
        visible = not self.color_bar.isVisible()
        self.color_bar.setVisible(visible)
        self.btn_color.setChecked(visible)
        if visible:
            self.color_bar.slider_brightness.setFocus()

    def _on_color_changed(self, brightness: int, contrast: int) -> None:
        if self.current_is_video:
            self.video_view.set_color_scaling(brightness, contrast)
        elif self.document is not None:
            self._show_color_preview(brightness, contrast)
        self._update_ui_state()

    def _show_color_preview(self, brightness: int, contrast: int) -> None:
        self._color_generation += 1
        self._color_full_timer.stop()
        if brightness == 0 and contrast == 0:
            self.canvas.set_display_image(None)
            return
        preview = self._color_preview_source()
        self.canvas.set_display_image(adjust_qimage_color(preview, brightness, contrast))
        if preview is not self.document.current:
            self._color_full_timer.start()

    def _color_preview_source(self) -> QImage:
        """The document image scaled to the pixels it covers on screen (the image itself when
        that is about full size). A 12 MP photo recolours in ~60 ms; its preview in a few ms."""
        image = self.document.current
        dpr = self.canvas.devicePixelRatioF()
        scale = self.canvas.zoom_scale * dpr
        if scale >= 0.75:
            return image
        size = QSize(max(1, round(image.width() * scale)), max(1, round(image.height() * scale)))
        key = image.cacheKey()
        if self._color_proxy is None or self._color_proxy[0] != key or self._color_proxy[1] != size:
            proxy = image.scaled(size, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
            self._color_proxy = (key, size, proxy)
        return self._color_proxy[2]

    def _render_full_color(self) -> None:
        if self.document is None or self.current_is_video or self.color_bar.is_neutral:
            return
        generation, source = self._color_generation, self.document.current
        brightness, contrast = self.color_bar.brightness, self.color_bar.contrast
        emit = self._colorRendered.emit

        def work() -> None:
            try:
                emit(generation, adjust_qimage_color(source, brightness, contrast))
            except (RuntimeError, TypeError):  # window closed meanwhile
                pass

        QThreadPool.globalInstance().start(work)

    def _on_full_color_rendered(self, generation: int, image: QImage) -> None:
        # Stale if the sliders moved, the file changed or the image was edited since.
        if generation == self._color_generation and self.document is not None and not self.current_is_video:
            self.canvas.set_display_image(image)

    def _show_document(self, reset_view: bool) -> None:
        """Put the (edited) document on the canvas, keeping any brightness/contrast applied."""
        self.canvas.set_image(self.document.current, reset_view=reset_view)
        self._color_proxy = None
        if not self.color_bar.is_neutral:
            self._show_color_preview(self.color_bar.brightness, self.color_bar.contrast)

    def reset_color_adjustments(self, update_view: bool = True) -> None:
        """Reset brightness and contrast back to 0 (optionally without re-rendering)."""
        self._color_generation += 1
        self._color_full_timer.stop()
        self._color_proxy = None
        self.color_bar.reset()
        if update_view:
            self._on_color_changed(0, 0)

    def save_adjusted_image(self) -> Optional[Path]:
        """Save the color-adjusted image (or current video frame) as a new image in the current folder."""
        cur = self.navigator.current_file
        if cur is None:
            return None
        if self.current_is_video:
            frame = self.video_view.grab_current_frame()
            if frame is None or frame.isNull():
                QMessageBox.warning(self, __app_name__, "Could not capture the current video frame.")
                return None
            pos_sec = max(0, int(self.video_view.player.position() / 1000))
            source, target, what = frame, _next_variant_path(cur, f"frame_{pos_sec}s_color", ".png"), "video frame"
        elif self.document is not None:
            source, target, what = self.document.current, _next_variant_path(cur, "color", cur.suffix or ".png"), "image"
        else:
            return None

        adjusted = adjust_qimage_color(source, self.color_bar.brightness, self.color_bar.contrast)
        try:
            save_qimage_atomic(adjusted, target)
        except Exception as exc:
            QMessageBox.critical(self, "Save Error", f"Could not save adjusted {what}:\n{exc}")
            return None
        self.navigator.load_target(cur)
        self._update_ui_state()
        self.status.showMessage(f"💾 Saved {what} as new image: {target.name} (Press → to view)", 8000)
        return target

    def _add_tb_dropdown(
        self, text: str, tooltip: str, menu: QMenu, object_name: str, slot=None, checkable: bool = False
    ) -> QToolButton:
        """Toolbar button with a menu: with `slot` the main part runs it and the arrow opens the menu."""
        btn = QToolButton(self)
        btn.setObjectName(object_name)
        btn.setText(text)
        btn.setToolTip(tooltip)
        btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        btn.setMenu(menu)
        btn.setCheckable(checkable)
        if slot is None:
            btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        else:
            btn.setPopupMode(QToolButton.ToolButtonPopupMode.MenuButtonPopup)
            btn.clicked.connect(lambda _checked=False: slot())
        btn._tb_action = self.toolbar.addWidget(btn)
        return btn

    def set_compression_mode(self, mode: str) -> None:
        if mode not in self._compress_actions:
            return
        self.compress_mode = mode
        self._compress_actions[mode].setChecked(True)
        label = next(name for name, m in COMPRESSION_MODES if m == mode)
        self.btn_compress.setToolTip(f"Compress & save as a variant in the same folder  (K)\nPreset: {label} — arrow to change")
        self.app_settings.compression_mode = mode

    def _add_tb_button(
        self,
        text: str,
        slot,
        tooltip: str,
        shortcut: Optional[str] = None,
        checkable: bool = False,
    ) -> QPushButton:
        btn = QPushButton(text, self)
        btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        btn.setToolTip(f"{tooltip}  ({shortcut})" if shortcut else tooltip)
        btn.setCheckable(checkable)
        btn.clicked.connect(lambda _checked=False: slot())
        btn._tb_action = self.toolbar.addWidget(btn)
        return btn

    def _build_shortcuts(self) -> None:
        # Every key is bound in exactly one place. Letter/symbol commands live here as
        # window-wide QActions; keys that a focused widget (slider, spin box) may need to
        # consume itself — arrows, Home/End, Page Up/Down, Space, Enter, Esc — are handled
        # in keyPressEvent, which Qt only reaches when the focused widget ignores the key.
        # Context-dependent keys (I, O, [, ], T, M) dispatch on image vs. video mode.
        self._shortcut_table = [
            (("Ctrl+N",), self.new_empty_window, "Ctrl+N", "New empty window (paste copied image with Ctrl+V, save with Ctrl+S)"),
            (("O", "Ctrl+O"), self._on_key_o, "O / Ctrl+O", "Open file (O marks video Out-point)"),
            (("Ctrl+W", "Ctrl+Q"), self.close, "Ctrl+W / Ctrl+Q", "Close window"),
            (("Ctrl+S",), self.save_current, "Ctrl+S", "Save changes (or save newly pasted image)"),
            (("Ctrl+Shift+S",), self.save_as_dialog, "Ctrl+Shift+S", "Save As..."),
            (("Ctrl+P",), self.open_pdf_export_dialog, "Ctrl+P", "Export image to PDF (Fit / A4 / Letter / 4-Up Passport ID + Target KB)"),
            (("Ctrl+,",), self.show_settings_dialog, "Ctrl+,", "Settings (theme, wheel, sorting, defaults...)"),
            (("Ctrl+Z",), self.undo_edit, "Ctrl+Z", "Undo last edit"),
            (("Ctrl+M",), self.random_item, "Ctrl+M", "Jump to random file in folder"),
            (("Ctrl+G",), self.show_goto_dialog, "Ctrl+G", "Go to file by number or name"),
            (("Ctrl+U",), self.open_url_dialog, "Ctrl+U", "Open network stream / video URL"),
            (("Ctrl+T",), self.show_jump_to_time_dialog, "Ctrl+T", "Video/Audio: jump to timestamp (e.g. 1:30, 50%, +30s)"),
            (("Ctrl+B",), self.add_video_bookmark, "Ctrl+B", "Video/Audio: add bookmark at current timestamp"),
            (("Shift+V",), self.cycle_video_subtitles, "Shift+V", "Video: cycle / toggle subtitle tracks"),
            (("Shift+U",), self.cycle_video_audio_track, "Shift+U", "Video: cycle audio tracks"),
            (("Alt+G",), lambda: self.adjust_subtitle_delay(-100), "Alt+G / Alt+H", "Video: subtitle delay -100 ms / +100 ms"),
            (("Alt+H",), lambda: self.adjust_subtitle_delay(100), None, None),
            (("Shift+PgUp",), lambda: self.jump_video_marker(-1), "Shift+PgUp / PgDn", "Video/Audio: previous / next chapter or bookmark"),
            (("Shift+PgDown",), lambda: self.jump_video_marker(1), None, None),
            (("Alt+T",), self.toggle_always_on_top, "Alt+T", "Toggle Always on Top"),
            (("Ctrl+H",), self.toggle_minimal_mode, "Ctrl+H", "Toggle Minimal / Picture-in-Picture mode"),
            (("S",), self.save_video_frame, "S", "Video: save current frame next to video as PNG"),
            (("I", "Ctrl+I"), self._on_key_i, "I / Ctrl+I", "Media Inspector (I marks video In-point)"),
            (("Shift+I",), self.toggle_info_overlay, "Shift+I", "Toggle info HUD overlay"),
            (("R",), self.rotate_right, "R / L", "Rotate 90° Right / Left"),
            (("L",), self.rotate_left, None, None),
            (("H",), self.flip_horizontal, "H / V", "Flip Horizontal / Vertical"),
            (("V",), self.flip_vertical, None, None),
            (("C",), self.trigger_crop_action, "C", "Border Crop (with aspect pills) on image — Spatial Area Crop on video"),
            (("Ctrl+Y",), self.apply_crop, "Ctrl+Y", "Apply crop selection"),
            (("X",), self.open_erase_region_dialog, "X / Del", "Erase / blur / pixelate / heal a region on image or video"),
            (("Delete", "Backspace"), self.delete_selected_region, None, None),
            (("D",), self.toggle_draw_bar, "D", "Draw & Annotate (Pen, Marker, Arrow, Box, Step ①, Loupe 🔍, Spotlight 🔦)"),
            (("P",), self.toggle_eyedropper, "P / Alt+Click", "Eyedropper: pick pixel color & copy #HEX to clipboard"),
            (("Ctrl+R",), self.open_resize_dialog, "Ctrl+R", "Resize / Resample image or reframe video"),
            (("G",), self._on_key_g, "G", "Video: export clip (or [In, Out] range) as animated GIF"),
            (("Shift+D",), lambda: self.apply_image_filter("doc_scan"), "Shift+D", "Clean Document / Receipt Scan filter (whiten paper & sharpen ink)"),
            (("Shift+G",), lambda: self.apply_image_filter("grayscale"), "Shift+G / S / A / N", "Quick Filters: Grayscale / Sharpen (Video: 4×4 Storyboard) / Auto-Levels / Invert"),
            (("Shift+S",), self._on_key_shift_s, None, None),
            (("Shift+A",), lambda: self.apply_image_filter("auto_levels"), None, None),
            (("Shift+N",), lambda: self.apply_image_filter("invert"), None, None),
            (("Shift+Delete", "Shift+Backspace"), self.move_current_to_trash, "Shift+Del", "Move current file to OS Trash / Recycle Bin"),
            (("B",), self._on_key_b, "B / Shift+B", "Video: save screencap to Screenshots — Image (or Shift+B): Brightness / Contrast"),
            (("Shift+B",), self.toggle_color_bar, None, None),
            (("A", "Shift+T"), self.open_caption_dialog, "A / Shift+T", "Add caption text with background, font & size"),
            (("K", "Ctrl+K"), self.compress_current_variant, "K", "1-Click Compress (or WhatsApp Web video export)"),
            (("W", "F5"), self.toggle_slideshow, "W / F5", "Toggle Slideshow"),
            (("[",), self._on_key_bracket_left, "[ / ]", "Video: mark In / Out — Images: slideshow faster / slower"),
            (("]",), self._on_key_bracket_right, None, None),
            (("T",), self._on_key_t, "T", "Video: export trimmed clip — Image: add caption text"),
            (("M",), self._on_key_m, "M", "Mute / unmute video"),
            (("F", "F11"), self.toggle_fullscreen, "F / F11 / Double-Click", "Toggle Fullscreen"),
            (("+", "="), self._on_key_plus, "+ / - or Wheel", "Zoom image — video: playback speed up / down (Wheel: volume)"),
            (("-",), self._on_key_minus, None, None),
            (("Ctrl++", "Ctrl+="), self._on_key_ctrl_plus, "Ctrl + / - / Wheel", "Zoom video (drag to pan) or image"),
            (("Ctrl+-",), self._on_key_ctrl_minus, None, None),
            ((",",), lambda: self._on_key_frame_step(-1), ", / .", "Video: step one frame back / forward"),
            ((".",), lambda: self._on_key_frame_step(1), None, None),
            (("Ctrl+C",), self.copy_image_to_clipboard, "Ctrl+C", "Copy image (or current video frame)"),
            (("Ctrl+Shift+C",), self.copy_file_path, "Ctrl+Shift+C", "Copy file path"),
            (("Ctrl+V",), self.paste_image_overlay, "Ctrl+V / Ctrl+Shift+V", "Paste clipboard image (into empty window or floating overlay)"),
            (("Ctrl+Shift+V",), self.insert_overlay_from_file_dialog, None, None),
            (("F2",), self.rename_current_file, "F2", "Rename file"),
            (("0", "Ctrl+0"), self._on_key_zero, "0 / Ctrl+0 / 1", "Fit to window (or reset video zoom) / 100% 1:1 size"),
            (("1",), self.canvas.zoom_actual, None, None),
            (("Ctrl+A",), self.canvas.select_all, "Ctrl+A", "Select whole image for cropping"),
        ]
        for sequences, handler, _keys_label, _help in self._shortcut_table:
            act = QAction(self)
            act.setShortcuts([QKeySequence(seq) for seq in sequences])
            # Call without arguments: triggered(bool) would otherwise be passed into
            # handlers with default parameters (e.g. zoom_in(factor=False)).
            act.triggered.connect(lambda _checked=False, fn=handler: fn())
            self.addAction(act)

    _KEYPRESS_HELP = [
        ("← / →", "Previous / Next file in folder"),
        ("Ctrl / Shift / Alt + ← / →", "Video seek: Ctrl ±10 s, Shift ±5 s, Alt ±30 s, Ctrl+Shift ±60 s"),
        ("Home / End, PgUp / PgDn", "First / Last file, Previous / Next file"),
        ("Space or Click", "Play / Pause video (hold Space + drag to pan image)"),
        ("Enter", "Apply crop selection, otherwise toggle fullscreen"),
        ("Esc", "Close panel / clear trim or crop / stop slideshow / exit fullscreen"),
    ]

    def _on_key_o(self) -> None:
        if self.current_is_video:
            self._mark_trim_out()
        else:
            self.open_file_dialog()

    def _on_key_i(self) -> None:
        ctrl_held = bool(QApplication.keyboardModifiers() & Qt.KeyboardModifier.ControlModifier)
        if self.current_is_video and not ctrl_held:
            self._mark_trim_in()
        else:
            self.show_media_info_dialog()

    def _on_key_bracket_left(self) -> None:
        if self.current_is_video:
            self._mark_trim_in()
        else:
            self.spin_interval.setValue(self.spin_interval.value() - 0.5)

    def _on_key_bracket_right(self) -> None:
        if self.current_is_video:
            self._mark_trim_out()
        else:
            self.spin_interval.setValue(self.spin_interval.value() + 0.5)

    def _on_key_plus(self) -> None:
        if self.current_is_video:
            self.status.showMessage(f"Speed {self.video_view.step_speed(1):g}×", 1500)
        else:
            self.canvas.zoom_in()

    def _on_key_minus(self) -> None:
        if self.current_is_video:
            self.status.showMessage(f"Speed {self.video_view.step_speed(-1):g}×", 1500)
        else:
            self.canvas.zoom_out()

    def _on_key_ctrl_plus(self) -> None:
        if self.current_is_video:
            self.video_view.zoom_in()
        else:
            self.canvas.zoom_in()

    def _on_key_ctrl_minus(self) -> None:
        if self.current_is_video:
            self.video_view.zoom_out()
        else:
            self.canvas.zoom_out()

    def _on_key_zero(self) -> None:
        if self.current_is_video:
            self.video_view.reset_zoom()
        else:
            self.canvas.zoom_fit()

    def _on_key_frame_step(self, direction: int) -> None:
        if self.current_is_video:
            self.video_view.step_frame(direction)

    def _on_key_t(self) -> None:
        if self.current_is_video:
            self.video_view.execute_trim()
        else:
            self.open_caption_dialog()

    def _on_key_m(self) -> None:
        if self.current_is_video:
            self.video_view.toggle_mute()

    def _on_key_g(self) -> None:
        if self.current_is_video:
            self.export_gif_video()

    def _on_key_shift_s(self) -> None:
        if self.current_is_video:
            self.export_video_storyboard()
        else:
            self.apply_image_filter("sharpen")

    def _on_key_b(self) -> None:
        if self.current_is_video:
            self.save_video_screencap()
        else:
            self.toggle_color_bar()

    def _mark_trim_in(self) -> None:
        self.video_view.set_trim_in()
        self.status.showMessage(f"✂ Mark In: {_format_ms(self.video_view.trim_in_ms or 0)}", 3000)

    def _mark_trim_out(self) -> None:
        self.video_view.set_trim_out()
        self.status.showMessage(f"✂ Mark Out: {_format_ms(self.video_view.trim_out_ms or 0)}", 3000)

    # ------------------------------------------------------------------
    # Keyboard handling (keys a focused widget may consume first)
    # ------------------------------------------------------------------

    def keyPressEvent(self, event: QKeyEvent) -> None:
        key = event.key()
        mods = event.modifiers()
        shift = bool(mods & Qt.KeyboardModifier.ShiftModifier)
        ctrl = bool(mods & Qt.KeyboardModifier.ControlModifier)
        alt = bool(mods & Qt.KeyboardModifier.AltModifier)

        if key in (Qt.Key.Key_Right, Qt.Key.Key_Left):
            forward = key == Qt.Key.Key_Right
            if self.current_is_video and (ctrl or shift or alt):
                if ctrl and shift:
                    sec = 60  # VLC long jump: ±1 minute
                elif alt:
                    sec = 30  # ±30 seconds
                elif ctrl:
                    sec = 10  # VLC multi-second jump: ±10 seconds
                else:
                    sec = 5   # Short jump: ±5 seconds
                delta_ms = (sec * 1000) if forward else (-sec * 1000)
                new_pos = self.video_view.seek_relative_ms(delta_ms)
                if new_pos is not None:
                    arrow = "⏩" if forward else "⏪"
                    sign = "+" if forward else "-"
                    dur = self.video_view.player.duration()
                    self.status.showMessage(
                        f"{arrow} {sign}{sec}s  ({_format_ms(new_pos)} / {_format_ms(dur)})",
                        2000,
                    )
            elif forward:
                self.next_item()
            else:
                self.prev_item()
        elif key in (Qt.Key.Key_PageDown, Qt.Key.Key_PageUp):
            self.next_item() if key == Qt.Key.Key_PageDown else self.prev_item()
        elif key == Qt.Key.Key_Home:
            self.first_item()
        elif key == Qt.Key.Key_End:
            self.last_item()
        elif key == Qt.Key.Key_Space:
            if self.current_is_video:
                self.video_view.toggle_play_pause()
            elif not event.isAutoRepeat():
                self.canvas.set_space_pressed(True)
        elif key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if not self.current_is_video and self.canvas.draw_mode:
                self.apply_draw_annotations()
            elif not self.current_is_video and self.canvas.has_overlay:
                self.stamp_paste_overlay()
            elif not self.current_is_video and not self.canvas.selection.isNull():
                self.apply_crop()
            else:
                self.toggle_fullscreen()
        elif key == Qt.Key.Key_Escape:
            self._on_escape()
        else:
            super().keyPressEvent(event)
            return
        event.accept()

    def _on_escape(self) -> None:
        if not self.current_is_video and self.canvas.eyedropper_mode:
            self.canvas.set_eyedropper_mode(False)
            self.status.showMessage("Eyedropper cancelled.", 2000)
        elif not self.current_is_video and self.canvas.draw_mode:
            self.cancel_draw_annotations()
        elif not self.current_is_video and self.canvas.has_overlay:
            self.cancel_paste_overlay()
        elif self.color_bar.isVisible():
            self.toggle_color_bar()
        elif self.current_is_video and self.video_view.is_zoomed:
            self.video_view.reset_zoom()
            self.status.showMessage("Video zoom reset (100%).", 1500)
        elif self.current_is_video and self.video_view.has_trim_points():
            self.video_view.clear_trim()
            self.status.showMessage("Trim markers cleared.", 2000)
        elif not self.current_is_video and not self.canvas.selection.isNull():
            self.canvas.clear_selection()
        elif self.slideshow_active:
            self.set_slideshow(False)
        elif self._minimal_mode:
            self.toggle_minimal_mode(False)
        elif self.isFullScreen():
            self.toggle_fullscreen()

    def keyReleaseEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Space and not event.isAutoRepeat():
            self.canvas.set_space_pressed(False)
            event.accept()
            return
        super().keyReleaseEvent(event)

    # ------------------------------------------------------------------
    # Drag and Drop
    # ------------------------------------------------------------------

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent) -> None:
        urls = event.mimeData().urls()
        if not urls:
            return
        url = urls[0]
        local_path = url.toLocalFile()
        if local_path:
            p = Path(local_path)
            if p.is_file() and is_subtitle_file(p) and self.current_is_video:
                self.video_view.load_subtitle_file(p, announce=True)
                self.status.showMessage(f"Loaded subtitles: {p.name}", 2500)
                return
            shift_held = bool(QApplication.keyboardModifiers() & Qt.KeyboardModifier.ShiftModifier)
            if shift_held and not self.current_is_video and self.document is not None and p.is_file():
                img = load_qimage_fast(p)
                if img is not None and not img.isNull():
                    self.start_paste_overlay(img)
                    return
            self.open_path(p)
        elif url.scheme().lower() in ("http", "https", "rtsp", "rtmp", "mms"):
            self.open_stream_url(url.toString())

    # ------------------------------------------------------------------
    # Opening & Cycling Media in Folder
    # ------------------------------------------------------------------

    @property
    def _active_media_path(self) -> Optional[Path]:
        """Current file in folder navigator, or the placeholder target path for an unsaved pasted image."""
        if self.navigator.current_file is not None:
            return self.navigator.current_file
        if self.document is not None and not self.current_is_video:
            return self.document.path
        return None

    def new_empty_window(self) -> "HakuViewWindow":
        """Spawn a new empty HakuView window (Ctrl+N) ready for pasting an image (Ctrl+V) & saving (Ctrl+S)."""
        default_dir = self.navigator.folder
        if default_dir is None and self._default_save_dir is not None:
            default_dir = self._default_save_dir
        child = HakuViewWindow(
            initial_path=None,
            check_updates=False,
            default_save_dir=default_dir,
        )
        if self.isVisible() and not self.isFullScreen():
            pos = self.pos()
            child.move(pos.x() + 28, pos.y() + 28)
        _OPEN_WINDOWS.add(child)
        child.destroyed.connect(lambda _obj=None, w=child: _OPEN_WINDOWS.discard(w))
        child.show()
        child.raise_()
        child.activateWindow()
        child.status.showMessage(
            "✨ New empty window — press Ctrl+V to paste a copied image, then Ctrl+S to save.",
            5000,
        )
        return child

    def open_file_dialog(self) -> None:
        if not self._confirm_discard_or_save():
            return
        last = Path(self.app_settings.last_folder) if self.app_settings.last_folder else None
        if self.navigator.folder:
            start_dir = str(self.navigator.folder)
        elif last is not None and last.is_dir():
            start_dir = str(last)
        else:
            start_dir = str(Path.home())
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Open Image or Video",
            start_dir,
            f"Media Files ({' '.join('*' + ext for ext in sorted(SUPPORTED_EXTENSIONS))});;All Files (*)",
        )
        if file_path:
            self.open_path(Path(file_path))

    def open_path(self, path: Path, pick_random: bool = False) -> bool:
        if not self._confirm_discard_or_save():
            return False
        selected = self.navigator.load_target(path, pick_random=pick_random)
        if selected is None:
            QMessageBox.warning(
                self,
                __app_name__,
                f"No supported images or videos found in:\n{path}",
            )
            return False
        if self.app_settings.remember_session and self.navigator.folder is not None:
            self.app_settings.add_recent_folder(str(self.navigator.folder))
        return self._display_current_file()

    def open_recent_folder(self, folder: str) -> bool:
        if not Path(folder).is_dir():
            self.app_settings.recent_folders = [f for f in self.app_settings.recent_folders if f != folder]
            self.status.showMessage(f"⚠ Folder no longer exists, removed from the list: {folder}", 5000)
            return False
        return self.open_path(Path(folder))

    def clear_recent_folders(self) -> None:
        self.app_settings.recent_folders = []
        self.status.showMessage("Recent folders cleared.", 2500)

    def show_goto_dialog(self) -> Optional[Path]:
        if self.navigator.count == 0:
            self.status.showMessage("Open a file or folder first.", 2500)
            return None
        from .goto_dialog import GoToFileDialog

        dlg = GoToFileDialog(self.navigator.files, self.navigator.index, self)
        if dlg.exec() != QDialog.DialogCode.Accepted or dlg.selected_index is None:
            return None
        return self.go_to_index(dlg.selected_index)

    def go_to_index(self, index: int) -> Optional[Path]:
        if not 0 <= index < self.navigator.count:
            return None

        def move() -> Path:
            self.navigator.index = index
            return self.navigator.files[index]

        return self._navigate(move)

    def _navigate(self, move) -> Optional[Path]:
        """Run a FolderNavigator move (after the unsaved-changes prompt) and display the result."""
        if self.navigator.count == 0:
            return None
        if not self._confirm_discard_or_save():
            return self.navigator.current_file
        target = move()
        if target is not None:
            self._display_current_file()
        return target

    def next_item(self) -> Optional[Path]:
        if self.slideshow_active and self.slideshow_random:
            return self._navigate(self.navigator.random_file)
        return self._navigate(self.navigator.next)

    def prev_item(self) -> Optional[Path]:
        return self._navigate(self.navigator.prev)

    def first_item(self) -> Optional[Path]:
        return self._navigate(self.navigator.first)

    def last_item(self) -> Optional[Path]:
        return self._navigate(self.navigator.last)

    def random_item(self) -> Optional[Path]:
        return self._navigate(self.navigator.random_file)

    def _display_current_file(self) -> bool:
        self.reset_color_adjustments(update_view=False)
        self.canvas.set_message(None)
        self._watch_current()
        current = self.navigator.current_file
        if current is None:
            self.document = None
            if self._video_view is not None:
                self._video_view.stop()
            self.canvas.set_image(None)
            self.stack.setCurrentWidget(self.canvas)
            self._update_ui_state()
            return False

        if is_playable_media(current):
            self.current_is_video = True
            self.current_is_audio = is_audio_file(current)
            self._current_stream_url = None
            self.document = None
            self.stack.setCurrentWidget(self.video_view)
            self.video_view.load_video(
                current,
                slideshow_active=self.slideshow_active,
                is_audio=self.current_is_audio,
                bookmarks=self.app_settings.get_bookmarks(str(current)),
            )
            if self.slideshow_active:
                self._start_slideshow_timer()
            self._update_ui_state()
            self.cache.preload_neighbors(self.navigator.neighbors(radius=2))
            return True

        # Image file
        self.current_is_video = False
        self.current_is_audio = False
        self._current_stream_url = None
        if self._video_view is not None:
            self._video_view.stop()
        self.stack.setCurrentWidget(self.canvas)

        qimg = self.cache.get(current)
        if qimg is None or qimg.isNull():
            self.document = None
            self.canvas.set_image(None)
            self.canvas.set_message(f"Can't open {current.name}\n\n{describe_load_failure(current)}\n\n← / → to keep browsing")
            self._update_ui_state()
            return False

        self.document = ImageDocument(current, qimg)
        self.canvas.set_image(qimg, reset_view=True, movie_path=current)
        if self._info_visible:
            self.canvas.set_info_overlay(True, self._build_info_text())

        if self.slideshow_active:
            self._start_slideshow_timer()

        self._update_ui_state()
        self.cache.preload_neighbors(self.navigator.neighbors(radius=2))
        return True

    # ------------------------------------------------------------------
    # Image Editing (Rotate, Flip, Crop, Undo, Save)
    # ------------------------------------------------------------------

    def _apply_edit(self, operation, reset_view: bool) -> None:
        if self.document is None or self.current_is_video:
            return
        operation(self.document)
        self._show_document(reset_view)
        self._update_ui_state()

    def rotate_left(self) -> None:
        if self.current_is_video:
            self.video_view.transform_video("rot_left")
            return
        if self.canvas.has_overlay:
            self.canvas.transform_overlay("rotate_left")
            return
        self._apply_edit(ImageDocument.rotate_left, reset_view=True)

    def rotate_right(self) -> None:
        if self.current_is_video:
            self.video_view.transform_video("rot_right")
            return
        if self.canvas.has_overlay:
            self.canvas.transform_overlay("rotate_right")
            return
        self._apply_edit(ImageDocument.rotate_right, reset_view=True)

    def flip_horizontal(self) -> None:
        if self.current_is_video:
            self.video_view.transform_video("flip_h")
            return
        if self.canvas.has_overlay:
            self.canvas.transform_overlay("flip_h")
            return
        self._apply_edit(ImageDocument.flip_horizontal, reset_view=False)

    def flip_vertical(self) -> None:
        if self.current_is_video:
            self.video_view.transform_video("flip_v")
            return
        if self.canvas.has_overlay:
            self.canvas.transform_overlay("flip_v")
            return
        self._apply_edit(ImageDocument.flip_vertical, reset_view=False)

    # ------------------------------------------------------------------
    # Floating Paste & Stamp Overlay (Ctrl+V / Ctrl+Shift+V)
    # ------------------------------------------------------------------

    def _on_overlay_active_changed(self, active: bool) -> None:
        self.paste_bar.setVisible(active)
        self._update_ui_state()

    def _on_paste_style_changed(self, opacity: int, rounded_pct: int, border: bool) -> None:
        self.canvas.set_overlay_style(opacity=opacity, rounded_pct=rounded_pct, border=border)

    def start_paste_overlay(self, image: QImage) -> bool:
        """Start (or chain) a floating paste overlay over the current image."""
        if self.document is None or self.current_is_video or image is None or image.isNull():
            self.status.showMessage("Open an image first to paste an overlay.", 3000)
            return False
        # If an overlay is already floating, auto-stamp it so you can mash multiple images back-to-back!
        if self.canvas.has_overlay:
            self.stamp_paste_overlay()
        self.paste_bar.reset()
        self.canvas.set_overlay_style(opacity=255, rounded_pct=0, border=False)
        ok = self.canvas.start_overlay(image)
        if ok:
            self.status.showMessage(
                "📌 Floating paste active: drag to move, drag corners to resize, Enter to Stamp (Esc to cancel).",
                5000,
            )
        return ok

    def _read_clipboard_image(self) -> Optional[QImage]:
        cb = QApplication.clipboard()
        img = cb.image()
        if img is not None and not img.isNull():
            return img
        mime = cb.mimeData()
        if mime is not None and mime.hasUrls():
            for url in mime.urls():
                local = url.toLocalFile()
                if local and Path(local).is_file():
                    loaded = load_qimage_fast(local)
                    if loaded is not None and not loaded.isNull():
                        return loaded
        txt = cb.text().strip()
        if txt:
            candidate = Path(txt)
            if candidate.is_file():
                loaded = load_qimage_fast(candidate)
                if loaded is not None and not loaded.isNull():
                    return loaded
        return None

    def _resolve_default_save_folder(self) -> Path:
        if self._default_save_dir is not None and self._default_save_dir.is_dir():
            return self._default_save_dir
        if self.navigator.folder is not None and self.navigator.folder.is_dir():
            return self.navigator.folder
        if self.app_settings.last_folder:
            last = Path(self.app_settings.last_folder)
            if last.is_dir():
                return last
        return resolve_screencap_folder()

    def _next_unsaved_paste_path(self, folder: Optional[Path] = None, ext: str = ".png") -> Path:
        target_dir = folder if (folder is not None and folder.is_dir()) else self._resolve_default_save_folder()
        return next_deduped_paste_path(target_dir, ext=ext)

    def load_pasted_new_image(self, image: QImage) -> bool:
        """Load `image` as the base canvas image in an empty window (unsaved until Ctrl+S)."""
        if image is None or image.isNull():
            return False
        if self._video_view is not None:
            self._video_view.stop()
        self.current_is_video = False
        self.stack.setCurrentWidget(self.canvas)
        self.reset_color_adjustments(update_view=False)

        placeholder = self._next_unsaved_paste_path(ext=".png")
        self.document = ImageDocument(placeholder, image.copy(), unsaved_new=True)
        self._show_document(reset_view=True)
        self._update_ui_state()
        self.status.showMessage(
            f"📋 Pasted new image ({image.width()} × {image.height()} px) — press Ctrl+S to save.",
            4500,
        )
        return True

    def paste_image_overlay(self) -> bool:
        """Paste an image from the system clipboard (as a new document if empty, or floating overlay if open)."""
        if self.current_is_video:
            self.status.showMessage("Press Ctrl+N for a new empty window to paste an image.", 3000)
            return False
        img = self._read_clipboard_image()
        if self.document is None:
            if img is not None and not img.isNull():
                return self.load_pasted_new_image(img)
            self.status.showMessage("Clipboard does not contain a copied image to paste.", 3000)
            return False
        if img is not None and not img.isNull():
            return self.start_paste_overlay(img)
        return self.insert_overlay_from_file_dialog()

    def insert_overlay_from_file_dialog(self) -> bool:
        """Pick an image file from disk and place it as a floating paste overlay."""
        if self.document is None or self.current_is_video:
            self.status.showMessage("Open an image first to insert an overlay.", 3000)
            return False
        start_dir = str(self.navigator.folder) if self.navigator.folder else str(Path.home())
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Insert Image Overlay",
            start_dir,
            "Images (*.png *.jpg *.jpeg *.webp *.bmp *.gif *.tiff *.avif *.heic *.heif *.hif *.ico *.svg);;All Files (*)",
        )
        if not file_path:
            return False
        img = load_qimage_fast(file_path)
        if img is None or img.isNull():
            QMessageBox.warning(self, __app_name__, f"Could not load image:\n{file_path}")
            return False
        return self.start_paste_overlay(img)

    def stamp_paste_overlay(self) -> bool:
        """Bake the active floating overlay onto the current ImageDocument (undoable with Ctrl+Z)."""
        if self.document is None or self.current_is_video or not self.canvas.has_overlay:
            return False
        ovl_img = self.canvas.overlay_image
        ovl_rect = self.canvas.overlay_rect
        opacity = self.canvas.overlay_opacity
        rounded = self.canvas.overlay_rounded_pct
        border = self.canvas.overlay_border
        self.canvas.clear_overlay()
        if ovl_img is None or not self.document.stamp_overlay(
            ovl_img, ovl_rect, opacity=opacity, rounded_pct=rounded, border=border
        ):
            return False
        self._show_document(reset_view=False)
        self._update_ui_state()
        self.status.showMessage("📌 Stamped overlay onto image (Ctrl+Z to undo, Ctrl+S to save).", 4500)
        return True

    def stitch_paste_overlay(self, direction: str = "horizontal") -> bool:
        """Stitch the active floating overlay side-by-side or below the current ImageDocument."""
        if self.document is None or self.current_is_video or not self.canvas.has_overlay:
            return False
        ovl_img = self.canvas.overlay_image
        self.canvas.clear_overlay()
        if ovl_img is None or not self.document.stitch_with(ovl_img, direction=direction):
            return False
        self._show_document(reset_view=True)
        self._update_ui_state()
        where = "below" if direction == "vertical" else "side-by-side"
        self.status.showMessage(f"📐 Stitched image {where} (Ctrl+Z to undo, Ctrl+S to save).", 4500)
        return True

    def cancel_paste_overlay(self) -> None:
        if self.canvas.has_overlay:
            self.canvas.clear_overlay()
            self.status.showMessage("Floating paste cancelled.", 2000)

    def _on_draw_mode_changed(self, active: bool) -> None:
        self.draw_bar.setVisible(active)
        if hasattr(self, "btn_draw"):
            self.btn_draw.setChecked(active)

    def toggle_draw_bar(self) -> bool:
        """Toggle the Quick Draw & Annotate toolbar (D)."""
        if self.current_is_video or self.document is None:
            self.status.showMessage("Open an image first to draw and annotate.", 2500)
            return False
        if self.canvas.draw_mode:
            if self.canvas.draw_strokes:
                return self.apply_draw_annotations()
            self.cancel_draw_annotations()
            return False
        ok = self.canvas.start_draw_mode(
            tool=self.draw_bar.tool,
            color=self.draw_bar.color_hex,
            size=self.draw_bar.size_px,
        )
        if ok:
            self.status.showMessage(
                "✏️ Draw mode active: drag on canvas to draw • Enter to Apply • Ctrl+Z to undo stroke • Esc to cancel.",
                4500,
            )
        return ok

    def _on_undo_draw_stroke(self) -> None:
        if self.canvas.undo_draw_stroke():
            self.status.showMessage("Undid last drawn stroke.", 2000)
        else:
            self.status.showMessage("No uncommitted strokes to undo.", 2000)

    def apply_draw_annotations(self) -> bool:
        """Bake all active drawn strokes onto the current ImageDocument (undoable with Ctrl+Z)."""
        if self.document is None or self.current_is_video or not self.canvas.draw_mode:
            return False
        strokes = self.canvas.draw_strokes
        self.canvas.stop_draw_mode()
        if not strokes:
            self.status.showMessage("Draw mode closed (no strokes drawn).", 2000)
            return False
        if not self.document.apply_annotations(strokes):
            return False
        self._show_document(reset_view=False)
        self._update_ui_state()
        self.status.showMessage(
            f"✏️ Applied {len(strokes)} annotation{'s' if len(strokes) != 1 else ''} (Ctrl+Z to undo, Ctrl+S to save).",
            4500,
        )
        return True

    def cancel_draw_annotations(self) -> None:
        if self.canvas.draw_mode:
            self.canvas.stop_draw_mode()
            self.status.showMessage("Draw mode cancelled.", 2000)

    def open_resize_dialog(self) -> Optional[Path]:
        """Open the Image Resize / Resample dialog (Ctrl+R) or Video Reframe dialog."""
        if self.current_is_video:
            return self.resize_video_dialog()
        cur = self._active_media_path
        if cur is None or self.document is None:
            self.status.showMessage("Open an image or video first to resize.", 2500)
            return None

        from .resize_dialog import ImageResizeDialog

        preview_img = (
            adjust_qimage_color(self.document.current, self.color_bar.brightness, self.color_bar.contrast)
            if not self.color_bar.is_neutral
            else self.document.current
        )
        dlg = ImageResizeDialog(frame=preview_img, parent=self, source_path=cur)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return None

        tw, th = dlg.target_width, dlg.target_height
        mode = dlg.mode
        resample = dlg.resample_filter
        bg_hex = dlg.bg_color_hex
        quality = getattr(dlg, "quality", -1)
        out_ext = getattr(dlg, "output_ext", "") or (cur.suffix if cur.suffix else ".png")

        if dlg.save_as_copy:
            resized = resize_qimage(
                preview_img,
                tw,
                th,
                mode=mode,
                resample=resample,
                bg_color=bg_hex,
            )
            target = _next_variant_path(cur, f"{tw}x{th}", out_ext)
            try:
                self._ignore_watch_until = time.monotonic() + 1.5
                written = save_encoded_qimage_atomic(resized, target, source_path=cur, quality=quality)
                self._add_new_file_to_folder(target, f"📐 Resized image ({tw}×{th}, {human_size(written)}) saved")
                return target
            except Exception as exc:
                QMessageBox.critical(self, "Save Error", f"Failed to save resized image:\n{exc}")
                return None

        if self.document.resize_image(tw, th, mode=mode, resample=resample, bg_color=bg_hex, quality=quality):
            self._show_document(reset_view=True)
            self._update_ui_state()
            est_str = human_size(self._estimated_document_bytes())
            self.status.showMessage(
                f"📐 Resized to {tw} × {th} px (~{est_str}) — Ctrl+Z to undo, Ctrl+S to save.",
                4500,
            )
            return cur
        return None

    def strip_video_audio(self) -> Optional[Path]:
        """Losslessly strip the audio track from the current video (-c:v copy -an)."""
        if not self.current_is_video:
            return None
        return self.video_view.strip_audio()

    def open_caption_dialog(self) -> Optional[Path]:
        """Open the interactive Caption / Text Overlay dialog for the current image or video."""
        from .caption_dialog import CaptionDialog, apply_caption_to_image

        cur = self._active_media_path
        if cur is None:
            self.status.showMessage("Open an image or video first.", 2500)
            return None

        if self.current_is_video:
            frame = self.video_view.grab_current_frame()
            if frame is not None and not frame.isNull() and not self.color_bar.is_neutral:
                frame = adjust_qimage_color(frame, self.color_bar.brightness, self.color_bar.contrast)
            trim_label = None
            bounds = self.video_view.trim_range_bounds_ms()
            if bounds is not None:
                trim_label = f"{_format_ms(bounds[0])} – {_format_ms(bounds[1])}"
            dlg = CaptionDialog(
                frame=frame,
                is_video=True,
                trim_range_label=trim_label,
                initial_spec=self._last_caption_spec,
                parent=self,
            )
            if dlg.exec() != QDialog.DialogCode.Accepted:
                return None
            spec = dlg.spec()
            if not spec.text.strip():
                self.status.showMessage("Caption was empty — nothing exported.", 3000)
                return None
            self._last_caption_spec = spec
            fb_size = (frame.width(), frame.height()) if (frame is not None and not frame.isNull()) else (1280, 720)
            target = self.video_view.export_captioned_video(spec, fallback_size=fb_size)
            if target is not None:
                self.status.showMessage(f"⏳ Exporting captioned video ({target.name}) in the background...", 5000)
            return target

        if self.document is None:
            return None
        preview_img = (
            adjust_qimage_color(self.document.current, self.color_bar.brightness, self.color_bar.contrast)
            if not self.color_bar.is_neutral
            else self.document.current
        )
        dlg = CaptionDialog(
            frame=preview_img,
            is_video=False,
            initial_spec=self._last_caption_spec,
            parent=self,
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return None
        spec = dlg.spec()
        if not spec.text.strip():
            self.status.showMessage("Caption was empty — no changes applied.", 3000)
            return None
        self._last_caption_spec = spec

        if dlg.save_as_copy:
            captioned = apply_caption_to_image(preview_img, spec)
            ext = cur.suffix if cur.suffix else ".png"
            target = _next_variant_path(cur, "caption", ext)
            try:
                self._ignore_watch_until = time.monotonic() + 1.5
                save_qimage_atomic(captioned, target)
                self._add_new_file_to_folder(target, "💬 Captioned image saved")
                return target
            except Exception as exc:
                QMessageBox.critical(self, "Save Error", f"Failed to save captioned image:\n{exc}")
                return None

        if self.document.apply_caption(spec):
            self._show_document(reset_view=False)
            self._update_ui_state()
            self.status.showMessage("💬 Caption applied to image (Ctrl+Z to undo, Ctrl+S saves as new copy).", 4500)
            return cur
        return None

    def delete_selected_region(self) -> Optional[Path]:
        """Fast path for Del/Backspace: immediately erase an active image selection, or open the Erase dialog."""
        cur = self._active_media_path
        if cur is None:
            return None
        if (
            not self.current_is_video
            and self.document is not None
            and not self.canvas.selection.isNull()
            and self.canvas.selection != self.document.current.rect()
        ):
            sel = QRect(self.canvas.selection)
            self.canvas.clear_selection()
            if self.document.erase_region(sel, style=self._last_erase_style, strength=self._last_erase_strength):
                self._show_document(reset_view=False)
                self._update_ui_state()
                self.status.showMessage(
                    f"🧹 Region deleted ({self._last_erase_style}) — Ctrl+Z to undo, X for Erase options, Ctrl+S to save.",
                    4500,
                )
                return cur
        return self.open_erase_region_dialog()

    def open_erase_region_dialog(self) -> Optional[Path]:
        """Open the interactive Erase / Redact Region dialog for the current image or video."""
        from .erase_dialog import EraseRegionDialog, erase_image_region, sample_surrounding_color

        cur = self._active_media_path
        if cur is None:
            self.status.showMessage("Open an image or video first.", 2500)
            return None

        if self.current_is_video:
            frame = self.video_view.grab_current_frame()
            if frame is not None and not frame.isNull() and not self.color_bar.is_neutral:
                frame = adjust_qimage_color(frame, self.color_bar.brightness, self.color_bar.contrast)
            trim_label = None
            bounds = self.video_view.trim_range_bounds_ms()
            if bounds is not None:
                trim_label = f"{_format_ms(bounds[0])} – {_format_ms(bounds[1])}"
            dlg = EraseRegionDialog(
                frame=frame,
                initial_style=self._last_erase_style,
                initial_strength=self._last_erase_strength,
                is_video=True,
                trim_range_label=trim_label,
                parent=self,
            )
            if dlg.exec() != QDialog.DialogCode.Accepted:
                return None
            spec = dlg.spec()
            self._last_erase_style = spec.style
            self._last_erase_strength = spec.strength
            fsize = (frame.width(), frame.height()) if (frame is not None and not frame.isNull()) else (1280, 720)
            s_hex = sample_surrounding_color(frame, spec.rect).name() if (frame is not None and not frame.isNull()) else "#000000"
            target = self.video_view.export_erased_video(spec, frame_size=fsize, surround_hex=s_hex)
            if target is not None:
                self.status.showMessage(f"⏳ Exporting redacted video ({target.name}) in the background...", 5000)
            return target

        if self.document is None:
            return None
        preview_img = (
            adjust_qimage_color(self.document.current, self.color_bar.brightness, self.color_bar.contrast)
            if not self.color_bar.is_neutral
            else self.document.current
        )
        dlg = EraseRegionDialog(
            frame=preview_img,
            initial_rect=self.canvas.selection,
            initial_style=self._last_erase_style,
            initial_strength=self._last_erase_strength,
            is_video=False,
            parent=self,
        )
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return None
        spec = dlg.spec()
        self._last_erase_style = spec.style
        self._last_erase_strength = spec.strength
        self.canvas.clear_selection()

        if dlg.save_as_copy:
            redacted = erase_image_region(preview_img, spec.rect, style=spec.style, strength=spec.strength)
            ext = cur.suffix if cur.suffix else ".png"
            target = _next_variant_path(cur, "redacted", ext)
            try:
                self._ignore_watch_until = time.monotonic() + 1.5
                save_qimage_atomic(redacted, target)
                self._add_new_file_to_folder(target, "🧹 Redacted image saved")
                return target
            except Exception as exc:
                QMessageBox.critical(self, "Save Error", f"Failed to save redacted image:\n{exc}")
                return None

        if self.document.erase_region(spec.rect, style=spec.style, strength=spec.strength):
            self._show_document(reset_view=False)
            self._update_ui_state()
            self.status.showMessage(
                f"🧹 Region erased ({spec.style}) — Ctrl+Z to undo, Ctrl+S to save.",
                4500,
            )
            return cur
        return None

    def open_pdf_export_dialog(self) -> Optional[Path]:
        """Open the lazy-loaded PDF Export & Passport ID Sheet dialog (Ctrl+P)."""
        if self.current_is_video:
            self.status.showMessage("Open an image (or press B to capture a frame) to export as PDF.", 3000)
            return None
        if self.document is None:
            self.status.showMessage("Open or paste an image first to export to PDF.", 2500)
            return None

        from .doc_pdf import PdfExportDialog

        preview_img = (
            adjust_qimage_color(self.document.current, self.color_bar.brightness, self.color_bar.contrast)
            if not self.color_bar.is_neutral
            else self.document.current
        )
        dlg = PdfExportDialog(frame=preview_img, source_path=self._active_media_path, parent=self)
        if dlg.exec() != QDialog.DialogCode.Accepted or dlg.saved_path is None:
            return None
        saved = dlg.saved_path
        try:
            sz = human_size(saved.stat().st_size)
        except OSError:
            sz = ""
        self.status.showMessage(f"📄 Exported PDF: {saved.name} ({sz})", 5000)
        return saved

    def open_video_crop_dialog(self) -> Optional[Path]:
        """Open the lazy-loaded Spatial Video Crop dialog (C in video mode)."""
        if not self.current_is_video or self.navigator.current_file is None:
            return None
        from .video_tools import VideoCropDialog

        frame = self.video_view.grab_current_frame()
        if frame is not None and not frame.isNull() and not self.color_bar.is_neutral:
            frame = adjust_qimage_color(frame, self.color_bar.brightness, self.color_bar.contrast)
        trim_label = None
        bounds = self.video_view.trim_range_bounds_ms()
        if bounds is not None:
            trim_label = f"{_format_ms(bounds[0])} – {_format_ms(bounds[1])}"

        dlg = VideoCropDialog(frame=frame, trim_range_label=trim_label, parent=self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return None
        target = self.video_view.export_cropped_video(
            dlg.crop_rect,
            frame_size=dlg.frame_size,
            only_trim_range=dlg.use_trim_range,
        )
        if target is not None:
            self.status.showMessage(f"⏳ Exporting cropped video ({target.name}) in the background...", 5000)
        return target

    def export_video_storyboard(self) -> Optional[Path]:
        """Generate an MPC-HC / BS.Player 4x4 timestamped storyboard contact sheet PNG."""
        if not self.current_is_video:
            return None
        target = self.video_view.export_storyboard_sheet(cols=4, rows=4)
        if target is not None:
            self.status.showMessage(f"⏳ Generating 4×4 storyboard sheet ({target.name})...", 5000)
        return target

    def open_speed_export_dialog(self) -> Optional[Path]:
        """Open the lazy-loaded Timelapse / Speed-Ramp Video Export dialog."""
        if not self.current_is_video:
            return None
        from .video_tools import SpeedRampDialog

        cur_rate = float(self.video_view.player.playbackRate() or 1.0)
        init_spd = cur_rate if abs(cur_rate - 1.0) > 0.05 else 2.0
        trim_label = None
        bounds = self.video_view.trim_range_bounds_ms()
        if bounds is not None:
            trim_label = f"{_format_ms(bounds[0])} – {_format_ms(bounds[1])}"

        dlg = SpeedRampDialog(initial_speed=init_spd, trim_range_label=trim_label, parent=self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return None
        target = self.video_view.export_speed_video(
            dlg.speed,
            mute_audio=dlg.mute_audio,
            only_trim_range=dlg.use_trim_range,
        )
        if target is not None:
            self.status.showMessage(f"⏳ Exporting {dlg.speed:g}× video ({target.name})...", 5000)
        return target

    def trigger_crop_action(self) -> bool:
        """Toggle border crop handles with C (for image), or spatial crop dialog (for video)."""
        if self.current_is_video:
            return self.open_video_crop_dialog() is not None
        if self.document is None:
            return False
        sel = self.canvas.selection
        img_rect = self.document.current.rect()

        # 1. No crop box active yet -> place crop handles along the outer image borders
        if sel.isNull() or sel.width() < 2 or sel.height() < 2:
            self.canvas.select_all()
            self.status.showMessage(
                "Crop mode active: drag any border or corner inward, then press C or Enter to crop (Esc to cancel).",
                4500,
            )
            return True

        # 2. Crop box is still untouched at full image borders -> toggle it off
        if sel == img_rect:
            self.canvas.clear_selection()
            self.status.showMessage("Crop mode cancelled.", 2000)
            return False

        # 3. Selection is smaller than full image -> apply the crop!
        return self.apply_crop()

    def apply_crop(self) -> bool:
        if self.document is None or self.current_is_video:
            return False
        sel = self.canvas.selection
        if sel.isNull() or sel.width() < 2 or sel.height() < 2:
            self.canvas.select_all()
            self.status.showMessage(
                "Crop mode active: drag any border or corner inward, then press C or Enter to crop.",
                4000,
            )
            return False
        if self.document.crop(sel):
            self._show_document(reset_view=True)
            self._update_ui_state()
            est_str = human_size(self._estimated_document_bytes())
            self.status.showMessage(
                f"Cropped to {self.document.current.width()} × {self.document.current.height()} px (~{est_str}) — Ctrl+S to save, Ctrl+R to resize/fit KB, Ctrl+Z to undo",
                4500,
            )
            return True
        return False

    def undo_edit(self) -> None:
        if self.document is None or self.current_is_video:
            return
        if self.canvas.draw_mode and self.canvas.undo_draw_stroke():
            self.status.showMessage("Undid last drawn stroke.", 2000)
            return
        if self.document.undo():
            self._show_document(reset_view=True)
            self._update_ui_state()
            self.status.showMessage("Undid last change.", 2500)

    def save_current(self) -> bool:
        if self.document is not None and not self.current_is_video and self.document.unsaved_new:
            return self.save_as_dialog()
        if not self.color_bar.is_neutral:
            return bool(self.save_adjusted_image())
        if self.document is None or self.current_is_video:
            return False
        if is_animated_image(self.document.path):
            # The document holds a single frame; writing it back would destroy the animation.
            QMessageBox.warning(
                self,
                "Animated Image",
                f"'{self.document.path.name}' is animated. Saving in place would keep only one frame.\n"
                "Use Save As (Ctrl+Shift+S) to write the edited frame to a new file.",
            )
            return False
        if "caption" in self.document.ops:
            # Captions should never overwrite the original photo on Ctrl+S — save as a new copy instead.
            orig = self.document.path
            dest = _next_variant_path(orig, "caption", orig.suffix or ".png")
            try:
                how = self._write_document(dest)
                self.cache.invalidate(dest)
                self.cache.put(dest, self.document.current)
                self.document.mark_saved(dest)
                if self.navigator.folder and dest.parent.resolve() == self.navigator.folder.resolve():
                    self.navigator.load_target(dest)
                    self._watch_current()
                self._update_ui_state()
                self.status.showMessage(f"💬 Saved captioned copy as {dest.name}{how} (original kept)", 4500)
                return True
            except Exception as exc:
                QMessageBox.critical(self, "Save Error", f"Could not save {dest}:\n{exc}")
                return False
        try:
            how = self._write_document(self.document.path)
            self.cache.invalidate(self.document.path)
            self.cache.put(self.document.path, self.document.current)
            self.document.mark_saved()
            self._update_ui_state()
            self.status.showMessage(f"Saved {self.document.path.name}{how}", 4000)
            return True
        except Exception as exc:
            QMessageBox.critical(self, "Save Error", f"Could not save {self.document.path}:\n{exc}")
            return False

    def _write_document(self, dest: Path) -> str:
        """Write the edited image to `dest` the least lossy way; returns a note for the status bar.

        JPEG -> JPEG: rotate/flip-only edits use jpegtran (no re-encoding at all) when it's
        installed; anything else is re-encoded with the source's own quality tables so the
        file doesn't balloon. Other formats go through the generic atomic writer.
        """
        doc = self.document
        jpegs = (".jpg", ".jpeg")
        self._ignore_watch_until = time.monotonic() + 1.5  # our own write isn't an external change
        if doc.target_save_quality > 0 and dest.suffix.lower() in (".jpg", ".jpeg", ".webp", ".heic", ".heif", ".hif"):
            written = save_encoded_qimage_atomic(
                doc.current, dest, source_path=doc.path, quality=doc.target_save_quality
            )
            return f" ({human_size(written)}, Q{doc.target_save_quality})"
        if doc.path.suffix.lower() in jpegs and dest.suffix.lower() in jpegs and doc.path.exists():
            transform = doc.net_transform()
            if transform == "identity" and dest == doc.path:
                return " (no pixel changes)"
            if transform not in (None, "identity") and jpegtran_lossless_save(doc.path, dest, transform):
                return " (lossless rotate, no re-encoding)"
            save_jpeg_matching_source(doc.current, doc.path, dest)
            return " (kept original JPEG quality)"
        save_qimage_atomic(doc.current, dest)
        return ""

    @staticmethod
    def _ext_from_filter(selected_filter: str) -> str:
        """Extract the first '*.ext' extension from a Qt file-dialog filter string, or ''."""
        import re

        m = re.search(r"\*(\.[A-Za-z0-9]+)", selected_filter or "")
        return m.group(1).lower() if m else ""

    def _save_video_as_dialog(self) -> bool:
        """Convert/Save the current video into another format (e.g. MPEG -> MP4, MKV, WebM, MOV, AVI, GIF)."""
        src = self.navigator.current_file
        if src is None:
            return False
        default_dest = (
            src.with_suffix(".mp4")
            if src.suffix.lower() != ".mp4"
            else _next_variant_path(src, "converted", ".mp4")
        )
        filters = ";;".join([
            "MP4 Video — H.264 / AAC (*.mp4)",
            "MKV Video — Matroska (*.mkv)",
            "WebM Video — VP9 / Opus (*.webm)",
            "MOV Video — QuickTime (*.mov)",
            "AVI Video (*.avi)",
            "MPEG Video (*.mpg *.mpeg)",
            "Animated GIF (*.gif)",
            "All Video Files (*.mp4 *.mkv *.webm *.mov *.avi *.mpg *.mpeg *.m4v *.ts *.gif)",
        ])
        out_path, selected_filter = QFileDialog.getSaveFileName(
            self,
            "Save / Convert Video As",
            str(default_dest),
            filters,
        )
        if not out_path:
            return False
        dest = Path(out_path)
        filter_ext = self._ext_from_filter(selected_filter)
        if not dest.suffix:
            dest = dest.with_suffix(filter_ext or ".mp4")
        elif (
            filter_ext
            and not selected_filter.startswith("All ")
            and dest.suffix.lower() == default_dest.suffix.lower()
            and filter_ext != dest.suffix.lower()
        ):
            dest = dest.with_suffix(filter_ext)
        if dest.expanduser().resolve() == src.expanduser().resolve():
            QMessageBox.warning(
                self,
                "Save Video As",
                "Choose a different filename or format so the source video is not overwritten while converting.",
            )
            return False
        target = self.video_view.export_converted_video(dest)
        if target is not None:
            self.status.showMessage(f"⏳ Converting {src.name} → {target.name} in the background...", 5000)
            return True
        return False

    def save_as_dialog(self) -> bool:
        if self.current_is_video:
            return self._save_video_as_dialog()
        if self.document is None:
            return False
        was_unsaved_new = self.document.unsaved_new
        if was_unsaved_new:
            deduped = self._next_unsaved_paste_path(ext=self.document.path.suffix or ".png")
            self.document.path = deduped
            default_path = str(deduped)
            title = "Save New Image"
        else:
            default_path = str(self.document.path)
            title = "Save / Convert Image As"
        image_filters = ";;".join([
            "All Supported Images (*.png *.jpg *.jpeg *.webp *.heic *.heif *.bmp *.tiff *.tif *.gif *.ico)",
            "PNG Image (*.png)",
            "JPEG Image (*.jpg *.jpeg)",
            "WebP Image (*.webp)",
            "HEIC / HEIF Image (*.heic *.heif)",
            "BMP Image (*.bmp)",
            "TIFF Image (*.tiff *.tif)",
            "GIF Image (*.gif)",
            "ICO Icon (*.ico)",
        ])
        out_path, selected_filter = QFileDialog.getSaveFileName(
            self,
            title,
            default_path,
            image_filters,
        )
        if not out_path:
            return False
        dest = Path(out_path)
        filter_ext = self._ext_from_filter(selected_filter)
        if not dest.suffix:
            dest = dest.with_suffix(filter_ext or ".png")
        elif (
            filter_ext
            and not selected_filter.startswith("All ")
            and not was_unsaved_new
            and dest == self.document.path
            and filter_ext != dest.suffix.lower()
        ):
            dest = dest.with_suffix(filter_ext)
        try:
            if was_unsaved_new and not self.color_bar.is_neutral:
                self.document.current = adjust_qimage_color(
                    self.document.current, self.color_bar.brightness, self.color_bar.contrast
                )
                self.reset_color_adjustments(update_view=False)
            how = self._write_document(dest)
            self.cache.invalidate(dest)
            self.cache.put(dest, self.document.current)
            self.document.mark_saved(dest)
            self._default_save_dir = dest.parent
            self.app_settings.last_folder = str(dest.parent)
            if was_unsaved_new or (
                self.navigator.folder and dest.parent.resolve() == self.navigator.folder.resolve()
            ):
                self.navigator.load_target(dest)
                self._watch_current()
            self._update_ui_state()
            self.status.showMessage(f"Saved as {dest.name}{how}", 4000)
            return True
        except Exception as exc:
            QMessageBox.critical(self, "Save Error", f"Could not save {dest}:\n{exc}")
            return False

    def compress_current_variant(self) -> Optional[Path]:
        """One-click compress the current image (or export WhatsApp-friendly video) as a variant in the same folder."""
        if self.current_is_video:
            return self.export_whatsapp_video()
        if self.document is None:
            return None
        mode = self.compress_mode
        self._begin_busy_status("🗜 Compressing...")
        try:
            variant_path, orig_bytes, new_bytes = compress_image_as_variant(self.document, mode=mode)
            # Re-scan folder so the new variant is included in folder navigation while keeping current file active
            current_path = self.document.path
            self.navigator.load_target(current_path)
            self._update_ui_state()

            if orig_bytes > 0:
                diff_pct = ((new_bytes - orig_bytes) / orig_bytes) * 100.0
                sign = "+" if diff_pct > 0 else ""
                stats = f"{human_size(orig_bytes)} → {human_size(new_bytes)} ({sign}{diff_pct:.1f}%)"
            else:
                stats = human_size(new_bytes)

            self.status.showMessage(f"Saved variant: {variant_path.name}  [{stats}]", 5500)
            return variant_path
        except CompressionError as exc:
            QMessageBox.information(self, "Compress", str(exc))
            return None
        except Exception as exc:
            QMessageBox.critical(self, "Compression Error", f"Failed to compress image:\n{exc}")
            return None
        finally:
            self._end_busy_status()

    def _confirm_discard_or_save(self) -> bool:
        """If the current image has unsaved edits, ask whether to Save, Discard, or Cancel."""
        if not self._prompt_unsaved or self.document is None or not self.document.modified:
            return True

        was_slideshow = self.slideshow_active
        if was_slideshow:
            self.set_slideshow(False)

        box = QMessageBox(self)
        box.setWindowTitle("Unsaved Image Changes")
        box.setText(f"'{self.document.path.name}' has unsaved edits (rotate/crop).")
        box.setInformativeText("Do you want to save your changes before switching files?")
        box.setStandardButtons(
            QMessageBox.StandardButton.Save
            | QMessageBox.StandardButton.Discard
            | QMessageBox.StandardButton.Cancel
        )
        box.setDefaultButton(QMessageBox.StandardButton.Save)
        choice = box.exec()

        if choice == QMessageBox.StandardButton.Save:
            return self.save_current()
        if choice == QMessageBox.StandardButton.Discard:
            self.document.reset()
            return True
        return False

    # ------------------------------------------------------------------
    # File operations: clipboard, rename, file manager
    # ------------------------------------------------------------------

    def copy_image_to_clipboard(self) -> bool:
        """Copy what's on screen (with any brightness/contrast) as an image."""
        if self.current_is_video:
            image = self.video_view.grab_current_frame()
        else:
            image = self.document.current if self.document is not None else None
        if image is None or image.isNull():
            self.status.showMessage("Nothing to copy.", 2000)
            return False
        image = adjust_qimage_color(image, self.color_bar.brightness, self.color_bar.contrast)
        QApplication.clipboard().setImage(image)
        what = "video frame" if self.current_is_video else "image"
        self.status.showMessage(f"📋 Copied {what} ({image.width()} × {image.height()}) to the clipboard.", 3000)
        return True

    def save_video_frame(self) -> Optional[Path]:
        """Write the current video frame (with any brightness/contrast) next to the video as PNG."""
        cur = self.navigator.current_file
        if not self.current_is_video or cur is None:
            return None
        image = self.video_view.grab_current_frame()
        if image is None or image.isNull():
            self.status.showMessage("⚠ Couldn't grab this frame.", 3000)
            return None
        image = adjust_qimage_color(image, self.color_bar.brightness, self.color_bar.contrast)
        ms = max(0, self.video_view.player.position())
        stamp = f"frame_{ms // 60000:02d}m{ms // 1000 % 60:02d}s{ms % 1000:03d}"
        target = _next_variant_path(cur, stamp, ".png")
        self._ignore_watch_until = time.monotonic() + 1.5
        try:
            save_qimage_atomic(image, target)
        except Exception as exc:
            self.status.showMessage(f"⚠ Couldn't write {target.name}: {exc}", 6000)
            return None
        self._add_new_file_to_folder(target, f"🖼 Frame saved ({image.width()} × {image.height()})")
        return target

    def save_video_screencap(self, home_override: Optional[Path] = None) -> Optional[Path]:
        """BS.Player-style screencap ('B'): save the current video frame into Screenshots or ~/Pictures/Screencaps."""
        cur = self.navigator.current_file
        if not self.current_is_video or cur is None:
            return None
        image = self.video_view.grab_current_frame()
        if image is None or image.isNull():
            self.status.showMessage("⚠ Couldn't grab video frame for screencap.", 3000)
            return None
        image = adjust_qimage_color(image, self.color_bar.brightness, self.color_bar.contrast)
        out_dir = resolve_screencap_folder(home=home_override)
        ms = max(0, self.video_view.player.position())
        stamp = f"cap_{ms // 60000:02d}m{ms // 1000 % 60:02d}s{ms % 1000:03d}"
        target = _next_variant_path(out_dir / f"{cur.stem}.png", stamp, ".png")
        self._ignore_watch_until = time.monotonic() + 1.5
        try:
            save_qimage_atomic(image, target)
        except Exception as exc:
            self.status.showMessage(f"⚠ Couldn't save screencap: {exc}", 6000)
            return None
        if self.navigator.folder and out_dir.resolve() == self.navigator.folder.resolve():
            self.navigator.load_target(cur)
            self._update_ui_state()
        self.status.showMessage(
            f"📸 Screencap saved: {target}  ({image.width()} × {image.height()})",
            5000,
        )
        return target

    def copy_file_path(self) -> None:
        cur = self.navigator.current_file
        if cur is not None:
            QApplication.clipboard().setText(str(cur))
            self.status.showMessage(f"📋 Copied path: {cur}", 3000)

    def rename_current_file(self, new_name: Optional[str] = None) -> Optional[Path]:
        """Rename the current file on disk (asks for the name when not given)."""
        cur = self.navigator.current_file
        if cur is None:
            return None
        if new_name is None:
            dlg = QInputDialog(self)
            dlg.setWindowTitle("Rename")
            dlg.setLabelText("New file name:")
            dlg.setTextValue(cur.name)
            dlg.resize(420, dlg.sizeHint().height())
            # Pre-select the name without the extension, like file managers do.
            QTimer.singleShot(0, dlg, lambda: dlg.findChild(QLineEdit).setSelection(0, len(cur.stem)))
            if dlg.exec() != QDialog.DialogCode.Accepted:
                return None
            new_name = dlg.textValue()
        new_name = new_name.strip()
        if not new_name or new_name == cur.name:
            return None
        if "/" in new_name or "\\" in new_name or new_name in (".", ".."):
            QMessageBox.warning(self, "Rename", "A file name can't contain '/' or '\\'.")
            return None
        target = cur.with_name(new_name)
        if target.exists():
            QMessageBox.warning(self, "Rename", f"'{new_name}' already exists in this folder.")
            return None

        was_video = self.current_is_video
        if was_video:
            self.video_view.stop()  # Windows can't rename a file that's open for playback
        self._ignore_watch_until = time.monotonic() + 1.5
        try:
            cur.rename(target)
        except OSError as exc:
            QMessageBox.warning(self, "Rename", f"Could not rename {cur.name}:\n{exc.strerror or exc}")
            if was_video:
                self._display_current_file()
            return None
        self.cache.invalidate(cur)
        if self.document is not None:
            self.document.path = target  # unsaved edits stay attached to the renamed file
        self.navigator.load_target(target)
        if was_video:
            self._display_current_file()
        else:
            self._watch_current()
            self._update_ui_state()
        self.status.showMessage(f"✏ Renamed to {target.name}", 3000)
        return target

    def move_current_to_trash(self) -> bool:
        """Move the currently viewed file to the OS Trash / Recycle Bin and advance to the next file."""
        cur = self.navigator.current_file
        if cur is None or not cur.exists():
            return False
        name = cur.name
        folder = self.navigator.folder
        prev_idx = self.navigator.index
        self._ignore_watch_until = time.monotonic() + 1.5
        if self.current_is_video:
            self.video_view.stop()
        ok, _trash_path = QFile.moveToTrash(str(cur))
        if not ok:
            QMessageBox.warning(self, "Move to Trash Failed", f"Could not move '{name}' to the Trash / Recycle Bin.")
            return False
        self.cache.invalidate(cur)
        if folder is not None and folder.exists():
            if self.navigator.load_target(folder) is not None and self.navigator.count > 0:
                self.navigator.index = max(0, min(prev_idx, self.navigator.count - 1))
                self._display_current_file()
            else:
                self.document = None
                self.current_is_video = False
                self.canvas.set_image(None)
                self._update_ui_state()
        self.status.showMessage(f"🗑️ Moved '{name}' to Trash.", 4000)
        return True

    def toggle_eyedropper(self) -> None:
        """Toggle pixel color picker / eyedropper mode (P or Alt+Click)."""
        if self.current_is_video or self.document is None:
            return
        active = not self.canvas.eyedropper_mode
        self.canvas.set_eyedropper_mode(active)
        if active:
            self.status.showMessage(
                "🎨 Eyedropper active: click any pixel to copy its #HEX color (or Alt+Click anytime • Esc to cancel).",
                6000,
            )
        else:
            self.status.clearMessage()

    def _on_color_picked(self, hex_code: str, color: QColor, pt: QPoint) -> None:
        cb = QGuiApplication.clipboard()
        if cb is not None:
            cb.setText(hex_code)
        # Sync picked color into the Draw & Annotate bar so drawing immediately uses the sampled color
        self.draw_bar.set_color(hex_code)
        rgb_str = f"rgb({color.red()}, {color.green()}, {color.blue()})"
        self.status.showMessage(
            f"🎨 Picked {hex_code}  •  {rgb_str} at ({pt.x()}, {pt.y()}) — Copied to clipboard!",
            5000,
        )

    def apply_image_filter(self, filter_name: str) -> bool:
        """Apply a 1-click filter ('auto_levels', 'sharpen', 'grayscale', 'invert', 'sepia') onto the undo stack."""
        if self.current_is_video or self.document is None:
            return False
        labels = {
            "doc_scan": "📄 Clean Document Scan",
            "auto_levels": "⚡ Auto-Levels",
            "sharpen": "🔍 Sharpen",
            "grayscale": "⚫ Grayscale",
            "invert": "🌗 Invert Colors",
            "sepia": "📜 Vintage Sepia",
        }
        if not self.document.apply_filter(filter_name):
            return False
        self._show_document(reset_view=False)
        self._update_ui_state()
        self.status.showMessage(
            f"{labels.get(filter_name, filter_name)} applied (Ctrl+Z to undo, Ctrl+S to save).",
            3500,
        )
        return True

    def strip_current_metadata(self, in_place: bool = False) -> Optional[Path]:
        """Save a clean metadata-free copy (<name>_clean.<ext>) with EXIF, GPS, XMP & comment tags stripped."""
        if self.current_is_video or self.document is None:
            return None
        try:
            out_path, tag_count = strip_image_metadata(self.document, in_place=in_place)
        except Exception as exc:
            QMessageBox.critical(self, "Metadata Strip Error", f"Could not strip metadata:\n{exc}")
            return None
        self.navigator.load_target(self.document.path)
        self._update_ui_state()
        tag_note = f" ({tag_count} metadata tags removed)" if tag_count > 0 else " (verified clean)"
        self.status.showMessage(
            f"🔒 Saved privacy-clean image{tag_note}: {out_path.name} (Press → to view)",
            6500,
        )
        return out_path

    def show_in_file_manager(self) -> None:
        """Open the folder with the current file selected (falls back to just opening the folder)."""
        cur = self.navigator.current_file
        if cur is None:
            return
        if sys.platform.startswith("win"):
            QProcess.startDetached("explorer", [f"/select,{cur}"])
            return
        if sys.platform == "darwin":
            QProcess.startDetached("open", ["-R", str(cur)])
            return
        # Linux: the freedesktop FileManager1 D-Bus API (Thunar, Nautilus, Dolphin, Nemo...).
        uri = QUrl.fromLocalFile(str(cur)).toString(QUrl.ComponentFormattingOption.FullyEncoded).replace("'", "%27")
        proc = QProcess(self)

        def done(code: int, _status) -> None:
            if code != 0:
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(cur.parent)))
            proc.deleteLater()

        proc.finished.connect(done)
        proc.errorOccurred.connect(lambda _e: done(1, None))
        proc.start(
            "gdbus",
            ["call", "--session", "--dest", "org.freedesktop.FileManager1",
             "--object-path", "/org/freedesktop/FileManager1",
             "--method", "org.freedesktop.FileManager1.ShowItems", f"['{uri}']", ""],
        )

    def open_in_default_app(self) -> None:
        cur = self.navigator.current_file
        if cur is not None:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(cur)))

    # ------------------------------------------------------------------
    # Auto-reload when the file or folder changes on disk
    # ------------------------------------------------------------------

    def _watch_current(self) -> None:
        cur = self.navigator.current_file
        old = self.watcher.files() + self.watcher.directories()
        if old:
            self.watcher.removePaths(old)
        if cur is not None and cur.exists():
            self.watcher.addPath(str(cur))
            self.watcher.addPath(str(cur.parent))

    def _on_watched_file_changed(self, _path: str) -> None:
        self._file_reload_timer.start()

    def _on_watched_dir_changed(self, _path: str) -> None:
        self._dir_rescan_timer.start()

    def _reload_changed_file(self) -> None:
        cur = self.navigator.current_file
        if cur is None or self.current_is_video:
            return
        if time.monotonic() < self._ignore_watch_until:
            self._watch_current()  # editors/our saves replace the file, which drops the watch
            return
        if not cur.exists():
            return  # deleted or moved: the folder rescan handles it
        if self.document is not None and self.document.modified:
            self.status.showMessage(f"⚠ {cur.name} changed on disk — your unsaved edits were kept.", 6000)
            self._watch_current()
            return
        self.cache.invalidate(cur)
        self._display_current_file()
        self.status.showMessage(f"↻ Reloaded {cur.name} (changed on disk)", 3000)

    def _rescan_changed_folder(self) -> None:
        folder, cur = self.navigator.folder, self.navigator.current_file
        if folder is None or time.monotonic() < self._ignore_watch_until:
            return
        before = list(self.navigator.files)
        if cur is not None and cur.exists():
            self.navigator.load_target(cur)
        else:
            # The shown file vanished (deleted/moved elsewhere): stay at the same position.
            index = self.navigator.index
            if self.navigator.load_target(folder) is not None:
                self.navigator.index = max(0, min(index, self.navigator.count - 1))
            self._display_current_file()
        if self.navigator.files != before:
            self._update_ui_state()
            self.status.showMessage(f"Folder changed — {self.navigator.count} files", 2500)

    # ------------------------------------------------------------------
    # Slideshow & Fullscreen
    # ------------------------------------------------------------------

    def toggle_slideshow(self) -> None:
        self.set_slideshow(not self.slideshow_active)

    def set_slideshow(self, active: bool) -> None:
        if active and self.navigator.count == 0:
            self.btn_slideshow.setChecked(False)
            return

        self.slideshow_active = active
        self.btn_slideshow.setChecked(active)
        if self._video_view is not None:
            self._video_view.set_slideshow_mode(active)

        if active:
            self.btn_slideshow.setText("⏹ Stop")
            self._start_slideshow_timer()
            video_label = "wait for videos" if self.slideshow_video_mode == "finish" else "interval preview for videos"
            self.status.showMessage(
                f"Slideshow started ({self.slideshow_interval_sec:.1f}s interval, "
                f"{'shuffle' if self.slideshow_random else 'sequential'}, {video_label})",
                3000,
            )
        else:
            self.btn_slideshow.setText("▶ Slideshow")
            self.slideshow_timer.stop()
            self.status.showMessage("Slideshow stopped", 2000)

    def set_slideshow_video_mode(self, mode: str, *, persist: bool = True) -> None:
        if mode not in SLIDESHOW_VIDEO_MODES:
            mode = "finish"
        self.slideshow_video_mode = mode
        if persist:
            self.app_settings.slideshow_video_mode = mode
        act = self._slideshow_video_actions.get(mode)
        if act is not None:
            act.setChecked(True)
        if self.slideshow_active and self.current_is_video:
            self._start_slideshow_timer()

    def _start_slideshow_timer(self) -> None:
        if not self.slideshow_active:
            return
        interval_ms = int(self.slideshow_interval_sec * 1000)
        if self.current_is_video:
            from PySide6.QtMultimedia import QMediaPlayer

            player = self.video_view.player
            if player.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
                player.play()
            if self.slideshow_video_mode == "finish":
                # Wait for the full video to finish (videoFinished signal will advance).
                # Only fall back to the interval timer if the media is already known to be invalid.
                if (
                    player.mediaStatus() == QMediaPlayer.MediaStatus.InvalidMedia
                    or player.error() != QMediaPlayer.Error.NoError
                ):
                    self.slideshow_timer.start(interval_ms)
                else:
                    self.slideshow_timer.stop()
            else:
                self.slideshow_timer.start(interval_ms)
        else:
            self.slideshow_timer.start(interval_ms)

    def _on_interval_changed(self, value: float) -> None:
        self.slideshow_interval_sec = max(0.5, value)
        if self.slideshow_active:
            self._start_slideshow_timer()

    def _on_shuffle_toggled(self, checked: bool) -> None:
        self.slideshow_random = checked

    def _on_slideshow_tick(self) -> None:
        if not self.slideshow_active:
            return
        self.next_item()

    def _on_video_finished_in_slideshow(self) -> None:
        if self.slideshow_active:
            self.slideshow_timer.stop()
            self.next_item()

    def _on_video_transcoded(self, new_mp4_path: Path) -> None:
        self.navigator.load_target(new_mp4_path)
        self._display_current_file()
        self.status.showMessage(f"Transcoded to {new_mp4_path.name} and playing full video!", 5000)

    def _add_new_file_to_folder(self, new_path: Path, message: str) -> None:
        """Re-scan so a file written next to the current one shows up in ←/→ navigation."""
        cur = self.navigator.current_file
        if cur is not None and new_path.parent == cur.parent:
            self.navigator.load_target(cur)
            self._update_ui_state()
        self.status.showMessage(f"{message}: {new_path.name} (Press → to view)", 8000)

    def _on_video_trimmed(self, new_clip_path: Path) -> None:
        self._add_new_file_to_folder(new_clip_path, "✂ Trimmed video saved")

    def export_whatsapp_video(self) -> Optional[Path]:
        """Export a WhatsApp Web friendly MP4 with lowered bitrate in the background."""
        if not self.current_is_video:
            return None
        target = self.video_view.export_whatsapp()
        if target is not None:
            self.status.showMessage(f"⏳ Exporting WhatsApp Web friendly video ({target.name})...", 5000)
        return target

    def _on_video_whatsapp_done(self, new_path: Path) -> None:
        cur = self.navigator.current_file
        stats = ""
        try:
            new_bytes = new_path.stat().st_size
            orig_bytes = cur.stat().st_size if cur is not None and cur.exists() else 0
            if orig_bytes > 0:
                diff_pct = ((new_bytes - orig_bytes) / orig_bytes) * 100.0
                sign = "+" if diff_pct > 0 else ""
                stats = f" [{human_size(orig_bytes)} → {human_size(new_bytes)} ({sign}{diff_pct:.1f}%)]"
            elif new_bytes > 0:
                stats = f" [{human_size(new_bytes)}]"
        except OSError:
            pass
        self._add_new_file_to_folder(new_path, f"📱 WhatsApp video saved{stats}")

    def export_gif_video(self) -> Optional[Path]:
        """Export the current video (or marked [In, Out] trim range) as a palette-optimized animated GIF."""
        if not self.current_is_video:
            return None
        target = self.video_view.export_gif()
        if target is not None:
            self.status.showMessage(f"⏳ Exporting animated GIF ({target.name})...", 5000)
        return target

    def _on_video_gif_done(self, new_path: Path) -> None:
        size_note = ""
        try:
            size_note = f" [{human_size(new_path.stat().st_size)}]"
        except OSError:
            pass
        self._add_new_file_to_folder(new_path, f"🎞️ Animated GIF saved{size_note}")

    def resize_video_dialog(self) -> Optional[Path]:
        """Open the CapCut-style video resize/reframe dialog and start background export."""
        if not self.current_is_video:
            return None
        target = self.video_view.open_resize_dialog()
        if target is not None:
            self.status.showMessage(f"⏳ Resizing & reframing video ({target.name}) in the background...", 5000)
        return target

    def _on_video_resized(self, new_path: Path) -> None:
        self._add_new_file_to_folder(new_path, "📐 Resized video saved")

    def _on_video_transformed(self, new_path: Path, label: str) -> None:
        self._add_new_file_to_folder(new_path, f"🔄 {label} video saved")

    def _on_video_audio_stripped(self, new_path: Path) -> None:
        self._add_new_file_to_folder(new_path, "🔇 Audio-stripped video saved")

    def _on_video_captioned(self, new_path: Path) -> None:
        self._add_new_file_to_folder(new_path, "💬 Captioned video saved")

    def _on_video_erased(self, new_path: Path) -> None:
        self._add_new_file_to_folder(new_path, "🧹 Redacted video saved")

    def _on_video_cropped(self, new_path: Path) -> None:
        self._add_new_file_to_folder(new_path, "✂️ Cropped video saved")

    def _on_video_storyboard_done(self, new_path: Path) -> None:
        self._add_new_file_to_folder(new_path, "🎞️ Storyboard contact sheet saved")

    def _on_video_speed_done(self, new_path: Path) -> None:
        self._add_new_file_to_folder(new_path, "⏩ Speed-ramped video saved")

    def _on_video_converted(self, new_path: Path) -> None:
        self._add_new_file_to_folder(new_path, "🎬 Converted video saved")

    def export_adjusted_video(self) -> Optional[Path]:
        """Write a copy of the current video with the brightness/contrast baked in (background ffmpeg)."""
        if not self.current_is_video:
            return None
        if self.color_bar.is_neutral:
            self.status.showMessage("Move the Brightness or Contrast slider first.", 3000)
            return None
        target = self.video_view.export_color_adjusted(self.color_bar.brightness, self.color_bar.contrast)
        if target is not None:
            self.color_bar.set_exporting(True)
            self.status.showMessage(f"⏳ Exporting {target.name} in the background...", 5000)
        return target

    def _on_color_export_done(self, new_path: Path) -> None:
        self.color_bar.set_exporting(False)
        self._add_new_file_to_folder(new_path, "🎬 Color-adjusted video saved")

    def _on_color_export_failed(self, error: str) -> None:
        self.color_bar.set_exporting(False)
        QMessageBox.warning(self, "Video Export Error", error)

    def _begin_busy_status(self, label: str) -> None:
        self.lbl_progress.setText(label)
        self.lbl_progress.setVisible(True)
        self.status_progress.setRange(0, 0)
        self.status_progress.setVisible(True)
        QApplication.processEvents()

    def _end_busy_status(self) -> None:
        if self._video_view is None or not self._video_view.is_job_running():
            self.lbl_progress.setVisible(False)
            self.status_progress.setVisible(False)

    def _on_bg_job_started(self, desc: str) -> None:
        self.lbl_progress.setText(f"⏳ {desc}")
        self.lbl_progress.setVisible(True)
        self.status_progress.setRange(0, 0)
        self.status_progress.setVisible(True)

    def _on_bg_job_progress(self, desc: str, pct: int) -> None:
        if pct <= 0:
            self.lbl_progress.setText(f"⏳ {desc}")
            self.status_progress.setRange(0, 0)
        else:
            self.lbl_progress.setText(f"⏳ {desc} ({pct}%)")
            self.status_progress.setRange(0, 100)
            self.status_progress.setValue(pct)

    def _on_bg_job_ended(self) -> None:
        self.lbl_progress.setVisible(False)
        self.status_progress.setVisible(False)

    def _on_bg_job_cancelled(self, label: str) -> None:
        self.color_bar.set_exporting(False)
        self.status.showMessage(f"⏹ Cancelled {label.lower()}.", 3500)

    def toggle_fullscreen(self) -> None:
        # Toolbars / status bar / overlay follow in changeEvent, which also covers the
        # window manager toggling fullscreen on its own (e.g. a desktop-wide F11).
        if self.isFullScreen():
            self.showNormal()
        else:
            self.showFullScreen()

    def _apply_fullscreen_chrome(self) -> None:
        fullscreen = self.isFullScreen()
        self._fs_idle_timer.stop()
        self._fs_ui_hidden = False
        self.unsetCursor()
        if self._video_view is not None:
            self._video_view.unsetCursor()
            self._video_view.video_stack.unsetCursor()
            self._video_view.controls_bar.setVisible(not self._minimal_mode)
        show_bars = not fullscreen and not self._minimal_mode
        for bar in (self.top_bar, self.status):
            bar.setVisible(show_bars)
        self.fs_overlay.setVisible(fullscreen)
        if fullscreen:
            self.fs_overlay.place()
            # The fullscreen geometry usually arrives after the state change; re-pin once it has.
            QTimer.singleShot(0, self.fs_overlay, self.fs_overlay.place)
            self._fs_idle_timer.start()

    def _on_fs_idle_timeout(self) -> None:
        if not self.isFullScreen():
            return
        self._fs_ui_hidden = True
        self.fs_overlay.hide()
        if self._video_view is not None and self.current_is_video:
            self._video_view.controls_bar.hide()
            self._video_view.video_stack.setCursor(Qt.CursorShape.BlankCursor)
        self.setCursor(Qt.CursorShape.BlankCursor)

    def _reveal_fullscreen_ui(self) -> None:
        if not self.isFullScreen():
            return
        if self._fs_ui_hidden:
            self._fs_ui_hidden = False
            self.unsetCursor()
            self.fs_overlay.show()
            self.fs_overlay.place()
            if self._video_view is not None and self.current_is_video:
                self._video_view.video_stack.unsetCursor()
                if not self._minimal_mode:
                    self._video_view.controls_bar.show()
        self._fs_idle_timer.start()

    def eventFilter(self, watched, event: QEvent) -> bool:
        if self.isFullScreen() and event.type() == QEvent.Type.MouseMove:
            if isinstance(watched, QWidget) and (watched is self or self.isAncestorOf(watched)):
                self._reveal_fullscreen_ui()
        return super().eventFilter(watched, event)

    def toggle_always_on_top(self, enabled: Optional[bool] = None) -> bool:
        active = (not self._always_on_top) if enabled is None else bool(enabled)
        self._always_on_top = active
        was_visible = self.isVisible()
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, active)
        if was_visible:
            self.show()
        msg = "📌 Always on Top: ON" if active else "📌 Always on Top: OFF"
        self.status.showMessage(msg, 2000)
        if self._video_view is not None and self.current_is_video:
            self._video_view.show_osd(msg, 1400)
        return active

    def toggle_minimal_mode(self, enabled: Optional[bool] = None) -> bool:
        active = (not self._minimal_mode) if enabled is None else bool(enabled)
        self._minimal_mode = active
        if not self.isFullScreen():
            for bar in (self.top_bar, self.status):
                bar.setVisible(not active)
        if self._video_view is not None:
            self._video_view.controls_bar.setVisible(not active and not self._fs_ui_hidden)
        msg = "🪟 Minimal / PiP Mode: ON (Ctrl+H or Esc to restore)" if active else "🪟 Minimal Mode: OFF"
        self.status.showMessage(msg, 2500)
        if self._video_view is not None and self.current_is_video:
            self._video_view.show_osd("🪟 Minimal / PiP Mode" if active else "🪟 Normal Mode", 1500)
        return active

    def open_url_dialog(self) -> Optional[str]:
        url, ok = QInputDialog.getText(
            self,
            "Open Network Stream / URL",
            "Enter video or audio stream URL (http://, https://, rtsp://):",
            text=self._current_stream_url or "",
        )
        if ok and url.strip():
            self.open_stream_url(url.strip())
            return url.strip()
        return None

    def open_stream_url(self, url: str) -> None:
        if not self._confirm_discard_or_save():
            return
        self.current_is_video = True
        self.current_is_audio = False
        self._current_stream_url = url
        self.document = None
        self.stack.setCurrentWidget(self.video_view)
        self.video_view.load_url(
            url,
            slideshow_active=False,
            bookmarks=self.app_settings.get_bookmarks(url),
        )
        self._update_ui_state()
        self.status.showMessage(f"Streaming: {url}", 4000)

    def show_jump_to_time_dialog(self) -> Optional[int]:
        if not self.current_is_video:
            return None
        cur_ms = self.video_view.player.position()
        dur_ms = self.video_view.player.duration()
        text, ok = QInputDialog.getText(
            self,
            "Jump to Timestamp",
            "Enter timestamp (e.g. 1:30, 01:05:00, 90s, 50%, +30s):",
            text=_format_ms(cur_ms),
        )
        if not ok or not text.strip():
            return None
        target_ms = parse_timestamp_ms(text, duration_ms=dur_ms if dur_ms > 0 else None, current_ms=cur_ms)
        if target_ms is None:
            self.status.showMessage(f"Invalid timestamp: {text}", 2500)
            return None
        self.video_view.player.setPosition(target_ms)
        self.video_view.show_osd(f"⏩ Jumped to {_format_ms(target_ms)}", 1500)
        self.status.showMessage(f"Jumped to {_format_ms(target_ms)}", 2000)
        return target_ms

    def add_video_bookmark(self) -> None:
        if not self.current_is_video:
            return
        self.video_view.add_bookmark()

    def _on_bookmarks_changed(self, media_key: str, bookmarks: list) -> None:
        if media_key:
            self.app_settings.set_bookmarks(media_key, bookmarks)

    def cycle_video_subtitles(self) -> None:
        if not self.current_is_video:
            return
        self.video_view.cycle_subtitle_track()

    def cycle_video_audio_track(self) -> None:
        if not self.current_is_video:
            return
        self.video_view.cycle_audio_track()

    def adjust_subtitle_delay(self, delta_ms: int) -> None:
        if not self.current_is_video:
            return
        self.video_view.adjust_subtitle_delay(delta_ms)

    def jump_video_marker(self, direction: int) -> None:
        if not self.current_is_video:
            return
        self.video_view.jump_marker(direction)

    def toggle_info_overlay(self) -> None:
        self._info_visible = not self._info_visible
        self.canvas.set_info_overlay(self._info_visible, self._build_info_text() if self._info_visible else "")

    def show_media_info_dialog(self) -> None:
        """Open the geeky Media Inspector dialog showing bitrate, compression, and EXIF."""
        cur = self.navigator.current_file
        if cur is None or not cur.exists():
            self.status.showMessage("No file loaded to inspect.", 3000)
            return
        from .info_dialog import MediaInfoDialog

        dlg = MediaInfoDialog(cur, self)
        dlg.exec()

    def _build_info_text(self) -> str:
        cur = self.navigator.current_file
        if cur is None:
            return ""
        try:
            st = cur.stat()
            size_str = human_size(st.st_size)
            mtime_str = datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
        except OSError:
            size_str = "?"
            mtime_str = "?"

        dims = ""
        if self.document is not None:
            dims = f"{self.document.current.width()} × {self.document.current.height()} px"

        return (
            f"File      : {cur.name}\n"
            f"Folder    : {cur.parent}\n"
            f"Index     : {self.navigator.index + 1} / {self.navigator.count}\n"
            f"Resolution: {dims}\n"
            f"Size      : {size_str}\n"
            f"Modified  : {mtime_str}"
        )

    # ------------------------------------------------------------------
    # UI Status Updates
    # ------------------------------------------------------------------

    def _on_zoom_changed(self, scale: float) -> None:
        if not self.current_is_video and self.document is not None:
            self.lbl_zoom.setText(f"{int(round(scale * 100))}%")
        elif self.current_is_video and self._video_view is not None and self._video_view.is_zoomed:
            self.lbl_zoom.setText(f"{int(round(self._video_view.zoom_factor * 100))}%")
        else:
            self.lbl_zoom.setText("")

    def _on_video_zoom_changed(self, zoom: float) -> None:
        if not self.current_is_video:
            return
        if zoom > 1.0:
            pct = int(round(zoom * 100))
            self.lbl_zoom.setText(f"{pct}%")
            self.status.showMessage(f"🔍 Video zoom: {pct}% (drag to pan, 0 or Esc to reset)", 2000)
        else:
            self.lbl_zoom.setText("")
            self.status.showMessage("🔍 Video zoom: 100% (Fit)", 1500)

    def _on_video_volume_stepped(self, volume: int, muted: bool) -> None:
        if not self.current_is_video:
            return
        icon = "🔇" if (muted or volume == 0) else "🔊"
        self.status.showMessage(f"{icon} Volume: {volume}%", 1500)

    def _estimated_document_bytes(self) -> int:
        if self.document is None or self.document.current.isNull():
            return 0
        doc = self.document
        ck = int(doc.current.cacheKey())
        q = int(doc.target_save_quality)
        p_str = str(doc.path)
        if self._est_doc_cache[:3] == (ck, q, p_str):
            return self._est_doc_cache[3]
        est = estimate_encoded_size(doc.current, doc.path, quality=q)
        self._est_doc_cache = (ck, q, p_str, est)
        return est

    def _on_selection_changed(self, rect: QRect) -> None:
        is_ready = (not self.current_is_video and self.document is not None) or self.current_is_video
        self.btn_crop.setEnabled(is_ready)
        if self.current_is_video or self.document is None or self.document.current.isNull():
            self._crop_size_timer.stop()
            self.canvas.set_selection_size_hint("")
            return
        full_rect = self.document.current.rect()
        bounded = rect.intersected(full_rect)
        if bounded.isNull() or bounded == full_rect or bounded.width() < 2 or bounded.height() < 2:
            self._crop_size_timer.stop()
            self.canvas.set_selection_size_hint("")
            return
        if bounded.width() * bounded.height() <= 600_000:
            self._crop_size_timer.stop()
            self._compute_crop_selection_size_exact()
        else:
            # Instant area-proportional estimate while dragging handles on huge images, exact in 40ms
            base_bytes = self._estimated_document_bytes() if self.document.modified else 0
            if base_bytes <= 0:
                try:
                    base_bytes = self.document.path.stat().st_size
                except OSError:
                    base_bytes = self._estimated_document_bytes()
            area_ratio = (bounded.width() * bounded.height()) / float(max(1, full_rect.width() * full_rect.height()))
            approx = max(256, int(base_bytes * (area_ratio ** 0.85)))
            self.canvas.set_selection_size_hint(human_size(approx))
            self._crop_size_timer.start()

    def _compute_crop_selection_size_exact(self) -> None:
        if self.current_is_video or self.document is None or self.document.current.isNull():
            return
        full_rect = self.document.current.rect()
        bounded = self.canvas.selection.intersected(full_rect)
        if bounded.isNull() or bounded == full_rect or bounded.width() < 2 or bounded.height() < 2:
            self.canvas.set_selection_size_hint("")
            return
        cropped = crop_qimage(self.document.current, bounded)
        est = estimate_encoded_size(cropped, self.document.path, quality=self.document.target_save_quality)
        self.canvas.set_selection_size_hint(human_size(est))

    def _update_ui_state(self) -> None:
        nav_cur = self.navigator.current_file
        cur = self._active_media_path
        on_disk = nav_cur is not None and not self._current_stream_url
        has_media = (cur is not None) or bool(self._current_stream_url)
        is_img = has_media and not self.current_is_video and self.document is not None
        is_vid = on_disk and self.current_is_video and not self.current_is_audio
        self.color_bar.set_video_mode(bool(is_vid))

        self.btn_prev.setEnabled(self.navigator.count > 1)
        self.btn_next.setEnabled(self.navigator.count > 1)
        self.btn_color.setEnabled(has_media)
        self.act_file_save.setEnabled(bool(is_img))
        self.act_file_save_as.setEnabled(bool(is_img or is_vid))
        self.act_file_export_pdf.setEnabled(bool(is_img))
        self.act_file_rename.setEnabled(bool(on_disk))
        self.act_file_trash.setEnabled(bool(on_disk))
        self.act_file_info.setEnabled(bool(on_disk))

        self.btn_edit.setEnabled(is_img or is_vid)
        self.btn_caption.setEnabled(is_img or is_vid)
        self.btn_draw.setEnabled(bool(is_img))
        self.btn_erase.setEnabled(is_img or is_vid)
        self.btn_resize.setEnabled(is_img or is_vid)
        self.btn_paste.setEnabled(not is_vid)
        self.btn_rot_left.setEnabled(is_img or is_vid)
        self.btn_rot_right.setEnabled(is_img or is_vid)
        self.btn_shuffle_jump.setEnabled(self.navigator.count > 1)
        self.btn_goto.setEnabled(self.navigator.count > 0)
        self.act_draw.setVisible(bool(is_img))
        self.act_resize_image.setVisible(bool(is_img))
        self.act_paste_overlay.setVisible(not is_vid)
        self.act_insert_overlay.setVisible(bool(is_img))
        self.act_eyedropper.setVisible(bool(is_img))
        self.filter_menu.menuAction().setVisible(bool(is_img))
        self.act_export_pdf.setVisible(bool(is_img))
        self.act_strip_exif.setVisible(bool(is_img and on_disk))
        if not is_img and self.paste_bar.isVisible():
            self.paste_bar.hide()
        if not is_img and self.draw_bar.isVisible():
            self.draw_bar.hide()
        self._edit_video_sep.setVisible(bool(is_vid))
        self.act_crop_video.setVisible(bool(is_vid))
        self.act_storyboard.setVisible(bool(is_vid))
        self.act_speed_video.setVisible(bool(is_vid))
        self.act_strip_audio.setVisible(bool(is_vid))
        self.act_export_gif.setVisible(bool(is_vid))
        self.act_resize_video.setVisible(bool(is_vid))
        self.btn_crop.setEnabled(is_img or is_vid)
        if is_vid:
            self.btn_crop.setText("✂ Crop")
            self.btn_crop.setToolTip("Spatial Video Crop: drag borders to crop area & export MP4  (C)")
            self.btn_compress.setToolTip(
                "Export a WhatsApp Web friendly MP4 (lowered bitrate, H.264 + AAC, under 16 MB limit)  (K)"
            )
        else:
            self.btn_crop.setText("✂ Crop")
            self.btn_crop.setToolTip("Show border crop handles + aspect presets, then press C or Enter to crop  (C)")
            label = next((name for name, m in COMPRESSION_MODES if m == self.compress_mode), COMPRESSION_MODES[0][0])
            self.btn_compress.setToolTip(
                f"Compress & save as a variant in the same folder  (K)\nPreset: {label} — arrow to change"
            )
        self.btn_compress.setEnabled((is_img and on_disk) or is_vid)
        self.btn_fit.setEnabled(is_img or is_vid)
        self.btn_actual.setEnabled(is_img)
        self.btn_info.setEnabled(on_disk)

        modified = bool(is_img and self.document and self.document.modified)
        can_undo = bool(is_img and self.document and self.document.undo_stack)
        unsaved_new = bool(is_img and self.document and self.document.unsaved_new)
        has_color_adj = not self.color_bar.is_neutral
        self.btn_undo.setEnabled(can_undo)
        self.btn_save.setEnabled(modified or has_color_adj)

        if not has_media or (cur is None and not self._current_stream_url):
            self.setWindowTitle(__app_name__)
            self.lbl_position.setText("[0 / 0]")
            self.lbl_filename.setText("No file loaded")
            self.lbl_dimensions.setText("")
            self.lbl_zoom.setText("")
            self.lbl_modified.setText("")
            return

        if self._current_stream_url:
            self.setWindowTitle(f"{self._current_stream_url} — {__app_name__}")
            self.lbl_position.setText("[Stream]")
            self.lbl_filename.setText(self._current_stream_url)
            self.lbl_dimensions.setText("STREAM")
            self.lbl_zoom.setText("")
            self.lbl_modified.setText("")
            return

        idx_str = f"[{self.navigator.index + 1} / {self.navigator.count}]" if on_disk else "[New]"
        mod_prefix = "● " if modified else ""
        self.setWindowTitle(f"{mod_prefix}{cur.name}  {idx_str} — {__app_name__}")
        self.lbl_position.setText(idx_str)

        try:
            fsize = human_size(cur.stat().st_size) if on_disk else ""
        except OSError:
            fsize = ""
        if modified and is_img and self.document is not None:
            est_size = human_size(self._estimated_document_bytes())
            size_label = f"{fsize} → ~{est_size}" if fsize else f"~{est_size}"
            self.lbl_filename.setText(f"{cur.name}   ({size_label})")
        else:
            self.lbl_filename.setText(f"{cur.name}   ({fsize})" if fsize else cur.name)

        if is_img and self.document is not None:
            w = self.document.current.width()
            h = self.document.current.height()
            self.lbl_dimensions.setText(f"{w} × {h} px")
            self.lbl_zoom.setText(f"{int(round(self.canvas.zoom_scale * 100))}%")
            if unsaved_new:
                self.lbl_modified.setText("● NEW PASTE (Ctrl+S to save)")
            elif has_color_adj:
                self.lbl_modified.setText("● COLOR ADJ (Ctrl+S to save new)")
            elif modified:
                self.lbl_modified.setText("● MODIFIED (Ctrl+S to save)")
            else:
                self.lbl_modified.setText("")
            if self._info_visible and on_disk:
                self.canvas.set_info_overlay(True, self._build_info_text())
        else:
            self.lbl_dimensions.setText("AUDIO" if self.current_is_audio else ("VIDEO" if is_vid else ""))
            self.lbl_zoom.setText("")
            if has_color_adj:
                self.lbl_modified.setText("● COLOR ADJ (Ctrl+S to save frame)")
            else:
                self.lbl_modified.setText("")

    def closeEvent(self, event) -> None:
        if not self._confirm_discard_or_save():
            event.ignore()
            return
        self._fs_idle_timer.stop()
        app_inst = QApplication.instance()
        if app_inst is not None:
            app_inst.removeEventFilter(self)
        self._save_session()
        if self._video_view is not None:
            self._video_view.stop()
            self._video_view.shutdown()
        _OPEN_WINDOWS.discard(self)
        super().closeEvent(event)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._relayout_responsive_toolbar()
        if self.isFullScreen():
            self.fs_overlay.place()

    def changeEvent(self, event: QEvent) -> None:
        if event.type() == QEvent.Type.WindowStateChange:
            self._apply_fullscreen_chrome()
        super().changeEvent(event)

    def show_more_options_menu(self, anchor_widget: Optional[QWidget] = None, exec_menu: bool = True) -> QMenu:
        menu = QMenu(self)
        menu.setWindowFlags(menu.windowFlags() | Qt.WindowType.Popup)
        is_vid = self.current_is_video
        is_img = not is_vid and self.document is not None
        has_file = self.navigator.current_file is not None
        modified = bool(is_img and self.document.modified)

        def add(text: str, slot, enabled: bool = True, into: Optional[QMenu] = None) -> QAction:
            act = (into or menu).addAction(text, slot)
            act.setEnabled(enabled)
            return act

        # Top level: the everyday actions. Less frequent ones live in File / Image / View / Help.
        add("📂 Open File... (O)", self.open_file_dialog)
        recent_menu = menu.addMenu("🕘 Recent Folders")
        recent = self.app_settings.recent_folders
        for folder in recent:
            recent_menu.addAction(folder.replace("&", "&&"), lambda f=folder: self.open_recent_folder(f))
        if recent:
            recent_menu.addSeparator()
            add("Clear List", self.clear_recent_folders, True, recent_menu)
        else:
            add("No recent folders", lambda: None, False, recent_menu)
        add("🔎 Go to File... (Ctrl+G)", self.show_goto_dialog, self.navigator.count > 0)
        add("💾 Save (Ctrl+S)", self.save_current, modified)
        add("💾 Save As... (Ctrl+Shift+S)", self.save_as_dialog, is_img)
        file_menu = menu.addMenu("📁 File")
        add("🪟 New Empty Window (Ctrl+N)", self.new_empty_window, True, file_menu)
        add("📋 Copy Image (Ctrl+C)", self.copy_image_to_clipboard, is_img or is_vid, file_menu)
        if is_vid:
            add("📸 Save Screencap to Screenshots (B)", self.save_video_screencap, True, file_menu)
            add("🖼 Save Current Frame Next to Video (S)", self.save_video_frame, True, file_menu)
            add("🎞️ Save 4×4 Storyboard Sheet (Shift+S)", self.export_video_storyboard, True, file_menu)
            add("✂️ Crop Video Frame Area... (C)", self.open_video_crop_dialog, True, file_menu)
            add("⏩ Export Speed-Ramped / Timelapse...", self.open_speed_export_dialog, True, file_menu)
            add("📱 Export WhatsApp Video (K)", self.export_whatsapp_video, True, file_menu)
            add("🎞️ Export Animated GIF (G)", self.export_gif_video, True, file_menu)
            add("📐 Resize && Reframe Video...", self.resize_video_dialog, True, file_menu)
            add("🔇 Strip Audio (Lossless)", self.strip_video_audio, True, file_menu)
        else:
            add("📋 Paste Clipboard Image (Ctrl+V)", self.paste_image_overlay, True, file_menu)
            add("📄 Export to PDF / Passport ID Sheet... (Ctrl+P)", self.open_pdf_export_dialog, is_img, file_menu)
            add("🔒 Strip EXIF / GPS Metadata (Clean Copy)", self.strip_current_metadata, is_img and has_file, file_menu)
        add("Copy File Path (Ctrl+Shift+C)", self.copy_file_path, has_file, file_menu)
        add("✏ Rename... (F2)", self.rename_current_file, has_file, file_menu)
        add("🗑️ Move to Trash (Shift+Del)", self.move_current_to_trash, has_file, file_menu)
        add("Show in File Manager", self.show_in_file_manager, has_file, file_menu)
        add("Open in Default App", self.open_in_default_app, has_file, file_menu)
        menu.addSeparator()

        add(
            "✂ Trim Video (T)" if is_vid else "✂ Border Crop (C)",
            self.video_view.execute_trim if is_vid else self.trigger_crop_action,
            is_img or is_vid,
        )
        add("🧹 Erase / Redact Region... (X / Del)", self.open_erase_region_dialog, is_img or is_vid)
        add("💬 Add Caption / Text... (A)", self.open_caption_dialog, is_img or is_vid)
        add("🎨 Brightness && Contrast (Shift+B)", self.toggle_color_bar, is_img or is_vid)
        image_menu = menu.addMenu("🖼 Image")
        image_menu.setEnabled(is_img)
        add("✏️ Draw && Annotate (D)", self.toggle_draw_bar, is_img, image_menu)
        add("🎨 Pick Pixel Color / Eyedropper (P)", self.toggle_eyedropper, is_img, image_menu)
        add("📐 Resize / Resample... (Ctrl+R)", self.open_resize_dialog, is_img, image_menu)
        add("📋 Paste Image Overlay (Ctrl+V)", self.paste_image_overlay, is_img, image_menu)
        add("🖼 Insert Image Overlay from File... (Ctrl+Shift+V)", self.insert_overlay_from_file_dialog, is_img, image_menu)
        filters_sub = image_menu.addMenu("✨ Quick Filters")
        add("📄 Clean Document / Receipt Scan (Shift+D)", lambda: self.apply_image_filter("doc_scan"), is_img, filters_sub)
        add("⚡ Auto-Levels (Shift+A)", lambda: self.apply_image_filter("auto_levels"), is_img, filters_sub)
        add("🔍 Sharpen (Shift+S)", lambda: self.apply_image_filter("sharpen"), is_img, filters_sub)
        add("⚫ Grayscale (Shift+G)", lambda: self.apply_image_filter("grayscale"), is_img, filters_sub)
        add("🌗 Invert Colors (Shift+N)", lambda: self.apply_image_filter("invert"), is_img, filters_sub)
        add("📜 Vintage Sepia", lambda: self.apply_image_filter("sepia"), is_img, filters_sub)
        image_menu.addSeparator()
        add("↺ Rotate Left 90° (L)", self.rotate_left, is_img, image_menu)
        add("↻ Rotate Right 90° (R)", self.rotate_right, is_img, image_menu)
        add("⇆ Flip Horizontal (H)", self.flip_horizontal, is_img, image_menu)
        add("⇅ Flip Vertical (V)", self.flip_vertical, is_img, image_menu)
        add("↶ Undo Edit (Ctrl+Z)", self.undo_edit, modified, image_menu)
        image_menu.addSeparator()
        add("🗜 Compress Variant (K)", self.compress_current_variant, is_img, image_menu)
        presets = image_menu.addMenu("Compression Preset")
        for label, mode_id in COMPRESSION_MODES:
            presets.addAction(self._compress_actions[mode_id])
        menu.addSeparator()

        add("🎲 Random File (Ctrl+M)", self.random_item, self.navigator.count > 1)
        slide = add("▶ Slideshow (W or F5)", self.toggle_slideshow)
        slide.setCheckable(True)
        slide.setChecked(self.slideshow_active)
        view_menu = menu.addMenu("👁 View")
        add("⊞ Fit to Window (0)", self.canvas.zoom_fit, is_img, view_menu)
        add("1:1 Actual Size (1)", self.canvas.zoom_actual, is_img, view_menu)
        add("⛶ Fullscreen (F)", self.toggle_fullscreen, True, view_menu)
        aot = add("📌 Always on Top (Alt+T)", self.toggle_always_on_top, True, view_menu)
        aot.setCheckable(True)
        aot.setChecked(self._always_on_top)
        mini = add("🪟 Minimal / PiP Mode (Ctrl+H)", self.toggle_minimal_mode, True, view_menu)
        mini.setCheckable(True)
        mini.setChecked(self._minimal_mode)
        if is_vid:
            view_menu.addSeparator()
            add("⏩ Jump to Timestamp... (Ctrl+T)", self.show_jump_to_time_dialog, True, view_menu)
            add("💬 Subtitles && Audio Tracks...", self.video_view.show_tracks_menu, True, view_menu)
            add("🔖 Chapters && Bookmarks... (Ctrl+B)", self.video_view.show_bookmarks_menu, True, view_menu)
        sort_menu = view_menu.addMenu("Sort Files By")
        sort_group = QActionGroup(sort_menu)
        for mode, label in SORT_MODES.items():
            act = sort_menu.addAction(label, lambda m=mode: self.set_sort_mode(m))
            act.setCheckable(True)
            act.setChecked(self.navigator.sort_mode == mode)
            sort_group.addAction(act)
        add("ℹ Media Inspector / Info Card (Ctrl+I)", self.show_media_info_dialog, has_file)
        menu.addSeparator()

        add("⚙ Settings... (Ctrl+,)", self.show_settings_dialog)
        help_menu = menu.addMenu("❓ Help")
        add("⌨ Keyboard Shortcuts...", self.show_shortcuts_dialog, True, help_menu)
        add("🔄 Check for Updates...", self.check_for_updates, not self.update_checker.running, help_menu)
        auto = add("Check for Updates on Startup", self._toggle_startup_update_check, True, help_menu)
        auto.setCheckable(True)
        auto.setChecked(self.update_settings.check_on_startup)
        add("🦉 About HakuView...", self.show_about_dialog, True, help_menu)

        if exec_menu:
            menu.exec(menu_position_under(menu, anchor_widget or self.btn_more, fallback=self))
        return menu

    def show_shortcuts_dialog(self) -> None:
        # Generated from the same tables that bind the keys, so the help can't drift.
        rows = self._KEYPRESS_HELP + [(label, text) for _seqs, _fn, label, text in self._shortcut_table if label]
        dialogs.show_shortcuts_dialog(self, rows)

    # ------------------------------------------------------------------
    # Updates
    # ------------------------------------------------------------------

    def _toggle_startup_update_check(self) -> None:
        self.update_settings.check_on_startup = not self.update_settings.check_on_startup
        state = "on" if self.update_settings.check_on_startup else "off"
        self.status.showMessage(f"Update check on startup turned {state}.", 3000)

    def check_for_updates(self, manual: bool = True) -> None:
        """Ask GitHub for the newest tagged version. Manual checks also report 'up to date' / errors."""
        self._update_check_manual = manual
        if manual:
            self.status.showMessage("🔄 Checking for updates...", 3000)
        self.update_checker.start()

    def _on_update_check_finished(self, latest: str, error: str) -> None:
        manual = self._update_check_manual
        self.update_settings.mark_checked()
        if error:
            if manual:
                QMessageBox.information(self, "Check for Updates", f"Couldn't reach GitHub to check for updates.\n\n{error}")
            return
        if not latest:
            if manual:
                QMessageBox.information(
                    self,
                    "Check for Updates",
                    f"No releases are published on GitHub yet, so there's nothing to compare against.\n\n"
                    f"You have {__app_name__} {display_version()}.",
                )
            return
        if not is_newer(latest):
            if manual:
                QMessageBox.information(
                    self, "Check for Updates", f"You're up to date: {__app_name__} {display_version()} (latest is {latest})."
                )
            return
        if not manual and latest == self.update_settings.skipped_version:
            return
        self._show_update_prompt(latest)

    def _show_update_prompt(self, latest: str) -> None:
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Information)
        box.setWindowTitle("Update Available")
        box.setText(f"<b>{__app_name__} {latest}</b> is available.")
        box.setInformativeText(f"You have {__version__}.")
        update_label = "Update Now" if can_self_update() else "Open Download Page"
        btn_update = box.addButton(update_label, QMessageBox.ButtonRole.AcceptRole)
        btn_skip = box.addButton("Skip This Version", QMessageBox.ButtonRole.DestructiveRole)
        box.addButton("Later", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(btn_update)
        auto = QCheckBox("Check for updates on startup")
        auto.setChecked(self.update_settings.check_on_startup)
        box.setCheckBox(auto)
        box.exec()

        self.update_settings.check_on_startup = auto.isChecked()
        clicked = box.clickedButton()
        if clicked is btn_skip:
            self.update_settings.skipped_version = latest
        elif clicked is btn_update:
            self.run_update()

    def run_update(self) -> None:
        if not can_self_update():
            QDesktopServices.openUrl(QUrl(RELEASES_URL))
            return
        if self._update_runner is not None:
            return
        progress = QProgressDialog("Updating HakuView...", None, 0, 0, self)
        progress.setWindowTitle("Updating")
        progress.setMinimumDuration(0)
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.show()

        runner = UpdateRunner(self)
        self._update_runner = runner

        def done(ok: bool, output: str) -> None:
            progress.close()
            self._update_runner = None
            runner.deleteLater()
            self._on_update_finished(ok, output)

        runner.finished.connect(done)
        runner.start()

    def _on_update_finished(self, ok: bool, output: str) -> None:
        if not ok:
            box = QMessageBox(QMessageBox.Icon.Warning, "Update Failed", "The update didn't complete.", parent=self)
            box.setDetailedText(output[-4000:])
            box.exec()
            return
        reply = QMessageBox.question(
            self,
            "Update Installed",
            "HakuView was updated. Restart now to use the new version?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if reply == QMessageBox.StandardButton.Yes:
            self.restart()

    def restart(self) -> None:
        """Close (honoring the unsaved-changes prompt) and relaunch on the same file."""
        current = self.navigator.current_file
        args = ["-m", "hakuview.cli"] + ([str(current)] if current else [])
        if self.close():
            QProcess.startDetached(gui_python(), args)

    def show_about_dialog(self) -> None:
        dialogs.show_about_dialog(self)
