"""Cross-platform desktop shortcut, file association, and self-updater utilities for HakuView."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys

from .folder_scanner import AUDIO_EXTENSIONS, IMAGE_EXTENSIONS, SUPPORTED_EXTENSIONS, VIDEO_EXTENSIONS

HAKUVIEW_SVG_ICON = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128">
  <rect width="128" height="128" rx="26" fill="#0f172a"/>
  <rect x="14" y="22" width="100" height="84" rx="12" fill="#1e293b" stroke="#38bdf8" stroke-width="5"/>
  <circle cx="42" cy="48" r="11" fill="#facc15"/>
  <path d="M22 96 L52 64 L74 84 L92 66 L106 96 Z" fill="#38bdf8"/>
</svg>
"""

MIME_TYPES = [
    "image/jpeg",
    "image/png",
    "image/webp",
    "image/gif",
    "image/bmp",
    "image/tiff",
    "image/svg+xml",
    "image/avif",
    "image/heic",
    "image/heif",
    "video/mp4",
    "video/x-matroska",
    "video/webm",
    "video/x-msvideo",
    "video/quicktime",
    "audio/mpeg",
    "audio/flac",
    "audio/wav",
    "audio/mp4",
    "audio/ogg",
    "audio/aac",
    "audio/opus",
]


def _resolve_executable_command() -> str:
    """Find the installed `hakuview` executable path or fallback to python -m hakuview.cli."""
    which_hv = shutil.which("hakuview")
    if which_hv:
        return str(Path(which_hv).resolve())
    exe_dir = Path(sys.executable).parent
    for candidate_name in ("hakuview", "hakuview.exe", "hakuview-gui.exe"):
        candidate = exe_dir / candidate_name
        if candidate.exists():
            return str(candidate.resolve())
    return f'"{sys.executable}" -m hakuview.cli'


def install_desktop_integration() -> str:
    """Install OS desktop launcher & 'Open With HakuView' association on Linux, macOS, or Windows."""
    if sys.platform.startswith("win"):
        return _install_windows_integration()
    if sys.platform == "darwin":
        return _install_macos_integration()
    return _install_linux_integration()


def uninstall_desktop_integration() -> str:
    """Remove OS desktop launcher & context menu associations."""
    if sys.platform.startswith("win"):
        return _uninstall_windows_integration()
    if sys.platform == "darwin":
        return _uninstall_macos_integration()
    return _uninstall_linux_integration()


def _install_macos_integration() -> str:
    """Create ~/Applications/HakuView.app bundle and register file associations with LaunchServices."""
    import plistlib

    app_dir = Path.home() / "Applications" / "HakuView.app"
    contents_dir = app_dir / "Contents"
    macos_dir = contents_dir / "MacOS"
    res_dir = contents_dir / "Resources"
    macos_dir.mkdir(parents=True, exist_ok=True)
    res_dir.mkdir(parents=True, exist_ok=True)

    # 1. Generate hakuview.icns (or PNG fallback) via Pillow
    icns_path = res_dir / "hakuview.icns"
    try:
        from PIL import Image, ImageDraw

        img = Image.new("RGBA", (256, 256), (15, 23, 42, 255))
        draw = ImageDraw.Draw(img)
        draw.rounded_rectangle([16, 26, 240, 230], radius=28, fill=(30, 41, 59), outline=(56, 189, 248), width=10)
        draw.ellipse([64, 74, 116, 126], fill=(250, 204, 21))
        draw.polygon([(36, 204), (104, 124), (148, 168), (188, 128), (220, 204)], fill=(56, 189, 248))
        img.save(str(icns_path), format="ICNS")
    except Exception:
        pass

    # 2. Launcher executable script inside Contents/MacOS/HakuView
    exec_cmd = _resolve_executable_command()
    launcher = macos_dir / "HakuView"
    launcher.write_text(
        "#!/bin/sh\n"
        'export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"\n'
        f"exec {exec_cmd} \"$@\"\n",
        encoding="utf-8",
    )
    launcher.chmod(0o755)

    # 3. Info.plist with CFBundleDocumentTypes for all supported image & video extensions
    exts = [ext.lstrip(".") for ext in sorted(SUPPORTED_EXTENSIONS)]
    plist_data = {
        "CFBundleName": "HakuView",
        "CFBundleDisplayName": "HakuView",
        "CFBundleIdentifier": "net.hakanu.hakuview",
        "CFBundleVersion": "1.0",
        "CFBundlePackageType": "APPL",
        "CFBundleExecutable": "HakuView",
        "CFBundleIconFile": "hakuview.icns",
        "NSHighResolutionCapable": True,
        "CFBundleDocumentTypes": [
            {
                "CFBundleTypeName": "Media File",
                "CFBundleTypeRole": "Viewer",
                "LSHandlerRank": "Alternate",
                "CFBundleTypeExtensions": exts,
                "CFBundleTypeMIMETypes": MIME_TYPES,
            }
        ],
    }
    info_plist = contents_dir / "Info.plist"
    with info_plist.open("wb") as fp:
        plistlib.dump(plist_data, fp)

    # 4. Register with macOS LaunchServices so Finder's 'Open With' & Spotlight pick it up immediately
    lsregister = (
        "/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister"
    )
    if Path(lsregister).exists():
        subprocess.run([lsregister, "-f", str(app_dir)], check=False, capture_output=True)

    return f"Installed macOS application bundle: {app_dir}"


def _uninstall_macos_integration() -> str:
    app_dir = Path.home() / "Applications" / "HakuView.app"
    if app_dir.exists():
        shutil.rmtree(app_dir)
        return f"Removed macOS application bundle: {app_dir}"
    return "No macOS HakuView.app bundle found."


def _install_linux_integration() -> str:
    home = Path.home()
    apps_dir = home / ".local" / "share" / "applications"
    icons_dir = home / ".local" / "share" / "icons" / "hicolor" / "scalable" / "apps"
    apps_dir.mkdir(parents=True, exist_ok=True)
    icons_dir.mkdir(parents=True, exist_ok=True)

    icon_path = icons_dir / "hakuview.svg"
    icon_path.write_text(HAKUVIEW_SVG_ICON, encoding="utf-8")

    exec_cmd = _resolve_executable_command()
    mime_str = ";".join(MIME_TYPES) + ";"

    desktop_content = (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=HakuView\n"
        "GenericName=Image & Video Viewer\n"
        "Comment=Fast IrfanView-style image and video viewer\n"
        f"Exec={exec_cmd} %f\n"
        f"Icon={icon_path}\n"
        "Terminal=false\n"
        "Categories=Graphics;Viewer;Photography;AudioVideo;Player;\n"
        f"MimeType={mime_str}\n"
        "StartupNotify=false\n"
    )
    desktop_file = apps_dir / "hakuview.desktop"
    desktop_file.write_text(desktop_content, encoding="utf-8")
    desktop_file.chmod(0o755)

    update_db = shutil.which("update-desktop-database")
    if update_db:
        subprocess.run([update_db, str(apps_dir)], check=False, capture_output=True)

    return f"Installed Linux desktop launcher: {desktop_file}"


def _uninstall_linux_integration() -> str:
    home = Path.home()
    desktop_file = home / ".local" / "share" / "applications" / "hakuview.desktop"
    icon_path = home / ".local" / "share" / "icons" / "hicolor" / "scalable" / "apps" / "hakuview.svg"
    removed = []
    for p in (desktop_file, icon_path):
        if p.exists():
            p.unlink()
            removed.append(str(p))
    return f"Removed: {', '.join(removed)}" if removed else "No Linux desktop entry found."


def ensure_hakuview_ico() -> Path:
    """Ensure the multi-resolution HakuView ICO file exists on disk and return its path."""
    if sys.platform.startswith("win"):
        base_dir = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / "HakuView"
    else:
        base_dir = Path.home() / ".local" / "share" / "icons" / "hakuview"

    ico_path = base_dir / "hakuview.ico"
    if ico_path.exists() and ico_path.stat().st_size > 0:
        return ico_path

    base_dir.mkdir(parents=True, exist_ok=True)
    try:
        from PIL import Image, ImageDraw

        img = Image.new("RGBA", (256, 256), (15, 23, 42, 255))
        draw = ImageDraw.Draw(img)
        # Rounded container border
        draw.rounded_rectangle([16, 26, 240, 230], radius=28, fill=(30, 41, 59), outline=(56, 189, 248), width=10)
        # Golden eye
        draw.ellipse([64, 74, 116, 126], fill=(250, 204, 21))
        # Stylized mountain / wings
        draw.polygon([(36, 204), (104, 124), (148, 168), (188, 128), (220, 204)], fill=(56, 189, 248))
        img.save(
            str(ico_path),
            format="ICO",
            sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
        )
    except Exception:
        pass
    return ico_path


# Thumbnail providers kept on HakuView's ProgIDs so Explorer still shows previews.
_PHOTO_THUMBNAILER = "{C7657C4A-9F68-40fa-A4DF-96BC08EB3551}"
_VIDEO_THUMBNAILER = "{9DBD2C50-62AD-11D0-B88D-00A024ABF13F}"
_SHELLEX_THUMBNAIL_KEYS = ("{e357fccd-a995-4576-b01f-234630154e96}", "{BB2E617C-0920-11d1-9A0B-00C04FC2D6C1}")
_WIN_PROGIDS = {
    "HakuView.Image": ("HakuView Image", "image", _PHOTO_THUMBNAILER, IMAGE_EXTENSIONS),
    "HakuView.Video": ("HakuView Video", "video", _VIDEO_THUMBNAILER, VIDEO_EXTENSIONS),
    "HakuView.Audio": ("HakuView Audio", "audio", None, AUDIO_EXTENSIONS),
}
_WIN_APP_EXES = ("hakuview-gui.exe", "hakuview.exe")
_WIN_CONTEXT_MENU_KEYS = (
    r"Software\Classes\SystemFileAssociations\image\shell\HakuView",
    r"Software\Classes\SystemFileAssociations\video\shell\HakuView",
    r"Software\Classes\SystemFileAssociations\audio\shell\HakuView",
    r"Software\Classes\Directory\shell\HakuView",
)
_WIN_LEGACY_CONTEXT_MENU_KEYS = (r"Software\Classes\*\shell\HakuView",)
_WIN_CAPABILITIES_KEY = r"Software\HakuView\Capabilities"
_WIN_REGISTERED_APPS_KEY = r"Software\RegisteredApplications"


def _resolve_windows_command() -> str:
    """Quoted executable for registry commands. Prefers hakuview-gui.exe: the console
    hakuview.exe would flash a terminal window every time a file is opened from Explorer."""
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    candidates = [Path(sys.executable).parent / "hakuview-gui.exe", Path(sys.executable).parent / "Scripts" / "hakuview-gui.exe"]
    which_gui = shutil.which("hakuview-gui")
    if which_gui:
        candidates.insert(0, Path(which_gui))
    for candidate in candidates:
        if candidate.exists():
            return f'"{candidate.resolve()}"'
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    return f'"{pythonw if pythonw.exists() else sys.executable}" -m hakuview.cli'


def _reg_set(path: str, values: dict) -> None:
    """Create HKCU\\<path> and write string values ('' = the key's default value)."""
    import winreg  # type: ignore[import-not-found]

    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, path) as k:
        for name, value in values.items():
            if isinstance(value, int):
                winreg.SetValueEx(k, name, 0, winreg.REG_DWORD, value)
            else:
                winreg.SetValueEx(k, name, 0, winreg.REG_SZ, value)


def _reg_delete_tree(path: str) -> bool:
    """Delete HKCU\\<path> with all its subkeys; False if it didn't exist."""
    import winreg  # type: ignore[import-not-found]

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path, 0, winreg.KEY_READ) as k:
            children = []
            i = 0
            while True:
                try:
                    children.append(winreg.EnumKey(k, i))
                except OSError:
                    break
                i += 1
    except OSError:
        return False
    for child in children:
        _reg_delete_tree(rf"{path}\{child}")
    try:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, path)
    except OSError:
        return False
    return True


def _parse_ico_for_pe_resources(ico_bytes: bytes) -> tuple[bytes, list[tuple[int, bytes]]]:
    """Convert raw .ico bytes into (RT_GROUP_ICON bytes, [(icon_id, RT_ICON bytes), ...])."""
    if len(ico_bytes) < 6:
        raise ValueError("ICO file too small")
    reserved, img_type, count = struct.unpack_from("<HHH", ico_bytes, 0)
    if reserved != 0 or img_type != 1 or count == 0:
        raise ValueError("Invalid ICO header")
    if len(ico_bytes) < 6 + count * 16:
        raise ValueError("Truncated ICO directory")

    group_parts = [struct.pack("<HHH", 0, 1, count)]
    icon_entries: list[tuple[int, bytes]] = []
    for idx in range(count):
        b_w, b_h, b_cc, b_res, planes, bpp, size, offset = struct.unpack_from("<BBBBHHII", ico_bytes, 6 + idx * 16)
        if offset + size > len(ico_bytes):
            raise ValueError("Truncated ICO image data")
        icon_id = idx + 1
        group_parts.append(struct.pack("<BBBBHHIH", b_w, b_h, b_cc, b_res, planes, bpp, size, icon_id))
        icon_entries.append((icon_id, ico_bytes[offset : offset + size]))
    return b"".join(group_parts), icon_entries


def _pe_overlay_bytes(pe_bytes: bytes) -> bytes:
    """Return any trailing overlay bytes appended past the last PE section (e.g. uv trampoline footer)."""
    if len(pe_bytes) < 64 or pe_bytes[:2] != b"MZ":
        return b""
    pe_offset = struct.unpack_from("<I", pe_bytes, 0x3C)[0]
    if pe_offset + 24 > len(pe_bytes) or pe_bytes[pe_offset : pe_offset + 4] != b"PE\x00\x00":
        return b""
    num_sections = struct.unpack_from("<H", pe_bytes, pe_offset + 6)[0]
    opt_hdr_size = struct.unpack_from("<H", pe_bytes, pe_offset + 20)[0]
    sec_table = pe_offset + 24 + opt_hdr_size
    if sec_table + num_sections * 40 > len(pe_bytes):
        return b""
    pe_end = 0
    for i in range(num_sections):
        raw_size, raw_ptr = struct.unpack_from("<II", pe_bytes, sec_table + i * 40 + 16)
        if raw_size and raw_ptr:
            pe_end = max(pe_end, raw_ptr + raw_size)
    if 0 < pe_end < len(pe_bytes):
        return pe_bytes[pe_end:]
    return b""


def _embed_icon_in_windows_exe(exe_path: Path, ico_path: Path) -> bool:
    """Embed `ico_path` as RT_GROUP_ICON (#1) inside a Windows PE executable (preserving PE overlays).

    Windows 11 Explorer's video thumbnail app-badge extracts the icon directly from the target
    .exe binary; uv's generated hakuview-gui.exe trampoline ships with no icon resource.
    Works on a temp copy first so the original executable is never left half-written.
    """
    if not sys.platform.startswith("win") or not exe_path.exists() or not ico_path.exists():
        return False
    tmp_path = exe_path.with_name(exe_path.name + ".icontmp")
    try:
        ico_bytes = ico_path.read_bytes()
        group_bytes, icon_entries = _parse_ico_for_pe_resources(ico_bytes)
        orig_bytes = exe_path.read_bytes()
        overlay = _pe_overlay_bytes(orig_bytes)
        shutil.copy2(exe_path, tmp_path)

        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.BeginUpdateResourceW.argtypes = [wintypes.LPCWSTR, wintypes.BOOL]
        kernel32.BeginUpdateResourceW.restype = wintypes.HANDLE
        kernel32.UpdateResourceW.argtypes = [
            wintypes.HANDLE,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.WORD,
            wintypes.LPVOID,
            wintypes.DWORD,
        ]
        kernel32.UpdateResourceW.restype = wintypes.BOOL
        kernel32.EndUpdateResourceW.argtypes = [wintypes.HANDLE, wintypes.BOOL]
        kernel32.EndUpdateResourceW.restype = wintypes.BOOL

        RT_ICON = ctypes.c_void_p(3)
        RT_GROUP_ICON = ctypes.c_void_p(14)

        handle = kernel32.BeginUpdateResourceW(str(tmp_path), False)
        if not handle:
            return False
        committed = False
        try:
            for icon_id, data in icon_entries:
                if not kernel32.UpdateResourceW(
                    handle,
                    ctypes.cast(RT_ICON, wintypes.LPCWSTR),
                    ctypes.cast(ctypes.c_void_p(icon_id), wintypes.LPCWSTR),
                    0,
                    data,
                    len(data),
                ):
                    return False
            if not kernel32.UpdateResourceW(
                handle,
                ctypes.cast(RT_GROUP_ICON, wintypes.LPCWSTR),
                ctypes.cast(ctypes.c_void_p(1), wintypes.LPCWSTR),
                0,
                group_bytes,
                len(group_bytes),
            ):
                return False
            if not kernel32.EndUpdateResourceW(handle, False):
                return False
            committed = True
        finally:
            if not committed:
                kernel32.EndUpdateResourceW(handle, True)

        # Preserve trailing PE overlay bytes (e.g. uv trampoline script footer) if EndUpdateResourceW stripped them.
        if overlay:
            updated = tmp_path.read_bytes()
            if not updated.endswith(overlay):
                tmp_path.write_bytes(updated + overlay)

        os.replace(tmp_path, exe_path)
        return True
    except Exception:
        return False
    finally:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass


def _windows_start_menu_shortcut_path() -> Path:
    appdata = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    return appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "HakuView.lnk"


def _split_windows_command(exec_cmd: str) -> tuple[str, str]:
    """Split a quoted Windows command like '\"C:\\...\\pythonw.exe\" -m hakuview.cli' into (target, args)."""
    cmd = exec_cmd.strip()
    if cmd.startswith('"'):
        end = cmd.find('"', 1)
        if end > 0:
            return cmd[1:end], cmd[end + 1 :].strip()
    parts = cmd.split(None, 1)
    return (parts[0], parts[1] if len(parts) > 1 else "") if parts else ("", "")


def _create_windows_start_menu_shortcut(exec_cmd: str, ico_path: Path) -> bool:
    """Create %APPDATA%\\Microsoft\\Windows\\Start Menu\\Programs\\HakuView.lnk so HakuView appears in Start Menu."""
    if not sys.platform.startswith("win"):
        return False
    target, args = _split_windows_command(exec_cmd)
    if not target:
        return False
    lnk_path = _windows_start_menu_shortcut_path()
    try:
        lnk_path.parent.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env["HV_LNK"] = str(lnk_path)
        env["HV_TARGET"] = target
        env["HV_ARGS"] = args
        env["HV_ICON"] = f"{ico_path},0"
        ps_script = (
            "$ws = New-Object -ComObject WScript.Shell; "
            "$s = $ws.CreateShortcut($env:HV_LNK); "
            "$s.TargetPath = $env:HV_TARGET; "
            "$s.Arguments = $env:HV_ARGS; "
            "$s.IconLocation = $env:HV_ICON; "
            "$s.Description = 'HakuView - Fast image, video, and audio viewer'; "
            "$s.Save()"
        )
        res = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
            env=env,
            capture_output=True,
            check=False,
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return res.returncode == 0 and lnk_path.exists()
    except Exception:
        return False


def _refresh_windows_shell() -> None:
    """Tell Explorer associations changed and rebuild its icon cache, so the new icon
    appears in "Open with" without logging out."""
    try:
        import ctypes

        SHCNE_ASSOCCHANGED = 0x08000000
        SHCNF_IDLIST = 0x0000
        ctypes.windll.shell32.SHChangeNotify(SHCNE_ASSOCCHANGED, SHCNF_IDLIST, None, None)
    except Exception:
        pass
    try:
        subprocess.run(["ie4uinit.exe", "-show"], check=False, timeout=15, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        pass


def _install_windows_integration() -> str:
    import winreg  # type: ignore[import-not-found]

    ico_path = ensure_hakuview_ico()
    # Icon locations are "path,index" without quotes; the shell splits on the last comma.
    icon = f"{ico_path},0"
    exec_cmd = _resolve_windows_command()
    open_cmd = f'{exec_cmd} "%1"'

    # 0. Embed hakuview.ico directly into hakuview-gui.exe (and hakuview.exe if unlocked) so
    # Windows 11 Explorer's video thumbnail app-badge extracts the real HakuView icon instead of
    # the generic blue window fallback.
    if exec_cmd.startswith('"'):
        exe_candidate = Path(exec_cmd.split('"', 2)[1])
        if exe_candidate.suffix.lower() == ".exe" and exe_candidate.name.lower() in _WIN_APP_EXES:
            _embed_icon_in_windows_exe(exe_candidate, ico_path)
            sibling = exe_candidate.with_name("hakuview.exe" if exe_candidate.name.lower() == "hakuview-gui.exe" else "hakuview-gui.exe")
            if sibling.exists():
                _embed_icon_in_windows_exe(sibling, ico_path)

    # 1. Explorer context menu ONLY for media perceived types (image/video/audio) and folders,
    # never for "*" (which caused HakuView to appear for .txt and unrelated files).
    for legacy_key in _WIN_LEGACY_CONTEXT_MENU_KEYS:
        _reg_delete_tree(legacy_key)
    for target in _WIN_CONTEXT_MENU_KEYS:
        title = "Open Folder in HakuView" if "\\Directory\\" in target else "Open with HakuView"
        _reg_set(target, {"": title, "Icon": icon})
        _reg_set(target + r"\command", {"": open_cmd})

    # 2. ProgIDs. The "How do you want to open this file?" / "Open with" dialog takes the
    # name and icon of a ProgID entry from its Application subkey; without one it falls back
    # to the icon embedded in the .exe, and pip/uv launcher stubs have none. This is what makes
    # HakuView's own icon show up there.
    for progid, (type_name, perceived, thumbnailer, _exts) in _WIN_PROGIDS.items():
        base = rf"Software\Classes\{progid}"
        _reg_set(base, {"": f"{type_name} File", "FriendlyTypeName": type_name, "PerceivedType": perceived})
        _reg_set(base + r"\DefaultIcon", {"": icon})
        _reg_set(
            base + r"\Application",
            {
                "ApplicationName": "HakuView",
                "ApplicationIcon": icon,
                "ApplicationCompany": "HakuView",
                "ApplicationDescription": "Fast, keyboard-driven image, video, and audio viewer",
            },
        )
        _reg_set(base + r"\shell\open", {"Icon": icon})
        _reg_set(base + r"\shell\open\command", {"": open_cmd})
        if thumbnailer:
            for shellex in _SHELLEX_THUMBNAIL_KEYS:
                _reg_set(rf"{base}\ShellEx\{shellex}", {"": thumbnailer})

    # 3. Applications\<exe>: set ApplicationIcon + DefaultIcon so existing UserChoice entries
    # and the Windows 11 Open With dialog show the real HakuView icon instead of the generic
    # Windows window icon. Never set NoOpenWith here — Windows 11 uses it to suppress ProgIDs
    # targeting this exe from Default Apps and the "Always" button in Open With.
    for exe_name in _WIN_APP_EXES:
        app_path = rf"Software\Classes\Applications\{exe_name}"
        _reg_set(
            app_path,
            {
                "FriendlyAppName": "HakuView",
                "ApplicationName": "HakuView",
                "ApplicationIcon": icon,
                "ApplicationCompany": "HakuView",
                "ApplicationDescription": "Fast, keyboard-driven image, video, and audio viewer",
            },
        )
        # Clean up NoOpenWith if written by v0.9.7/v0.9.8
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, app_path, 0, winreg.KEY_SET_VALUE) as k:
                winreg.DeleteValue(k, "NoOpenWith")
        except OSError:
            pass
        _reg_set(app_path + r"\DefaultIcon", {"": icon})
        _reg_set(app_path + r"\shell\open", {"Icon": icon})
        _reg_set(app_path + r"\shell\open\command", {"": open_cmd})
        _reg_set(app_path + r"\SupportedTypes", {ext: "" for ext in sorted(SUPPORTED_EXTENSIONS)})

    # 4. Windows 10/11 Default Apps Capabilities registration (canonical icon + extension list).
    _reg_set(
        _WIN_CAPABILITIES_KEY,
        {
            "ApplicationName": "HakuView",
            "ApplicationDescription": "Fast, keyboard-driven image, video, and audio viewer",
            "ApplicationIcon": icon,
        },
    )
    file_assocs = {}
    for progid, (_type_name, _perceived, _thumbnailer, exts) in _WIN_PROGIDS.items():
        for ext in exts:
            file_assocs[ext] = progid
    _reg_set(_WIN_CAPABILITIES_KEY + r"\FileAssociations", file_assocs)
    _reg_set(_WIN_REGISTERED_APPS_KEY, {"HakuView": _WIN_CAPABILITIES_KEY})

    # 5. List HakuView under every media extension's "Open with", keeping thumbnails working.
    # If the user once chose "Always use hakuview-gui.exe", Windows pointed .ext straight at the
    # exe (losing PerceivedType and the thumbnail handlers); point it back at our ProgID.
    for progid, (_type_name, perceived, _thumbnailer, exts) in _WIN_PROGIDS.items():
        for ext in exts:
            ext_key = rf"Software\Classes\{ext}"
            try:
                _reg_set(ext_key, {"PerceivedType": perceived})
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, ext_key, 0, winreg.KEY_READ | winreg.KEY_WRITE) as k:
                    try:
                        val, _ = winreg.QueryValueEx(k, "")
                        if "hakuview" in val.lower() or val.endswith(".exe"):
                            winreg.SetValueEx(k, "", 0, winreg.REG_SZ, progid)
                    except OSError:
                        pass
                with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"{ext_key}\OpenWithProgids") as k:
                    winreg.SetValueEx(k, progid, 0, winreg.REG_NONE, b"")
            except OSError:
                pass

    # 6. Create Start Menu shortcut so HakuView appears in Start Menu search & All Apps.
    _create_windows_start_menu_shortcut(exec_cmd, ico_path)

    _refresh_windows_shell()
    return f"Registered HakuView in Start Menu and Explorer's 'Open with' list with its icon ({ico_path}), command: {exec_cmd}"


def _uninstall_windows_integration() -> str:
    import winreg  # type: ignore[import-not-found]

    removed = [key for key in (*_WIN_CONTEXT_MENU_KEYS, *_WIN_LEGACY_CONTEXT_MENU_KEYS) if _reg_delete_tree(key)]
    lnk_path = _windows_start_menu_shortcut_path()
    if lnk_path.exists():
        try:
            lnk_path.unlink()
            removed.append(str(lnk_path))
        except OSError:
            pass
    if _reg_delete_tree(r"Software\HakuView"):
        removed.append(r"Software\HakuView")
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _WIN_REGISTERED_APPS_KEY, 0, winreg.KEY_SET_VALUE) as k:
            winreg.DeleteValue(k, "HakuView")
            removed.append("RegisteredApplications\\HakuView")
    except OSError:
        pass
    for progid, (_type_name, _perceived, _thumbnailer, exts) in _WIN_PROGIDS.items():
        if _reg_delete_tree(rf"Software\Classes\{progid}"):
            removed.append(progid)
        for ext in exts:
            try:
                with winreg.OpenKey(
                    winreg.HKEY_CURRENT_USER, rf"Software\Classes\{ext}\OpenWithProgids", 0, winreg.KEY_SET_VALUE
                ) as k:
                    winreg.DeleteValue(k, progid)
            except OSError:
                pass
    for exe_name in _WIN_APP_EXES:
        if _reg_delete_tree(rf"Software\Classes\Applications\{exe_name}"):
            removed.append(exe_name)
    _refresh_windows_shell()
    if not removed:
        return "No HakuView Explorer integration found."
    return "Removed HakuView from Explorer (context menu, 'Open with' entries and file types)."


def _read_disk_version() -> str:
    """Read the currently installed HakuView version from disk (bypassing in-memory module cache)."""
    try:
        from importlib import metadata

        return metadata.version("hakuview")
    except Exception:
        return ""


def _uv_output_shows_updated(output: str) -> bool:
    """True if uv output confirms hakuview was updated/installed (even if Windows locked an .exe stub)."""
    low = (output or "").lower()
    if "nothing to upgrade" in low:
        return True
    if ("updated hakuview" in low or "installed " in low and "hakuview" in low) and any(
        hint in low for hint in ("os error 5", "os error 32", "access is denied", "being used by another process")
    ):
        return True
    return False


def _has_desktop_integration() -> bool:
    """True if desktop integration was previously installed on this machine."""
    if sys.platform.startswith("win"):
        ico_path = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / "HakuView" / "hakuview.ico"
        if ico_path.exists():
            return True
        try:
            import winreg  # type: ignore[import-not-found]

            for key_path in (r"Software\Classes\HakuView.Image", r"Software\Classes\*\shell\HakuView"):
                try:
                    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_READ):
                        return True
                except OSError:
                    continue
        except Exception:
            pass
        return False
    if sys.platform == "darwin":
        return (Path.home() / "Applications" / "HakuView.app").exists()
    return (Path.home() / ".local" / "share" / "applications" / "hakuview.desktop").exists()


def _refresh_desktop_integration_after_update() -> None:
    """Re-run `hakuview --install-desktop` in a fresh process so the newly upgraded code refreshes OS integration."""
    from .proc import no_window

    if not _has_desktop_integration():
        return
    which_hv = shutil.which("hakuview")
    cmd = [which_hv, "--install-desktop"] if which_hv else [sys.executable, "-m", "hakuview.cli", "--install-desktop"]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=20, **no_window())
        out = (res.stdout or "").strip()
        if out:
            print(out)
    except Exception:
        pass


def run_self_update() -> int:
    """Update HakuView using uv tool, pipx, or pip."""
    from .proc import no_window
    from .updater import is_newer

    pkg_root = Path(__file__).resolve().parents[2]
    is_local_checkout = (pkg_root / "pyproject.toml").exists()
    before_ver = _read_disk_version()

    if is_local_checkout and (pkg_root / ".git").exists() and shutil.which("git"):
        # Check if an upstream tracking branch is configured before attempting git pull
        has_upstream = (
            subprocess.run(
                ["git", "-C", str(pkg_root), "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"],
                capture_output=True,
                check=False,
                **no_window(),
            ).returncode
            == 0
        )

        if has_upstream:
            print(f"Pulling latest git changes at {pkg_root}...")
            res = subprocess.run(["git", "-C", str(pkg_root), "pull", "--ff-only"], check=False, **no_window())
            if res.returncode != 0:
                print("Warning: git pull failed; proceeding with package upgrade...")
        else:
            print(f"Local checkout at {pkg_root} has no upstream tracking branch; skipping git pull.")

    if shutil.which("uv"):
        print("Upgrading hakuview via `uv tool`...")
        cmd = (
            ["uv", "tool", "install", "--python", "3.13", "--editable", "--force", str(pkg_root)]
            if is_local_checkout
            else ["uv", "tool", "upgrade", "hakuview"]
        )
        res = subprocess.run(cmd, capture_output=True, text=True, check=False, **no_window())
        combined = "\n".join(part for part in (res.stdout, res.stderr) if part).strip()
        if combined:
            print(combined)
        if res.returncode == 0:
            _refresh_desktop_integration_after_update()
            return 0
        after_ver = _read_disk_version()
        if (after_ver and before_ver and is_newer(after_ver, before_ver)) or _uv_output_shows_updated(combined):
            print("HakuView updated successfully.")
            _refresh_desktop_integration_after_update()
            return 0

    if shutil.which("pipx"):
        print("Upgrading hakuview via `pipx`...")
        res = subprocess.run(["pipx", "upgrade", "hakuview"], check=False, **no_window())
        if res.returncode == 0:
            _refresh_desktop_integration_after_update()
            return 0

    target = str(pkg_root) if is_local_checkout else "git+https://github.com/hakanu/hakuview.git"
    print("Upgrading hakuview via `pip`...")
    res = subprocess.run(
        [sys.executable, "-m", "pip", "install", "--upgrade", target],
        capture_output=True,
        text=True,
        check=False,
        **no_window(),
    )
    combined = "\n".join(part for part in (res.stdout, res.stderr) if part).strip()
    if combined:
        print(combined)
    if res.returncode == 0:
        _refresh_desktop_integration_after_update()
        return 0
    after_ver = _read_disk_version()
    if after_ver and before_ver and is_newer(after_ver, before_ver):
        print("HakuView updated successfully.")
        _refresh_desktop_integration_after_update()
        return 0
    return res.returncode
