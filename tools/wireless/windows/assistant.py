"""Windows VR LinkDesk。设备操作和缩略图读取分别串行执行。"""
from functools import lru_cache
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PureWindowsPath
from math import cos, radians, sin, sqrt
import os
import json
import subprocess
import sys
import ctypes
from shutil import which, copyfileobj
from urllib.request import Request, build_opener
from tempfile import TemporaryDirectory
from time import monotonic
from re import findall, fullmatch
from time import localtime, strftime, time
from uuid import uuid4

from base64 import b64decode
from io import BytesIO
from collections import deque, OrderedDict

import wx
import wx.adv
from wx.lib.buttons import GenButton
from wx.lib.wordwrap import wordwrap
import wireless
import direct_session
import device_flow
import desk
import updater
import task_events as events
from threading import Event, Thread


DEVICE_PAGE = 0
APPS_PAGE = 1
FILES_PAGE = 2
SPACE_PAGE = 3
OTHER_PAGE = 4
HISTORY_PAGE = 5
SETTINGS_PAGE = 6
INSTALL_TAB = 0
UNINSTALL_TAB = 1
CLEANUP_TAB = 0
DEEP_TAB = 1
PAGE_TITLE_SIZE = 31
CONTROL_TEXT_SIZE = 13
ACTION_ICON_SIZE = 16
ROW_ICON_SIZE = 18
CONTROL_HEIGHT = 32
ACTION_GAP = 8
CONTENT_RIGHT = 20
CLEANUP_RIGHT = CONTENT_RIGHT + 8
IMAGE_TYPES = {
    ".png": wx.BITMAP_TYPE_PNG, ".jpg": wx.BITMAP_TYPE_JPEG, ".jpeg": wx.BITMAP_TYPE_JPEG,
    ".gif": wx.BITMAP_TYPE_GIF, ".bmp": wx.BITMAP_TYPE_BMP,
}
VIDEO_TYPES = {".mp4", ".m4v", ".mov", ".avi", ".wmv", ".webm", ".mkv"}
MEDIA_TYPES = IMAGE_TYPES.keys() | VIDEO_TYPES
DEVICE_FILE_DRAG = "VR-LinkDesk-Device-File"
LINKDESK_FOLDER = "Android/media/com.picoforge.linkdesk.companion/VR LinkDesk"
FILE_SHORTCUTS = (("VR LinkDesk 文件夹", LINKDESK_FOLDER), ("相册", "DCIM"),
                  ("截图", "DCIM/Screenshots"), ("录屏", "DCIM/ScreenRecording"),
                  ("下载", "Download"), ("文档", "Documents"), ("图片", "Pictures"),
                  ("视频", "Movies"), ("音乐", "Music"))
OVERPORT_RELEASE = "https://github.com/ovrport/app/releases/latest"
LOGIN_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
LOGIN_RUN_NAME = "PicoForge.VRLinkDesk"


def login_start_command():
    launcher = Path(__file__).resolve().parent.parent / "VR LinkDesk.exe"
    return f'"{launcher}" --login-start'


def login_start_enabled():
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, LOGIN_RUN_KEY) as key:
            value, kind = winreg.QueryValueEx(key, LOGIN_RUN_NAME)
            return kind == winreg.REG_SZ and value == login_start_command()
    except FileNotFoundError:
        return False


def set_login_start(enabled):
    import winreg

    if enabled:
        if not (Path(__file__).resolve().parent.parent / "VR LinkDesk.exe").is_file():
            raise FileNotFoundError("VR LinkDesk.exe")
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, LOGIN_RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.SetValueEx(key, LOGIN_RUN_NAME, 0, winreg.REG_SZ, login_start_command())
    else:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, LOGIN_RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, LOGIN_RUN_NAME)
        except FileNotFoundError:
            pass


def installed_overport_version():
    import winreg

    uninstall_key = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (winreg.KEY_WOW64_64KEY, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(root, uninstall_key, 0, winreg.KEY_READ | view) as programs:
                    for index in range(winreg.QueryInfoKey(programs)[0]):
                        try:
                            with winreg.OpenKey(programs, winreg.EnumKey(programs, index)) as program:
                                if winreg.QueryValueEx(program, "DisplayName")[0].casefold() == "overport":
                                    version = winreg.QueryValueEx(program, "DisplayVersion")[0]
                                    if updater.VERSION.fullmatch(version):
                                        return version
                        except (OSError, TypeError, AttributeError):
                            continue
            except OSError:
                continue

    locations = [Path(path) / "overport" / "overport.exe"
                 for key in ("ProgramFiles", "ProgramFiles(x86)") if (path := os.environ.get(key))]
    if local := os.environ.get("LOCALAPPDATA"):
        locations.append(Path(local) / "Programs" / "overport" / "overport.exe")
    if executable := which("overport.exe"):
        locations.append(Path(executable))
    for executable in locations:
        resources = ctypes.windll.version
        filename = ctypes.c_wchar_p(str(executable))
        size = resources.GetFileVersionInfoSizeW(filename, None)
        if not size:
            continue
        data = ctypes.create_string_buffer(size)
        if not resources.GetFileVersionInfoW(filename, 0, size, data):
            continue
        value, length = ctypes.c_void_p(), ctypes.c_uint()
        if resources.VerQueryValueW(data, ctypes.c_wchar_p("\\"), ctypes.byref(value), ctypes.byref(length)) and length.value >= 52:
            fixed = ctypes.cast(value, ctypes.POINTER(ctypes.c_uint32))
            if fixed[0] == 0xFEEF04BD:
                major_minor, patch_build = fixed[4], fixed[5]
                if major_minor or patch_build:
                    return f"{major_minor >> 16}.{major_minor & 0xFFFF}.{patch_build >> 16}"
    return ""


def select_overport_update(release, current):
    tag = release.get("tag_name") if isinstance(release, dict) else None
    latest = updater.VERSION.fullmatch(tag.removeprefix("v")) if isinstance(tag, str) else None
    if not latest or release.get("draft") is not False or release.get("prerelease") is not False:
        raise updater.UpdateError("无法核实 overport 正式版本。")
    if current and tuple(map(int, latest.groups())) <= tuple(map(int, current.split("."))):
        return None
    name = "desktop-windows.zip"
    url = f"https://github.com/ovrport/app/releases/download/{tag}/{name}"
    assets = release.get("assets")
    matches = [a for a in assets if isinstance(a, dict) and a.get("name") == name] if isinstance(assets, list) else []
    if len(matches) != 1:
        raise updater.UpdateError("新版缺少 Windows 压缩包，请前往 overport 官方发布页。")
    asset = matches[0]
    size, digest = asset.get("size"), asset.get("digest")
    if (asset.get("state") != "uploaded" or asset.get("browser_download_url") != url
            or type(size) is not int or not 0 < size <= updater.MAX_INSTALLER
            or not isinstance(digest, str) or not fullmatch(r"sha256:[0-9a-fA-F]{64}", digest)):
        raise updater.UpdateError("无法核实 Windows 压缩包，请前往 overport 官方发布页。")
    return updater.Update(latest.group(), name, url, size, digest[7:].lower())


def check_overport_update():
    current = installed_overport_version()
    request = Request("https://api.github.com/repos/ovrport/app/releases/latest",
                      headers={"Accept": "application/vnd.github+json", "User-Agent": "VR LinkDesk"})
    with build_opener(updater.TrustedRedirect(())).open(request, timeout=updater.SOCKET_TIMEOUT) as response:
        release = json.loads(b"".join(updater.response_chunks(response, updater.MAX_METADATA, 15)))
    return current, select_overport_update(release, current)


def connection_label(s):
    if not s or not s.get("token"):
        return "未连接"
    if s.get("usb"):
        return "USB 已连接"
    if s.get("online"):
        return "Wi-Fi 已连接"
    return "未连接"


def headset_wireless_hint(state, direct):
    return device_flow.headset_wireless_hint(state, direct)


def headset_wireless_status(s, direct=None):
    return device_flow.step(device_flow.describe(s, direct), "wireless")["label"]


def wifi_action(s, paired=None):
    direct = {"paired": bool(paired), "usbPairingVerified": bool(paired)} if paired is not None else {}
    action = device_flow.step(device_flow.describe(s, direct), "connect")["action"]
    return action or None


def wifi_connection_status(s, paired=None):
    direct = {"paired": bool(paired), "usbPairingVerified": bool(paired)} if paired is not None else {}
    return device_flow.step(device_flow.describe(s, direct), "connect")["label"]


def wifi_connection_hint(s, paired=None):
    direct = {"paired": bool(paired), "usbPairingVerified": bool(paired)} if paired is not None else {}
    return device_flow.step(device_flow.describe(s, direct), "connect")["desktop"]


def headset_wireless_guidance(s):
    return device_flow.step(device_flow.describe(s), "wireless")["headset"]


def usb_connection_hint(s):
    step = device_flow.step(device_flow.describe(s), "usb")
    return step["detail"] or step["desktop"]


def auto_reconnect_hint(s, paired=None, prepared=None):
    state = dict(s or {})
    if paired is not None:
        state["pairingVerified"] = bool(paired)
    if prepared is not None:
        state["wirelessPrepared"] = bool(prepared)
    direct = {"paired": paired is True, "usbPairingVerified": paired is True}
    return device_flow.step(device_flow.describe(state, direct), "auto")["desktop"]


CHECK_PATH = "M16.242641 16.242641A6 6 0 1 1 16.242641 7.757359L17.36 8.88 M13.68 8.88H17.36V5.2"


def update_arrow_segments(phase):
    # Clip line centres inside the circle with room for the rounded stroke.
    segments = []
    radius = 8.1
    for offset in (-phase * 0.8, 24 - phase * 0.8):
        # The 16 pt arrow.up artwork occupies half the 32 pt circular frame.
        for (x1, y1), (x2, y2) in (((12, 7.5), (12, 16.5)), ((8.5, 11), (12, 7.5)), ((12, 7.5), (15.5, 11))):
            y1 += offset
            y2 += offset
            dx, dy = x2 - x1, y2 - y1
            a = dx * dx + dy * dy
            b = 2 * ((x1 - 12) * dx + (y1 - 12) * dy)
            c = (x1 - 12) ** 2 + (y1 - 12) ** 2 - radius ** 2
            discriminant = b * b - 4 * a * c
            if discriminant < 0:
                continue
            lo = max(0, (-b - sqrt(discriminant)) / (2 * a))
            hi = min(1, (-b + sqrt(discriminant)) / (2 * a))
            if lo <= hi:
                segments.append((x1 + lo * dx, y1 + lo * dy, x1 + hi * dx, y1 + hi * dy))
    return segments


@lru_cache(maxsize=144)
def update_progress_bitmap(size, start, sweep, phase):
    def point(angle):
        return f"{12 + 10.875 * sin(radians(angle)):.2f} {12 - 10.875 * cos(radians(angle)):.2f}"

    if sweep == 360:
        progress = '<circle cx="12" cy="12" r="10.875" stroke-width="1.875"/>'
    elif sweep:
        progress = (f'<path d="M{point(start)} A10.875 10.875 0 {int(sweep > 180)} 1 {point(start + sweep)}" '
                    'stroke-width="1.875"/>')
    else:
        progress = ""
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24">'
           f'<g fill="none" stroke="#007AFF" stroke-linecap="round" stroke-linejoin="round">{progress}'
           + "".join(f'<path d="M{x1:.3f} {y1:.3f} L{x2:.3f} {y2:.3f}" stroke-width="0.825"/>'
                     for x1, y1, x2, y2 in (() if phase is None else update_arrow_segments(phase))) + '</g></svg>')
    pixels = wx.Size(size, size)
    return wx.BitmapBundle.FromSVG(svg.encode("utf-8"), pixels).GetBitmap(pixels)


def icon_bitmap(size, path, circle=None, angle=0, stroke=None, weight=1.65):
    background = f'<circle cx="12" cy="12" r="12" fill="{circle}"/>' if circle else ""
    stroke = stroke or ("#FFFFFF" if circle else "#28558A")
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24">'
           f'{background}<path transform="rotate({angle} 12 12)" d="{path}" fill="none" '
           f'stroke="{stroke}" stroke-width="{weight}" stroke-linecap="round" stroke-linejoin="round"/></svg>')
    pixels = wx.Size(size, size)
    return wx.BitmapBundle.FromSVG(svg.encode("utf-8"), pixels).GetBitmap(pixels)


def load_glyphs():
    from xml.etree import ElementTree
    folder = Path(__file__).with_name("images")
    if not folder.is_dir():
        folder = Path(__file__).parent.parent / "images"
    paths = json.loads((folder / "glyphs.json").read_text(encoding="utf-8"))
    for name, source in (("power", "awake"), ("link", "pair"), ("wifi", "wifi")):
        paths[name] = ElementTree.parse(folder / f"connection-{source}.svg").getroot()[0].attrib["d"]
    return paths


GLYPHS = load_glyphs()


def artwork_bitmap(filename, size):
    folder = Path(__file__).with_name("images")
    if not folder.is_dir():
        folder = Path(__file__).parent.parent / "images"
    pixels = wx.Size(size, size)
    return wx.BitmapBundle.FromSVG((folder / filename).read_bytes(), pixels).GetBitmap(pixels)


def connection_icons(size):
    return {key: artwork_bitmap(f"connection-{key}.svg", size)
            for key in (*CONNECTION_KEYS, "awake")}


CONNECTION_KEYS = ("usb", "pair", "wifi", "assistant")


def request(mode, auto_token=None):
    message = ""
    failed = False
    if mode != "status":
        try:
            message = wireless.run_logged(mode, auto_token)
        except RuntimeError as exc:
            message, failed = device_flow.friendly_error(exc), True
        except Exception:
            message, failed = "操作失败，请检查设备和调试工具。", True
    try:
        return wireless.run("status"), message, failed
    except RuntimeError as exc:
        error = device_flow.friendly_error(exc)
        return None, message if failed or mode == "repair-companion" and message else error, True
    except Exception:
        return None, message if failed or mode == "repair-companion" and message else "未能读取状态，请检查调试工具。", True


class Drop(wx.FileDropTarget):
    def __init__(self, frame):
        super().__init__()
        self.frame = frame

    def OnDropFiles(self, x, y, filenames):
        return self.frame.enqueue(filenames)


class HeadsetFileDrop(wx.DropTarget):
    def __init__(self, frame, view=None):
        super().__init__()
        self.frame = frame
        self.view = view
        self.highlight = wx.NOT_FOUND
        self.data = wx.DataObjectComposite()
        self.local_files = wx.FileDataObject()
        self.data.Add(self.local_files)
        self.data.Add(wx.CustomDataObject(wx.DataFormat(DEVICE_FILE_DRAG)))
        self.SetDataObject(self.data)

    def folder_at(self, x, y):
        if self.view is not None and self.view is self.frame.file_list:
            index, _ = self.view.HitTest((x, y))
            if 0 <= index < len(self.frame.file_items) and self.frame.file_items[index]["dir"]:
                return index
        return wx.NOT_FOUND

    def drop_folder(self, x, y):
        ready = self.frame.file_actions_ready()
        index = self.folder_at(x, y) if ready else wx.NOT_FOUND
        drag = self.frame.file_drag
        if drag and (index == wx.NOT_FOUND or drag[0] != self.frame.file_context()
                     or drag[1] == self.frame.child_file_path(self.frame.file_items[index]["name"])):
            return wx.NOT_FOUND
        return index

    def OnDragOver(self, x, y, default):
        index = self.drop_folder(x, y) if self.frame.file_drag else wx.NOT_FOUND
        if index != self.highlight:
            self.OnLeave()
            if index != wx.NOT_FOUND:
                self.view.SetItemBackgroundColour(index, "#E1EAFF")
                self.highlight = index
        if self.frame.file_drag:
            return wx.DragMove if index != wx.NOT_FOUND else wx.DragNone
        return wx.DragCopy if self.frame.file_actions_ready() else wx.DragNone

    def OnEnter(self, x, y, default):
        return self.OnDragOver(x, y, default)

    def OnLeave(self):
        if 0 <= self.highlight < len(self.frame.file_items):
            self.view.SetItemBackgroundColour(self.highlight, self.view.GetBackgroundColour())
        self.highlight = wx.NOT_FOUND

    def OnDrop(self, x, y):
        return self.frame.file_actions_ready() and (not self.frame.file_drag or self.drop_folder(x, y) != wx.NOT_FOUND)

    def OnData(self, x, y, default):
        self.OnLeave()
        if not self.frame.file_actions_ready() or not self.GetData():
            return wx.DragNone
        source_format = self.data.GetReceivedFormat()
        if source_format.GetType() == wx.DF_FILENAME:
            context = self.frame.file_context()
            if self.frame.upload_files(context, context[1], self.local_files.GetFilenames()):
                return wx.DragCopy
        elif source_format.GetId() == DEVICE_FILE_DRAG and self.frame.file_drag:
            folder = self.drop_folder(x, y)
            if folder == wx.NOT_FOUND:
                return wx.DragNone
            destination = self.frame.child_file_path(self.frame.file_items[folder]["name"])
            context, source = self.frame.file_drag
            if self.frame.move_file(context, source, destination):
                return wx.DragMove
        return wx.DragNone


def space_size(size):
    for scale, unit, precision in ((10**9, "GB", 2), (10**6, "MB", 1), (1000, "KB", 0)):
        if size >= scale:
            number = f"{size / scale:.{precision}f}"
            return (number.rstrip("0").rstrip(".") if precision else number) + " " + unit
    return f"{size} B"


def app_storage_size(item):
    usage = item.get("usageSize")
    if type(usage) is int and usage >= 0:
        return usage, True
    return item.get("size", -1), False


def app_cache_size(item):
    size = item.get("cacheSize")
    return size if type(size) is int and size >= 0 else -1


def app_cache_blocked(item):
    if item.get("cacheBlocked"):
        return item["cacheBlocked"]
    size = app_cache_size(item)
    if size < 0:
        return "无法读取缓存容量"
    return "暂无可清理的缓存" if size == 0 else ""


def cache_comparison(before, after):
    if after is None:
        return ""
    if after < 0:
        return "本次无法复测缓存"
    delta = after - before
    if delta == 0:
        return "复测无变化"
    direction = "增加" if delta > 0 else "减少"
    return f"复测{direction} {space_size(abs(delta))}"


NAV_PATHS = tuple(GLYPHS[key] for key in (
    "vision.pro", "square.grid.2x2", "folder", "trash", "wrench.and.screwdriver", "clock", "gearshape",
))


@lru_cache(maxsize=1)
def desk_face():
    faces = set(wx.FontEnumerator.GetFacenames())
    if "PingFang SC" in faces:
        return "PingFang SC Medium"
    candidates = ("Microsoft YaHei UI", "Microsoft YaHei", "Noto Sans CJK SC", "Heiti SC")
    return next((name for name in candidates if name in faces),
                wx.SystemSettings.GetFont(wx.SYS_DEFAULT_GUI_FONT).GetFaceName())


def desk_font(pixels, bold=False):
    info = wx.FontInfo(pixels * 72 / 96).FaceName(desk_face()).AntiAliased()
    if bold:
        info.Bold()
    elif pixels <= 16 and desk_face() != "PingFang SC Medium":
        info.Weight(wx.FONTWEIGHT_MEDIUM)
    return wx.Font(info)


def draw_text(dc, text, x, y):
    # Use the same DPI-aware font and DC for measurement and painting.
    if text:
        dc.SetBackgroundMode(wx.TRANSPARENT)
        dc.DrawText(text, x, y)


class DeskLabel(wx.StaticText):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.Bind(wx.EVT_PAINT, self.paint_label)

    def SetBackgroundColour(self, colour):
        self.explicit_background = True
        return super().SetBackgroundColour(colour)

    def paint_label(self, event):
        text = self.GetLabelText()
        dc = wx.PaintDC(self)
        background = self if getattr(self, "explicit_background", False) else self.GetParent()
        colour = background.GetBackgroundColour()
        if getattr(self, "action_hovered", False) and self.action_enabled():
            colour = wx.Colour("#EFF5FF")
        dc.SetBackground(wx.Brush(colour))
        dc.Clear()
        dc.SetFont(self.GetFont())
        dc.SetTextForeground(self.GetForegroundColour() if self.IsEnabled() else
                             wx.SystemSettings.GetColour(wx.SYS_COLOUR_GRAYTEXT))
        width, height = self.GetClientSize()
        style = self.GetWindowStyleFlag()
        lines = text.split("\n")
        y = max(0, (height - dc.GetCharHeight()*len(lines))//2)
        for line in lines:
            self.draw_line(dc, line, style, width, y)
            y += dc.GetCharHeight()

    def draw_line(self, dc, text, style, width, y):
        for flag, mode in ((wx.ST_ELLIPSIZE_END, wx.ELLIPSIZE_END),
                           (wx.ST_ELLIPSIZE_START, wx.ELLIPSIZE_START),
                           (wx.ST_ELLIPSIZE_MIDDLE, wx.ELLIPSIZE_MIDDLE)):
            if style & flag:
                text = wx.Control.Ellipsize(text, dc, mode, max(1, width))
                break
        w = dc.GetTextExtent(text)[0]
        x = width-w if style & wx.ALIGN_RIGHT else (width-w)//2 if style & wx.ALIGN_CENTER_HORIZONTAL else 0
        draw_text(dc, text, max(0, x), y)


def install_art(size):
    # Render in logical units, then downsample the rotated glyphs and paper edges together.
    w, h = size
    bitmap = wx.Bitmap(w * 4, h * 4, 24)
    dc = wx.MemoryDC(bitmap)
    dc.SetBackground(wx.Brush("#F2F4FF"))
    dc.Clear()
    gc = wx.GraphicsContext.Create(dc)
    gc.Scale(w * 4 / 156, h * 4 / 144)
    gc.SetPen(wx.TRANSPARENT_PEN)
    gc.SetBrush(wx.Brush("#27C6EF"))
    gc.DrawRoundedRectangle(10, 39, 136, 98, 13)
    font = wx.Font(wx.FontInfo(12).FaceName("Arial").Bold().AntiAliased())
    font.SetPixelSize(wx.Size(0, 18))
    for text, x, angle in (("APK", 53, -0.226893), ("ZIP", 102, 0.261799)):
        gc.PushState()
        gc.Translate(x, 53)
        gc.Rotate(angle)
        gc.SetBrush(wx.Brush(wx.Colour(34, 88, 218, 28)))
        gc.DrawRoundedRectangle(-32, -37, 64, 77, 8)
        gc.SetBrush(gc.CreateLinearGradientBrush(0, -37, 0, 37, wx.WHITE, wx.Colour("#E8EAF2")))
        gc.DrawRoundedRectangle(-30.5, -37, 61, 74, 7)
        gc.SetFont(font, wx.Colour("#0557FF"))
        tw, th = gc.GetTextExtent(text)[:2]
        gc.DrawText(text, -tw/2, -th/2)
        gc.PopState()
    gc.SetBrush(gc.CreateLinearGradientBrush(10, 71, 145, 136, wx.Colour(0, 187, 232, 214), wx.Colour("#0787FF")))
    gc.DrawRoundedRectangle(10.5, 71, 135, 65, 13)
    gc.SetPen(wx.Pen("#075BFF", 4))
    gc.StrokeLine(78, 96, 78, 120)
    gc.StrokeLines([(68, 110), (78, 120), (88, 110)])
    del gc
    dc.SelectObject(wx.NullBitmap)
    return wx.Bitmap(bitmap.ConvertToImage().Scale(w, h, wx.IMAGE_QUALITY_HIGH))


def divider(parent, vertical=False, height=-1):
    thickness = parent.FromDIP(1)
    line = wx.Panel(parent, size=(thickness, height) if vertical else (-1, thickness))
    line.SetBackgroundColour("#E6E6E6")
    return line


def brand_bitmap(size):
    image = wx.Image(str(Path(__file__).with_name("LinkDesk.png")), wx.BITMAP_TYPE_PNG)
    return wx.Bitmap(image.Scale(size, size, wx.IMAGE_QUALITY_HIGH))


def headset_mark(size, fill, stroke):
    svg = f'<svg xmlns="http://www.w3.org/2000/svg" width="60" height="60" viewBox="0 0 60 60"><path d="M1 30C1 17 12 15 30 15S59 17 59 30C59 44 48 50 38 43Q30 37 22 43C12 50 1 44 1 30Z" fill="{fill}" stroke="{stroke}" stroke-width="2.4"/></svg>'
    return wx.BitmapBundle.FromSVG(svg.encode(), wx.Size(size,size)).GetBitmap(wx.Size(size,size))


def colour_key(colour):
    return colour.GetAsString(wx.C2S_HTML_SYNTAX)


@lru_cache(maxsize=64)
def rounded_bitmap(w, h, base, layers):
    # Supersample geometry only. Text and icons stay at native display resolution.
    scale = 4
    bitmap = wx.Bitmap(w * scale, h * scale, 24)
    dc = wx.MemoryDC(bitmap)
    dc.SetBackground(wx.Brush(base))
    dc.Clear()
    gc = wx.GraphicsContext.Create(dc)
    gc.Scale(scale, scale)
    gc.SetPen(wx.TRANSPARENT_PEN)
    for x, y, width, height, radius, fill in layers:
        if width > 0 and height > 0:
            gc.SetBrush(wx.Brush(fill))
            gc.DrawRoundedRectangle(x, y, width, height, min(radius, width/2, height/2))
    del gc
    dc.SelectObject(wx.NullBitmap)
    return wx.Bitmap(bitmap.ConvertToImage().Scale(w, h, wx.IMAGE_QUALITY_BOX_AVERAGE))


@lru_cache(maxsize=8)
def app_corner_mask(side):
    layer = (0, 0, side, side, side * 10/44, "#FFFFFF")
    return rounded_bitmap(side, side, "#000000", (layer,)).ConvertToImage().GetData()[::3]


def app_icon_bitmap(image, side):
    # Keep transparent artwork and smooth the outer corners at the final DPI.
    scaled = image.Scale(side, side, wx.IMAGE_QUALITY_HIGH)
    mask = app_corner_mask(side)
    if scaled.HasAlpha():
        mask = bytes(map(min, mask, scaled.GetAlpha()))
    scaled.SetAlpha(mask)
    return wx.Bitmap(scaled)


class RoundedSurface(wx.Panel):
    def __init__(self, parent, radius=8, fill="#FFFFFF", border="#DADADC"):
        super().__init__(parent, style=wx.BORDER_NONE)
        self.radius, self.border = radius, border
        self.SetBackgroundColour(fill)
        self.SetBackgroundStyle(wx.BG_STYLE_PAINT)
        self.Bind(wx.EVT_PAINT, self.paint)

    def paint(self, event):
        dc = wx.AutoBufferedPaintDC(self)
        dc.SetBackground(wx.Brush(self.GetParent().GetBackgroundColour()))
        dc.Clear()
        w, h = self.GetClientSize()
        if min(w, h) < 2:
            return
        radius = self.FromDIP(self.radius)
        layers = []
        inset = self.FromDIP(1) if self.border else 0
        if self.border:
            layers.append((0, 0, w, h, radius, self.border))
        layers.append((inset, inset, w-2*inset, h-2*inset, max(0, radius-inset),
                       colour_key(self.GetBackgroundColour())))
        if w*h <= 100000:
            dc.DrawBitmap(rounded_bitmap(w, h, colour_key(self.GetParent().GetBackgroundColour()),
                                         tuple(layers)), 0, 0)
        else:
            gc = wx.GraphicsContext.Create(dc)
            gc.SetPen(wx.TRANSPARENT_PEN)
            for x, y, width, height, r, fill in layers:
                gc.SetBrush(wx.Brush(fill))
                gc.DrawRoundedRectangle(x, y, width, height, r)


class SegmentGroup(RoundedSurface):
    def __init__(self, parent, *, radius=15):
        super().__init__(parent, radius, "#EFEFF0", None)
        self.SetSizer(wx.BoxSizer(wx.HORIZONTAL))


class StorageMeter(RoundedSurface):
    def __init__(self, parent):
        self.percent = 0
        super().__init__(parent, 4, "#EDEDED", None)
        self.SetMinSize(self.FromDIP((194, 8)))

    def SetValue(self, percent):
        self.percent = percent
        self.SetName(f"已用存储空间 {percent}%")
        self.Refresh()

    def paint(self, event):
        dc = wx.AutoBufferedPaintDC(self)
        w, h = self.GetClientSize()
        if w <= 2 or h <= 2:
            return
        # Leave a physical pixel for antialiasing on all four edges.
        width, height = w - 2, h - 2
        radius = height / 2
        layers = [(1, 1, width, height, radius, "#EDEDED")]
        filled = width * max(0, min(100, self.percent)) / 100
        if filled > 0:
            size = min(filled, height)
            layers.append((1, 1 + (height - size) / 2, filled, size, size / 2,
                           getattr(self, "bar_color", "#AAAAAC")))
        base = colour_key(self.GetParent().GetBackgroundColour())
        dc.DrawBitmap(rounded_bitmap(w, h, base, tuple(layers)), 0, 0)


class QueueCountBadge(RoundedSurface):
    def __init__(self, parent):
        self.text = "0"
        super().__init__(parent, 5, "#EFEFF0", None)
        self.SetFont(desk_font(14, True))
        self.SetForegroundColour("#55555A")
        self.SetLabel(self.text)

    def SetLabel(self, text):
        self.text = str(text)
        self.SetName(f"安装队列 {self.text} 项")
        extent = self.GetTextExtent(self.text)
        width = max(self.FromDIP(26), extent.width + self.FromDIP(16))
        size = (width, self.FromDIP(25))
        self.SetMinSize(size)
        self.SetSize(size)
        self.Refresh()

    def paint(self, event):
        dc = wx.AutoBufferedPaintDC(self)
        w, h = self.GetClientSize()
        dc.DrawBitmap(rounded_bitmap(w, h, colour_key(self.GetParent().GetBackgroundColour()), (
            (0, 0, w, h, self.FromDIP(5), colour_key(self.GetBackgroundColour())),
        )), 0, 0)
        dc.SetFont(self.GetFont())
        dc.SetTextForeground(self.GetForegroundColour())
        tw, th = dc.GetTextExtent(self.text)
        draw_text(dc, self.text, (w-tw)//2, (h-th)//2)


class DeviceStepBadge(RoundedSurface):
    def __init__(self, parent, step):
        super().__init__(parent, 11, "#EFEFF0", None)
        self.number = str(step["number"])
        self.SetName(f'第 {self.number} 步 · {step["title"]}')
        self.SetFont(desk_font(11, True))
        self.SetMinSize(self.FromDIP((22, 22)))
        self.active = None
        self.set_active(step["active"])

    def set_active(self, active):
        if self.active == active:
            return
        self.active = active
        self.SetBackgroundColour("#0757FF" if active else "#EFEFF0")
        self.SetForegroundColour("#FFFFFF" if active else "#757579")
        self.Refresh()

    def paint(self, event):
        dc = wx.AutoBufferedPaintDC(self)
        w, h = self.GetClientSize()
        size = min(w, h)
        dc.DrawBitmap(rounded_bitmap(w, h, colour_key(self.GetParent().GetBackgroundColour()), (
            ((w-size)//2, (h-size)//2, size, size, size//2, colour_key(self.GetBackgroundColour())),
        )), 0, 0)
        dc.SetFont(self.GetFont())
        dc.SetTextForeground(self.GetForegroundColour())
        tw, th = dc.GetTextExtent(self.number)
        draw_text(dc, self.number, (w-tw)//2, (h-th)//2)


class QueueProgress(RoundedSurface):
    def __init__(self, parent):
        self.percent = 0
        super().__init__(parent, 4, "#E9E9EC", None)
        self.SetMinSize(self.FromDIP((-1, 8)))

    def SetValue(self, percent):
        self.percent = max(0, min(100, int(percent)))
        self.SetName(f"安装进度 {self.percent}%")
        self.Refresh()

    def paint(self, event):
        dc = wx.AutoBufferedPaintDC(self)
        w, h = self.GetClientSize()
        if w <= 2 or h <= 2:
            return
        radius = h / 2
        layers = [(0, 0, w, h, radius, "#E9E9EC")]
        filled = w * self.percent / 100
        if filled > 0:
            layers.append((0, 0, filled, h, min(radius, filled / 2), "#2F73F5"))
        dc.DrawBitmap(rounded_bitmap(w, h, colour_key(self.GetParent().GetBackgroundColour()), tuple(layers)), 0, 0)


class QueueFileIcon(wx.Panel):
    def __init__(self, parent, kind):
        super().__init__(parent, style=wx.BORDER_NONE)
        self.kind = kind
        self.SetBackgroundStyle(wx.BG_STYLE_PAINT)
        self.Bind(wx.EVT_PAINT, self.paint)
        self.active = None
        self.set_active(False)

    def set_active(self, active):
        if self.active == active:
            return
        self.active = active
        side = 102 if active else 80
        size = self.FromDIP((side, side))
        self.SetMinSize(size)
        self.SetSize(size)
        self.Refresh()

    def paint(self, event):
        dc = wx.AutoBufferedPaintDC(self)
        w, h = self.GetClientSize()
        if min(w, h) < 4:
            return
        side = min(w, h)
        inset = max(2, round(side * 0.06))
        radius = side * 0.20
        base = colour_key(self.GetParent().GetBackgroundColour())
        dc.DrawBitmap(rounded_bitmap(w, h, base, (
            (inset, inset, w-2*inset, h-2*inset, radius, "#D4E2FF"),
            (inset+self.FromDIP(1), inset+self.FromDIP(1),
             w-2*inset-2*self.FromDIP(1), h-2*inset-2*self.FromDIP(1),
             max(0, radius-self.FromDIP(1)), "#F1F6FF"),
        )), 0, 0)
        glyph_key = "folder" if self.kind == "文件夹" else "doc"
        glyph_size = max(18, round(side * 0.38))
        glyph = icon_bitmap(glyph_size, GLYPHS[glyph_key], stroke="#2260D5", weight=1.8)
        dc.DrawBitmap(glyph, (w-glyph.GetWidth())//2, round(h*0.15), True)
        label = self.kind
        font_size = max(12, round(side / 6.4))
        dc.SetFont(desk_font(font_size, True))
        dc.SetTextForeground(wx.Colour("#1A5AC8"))
        tw, th = dc.GetTextExtent(label)
        draw_text(dc, label, (w-tw)//2, round(h*0.63))


def queue_file_size(path):
    try:
        return "应用文件夹" if path.is_dir() else space_size(path.stat().st_size)
    except OSError:
        return "大小未知"


class InstallQueueRow(wx.Panel):
    def __init__(self, parent, path, original=False):
        super().__init__(parent, style=wx.BORDER_NONE)
        self.SetBackgroundColour("#FFFFFF")
        self.path = path
        self.active = None
        dip = self.FromDIP
        kind = "文件夹" if path.is_dir() else path.suffix[1:].upper()
        self.icon = QueueFileIcon(self, kind)
        self.name = DeskLabel(self, label=("原包 · " if original else "") + path.name,
                              style=wx.ST_ELLIPSIZE_MIDDLE | wx.ST_NO_AUTORESIZE, size=dip((40, 28)))
        self.name.SetFont(desk_font(20, True))
        self.name.SetForegroundColour("#282828")
        self.name.SetToolTip(str(path))
        self.state = DeskLabel(self, label="", style=wx.ALIGN_RIGHT | wx.ST_ELLIPSIZE_END | wx.ST_NO_AUTORESIZE,
                               size=dip((280, 26)))
        self.state.SetFont(desk_font(16))
        self.state.SetForegroundColour("#0657FF")
        self.percent = DeskLabel(self, label="0%", style=wx.ALIGN_RIGHT | wx.ST_NO_AUTORESIZE,
                                 size=dip((48, 26)))
        self.percent.SetFont(desk_font(16, True))
        self.percent.SetForegroundColour("#0657FF")
        self.waiting_icon = wx.StaticBitmap(self, bitmap=icon_bitmap(dip(16), GLYPHS["clock"], stroke="#6C6C70"))
        self.waiting = DeskLabel(self, label="等待安装", style=wx.ST_NO_AUTORESIZE, size=dip((74, 26)))
        self.waiting.SetFont(desk_font(16))
        self.waiting.SetForegroundColour("#6C6C70")
        top = wx.BoxSizer(wx.HORIZONTAL)
        top.Add(self.name, 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, dip(10))
        top.Add(self.state, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, dip(8))
        top.Add(self.percent, 0, wx.ALIGN_CENTER_VERTICAL)
        top.Add(self.waiting_icon, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, dip(6))
        top.Add(self.waiting, 0, wx.ALIGN_CENTER_VERTICAL)
        self.bar = QueueProgress(self)
        self.meta = DeskLabel(self, label=queue_file_size(path),
                              style=wx.ST_ELLIPSIZE_END | wx.ST_NO_AUTORESIZE, size=dip((160, 32)))
        self.meta.SetFont(desk_font(16))
        self.meta.SetForegroundColour("#6C6C70")
        self.cancel = DeskButton(self, label="取消")
        bottom = wx.BoxSizer(wx.HORIZONTAL)
        bottom.Add(self.meta, 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, dip(12))
        bottom.Add(self.cancel, 0, wx.ALIGN_CENTER_VERTICAL)
        body_content = wx.BoxSizer(wx.VERTICAL)
        body_content.Add(top, 0, wx.EXPAND)
        body_content.Add(self.bar, 0, wx.EXPAND | wx.TOP, dip(8))
        body_content.Add(bottom, 0, wx.EXPAND | wx.TOP, dip(8))
        body = wx.BoxSizer(wx.HORIZONTAL)
        body.Add(self.icon, 0, wx.ALIGN_TOP)
        body.Add(body_content, 1, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, dip(15))
        layout = wx.BoxSizer(wx.VERTICAL)
        layout.Add(body, 0, wx.EXPAND)
        layout.AddSpacer(dip(14))
        layout.Add(divider(self), 0, wx.EXPAND)
        layout.AddSpacer(dip(14))
        self.SetSizer(layout)
        self.set_active(False)

    def set_active(self, active):
        if self.active == active:
            return
        self.active = active
        self.icon.set_active(active)
        self.bar.Show(active)
        self.state.Show(active)
        self.percent.Show(active)
        self.waiting_icon.Show(not active)
        self.waiting.Show(not active)
        if active:
            self.percent.SetLabelText("0%")
            self.bar.SetValue(0)
        self.InvalidateBestSize()
        self.Layout()
        parent = self.GetParent()
        if parent is not None and hasattr(parent, "FitInside"):
            parent.Layout()
            parent.FitInside()
        self.Refresh()

    def set_progress(self, value, message):
        if not self.active:
            self.set_active(True)
        value = max(0, min(100, int(value)))
        self.state.SetLabelText(message)
        self.state.SetToolTip(message)
        self.percent.SetLabelText(f"{value}%")
        self.bar.SetValue(value)

    def set_message(self, message):
        self.state.SetLabelText(message)
        self.state.SetToolTip(message)

    def set_cancelling(self):
        self.set_message("正在取消…")


def battery_bitmap(size, percent, charging=False):
    bolt = '<path d="M14 1L8 8H12L10 13L17 6H13Z" fill="white" stroke="#24C65C" stroke-width=".45"/>' if charging else ""
    amount = 19 * min(100, max(0, percent)) / 100
    colour = "#EF4242" if percent < 15 else "#24C65C"
    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" width="26" height="14" viewBox="0 0 26 14">
    <rect x="1" y="1" width="22" height="12" rx="3" fill="none" stroke="#98989A"/>
    <rect x="2.5" y="2.5" width="{amount}" height="9" rx="1.5" fill="{colour}"/>
    <path d="M24 5H26V9H24Z" fill="#98989A"/>{bolt}</svg>"""
    return wx.BitmapBundle.FromSVG(svg.encode(),size).GetBitmap(size)


class RoundedEdit(RoundedSurface):
    def __init__(self, parent, height, style=0):
        super().__init__(parent)
        self.SetMinSize(self.FromDIP((-1, height)))
        self.SetSizer(wx.BoxSizer(wx.VERTICAL))
        self.field = wx.TextCtrl(self, style=style | wx.BORDER_NONE)
        self.field.SetMinSize(self.FromDIP((1, height-12)))
        self.field.SetBackgroundColour("#FFFFFF")
        self.field.SetFont(desk_font(14))
        self.GetSizer().Add(self.field, 1, wx.EXPAND | wx.ALL, self.FromDIP(6))
        self.Bind(wx.EVT_LEFT_DOWN, lambda _: self.field.SetFocus())
        self.field.Bind(wx.EVT_SET_FOCUS, self.focus_changed)
        self.field.Bind(wx.EVT_KILL_FOCUS, self.focus_changed)

    def focus_changed(self, event):
        self.border = "#568FFF" if event.GetEventType() == wx.EVT_SET_FOCUS.typeId else "#DADADC"
        self.Refresh()
        event.Skip()


class UpdateBadge(RoundedSurface):
    def __init__(self, parent):
        super().__init__(parent, 4, "#DFF2E5", None)
        self.caption = DeskLabel(self, label="")
        self.caption.SetFont(desk_font(11, True))
        self.caption.SetForegroundColour("#168341")
        layout = wx.BoxSizer(wx.HORIZONTAL)
        layout.Add(self.caption, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT | wx.RIGHT, self.FromDIP(6))
        self.SetSizer(layout)
        self.Hide()

    def display(self, title):
        self.caption.SetLabelText(title)
        self.SetName(title)
        self.SetMinSize(self.Sizer.MinSize + (0, self.FromDIP(6)))
        self.Show(bool(title))
        self.Parent.Layout()
        self.Parent.Refresh()


class SettingsGroup(RoundedSurface):
    def __init__(self, parent):
        super().__init__(parent, 12, "#F7F7F8", None)


def scroll_thumb(length, minimum, position, visible, total):
    """Return the pixel origin and extent, using the owner's native scroll units."""
    if length <= 0 or visible <= 0 or total <= visible:
        return 0, 0
    size = min(length, max(minimum, round(length * visible / total)))
    limit = total - visible
    return round((length - size) * max(0, min(position, limit)) / limit), size


class OverlayScrollBar(wx.Window):
    """A sibling of the viewport so scrolling its contents never moves the thumb."""
    def __init__(self, owner, metrics, move, *, horizontal=False, native=False):
        super().__init__(owner.GetParent(), style=wx.BORDER_NONE)
        self.Hide()
        self.owner, self.metrics, self.move = owner, metrics, move
        self.horizontal = horizontal
        self.native = native
        self.drag_offset = None
        self.last = None
        self.active_until = 0
        self.paint_key = None
        self.SetBackgroundStyle(wx.BG_STYLE_PAINT)
        self.SetCanFocus(False)
        self.Bind(wx.EVT_PAINT, self.paint)
        self.Bind(wx.EVT_LEFT_DOWN, self.press)
        self.Bind(wx.EVT_LEFT_UP, self.release)
        self.Bind(wx.EVT_MOUSE_CAPTURE_LOST, self.release)
        self.Bind(wx.EVT_MOTION, self.motion)
        self.Bind(wx.EVT_MOUSEWHEEL, self.wheel)
        owner.Bind(wx.EVT_WINDOW_DESTROY, self.owner_destroyed)
        owner.Bind(wx.EVT_SIZE, self.resized)
        owner.Bind(wx.EVT_SHOW, self.resized)
        owner.Bind(wx.EVT_SCROLLWIN, self.resized)
        owner.Bind(wx.EVT_MOUSEWHEEL, self.resized)
        self.Bind(wx.EVT_ENTER_WINDOW, self.resized)
        self.Bind(wx.EVT_LEAVE_WINDOW, self.resized)
        self.timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self.sync, self.timer)
        self.timer.Start(120)

    def owner_destroyed(self, event):
        event.Skip()
        if self and event.GetEventObject() is self.owner:
            self.timer.Stop()
            if not self.GetParent().IsBeingDeleted():
                self.Destroy()

    def resized(self, event):
        event.Skip()
        if self:
            wx.CallAfter(self.sync)

    def set_interval(self, delay):
        if self.timer.GetInterval() != delay:
            self.timer.Start(delay)

    def sync(self, event=None):
        if not self or not self.owner:
            return
        if not self.owner.IsShownOnScreen():
            if self.IsShown():
                self.release()
                self.Hide()
            self.set_interval(750)
            return
        width, height = self.owner.GetClientSize()
        x, y = self.owner.GetPosition()
        thickness = self.FromDIP(10 if self.horizontal else 12)
        if self.native:
            thickness = self.owner.GetSize().width - width
            width += thickness
        elif getattr(self.owner, "separate_scroll_track", False):
            width += thickness
        length = width if self.horizontal else height
        position, visible, total = self.metrics()
        origin, size = scroll_thumb(length, self.FromDIP(28), position, visible, total)
        if (not size and not self.native) or min(width, height) <= thickness or thickness <= 0:
            if self.IsShown():
                self.release()
                self.Hide()
            self.last = None
            self.set_interval(250)
            return
        rect = ((x, y + height - thickness, width, thickness) if self.horizontal else
                (x + width - thickness, y, thickness, height))
        if tuple(self.Rect) != rect:
            self.SetSize(*rect)
        if not self.IsShown():
            self.Show()
            self.Raise()
        now = monotonic()
        if position != self.last:
            self.active_until = now + 0.8
            self.last = position
        hover = self.HasCapture() or self.GetScreenRect().Contains(wx.GetMousePosition())
        active = hover or now < self.active_until
        key = (origin, size, thickness, hover, active)
        if key != self.paint_key:
            self.paint_key = key
            self.Refresh(False)
        self.set_interval(33 if active else 180)

    def paint(self, event):
        dc = wx.AutoBufferedPaintDC(self)
        dc.SetBackground(wx.Brush(self.owner.GetBackgroundColour()))
        dc.Clear()
        if not self.paint_key:
            return
        origin, size, thickness, hover, active = self.paint_key
        if not size:
            return
        extent = min(thickness, self.FromDIP(7 if hover else 5))
        inset = (thickness - extent) / 2
        gc = wx.GraphicsContext.Create(dc)
        if gc:
            gc.SetPen(wx.TRANSPARENT_PEN)
            gc.SetBrush(wx.Brush("#88888D" if hover else "#A6A6AB" if active else "#DFDFE2"))
            rect = ((origin, inset, size, extent) if self.horizontal else (inset, origin, extent, size))
            gc.DrawRoundedRectangle(*rect, extent / 2)

    def press(self, event):
        if not self.paint_key:
            return
        start, size = self.paint_key[:2]
        point = event.GetX() if self.horizontal else event.GetY()
        self.drag_offset = point - start if start <= point < start + size else size // 2
        self.CaptureMouse()
        self.motion(event)

    def motion(self, event):
        if self.drag_offset is None:
            return
        position, visible, total = self.metrics()
        length = self.ClientSize.width if self.horizontal else self.ClientSize.height
        _, size = scroll_thumb(length, self.FromDIP(28), position, visible, total)
        if size and length > size:
            point = event.GetX() if self.horizontal else event.GetY()
            ratio = min(1, max(0, (point - self.drag_offset) / (length - size)))
            self.move(round((total - visible) * ratio))
            self.sync()

    def release(self, event=None):
        self.drag_offset = None
        if self.HasCapture():
            self.ReleaseMouse()

    def wheel(self, event):
        event.SetEventObject(self.owner)
        self.owner.GetEventHandler().ProcessEvent(event)


class DeskScroller(wx.ScrolledWindow):
    def __init__(self, parent, *, style):
        super().__init__(parent, style=style)
        self.horizontal = bool(style & wx.HSCROLL)
        self.ShowScrollbars(wx.SHOW_SB_NEVER, wx.SHOW_SB_NEVER)
        self.overlay_bar = OverlayScrollBar(self, self.scroll_metrics, self.scroll_to, horizontal=self.horizontal)
        if self.horizontal:
            self.wheel_remainder = 0
            self.Bind(wx.EVT_MOUSEWHEEL, self.horizontal_wheel)

    def scroll_metrics(self):
        axis = 0 if self.horizontal else 1
        unit = self.GetScrollPixelsPerUnit()[axis]
        visible, total = self.ClientSize[axis], self.VirtualSize[axis]
        if unit <= 0 or total <= visible:
            return 0, 0, 0
        return self.GetViewStart()[axis], max(1, visible // unit), (total + unit - 1) // unit

    def scroll_to(self, position):
        if self.horizontal:
            self.Scroll(position, -1)
        else:
            self.Scroll(-1, position)

    def horizontal_wheel(self, event):
        delta = event.GetWheelDelta()
        if delta <= 0 or self.VirtualSize.width <= self.ClientSize.width:
            event.Skip()
            return
        sign = 1 if event.GetWheelAxis() == wx.MOUSE_WHEEL_HORIZONTAL else -1
        self.wheel_remainder += sign * event.GetWheelRotation() * max(1, event.GetLinesPerAction())
        steps = int(self.wheel_remainder / delta)
        self.wheel_remainder -= steps * delta
        self.scroll_to(max(0, self.GetViewStart()[0] + steps))
        self.overlay_bar.sync()


class DeviceScroller(DeskScroller):
    """Lay out the whole device workflow even with hidden native scrollbars."""
    def __init__(self, parent, *, style):
        super().__init__(parent, style=style)
        self.Bind(wx.EVT_SIZE, self.on_resize)

    def on_resize(self, event):
        event.Skip()
        wx.CallAfter(self.Layout)

    def Layout(self):
        if not self or not self.Sizer:
            return False
        self.FitInside()
        x, y = self.CalcScrolledPosition(0, 0)
        self.Sizer.SetDimension(x, y, self.ClientSize.width,
                                max(self.ClientSize.height, self.Sizer.MinSize.height))
        return True


def scroll_contents(window, right=CONTENT_RIGHT):
    outer = wx.BoxSizer(wx.VERTICAL)
    content = wx.BoxSizer(wx.VERTICAL)
    outer.Add(content, 1, wx.EXPAND | wx.RIGHT, window.FromDIP(right))
    window.SetSizer(outer)
    return content


def action_style(label):
    names = {
        "关闭头显无线调试": "power", "VR LinkDesk 官方主页": "arrow.up.right.square", "查看 overport 项目与许可": "arrow.up.right.square", "设置": "gearshape", "复制地址": "doc.on.doc", "打开": "wifi", "断开": "wifi.slash", "解除配对": "link.badge.minus",
        "连接": "link", "配对": "link", "准备无线调试": "link", "开启自动重连": "arrow.clockwise",
        "关闭自动重连": "power", "移动": "folder.move", "复制": "doc.on.doc",
        "详情": "info.circle", "诊断": "stethoscope",
        "快捷入口": "tray", "根目录": "folder", "返回": "arrow.turn.up.left",
        "返回首页": "chevron.left", "排序": "arrow.up.arrow.down", "新建文件夹": "folder.badge.plus",
        "选择文件": "doc", "选择文件夹": "folder", "上传文件": "arrow.up.circle", "下载": "arrow.down",
        "粘贴电脑内容": "clipboard", "恢复": "arrow.uturn.backward", "关闭": "power", "重新设置": "gearshape",
        "取消": "xmark", "取消请求": "xmark", "开始扫描": "magnifyingglass", "停止录制": "stop.fill",
        "立即重试": "arrow.clockwise", "重新发送": "arrow.clockwise",
        "检查助手更新": "arrow.clockwise",
    }
    danger = label in ("清理", "手动清理", "彻底删除") or label.startswith(("关闭头显无线调试", "永久删除", "清除", "清空", "删除", "卸载", "解除配对", "一键清理"))
    key = names.get(label)
    if key is None:
        if danger or "清理" in label:
            key = "trash"
        elif "刷新" in label or "检测" in label:
            key = "arrow.clockwise"
        elif "查看" in label or "预览" in label:
            key = "eye"
        elif "文件夹" in label or "目录" in label:
            key = "folder"
        elif "下载" in label:
            key = "arrow.down.circle"
        elif "扫描" in label:
            key = "magnifyingglass"
        else:
            key = "arrow.right"
    return GLYPHS[key], danger


def bind_hand_cursor(window, active=None, enabled=None):
    window._desk_cursor_rules = (active, enabled)

    def cursor_at(control, screen_point):
        point = control.ScreenToClient(screen_point)
        if not control.GetClientRect().Contains(point):
            return None
        rules = getattr(control, "_desk_cursor_rules", None)
        if rules is not None:
            hit, available = rules
            if hit is None or hit(point):
                if control.IsEnabled() and (available is None or available(point)):
                    return wx.CURSOR_HAND
                return wx.CURSOR_NO_ENTRY
            return None
        for child in reversed(list(control.GetChildren())):
            if not child.IsTopLevel() and child.IsShown() and child.GetScreenRect().Contains(screen_point):
                return cursor_at(child, screen_point)
        return None

    def install(control):
        def set_cursor(event):
            point = control.ClientToScreen(wx.Point(event.GetX(), event.GetY()))
            cursor = cursor_at(control, point)
            if cursor is None:
                event.Skip()
            else:
                event.SetCursor(wx.Cursor(cursor))

        control.Bind(wx.EVT_SET_CURSOR, set_cursor)
        control._desk_cursor_bound = True

    # A native disabled child can route cursor messages to an enabled ancestor.
    while window and not getattr(window, "_desk_cursor_bound", False):
        install(window)
        if window.IsTopLevel():
            break
        window = window.GetParent()


def action_surface(base, hovered, pressed):
    if base == "#E4ECFF":
        return "#BCCFFF" if pressed else "#D2E0FF" if hovered else base
    if base == "#FDE9E9":
        return "#F4C7CB" if pressed else "#F9D8DB" if hovered else base
    return "#CFDEFF" if pressed else "#E0EBFF" if hovered else base


def action_border(base, hovered, pressed):
    if base == "#E4ECFF":
        return "#738FE5" if pressed else "#96AEF2" if hovered else "#B9C9FA"
    return "#FFCECB" if base == "#FDE9E9" else "#DAE3F5"


class ReleaseNotes(DeskScroller):
    """Size selectable text to its wrapped lines. Only the outer viewport scrolls."""
    separate_scroll_track = True

    def __init__(self, parent, current):
        super().__init__(parent, style=wx.VSCROLL | wx.BORDER_NONE)
        self.SetBackgroundColour(parent.GetBackgroundColour())
        self.SetName("更新日志")
        self.SetScrollRate(0, self.FromDIP(4))
        self.current = current
        self.blocks = []
        self.width = None
        self.Bind(wx.EVT_SIZE, self.resize)
        self.update_notes(None)

    def update_notes(self, available):
        sections = updater.release_sections(self.current, available)
        if sections == getattr(self, "sections", None):
            return
        self.sections = sections
        self.Scroll(0, 0)
        self.DestroyChildren()
        self.blocks.clear()
        for title, notes in sections:
            heading = DeskLabel(self, label=title)
            heading.SetFont(desk_font(12, True))
            text = wx.TextCtrl(self, value=notes, style=wx.TE_MULTILINE | wx.TE_READONLY |
                               wx.TE_NO_VSCROLL | wx.BORDER_NONE)
            text.SetName(title)
            text.SetFont(desk_font(12))
            text.SetBackgroundColour(self.GetBackgroundColour())
            text.Bind(wx.EVT_MOUSEWHEEL, self.forward_wheel)
            text.Bind(wx.EVT_KEY_DOWN, self.scroll_key)
            self.blocks.append((heading, text))
        self.width = None
        self.reflow()

    def forward_wheel(self, event):
        target = self if self.VirtualSize.height > self.ClientSize.height else self.GetParent().GetParent()
        event.SetEventObject(target)
        target.GetEventHandler().ProcessEvent(event)

    def scroll_key(self, event):
        if event.GetModifiers() == wx.MOD_NONE and event.GetKeyCode() in (wx.WXK_PAGEUP, wx.WXK_PAGEDOWN):
            start, visible, total = self.scroll_metrics()
            if total > visible:
                delta = visible if event.GetKeyCode() == wx.WXK_PAGEDOWN else -visible
                self.Scroll(0, max(0, start + delta))
                return
        event.Skip()

    def resize(self, event):
        event.Skip()
        if self.width != self.ClientSize.width:
            wx.CallAfter(self.reflow)

    def reflow(self):
        if not self or self.width == self.ClientSize.width:
            return
        self.width = self.ClientSize.width
        self.Scroll(0, 0)
        dip = self.FromDIP
        width = max(dip(80), self.width - dip(2))
        top = 0
        for heading, text in self.blocks:
            if top:
                top += dip(10)
            height = heading.GetBestSize().height
            heading.SetSize(0, top, width, height)
            top += height + dip(4)
            text.SetSize(0, top, width, dip(32))
            lines = max(1, text.GetNumberOfLines())
            height = lines * text.GetCharHeight() + dip(4)
            text.SetSize(0, top, width, height)
            top += height
        self.SetVirtualSize((self.width, top))
        self.SetMinSize((1, min(top, dip(160))))
        settings = self.GetParent().GetParent()
        settings.FitInside()
        settings.Layout()
        self.overlay_bar.sync()


def row_scrollbar(view):
    # These lists scroll by whole rows. Leave the native range intact so
    # keyboard navigation and selection continue to scroll into view.
    if isinstance(view, wx.VListBox):
        def metrics():
            visible = max(1, view.ClientSize.height // view.OnMeasureItem(0))
            return view.GetVisibleBegin(), visible, view.GetItemCount()
        move = view.ScrollToRow
    else:
        def metrics():
            return max(0, view.GetTopItem()), max(1, view.GetCountPerPage()), view.GetCount()
        move = view.SetFirstItem
    return OverlayScrollBar(view, metrics, move, native=True)


class DeskActionList(wx.ListBox):
    def __init__(self, parent, *, available=None, style=0, **kwargs):
        super().__init__(parent, style=style | wx.LB_OWNERDRAW | wx.BORDER_NONE, **kwargs)
        self.available = available
        self.hovered = wx.NOT_FOUND
        self.overlay_bar = row_scrollbar(self)
        bind_hand_cursor(self, lambda point: self.HitTest(point) != wx.NOT_FOUND, available)
        self.Bind(wx.EVT_ENTER_WINDOW, self.on_hover)
        self.Bind(wx.EVT_MOTION, self.on_hover)
        for event in (wx.EVT_LEAVE_WINDOW, wx.EVT_MOUSEWHEEL, wx.EVT_SCROLLWIN):
            self.Bind(event, self.clear_hover)

    def Set(self, *args, **kwargs):
        self.clear_hover()
        return super().Set(*args, **kwargs)

    def clear_hover(self, event=None):
        if 0 <= self.hovered < self.GetCount():
            self.SetItemBackgroundColour(self.hovered, self.GetBackgroundColour())
            self.Refresh(False)
        self.hovered = wx.NOT_FOUND
        if event:
            event.Skip()

    def on_hover(self, event):
        point = event.GetPosition()
        index = self.HitTest(point) if self.IsEnabled() and (self.available is None or self.available(point)) else wx.NOT_FOUND
        if self.hovered != index:
            self.clear_hover()
            if index != wx.NOT_FOUND:
                self.hovered = index
                self.SetItemBackgroundColour(index, wx.Colour("#EFF5FF"))
                self.Refresh(False)
        event.Skip()


def dialog_button(parent, id, label):
    button = wx.Button(parent, id, label)
    button.SetMinSize((button.GetBestSize().width, parent.FromDIP(CONTROL_HEIGHT)))
    bind_hand_cursor(button)
    return button


class IdentityValue(DeskLabel):
    """Keep the full identifier available even on narrow windows."""
    def __init__(self, parent):
        super().__init__(parent, label="未知", style=wx.ST_NO_AUTORESIZE)
        self.full_text = "未知"
        self.Bind(wx.EVT_SIZE, self.rewrap)

    def SetLabelText(self, text):
        self.full_text = text
        self.rewrap()

    def rewrap(self, event=None):
        if event:
            event.Skip()
        dc = wx.ClientDC(self)
        dc.SetFont(self.GetFont())
        width = max(self.FromDIP(80), self.GetClientSize().width)
        wrapped = wordwrap(self.full_text, width, dc, breakLongWords=True)
        super().SetLabelText(wrapped)
        height = max(self.FromDIP(20), (wrapped.count("\n") + 1) * dc.GetCharHeight())
        if height != self.GetMinSize().height:
            self.SetMinSize((1, height))
            wx.CallAfter(self.fit_parent)

    def fit_parent(self):
        if self:
            self.GetParent().Layout()
            self.GetParent().FitInside()


class DeviceInstruction(wx.Panel):
    """Two role labels and width-aware instructions shared by all five steps."""

    def __init__(self, parent, text):
        super().__init__(parent, style=wx.BORDER_NONE)
        self.SetBackgroundColour(parent.GetBackgroundColour())
        self.rows = []
        self.layout_key = None
        caption = desk_font(11)
        caption.SetWeight(wx.FONTWEIGHT_SEMIBOLD)
        for role in ("电脑端", "头显端", "核验"):
            name = DeskLabel(self, label=role, style=wx.ST_NO_AUTORESIZE)
            value = DeskLabel(self, label="", style=wx.ST_NO_AUTORESIZE)
            name.SetFont(caption)
            value.SetFont(desk_font(12))
            for control in (name, value):
                control.SetForegroundColour("#747478")
            self.rows.append((name, value))
        self.SetLabel(text)
        self.Bind(wx.EVT_SIZE, self.resize)

    def SetLabel(self, text):
        self.text = text
        self.SetName(text)
        self.reflow()

    def SetToolTip(self, text):
        super().SetToolTip(text)
        for name, value in self.rows:
            name.SetToolTip(text)
            value.SetToolTip(text)

    def resize(self, event):
        event.Skip()
        if self.reflow():
            wx.CallAfter(self.fit_parent)

    def fit_parent(self):
        if self:
            parent = self.GetParent()
            parent.Layout()

    def reflow(self):
        dip = self.FromDIP
        width = self.GetClientSize().width
        key = (width, self.text, dip(12))
        if key == self.layout_key:
            return False
        self.layout_key = key
        label_width = dip(38)
        left = label_width + dip(8)
        available = max(dip(80), width - left)
        message, _, verified = ("\n" + self.text).partition("\n核验：")
        desktop, _, headset = message.partition("\n头显端：")
        desktop = desktop.removeprefix("\n电脑端：").strip()
        y = 0
        for (name, value), content in zip(self.rows, (desktop, headset, verified)):
            name.Show(bool(content))
            value.Show(bool(content))
            if not content:
                continue
            dc = wx.ClientDC(value)
            dc.SetFont(value.GetFont())
            lines = [wordwrap(line, available, dc) for line in content.split("\n")]
            wrapped = "\n".join(lines)
            value.SetLabelText(wrapped)
            value.SetName(content)
            line_height = max(dc.GetCharHeight(), name.GetCharHeight())
            height = line_height * (wrapped.count("\n") + 1)
            if y:
                y += dip(7)
            name.SetSize(0, y, label_width, line_height)
            value.SetSize(left, y, available, height)
            y += height
        if self.GetMinSize().height == y:
            return False
        self.SetMinSize((1, y))
        return True


class DeviceStatusLabel(DeskLabel):
    negative = "#FF3B30"

    @classmethod
    def colour(cls, label):
        if label in ("未连接", "未配对", "未开启", "已断开", "已关闭", "已暂停", "头显离线",
                     "USB 调试未开启", "USB 调试尚未授权", "未授权", "不支持", "需要配对",
                     "已失效", "配对已失效", "检查失败", "无法读取状态",
                     "无法唯一确认设备", "身份冲突", "无法核验"):
            return cls.negative
        if label in ("已连接", "已配对", "已开启", "USB 已连接", "Wi-Fi 已连接",
                     "USB 调试已开启"):
            return "#28CD41"
        # 待授权、检测中、上次记录和未知状态均需等待确认。
        return "#FFCC00"

    def __init__(self, parent, label, **kwargs):
        super().__init__(parent, label=label, **kwargs)
        self.SetForegroundColour(self.colour(label))

    def SetLabel(self, label):
        self.SetForegroundColour(self.colour(label))
        super().SetLabel(label)
        self.Refresh()


class ConnectionBadge(DeskLabel):
    def __init__(self, parent, *, capsule=False):
        self.capsule = capsule
        super().__init__(parent, label="未连接", size=parent.FromDIP((64, 22)),
                         style=wx.ST_NO_AUTORESIZE | wx.ALIGN_CENTER_HORIZONTAL)
        self.SetFont(desk_font(11 if capsule else 12))

    def SetLabel(self, label):
        super().SetLabel(label)
        width, height = self.GetTextExtent(label)
        self.SetMinSize((width + self.FromDIP(14 if self.capsule else 16),
                         height + self.FromDIP(6) if self.capsule else self.FromDIP(22)))
        mirror = getattr(self, "menu_badge", None)
        if mirror and mirror.GetLabel() != label:
            mirror.SetLabel(label)
        self.GetParent().Layout()
        self.Refresh()

    @staticmethod
    def colors(text):
        fg = DeviceStatusLabel.colour(text)
        bg = "#" + "".join(f"{round(int(fg[i:i+2], 16)*0.12 + 255*0.88):02X}" for i in (1, 3, 5))
        return bg, fg

    def paint_label(self, event):
        text = self.GetLabelText()
        bg, fg = self.colors(text)
        dc = wx.PaintDC(self)
        w, h = self.GetClientSize()
        if min(w, h) < 1:
            return
        radius = h // 2 if self.capsule else self.FromDIP(6)
        dc.DrawBitmap(rounded_bitmap(w, h, colour_key(self.GetParent().GetBackgroundColour()), ((0, 0, w, h, radius, bg),)), 0, 0)
        dc.SetFont(self.GetFont())
        dc.SetTextForeground(wx.Colour(fg))
        self.draw_line(dc, text, wx.ALIGN_CENTER_HORIZONTAL, w, (h-dc.GetCharHeight())//2)


class DeskButton(GenButton):
    """Retain wx keyboard, capture and command handling with a shared rounded surface."""
    def __init__(self, parent, label="", *, size=wx.DefaultSize, style=0, kind="", icon=None):
        self.keyboard_focus = False
        self.kind, self.icon, self.hover = kind, icon, False
        self.selected = False
        self.loading_icon = None
        self.arrow = None
        self.selected_icon = None
        self.action = kind in ("", "primary", "compact", "outline", "danger", "dialog")
        super().__init__(parent, label=label, size=size, style=style | wx.BORDER_NONE)
        self.SetBackgroundStyle(wx.BG_STYLE_PAINT)
        self.SetName(label)
        self.SetFont(desk_font(CONTROL_TEXT_SIZE))
        self.SetBackgroundColour({"primary": "#E4ECFF", "nav": parent.GetBackgroundColour(),
                                  "segment": parent.GetBackgroundColour(),
                                  "plain": parent.GetBackgroundColour()}.get(kind, "#EFEFF0"))
        self.SetForegroundColour("#2549F8" if kind == "primary" else "#282828")
        if kind == "circle":
            self.SetMinSize(self.FromDIP((CONTROL_HEIGHT, CONTROL_HEIGHT)))
            self.SetSize(self.FromDIP((CONTROL_HEIGHT, CONTROL_HEIGHT)))
            if icon is None:
                glyph = GLYPHS["arrow.turn.up.left" if label == "返回上一级" else "arrow.clockwise"]
                self.icon = icon_bitmap(self.FromDIP(ACTION_ICON_SIZE), glyph, stroke="#282828")
                self.disabled_icon = icon_bitmap(self.FromDIP(ACTION_ICON_SIZE), glyph, stroke="#A5A5A8")
        elif self.action:
            if icon is None and kind != "dialog":
                glyph, danger = action_style(label)
                self.icon = icon_bitmap(self.FromDIP(ACTION_ICON_SIZE), glyph, stroke="#2549F8" if kind == "primary"
                                        else "#B32D36" if danger else "#394255")
                self.disabled_icon = icon_bitmap(self.FromDIP(ACTION_ICON_SIZE), glyph, stroke="#FFFFFF" if kind == "primary" else "#A5A5A8")
                if danger:
                    self.SetBackgroundColour("#FDE9E9")
                    self.SetForegroundColour("#B32D36")
            self.InvalidateBestSize()
            self.action_min_width = size[0] if size != wx.DefaultSize else 0
            width = max(self.action_min_width, self.DoGetBestSize().width)
            self.SetMinSize((width, self.FromDIP(CONTROL_HEIGHT)))
            self.SetSize((width, self.FromDIP(CONTROL_HEIGHT)))
        bind_hand_cursor(self)
        self.Bind(wx.EVT_SET_FOCUS, self.on_focus)
        self.Bind(wx.EVT_ENTER_WINDOW, self.hover_changed)
        self.Bind(wx.EVT_LEAVE_WINDOW, self.hover_changed)

    def SetLabel(self, label):
        super().SetLabel(label)
        self.SetName(label)
        self.InvalidateBestSize()
        if hasattr(self, "action_min_width"):
            self.SetMinSize((max(self.action_min_width, self.DoGetBestSize().width), self.FromDIP(CONTROL_HEIGHT)))
        self.Refresh()

    def set_selected(self, selected):
        self.selected = selected
        label = self.GetLabelText()
        self.SetName(f"{label}，已选中" if selected else label)
        self.Refresh()

    def hover_changed(self, event):
        self.hover = event.Entering()
        self.Refresh()
        event.Skip()

    def on_focus(self, event):
        self.keyboard_focus = wx.GetKeyState(wx.WXK_TAB)
        event.Skip()

    def OnKeyDown(self, event):
        self.keyboard_focus = True
        self.Refresh()
        if event.GetKeyCode() in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
            if self.IsEnabled() and not event.IsAutoRepeat():
                self.Notify()
        else:
            super().OnKeyDown(event)

    def DoGetBestSize(self):
        width, height = self.GetTextExtent(self.GetLabel())
        if self.kind == "segment":
            return wx.Size(width + self.FromDIP(28) if self.GetLabel() else self.FromDIP(CONTROL_HEIGHT),
                           self.FromDIP(CONTROL_HEIGHT))
        icon_width = self.icon.GetWidth() + self.FromDIP(ACTION_GAP) if self.icon else 0
        arrow_width = self.arrow.GetWidth() + self.FromDIP(8) if self.arrow else 0
        padding = 14 if self.kind == "filter" else 20 if self.kind in ("", "compact", "outline", "primary", "danger") else 24
        return wx.Size(width + icon_width + arrow_width + self.FromDIP(padding),
                       self.FromDIP(CONTROL_HEIGHT) if self.action else max(self.FromDIP(CONTROL_HEIGHT), height + self.FromDIP(10)))

    def OnPaint(self, event):
        dc = wx.AutoBufferedPaintDC(self)
        dc.SetBackground(wx.Brush(self.GetParent().GetBackgroundColour()))
        dc.Clear()
        width, height = self.GetClientSize()
        if min(width, height) < 4:
            return
        dip = self.FromDIP
        bg, fg = self.GetBackgroundColour(), self.GetForegroundColour()
        enabled = self.IsEnabled()
        base_color = colour_key(bg).upper()
        hovered, pressed = enabled and self.hover, enabled and not self.up
        if not enabled:
            bg = wx.Colour("#F4F4F5") if self.action or getattr(self, "pill", False) else self.GetBackgroundColour()
            fg = wx.Colour("#92B8FA" if self.kind == "link" else "#A5A5A8")
            if self.kind == "primary":
                bg, fg = wx.Colour("#93BEFF"), wx.Colour("#FFFFFF")
        elif self.selected and self.kind == "nav":
            bg, fg = wx.Colour("#E4E9FF"), wx.Colour("#2549F8")
            if hovered or pressed:
                bg = wx.Colour("#C6D5FC" if pressed else "#D4DFFF")
        elif self.selected and self.kind == "segment":
            bg = wx.Colour("#0037AE" if pressed else "#0046D4" if hovered else "#0657FF")
            fg = wx.Colour("#FFFFFF")
        elif getattr(self, "solid_footer", False) and (hovered or pressed):
            bg = bg.ChangeLightness(76 if pressed else 86)
        elif hovered or pressed:
            bg = wx.Colour(action_surface(colour_key(bg).upper(), hovered, pressed))
        parent = self.GetParent()
        layers = []
        if self.kind == "segment":
            # Each child covers part of the track, including its outside corners.
            layers.append((-self.Position.x, -self.Position.y, parent.ClientSize.width,
                           parent.ClientSize.height, dip(parent.radius), colour_key(parent.GetBackgroundColour())))
            parent = parent.GetParent()
        focus = self.hasFocus and self.keyboard_focus
        if self.kind != "segment" or self.selected or hovered or pressed or focus:
            edge = 0
            if self.kind == "segment":
                radius = min(height / 2, dip(self.GetParent().radius))
            elif getattr(self, "pill", False) or (self.kind == "circle" and width == height):
                radius = height / 2
            else:
                radius = dip(10 if self.kind == "nav" else 7)
            if focus or self.action or self.kind == "circle" or isinstance(self, StorageMenu):
                layers.append((edge, edge, width-2*edge, height-2*edge, radius,
                               "#1362C5" if focus else colour_key(bg) if getattr(self, "solid_footer", False) or (not enabled and self.kind == "primary") else "#DAE3F5" if not enabled else action_border(base_color, hovered, pressed)))
                stroke = dip(2 if focus else 1)
                edge += stroke
                radius -= stroke
            layers.append((edge, edge, width-2*edge, height-2*edge, radius, colour_key(bg)))
        dc.DrawBitmap(rounded_bitmap(width, height, colour_key(parent.GetBackgroundColour()), tuple(layers)), 0, 0)
        dc.SetFont(self.GetFont())
        dc.SetTextForeground(fg)
        text = "" if self.kind == "circle" or getattr(self, "icon_only", False) else self.GetLabelText()
        icon = self.selected_icon if self.selected and self.selected_icon else self.icon
        if not self.IsEnabled():
            icon = getattr(self, "disabled_icon", icon)
        icon = self.loading_icon or icon
        extra = icon.GetWidth() + (dip(37 - self.ToDIP(icon.GetWidth()) if self.kind == "nav" else ACTION_GAP) if text else 0) if icon else 0
        arrow_extra = self.arrow.GetWidth() + dip(8) if self.arrow else 0
        inset = dip(10) if isinstance(self, StorageMenu) else dip(2)
        if self.kind == "plain" and dc.GetTextExtent(text)[0] + arrow_extra + 2*inset > width:
            limit = max(1, width - arrow_extra - 2*inset)
            for i, extent in enumerate(dc.GetPartialTextExtents(text)):
                if extent + dc.GetTextExtent("…")[0] > limit:
                    text = text[:i] + "…"
                    break
        tw, th = dc.GetTextExtent(text)
        x = dip(14) if self.kind == "nav" else inset if self.kind == "plain" else (width - tw - extra - arrow_extra) // 2
        if hasattr(self, "start_padding"):
            x = dip(self.start_padding)
        if icon:
            dc.DrawBitmap(icon, x, (height - icon.GetHeight()) // 2, True)
        draw_text(dc, text, x + extra, (height - th) // 2)
        if self.arrow:
            dc.DrawBitmap(self.arrow, width - self.arrow.GetWidth() - inset if isinstance(self, StorageMenu) else x + extra + tw + dip(8), (height - self.arrow.GetHeight()) // 2, True)
        if self.kind == "drop":
            gc = wx.GraphicsContext.Create(dc)
            if gc:
                gc.SetBrush(wx.TRANSPARENT_BRUSH)
                gc.SetPen(wx.Pen("#5071F5", dip(1), wx.PENSTYLE_SHORT_DASH))
                gc.DrawRoundedRectangle(1, 1, width-2, height-2, dip(8))


class DeskHelpButton(DeskButton):
    """Match the Mac 15-point question glyph in a 22-point circular target."""
    def __init__(self, parent, label):
        dip = parent.FromDIP
        icon = icon_bitmap(dip(15), GLYPHS["questionmark.circle"], stroke="#0674F9", weight=1.7)
        super().__init__(parent, label=label, kind="plain", size=dip((22, 22)), icon=icon)
        self.SetUseFocusIndicator(False)
        self.icon_only = True

    def OnLeftDown(self, event):
        self.keyboard_focus = False
        super().OnLeftDown(event)

    def OnPaint(self, event):
        dc = wx.AutoBufferedPaintDC(self)
        dc.SetBackground(wx.Brush(self.GetParent().GetBackgroundColour()))
        dc.Clear()
        width, height = self.GetClientSize()
        if min(width, height) < 3:
            return
        focused = self.hasFocus and self.keyboard_focus
        if self.IsEnabled() and (self.hover or not self.up or focused):
            gc = wx.GraphicsContext.Create(dc)
            if gc:
                gc.SetPen(wx.Pen("#1362C5", self.FromDIP(1)) if focused else wx.TRANSPARENT_PEN)
                gc.SetBrush(wx.Brush("#DCEAFF" if not self.up else "#EDF4FF"))
                side = min(width, height) - 2
                gc.DrawEllipse((width-side)/2, (height-side)/2, side, side)
        dc.DrawBitmap(self.icon, (width-self.icon.GetWidth())//2, (height-self.icon.GetHeight())//2, True)


class DeskBitmapButton(DeskButton):
    """Paint the entire hit area on the current parent surface, including disabled states."""
    def __init__(self, parent, bitmap=None, *, size=wx.DefaultSize, style=0):
        if size == wx.DefaultSize and bitmap:
            size = bitmap.GetSize()
        super().__init__(parent, kind="plain", icon=bitmap, size=size, style=style)

    def SetBitmap(self, bitmap):
        self.icon = bitmap
        self.Refresh()

    def SetBitmapDisabled(self, bitmap):
        self.disabled_icon = bitmap
        self.Refresh()

    def current_bitmap(self):
        return self.icon if self.IsEnabled() else getattr(self, "disabled_icon", self.icon)

    def OnPaint(self, event):
        dc = wx.AutoBufferedPaintDC(self)
        dc.SetBackground(wx.Brush(self.GetParent().GetBackgroundColour()))
        dc.Clear()
        w, h = self.GetClientSize()
        if min(w, h) < 4:
            return
        hovered, pressed = self.IsEnabled() and self.hover, self.IsEnabled() and not self.up
        if hovered or pressed:
            dc.SetPen(wx.TRANSPARENT_PEN)
            dc.SetBrush(wx.Brush(action_surface("#FFFFFF", hovered, pressed)))
            dc.DrawRoundedRectangle(0, 0, w, h, self.FromDIP(6))
        bitmap = self.current_bitmap()
        if bitmap:
            dc.DrawBitmap(bitmap, (w - bitmap.GetWidth()) // 2, (h - bitmap.GetHeight()) // 2, True)
        focus = self.hasFocus and self.keyboard_focus
        if focus or ((hovered or pressed) and bitmap and (bitmap.GetWidth() >= w or bitmap.GetHeight() >= h)):
            dc.SetBrush(wx.TRANSPARENT_BRUSH)
            dc.SetPen(wx.Pen("#1362C5" if focus else "#7699EF", self.FromDIP(2)))
            dc.DrawRoundedRectangle(0, 0, w - 1, h - 1, self.FromDIP(6))


class DeskUpdateButton(DeskBitmapButton):
    """Mac DeskCircularActionButton: 32 pt circle, 16 pt glyph, 2.5 pt progress."""
    def __init__(self, parent, bitmap):
        super().__init__(parent, bitmap, size=parent.FromDIP((CONTROL_HEIGHT, CONTROL_HEIGHT)))
        self.ring_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, lambda _: self.Refresh(), self.ring_timer)

    def show_ring(self, visible):
        if visible:
            self.ring_timer.Start(33)
        else:
            self.ring_timer.Stop()
        self.Refresh()

    def OnPaint(self, event):
        dc = wx.AutoBufferedPaintDC(self)
        w, h = self.GetClientSize()
        side = min(w, h)
        if side < 4:
            return
        enabled = self.IsEnabled()
        focused = self.hasFocus and self.keyboard_focus
        base = self.GetParent().GetBackgroundColour()
        def tint(alpha):
            return "#" + "".join(f"{round(c + (accent - c) * alpha):02X}"
                                  for c, accent in zip(base.Get(), (0, 122, 255)))
        fill = tint(0.18 if enabled and not self.up else 0.13 if enabled and self.hover else 0.09)
        border = "#007AFF" if focused else tint(0.20)
        edge = self.FromDIP(2 if focused else 1)
        x, y = (w - side) // 2, (h - side) // 2
        layers = ((x, y, side, side, side/2, border),
                  (x + edge, y + edge, side - 2*edge, side - 2*edge, side/2 - edge, fill))
        dc.DrawBitmap(rounded_bitmap(w, h, colour_key(base), layers), 0, 0)
        bitmap = self.current_bitmap()
        if not enabled and not self.ring_timer.IsRunning() and bitmap is self.icon:
            bitmap = wx.Bitmap(bitmap.ConvertToImage().AdjustChannels(1, 1, 1, 0.43))
        dc.DrawBitmap(bitmap, (w - bitmap.GetWidth()) // 2, (h - bitmap.GetHeight()) // 2, True)
        if self.ring_timer.IsRunning():
            dc.DrawBitmap(update_progress_bitmap(side, int(monotonic()*30) % 60 * 6, 79, None), x, y, True)


class MediaCard(DeskBitmapButton):
    """One hit area and hover surface for the preview and its timestamp."""
    def __init__(self, parent):
        super().__init__(parent, style=wx.CLIP_CHILDREN)
        self.SetFont(desk_font(12))
        self.caption = ""
        self.managed = False
        self.highlight = False
        self.remove = MediaDeleteButton(self)
        self.remove.SetName("移到本机回收站")
        self.remove.SetToolTip("移到本机回收站")
        self.remove.Hide()
        for widget in (self, self.remove):
            widget.Bind(wx.EVT_ENTER_WINDOW, self.pointer_changed)
            widget.Bind(wx.EVT_LEAVE_WINDOW, self.pointer_changed)

    def pointer_changed(self, event):
        event.Skip()
        # A transition to the child button also sends a leave to the card.
        wx.CallAfter(self.sync_hover)

    def sync_hover(self):
        if not self:
            return
        self.highlight = self.IsShownOnScreen() and self.ScreenRect.Contains(wx.GetMousePosition())
        self.remove.Show(self.managed and (self.highlight or self.remove.HasCapture()))
        self.Refresh()

    def OnPaint(self, event):
        dc = wx.AutoBufferedPaintDC(self)
        w, h = self.GetClientSize()
        if min(w, h) < 4:
            return
        dip = self.FromDIP
        base = colour_key(self.GetParent().GetBackgroundColour())
        active = self.highlight or (self.hasFocus and self.keyboard_focus)
        fill = "#D7E6FF" if not self.up else "#EBF4FF" if active else base
        dc.DrawBitmap(rounded_bitmap(w, h, base, ((0, 0, w, h, dip(12), fill),)), 0, 0)
        bitmap = self.current_bitmap()
        if bitmap:
            dc.DrawBitmap(bitmap, dip(8), dip(8), True)
            dc.SetFont(self.GetFont())
            dc.SetTextForeground("#68686A")
            text = wx.Control.Ellipsize(self.caption, dc, wx.ELLIPSIZE_END, max(1, w - 2*dip(8)))
            draw_text(dc, text, dip(8), dip(8) + bitmap.Height + dip(6))


class MediaDeleteButton(DeskBitmapButton):
    def __init__(self, preview):
        dip = preview.FromDIP
        super().__init__(preview, bitmap=icon_bitmap(dip(16), GLYPHS["trash"], stroke="#FFFFFF"),
                         size=dip((40, 40)))
        preview.Bind(wx.EVT_SIZE, self.position_on_preview)
        self.position_on_preview()

    def position_on_preview(self, event=None):
        if event is not None:
            event.Skip()
        pad = self.FromDIP(8)
        self.Move((max(0, self.GetParent().ClientSize.width - self.Size.width - pad), pad))

    def OnPaint(self, event):
        dc = wx.AutoBufferedPaintDC(self)
        preview = self.GetParent()
        bitmap = preview.current_bitmap()
        w, h = self.GetClientSize()
        dc.SetBackground(wx.Brush(preview.GetBackgroundColour()))
        dc.Clear()
        if bitmap:
            x, y = self.GetPosition()
            pad = self.FromDIP(8)
            dc.DrawBitmap(bitmap, pad - x, pad - y, True)
        gc = wx.GraphicsContext.Create(dc)
        gc.SetPen(wx.Pen("#1362C5", self.FromDIP(2)) if self.hasFocus and self.keyboard_focus else wx.TRANSPARENT_PEN)
        gc.SetBrush(wx.Brush(wx.Colour(0, 0, 0, 173 if self.up else 215)))
        inset = self.FromDIP(5)
        gc.DrawEllipse(inset, inset, w - 2 * inset, h - 2 * inset)
        del gc
        dc.DrawBitmap(self.icon, (w - self.icon.Width) // 2, (h - self.icon.Height) // 2, True)


class DeskSwitch(DeskBitmapButton):
    def __init__(self, parent, label):
        super().__init__(parent, style=wx.BORDER_NONE, size=parent.FromDIP((46, CONTROL_HEIGHT)))
        self.label = label
        self.SetMinSize(parent.FromDIP((46, CONTROL_HEIGHT)))
        self.SetValue(False)

    def GetValue(self):
        return self.value

    def SetValue(self, on):
        self.value = bool(on)
        status = "已开启" if on else "已关闭"
        self.SetName(f"{self.label}，{status}")
        self.SetToolTip(status)
        self.Refresh()

    def current_bitmap(self):
        w, h = self.FromDIP((44, 20))
        pad = self.FromDIP(2)
        diameter = h - 2 * pad
        fill = "#087BFF" if self.value else "#C6C6CA"
        if not self.IsEnabled():
            fill = "#93BEFF" if self.value else "#E1E1E4"
        elif not self.up or self.hover:
            fill = ("#0050C8" if not self.up else "#0063DA") if self.value else ("#8795B3" if not self.up else "#A4AEC3")
        track = (0, 0, w, h, h/2, fill)
        thumb = (w-h+pad if self.value else pad, pad, diameter, diameter, diameter/2, "#FFFFFF")
        base = action_surface(colour_key(self.GetParent().GetBackgroundColour()),
                              self.IsEnabled() and self.hover, self.IsEnabled() and not self.up)
        return rounded_bitmap(w, h, base, (track, thumb))


class StorageMenu(DeskButton):
    def __init__(self, parent, width=None, on_select=None):
        self.choices = ["内部存储"]
        self.index = 0
        self.on_select = on_select
        self.adaptive_width = width is None
        size = parent.FromDIP((width if width is not None else -1, CONTROL_HEIGHT))
        super().__init__(parent, self.choices[0], size=size, kind="plain")
        self.SetBackgroundColour("#FFFFFF")
        self.SetForegroundColour("#282828")
        self.SetMinSize(size)
        self.SetFont(desk_font(CONTROL_TEXT_SIZE))
        self.arrow = icon_bitmap(self.FromDIP(12), GLYPHS["chevron.down"], stroke="#282828")
        self.SetSelection(0)
        self.Bind(wx.EVT_BUTTON, self.open_menu)

    def Set(self, choices):
        self.choices = list(choices)

    def SetSelection(self, index):
        self.index = index if 0 <= index < len(self.choices) else -1
        self.SetLabel(self.choices[self.index] if self.index >= 0 else "未检测到")
        self.SetToolTip(self.GetLabel())
        if self.adaptive_width:
            size = (self.DoGetBestSize().width, self.FromDIP(CONTROL_HEIGHT))
            if self.GetMinSize().width != size[0]:
                self.SetMinSize(size)
                self.GetParent().Layout()

    def GetSelection(self):
        return self.index

    def open_menu(self, event):
        if not self.choices:
            return
        choices = tuple(self.choices)
        menu = wx.Menu()
        try:
            for i, label in enumerate(choices):
                item = menu.AppendRadioItem(wx.ID_ANY, label.replace("&", "&&"))
                if i == self.index:
                    item.Check()
                def choose(evt, index=i):
                    if tuple(self.choices) != choices or self.index == index:
                        return
                    if self.on_select:
                        self.on_select(index)
                    else:
                        self.SetSelection(index)
                menu.Bind(wx.EVT_MENU, choose, item)
            self.PopupMenu(menu, (0, self.GetSize().height))
        finally:
            menu.Destroy()


class CleanupRing(wx.Panel):
    def __init__(self, parent):
        super().__init__(parent)
        self.SetMinSize(self.FromDIP((238, 238)))
        self.SetBackgroundStyle(wx.BG_STYLE_PAINT)
        self.caption = ""
        self.value = ""
        self.detail = ""
        self.spinning = ""
        self.angle = 0
        self.timer = wx.Timer(self)
        self.Bind(wx.EVT_PAINT, self.paint)
        self.Bind(wx.EVT_TIMER, self.tick, self.timer)

    def show_value(self, caption, value, detail, spinning):
        self.caption, self.value, self.detail, self.spinning = caption, value, detail, spinning
        self.SetName(" ".join(part for part in (caption, value, detail) if part))
        if spinning and not self.timer.IsRunning():
            self.angle = 0
            self.timer.Start(33)
        elif not spinning:
            self.timer.Stop()
        self.Refresh(False)

    def tick(self, event):
        period = 0.92 if self.spinning == "clean" else 1.4
        self.angle = (self.angle + 6.283185 * 0.033 / period) % 6.283185
        self.Refresh(False)

    def paint(self, event):
        dc = wx.AutoBufferedPaintDC(self)
        background = wx.Brush(self.GetParent().GetBackgroundColour())
        dc.SetBackground(background)
        dc.Clear()
        gc = wx.GraphicsContext.Create(dc)
        if not gc:
            return
        width, height = self.GetClientSize()
        diameter = min(width, height, self.FromDIP(238))
        x, y = (width - diameter) / 2, (height - diameter) / 2
        inset = self.FromDIP(14)
        if diameter <= 2 * inset:
            return
        gc.SetPen(wx.TRANSPARENT_PEN)
        gradient = gc.CreateLinearGradientBrush(x, y, x, y + diameter,
                                                 wx.Colour("#0086FF"), wx.Colour("#00BFE0"))
        gc.SetBrush(wx.Brush("#E6EFFA") if self.spinning else gradient)
        gc.DrawEllipse(x, y, diameter, diameter)
        gc.SetBrush(background)
        gc.DrawEllipse(x + inset, y + inset, diameter - 2 * inset, diameter - 2 * inset)
        if self.spinning:
            radius = (diameter - inset) / 2
            cleaning = self.spinning == "clean"
            segments = 52
            step = 6.283185 * 0.68 / segments
            for segment in range(segments):
                t = 1 - abs(2 * segment / (segments - 1) - 1)
                colour = wx.Colour(round(230 - 220 * t), round(239 - 93 * t), round(250 + 5 * t))
                gc.SetPen(wx.Pen(colour, inset))
                arc = gc.CreatePath()
                start = self.angle + segment * step
                arc.AddArc(width / 2, height / 2, radius, start, start + step + 0.004, True)
                gc.StrokePath(arc)
            if cleaning:
                arc = gc.CreatePath()
                start = -self.angle
                arc.AddArc(width / 2, height / 2, radius - self.FromDIP(15), start, start + 6.283185 * 0.4, True)
                pen = wx.Pen("#35CCAA", self.FromDIP(6))
                pen.SetCap(wx.CAP_ROUND)
                gc.SetPen(pen)
                gc.StrokePath(arc)
        font = self.GetFont()
        gc.SetFont(font.Larger(), wx.Colour("#747478"))
        w, h = gc.GetTextExtent(self.caption)[:2]
        gc.DrawText(self.caption, (width - w) / 2, height / 2 - self.FromDIP(48))
        if self.value:
            value_font = font.Bold()
            value_font.SetPointSize(27)
            gc.SetFont(value_font, wx.Colour("#282828"))
            w, h = gc.GetTextExtent(self.value)[:2]
            if w > diameter - self.FromDIP(52):
                value_font.SetPointSize(20)
                gc.SetFont(value_font, wx.Colour("#282828"))
                w, h = gc.GetTextExtent(self.value)[:2]
            gc.DrawText(self.value, (width - w) / 2, (height - h) / 2)
        gc.SetFont(font, wx.Colour("#747478"))
        w = gc.GetTextExtent(self.detail)[0]
        gc.DrawText(self.detail, (width - w) / 2, height / 2 + self.FromDIP(30))


class CleanupReportList(DeskScroller):
    EMPTY = {"items": ("magnifyingglass", "暂无结果，可重新扫描"),
             "trash": ("trash", "回收站为空"), "history": ("clock", "暂无清理记录")}

    def __init__(self, parent, page, key, title):
        super().__init__(parent, style=wx.VSCROLL | wx.BORDER_NONE)
        self.page, self.key = page, key
        self.entries = None
        self.SetName(title)
        self.SetBackgroundColour("#FFFFFF")
        self.SetScrollRate(0, self.FromDIP(12))
        self.rows = scroll_contents(self, CLEANUP_RIGHT)

    def display(self):
        entries = self.page.data.get(self.key, ())
        if self.entries is entries:
            return
        self.entries = entries
        self.Freeze()
        try:
            self.Scroll(0, 0)
            self.rows.Clear(True)
            if not entries:
                glyph, message = self.EMPTY[self.key]
                self.rows.AddStretchSpacer()
                mark = icon_bitmap(self.FromDIP(40), GLYPHS[glyph], stroke="#B7B7B9", weight=1.55)
                self.rows.Add(wx.StaticBitmap(self, bitmap=mark), 0, wx.ALIGN_CENTER)
                title = DeskLabel(self, label=message)
                title.SetFont(desk_font(15, True))
                title.SetForegroundColour("#68686A")
                self.rows.Add(title, 0, wx.ALIGN_CENTER | wx.TOP, self.FromDIP(16))
                self.rows.AddStretchSpacer()
            for entry in entries:
                if self.key == "history":
                    self.rows.Add(self.line(entry), 0, wx.EXPAND | wx.TOP | wx.BOTTOM, self.FromDIP(8))
                else:
                    self.add_item(entry)
                self.rows.Add(divider(self), 0, wx.EXPAND)
            self.Layout()
            self.FitInside()
        finally:
            self.Thaw()

    def line(self, text, bold=False, secondary=False):
        line = DeskLabel(self, style=wx.ST_ELLIPSIZE_MIDDLE)
        line.SetFont(desk_font(13, bold))
        line.SetLabelText(text)
        line.SetToolTip(text)
        line.SetForegroundColour("#747478" if secondary else "#282828")
        line.SetMinSize((1, line.GetCharHeight()+self.FromDIP(2)))
        return line

    def add_item(self, item):
        dip = self.FromDIP
        row = wx.BoxSizer(wx.HORIZONTAL)
        body = wx.BoxSizer(wx.VERTICAL)
        body.Add(self.line(item["name"], bold=True), 0, wx.EXPAND)
        body.Add(self.line(item["path"]), 0, wx.EXPAND | wx.TOP, dip(4))
        reason = " · ".join(filter(None, (item["kind"], item["reason"])))
        body.Add(self.line(reason, secondary=True), 0, wx.EXPAND | wx.TOP, dip(4))
        row.Add(body, 1, wx.ALIGN_CENTER_VERTICAL)
        size = ("约 " if item["kind"] == "应用缓存" else "") + space_size(max(0, item["size"]))
        row.Add(DeskLabel(self, label=size), 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, dip(8))
        if self.key == "trash":
            actions = [("restore", "恢复"), ("purge", "彻底删除")]
        elif item["canClean"]:
            actions = [("clean", "清理" if item["safe"] else "手动清理")]
        else:
            actions = []
            label = DeskLabel(self, label="仅查看")
            label.SetForegroundColour("#747478")
            row.Add(label, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, dip(8))
        for action, title in actions:
            button = DeskButton(self, label=title)
            button.SetName(title + " · " + item["name"])
            button.Bind(wx.EVT_BUTTON, lambda _, op=action: self.page.row_action(op, item))
            row.Add(button, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, dip(ACTION_GAP))
        self.rows.Add(row, 0, wx.EXPAND | wx.TOP | wx.BOTTOM, dip(10))


class CleanupPage:
    navigation_items = (
        ("返回首页", "chevron.left"), ("明细", "storage.details"),
        ("文件保护", "storage.protect"), ("回收站", "storage.trash"),
        ("清理历史", "storage.history"), ("设置", "storage.settings"),
    )

    def __init__(self, frame, page):
        self.frame = frame
        self.token = ""
        self.needs_state = True
        self.busy = False
        self.data = {}
        self.last_warning = ""
        self.phase = "initial"
        self.cleaned_bytes = 0
        self.cleaned_count = 0
        self.cleaned_apps = 0
        self.root_read = None
        self.protection_request = None
        self.protection_root_failed = False
        self.protection_state_failed = False
        dip = frame.FromDIP
        body = page.GetSizer()
        navigation = wx.BoxSizer(wx.HORIZONTAL)
        self.navigation_bar = navigation
        self.navigation = []
        page.SetBackgroundColour("#FFFFFF")
        self.sections = sections = wx.Simplebook(page)
        for index, (label, key) in enumerate(self.navigation_items):
            glyph = GLYPHS[key]
            button = DeskButton(page, label=label, kind="compact",
                                icon=icon_bitmap(dip(ACTION_ICON_SIZE), glyph, stroke="#394255"))
            button.Bind(wx.EVT_BUTTON, lambda _, selected=index: self.show_section(selected))
            if index == 0:
                navigation.Add(button, 0, wx.RIGHT, dip(ACTION_GAP))
                navigation.AddStretchSpacer()
            else:
                navigation.Add(button, 0, wx.LEFT if index > 1 else 0, dip(ACTION_GAP) if index > 1 else 0)
            self.navigation.append(button)
        navigation.AddSpacer(dip(CLEANUP_RIGHT))
        body.AddSpacer(dip(16))
        body.Add(navigation, 0, wx.EXPAND | wx.BOTTOM, dip(14))
        body.Add(sections, 1, wx.EXPAND)
        home = wx.Panel(sections)
        home.SetBackgroundColour("#FFFFFF")
        sections.AddPage(home, "清理首页")
        layout = wx.BoxSizer(wx.VERTICAL)
        home.SetSizer(layout)
        layout.AddStretchSpacer()
        self.ring = CleanupRing(home)
        layout.Add(self.ring, 0, wx.ALIGN_CENTER_HORIZONTAL)
        self.summary = DeskLabel(home, label=" ", style=wx.ALIGN_CENTER_HORIZONTAL | wx.ST_ELLIPSIZE_END)
        self.summary.SetForegroundColour("#747478")
        layout.Add(self.summary, 0, wx.EXPAND | wx.TOP | wx.BOTTOM, dip(19))
        actions = wx.BoxSizer(wx.HORIZONTAL)
        self.scan = DeskButton(home, label="开始扫描", kind="primary")
        self.scan.Bind(wx.EVT_BUTTON, lambda _: self.primary_action())
        self.clear_screenshots = DeskButton(home, label="一键清理截图", kind="compact")
        self.clear_recordings = DeskButton(home, label="一键清理录屏", kind="compact")
        self.clear_screenshots.Bind(wx.EVT_BUTTON, lambda _: self.clear_captures("clear-screenshots"))
        self.clear_recordings.Bind(wx.EVT_BUTTON, lambda _: self.clear_captures("clear-recordings"))
        actions.Add(self.clear_screenshots)
        actions.Add(self.clear_recordings, 0, wx.LEFT, dip(ACTION_GAP))
        layout.Add(actions, 0, wx.ALIGN_CENTER_HORIZONTAL)
        layout.Add(self.scan, 0, wx.ALIGN_CENTER_HORIZONTAL | wx.TOP, dip(20))
        layout.AddStretchSpacer()
        self.reports = {}
        for key, title in (("items", "扫描结果"), ("trash", "电脑回收站")):
            section = wx.Panel(sections)
            section.SetBackgroundColour("#FFFFFF")
            sections.AddPage(section, title)
            section.SetSizer(wx.BoxSizer(wx.VERTICAL))
            layout = section.GetSizer()
            if key == "items":
                self.cumulative = DeskLabel(section, label="累计清理 0 B · 0 个文件")
                self.cumulative.SetFont(desk_font(13, True))
                layout.Add(self.cumulative, 0, wx.RIGHT, dip(CLEANUP_RIGHT))
            if key == "trash":
                notice = DeskLabel(section, label="备份保存在本机，建议保留 7 天。永久删除需手动确认。")
                notice.SetForegroundColour("#747478")
                layout.Add(notice, 0, wx.RIGHT, dip(CLEANUP_RIGHT))
            report = CleanupReportList(section, self, key, title)
            self.reports[key] = report
            layout.Add(report, 1, wx.EXPAND | wx.TOP, dip(14))

        protection = wx.Panel(sections)
        protection.SetBackgroundColour("#FFFFFF")
        sections.InsertPage(2, protection, "文件保护")
        self.protection_layout = protection_layout = wx.BoxSizer(wx.VERTICAL)
        protection.SetSizer(protection_layout)
        protection_header = wx.BoxSizer(wx.HORIZONTAL)
        protection_header.SetMinSize(dip((-1, CONTROL_HEIGHT)))
        title = DeskLabel(protection, label="内部存储")
        title.SetFont(desk_font(14, True))
        protection_header.Add(title, 0, wx.ALIGN_CENTER_VERTICAL)
        retry_icon = icon_bitmap(dip(ACTION_ICON_SIZE), GLYPHS["arrow.clockwise"], stroke="#394255")
        self.refresh_root = DeskButton(protection, label="刷新目录", kind="circle")
        self.refresh_root.icon_only = True
        self.refresh_root.SetToolTip("刷新目录")
        self.refresh_root.Bind(wx.EVT_BUTTON, lambda _: self.reload_protection())
        protection_header.Add(self.refresh_root, 0, wx.LEFT | wx.ALIGN_CENTER_VERTICAL, dip(8))
        protection_header.AddStretchSpacer()
        self.protection_state_retry = DeskButton(protection, label="重试读取保护状态", kind="compact", icon=retry_icon)
        self.protection_state_retry.Bind(wx.EVT_BUTTON, lambda _: self.request_protection("state", ""))
        protection_header.Add(self.protection_state_retry, 0, wx.ALIGN_CENTER_VERTICAL)
        protection_layout.Add(protection_header, 0, wx.EXPAND | wx.RIGHT, dip(CLEANUP_RIGHT))
        protection_layout.AddSpacer(dip(8))
        self.protected = ProtectionRows(protection, self)
        protection_layout.Add(self.protected, 1, wx.EXPAND)
        self.root_spinner = wx.ActivityIndicator(self.protected, size=dip((32, 32)), name="正在读取内部存储")
        self.root_spinner.Hide()
        self.protected.Bind(wx.EVT_SIZE, self.center_spinner)
        self.protection_placeholder = placeholder = wx.Panel(protection)
        placeholder.SetBackgroundColour("#FFFFFF")
        placeholder_layout = wx.BoxSizer(wx.VERTICAL)
        placeholder.SetSizer(placeholder_layout)
        placeholder_layout.AddStretchSpacer()
        placeholder_layout.Add(wx.StaticBitmap(placeholder, bitmap=icon_bitmap(
            dip(32), GLYPHS["folder"], stroke="#77777C")), 0, wx.ALIGN_CENTER)
        self.protection_status = DeskLabel(placeholder, label="内部存储为空", style=wx.ALIGN_CENTER)
        self.protection_status.SetFont(desk_font(16, True))
        placeholder_layout.Add(self.protection_status, 0, wx.EXPAND | wx.TOP, dip(8))
        self.protection_root_retry = DeskButton(placeholder, label="重试", kind="compact", icon=retry_icon)
        self.protection_root_retry.Bind(wx.EVT_BUTTON, lambda _: self.reload_protection())
        placeholder_layout.Add(self.protection_root_retry, 0, wx.ALIGN_CENTER | wx.TOP, dip(12))
        placeholder_layout.AddStretchSpacer()
        protection_layout.Add(placeholder, 1, wx.EXPAND | wx.RIGHT, dip(CLEANUP_RIGHT))
        history = wx.Panel(sections)
        history.SetBackgroundColour("#FFFFFF")
        sections.AddPage(history, "清理历史")
        history.SetSizer(wx.BoxSizer(wx.VERTICAL))
        self.reports["history"] = CleanupReportList(history, self, "history", "清理历史")
        history.GetSizer().Add(self.reports["history"], 1, wx.EXPAND)
        settings = wx.Panel(sections)
        settings.SetBackgroundColour("#FFFFFF")
        sections.AddPage(settings, "设置")
        settings.SetSizer(wx.BoxSizer(wx.VERTICAL))
        settings_scroll = DeskScroller(settings, style=wx.VSCROLL | wx.BORDER_NONE)
        settings_scroll.SetBackgroundColour("#FFFFFF")
        settings_scroll.SetScrollRate(0, dip(12))
        settings.GetSizer().Add(settings_scroll, 1, wx.EXPAND)
        settings_body = scroll_contents(settings_scroll, CLEANUP_RIGHT)
        for attr, key, label in (("auto_scan", "autoScan", "连接后自动扫描"),
                                 ("auto_clean", "autoClean", "自动清理工具残留")):
            row = wx.BoxSizer(wx.HORIZONTAL)
            setting_label = DeskLabel(settings_scroll, label=label)
            setting_label.SetFont(desk_font(CONTROL_TEXT_SIZE))
            row.Add(setting_label, 1, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, dip(12))
            control = DeskSwitch(settings_scroll, label)
            setattr(self, attr, control)
            if key == "autoClean":
                self.auto_clean_label = setting_label
            control.Bind(wx.EVT_BUTTON, lambda _, k=key, toggle=control: self.set_auto(k, not toggle.value))
            row.Add(control, 0, wx.ALIGN_CENTER_VERTICAL)
            settings_body.Add(row, 0, wx.EXPAND | wx.BOTTOM, dip(8))
        help_text = DeskLabel(settings_scroll, label="关闭自动扫描后，自动清理暂停。应用缓存需手动清理。")
        help_text.SetFont(desk_font(CONTROL_TEXT_SIZE))
        help_text.SetForegroundColour("#747478")
        settings_body.Add(help_text, 0, wx.EXPAND)
        settings_scroll.FitInside()
        self.sections.SetSelection(0)
        self.render()

    def reset(self, token):
        if self.token != token:
            self.token = token
            self.needs_state = True
            self.busy = False
            self.data = {}
            self.last_warning = ""
            self.phase = "initial"
            self.cleaned_bytes = 0
            self.cleaned_count = 0
            self.cleaned_apps = 0
            self.protection_request = None
            self.protection_root_failed = False
            self.protection_state_failed = False
            self.cancel_root_read()
            self.protected.reset()
            self.sections.SetSelection(0)
            self.render()

    def show_section(self, index):
        if not self.busy:
            previous = self.sections.GetSelection()
            if previous != index:
                self.frame.clear_content_loading()
            self.sections.SetSelection(index)
            if index == 2:
                self.preload_root()
            self.update_controls()
            if index == 2:
                self.frame.advance_cleanup()

    def reload_protection(self):
        if self.protection_request is not None or self.busy:
            return
        self.invalidate_protection_tree()
        self.request_protection("list", "")

    def center_spinner(self, event):
        event.Skip()
        self.root_spinner.Centre()

    def cancel_root_read(self):
        if self.root_read is not None:
            self.root_read.cancel()
            self.root_read = None
        self.root_spinner.Stop()
        self.root_spinner.Hide()

    def preload_root(self):
        app = self.frame
        if (app.closing or not self.token or app.token != self.token or self.root_read is not None
                or self.busy or self.protection_request or self.protection_root_failed
                or "" in self.protected.children or app.queue or app.file_drag or app.file_picker_open
                or (app.pending and not app.pending_quiet_status)):
            return
        token = self.token
        self.root_read = app.protection_worker.submit(desk.files, token, "list", "", storage="internal")
        self.root_read.add_done_callback(lambda f: wx.CallAfter(self.finish_root, token, f))

    def finish_root(self, token, future):
        app = self.frame
        if app.closing or future is not self.root_read or token != self.token or token != app.token:
            return
        self.cancel_root_read()
        try:
            items = future.result()["items"]
        except Exception:
            # A speculative read must not interrupt another page or prevent a retry.
            if self.sections.GetSelection() == 2:
                self.protection_root_failed = True
                if self.sections.IsShownOnScreen():
                    app.toast("无法读取内部存储，请检查头显连接后重试。", True)
            self.update_protection_view()
            return
        self.protected.children[""] = items
        app.accept_file_root(token, items)
        self.protected.update_rows()
        self.update_protection_view()

    def invalidate_protection_tree(self):
        self.cancel_root_read()
        self.frame.file_refresh_needed = True
        self.protection_root_failed = False
        self.protected.reset()
        self.protected.set_rules(self.data.get("protected", []))
        self.update_protection_view()

    def update_protection_view(self):
        root = self.protected.children.get("")
        self.refresh_root.Enable(bool(self.token and not self.busy and self.root_read is None and not self.protection_request))
        self.protection_state_retry.Show(self.protection_state_failed and not self.data)
        self.protection_state_retry.Enable(bool(self.token and not self.busy))
        self.protected.Show(root != [] and not self.protection_root_failed)
        self.protection_placeholder.Show(root == [] or self.protection_root_failed)
        self.protection_status.SetLabel("无法读取内部存储" if self.protection_root_failed else "内部存储为空")
        self.protection_root_retry.Show(self.protection_root_failed)
        self.protection_root_retry.Enable(bool(self.token and not self.busy))
        self.protection_layout.Layout()
        self.protection_placeholder.Layout()
        if (self.sections.GetSelection() == 2 and self.token and root is None
                and not self.protection_root_failed and (self.root_read is not None or not self.busy)):
            self.root_spinner.Centre()
            self.root_spinner.Show()
            if not self.root_spinner.IsRunning():
                self.root_spinner.Start()
        elif self.root_spinner.IsShown():
            self.root_spinner.Stop()
            self.root_spinner.Hide()

    def primary_action(self):
        if not self.busy:
            self.run("safe" if self.phase == "summary" and self.safe_items() else "scan")

    def clear_captures(self, operation):
        if not self.ready():
            self.report_unavailable()
            return
        def done(value, error):
            if not error:
                self.invalidate_protection_tree()
            self.frame.toast(error or f"已清理 {value.get('count', 0)} 个文件", bool(error))
        self.frame.toast("正在清理头显文件…", info=True)
        self.frame.submit(lambda: getattr(desk, operation.replace("-", "_"))(self.token), done,
                          log=("截图、录屏与投屏", "清理头显媒体"))

    def safe_items(self):
        return [row for row in self.data.get("items", []) if row["safe"] and row["canClean"]]

    @staticmethod
    def cleaned_items(files, apps):
        if apps <= 0:
            return f"{files} 个文件"
        caches = f"{apps} 个应用的缓存"
        return f"{files} 个文件 · {caches}" if files > 0 else caches

    def render_overview(self):
        phase = self.phase
        safe = self.safe_items()
        caption, value, detail, label = "可用空间", "待扫描", "头显存储", "开始扫描"
        overview = "应用缓存清理后，部分内容可能需要重新下载"
        if phase == "initial" and self.data.get("total", 0) > 0:
            value = space_size(self.data["free"])
            detail = "共 " + space_size(self.data["total"])
        elif phase in ("scan", "clean"):
            removing = phase == "clean"
            caption, value, detail = "头显存储", "清理中" if removing else "扫描中", "请保持设备连接"
            overview = "正在复核并清理所选项目" if removing else "正在核对头显存储"
            label = "请稍候"
        elif phase == "summary":
            caption = "可清理空间估算"
            if not safe:
                value, label = "没有可清理项目", "重新扫描"
                detail = ("剩余可用空间：" + space_size(self.data.get("free", 0))
                          if self.data.get("total", 0) > 0 else "空间信息暂不可用")
                overview = self.data.get("cacheStatus") or ""
            else:
                value = space_size(sum(max(0, row["size"]) for row in safe))
                label = "开始清理"
                detail = f"共 {len(safe)} 项"
                overview = self.data.get("cacheStatus") or overview
        elif phase == "success":
            caption = "本次已清理"
            value = space_size(self.cleaned_bytes)
            detail = "清理完成" if self.cleaned_count or self.cleaned_apps else "未清理任何项目"
            overview = "本次清理 " + self.cleaned_items(self.cleaned_count, self.cleaned_apps)
            label = "重新扫描"
        elif phase in ("failed-scan", "failed-clean"):
            caption, value, detail, label = "头显存储", "扫描失败" if phase == "failed-scan" else "清理失败", "请重新扫描", "重新扫描"
            overview = "请检查设备连接后重试"
            if phase == "failed-clean" and self.data.get("unverified"):
                value = "结果未核实"
                overview = "未确认释放空间，请重新扫描"
        self.ring.show_value(caption, value, detail, phase if phase in ("scan", "clean") else "")
        self.summary.SetLabel(overview)
        self.summary.SetToolTip(overview)
        glyph = action_style("开始清理" if label == "开始清理" else "开始扫描")[0]
        self.scan.icon = icon_bitmap(self.scan.FromDIP(ACTION_ICON_SIZE), glyph, stroke="#FFFFFF")
        self.scan.disabled_icon = icon_bitmap(self.scan.FromDIP(ACTION_ICON_SIZE), glyph, stroke="#A5A5A8")
        self.scan.SetLabel(label)
        self.ring.GetParent().Layout()

    def report_unavailable(self):
        if not self.token or self.token != self.frame.token:
            self.frame.toast("请先连接头显。", True)
        else:
            self.frame.toast("头显正在处理任务，请稍后重试。", info=True)

    def ready(self):
        app = self.frame
        return bool(self.token and self.token == app.token and not self.busy and not app.pending and not app.queue
                    and not app.closing and not app.file_thumb_pending)

    def update_controls(self, event=None):
        enabled = bool(self.token and not self.busy)
        self.scan.Enable(enabled)
        for index, button in enumerate(self.navigation):
            active = self.sections.GetSelection() == index
            button.Enable(not self.busy and (index in (0, 2) or bool(self.data)))
            glyph = GLYPHS[self.navigation_items[index][1]]
            button.SetBackgroundColour("#087BFF" if active else "#EFEFF0")
            button.SetForegroundColour("#FFFFFF" if active else "#282828")
            button.icon = icon_bitmap(button.FromDIP(ACTION_ICON_SIZE), glyph, stroke="#FFFFFF" if active else "#394255")
            button.disabled_icon = icon_bitmap(button.FromDIP(ACTION_ICON_SIZE), glyph, stroke="#A5A5A8")
            button.set_selected(active)
        self.navigation_bar.Show(self.navigation[0], self.sections.GetSelection() != 0)
        self.update_protection_view()
        self.sections.GetParent().Layout()
        for report in self.reports.values():
            report.Enable(enabled)
            if report.GetParent() is self.sections.GetCurrentPage():
                report.display()
        self.auto_scan.Enable(enabled and bool(self.data))
        self.auto_clean.Enable(enabled and bool(self.data.get("autoScan")))
        self.auto_clean_label.Enable(bool(self.data.get("autoScan")))

    def render(self):
        self.render_overview()
        cumulative_bytes = space_size(self.data.get("totalCleanedBytes", 0))
        cumulative_items = self.cleaned_items(self.data.get("totalCleanedCount", 0),
                                              self.data.get("totalCleanedApps", 0))
        self.cumulative.SetLabel(f"累计清理 {cumulative_bytes} · {cumulative_items}")
        self.auto_scan.SetValue(bool(self.data.get("autoScan")))
        self.auto_clean.SetValue(bool(self.data.get("autoScan") and self.data.get("autoClean")))
        self.protected.set_rules(self.data.get("protected", []))
        self.update_controls()

    def run(self, action, argument=""):
        app = self.frame
        local_lock = action in ("protect", "unprotect")
        during_poll = local_lock and app.pending and app.pending_quiet_status
        if not self.ready() and not (during_poll and self.token and self.token == app.token
                                    and not self.busy and not app.queue and not app.closing):
            self.report_unavailable()
            return False
        token = self.token
        if action == "state":
            self.needs_state = False
            self.protection_state_failed = False
        transition = "clean" if action in ("clean", "safe") else action
        rings = transition in ("scan", "clean")
        started = monotonic()
        if rings:
            self.phase = transition
            self.sections.SetSelection(0)
            self.render_overview()
        self.busy = True
        self.update_controls()

        def complete(result, error):
            if app.closing or token != self.token or token != app.token:
                return
            self.busy = False
            if transition == "clean" and not error:
                count = result.get("cleanedCount") if isinstance(result, dict) else None
                size = result.get("cleanedBytes") if isinstance(result, dict) else None
                apps = result.get("cleanedApps", 0) if isinstance(result, dict) else None
                if (type(count) is not int or type(size) is not int or type(apps) is not int
                        or count < 0 or size < 0 or apps < 0 or (count == 0 and apps == 0 and size != 0)):
                    error = "无法核对本次清理结果，请重新扫描。"
            if error:
                if action == "state":
                    self.protection_state_failed = True
                if rings:
                    self.phase = "failed-" + transition
                if action in ("clean", "safe", "restore", "purge"):
                    self.needs_state = True
                self.render()
                if action != "auto" or (app.book.GetSelection() == SPACE_PAGE
                                        and app.space_tabs.GetSelection() == CLEANUP_TAB):
                    app.toast(error, True)
                return
            self.needs_state = False
            self.data = result
            if action in ("protect", "unprotect"):
                rules = {desk.cleanup.normalized(p) for p in result.get("protected", [])}
                if (desk.cleanup.normalized(argument) in rules) == (action == "protect"):
                    self.protected.animate_lock(argument, action == "protect")
            if action in ("clean", "safe", "restore"):
                self.invalidate_protection_tree()
            if result.get("cleanedApps", 0) > 0:
                app.apps_token = ""
            if transition == "scan":
                self.phase = "summary"
            elif transition == "clean":
                self.phase = "failed-clean" if result.get("unverified") else "success"
                self.cleaned_bytes = result.get("cleanedBytes", 0)
                self.cleaned_count = result.get("cleanedCount", 0)
                self.cleaned_apps = result.get("cleanedApps", 0)
            self.render()
            warning = result.get("warning", "")
            fresh_warning = warning if warning != self.last_warning else ""
            message = result.get("message", "") if action != "state" else ""
            self.last_warning = warning
            feedback = "\n".join(text for text in (message, fresh_warning) if text)
            if feedback:
                app.toast(feedback, bool(fresh_warning))

        def done(result, error):
            remaining = 1000 - int((monotonic() - started) * 1000) if transition == "clean" else 0
            if remaining > 0 and not app.closing:
                def after_animation():
                    complete(result, error)
                    if not app.closing:
                        app.start(quiet=True)
                wx.CallLater(remaining, after_animation)
            else:
                complete(result, error)

        if during_poll:
            # Keep the poll's future intact. The rule belongs to the captured device key.
            def saved(future):
                if app.closing:
                    return
                try:
                    result = future.result()
                except Exception:
                    done(None, "无法保存文件保护设置，请检查电脑可用空间。")
                else:
                    done(result, "")
                app.advance()

            pending = app.protection_worker.submit(events.execute, "空间管理", "管理头显空间",
                                                   desk.clean, token, action, argument)
            pending.add_done_callback(lambda f: wx.CallAfter(saved, f))
            return True
        app.submit(lambda: desk.clean(token, action, argument), done,
                   log=None if action in ("state", "auto") else ("空间管理", "管理头显空间"),
                   refresh_status=action not in ("state", "protect", "unprotect"))
        return True

    def confirm(self, action, argument, title, message, label):
        app = self.frame
        if not self.ready():
            self.report_unavailable()
            self.render()
            return
        app.poll.Stop()
        with wx.MessageDialog(app, message, title, wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING) as dialog:
            dialog.SetYesNoLabels(label, "取消")
            if dialog.ShowModal() == wx.ID_YES and self.run(action, argument):
                return
        self.render()
        app.advance()

    def row_action(self, action, item):
        key = "items" if action == "clean" else "trash"
        if not any(entry is item for entry in self.data.get(key, ())):
            return
        if action == "clean" and item["canClean"]:
            if item["kind"] == "应用缓存":
                policy = "将清理该应用的缓存。应用可能需要重新下载缓存内容。"
            elif item["safe"]:
                policy = "该过期临时组件有本机记录且已通过校验，将直接移除。"
            else:
                policy = "先备份到电脑回收站，再从头显移除。"
            message = f"{item['path']}\n\n{item['reason']}\n\n{policy}"
            self.confirm(action, item["id"], "清理所选项目", message, "清理" if item["safe"] else "备份并清理")
        elif action == "purge":
            message = f"{item['path']}\n\n将永久删除电脑回收站中的备份，删除后无法恢复。"
            self.confirm(action, item["id"], "永久删除备份", message, "永久删除")
        elif action == "restore":
            self.run(action, item["id"])

    def set_auto(self, action, enabled):
        if enabled and (action == "autoClean" or (action == "autoScan" and self.data.get("autoClean"))):
            message = ("重新开启扫描会恢复工具残留自动清理。应用缓存需手动清理。" if action == "autoScan"
                       else "仅在连接后自动扫描开启时生效。直接移除有本机记录且校验相符的本工具过期临时组件。应用缓存需手动清理。")
            self.confirm(action, "1", "开启自动清理", message, "开启自动清理")
        elif not self.run(action, "1" if enabled else "0"):
            self.render()

    def request_protection(self, action, path):
        app = self.frame
        if app.closing:
            return
        if not self.token or self.token != app.token:
            app.toast("请先连接头显。", True)
            return
        busy = (self.busy or app.queue or app.file_drag or app.file_picker_open
                or (app.pending and not app.pending_quiet_status))
        opening = action == "list" and not path
        if self.protection_request or (busy and not opening):
            app.toast("头显正在处理任务，请稍后重试。", info=True)
            return
        if action in ("protect", "unprotect") and not self.data:
            self.needs_state = True
            app.advance()
            app.toast("正在读取保护设置，请稍后重试。", info=True)
            return
        if action in ("protect", "unprotect") and app.pending and app.pending_quiet_status:
            self.run(action, path)
            return
        self.protection_request = (action, path)
        if opening and busy:
            app.toast("当前任务完成后将读取头显文件。", info=True)
        if not app.pending:
            app.advance()

    def advance_protection(self):
        if self.protection_request is None:
            return False
        (action, path), self.protection_request = self.protection_request, None
        if action != "list":
            return self.run(action, path)
        app = self.frame
        token = self.token
        self.busy = True
        self.update_controls()

        def done(result, error):
            if token != self.token or token != app.token:
                return
            self.busy = False
            if error:
                if not path:
                    self.protection_root_failed = True
                self.update_controls()
                app.toast(error, True)
                return
            self.protected.children[path] = result["items"]
            self.protected.expanded.add(path)
            self.protected.update_rows()
            if not path:
                self.protection_root_failed = False
                app.accept_file_root(token, result["items"])
            self.update_controls()

        app.submit(lambda: desk.files(token, "tree" if path else "list", path, storage="internal"), done,
                   refresh_status=False, loading="protection")
        return True


def protection_lock_frame(progress):
    # progress 0 is closed; 1 is open. Raise first, then turn around the left hinge.
    progress = max(0.0, min(1.0, progress))
    ease = lambda x: x * x * (3 - 2 * x)
    lift = 2 * ease(min(progress / 0.3, 1))
    turn = ease(max(0, (progress - 0.3) / 0.7))
    scale = 1 - 1.8 * turn
    def point(x, y):
        return f"{10 + (x - 10) * scale:.3f} {y - lift:.3f}"
    path = (f"M 9 12 H 22 V 21 H 9 Z M 10 12 L {point(10, 12)} L {point(10, 7)} "
            f"C {point(10, 2)} {point(20, 2)} {point(20, 7)} "
            f"L {10 + 10 * scale:.3f} {12 - lift - 2 * turn:.3f} M 15.5 15 V 18")
    start, end = (8, 123, 255), (89, 92, 97)
    colour = "#" + "".join(f"{round(a + (b - a) * progress):02X}" for a, b in zip(start, end))
    return path, colour


class ProtectionRows(wx.VListBox):
    def __init__(self, parent, cleanup):
        super().__init__(parent, style=wx.BORDER_NONE)
        self.cleanup = cleanup
        self.SetName("头显内部存储保护列表，回车展开或收起目录，空格切换保护")
        self.SetBackgroundColour("#FFFFFF")
        self.SetFont(desk_font(14))
        dip = self.FromDIP
        self.icons = {key: icon_bitmap(dip(size), GLYPHS[glyph], stroke=colour) for key, (glyph, size, colour) in {
            "dir": ("folder", 22, "#087BFF"), "file": ("doc", 22, "#77777C"),
            "expanded": ("chevron.down", 16, "#394255"),
            "unlocked": ("lock.open", 18, "#595C61"), "locked": ("lock", 18, "#087BFF"),
            "inherited": ("lock", 18, "#087BFF"), "unavailable": ("lock.open", 18, "#A5A5A8"),
        }.items()}
        self.icons["collapsed"] = wx.Bitmap(self.icons["expanded"].ConvertToImage().Rotate90(False))
        self.lock_frames = {}
        self.lock_animations = {}
        self.lock_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self.tick_locks, self.lock_timer)
        self.reset()
        self.Bind(wx.EVT_LEFT_DOWN, self.press)
        self.Bind(wx.EVT_LEFT_UP, self.release)
        self.Bind(wx.EVT_KEY_DOWN, self.key)
        self.Bind(wx.EVT_ENTER_WINDOW, self.motion)
        self.Bind(wx.EVT_MOTION, self.motion)
        self.Bind(wx.EVT_LEAVE_WINDOW, self.leave)
        self.Bind(wx.EVT_MOUSEWHEEL, self.leave)
        self.Bind(wx.EVT_SCROLLWIN, self.leave)
        bind_hand_cursor(self, lambda point: self.target(point) is not None, self.actionable_at)
        self.overlay_bar = row_scrollbar(self)

    def reset(self):
        self.lock_timer.Stop()
        self.lock_animations.clear()
        self.children = {}
        self.expanded = set()
        self.rows = []
        self.pressed = None
        self.hover_target = None
        self.rules = {}
        self.SetItemCount(0)
        self.UnsetToolTip()

    def animate_lock(self, path, locked):
        self.lock_animations[desk.cleanup.normalized(path)] = (monotonic(), locked)
        if not self.lock_timer.IsRunning():
            self.lock_timer.Start(33)
        self.Refresh(False)

    def tick_locks(self, event):
        now = monotonic()
        self.lock_animations = {key: value for key, value in self.lock_animations.items()
                                if now - value[0] < 0.2}
        if not self.lock_animations:
            self.lock_timer.Stop()
        self.Refresh(False)

    def set_rules(self, rules):
        self.rules = {}
        for path in rules:
            self.rules.setdefault(desk.cleanup.normalized(path), path)
        self.Refresh()

    def update_rows(self):
        selection = self.GetSelection()
        previous = self.rows[selection][0] if 0 <= selection < len(self.rows) else None
        self.rows = []
        self.hover_target = None
        groups = [(iter(self.children.get("", ())), "", 0)]
        while groups:
            entries, prefix, depth = groups[-1]
            entry = next(entries, None)
            if entry is None:
                groups.pop()
                continue
            path = prefix + entry["name"]
            self.rows.append((path, entry, depth))
            if path in self.expanded:
                groups.append((iter(self.children[path]), path + "/", depth + 1))
        self.SetItemCount(len(self.rows))
        if previous is not None:
            self.SetSelection(next((i for i, row in enumerate(self.rows) if row[0] == previous), wx.NOT_FOUND))
        self.Refresh()

    def protection(self, path):
        key = desk.cleanup.normalized(path)
        parent = key.rpartition("/")[0]
        while parent:
            if parent in self.rules:
                return "inherited", self.rules[parent]
            parent = parent.rpartition("/")[0]
        return ("locked", self.rules[key]) if key in self.rules else ("unlocked", path)

    def OnMeasureItem(self, index):
        return self.FromDIP(32)

    def lock_box(self, rect):
        size = self.FromDIP(28)
        return wx.Rect(rect.Right + 1 - self.FromDIP(CLEANUP_RIGHT) - size,
                       rect.y + (rect.height - size) // 2, size, size)

    def OnDrawBackground(self, dc, rect, index):
        hovered = (self.hover_target is not None and 0 <= index < len(self.rows)
                   and self.hover_target[0] == self.rows[index][0]
                   and self.IsEnabled() and self.cleanup.ready())
        dc.SetBrush(wx.Brush("#E1EAFF" if self.IsSelected(index) else "#EFF5FF" if hovered else "#FFFFFF"))
        dc.SetPen(wx.TRANSPARENT_PEN)
        dc.DrawRectangle(rect)

    def OnDrawItem(self, dc, rect, index):
        if not 0 <= index < len(self.rows):
            return
        path, entry, depth = self.rows[index]
        dip = self.FromDIP
        box = self.lock_box(rect)
        x = min(rect.x + dip(min(depth, 12) * 16), max(rect.x, box.x - dip(76)))
        if entry["dir"]:
            arrow = self.icons["expanded" if path in self.expanded else "collapsed"]
            dc.DrawBitmap(arrow, x, rect.y + (rect.height - arrow.Height) // 2, True)
        icon = self.icons["dir" if entry["dir"] else "file"]
        dc.DrawBitmap(icon, x + dip(24), rect.y + (rect.height - icon.Height) // 2, True)
        state, _ = self.protection(path)
        if state == "unlocked" and (not self.cleanup.data or not self.can_protect(path)):
            state = "unavailable"
        if (self.hover_target == (path, True) and state in ("locked", "unlocked")
                and self.cleanup.data and self.IsEnabled() and self.cleanup.ready()):
            dc.SetPen(wx.TRANSPARENT_PEN)
            dc.SetBrush(wx.Brush(action_surface("#FFFFFF", True, self.pressed == (path, True))))
            dc.DrawRoundedRectangle(box.x, box.y, box.width, box.height, dip(6))
        if state in ("locked", "unlocked", "inherited"):
            animation = self.lock_animations.get(desk.cleanup.normalized(path))
            progress = 0.0 if state in ("locked", "inherited") else 1.0
            if animation:
                started, locked = animation
                elapsed = min(1.0, max(0.0, (monotonic() - started) / 0.2))
                progress = 1 - elapsed if locked else elapsed
            frame = round(progress * 12)
            if frame not in self.lock_frames:
                shape, colour = protection_lock_frame(frame / 12)
                self.lock_frames[frame] = icon_bitmap(dip(ROW_ICON_SIZE), shape, stroke=colour)
            lock = self.lock_frames[frame]
        else:
            lock = self.icons[state]
        offset = round(dip(26) / 10 * (1 - progress)) if state in ("locked", "unlocked", "inherited") else 0
        dc.DrawBitmap(lock, box.x + (box.width - lock.Width) // 2 - offset, box.y + (box.height - lock.Height) // 2, True)
        dc.SetFont(self.GetFont())
        dc.SetTextForeground("#282828")
        start = x + dip(54)
        name = wx.Control.Ellipsize(entry["name"], dc, wx.ELLIPSIZE_MIDDLE, max(1, box.x - start - dip(8)))
        draw_text(dc, name, start, rect.y + (rect.height - dc.GetCharHeight()) // 2)
        dc.SetPen(wx.Pen("#E6E6E6"))
        dc.DrawLine(rect.x, rect.Bottom, box.Right + 1, rect.Bottom)

    def target(self, position):
        if not 0 <= position.x < self.ClientSize.width - self.FromDIP(CLEANUP_RIGHT):
            return None
        index = self.VirtualHitTest(position.y)
        if not 0 <= index < len(self.rows):
            return None
        return self.rows[index][0], self.lock_box(self.GetItemRect(index)).Contains(position)

    def press(self, event):
        self.pressed = self.target(event.Position)
        if self.pressed:
            self.Refresh()
        event.Skip()

    def actionable_at(self, point):
        target = self.target(point)
        if target is None or (not self.cleanup.ready() and not self.cleanup.frame.pending_quiet_status):
            return False
        path, lock = target
        if not lock:
            return True
        state, _ = self.protection(path)
        return bool(self.cleanup.data) and (state == "locked" or state == "unlocked" and self.can_protect(path))

    def release(self, event):
        target = self.target(event.Position)
        if target and target == self.pressed:
            self.activate(*target)
        if self.pressed:
            self.Refresh()
        self.pressed = None
        event.Skip()

    def key(self, event):
        index = self.GetSelection()
        code = event.GetKeyCode()
        if 0 <= index < len(self.rows) and code in (wx.WXK_SPACE, wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
            if not event.IsAutoRepeat():
                self.activate(self.rows[index][0], code == wx.WXK_SPACE)
        else:
            event.Skip()

    def motion(self, event):
        target = self.target(event.Position)
        hovered = target if self.actionable_at(event.Position) else None
        if hovered != self.hover_target:
            self.hover_target = hovered
            self.Refresh()
        hint = ""
        if target and target[1]:
            state, path = self.protection(target[0])
            hint = {"unlocked": "添加保护", "locked": "解除保护",
                    "inherited": f"由上级目录保护：{path}"}[state]
            if state == "unlocked" and not self.can_protect(path):
                hint = "此路径无法设置保护"
        tip = self.GetToolTip()
        if hint != (tip.GetTip() if tip else ""):
            if hint:
                self.SetToolTip(hint)
            else:
                self.UnsetToolTip()
        event.Skip()

    def leave(self, event):
        if self.hover_target is not None:
            self.hover_target = None
            self.Refresh()
        self.UnsetToolTip()
        event.Skip()

    @staticmethod
    def can_protect(path):
        return "\\" not in path and all(ord(char) >= 32 for char in path)

    def activate(self, path, toggle_lock):
        if toggle_lock:
            state, rule = self.protection(path)
            if state == "inherited":
                self.cleanup.frame.toast(f"此项目受上级目录“{rule}”保护。", info=True)
            elif state == "unlocked" and not self.can_protect(rule):
                self.cleanup.frame.toast("此路径无法设置保护。", True)
            else:
                self.cleanup.request_protection("unprotect" if state == "locked" else "protect", rule)
        elif path in self.expanded:
            self.expanded.remove(path)
            self.update_rows()
        elif path in self.children:
            self.expanded.add(path)
            self.update_rows()
        elif any(row_path == path and entry["dir"] for row_path, entry, _ in self.rows):
            self.cleanup.request_protection("list", path)


class FileInteraction:
    def bind_pointer_events(self):
        self.hovered_item = wx.NOT_FOUND
        self.hovered_action = ""
        self.Bind(wx.EVT_ENTER_WINDOW, self.motion)
        self.Bind(wx.EVT_MOTION, self.motion)
        self.Bind(wx.EVT_LEAVE_WINDOW, self.clear_action_hint)
        self.Bind(wx.EVT_MOUSEWHEEL, self.clear_action_hint)
        self.Bind(wx.EVT_SCROLLWIN, self.clear_action_hint)
        bind_hand_cursor(self, lambda point: self.target(point)[0] != wx.NOT_FOUND,
                         lambda _: self.frame.file_actions_ready())

    def item_fill(self, index, selected, resting):
        if self.frame.file_multi_mode is True:
            selected = self.frame.file_items[index]["name"] in self.frame.file_selected_names
        if selected or self.highlight == index:
            return "#E1EAFF"
        return "#EFF5FF" if self.hovered_item == index and self.frame.file_actions_ready() else resting

    def draw_file_check(self, dc, item, x, y):
        selected = item["name"] in self.frame.file_selected_names
        dip = self.FromDIP
        dc.SetPen(wx.Pen("#0657FF" if selected else "#9C9CA2", dip(1)))
        dc.SetBrush(wx.Brush("#0657FF" if selected else "#FFFFFF"))
        dc.DrawRoundedRectangle(x, y, dip(20), dip(20), dip(4))
        if selected:
            dc.DrawBitmap(self.file_checkmark, x + dip(3), y + dip(3), True)

    def show_menu(self, event):
        point = event.GetPosition()
        index = self.GetSelection() if point == wx.DefaultPosition else self.target(self.ScreenToClient(point))[0]
        self.popup_actions(index)

    def popup_actions(self, index, position=wx.DefaultPosition):
        frame = self.frame
        if frame.file_multi_mode is True:
            return
        if frame.file_list is not self or not 0 <= index < len(frame.file_items) or frame.closing:
            return
        if not frame.file_ready or not frame.token or frame.token != frame.file_token:
            frame.toast("请先连接头显并刷新文件列表。", info=True)
            return
        item = frame.file_items[index]
        context = frame.file_context()
        if self.GetSelection() != index:
            self.SetSelection(index)
        labels = []
        if item["dir"]:
            labels.append(("打开", "folder"))
        elif Path(item["name"]).suffix.lower() in MEDIA_TYPES:
            labels.append(("预览", "eye"))
        labels.extend((("下载为 ZIP" if item["dir"] else "下载", "arrow.down"),
                       ("复制", "doc.on.doc"), ("移动", "folder.move"),
                       ("详情", "info.circle"), ("删除", "trash")))
        menu = wx.Menu()
        frame.poll.Stop()
        try:
            choices = {}
            for label, glyph in labels:
                option = menu.Append(wx.ID_ANY, label)
                option.SetBitmap(icon_bitmap(self.FromDIP(ACTION_ICON_SIZE), GLYPHS[glyph],
                                             stroke="#B32D36" if label == "删除" else "#394255"))
                choices[option.GetId()] = label
            choice = choices.get(self.GetPopupMenuSelectionFromUser(menu, position))
        finally:
            menu.Destroy()
            if not frame.closing and not frame.pending:
                frame.schedule_refresh()
        if not choice:
            return

        def perform():
            if frame.closing:
                return
            if (frame.book.GetSelection() != FILES_PAGE or frame.file_list is not self
                    or frame.file_context() != context or index >= len(frame.file_items)
                    or frame.file_items[index] is not item):
                frame.toast("文件列表已变化，请重新选择。", info=True)
                return
            if not frame.file_actions_ready() and choice != "打开":
                frame.toast("当前任务尚未完成，请稍后重试。", info=True)
                return
            self.run(index, "下载" if choice == "下载为 ZIP" else choice)

        if frame.pending and frame.pending_quiet_status and choice != "打开":
            frame.pending.add_done_callback(lambda _: wx.CallAfter(perform))
        else:
            perform()

    def SetItemBackgroundColour(self, index, colour):
        self.highlight = index if colour == "#E1EAFF" else wx.NOT_FOUND
        self.Refresh()

    def press(self, event):
        self.origin = event.Position
        self.pressed = self.target(self.origin)
        self.pressed_item = self.frame.file_items[self.pressed[0]] if self.pressed[0] >= 0 else None
        self.Refresh()
        event.Skip()

    def release(self, event):
        pressed, self.pressed = self.pressed, wx.NOT_FOUND
        self.origin = None
        event.Skip()
        self.Refresh()
        if (pressed == self.target(event.Position) and 0 <= pressed[0] < len(self.frame.file_items)
                and self.frame.file_items[pressed[0]] is self.pressed_item):
            if self.frame.file_multi_mode is True:
                self.frame.toggle_file_selection(pressed[0])
            elif pressed[1]:
                self.run(*pressed)

    def clear_action_hint(self, event=None):
        if self.hovered_item != wx.NOT_FOUND:
            self.hovered_item = wx.NOT_FOUND
            self.hovered_action = ""
            self.Refresh()
        self.UnsetToolTip()
        if event:
            event.Skip()

    def motion(self, event):
        index, action = self.target(event.Position)
        if not self.frame.file_actions_ready():
            index, action = wx.NOT_FOUND, ""
        if (self.hovered_item, self.hovered_action) != (index, action):
            self.hovered_item, self.hovered_action = index, action
            self.Refresh()
        label = action
        if label == "下载" and self.frame.file_items[index]["dir"]:
            label = "下载文件夹 ZIP"
        current = self.GetToolTip()
        if label != (current.GetTip() if current else ""):
            if label:
                self.SetToolTip(label)
            else:
                self.UnsetToolTip()
        if self.frame.file_multi_mode is not True and event.Dragging() and event.LeftIsDown() and self.origin and self.pressed != wx.NOT_FOUND:
            index, label = self.pressed
            if not label and index >= 0 and abs(event.X-self.origin.x)+abs(event.Y-self.origin.y) > self.FromDIP(6):
                self.origin = None
                self.pressed = wx.NOT_FOUND
                self.clear_action_hint()
                if self.HasCapture():
                    self.ReleaseMouse()
                if index < len(self.frame.file_items) and self.frame.file_items[index] is self.pressed_item:
                    self.frame.drag_file(self, index)
                return
        event.Skip()

    def key(self, event):
        if event.KeyCode in (wx.WXK_UP, wx.WXK_DOWN, wx.WXK_PAGEUP, wx.WXK_PAGEDOWN,
                             wx.WXK_HOME, wx.WXK_END):
            self.clear_action_hint()
        if self.frame.file_multi_mode is True:
            if event.ControlDown() and event.KeyCode == ord("A"):
                self.frame.select_all_files()
            elif event.KeyCode in (wx.WXK_SPACE, wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
                self.frame.toggle_file_selection(self.GetSelection())
            elif event.KeyCode == wx.WXK_DELETE:
                self.frame.batch_file_change("batch-delete")
            elif event.ControlDown() and event.KeyCode == ord("D"):
                self.frame.batch_file_change("batch-download")
            else:
                event.Skip()
            return
        shortcuts = {wx.WXK_RETURN:"打开", wx.WXK_NUMPAD_ENTER:"打开", wx.WXK_DELETE:"删除"}
        if event.ControlDown():
            shortcuts.update({ord("M"): "移动", ord("D"): "下载", ord("C"): "复制"})
        if event.AltDown():
            shortcuts[wx.WXK_RETURN] = "详情"
        if event.KeyCode in shortcuts:
            self.run(self.GetSelection(), shortcuts[event.KeyCode])
        else:
            event.Skip()

    def activate(self, event):
        if self.frame.file_multi_mode is True:
            return
        index, label = self.target(event.Position)
        if not label:
            self.run(index, "打开")

    def run(self, index, label):
        frame = self.frame
        if frame.file_multi_mode is True:
            return
        if frame.closing or frame.file_list is not self or not 0 <= index < len(frame.file_items):
            return
        item = frame.file_items[index]
        if label == "打开" and item["dir"]:
            if (frame.token and frame.file_token == frame.token and
                    (not frame.pending or frame.pending_quiet_status is True or frame.pending is frame.file_request)):
                self.SetSelection(index)
                frame.load_files(frame.child_file_path(item["name"]))
            return
        if not frame.file_actions_ready():
            return
        self.SetSelection(index)
        {"打开":frame.preview_file, "预览":frame.preview_file, "下载":frame.download_file,
         "复制":frame.pick_copy_folder, "移动":frame.pick_move_folder,
         "详情":frame.show_file_details, "删除":frame.delete_file}[label](None)


class FileRows(FileInteraction, wx.VListBox):
    """Virtual rows keep large directories scrollable without a window per file."""
    def __init__(self, parent, frame):
        super().__init__(parent, style=wx.BORDER_NONE)
        self.frame = frame
        self.highlight = self.pressed = wx.NOT_FOUND
        self.origin = None
        self.SetBackgroundColour("#FFFFFF")
        self.SetFont(desk_font(14))
        self.folder = icon_bitmap(self.FromDIP(22), GLYPHS["folder"], stroke="#087BFF")
        self.document = icon_bitmap(self.FromDIP(22), GLYPHS["doc"], stroke="#77777C")
        self.photo = icon_bitmap(self.FromDIP(22), GLYPHS["photo"], stroke="#77777C")
        self.video = icon_bitmap(self.FromDIP(22), GLYPHS["video"], stroke="#77777C")
        self.file_checkmark = icon_bitmap(self.FromDIP(14), GLYPHS["checkmark"], stroke="#FFFFFF")
        self.action_icons = {}
        for label in ("下载", "复制", "移动", "详情", "删除"):
            path, danger = action_style(label)
            self.action_icons[label] = icon_bitmap(self.FromDIP(ACTION_ICON_SIZE), path, stroke="#FF3B30" if danger else "#282828")
        self.Bind(wx.EVT_LEFT_DOWN, self.press)
        self.Bind(wx.EVT_LEFT_UP, self.release)
        self.bind_pointer_events()
        self.Bind(wx.EVT_LEFT_DCLICK, self.activate)
        self.Bind(wx.EVT_KEY_DOWN, self.key)
        self.Bind(wx.EVT_LISTBOX, frame.update_file_actions)
        self.Bind(wx.EVT_CONTEXT_MENU, self.show_menu)
        self.overlay_bar = row_scrollbar(self)

    def OnMeasureItem(self, index):
        return self.FromDIP(52)

    def HitTest(self, point):
        return self.VirtualHitTest(point[1]), 0

    def controls(self, item, rect):
        if self.frame.file_multi_mode is True or self.frame.file_ready is False:
            return
        for i, label in enumerate(self.action_icons):
            x = rect.Right + 1 - self.FromDIP(CONTENT_RIGHT - ACTION_GAP + (len(self.action_icons) - i) * (CONTROL_HEIGHT + ACTION_GAP))
            y = rect.y + (rect.height - self.FromDIP(32)) // 2
            yield label, wx.Rect(x, y, *self.FromDIP((32, 32)))

    def OnDrawBackground(self, dc, rect, index):
        dc.SetBrush(wx.Brush(self.item_fill(index, self.IsSelected(index), "#FFFFFF")))
        dc.SetPen(wx.TRANSPARENT_PEN)
        dc.DrawRectangle(rect)

    def OnDrawItem(self, dc, rect, index):
        if index >= len(self.frame.file_items):
            return
        item = self.frame.file_items[index]
        dip = self.FromDIP
        dc.SetFont(self.GetFont())
        dc.SetTextForeground("#282828")
        controls = list(self.controls(item, rect))
        background = self.item_fill(index, self.IsSelected(index), "#FFFFFF")
        for label, box in controls:
            hovered = (self.hovered_item, self.hovered_action) == (index, label) and self.frame.file_actions_ready()
            base = "#FDE9E9" if label == "删除" else "#EFEFF0"
            pressed = self.pressed == (index, label)
            edge = dip(1)
            layers = ((0, 0, box.width, box.height, box.height / 2, action_border(base, hovered, pressed)),
                      (edge, edge, box.width - 2*edge, box.height - 2*edge, box.height / 2 - edge,
                       action_surface(base, hovered, pressed)))
            dc.DrawBitmap(rounded_bitmap(box.width, box.height, background, layers), box.x, box.y)
            icon = self.action_icons[label]
            dc.DrawBitmap(icon, box.x + (box.width - icon.Width) // 2,
                          box.y + (box.height - icon.Height) // 2, True)
        suffix = Path(item["name"]).suffix.lower()
        icon = self.document
        if item["dir"]:
            icon = self.folder
        elif suffix in IMAGE_TYPES:
            icon = self.photo
        elif suffix in VIDEO_TYPES:
            icon = self.video
        offset = 0
        if self.frame.file_multi_mode is True:
            self.draw_file_check(dc, item, dip(4), rect.y+(rect.height-dip(20))//2)
            offset = dip(30)
        dc.DrawBitmap(icon, dip(4)+offset, rect.y+(rect.height-icon.Height)//2, True)
        end = controls[0][1].x - dip(10) if controls else rect.Right - dip(CONTENT_RIGHT + 10)
        if not item["dir"] and item["size"] >= 0:
            size = space_size(item["size"])
            width = dc.GetTextExtent(size)[0]
            dc.SetTextForeground("#747478")
            draw_text(dc, size, end-width, rect.y+(rect.height-dc.GetCharHeight())//2)
            end -= width + dip(10)
        dc.SetTextForeground("#282828")
        name = wx.Control.Ellipsize(item["name"], dc, wx.ELLIPSIZE_MIDDLE, max(1, end-dip(40)-offset))
        draw_text(dc, name, dip(40)+offset, rect.y+(rect.height-dc.GetCharHeight())//2)
        dc.SetPen(wx.Pen("#E6E6E6"))
        dc.DrawLine(rect.x, rect.Bottom, rect.Right + 1 - dip(CONTENT_RIGHT), rect.Bottom)

    def target(self, point):
        if not 0 <= point.x < self.ClientSize.width - self.FromDIP(CONTENT_RIGHT):
            return wx.NOT_FOUND, ""
        index = self.VirtualHitTest(point.y)
        if not 0 <= index < len(self.frame.file_items):
            return wx.NOT_FOUND, ""
        for label, box in self.controls(self.frame.file_items[index], self.GetItemRect(index)):
            if box.Contains(point):
                return index, label
        return index, ""

class FileGrid(FileInteraction, DeskScroller):
    """Paint only visible tiles. Match the Mac adaptive grid in device-independent units."""
    def __init__(self, parent, frame):
        super().__init__(parent, style=wx.VSCROLL | wx.BORDER_NONE | wx.WANTS_CHARS)
        self.frame = frame
        self.selection = self.highlight = self.pressed = wx.NOT_FOUND
        self.origin = None
        self.thumbs = {}
        self.SetBackgroundStyle(wx.BG_STYLE_PAINT)
        self.SetBackgroundColour("#FFFFFF")
        self.SetFont(desk_font(CONTROL_TEXT_SIZE))
        self.layout_tiles()
        self.SetScrollRate(0, self.FromDIP(10))
        self.icons = {key: icon_bitmap(self.FromDIP(44), GLYPHS[key],
                                        stroke="#087BFF" if key == "folder" else "#77777C")
                      for key in ("folder", "doc", "video", "photo")}
        self.more = artwork_bitmap("ellipsis.circle.svg", self.FromDIP(18))
        self.play = icon_bitmap(self.FromDIP(28), GLYPHS["play.circle.fill"], circle="#49494D")
        self.file_checkmark = icon_bitmap(self.FromDIP(14), GLYPHS["checkmark"], stroke="#FFFFFF")
        self.Bind(wx.EVT_SIZE, self.resize)
        self.Bind(wx.EVT_PAINT, self.paint)
        self.Bind(wx.EVT_LEFT_DOWN, self.press)
        self.Bind(wx.EVT_LEFT_UP, self.release)
        self.bind_pointer_events()
        self.Bind(wx.EVT_LEFT_DCLICK, self.activate)
        self.Bind(wx.EVT_KEY_DOWN, self.key)
        self.Bind(wx.EVT_CONTEXT_MENU, self.show_menu)

    def layout_tiles(self):
        dip = self.FromDIP
        width = max(1, self.ClientSize.width - dip(CONTENT_RIGHT))
        self.gap = dip(12)
        self.columns = max(1, (width + self.gap) // (dip(148) + self.gap))
        self.stride = (width + self.gap) // self.columns
        self.tile_width = max(1, self.stride - self.gap)
        self.card_inset = dip(10)
        self.preview_top, self.preview_height = dip(8), dip(100)
        self.title_top = self.preview_top + self.preview_height + dip(4)
        self.title_height = dip(28)
        self.tile_height = self.title_top + self.title_height + dip(8)
        self.pitch = self.tile_height + dip(16)
        rows = (len(self.frame.file_items) + self.columns - 1) // self.columns
        self.SetVirtualSize((1, rows * self.pitch + dip(4)))

    def resize(self, event):
        self.clear_action_hint()
        self.layout_tiles()
        self.Refresh()
        event.Skip()

    def reset(self, selected):
        self.clear_action_hint()
        self.thumbs.clear()
        self.origin = None
        self.highlight = self.pressed = wx.NOT_FOUND
        self.layout_tiles()
        self.Scroll(0, 0)
        self.SetSelection(selected)

    def GetSelection(self):
        return self.selection

    def SetSelection(self, index):
        self.selection = index
        if index >= 0:
            y = index // self.columns * self.pitch + self.FromDIP(4)
            top = self.CalcUnscrolledPosition(0, 0)[1]
            height = self.ClientSize.height
            step = self.GetScrollPixelsPerUnit()[1]
            if y < top:
                self.Scroll(0, y // step)
            elif y + self.tile_height > top + height:
                self.Scroll(0, (y + self.tile_height - height + step - 1) // step)
        self.Refresh()

    def target(self, point):
        x, y = self.CalcUnscrolledPosition(*point)
        y -= self.FromDIP(4)
        row, dy = divmod(y, self.pitch)
        col, dx = divmod(x, self.stride)
        index = row * self.columns + col
        if (not 0 <= col < self.columns or not 0 <= index < len(self.frame.file_items)
                or dx >= self.tile_width or dy >= self.tile_height):
            return wx.NOT_FOUND, ""
        menu_right = self.tile_width - self.card_inset
        menu = (self.title_top <= dy < self.title_top + self.title_height
                and menu_right - self.title_height <= dx < menu_right)
        actions_visible = (getattr(self.frame, "file_multi_mode", False) is not True
                           and getattr(self.frame, "file_ready", True) is not False)
        return index, "操作" if menu and actions_visible else ""

    def HitTest(self, point):
        return self.target(point)[0], 0

    def paint(self, event):
        dc = wx.AutoBufferedPaintDC(self)
        dc.SetBackground(wx.Brush("#FFFFFF"))
        dc.Clear()
        dc.SetFont(self.GetFont())
        dc.SetTextForeground("#282828")
        dip = self.FromDIP
        top = self.CalcUnscrolledPosition(0, 0)[1]
        first = top // self.pitch * self.columns
        end = ((top + self.ClientSize.height) // self.pitch + 1) * self.columns
        w, h = self.tile_width, self.tile_height
        menu_left = w - self.card_inset - self.title_height
        for i in range(first, min(end, len(self.frame.file_items))):
            item = self.frame.file_items[i]
            x = i % self.columns * self.stride
            y = i // self.columns * self.pitch - top + dip(4)
            fill = self.item_fill(i, i == self.selection, "#F5F5F7")
            dc.DrawBitmap(rounded_bitmap(w, h, "#FFFFFF", ((0, 0, w, h, dip(12), fill),)), x, y)
            suffix = Path(item["name"]).suffix.lower()
            kind = ("folder" if item["dir"] else "video" if suffix in VIDEO_TYPES
                    else "photo" if suffix in IMAGE_TYPES else "doc")
            bmp = self.thumbs.get(i, self.icons[kind])
            preview_center = y + self.preview_top + self.preview_height // 2
            dc.DrawBitmap(bmp, x + (w-bmp.Width)//2, preview_center-bmp.Height//2, True)
            if kind == "video" and i in self.thumbs:
                dc.DrawBitmap(self.play, x + (w-self.play.Width)//2, preview_center-self.play.Height//2, True)
            multi = getattr(self.frame, "file_multi_mode", False) is True
            actions_visible = not multi and getattr(self.frame, "file_ready", True) is not False
            name_width = max(1, (menu_left if actions_visible else w - self.card_inset) - self.card_inset - dip(8))
            name = wx.Control.Ellipsize(item["name"], dc, wx.ELLIPSIZE_MIDDLE, name_width)
            center = y + self.title_top + self.title_height // 2
            draw_text(dc, name, x+self.card_inset, center - dc.GetCharHeight()//2)
            if multi:
                self.draw_file_check(dc, item, x+w-self.card_inset-dip(20), y+self.card_inset)
                continue
            if not actions_visible:
                continue
            if (self.hovered_item, self.hovered_action) == (i, "操作") and self.frame.file_actions_ready():
                dc.SetPen(wx.TRANSPARENT_PEN)
                dc.SetBrush(wx.Brush(action_surface(fill, True, self.pressed == (i, "操作"))))
                dc.DrawRoundedRectangle(x+menu_left, y+self.title_top, self.title_height, self.title_height, dip(8))
            dc.DrawBitmap(self.more, x+menu_left+(self.title_height-self.more.Width)//2,
                          center-self.more.Height//2, True)

    def press(self, event):
        self.SetFocus()
        FileInteraction.press(self, event)
        self.selection = self.pressed[0]

    def key(self, event):
        moves = {wx.WXK_LEFT:-1, wx.WXK_RIGHT:1, wx.WXK_UP:-self.columns, wx.WXK_DOWN:self.columns}
        if event.KeyCode == wx.WXK_SPACE and self.selection >= 0 and self.frame.file_multi_mode is not True:
            self.run(self.selection, "操作")
        elif event.KeyCode in moves and self.frame.file_items:
            self.clear_action_hint()
            i = self.selection + moves[event.KeyCode] if self.selection >= 0 else 0
            self.SetSelection(max(0, min(i, len(self.frame.file_items)-1)))
        else:
            FileInteraction.key(self, event)

    def run(self, index, label):
        if label == "操作":
            x = index % self.columns * self.stride + self.tile_width - self.card_inset - self.title_height
            y = index // self.columns * self.pitch + self.FromDIP(4) + self.title_top + self.title_height
            self.popup_actions(index, self.CalcScrolledPosition(x, y))
        else:
            FileInteraction.run(self, index, label)


class AppList:
    def __init__(self, frame, page, *, deep):
        self.frame = frame
        self.deep = deep
        page.SetBackgroundColour("#FFFFFF")
        self.descending = True
        dip = frame.FromDIP
        actions = wx.BoxSizer(wx.HORIZONTAL)
        search_box = RoundedEdit(page, CONTROL_HEIGHT)
        self.search = search_box.field
        self.search.SetName("搜索应用名称或包名")
        self.search.SetHint("搜索应用名称或包名")
        self.search.Bind(wx.EVT_CHAR_HOOK, self.search_key)
        self.search.Bind(wx.EVT_TEXT, lambda _: frame.render_apps(self))
        refresh_label = "刷新复测" if deep else "刷新"
        self.reload = DeskButton(page, label=refresh_label, kind="circle")
        self.reload.SetToolTip(refresh_label)
        self.reload.Bind(wx.EVT_BUTTON, lambda _: frame.load_apps(notify=True))
        self.sort = DeskButton(page, label="排序", kind="compact")
        self.sort.Bind(wx.EVT_BUTTON, self.toggle_sort)
        self.update_sort()
        actions.Add(search_box, 1, wx.EXPAND | wx.RIGHT, dip(8))
        actions.Add(self.sort, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, dip(ACTION_GAP))
        actions.Add(self.reload, 0, wx.ALIGN_CENTER_VERTICAL)
        self.header_gap = actions.AddSpacer(dip(CONTENT_RIGHT))
        body = page.GetSizer()
        body.Add(actions, 0, wx.EXPAND | wx.TOP | wx.BOTTOM, dip(16))
        if deep:
            instructions = DeskLabel(page, label=(
                "在头显中只点「清除缓存」，不要点「清除数据」。缓存可能包含离线内容。完成后可刷新复测，缓存差额仅供参考。"))
            instructions.SetFont(desk_font(12))
            instructions.Wrap(dip(700))
            instructions.SetForegroundColour("#747478")
            body.Add(instructions, 0, wx.EXPAND | wx.BOTTOM, dip(8))
        self.view = DeskScroller(page, style=wx.VSCROLL | wx.BORDER_NONE)
        self.view.SetBackgroundColour("#FFFFFF")
        self.view.SetScrollRate(0, dip(12))
        self.rows = scroll_contents(self.view)
        self.view.Bind(wx.EVT_SIZE, self.align)
        body.Add(self.view, 1, wx.EXPAND)

    def align(self, event=None):
        if event:
            event.Skip()
        width = self.view.FromDIP(CONTENT_RIGHT) + max(0, self.view.GetSize().width - self.view.GetClientSize().width)
        if self.header_gap.GetMinSize().width != width:
            self.header_gap.SetMinSize((width, 0))
            self.view.GetParent().Layout()

    def search_key(self, event):
        if event.GetKeyCode() == wx.WXK_ESCAPE and self.search.GetValue():
            self.search.Clear()
        else:
            event.Skip()

    def update_sort(self):
        kind = "缓存" if self.deep else "占用"
        direction = "从大到小" if self.descending else "从小到大"
        self.sort.SetLabel(f"{kind}{direction}")
        self.sort.SetToolTip(f"{kind}{direction}，点击切换顺序")

    def toggle_sort(self, event):
        self.descending = not self.descending
        self.update_sort()
        self.frame.render_apps(self)


class LinkDeskTray(wx.adv.TaskBarIcon):
    def __init__(self, frame):
        super().__init__()
        self.frame = frame
        self.Bind(wx.adv.EVT_TASKBAR_LEFT_DCLICK, lambda _: frame.show_from_tray())
        self.Bind(wx.adv.EVT_TASKBAR_RIGHT_UP, self.open_menu)
        self.popup = None

    def open_menu(self, event):
        if self.popup:
            self.popup.Dismiss()
            self.popup.Destroy()
        self.popup = TrayPopup(self.frame)
        self.popup.Position(wx.GetMousePosition(), wx.Size(0, 0))
        self.popup.Popup(self.popup.show_button)


class TrayPopup(wx.PopupTransientWindow):
    def __init__(self, frame):
        super().__init__(frame, wx.BORDER_NONE)
        self.SetBackgroundColour("#FFFFFF")
        dip = frame.FromDIP
        body = wx.BoxSizer(wx.VERTICAL)
        self.SetSizer(body)

        icons = connection_icons(dip(16))
        def glyph(key):
            return icon_bitmap(dip(16), GLYPHS[key], stroke="#363638")

        def action(label, callback, icon):
            button = DeskButton(self, label, kind="plain", icon=icon)
            button.start_padding = 10
            def activate(event):
                self.Dismiss()
                wx.CallAfter(callback)
            button.Bind(wx.EVT_BUTTON, activate)
            body.Add(button, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, dip(6))
            return button

        def label(text="", bold=False):
            field = DeskLabel(self, label=text)
            field.SetForegroundColour("#282828")
            field.SetFont(desk_font(14 if bold else 12, bold))
            return field

        top = wx.BoxSizer(wx.HORIZONTAL)
        self.picture = wx.StaticBitmap(self)
        self.picture.SetMinSize(dip((60, 52)))
        top.Add(self.picture, 0, wx.ALIGN_CENTER_VERTICAL)
        top.AddSpacer(dip(12))
        details = wx.BoxSizer(wx.VERTICAL)
        self.model_name = label(bold=True)
        details.Add(self.model_name, 0, wx.EXPAND)
        details.AddSpacer(dip(5))
        connection = wx.BoxSizer(wx.HORIZONTAL)
        self.dot = wx.StaticBitmap(self)
        self.link = DeviceStatusLabel(self, label="未连接")
        self.link.SetFont(desk_font(12))
        self.cell = wx.StaticBitmap(self)
        self.charge = label()
        for field, gap in ((self.dot, 5), (self.link, 16), (self.cell, 3), (self.charge, 0)):
            connection.Add(field, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, dip(gap))
        details.Add(connection)
        top.Add(details, 1, wx.ALIGN_CENTER_VERTICAL)
        body.AddSpacer(dip(8))
        body.Add(top, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, dip(16))
        usage = wx.BoxSizer(wx.HORIZONTAL)
        usage.Add(wx.StaticBitmap(self, bitmap=glyph("storage.drive")), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, dip(ACTION_GAP))
        usage.Add(label("存储空间"), 0, wx.ALIGN_CENTER_VERTICAL)
        usage.AddStretchSpacer()
        self.capacity = label()
        usage.Add(self.capacity, 0, wx.ALIGN_CENTER_VERTICAL)
        body.AddSpacer(dip(6))
        body.Add(usage, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, dip(16))
        self.meter = StorageMeter(self)
        self.meter.bar_color = "#007AFF"
        body.AddSpacer(dip(6))
        body.Add(self.meter, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, dip(16))
        body.AddSpacer(dip(6))
        self.update_summary(frame)
        body.Add(divider(self), 0, wx.EXPAND | wx.ALL, dip(6))
        self.rows = []
        for (title, source), key in zip(frame.connection_badges, CONNECTION_KEYS, strict=True):
            row = wx.BoxSizer(wx.HORIZONTAL)
            row.Add(wx.StaticBitmap(self, bitmap=icons[key]), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, dip(ACTION_GAP))
            name = DeskLabel(self, label=title)
            name.SetFont(desk_font(CONTROL_TEXT_SIZE))
            name.SetForegroundColour("#282828")
            row.Add(name, 1, wx.ALIGN_CENTER_VERTICAL)
            badge = ConnectionBadge(self)
            source.menu_badge = badge
            badge.SetLabel(source.GetLabel())
            self.rows.append((name, badge))
            for item in (name, badge):
                bind_hand_cursor(item)
                item.Bind(wx.EVT_LEFT_UP, lambda _, k=key: (self.Dismiss(), wx.CallAfter(frame.locate_connection, k)))
            row.Add(badge, 0, wx.ALIGN_CENTER_VERTICAL)
            row.SetMinSize(dip((248, 28)))
            body.Add(row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, dip(16))
        body.Add(divider(self), 0, wx.EXPAND | wx.ALL, dip(6))
        self.show_button = action("打开我的设备", lambda: frame.locate_connection(""), glyph("eye"))
        refresh = action("刷新", lambda: frame.tray_action("status"), glyph("arrow.clockwise"))
        view = frame.compute_device_flow()
        controls = [self.show_button, refresh]
        for key, icon in (("connect", icons["wifi"]), ("auto", glyph("arrow.clockwise"))):
            step = device_flow.step(view, key)
            trigger = action(step["button"], lambda k=key: frame.tray_action(k, view), icon)
            trigger.Enable(step["enabled"])
            controls.append(trigger)
        controls.append(action("查看操作日志", lambda: frame.show_page(HISTORY_PAGE), glyph("clock")))
        body.Add(divider(self), 0, wx.EXPAND | wx.TOP | wx.BOTTOM, dip(6))
        controls.append(action("设置", lambda: frame.show_page(SETTINGS_PAGE), glyph("gearshape")))
        self.quit_button = action("退出 VR LinkDesk", frame.exit_application, glyph("power"))
        self.controls = controls + [self.quit_button]
        body.AddSpacer(dip(7))
        self.Fit()
        self.Bind(wx.EVT_PAINT, self.paint_border)
        self.Bind(wx.EVT_SIZE, self.on_resize)
        self.round_corners()
        self.Bind(wx.EVT_CHAR_HOOK, self.on_key)

    def on_resize(self, event):
        event.Skip()
        self.round_corners()

    def round_corners(self):
        if wx.Platform != "__WXMSW__":
            return
        width, height = self.GetSize()
        diameter = self.FromDIP(24)
        shape = (width, height, diameter)
        if getattr(self, "_shape", None) == shape:
            return
        self._shape = shape
        gdi = ctypes.windll.gdi32
        gdi.CreateRoundRectRgn.restype = ctypes.c_void_p
        region = gdi.CreateRoundRectRgn(0, 0, width + 1, height + 1, diameter, diameter)
        if region:
            # Windows takes ownership only when SetWindowRgn succeeds.
            handle = ctypes.c_void_p(self.GetHandle())
            if not ctypes.windll.user32.SetWindowRgn(handle, ctypes.c_void_p(region), True):
                gdi.DeleteObject(ctypes.c_void_p(region))

    def paint_border(self, event):
        dc = wx.PaintDC(self)
        width, height = self.GetClientSize()
        dc.SetBrush(wx.Brush(self.GetBackgroundColour()))
        dc.SetPen(wx.Pen("#DADCE0"))
        dc.DrawRoundedRectangle(0, 0, width, height, self.FromDIP(12))

    def update_summary(self, frame):
        dip = frame.FromDIP
        connected = bool(frame.token and (frame.auto_status.get("usb") or frame.auto_status.get("online")))
        if connected and frame.photo.IsShown():
            image = frame.photo.GetBitmap().ConvertToImage()
            scale = min(dip(60) / image.Width, dip(48) / image.Height)
            picture = wx.Bitmap(image.Scale(max(1, round(image.Width * scale)),
                                            max(1, round(image.Height * scale)), wx.IMAGE_QUALITY_HIGH))
        else:
            picture = headset_mark(dip(48), "#347BFF", "#347BFF")
        self.picture.SetBitmap(picture)
        identity = device_flow.identity_values(frame.auto_status.get("deviceIdentity"))
        serial = identity["serial"]
        model = frame.install_model.GetLabel() if connected else identity["model"]
        self.model_name.SetLabelText(model + (" · …" + serial[-4:] if len(serial) > 4 else ""))
        self.dot.SetBitmap(frame.connection_dots[connected])
        self.link.SetLabel(frame.link.GetLabel() if connected else "未连接")
        charge = frame.battery_text.GetLabel() if connected else "未知"
        value = charge.removesuffix("%")
        self.cell.SetBitmap(battery_bitmap(dip((22, 12)), int(value) if value.isdecimal() else 0, connected and getattr(frame, "charging", False)))
        self.charge.SetLabelText(charge)
        self.capacity.SetLabelText(frame.storage.GetLabel() if connected else "未知")
        self.meter.SetValue(frame.meter.percent if connected else 0)
        self.meter.SetName(frame.meter.GetName())
        self.Layout()

    def on_key(self, event):
        key = event.GetKeyCode()
        if key == wx.WXK_ESCAPE:
            self.Dismiss()
        elif key in (wx.WXK_UP, wx.WXK_DOWN, wx.WXK_TAB):
            options = [item for item in self.controls if item.IsEnabled()]
            position = next((i for i, item in enumerate(options) if item.HasFocus()), -1)
            shift = -1 if key == wx.WXK_UP or event.ShiftDown() else 1
            options[(position + shift) % len(options)].SetFocus()
        else:
            event.Skip()


class Assistant(wx.Frame):
    def __init__(self, login_background=False):
        version = Path(__file__).with_name("VERSION").read_text(encoding="utf-8").strip()
        super().__init__(None, title=f"VR LinkDesk  {version}")
        self.login_background = login_background
        icon_path = Path(__file__).with_name("LinkDesk.ico")
        if icon_path.is_file():
            self.SetIcons(wx.IconBundle(str(icon_path), wx.BITMAP_TYPE_ICO))
        self.SetFont(desk_font(14))
        self.protection_worker = ThreadPoolExecutor(max_workers=1)
        self.worker = ThreadPoolExecutor(max_workers=1)
        self.apps_worker = ThreadPoolExecutor(max_workers=1)
        self.awake_worker = ThreadPoolExecutor(max_workers=1)
        self.headset_log_worker = ThreadPoolExecutor(max_workers=1)
        self.headset_log_future = None
        self.thumb_worker = ThreadPoolExecutor(max_workers=1)
        self.update_worker = ThreadPoolExecutor(max_workers=1)
        self.media_worker = ThreadPoolExecutor(max_workers=2)
        self.local_media_pending = None
        self.live_capture = None
        self.capture_in_progress = False
        self.recording_session = None
        self.recording_stopping = False
        self.media_folder = Path.home() / "Videos" / "VR LinkDesk"
        self.storage_checked_at = 0
        self.current_version = version
        self.available_update = None
        self.overport_update = None
        self.checking_update = False
        self.updating = False
        self.update_waiting = False
        self.update_failed = False
        self.file_request = None
        self.apps_request = None
        self.pending = None
        self.closing = False
        self.exit_requested = False
        self.last_error = ""
        self.auto_status = {}
        self.cast_status_checked_at = None
        self.cast_direct_checked_at = None
        self.device_flow_operation = ""
        self.device_flow_view = {}
        self.quiet_status_failures = 0
        self.auto_prompted = set()
        self.reconnect_prompt_open = False
        self.reconnect_requested = None
        self.pending_quiet_status = False
        self.quiet_status_action = None
        self.setup_pair_token = None
        self.checked_companion_session = None
        self.token = ""
        self.test_awake_state = None
        self.test_awake_future = None
        self.queue = []
        self.waiting = {}
        self.resume = {}
        self.active = None
        self.apps_token = ""
        self.cache_measurements = {}
        self.file_token = ""
        self.file_path = ""
        self.file_items = []
        self.file_ready = False
        self.file_refresh_needed = True
        self.file_preview = None
        self.file_drag = None
        self.file_picker_open = False
        self.file_multi_mode = False
        self.file_selected_names = set()
        self.file_thumb_epoch = 0
        self.file_thumb_pending = False
        self.file_thumb_rows = deque()
        self.file_thumb_cache = OrderedDict()
        self.file_directory_cache = OrderedDict()
        self.file_route_generation = 0
        self.file_next_route = None
        self.cleanup_auto_token = ""
        self.prefs = wx.Config("VR LinkDesk", "PicoForge")
        self.interval = 6000 if self.prefs.ReadBool("refresh", True) else 0
        self.keep = self.prefs.ReadBool("keep", False)
        panel = self.panel = wx.Panel(self)
        panel.SetBackgroundColour("#FFFFFF")
        panel.SetForegroundColour("#282828")
        panel.SetFont(desk_font(CONTROL_TEXT_SIZE))
        dip = self.FromDIP
        layout = wx.BoxSizer(wx.HORIZONTAL)
        side = wx.Panel(panel)
        side.SetMinSize(dip((226, -1)))
        side.SetBackgroundColour("#FFFFFF")
        nav = wx.BoxSizer(wx.VERTICAL)
        side.SetSizer(nav)
        logo = wx.BoxSizer(wx.HORIZONTAL)
        mark = brand_bitmap(dip(44))
        logo.Add(wx.StaticBitmap(side, bitmap=mark), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, dip(9))
        brand = DeskLabel(side, label="VR LinkDesk")
        brand.SetFont(wx.Font(wx.FontInfo(15).FaceName("Segoe UI").AntiAliased().Bold()))
        caption = DeskLabel(side, label=f"版本 {version}")
        caption.SetFont(desk_font(12))
        caption.SetForegroundColour("#63636B")
        brand_stack = wx.BoxSizer(wx.VERTICAL)
        brand_stack.Add(brand)
        brand_stack.Add(caption)
        logo.Add(brand_stack, 0, wx.ALIGN_CENTER_VERTICAL)
        nav.AddSpacer(dip(18))
        nav.Add(logo, 0, wx.ALIGN_CENTER_HORIZONTAL)
        nav.AddSpacer(dip(23))
        self.tabs = []
        self.names = ("我的设备", "应用管理", "文件管理", "空间管理", "其他功能", "操作日志", "设置")
        for i, name in enumerate(self.names[:-1]):
            tab = DeskButton(side, name, size=dip((-1, 42)), kind="nav",
                             icon=icon_bitmap(dip(22), NAV_PATHS[i], stroke="#282828", weight=1.65))
            tab.selected_icon = icon_bitmap(dip(22), NAV_PATHS[i], stroke="#2549F8", weight=1.65)
            tab.SetFont(desk_font(17))
            tab.Bind(wx.EVT_BUTTON, lambda _, n=i: self.select(n))
            nav.Add(tab, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, dip(10))
            nav.AddSpacer(dip(9))
            self.tabs.append(tab)
        nav.AddStretchSpacer()
        self.usb_badge, self.wifi_badge, self.direct_badge = (ConnectionBadge(side) for _ in range(3))
        self.pair_badge = ConnectionBadge(side)
        self.connection_badges = (("USB 连接", self.usb_badge), ("电脑与头显配对", self.pair_badge),
                                  ("Wi-Fi 连接", self.wifi_badge),
                                  ("头显助手连接", self.direct_badge))
        self.pair_badge.SetLabel("检测中")
        self.direct_badge.SetLabel("检测中")
        status_icons = connection_icons(dip(16))
        for (title, badge), key in zip(self.connection_badges, CONNECTION_KEYS, strict=True):
            row = wx.BoxSizer(wx.HORIZONTAL)
            icon = wx.StaticBitmap(side, bitmap=status_icons[key])
            gap = wx.Panel(side, style=wx.BORDER_NONE)
            gap.SetBackgroundColour(side.GetBackgroundColour())
            gap.SetMinSize((1, dip(22)))
            for target in (icon, gap, badge):
                bind_hand_cursor(target)
                target.Bind(wx.EVT_LEFT_UP, lambda _, k=key: self.locate_connection(k))
            row.Add(icon, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, dip(8))
            name = DeskButton(side, title, kind="plain", size=dip((len(title) * 13 + 6, 22)))
            name.Bind(wx.EVT_BUTTON, lambda _, k=key: self.locate_connection(k))
            row.Add(name, 0, wx.ALIGN_CENTER_VERTICAL)
            row.Add(gap, 1, wx.EXPAND)
            row.Add(badge, 0, wx.ALIGN_CENTER_VERTICAL)
            nav.Add(row, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, dip(9))
            nav.AddSpacer(dip(6))
        nav.AddSpacer(dip(7))
        footer = wx.GridSizer(1, 2, 0, dip(ACTION_GAP))
        settings = DeskButton(side, self.names[-1], kind="primary", size=dip((91, 40)),
                              icon=icon_bitmap(dip(ACTION_ICON_SIZE), NAV_PATHS[-1], stroke="#FFFFFF"))
        settings.SetBackgroundColour("#0657FF")
        settings.SetForegroundColour("#FFFFFF")
        settings.solid_footer = True
        settings.Bind(wx.EVT_BUTTON, lambda _: self.select(len(self.names) - 1))
        self.tabs.append(settings)
        power = GLYPHS["power"]
        quit_button = DeskButton(side, "退出", kind="primary", size=dip((91, 40)),
                                 icon=icon_bitmap(dip(ACTION_ICON_SIZE), power, stroke="#FFFFFF"))
        quit_button.SetBackgroundColour("#D52C3B")
        quit_button.SetForegroundColour("#FFFFFF")
        quit_button.solid_footer = True
        quit_button.Bind(wx.EVT_BUTTON, lambda _: self.footer_exit())
        for button in (settings, quit_button):
            button.SetFont(desk_font(14, True))
            button.SetMinSize(dip((91, 40)))
            footer.Add(button, 0, wx.EXPAND)
        nav.Add(footer, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, dip(10))
        nav.AddSpacer(dip(10))
        layout.Add(side, 0, wx.EXPAND)
        layout.Add(divider(panel, vertical=True), 0, wx.EXPAND)
        main = self.main_layout = wx.BoxSizer(wx.VERTICAL)
        layout.Add(main, 1, wx.EXPAND | wx.BOTTOM, dip(12))
        main.AddSpacer(dip(20))
        self.heading = DeskLabel(panel)
        self.heading.SetFont(desk_font(PAGE_TITLE_SIZE, True))
        self.other_device = DeskLabel(panel)
        self.other_device_dot = wx.StaticBitmap(panel, bitmap=icon_bitmap(dip(9), "", "#16834A"))
        self.other_device.Hide()
        self.other_device_dot.Hide()
        page_title = wx.BoxSizer(wx.HORIZONTAL)
        page_title.AddSpacer(dip(20))
        page_title.Add(self.heading, 1, wx.ALIGN_CENTER_VERTICAL)
        page_title.Add(self.other_device_dot, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, dip(12))
        page_title.Add(self.other_device, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, dip(8))
        self.section_switches = {}
        section_labels = {APPS_PAGE: ("安装", "卸载"), SPACE_PAGE: ("清理", "深度清理")}
        for page_index, labels in section_labels.items():
            group = SegmentGroup(panel)
            segment = group.GetSizer()
            switches = []
            self.section_switches[page_index] = (group, switches)
            for index, label in enumerate(labels):
                button = DeskButton(group, label=label, kind="segment")
                button.Bind(wx.EVT_BUTTON, lambda _, page=page_index, tab=index: self.select_section(page, tab))
                segment.Add(button, 0, wx.EXPAND)
                switches.append(button)
            page_title.Add(group, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, dip(8))
            group.Hide()
        self.refresh = DeskButton(panel, "刷新", kind="circle")
        self.refresh.SetToolTip("刷新连接状态")
        page_title.Add(self.refresh, 0, wx.ALIGN_CENTER_VERTICAL)
        self.log_result = None
        self.log_switch = SegmentGroup(panel)
        self.log_buttons = {}
        for title, outcome in (("全部结果", None), ("进行中", "running"), ("成功", "succeeded"),
                               ("失败", "failed"), ("已取消", "cancelled")):
            choice = DeskButton(self.log_switch, title, kind="segment")
            choice.Bind(wx.EVT_BUTTON, lambda _, value=outcome: self.select_log_result(value))
            self.log_switch.GetSizer().Add(choice, 0, wx.EXPAND)
            self.log_buttons[outcome] = choice
        self.log_switch.Hide()
        page_title.Add(self.log_switch, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, dip(ACTION_GAP))
        self.clear_log_button = DeskButton(panel, "清空日志", kind="danger",
                                          icon=icon_bitmap(dip(ACTION_ICON_SIZE), GLYPHS["trash"], stroke="#B32D36"))
        self.clear_log_button.SetBackgroundColour("#FDE9E9")
        self.clear_log_button.SetForegroundColour("#B32D36")
        self.clear_log_button.Bind(wx.EVT_BUTTON, lambda _: self.reset_records())
        self.clear_log_button.Hide()
        page_title.Add(self.clear_log_button, 0, wx.ALIGN_CENTER_VERTICAL)
        page_title.AddSpacer(dip(28))
        main.Add(page_title, 0, wx.EXPAND | wx.BOTTOM, dip(14))
        main.Add(divider(panel), 0, wx.EXPAND)
        header = self.device_header = wx.BoxSizer(wx.HORIZONTAL)
        self.preview = wx.Panel(panel, size=dip((148, 110)))
        self.preview.SetMinSize(dip((148, 110)))
        self.placeholder = wx.StaticBitmap(self.preview, bitmap=headset_mark(dip(104), "#347BFF", "#347BFF"))
        self.placeholder.Centre()
        self.preview.Bind(wx.EVT_SIZE, self.center_device)
        self.photo = wx.StaticBitmap(self.preview, bitmap=wx.Bitmap(1, 1))
        self.photo.Hide()
        self.image_name = ""
        header.AddSpacer(dip(20))
        header.Add(self.preview, 0, wx.RIGHT, dip(22))
        identity = wx.BoxSizer(wx.VERTICAL)
        self.install_model = DeskButton(panel, "我的设备", kind="compact",
                                        icon=icon_bitmap(dip(ACTION_ICON_SIZE), GLYPHS["vision.pro"], stroke="#282828"))
        self.install_model.SetToolTip("查看连接详情")
        self.install_model.Bind(wx.EVT_BUTTON, lambda _: self.start() if self.book.GetSelection() == DEVICE_PAGE else self.select(DEVICE_PAGE))
        self.connection_dots = {connected: icon_bitmap(dip(10), "", color)
                                for connected, color in ((True, "#34C759"), (False, DeviceStatusLabel.negative))}
        self.connection_dot = wx.StaticBitmap(panel, bitmap=self.connection_dots[False])
        self.link = DeviceStatusLabel(panel, label="未连接", style=wx.ST_ELLIPSIZE_END)
        self.link.SetFont(desk_font(16))
        connection_row = wx.BoxSizer(wx.HORIZONTAL)
        connection_row.Add(self.connection_dot, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, dip(6))
        connection_row.Add(self.link, 0, wx.ALIGN_CENTER_VERTICAL)
        self.battery_icon = wx.StaticBitmap(panel, bitmap=battery_bitmap(dip((26,14)), 0))
        self.battery_text = DeskLabel(panel, label="未知")
        self.battery_text.SetFont(desk_font(16))
        connection_row.Add(divider(panel, vertical=True, height=dip(18)), 0,
                           wx.ALIGN_CENTER_VERTICAL | wx.LEFT | wx.RIGHT, dip(8))
        connection_row.Add(self.battery_icon, 0, wx.ALIGN_CENTER_VERTICAL)
        connection_row.Add(self.battery_text, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, dip(5))
        identity.Add(self.install_model, 0, wx.BOTTOM, dip(5))
        identity.Add(connection_row, 0, wx.TOP, dip(7))
        header.Add(identity, 1, wx.ALIGN_CENTER_VERTICAL)
        self.storage_divider = divider(panel, vertical=True, height=dip(76))
        header.Add(self.storage_divider, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT | wx.RIGHT, dip(22))
        storage = wx.BoxSizer(wx.VERTICAL)
        storage.SetMinSize(dip((194, -1)))
        storage_title = DeskLabel(panel, label="存储空间")
        storage_title.SetFont(desk_font(16, True))
        self.storage = DeskLabel(panel, label="未知", style=wx.ST_NO_AUTORESIZE)
        self.storage.SetMinSize(dip((194, 22)))
        self.storage.SetFont(desk_font(16))
        self.meter = StorageMeter(panel)
        self.meter.bar_color = "#0657FF"
        heading = wx.BoxSizer(wx.HORIZONTAL)
        drive = icon_bitmap(dip(16), GLYPHS["storage.drive"], stroke="#363638")
        heading.Add(wx.StaticBitmap(panel, bitmap=drive), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, dip(ACTION_GAP))
        heading.Add(storage_title, 0, wx.ALIGN_CENTER_VERTICAL)
        storage.Add(heading, 0, wx.BOTTOM, dip(6))
        storage.Add(self.storage)
        storage.Add(self.meter, 0, wx.EXPAND | wx.TOP, dip(10))
        header.Add(storage, 0, wx.ALIGN_CENTER_VERTICAL)
        header.AddSpacer(dip(28))
        main.Add(header, 0, wx.EXPAND | wx.TOP | wx.BOTTOM, dip(4))
        self.device_header_line = divider(panel)
        main.Add(self.device_header_line, 0, wx.EXPAND)
        self.book = wx.Simplebook(panel)
        self.page_item = main.Add(self.book, 1, wx.EXPAND | wx.LEFT, dip(20))
        self.content_indicator = wx.ActivityIndicator(panel, size=dip((32, 32)), name="正在加载")
        self.content_indicator.SetBackgroundColour(panel.GetBackgroundColour())
        self.content_indicator.Hide()
        self.content_loading_page = None
        self.Bind(wx.EVT_SHOW, self.on_content_visibility)
        self.Bind(wx.EVT_ICONIZE, self.on_content_visibility)
        self.book.Bind(wx.EVT_SIZE, self.on_content_size)
        self.offline = wx.Panel(panel)
        self.offline.SetBackgroundColour("#FFFFFF")
        empty = wx.BoxSizer(wx.VERTICAL)
        empty.AddStretchSpacer()
        mark = artwork_bitmap("headset-offline.svg", dip(52))
        empty.Add(wx.StaticBitmap(self.offline, bitmap=mark), 0, wx.ALIGN_CENTER)
        prompt = DeskLabel(self.offline, label="请先连接头显")
        prompt.SetFont(desk_font(15, True))
        prompt.SetForegroundColour("#68686A")
        empty.Add(prompt, 0, wx.ALIGN_CENTER | wx.TOP, dip(10))
        empty.AddSpacer(dip(12))
        empty.AddStretchSpacer()
        self.offline.SetSizer(empty)
        main.Add(self.offline, 1, wx.EXPAND)
        pages = []
        for name in self.names:
            page = wx.Panel(self.book)
            page.SetBackgroundColour("#FFFFFF")
            page.SetSizer(wx.BoxSizer(wx.VERTICAL))
            pages.append(page)
            self.book.AddPage(page, name)
        device_page, apps, files, space, other, records, settings = pages
        self.app_tabs, install, uninstall = self.section_pages(apps, section_labels[APPS_PAGE], INSTALL_TAB)
        self.space_tabs, cleanup, deep = self.section_pages(space, section_labels[SPACE_PAGE], CLEANUP_TAB)
        self.build_other_page(other)
        self.device_scroller = panel = DeviceScroller(device_page, style=wx.VSCROLL | wx.BORDER_NONE)
        panel.SetBackgroundColour("#FFFFFF")
        panel.SetScrollRate(0, dip(12))
        body = scroll_contents(panel, 28)
        device_page.GetSizer().Add(panel, 1, wx.EXPAND)
        icons = connection_icons(dip(18))
        initial_flow = device_flow.describe({})
        self.device_flow_view = initial_flow
        self.step_badges = {}
        self.step_help = {}
        self.expanded_steps = set()
        self.help_motion = {}
        self.help_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self.animate_help, self.help_timer)
        self.connection_target = ""
        self.pending_resend = None
        self.cancel_connect = False
        self.can_cancel_connect = False
        self.menu_source = False
        self.last_verified = ""
        self.verified_assistant_at = ""
        self.usb_picker = DeskButton(panel, "选择头显", kind="compact")
        self.usb_picker.icon = self.usb_picker.disabled_icon = None
        self.usb_picker.arrow = icon_bitmap(dip(12), GLYPHS["chevron.down"], stroke="#282828")
        self.usb_picker.InvalidateBestSize()
        self.usb_picker.SetMinSize(self.usb_picker.DoGetBestSize())
        self.usb_picker.Bind(wx.EVT_BUTTON, self.choose_usb_headset)
        self.usb_picker.Hide()
        body.Add(self.usb_picker, 0, wx.TOP, dip(12))
        self.saved_identity = None
        self.saved_identity_token = None
        self.identity_last_read = DeskLabel(panel, label="上次读取")
        self.identity_last_read.SetFont(desk_font(11))
        self.identity_last_read.SetForegroundColour("#747478")
        self.identity_last_read.Hide()
        body.Add(self.identity_last_read, 0, wx.TOP, dip(12))
        self.identity_values = {}
        fields = wx.FlexGridSizer(cols=4, vgap=dip(8), hgap=dip(10))
        fields.AddGrowableCol(1, 1)
        fields.AddGrowableCol(3, 1)
        for key, label in device_flow.IDENTITY_FIELDS:
            title = DeskLabel(panel, label=label)
            title.SetFont(desk_font(13))
            title.SetForegroundColour("#737378")
            title.SetMinSize(dip((60, -1)))
            fields.Add(title, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, dip(10 if len(self.identity_values) % 2 else 0))
            value = IdentityValue(panel)
            bind_hand_cursor(value)
            value.Bind(wx.EVT_LEFT_UP, lambda _, control=value: self.copy_text(control.full_text, "已复制设备信息"))
            value.SetFont(desk_font(13))
            value.SetMinSize(dip((1, 20)))
            value.SetForegroundColour("#282828")
            fields.Add(value, 1, wx.EXPAND)
            self.identity_values[key] = value
        body.Add(fields, 0, wx.EXPAND | wx.TOP | wx.BOTTOM, dip(12))
        body.Add(divider(panel), 0, wx.EXPAND)
        row = self.device_connection_row(panel, body, "usb", icons["usb"], separator=False)
        self.usb_status = DeviceStatusLabel(
            panel, label=device_flow.step(initial_flow, "usb")["label"])
        row.Add(self.usb_status, 0, wx.ALIGN_CENTER_VERTICAL)
        self.usb_debug_status = ConnectionBadge(panel, capsule=True)
        self.usb_debug_status.SetLabel(device_flow.step(initial_flow, "usb")["usbDebuggingStatus"])
        row.Add(self.usb_debug_status, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, dip(10))
        self.usb_retry = DeskButton(panel, "重新检测", kind="compact")
        self.usb_retry.Bind(wx.EVT_BUTTON, lambda _: self.start())
        row.Add(self.usb_retry, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, dip(8))
        self.usb_hint = self.device_hint(panel, body, device_flow.hint(initial_flow, "usb"))
        self.direct_row_setup(panel, body, icons["pair"])
        row = self.device_connection_row(panel, body, "wireless", icons["awake"])
        self.headset_wifi_status = DeviceStatusLabel(
            panel, label=device_flow.step(initial_flow, "wireless")["label"])
        row.Add(self.headset_wifi_status, 0, wx.ALIGN_CENTER_VERTICAL)
        self.wireless_retry = DeskButton(panel, "重新检测", kind="compact")
        self.wireless_retry.Bind(wx.EVT_BUTTON, lambda _: self.start())
        row.Add(self.wireless_retry, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, dip(10))
        self.headset_wifi_guidance = self.device_hint(
            panel, body, device_flow.hint(initial_flow, "wireless"))
        row = self.device_connection_row(panel, body, "connect", icons["wifi"])
        self.wifi_status = DeviceStatusLabel(
            panel, label=device_flow.step(initial_flow, "connect")["label"])
        row.Add(self.wifi_status, 0, wx.ALIGN_CENTER_VERTICAL)
        self.primary = DeskButton(panel, "连接", kind="compact")
        self.primary.SetName("连接头显 Wi-Fi")
        self.primary.SetBackgroundColour("#E4ECFF")
        self.primary.SetForegroundColour("#2549F8")
        self.primary.icon = icon_bitmap(dip(ACTION_ICON_SIZE), GLYPHS["link"], stroke="#2549F8")
        self.primary.Disable()
        row.Add(self.primary, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, dip(10))
        self.cancel_wifi = DeskButton(panel, "取消", kind="compact")
        self.cancel_wifi.Bind(wx.EVT_BUTTON, self.cancel_wifi_connection)
        row.Add(self.cancel_wifi, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, dip(ACTION_GAP))
        self.wifi_connect_hint = self.device_hint(
            panel, body, device_flow.hint(initial_flow, "connect"))
        self.wifi_clip = wx.Panel(panel, size=(1, 0))
        self.wifi_clip.SetBackgroundColour("#FFFFFF")
        self.wifi_details = details = wx.Panel(self.wifi_clip)
        details.SetBackgroundColour("#FFFFFF")
        details_layout = wx.BoxSizer(wx.VERTICAL)
        details.SetSizer(details_layout)
        self.wifi_clip.Hide()
        self.wifi_expanded = False
        self.wifi_fraction = 0.0
        self.wifi_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self.animate_wireless_details, self.wifi_timer)
        self.wifi_clip.Bind(wx.EVT_SIZE, self.size_wireless_details)
        row = wx.BoxSizer(wx.HORIZONTAL)
        row.Add(wx.StaticBitmap(details, bitmap=icons["wifi"]), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, dip(8))
        row.Add(DeskLabel(details, label="无线地址"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, dip(8))
        self.wifi_address = DeskLabel(details, label="未获取", style=wx.ALIGN_RIGHT | wx.ST_ELLIPSIZE_END | wx.ST_NO_AUTORESIZE)
        row.Add(self.wifi_address, 1, wx.ALIGN_CENTER_VERTICAL)
        self.copy = DeskButton(details, "复制", kind="compact")
        row.Add(self.copy, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, dip(8))
        row.SetMinSize(dip((-1, CONTROL_HEIGHT)))
        details_layout.Add(row, 0, wx.EXPAND | wx.TOP, dip(12))
        row = wx.BoxSizer(wx.HORIZONTAL)
        location_icon = icon_bitmap(dip(ROW_ICON_SIZE), "M12 21C10 18 6 14.5 6 9.5A6 6 0 0 1 18 9.5C18 14.5 14 18 12 21Z M10 9.5A2 2 0 1 0 14 9.5A2 2 0 1 0 10 9.5", stroke="#363638")
        row.Add(wx.StaticBitmap(details, bitmap=location_icon), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, dip(8))
        row.Add(DeskLabel(details, label="地址来源"), 1, wx.ALIGN_CENTER_VERTICAL)
        self.address_source = DeskLabel(details, label="等待头显")
        row.Add(self.address_source, 0, wx.ALIGN_CENTER_VERTICAL)
        row.SetMinSize(dip((-1, CONTROL_HEIGHT)))
        details_layout.Add(row, 0, wx.EXPAND | wx.TOP, dip(12))
        assistant_row = wx.BoxSizer(wx.HORIZONTAL)
        assistant_row.Add(wx.StaticBitmap(details, bitmap=icons["assistant"]), 0,
                          wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, dip(8))
        assistant_title = DeskLabel(details, label="头显助手连接")
        assistant_title.SetFont(desk_font(13))
        assistant_title.SetForegroundColour("#282828")
        assistant_row.Add(assistant_title, 0, wx.ALIGN_CENTER_VERTICAL)
        self.add_step_help(details, assistant_row, "assistant", "头显助手连接")
        self.assistant_version = DeskLabel(details, label="版本未知",
                                           style=wx.ST_ELLIPSIZE_END | wx.ST_NO_AUTORESIZE)
        self.assistant_version.SetFont(desk_font(12))
        self.assistant_version.SetForegroundColour("#737378")
        self.assistant_version.SetMinSize(dip((1, 20)))
        assistant_row.Add(self.assistant_version, 1, wx.ALIGN_CENTER_VERTICAL | wx.LEFT | wx.RIGHT, dip(10))
        self.assistant_status = DeviceStatusLabel(details, label="正在读取")
        assistant_row.Add(self.assistant_status, 0, wx.ALIGN_CENTER_VERTICAL)

        self.check_frames = [icon_bitmap(dip(ACTION_ICON_SIZE), GLYPHS["arrow.clockwise"],
                                         angle=i * 15, stroke="#282828") for i in range(24)]
        self.install_icon = icon_bitmap(dip(ACTION_ICON_SIZE), GLYPHS["arrow.up"], stroke="#007AFF")
        self.assistant_update_token = None
        self.assistant_action = ""
        self.assistant_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self.spin_assistant, self.assistant_timer)
        self.off = DeskButton(details, "关闭头显无线调试", kind="compact")
        assistant_row.Add(self.off, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, dip(10))
        self.check_assistant = DeskUpdateButton(details, self.check_frames[0])
        self.check_assistant.Bind(wx.EVT_BUTTON, self.recheck_assistant)
        assistant_row.Add(self.check_assistant, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, dip(ACTION_GAP))
        details_layout.Add(assistant_row, 0, wx.EXPAND | wx.TOP, dip(12))
        info = self.assistant_info = wx.Panel(details)
        info.SetBackgroundColour(details.GetBackgroundColour())
        info.SetSizer(wx.BoxSizer(wx.VERTICAL))
        details_layout.Add(info, 0, wx.EXPAND)
        self.assistant_contact = DeskLabel(info, label="")
        self.assistant_comparison = DeskLabel(info, label="")
        for line in (self.assistant_contact, self.assistant_comparison):
            line.SetForegroundColour("#747478")
            line.SetFont(desk_font(12))
            line.Hide()
            inset = wx.BoxSizer(wx.HORIZONTAL)
            inset.Add(line, 0, wx.LEFT, dip(26))
            info.Sizer.Add(inset, 0, wx.TOP, dip(6))
        self.build_test_awake(details, details_layout, icons["awake"])

        reconnect_icon = icon_bitmap(dip(ROW_ICON_SIZE), GLYPHS["arrow.clockwise"], stroke="#363638")
        row = self.device_connection_row(panel, body, "auto", reconnect_icon)
        self.auto_label = DeviceStatusLabel(
            panel, label=device_flow.step(initial_flow, "auto")["label"])
        row.Add(self.auto_label, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, dip(10))
        self.retry_now = DeskButton(panel, "立即重试", kind="compact")
        self.retry_now.Bind(wx.EVT_BUTTON, self.retry_auto_connection)
        row.Add(self.retry_now, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, dip(ACTION_GAP))
        self.auto_stop = DeskButton(panel, "关闭自动重连", kind="compact")
        self.auto_stop.SetBackgroundColour("#FDE9E9")
        self.auto_stop.SetForegroundColour("#B32D36")
        self.auto_stop.icon = icon_bitmap(dip(ACTION_ICON_SIZE), GLYPHS["power"], stroke="#B32D36")
        self.auto_stop.SetName("关闭自动重连")
        self.auto_stop.Bind(wx.EVT_BUTTON, lambda _: self.start("auto-off"))
        row.Add(self.auto_stop, 0, wx.ALIGN_CENTER_VERTICAL)
        self.auto_stop.Hide()
        self.auto_button = DeskButton(panel, "开启自动重连", kind="compact")
        self.auto_button.SetName("开启自动重连")
        self.auto_button.Bind(wx.EVT_BUTTON, self.start_auto_reconnect)
        self.auto_button.Disable()
        row.Add(self.auto_button, 0, wx.ALIGN_CENTER_VERTICAL)
        self.auto_hint = self.device_hint(panel, body, device_flow.hint(initial_flow, "auto"))
        body.Add(divider(panel), 0, wx.EXPAND | wx.TOP, dip(12))
        self.wifi_more = DeskButton(panel, "更多操作", kind="compact", icon=artwork_bitmap("ellipsis.circle.svg", dip(16)))
        self.wifi_more.Bind(wx.EVT_BUTTON, self.toggle_wireless_details)
        body.Add(self.wifi_more, 0, wx.TOP, dip(12))
        body.Add(self.wifi_clip, 0, wx.EXPAND)
        self.render_device_flow()
        self.device_scroller.FitInside()
        install.SetBackgroundColour("#FFFFFF")
        self.original = DeskSwitch(install, "原包安装（仅下一批）")
        self.original.SetName("原包安装（仅下一批）")
        original_label = DeskLabel(install, label="原包安装（仅下一批）")
        original_label.SetFont(desk_font(CONTROL_TEXT_SIZE))
        original_label.SetForegroundColour("#282828")
        def toggle_original(event):
            if self.original.IsEnabled():
                self.original.SetValue(not self.original.GetValue())
                self.update_mode()
        original_label.Bind(wx.EVT_LEFT_UP, toggle_original)
        bind_hand_cursor(original_label, enabled=lambda _: self.original.IsEnabled())
        original_label.action_enabled = self.original.IsEnabled

        def hover_original(event):
            original_label.action_hovered = event.Entering()
            original_label.Refresh()
            event.Skip()

        original_label.Bind(wx.EVT_ENTER_WINDOW, hover_original)
        original_label.Bind(wx.EVT_LEAVE_WINDOW, hover_original)
        self.original.SetToolTip("仅安装可信文件。保留 APK 和签名，自动匹配数据包，不做平台转换，可能无法运行。")
        options = wx.BoxSizer(wx.HORIZONTAL)
        self.install_storage = StorageMenu(install)
        self.install_storage.SetName("安装存储位置")
        options.Add(DeskLabel(install, label="安装位置"), 0, wx.ALIGN_CENTER_VERTICAL)
        options.Add(self.install_storage, 0, wx.LEFT | wx.ALIGN_CENTER_VERTICAL, dip(8))
        options.AddStretchSpacer()
        help_icon = icon_bitmap(dip(15), GLYPHS["questionmark.circle"], stroke="#0674F9", weight=1.7)
        instructions = DeskButton(install, label="安装说明", icon=help_icon)
        instructions.SetForegroundColour("#0674F9")
        instructions.Bind(wx.EVT_BUTTON, self.show_install_guide)
        options.Add(instructions)
        convert_icon = icon_bitmap(dip(ACTION_ICON_SIZE), GLYPHS["arrow.triangle.2.circlepath"], stroke="#0674F9", weight=1.8)
        quest_instructions = DeskButton(install, label="Quest 应用转 PICO 应用说明", icon=convert_icon)
        quest_instructions.SetForegroundColour("#0674F9")
        quest_instructions.Bind(wx.EVT_BUTTON, self.show_quest_guide)
        options.Add(quest_instructions, 0, wx.LEFT, dip(ACTION_GAP))
        original_row = wx.BoxSizer(wx.HORIZONTAL)
        original_row.SetMinSize(dip((-1, CONTROL_HEIGHT)))
        original_row.Add(original_label, 0, wx.ALIGN_CENTER_VERTICAL)
        original_help = DeskHelpButton(install, "原包安装说明")
        original_help.SetToolTip("查看原包安装说明")
        original_help.Bind(wx.EVT_BUTTON, self.show_original_guide)
        original_row.Add(original_help, 0, wx.LEFT | wx.ALIGN_CENTER_VERTICAL, dip(6))
        original_row.AddStretchSpacer()
        original_row.Add(self.original, 0, wx.ALIGN_CENTER_VERTICAL)
        original_row.AddSpacer(dip(CONTENT_RIGHT))
        options.AddSpacer(dip(CONTENT_RIGHT))
        install.GetSizer().Add(options, 0, wx.EXPAND | wx.BOTTOM, dip(6))
        install.GetSizer().Add(original_row, 0, wx.EXPAND | wx.BOTTOM, dip(8))
        self.drop = wx.Panel(install)
        self.drop.SetBackgroundColour("#F2F4FF")
        self.drop.SetBackgroundStyle(wx.BG_STYLE_PAINT)
        self.drop.SetDropTarget(Drop(self))
        self.drop.Bind(wx.EVT_PAINT, self.paint_drop)
        install.SetDropTarget(Drop(self))
        install.GetSizer().Add(self.drop, 1, wx.EXPAND | wx.RIGHT, dip(CONTENT_RIGHT))
        self.drop_title = DeskLabel(self.drop, label="将应用拖到这里")
        self.art = wx.StaticBitmap(self.drop, bitmap=install_art(dip((156,144))))
        self.help = DeskLabel(self.drop, label="支持 APK、ZIP 或解压后的整个文件夹")
        self.help.SetFont(desk_font(18))
        self.help.SetForegroundColour("#747478")
        self.choose = DeskButton(self.drop, label="选择文件", kind="primary", size=dip((145, 38)))
        self.choose.Bind(wx.EVT_BUTTON, self.pick)
        self.folder = DeskButton(self.drop, label="选择文件夹", kind="outline",
                                 icon=icon_bitmap(dip(ACTION_ICON_SIZE), NAV_PATHS[2], stroke="#282828"))
        self.folder.SetBackgroundColour("#F4F4F5")
        self.folder.SetForegroundColour("#282828")
        self.folder.Bind(wx.EVT_BUTTON, self.pick_folder)
        self.note = DeskLabel(self.drop, label="普通应用文件可直接安装")
        self.original.Bind(wx.EVT_BUTTON, toggle_original)
        self.note.SetFont(desk_font(16))
        self.note.SetForegroundColour("#747478")
        self.queue_header = wx.Panel(install)
        self.queue_header.SetBackgroundColour("#FFFFFF")
        header = wx.BoxSizer(wx.HORIZONTAL)
        self.count = DeskLabel(self.queue_header, label="安装队列")
        self.count.SetFont(desk_font(25, True))
        self.count.SetForegroundColour("#282828")
        self.queue_total = QueueCountBadge(self.queue_header)
        header.Add(self.count, 0, wx.ALIGN_CENTER_VERTICAL)
        header.Add(self.queue_total, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, dip(10))
        header.AddStretchSpacer()
        self.queue_header.SetSizer(header)
        install.GetSizer().Add(self.queue_header, 0, wx.EXPAND | wx.TOP | wx.BOTTOM, dip(16))
        self.rows = DeskScroller(install, style=wx.VSCROLL)
        self.rows.SetScrollRate(0, dip(12))
        self.install_queue_rows = scroll_contents(self.rows)
        install.GetSizer().Add(self.rows, 1, wx.EXPAND)
        self.compact = None
        self.update_drop()
        self.app_items = []
        self.storage_ids = ["internal"]
        self.storage_targets = [{"id":"internal", "name":"内部存储"}]
        self.uninstall_list = AppList(self, uninstall, deep=False)
        self.deep_list = AppList(self, deep, deep=True)
        self.build_files_page(files)
        self.cleanup = CleanupPage(self, cleanup)
        self.history = DeviceScroller(records, style=wx.VSCROLL | wx.BORDER_NONE)
        self.history.SetBackgroundColour("#FFFFFF")
        self.history.SetScrollRate(0, dip(12))
        history_content = scroll_contents(self.history, 28)
        filter_view = DeskScroller(records, style=wx.HSCROLL | wx.BORDER_NONE)
        filter_view.SetBackgroundColour("#FFFFFF")
        filter_view.SetScrollRate(dip(10), 0)
        def fit_filter_bar(event):
            overflow = filters.GetMinSize().width > event.GetSize().width
            height = dip(CONTROL_HEIGHT + (10 if overflow else 0))
            if filter_view.GetMinSize().height != height:
                filter_view.SetMinSize((1, height))
                wx.CallAfter(records.Layout)
            filter_view.FitInside()
            event.Skip()

        filter_view.SetMinSize(dip((1, CONTROL_HEIGHT)))
        filters = wx.BoxSizer(wx.HORIZONTAL)
        filter_view.SetSizer(filters)
        self.record_filter = "全部"
        self.record_filters = {}
        for label in ("全部", *events.CATEGORIES):
            button = DeskButton(filter_view, label, kind="filter")
            button.pill = True
            button.Bind(wx.EVT_BUTTON, lambda _, category=label: self.select_record_filter(category))
            filters.Add(button, 0, wx.RIGHT, dip(ACTION_GAP))
            self.record_filters[label] = button
        self.expanded_records = set()
        self.connection_log_filter = ""
        filter_view.Bind(wx.EVT_SIZE, fit_filter_bar)
        bar = wx.BoxSizer(wx.VERTICAL)
        bar.Add(filter_view, 0, wx.EXPAND | wx.TOP | wx.BOTTOM, dip(12))
        self.log_steps = SegmentGroup(records)
        self.step_filters = {}
        for title, key in (("全部", ""), *device_flow.LOG_STEPS.items()):
            choice = DeskButton(self.log_steps, title, kind="segment")
            choice.Bind(wx.EVT_BUTTON, lambda _, value=key: self.select_connection_log(value))
            self.log_steps.GetSizer().Add(choice, 0, wx.EXPAND)
            self.step_filters[key] = choice
        self.log_steps.Hide()
        bar.Add(self.log_steps, 0, wx.BOTTOM, dip(12))
        records.GetSizer().Add(bar, 0, wx.EXPAND | wx.RIGHT, dip(28))
        self.history.Bind(wx.EVT_CONTEXT_MENU, self.show_record_options)
        self.history.Bind(wx.EVT_CHAR_HOOK, self.record_menu_key)
        self.history_rows = wx.BoxSizer(wx.VERTICAL)
        history_content.Add(self.history_rows, 1, wx.EXPAND)
        records.GetSizer().Add(self.history, 1, wx.EXPAND)
        self.entries = []
        self.saved_task_batch = None
        self.live_task_ids = set()
        self.task_record_labels = []
        self.record_detail_views = {}
        self.record_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self.update_task_elapsed, self.record_timer)
        if self.keep:
            try:
                saved = json.loads(self.prefs.Read("records", "[]"))
                if isinstance(saved, list):
                    self.entries = [record for record in saved[:100] if self.valid_saved_record(record)]
            except ValueError:
                pass
        self.live_task_ids.update(device_flow.resumable_tasks(self.entries))
        events.set_listener(lambda entry: wx.CallAfter(self.add_task_event, entry))
        self.headset_log_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self.poll_headset_logs, self.headset_log_timer)
        self.headset_log_timer.Start(8000)
        settings_page = settings
        settings = DeskScroller(settings_page, style=wx.VSCROLL | wx.BORDER_NONE)
        settings.SetBackgroundColour("#FFFFFF")
        settings.SetScrollRate(0, dip(12))
        settings_body = scroll_contents(settings, 36 + CONTENT_RIGHT)
        settings_page.GetSizer().Add(settings, 1, wx.EXPAND | wx.TOP, dip(20))
        def group(title):
            if title:
                heading = DeskLabel(settings, label=title)
                heading.SetFont(desk_font(14, True))
                settings_body.Add(heading, 0, wx.TOP | wx.BOTTOM, dip(12))
            box = SettingsGroup(settings)
            inner = wx.BoxSizer(wx.VERTICAL)
            outer = wx.BoxSizer(wx.VERTICAL)
            outer.Add(inner, 1, wx.EXPAND | wx.LEFT | wx.RIGHT, dip(10))
            box.SetSizer(outer)
            settings_body.Add(box, 0, wx.EXPAND | wx.BOTTOM, dip(8))
            return box, inner

        box, options = group("")
        row = wx.BoxSizer(wx.HORIZONTAL)
        login_label = "开机自启动"
        row.Add(wx.StaticBitmap(box, bitmap=icon_bitmap(dip(ACTION_ICON_SIZE), GLYPHS["power"], stroke="#282828")), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, dip(8))
        row.Add(DeskLabel(box, label=login_label), 1, wx.ALIGN_CENTER_VERTICAL)
        self.login_switch = DeskSwitch(box, login_label)
        self.login_switch.SetToolTip("登录 Windows 后在系统托盘运行")
        try:
            login_enabled = login_start_enabled()
        except OSError:
            login_enabled = False
        self.paint_switch(self.login_switch, login_enabled)
        self.login_switch.Bind(wx.EVT_BUTTON, self.toggle_login_start)
        row.Add(self.login_switch, 0, wx.ALIGN_CENTER_VERTICAL)
        options.Add(row, 0, wx.EXPAND | wx.TOP | wx.BOTTOM, dip(5))
        options.Add(divider(box), 0, wx.EXPAND)
        for key, label, value in (("refresh", "每 6 秒自动刷新设备状态", bool(self.interval)),
                                  ("keep", "在本机保留最近 100 条操作日志", self.keep)):
            row = wx.BoxSizer(wx.HORIZONTAL)
            row.Add(DeskLabel(box, label=label), 1, wx.ALIGN_CENTER_VERTICAL)
            toggle = DeskSwitch(box, label)
            self.paint_switch(toggle, value)
            toggle.Bind(wx.EVT_BUTTON, lambda evt, k=key: self.change_option(k, evt.GetEventObject()))
            row.Add(toggle, 0, wx.ALIGN_CENTER_VERTICAL)
            options.Add(row, 0, wx.EXPAND | wx.TOP | wx.BOTTOM, dip(5))
            if key == "refresh":
                options.Add(divider(box), 0, wx.EXPAND)
        options.Add(divider(box), 0, wx.EXPAND)
        row = wx.BoxSizer(wx.HORIZONTAL)
        row.Add(DeskLabel(box, label="退出方式"), 1, wx.ALIGN_CENTER_VERTICAL)
        hint = DeskLabel(box, label="")
        hint.SetForegroundColour("#747478")

        choices = SegmentGroup(box, radius=6)
        exit_buttons = []
        row.Add(choices, 0, wx.ALIGN_CENTER_VERTICAL)

        def exit_mode(full, save):
            for index, button in enumerate(exit_buttons):
                button.set_selected(index == int(full))
            if save:
                self.prefs.WriteBool("quitCompletely", full)
                self.prefs.Flush()
            description = "关闭窗口和后台程序" if full else "保留托盘图标和后台连接"
            quit_button.SetToolTip(description)
            hint.SetLabel("点击左下角“退出”时，" + description + "。")
            hint.GetParent().Layout()

        full_exit = self.prefs.ReadBool("quitCompletely", False)
        for full, title in ((False, "前台退出"), (True, "彻底退出")):
            choice = DeskButton(choices, title, kind="segment", size=dip((76, 24)))
            choice.Bind(wx.EVT_BUTTON, lambda event, value=full: exit_mode(value, True))
            exit_buttons.append(choice)
            choices.GetSizer().Add(choice, 0, wx.EXPAND)
        options.Add(row, 0, wx.EXPAND | wx.TOP | wx.BOTTOM, dip(5))
        options.Add(hint, 0, wx.EXPAND | wx.BOTTOM, dip(6))
        exit_mode(full_exit, False)
        box, about = group("关于 VR LinkDesk")
        version_row = wx.BoxSizer(wx.HORIZONTAL)
        version_title = DeskLabel(box, label="版本")
        version_row.Add(version_title, 1, wx.ALIGN_CENTER_VERTICAL)
        version_value = DeskLabel(box, label=version)
        version_row.Add(version_value, 0, wx.ALIGN_CENTER_VERTICAL)
        self.update_badge = UpdateBadge(box)
        version_row.Add(self.update_badge, 0, wx.LEFT | wx.ALIGN_CENTER_VERTICAL, dip(8))
        self.spin_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self.spin_update, self.spin_timer)
        self.check_update_button = DeskUpdateButton(box, self.check_frames[0])
        self.check_update_button.SetName("检测更新")
        self.check_update_button.SetToolTip("检测更新")
        self.check_update_button.Bind(wx.EVT_BUTTON, lambda event: self.install_update(event)
                                      if self.available_update else self.check_updates(manual=True))
        version_row.Add(self.check_update_button, 0, wx.LEFT | wx.ALIGN_CENTER_VERTICAL, dip(8))
        about.Add(version_row, 0, wx.EXPAND | wx.TOP | wx.BOTTOM, dip(6))
        about.Add(divider(box), 0, wx.EXPAND)
        notes_title = DeskLabel(box, label="更新日志")
        notes_title.SetFont(desk_font(12, True))
        about.Add(notes_title, 0, wx.TOP | wx.BOTTOM, dip(8))
        self.release_notes = ReleaseNotes(box, self.current_version)
        notes_row = wx.BoxSizer(wx.HORIZONTAL)
        notes_row.Add(self.release_notes, 1, wx.EXPAND)
        notes_row.AddSpacer(dip(12))
        about.Add(notes_row, 0, wx.EXPAND | wx.BOTTOM, dip(8))
        about.Add(divider(box), 0, wx.EXPAND)

        def add_link(parent, layout, label, url):
            button = DeskButton(parent, label, kind="compact")
            button.Bind(wx.EVT_BUTTON, lambda _: wx.LaunchDefaultBrowser(url))
            layout.Add(button, 0, wx.TOP | wx.BOTTOM, dip(8))

        add_link(box, about, "VR LinkDesk 官方主页", updater.HOME_PAGE)
        box, guide = group("关于 overport")
        overport_row = wx.BoxSizer(wx.HORIZONTAL)
        overport_title = DeskLabel(box, label="本机 overport")
        overport_row.Add(overport_title, 1, wx.ALIGN_CENTER_VERTICAL)
        self.overport_version = DeskLabel(box, label="正在读取版本…")
        overport_row.Add(self.overport_version, 0, wx.ALIGN_CENTER_VERTICAL)
        self.overport_badge = UpdateBadge(box)
        overport_row.Add(self.overport_badge, 0, wx.LEFT | wx.ALIGN_CENTER_VERTICAL, dip(8))
        self.overport_button = DeskUpdateButton(box, self.check_frames[0])
        self.overport_button.SetName("检测 overport 更新")
        self.overport_button.SetToolTip("检测 overport 更新")
        self.overport_button.Bind(wx.EVT_BUTTON, self.on_overport_update)
        overport_row.Add(self.overport_button, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, dip(8))
        guide.Add(overport_row, 0, wx.EXPAND | wx.TOP | wx.BOTTOM, dip(6))
        local_version = self.update_worker.submit(installed_overport_version)
        local_version.add_done_callback(lambda f: wx.CallAfter(self.show_overport_version, f))

        def guide_line(parent, sizer, text):
            line = DeskLabel(parent, style=wx.ST_NO_AUTORESIZE)
            line.SetMinSize((1, line.GetCharHeight()))
            sizer.Add(line, 0, wx.EXPAND | wx.TOP, dip(8))
            last_width = 0

            def wrap(event):
                nonlocal last_width
                event.Skip()
                width = event.GetSize().width
                if width == last_width or width < dip(40):
                    return
                last_width = width
                dc = wx.ClientDC(line)
                dc.SetFont(line.GetFont())
                # Chinese can wrap between characters. Keep short Latin words intact.
                from bisect import bisect_right
                rows = []
                rest = text
                while rest:
                    end = max(1, bisect_right(dc.GetPartialTextExtents(rest), width))
                    if end < len(rest):
                        if rest[end] in "。，、；：！？）」":
                            end = max(1, end - 1)
                        split = end
                        while (split and rest[split].isascii() and rest[split].isalnum()
                               and rest[split-1].isascii() and rest[split-1].isalnum()):
                            split -= 1
                        end = split or end
                    rows.append(rest[:end].rstrip())
                    rest = rest[end:].lstrip()
                line.SetLabelText("\n".join(rows))
                height = len(rows) * dc.GetCharHeight()
                if height != line.GetMinSize().height:
                    line.SetMinSize((1, height))
                    wx.CallAfter(settings.FitInside)
                    wx.CallAfter(settings.Layout)

            line.Bind(wx.EVT_SIZE, wrap)

        guide_line(box, guide, "安装普通 APK 无需 overport。若要将 Quest 应用转换为 PICO 应用，需使用外部工具进行转换。请先在电脑上安装 overport，再手动完成转换。VR LinkDesk 不会代你操作 overport。")
        guide_line(box, guide, "overport 由 ovrport 团队独立开发。")
        guide.Add(divider(box), 0, wx.EXPAND | wx.TOP, dip(6))
        links = wx.BoxSizer(wx.HORIZONTAL)
        add_link(box, links, "overport 官方下载", OVERPORT_RELEASE)
        links.AddSpacer(dip(8))
        add_link(box, links, "查看 overport 项目与许可", "https://github.com/ovrport/app")
        guide.Add(links, 0, wx.ALIGN_LEFT)

        box, guide = group("关于 VR LinkDesk 头显助手")
        guide_line(box, guide, "你可以通过 VR LinkDesk 头显助手开启无线调试。此功能需要头显系统支持。")
        guide_line(box, guide, "首次连接时，请让头显和电脑接入同一可信局域网，按「我的设备」五步操作。用 USB 数据线连接头显，允许调试后配对。打开头显助手，确认无线调试已开启，再回电脑端点击「连接」。开启自动重连后，头显重启时请手动打开头显助手。")
        guide.AddSpacer(dip(10))
        settings_body.AddSpacer(dip(12))

        settings.FitInside()
        panel = self.panel
        panel.SetSizer(layout)
        self.SetClientSize(dip((926, 620)))
        self.SetMinSize(self.GetSize())
        area = wx.GetClientDisplayRect()
        self.SetClientSize(min(dip(1056), area.width - dip(24)), max(dip(620), min(dip(800), area.height - self.FromDIP(52))))
        self.select(DEVICE_PAGE)
        self.Centre()
        self.notice_styles = {
            "success": ("#E5F6EB", "#155F32", icon_bitmap(dip(ROW_ICON_SIZE), GLYPHS["checkmark"], "#20AE55")),
            "error": ("#FDE9E9", "#922424", icon_bitmap(dip(ROW_ICON_SIZE), GLYPHS["xmark"], "#E63636")),
            "info": ("#E8F2FF", "#1B538F", icon_bitmap(dip(ROW_ICON_SIZE), GLYPHS["info"], "#287BE1")),
        }
        self.notice = self.make_notice(self)
        self.notice_text = ""
        self.Bind(wx.EVT_MOVE, self.dismiss_moved_notice)
        self.Bind(wx.EVT_SIZE, self.dismiss_moved_notice)
        self.Bind(wx.EVT_SHOW, self.dismiss_moved_notice)
        self.Bind(wx.EVT_ICONIZE, self.dismiss_moved_notice)
        self.expiry = wx.Timer(self)
        self.poll = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self.hide_notice, self.expiry)
        self.Bind(wx.EVT_TIMER, lambda _: self.start(quiet=True), self.poll)
        self.Bind(wx.EVT_CLOSE, self.close)
        self.refresh.Bind(wx.EVT_BUTTON, lambda _: self.start())
        self.primary.Bind(wx.EVT_BUTTON, self.change_wifi_connection)
        self.off.Bind(wx.EVT_BUTTON, self.confirm)
        self.copy.Bind(wx.EVT_BUTTON, self.copy_address)
        self.tray = None
        self.install_tray_icon(attempts=10 if self.login_background else 1)
        self.start(quiet=self.login_background)
        self.check_updates()

    def update_tray_icon(self, tray, connected):
        if getattr(self, "tray_connected", None) == connected and self.tray is tray:
            return True
        size = self.FromDIP(32)
        color = "#34C759" if connected else "#FF3B30"
        bitmap = headset_mark(size, color, color)
        icon = wx.Icon()
        icon.CopyFromBitmap(bitmap)
        if not tray.SetIcon(icon, "VR LinkDesk · " + ("头显已连接" if connected else "头显未连接")):
            return False
        self.tray_connected = connected
        return True

    def install_tray_icon(self, attempts):
        if self.closing:
            return
        tray = LinkDeskTray(self)
        if self.update_tray_icon(tray, bool(self.token and (self.auto_status.get("usb") or self.auto_status.get("online")))):
            self.tray = tray
            return
        tray.Destroy()
        if attempts > 1:
            wx.CallLater(1000, self.install_tray_icon, attempts - 1)
        elif self.login_background:
            self.exit_application()

    def toggle_login_start(self, event):
        try:
            enabled = not login_start_enabled()
            set_login_start(enabled)
        except OSError:
            self.toast("无法修改开机自启动，请检查当前账户的系统设置。", True)
            return
        self.paint_switch(self.login_switch, enabled)
        self.toast("已开启开机自启动，登录后将在托盘运行。" if enabled else "已关闭开机自启动。")

    def build_other_page(self, page):
        dip = self.FromDIP
        page.SetBackgroundColour("#FFFFFF")
        scroller = DeskScroller(page, style=wx.VSCROLL | wx.BORDER_NONE)
        scroller.SetBackgroundColour("#FFFFFF")
        scroller.SetScrollRate(0, dip(12))
        frame = scroll_contents(scroller)
        content = wx.BoxSizer(wx.VERTICAL)
        frame.Add(content, 1, wx.EXPAND | wx.BOTTOM, dip(16))
        page.GetSizer().Add(scroller, 1, wx.EXPAND | wx.TOP, dip(16))
        self.other_controls = []

        def section(label, icon):
            if content.GetItemCount():
                content.Add(divider(scroller), 0, wx.EXPAND | wx.TOP | wx.BOTTOM, dip(16))
            row = wx.BoxSizer(wx.HORIZONTAL)
            bitmap = icon if isinstance(icon, wx.Bitmap) else icon_bitmap(dip(ROW_ICON_SIZE), icon, stroke="#282828")
            row.Add(wx.StaticBitmap(scroller, bitmap=bitmap),
                    0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, dip(8))
            heading = DeskLabel(scroller, label=label)
            heading.SetFont(desk_font(16, True))
            row.Add(heading, 0, wx.ALIGN_CENTER_VERTICAL)
            row.AddStretchSpacer()
            content.Add(row, 0, wx.EXPAND)
            return row

        def action(row, label, handler, needs_device=False, *, kind="compact", icon=None):
            glyph = icon_bitmap(dip(ACTION_ICON_SIZE), GLYPHS[icon], stroke="#2549F8" if kind == "primary" else "#282828") if icon else None
            button = DeskButton(scroller, label=label, kind=kind, icon=glyph)
            if icon and needs_device:
                button.disabled_icon = icon_bitmap(dip(ACTION_ICON_SIZE), GLYPHS[icon], stroke="#A5A5A8")
            button.Bind(wx.EVT_BUTTON, handler)
            row.Add(button, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, dip(ACTION_GAP) if row.GetItemCount() else 0)
            if needs_device:
                self.other_controls.append(button)
            return button

        qr_row = section("头显二维码", GLYPHS["qrcode"])
        self.qr_button = action(qr_row, "显示二维码", self.show_qr, True, icon="qrcode")

        clip_row = section("双向剪贴板", GLYPHS["doc.on.clipboard"])
        self.clip_image = None
        self.image_mode = False
        self.clip_tabs = []
        clip_modes = SegmentGroup(scroller)
        clip_row.Add(clip_modes, 0, wx.ALIGN_CENTER_VERTICAL)
        for index, label in enumerate(("文字", "图片")):
            tab = DeskButton(clip_modes, label, kind="segment")
            tab.SetBackgroundColour("#EFEFF0")
            tab.set_selected(index == 0)
            tab.Bind(wx.EVT_BUTTON, lambda _, i=index: self.select_clipboard(bool(i)))
            self.clip_tabs.append(tab)
            clip_modes.GetSizer().Add(tab, 0, wx.EXPAND)
        editor = RoundedEdit(scroller, 86, wx.TE_MULTILINE | wx.TE_NO_VSCROLL)
        self.clipboard_editor = editor.field
        self.clipboard_editor.SetName("剪贴板文字")
        self.clipboard_editor.SetHint("输入文字，或切换到图片后粘贴…")
        content.Add(editor, 0, wx.EXPAND | wx.TOP | wx.BOTTOM, dip(12))
        self.clip_picture = RoundedSurface(scroller, radius=7)
        self.clip_picture.SetMinSize(dip((-1, 86)))
        picture_layout = wx.BoxSizer(wx.VERTICAL)
        self.clip_picture.SetSizer(picture_layout)
        self.clip_preview = wx.StaticBitmap(self.clip_picture, bitmap=icon_bitmap(dip(30), GLYPHS["photo"], stroke="#77777C"))
        self.clip_preview.SetName("剪贴板图片预览")
        caption = DeskLabel(self.clip_picture, label="发送后，头显相册会保留一份图片。")
        caption.SetFont(desk_font(12))
        caption.SetForegroundColour("#77777C")
        picture_layout.AddStretchSpacer()
        picture_layout.Add(self.clip_preview, 0, wx.ALIGN_CENTER_HORIZONTAL | wx.BOTTOM, dip(4))
        picture_layout.Add(caption, 0, wx.ALIGN_CENTER_HORIZONTAL)
        picture_layout.AddStretchSpacer()
        self.clip_picture.Hide()
        content.Add(self.clip_picture, 0, wx.EXPAND | wx.TOP | wx.BOTTOM, dip(12))
        clipboard_actions = wx.BoxSizer(wx.HORIZONTAL)
        action(clipboard_actions, "粘贴电脑内容", self.read_computer_clipboard)
        self.copy_to_pc = action(clipboard_actions, "复制到电脑", self.copy_clipboard)
        self.copy_to_pc.Hide()
        self.clipboard_editor.Bind(wx.EVT_TEXT, self.update_clip_actions)
        clipboard_actions.AddStretchSpacer()
        action(clipboard_actions, "从头显读取", self.read_clipboard, True, icon="arrow.down.circle")
        self.clip_send = action(clipboard_actions, "发送到头显", self.send_clipboard, True, kind="primary", icon="arrow.up")
        content.Add(clipboard_actions, 0, wx.EXPAND)

        section("截图、录屏与投屏", GLYPHS["video"])
        capture_row = wx.BoxSizer(wx.HORIZONTAL)
        content.Add(capture_row, 0, wx.EXPAND | wx.TOP, dip(12))
        self.capture_button = action(capture_row, "一键截图", self.capture_headset, True, kind="primary", icon="camera")
        self.recording_button = action(capture_row, "一键录制", self.toggle_headset_recording, True, icon="record.circle")
        self.recording_button.SetToolTip("每次最多录制 3 分钟")
        folder = action(capture_row, "查看本机", self.open_media_folder, icon="folder")
        folder.SetToolTip("打开本机截图与录屏文件夹")
        self.headset_media = action(capture_row, "查看头显",
                                    lambda event: self.show_file_shortcuts(event, media=True), True, icon="vision.pro")
        self.headset_media.SetForegroundColour("#282828")
        self.headset_media.arrow = icon_bitmap(dip(12), GLYPHS["chevron.down"], stroke="#282828")
        self.headset_media.InvalidateBestSize()
        self.headset_media.SetMinSize(self.headset_media.DoGetBestSize())
        self.headset_media.SetToolTip("在文件管理中查看头显截图或录屏")
        action(capture_row, "实时画面", self.open_live_capture, icon="video")
        self.recent_media = wx.Panel(scroller)
        recent_body = wx.BoxSizer(wx.VERTICAL)
        self.recent_media.SetSizer(recent_body)
        self.media_empty = wx.Panel(self.recent_media)
        empty_layout = wx.BoxSizer(wx.VERTICAL)
        self.media_empty.SetSizer(empty_layout)
        empty = DeskLabel(self.media_empty, label="暂无截图或录制")
        empty.SetForegroundColour("#68686A")
        empty_layout.AddStretchSpacer()
        empty_layout.Add(empty, 0, wx.ALIGN_CENTER_HORIZONTAL)
        empty_layout.AddStretchSpacer()
        recent_body.Add(self.media_empty, 0, wx.EXPAND)
        self.media_grid = wx.Panel(self.recent_media)
        recent_layout = wx.GridSizer(1, 3, 0, dip(10))
        self.media_grid.SetSizer(recent_layout)
        recent_body.Add(self.media_grid, 0, wx.EXPAND)
        self.media_cards = []
        self.media_entries = []
        self.media_card_width = 0
        for index in range(3):
            card = MediaCard(self.media_grid)
            card.Bind(wx.EVT_BUTTON, lambda _, i=index: self.open_media_at(i))
            card.Bind(wx.EVT_CONTEXT_MENU, lambda _, i=index: self.show_media_options(i))
            card.remove.Bind(wx.EVT_BUTTON, lambda _, i=index: self.trash_media_at(i))
            recent_layout.Add(card, 0, wx.EXPAND | wx.RESERVE_SPACE_EVEN_IF_HIDDEN)
            self.media_cards.append(card)
        self.recent_media.Bind(wx.EVT_SIZE, self.resize_media_previews)
        content.Add(self.recent_media, 0, wx.EXPAND | wx.TOP | wx.BOTTOM, dip(14))
        media_actions = wx.WrapSizer(wx.HORIZONTAL)
        action(media_actions, "清除本机截图", lambda _: self.clear_media("computer", "screenshots"))
        action(media_actions, "清除本机录屏", lambda _: self.clear_media("computer", "recordings"))
        media_actions.Add(divider(scroller, vertical=True, height=dip(14)), 0,
                          wx.ALIGN_CENTER_VERTICAL | wx.LEFT, dip(8))
        action(media_actions, "清除头显截图", lambda _: self.clear_media("headset", "screenshots"), True)
        action(media_actions, "清除头显录屏", lambda _: self.clear_media("headset", "recordings"), True)
        content.Add(media_actions, 0, wx.EXPAND)
        self.refresh_media_previews()
        scroller.FitInside()
        self.update_other_controls()

    def update_other_controls(self):
        for button in self.other_controls:
            button.Enable(bool(self.token))
        self.capture_button.Enable(bool(self.token) and not self.capture_in_progress)
        self.update_clip_actions()
        self.qr_button.Enable(bool(self.token) and not getattr(self, "qr_open", False))
        recording = self.recording_button
        active_recording = self.recording_session is not None
        recording.SetBackgroundColour("#FDE9E9" if active_recording else "#EFEFF0")
        colour = "#B32D36" if active_recording else "#282828"
        recording.SetForegroundColour(colour)
        recording.icon = icon_bitmap(
            self.FromDIP(16), GLYPHS["stop.fill" if active_recording else "record.circle"], stroke=colour)
        recording.arrow = None if active_recording else icon_bitmap(self.FromDIP(12), GLYPHS["chevron.down"], stroke=colour)
        recording.InvalidateBestSize()
        recording.SetMinSize((recording.DoGetBestSize().width, self.FromDIP(CONTROL_HEIGHT)))
        recording.GetParent().Layout()
        if self.recording_session:
            token, _ = self.recording_session
            recording.Enable(token == self.token and not self.recording_stopping)
        elif self.recording_stopping:
            recording.Disable()
        recording.Refresh()

    def build_test_awake(self, panel, body, icon):
        dip = self.FromDIP
        row = wx.BoxSizer(wx.HORIZONTAL)
        row.Add(wx.StaticBitmap(panel, bitmap=icon), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, dip(8))
        title = DeskLabel(panel, label="保持头显唤醒")
        title.SetFont(desk_font(13))
        row.Add(title, 1, wx.ALIGN_CENTER_VERTICAL)
        self.test_awake_switch = DeskSwitch(panel, "保持头显唤醒")
        self.test_awake_switch.Bind(wx.EVT_BUTTON, self.toggle_test_awake)
        row.Add(self.test_awake_switch, 0, wx.ALIGN_CENTER_VERTICAL)
        self.awake_description = "摘下头显后仍保持唤醒，方便调试，会增加耗电。关闭后恢复原息屏时间。退出电脑端不会自动关闭。"
        note = self.awake_note = DeskLabel(panel, label=self.awake_description)
        note.SetForegroundColour("#747478")
        note.SetFont(desk_font(12))
        body.Add(divider(panel), 0, wx.EXPAND | wx.TOP, dip(16))
        body.Add(row, 0, wx.EXPAND | wx.TOP, dip(16))
        body.Add(note, 0, wx.EXPAND | wx.TOP, dip(6))
        body.AddSpacer(dip(20))
        self.update_test_awake_switch()

    def update_test_awake_switch(self):
        state = self.test_awake_state or {}
        enabled = bool(self.token and state.get("enabled"))
        writing = self.test_awake_future and getattr(self, "test_awake_action", "status") != "status"
        self.paint_switch(self.test_awake_switch, self.test_awake_action == "on" if writing else enabled)
        busy = (getattr(self, "active", False) or getattr(getattr(self, "cleanup", None), "busy", False)
                or (getattr(self, "pending", None) and not self.pending_quiet_status))
        self.test_awake_switch.Enable(bool(self.token and state.get("supported") and not writing and not busy))
        if hasattr(self, "awake_note"):
            note = ("当前头显不支持此功能。" if self.token and state.get("supported") is False
                    else self.awake_description)
            if self.awake_note.GetLabel() != note:
                self.awake_note.SetLabel(note)
                self.wifi_details.Layout()
        if not self.token:
            self.test_awake_switch.SetToolTip("请连接 USB 调试，或在头显中授权 Wi-Fi 无线调试后重试。")
        elif writing:
            progress = "正在开启" if self.test_awake_action == "on" else "正在关闭"
            self.test_awake_switch.SetName("保持头显唤醒，" + progress)
            self.test_awake_switch.SetToolTip(progress + "，等待头显确认")
        elif not state.get("supported"):
            self.test_awake_switch.SetToolTip(state.get("message") or "尚未确认头显支持此功能")

        else:
            self.test_awake_switch.SetToolTip("保持头显唤醒")

    def toggle_test_awake(self, event):
        state = self.test_awake_state or {}
        if not state.get("supported") or not self.available_other_target(allow_quiet_status=True):
            return
        self.request_test_awake("off" if state.get("enabled") else "on")

    def request_test_awake(self, action="status"):
        if self.test_awake_future and (action == "status" or self.test_awake_action != "status"):
            return
        if not self.token or self.closing or self.book.GetSelection() != DEVICE_PAGE:
            return
        token = self.token
        future = (self.awake_worker.submit(desk.test_awake, token, action) if action == "status" else
                  self.awake_worker.submit(events.execute, "其他", "设置头显常亮", desk.test_awake, token, action))
        self.test_awake_action = action
        self.test_awake_future = future
        self.update_test_awake_switch()
        future.add_done_callback(lambda result: wx.CallAfter(self.finish_test_awake, result, token, action))

    def finish_test_awake(self, future, token, action):
        if self.closing or self.test_awake_future is not future or token != self.token:
            return
        self.test_awake_future = None
        try:
            self.test_awake_state = future.result()
        except Exception as exc:
            if action != "status":
                self.toast(str(exc) if isinstance(exc, RuntimeError) else "设置“保持头显唤醒”失败，请刷新后重试。", True)
                self.awake_refresh_pending = True
        else:
            if action != "status" and self.test_awake_state.get("message"):
                supported = self.test_awake_state.get("supported")
                was_applied = self.test_awake_state.get("enabled") == (action == "on")
                self.toast(self.test_awake_state["message"], not supported, info=bool(supported and not was_applied))
        self.update_test_awake_switch()
        if getattr(self, "awake_refresh_pending", False):
            self.awake_refresh_pending = False
            self.request_test_awake()

    def available_other_target(self, *, allow_quiet_status=False):
        if not self.token:
            self.toast("请先连接头显。", True)
            return None
        # Awake requests use a separate queue. desk.bind rechecks the target before writing.
        busy = self.pending and not (allow_quiet_status and self.pending_quiet_status)
        if busy or self.active or self.cleanup.busy:
            self.toast("头显正在处理任务，请稍后重试。", info=True)
            return None
        return self.token

    def show_qr(self, event):
        if getattr(self, "qr_open", False):
            return
        token = self.available_other_target()
        if not token:
            return
        self.qr_open = True
        self.qr_button.Disable()
        self.toast("正在截取头显画面并识别二维码…", info=True)

        def capture():
            value = desk.qr(token)
            if value.get("cleanupPath"):
                desk.qr_cleanup(token, value["cleanupPath"])
            return self.focus_qr(b64decode(value["image"], validate=True))

        def done(image, error):
            try:
                if self.notice_text == "正在截取头显画面并识别二维码…":
                    self.notice.Hide()
                if token != self.token:
                    self.toast("头显连接已变化，请重新读取二维码。", True)
                elif error:
                    self.toast("无法读取或识别头显画面，请保持头显连接并重试。", True)
                elif image is None:
                    self.toast("没检测到完整二维码，请将二维码完整移入头显画面后重试。", True)
                else:
                    self.show_qr_dialog(image)
            finally:
                self.qr_open = False
                self.update_other_controls()

        self.submit(capture, done, refresh_status=False)

    @staticmethod
    def focus_qr(data):
        import zxingcpp
        image = wx.Image(BytesIO(data), wx.BITMAP_TYPE_ANY)
        if not image.IsOk():
            raise ValueError("Invalid capture")
        w, h = image.GetSize()
        grey = memoryview(image.ConvertToGreyscale().GetData()[::3]).cast("B", (h, w))
        boxes = []
        for code in zxingcpp.read_barcodes(grey, formats=zxingcpp.BarcodeFormat.QRCode):
            pos = code.position
            corners = (pos.top_left, pos.top_right, pos.bottom_left, pos.bottom_right)
            xs, ys = [p.x for p in corners], [p.y for p in corners]
            x, y, right, bottom = min(xs), min(ys), max(xs), max(ys)
            if 0 <= x < right <= w and 0 <= y < bottom <= h:
                boxes.append(((right-x)*(bottom-y), x, y, right, bottom))
        if not boxes:
            return None
        _, x, y, right, bottom = max(boxes)
        margin = max(4, max(right-x, bottom-y) // 6)
        x, y = max(0, x-margin), max(0, y-margin)
        return image.GetSubImage(wx.Rect(x, y, min(w, right+margin)-x, min(h, bottom+margin)-y))

    def show_qr_dialog(self, image):
        with wx.Dialog(self, title="头显二维码") as dialog:
            dip = self.FromDIP
            w, h = image.GetSize()
            zoom = dip(430) / max(w, h)
            preview = wx.StaticBitmap(dialog, bitmap=wx.Bitmap(image.Scale(
                max(1, round(w*zoom)), max(1, round(h*zoom)), wx.IMAGE_QUALITY_NEAREST)))
            preview.SetName("头显当前二维码")
            layout = wx.BoxSizer(wx.VERTICAL)
            layout.Add(preview, 0, wx.ALL | wx.ALIGN_CENTER_HORIZONTAL, dip(24))
            layout.Add(dialog_button(dialog, wx.ID_CANCEL, "关闭"), 0,
                       wx.ALIGN_RIGHT | wx.RIGHT | wx.BOTTOM, dip(24))
            dialog.SetSizerAndFit(layout)
            dialog.CentreOnParent()
            dialog.ShowModal()

    def update_clip_actions(self, event=None):
        available = bool(self.clip_image) if self.image_mode else bool(self.clipboard_editor.GetValue())
        self.copy_to_pc.Show(available)
        self.clip_send.Enable(available and bool(self.token))
        self.copy_to_pc.GetParent().Layout()
        if event:
            event.Skip()

    def select_clipboard(self, image):
        self.image_mode = image
        self.update_clip_actions()
        for i, button in enumerate(self.clip_tabs):
            button.set_selected(i == int(image))
        self.clipboard_editor.GetParent().Show(not image)
        self.clip_picture.Show(image)
        host = self.clip_picture.GetParent()
        host.Layout()
        host.FitInside()

    def preview_clipboard(self, bitmap):
        if not bitmap.IsOk() or bitmap.Width * bitmap.Height > 32000000:
            self.toast("图片无效或过大。", True)
            return False
        self.clip_image = bitmap
        self.update_clip_actions()
        scale = min(1, self.FromDIP(58) / bitmap.Height, self.FromDIP(290) / bitmap.Width)
        image = bitmap.ConvertToImage().Scale(max(1, round(bitmap.Width * scale)), max(1, round(bitmap.Height * scale)), wx.IMAGE_QUALITY_HIGH)
        self.clip_preview.SetBitmap(wx.Bitmap(image))
        self.clip_picture.Layout()
        return True

    def transfer_clipboard(self, token, send):
        picture = self.image_mode
        data = BytesIO()
        if send and picture:
            if not self.clip_image:
                self.toast("请先粘贴图片。", True)
                return
            if not self.clip_image.ConvertToImage().SaveFile(data, wx.BITMAP_TYPE_PNG) or data.tell() > 8388608:
                self.toast("图片转换失败或超过 8 MB。", True)
                return
        elif send:
            data.write(self.clipboard_editor.GetValue().encode("utf-8"))
            if data.tell() > 240000:
                self.toast("文字超过 240 KB。", True)
                return
        sequence = ctypes.windll.user32.GetClipboardSequenceNumber()

        def request():
            mode = ("set-" if send else "get-") + ("image" if picture else "text")
            result = subprocess.run([sys.executable, "-B", str(Path(__file__).with_name("clipboard_image.py")), mode, token],
                                    input=data.getvalue(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    creationflags=subprocess.CREATE_NO_WINDOW, check=True, timeout=90)
            reply = result.stdout.strip()
            if send:
                if reply != b"OK":
                    raise RuntimeError("未收到头显剪贴板确认。")
            else:
                content = b64decode(reply, validate=True)
                if not picture:
                    content.decode("utf-8")
            return reply

        def done(reply, error):
            if token != self.token:
                self.toast("头显连接已变化，请重新操作。", True)
            elif error or (send and reply != b"OK"):
                self.toast("剪贴板传输失败，请检查头显连接、内容和权限。", True)
            elif send:
                self.toast("已发送到头显剪贴板。")
            else:
                try:
                    payload = b64decode(reply, validate=True)
                    if picture:
                        if not self.preview_clipboard(wx.Bitmap(wx.Image(BytesIO(payload)))):
                            return
                    else:
                        self.clipboard_editor.SetValue(payload.decode("utf-8"))
                except (ValueError, RuntimeError):
                    self.toast("无法解析头显剪贴板内容。", True)
                    return
                if picture != self.image_mode:
                    self.toast("已读取头显剪贴板。")
                elif sequence == ctypes.windll.user32.GetClipboardSequenceNumber():
                    self.copy_clipboard(None)
                else:
                    self.toast("已读取，电脑剪贴板有新内容，已保留。")

        self.toast("正在发送到头显…" if send else "正在读取头显剪贴板…", info=True)
        self.submit(request, done, log=("其他", "发送头显剪贴板" if send else "读取头显剪贴板"))

    def read_computer_clipboard(self, event):
        if not wx.TheClipboard.Open():
            self.toast("无法读取电脑剪贴板。", True)
            return
        try:
            if self.image_mode:
                picture = wx.BitmapDataObject()
                if not wx.TheClipboard.GetData(picture):
                    self.toast("电脑剪贴板没有图片。", True)
                elif self.preview_clipboard(picture.GetBitmap()):
                    self.toast("已读取电脑剪贴板。")
                return
            data = wx.TextDataObject()
            if wx.TheClipboard.GetData(data):
                self.clipboard_editor.SetValue(data.GetText())
                self.toast("已读取电脑剪贴板。")
            else:
                self.toast("电脑剪贴板没有可读取的文本。", True)
        finally:
            wx.TheClipboard.Close()

    def copy_clipboard(self, event):
        if self.image_mode and not self.clip_image:
            self.toast("请先粘贴图片。", True)
            return
        if not wx.TheClipboard.Open():
            self.toast("无法写入电脑剪贴板。", True)
            return
        try:
            copied = wx.TheClipboard.SetData(wx.BitmapDataObject(self.clip_image) if self.image_mode else wx.TextDataObject(self.clipboard_editor.GetValue()))
            if copied:
                wx.TheClipboard.Flush()
        finally:
            wx.TheClipboard.Close()
        self.toast("已复制到电脑剪贴板。" if copied else "无法写入电脑剪贴板。", not copied)

    def send_clipboard(self, event):
        token = self.available_other_target()
        if token:
            self.transfer_clipboard(token, True)

    def read_clipboard(self, event):
        token = self.available_other_target()
        if token:
            self.transfer_clipboard(token, False)

    def cast_route(self, target=None):
        from cast_bridge import cast_addresses, cast_target
        target = target or cast_target(self.auto_status, self.direct_state)
        now = monotonic()
        status_fresh = (self.cast_status_checked_at is not None and now - self.cast_status_checked_at <= 15)
        direct_fresh = (self.cast_direct_checked_at is not None and now - self.cast_direct_checked_at <= 15)
        address, fallback = cast_addresses(self.auto_status, self.direct_state, target,
                                           status_fresh=status_fresh, direct_fresh=direct_fresh)
        return target, address, fallback

    def open_live_capture(self, event):
        from cast_bridge import Receiver
        if self.live_capture:
            self.live_capture.command("raise")
            return
        target, address, fallback = self.cast_route()
        task = events.Task("截图、录屏与投屏", "查看头显实时画面")
        task.emit("连接画面", "running", "CAST_CONNECT", "正在连接 PICO 视频投屏。" if address else "正在查找当前头显的局域网投屏地址。")
        try:
            receiver = Receiver(address or "auto", self.media_folder,
                                lambda source, action: wx.CallAfter(self.cast_event, source, action), fallback=fallback)
        except (OSError, ValueError, KeyError):
            task.finish("failed", "CAST_START_FAILED", "视频接收器启动失败。")
            self.toast("视频接收器启动失败，请检查安装文件和本机存储权限。", True)
            return
        receiver.target = target
        receiver.route_refresh_at = 0
        self.live_capture = receiver
        receiver.tasks["cast"] = task
        self.toast("正在连接头显视频，请留意头显中的投屏确认提示。" if address else
                   "正在查找当前头显的局域网投屏地址，请检查头显网络连接。", info=True)
        wx.CallLater(30000, self.cast_start_timeout, receiver)

    def cast_start_timeout(self, receiver):
        if (self and self.live_capture is receiver and not receiver.ready and not receiver.exiting
                and receiver.process.poll() is None):
            receiver.start_timed_out = True
            receiver.process.terminate()

    def cast_event(self, receiver, action):
        if not self or self.live_capture is not receiver:
            return
        tasks = receiver.tasks
        if action == "ready":
            receiver.ready = True
        elif action.startswith("cast-prepare:"):
            from cast_bridge import cast_target, cast_url
            token = receiver.target
            ip = action.partition(":")[2]
            url = cast_url(ip)
            if (not token or not url or url != f"http://{ip}:3342/cast"
                    or cast_target(self.auto_status, self.direct_state) != token):
                return
            _, address, fallback = self.cast_route(token)
            if url not in (address, fallback):
                return
            deadline = monotonic() + 15

            def cancelled():
                if (not self or self.live_capture is not receiver or receiver.target != token
                        or getattr(receiver, "closing", False) or receiver.exiting
                        or monotonic() >= deadline
                        or cast_target(self.auto_status, self.direct_state) != token):
                    return True
                _, current, alternate = self.cast_route(token)
                return url not in (current, alternate)

            def prepare():
                if cancelled():
                    return
                try:
                    desk.prepare_cast(token, ip, cancelled=cancelled)
                except Exception:
                    pass

            Thread(target=prepare, daemon=True).start()
        elif action == "cast-resolve":
            if getattr(receiver, "closing", False) or receiver.exiting:
                return
            target, address, fallback = self.cast_route(receiver.target)
            receiver.target = target
            route = "|".join(filter(None, (address, fallback))) if address else "none"
            receiver.command("route:" + route)
            now = monotonic()
            if now >= receiver.route_refresh_at:
                receiver.route_refresh_at = now + 6
                if not (self.pending or self.active or self.direct_busy or self.setup_pair_token or self.reconnect_requested):
                    self.start(quiet=True)
                self.direct_request("status")
        elif action == "close":
            receiver.command("close")
        elif action == "cast-closing":
            receiver.closing = True
        elif action == "cast-interrupted" and (getattr(receiver, "closing", False) or receiver.exiting):
            return
        elif action == "cast-waiting":
            if "cast" not in tasks:
                tasks["cast"] = events.Task("截图、录屏与投屏", "实时画面连接")
            tasks["cast"].emit("等待网页投屏", "running", "CAST_WAITING", "正在等待头显网页投屏连接，并自动重试。",
                               "如果画面打不开，请在头显端开启「投屏至网页」。")
        elif fullmatch(r"cast-network:ERR_[A-Z0-9_]{1,64}", action):
            code = action.partition(":")[2]
            task = tasks.pop("cast", None) or events.Task("截图、录屏与投屏", "实时画面连接")
            message, advice = {
                "ERR_CAST_ADDRESS_UNAVAILABLE": ("暂未获得当前头显的局域网投屏地址。", "请连接当前头显并确认两端在同一局域网，然后重试。"),
                "ERR_CONNECTION_REFUSED": ("头显拒绝网页连接，自动重连已超时。", "如果画面打不开，请在头显端开启「投屏至网页」。"),
                "ERR_TIMED_OUT": ("等待头显网页投屏连接超时（ERR_TIMED_OUT）。", "请确认两端在同一局域网、防火墙允许连接，并在头显端开启「投屏至网页」。"),
                "ERR_CONNECTION_TIMED_OUT": ("等待头显网页投屏连接超时（ERR_CONNECTION_TIMED_OUT）。", "请确认两端在同一局域网、防火墙允许连接，并在头显端开启「投屏至网页」。"),
                "ERR_CAST_DECLINED": ("头显未接受投屏请求。", "请重试并留意头显中的确认提示。"),
                "ERR_CAST_VIDEO_TIMEOUT": ("已打开投屏网页，但等待视频画面超时。", "请检查头显中的投屏确认提示。"),
            }.get(code, (f"网页投屏连接失败（{code}）。", "请检查头显网页投屏服务、局域网和防火墙。"))
            task.finish("failed", code, message, advice)
            if code == "ERR_CAST_ADDRESS_UNAVAILABLE":
                self.toast(message + advice, True)
        elif action == "cast-release-confirmed":
            task = events.Task("截图、录屏与投屏", "退出实时画面")
            task.finish(code="CAST_RELEASED", message="投屏网页已返回「建立投屏」页面。")
        elif action.startswith("cast-release-unconfirmed"):
            code, message = {
                "control": ("CAST_RELEASE_CONTROL", "投屏网页未显示「结束投屏」按钮。"),
                "dialog": ("CAST_RELEASE_DIALOG", "已点击「结束投屏」，网页未显示确认按钮。"),
                "receipt": ("CAST_RELEASE_RECEIPT", "已请求结束投屏，尚未收到网页确认。"),
            }.get(action.partition(":")[2], ("CAST_RELEASE_PAGE", "投屏网页不可用，无法确认结束状态。"))
            advice = "请在头显中查看投屏状态。"
            task = events.Task("截图、录屏与投屏", "退出实时画面")
            task.finish("failed", code, message, advice)
            self.toast(message + advice, True)
        elif action == "exited":
            self.live_capture = None
            failed = not receiver.ready or receiver.process.returncode != 0
            for key, task in tasks.items():
                if key == "cast" and getattr(receiver, "start_timed_out", False):
                    task.finish("failed", "CAST_START_TIMEOUT", "视频接收器启动超时，尚未连接头显。")
                elif key == "cast" and not failed:
                    task.finish("cancelled", "CAST_CANCELLED", "已停止等待头显画面。")
                else:
                    task.finish("failed", "CAST_EXIT", "视频接收器已退出，操作未完成。")
            if receiver.exiting:
                self.exit_application()
            elif getattr(receiver, "start_timed_out", False):
                self.toast("视频接收器启动超时，请重新打开实时画面。", True)
            elif failed:
                self.toast("视频接收器异常退出，请重新打开实时画面。", True)
        else:
            kind, _, state = action.partition("-")
            label = {"screenshot": "实时画面截图", "recording": "实时画面录屏", "cast": "头显投屏"}.get(kind)
            if not label:
                return
            if state == "started":
                tasks[kind] = events.Task("截图、录屏与投屏", label)
                tasks[kind].emit(label, "running", "CAST_STARTED", label + "已开始。")
            elif state in ("playing", "saved", "interrupted", "failed"):
                task = tasks.pop(kind, None) or events.Task("截图、录屏与投屏", label)
                if kind == "cast" and state == "interrupted":
                    task.finish("failed", "CAST_INTERRUPTED", "头显视频播放已中断。", "请检查头显投屏状态后重试。")
                elif state in ("interrupted", "failed"):
                    task.finish("failed", "CAST_" + state.upper(), label + "未完成，请重试。")
                elif state == "playing":
                    task.finish(code="CAST_PLAYING", message="已收到头显视频。")
                else:
                    task.finish(code="CAST_SAVED", message=label + "已保存到电脑。")
                    self.refresh_media_previews()

    def capture_headset(self, event):
        if self.capture_in_progress:
            return
        token = self.available_other_target()
        if not token:
            return

        def capture():
            with events.phase("获取画面", "CAPTURE_READ", "正在获取头显截图。", "请检查头显连接。"):
                data = b64decode(desk.capture(token)["image"], validate=True)
                if data.startswith(b"\xff\xd8"):
                    suffix = ".jpg"
                elif data.startswith(b"\x89PNG\r\n\x1a\n"):
                    suffix = ".png"
                else:
                    raise ValueError("Invalid screenshot")
            with events.phase("保存截图", "CAPTURE_SAVE", "正在保存截图到本机。", "请检查电脑存储空间。"):
                self.media_folder.mkdir(parents=True, exist_ok=True)
                path = self.media_folder / (strftime("截图-%Y%m%d-%H%M%S-") + uuid4().hex[:8] + suffix)
                with path.open("xb") as target:
                    target.write(data)

        def done(_, error):
            self.capture_in_progress = False
            self.update_other_controls()
            if error:
                self.toast("截图失败，请检查头显连接和电脑存储空间。", True)
                return
            self.refresh_media_previews()
            self.toast("截图已保存到电脑。")

        self.capture_in_progress = True
        self.update_other_controls()
        self.toast("正在获取头显截图…", info=True)
        self.submit(capture, done, log=("截图、录屏与投屏", "头显截图"))

    def toggle_headset_recording(self, event):
        token = self.token
        if not token or self.recording_stopping:
            return
        if self.recording_session:
            target, session = self.recording_session
            if token != target or self.recording_stopping:
                return
            self.recording_stopping = True
            self.recording_button.SetLabel("保存中…")
            self.toast("正在停止录制…", info=True)
            future = self.media_worker.submit(events.execute, "截图、录屏与投屏", "请求停止头显录制",
                                              desk.recording, target, session, "stop")
            future.add_done_callback(lambda result: wx.CallAfter(self.recording_stop_done, session, result))
        else:
            if not self.available_other_target():
                return
            menu = wx.Menu()
            try:
                identity = self.auto_status.get("deviceIdentity") or {}
                model = identity.get("model") or self.auto_status.get("model")
                quest = self.auto_status.get("vendor") == "quest"
                selectable = model in ("B3110", "PICO Space Pro") or quest
                choices = (("4K", "4K（3840×2160） 30 帧"), ("2K", "2K（2560×1440） 30 帧")) if selectable else ((None, "系统默认"),)
                for quality, label in choices:
                    item = menu.Append(wx.ID_ANY, label)
                    menu.Bind(wx.EVT_MENU, lambda _, value=quality: self.start_headset_recording(token, value), item)
                self.recording_button.PopupMenu(menu, (0, self.recording_button.GetSize().height))
            finally:
                menu.Destroy()
        self.update_other_controls()

    def start_headset_recording(self, token, quality):
        if self.recording_session or self.recording_stopping or self.token != token or not self.available_other_target():
            return
        session = uuid4().hex
        self.recording_session = (token, session)
        self.recording_button.SetLabel("停止录制")
        self.toast("正在启动头显" + (f" {quality} " if quality else "") + "录制，最长 3 分钟。", info=True)
        future = self.media_worker.submit(events.execute, "截图、录屏与投屏", "头显录制",
                                          desk.recording, token, session, "start", quality)
        future.add_done_callback(lambda result: wx.CallAfter(self.recording_done, session, result))
        self.update_other_controls()

    def recording_stop_done(self, session, future):
        if self.closing or not self.recording_session or self.recording_session[1] != session:
            return
        if future.exception() is not None:
            self.recording_stopping = False
            self.recording_button.SetLabel("停止录制")
            self.update_other_controls()
            self.toast("无法停止录制，请检查头显连接后重试。", True)
        else:
            self.toast("已请求停止录制，正在保存视频…", info=True)

    def recording_done(self, session, future):
        if self.closing or not self.recording_session or self.recording_session[1] != session:
            return
        self.recording_session = None
        self.recording_stopping = False
        self.recording_button.SetLabel("一键录制")
        self.update_other_controls()
        try:
            if not future.result().get("path"):
                raise RuntimeError("未收到录制文件。")
        except Exception as exc:
            message = str(exc)
            if not message.startswith(("录制清晰度设置失败", "当前 PICO 头显尚未支持", "录制文件已保存到本机", "头显正在录制或切换清晰度")):
                message = "录制失败，请检查头显连接和电脑存储空间。"
            self.refresh_media_previews()
            self.toast(message, True)
            return
        self.refresh_media_previews()
        self.toast("录制已保存到电脑。")

    def refresh_media_previews(self):
        try:
            entries = sorted(
                ((path.stat().st_mtime, path) for path in self.media_folder.iterdir()
                 if path.suffix.lower() in {".png", ".jpg", ".jpeg", ".mp4"} and path.is_file()),
                reverse=True,
            )[:3]
        except OSError:
            entries = []
        self.media_paths = [path for _, path in entries]
        self.media_entries = entries
        self.media_empty.Show(not entries)
        self.media_grid.Show(bool(entries))
        self.layout_media_previews()
        scroller = self.recent_media.GetParent()
        scroller.Layout()
        scroller.FitInside()

    def resize_media_previews(self, event):
        event.Skip()
        if self.closing:
            return
        width = self.recent_media.GetClientSize().width
        if width != self.media_card_width:
            self.layout_media_previews()
            self.recent_media.GetParent().Layout()
            self.recent_media.GetParent().FitInside()

    def layout_media_previews(self):
        dip = self.FromDIP
        width = self.recent_media.GetClientSize().width
        self.media_card_width = width
        preview_width = max(1, (width - 2 * dip(10)) // 3 - 2*dip(8))
        height = max(dip(56), round(preview_width * 9 / 16))
        card_height = height + 2*dip(8) + dip(6) + self.media_cards[0].GetCharHeight()
        self.media_empty.SetMinSize((1, card_height))
        for index, card in enumerate(self.media_cards):
            card.SetMinSize((1, card_height))
            card.Show(index < len(self.media_entries))
            if index >= len(self.media_entries):
                continue
            timestamp, path = self.media_entries[index]
            video = path.suffix.lower() == ".mp4"
            stamp = localtime(timestamp)
            label = f"{stamp.tm_mon}月{stamp.tm_mday}日 {stamp.tm_hour:02}:{stamp.tm_min:02}"
            card.SetName(f"打开{'录屏' if video else '截图'} · {label}")
            card.SetToolTip(path.name)
            card.SetBitmap(self.media_card_bitmap(path, timestamp, preview_width, height))
            card.managed = self.media_is_managed(path)
            duration = self.media_duration(path, timestamp) if video else None
            if duration is not None:
                label += f"  {duration // 60:02}:{duration % 60:02}"
            card.caption = label
            card.sync_hover()
        self.media_grid.Layout()
        self.recent_media.Layout()

    @staticmethod
    @lru_cache(maxsize=12)
    def media_duration(path, timestamp):
        def atoms(source, end):
            while source.tell() + 8 <= end:
                begin = source.tell()
                header = source.read(8)
                size, kind = int.from_bytes(header[:4], "big"), header[4:]
                if size == 1:
                    size = int.from_bytes(source.read(8), "big")
                finish = begin + size if size else end
                if not source.tell() <= finish <= end:
                    return
                yield kind, finish
                source.seek(finish)

        try:
            with path.open("rb") as source:
                end = source.seek(0, os.SEEK_END)
                source.seek(0)
                for kind, movie_end in atoms(source, end):
                    if kind != b"moov":
                        continue
                    for kind, header_end in atoms(source, movie_end):
                        if kind != b"mvhd":
                            continue
                        header = source.read(min(32, header_end - source.tell()))
                        if not header or header[0] not in (0, 1):
                            return None
                        offset, length = (20, 8) if header[0] else (12, 4)
                        if len(header) < offset + 4 + length:
                            return None
                        timescale = int.from_bytes(header[offset:offset+4], "big")
                        ticks = int.from_bytes(header[offset+4:offset+4+length], "big")
                        if timescale and ticks != (1 << (length * 8)) - 1:
                            return round(ticks / timescale)
        except OSError:
            pass
        return None

    @staticmethod
    def media_is_managed(path):
        if path.suffix.lower() == ".mp4":
            return fullmatch(r"[0-9a-f]{32}\.mp4", path.name) is not None
        return fullmatch(r"截图-\d{8}-\d{6}-[0-9a-f]{8}\.(?:png|jpg)", path.name) is not None

    def show_media_options(self, index):
        if not 0 <= index < len(self.media_paths) or not self.media_is_managed(self.media_paths[index]):
            return
        menu = wx.Menu()
        try:
            item = menu.Append(wx.ID_ANY, "移到本机回收站")
            menu.Bind(wx.EVT_MENU, lambda _: self.trash_media_at(index), item)
            self.media_cards[index].PopupMenu(menu)
        finally:
            menu.Destroy()

    def trash_media_at(self, index):
        if 0 <= index < len(self.media_paths):
            path = self.media_paths[index]
            kind = "recordings" if path.suffix.lower() == ".mp4" else "screenshots"
            self.clear_media("computer", kind, selected=path)

    @staticmethod
    def video_thumbnail(path, width, height):
        """Use the registered Windows Shell thumbnail provider, if available."""
        from ctypes import wintypes
        from uuid import UUID

        class Size(ctypes.Structure):
            _fields_ = [("cx", ctypes.c_long), ("cy", ctypes.c_long)]

        class Bitmap(ctypes.Structure):
            _fields_ = [("type", ctypes.c_long), ("width", ctypes.c_long), ("height", ctypes.c_long),
                        ("stride", ctypes.c_long), ("planes", wintypes.WORD), ("bits", wintypes.WORD),
                        ("pixels", ctypes.c_void_p)]

        class BitmapInfoHeader(ctypes.Structure):
            _fields_ = [("size", wintypes.DWORD), ("width", ctypes.c_long), ("height", ctypes.c_long),
                        ("planes", wintypes.WORD), ("bits", wintypes.WORD), ("compression", wintypes.DWORD),
                        ("image_size", wintypes.DWORD), ("xppm", ctypes.c_long), ("yppm", ctypes.c_long),
                        ("used", wintypes.DWORD), ("important", wintypes.DWORD)]

        class BitmapInfo(ctypes.Structure):
            _fields_ = [("header", BitmapInfoHeader), ("colors", wintypes.DWORD * 3)]

        try:
            shell, ole, gdi = ctypes.windll.shell32, ctypes.windll.ole32, ctypes.windll.gdi32
            shell.SHCreateItemFromParsingName.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p, ctypes.c_void_p,
                                                         ctypes.POINTER(ctypes.c_void_p)]
            gdi.GetObjectW.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p]
            gdi.CreateCompatibleDC.argtypes = [wintypes.HDC]
            gdi.CreateCompatibleDC.restype = wintypes.HDC
            gdi.DeleteDC.argtypes = [wintypes.HDC]
            gdi.DeleteObject.argtypes = [wintypes.HANDLE]
            gdi.GetDIBits.argtypes = [wintypes.HDC, wintypes.HANDLE, wintypes.UINT, wintypes.UINT,
                                     ctypes.c_void_p, ctypes.POINTER(BitmapInfo), wintypes.UINT]
            initialized = ole.CoInitializeEx(None, 2) in (0, 1)
            item, handle, dc = ctypes.c_void_p(), ctypes.c_void_p(), None
            try:
                iid = (ctypes.c_ubyte * 16).from_buffer_copy(UUID("bcc18b79-ba16-442f-80c4-8a59c30c463b").bytes_le)
                if shell.SHCreateItemFromParsingName(str(path), None, ctypes.byref(iid), ctypes.byref(item)) != 0:
                    return None
                vtable = ctypes.cast(item, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
                get_image = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, Size, ctypes.c_int,
                                               ctypes.POINTER(ctypes.c_void_p))(vtable[3])
                if get_image(item, Size(width, height), 0x8, ctypes.byref(handle)) != 0:
                    return None
                info = Bitmap()
                if not gdi.GetObjectW(handle, ctypes.sizeof(info), ctypes.byref(info)) or info.width <= 0 or info.height <= 0:
                    return None
                dib = BitmapInfo()
                dib.header.size = ctypes.sizeof(BitmapInfoHeader)
                dib.header.width, dib.header.height = info.width, -info.height
                dib.header.planes, dib.header.bits = 1, 32
                pixels = (ctypes.c_ubyte * (info.width * info.height * 4))()
                dc = gdi.CreateCompatibleDC(None)
                if not dc or not gdi.GetDIBits(dc, handle, 0, info.height, pixels, ctypes.byref(dib), 0):
                    return None
                raw = bytes(pixels)
                rgb = bytearray(info.width * info.height * 3)
                rgb[0::3], rgb[1::3], rgb[2::3] = raw[2::4], raw[1::4], raw[0::4]
                image = wx.Image(info.width, info.height)
                image.SetData(bytes(rgb))
                return wx.Bitmap(image)
            finally:
                if dc:
                    gdi.DeleteDC(dc)
                if handle:
                    gdi.DeleteObject(handle)
                if item:
                    vtable = ctypes.cast(item, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
                    ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtable[2])(item)
                if initialized:
                    ole.CoUninitialize()
        except (OSError, AttributeError, ValueError, wx.wxAssertionError):
            return None

    @lru_cache(maxsize=3)
    def media_card_image(self, path, timestamp):
        if path.suffix.lower() == ".mp4":
            thumbnail = self.video_thumbnail(path, 1024, 576)
            return thumbnail.ConvertToImage() if thumbnail else None
        try:
            with wx.LogNull():
                image = wx.Image(str(path), IMAGE_TYPES[path.suffix.lower()])
            if image.IsOk():
                largest = max(image.Width, image.Height)
                if largest > 1600:
                    ratio = 1600 / largest
                    return image.Scale(max(1, round(image.Width * ratio)),
                                       max(1, round(image.Height * ratio)), wx.IMAGE_QUALITY_HIGH)
                return image
        except (OSError, wx.wxAssertionError):
            pass
        return None

    @lru_cache(maxsize=12)
    def media_card_bitmap(self, path, timestamp, width, height):
        dip = self.FromDIP
        video = path.suffix.lower() == ".mp4"
        bitmap = wx.Bitmap(width, height, 24)
        dc = wx.MemoryDC(bitmap)
        dc.SetBackground(wx.Brush("#000000"))
        dc.Clear()
        image = self.media_card_image(path, timestamp)
        if image and image.IsOk():
            scale = max(width / image.Width, height / image.Height)
            w, h = max(width, round(image.Width * scale)), max(height, round(image.Height * scale))
            cropped = image.Scale(w, h, wx.IMAGE_QUALITY_HIGH).GetSubImage(
                wx.Rect((w - width) // 2, (h - height) // 2, width, height))
            dc.DrawBitmap(wx.Bitmap(cropped), 0, 0)
        if video:
            gc = wx.GraphicsContext.Create(dc)
            if gc:
                radius = min(dip(22), width / 2, height / 2)
                cx, cy = width / 2, height / 2
                gc.SetPen(wx.TRANSPARENT_PEN)
                gc.SetBrush(wx.Brush(wx.Colour(0, 0, 0, 173)))
                gc.DrawEllipse(cx - radius, cy - radius, radius * 2, radius * 2)
                triangle = gc.CreatePath()
                triangle.MoveToPoint(cx - radius * 0.26, cy - radius * 0.46)
                triangle.AddLineToPoint(cx + radius * 0.48, cy)
                triangle.AddLineToPoint(cx - radius * 0.26, cy + radius * 0.46)
                triangle.CloseSubpath()
                gc.SetBrush(wx.Brush("#FFFFFF"))
                gc.FillPath(triangle)
                del gc
        dc.SelectObject(wx.NullBitmap)
        mask = rounded_bitmap(width, height, "#000000", ((0, 0, width, height, dip(7), "#FFFFFF"),))
        rounded = bitmap.ConvertToImage()
        rounded.SetAlpha(mask.ConvertToImage().GetData()[::3])
        return wx.Bitmap(rounded)

    def open_media_at(self, index):
        if not 0 <= index < len(self.media_paths):
            return
        path = self.media_paths[index]
        if path.suffix.lower() == ".mp4":
            if not path.is_file():
                self.toast("无法打开文件，请检查文件是否已被移动或删除。", True)
                self.refresh_media_previews()
                return
            self.show_file_preview(path.name, None, path)
            return
        try:
            os.startfile(path)
        except OSError:
            self.toast("无法打开文件，请检查文件是否已被移动或删除。", True)
            self.refresh_media_previews()

    def open_media_folder(self, event):
        try:
            self.media_folder.mkdir(parents=True, exist_ok=True)
            os.startfile(self.media_folder)
        except OSError:
            self.toast("无法打开截图与录屏文件夹，请检查电脑存储权限。", True)

    def submit_local_media(self, action, done, *, log=None):
        # Device polling owns self.pending. Local file work must not replace it.
        def deliver(future):
            if self.closing:
                return
            try:
                result = future.result()
            except Exception as exc:
                done(None, str(exc) or "操作失败")
            else:
                done(result, "")
            finally:
                # Confirmation can submit the second phase before this returns.
                if self.local_media_pending is future:
                    self.local_media_pending = None

        future = (self.media_worker.submit(events.execute, *log, action)
                  if log else self.media_worker.submit(action))
        self.local_media_pending = future
        future.add_done_callback(lambda f: wx.CallAfter(deliver, f))

    def clear_media(self, location, kind, *, selected=None):
        if self.recording_session:
            self.toast("请先结束录制，再清除文件。", True)
            return
        local = location == "computer"
        if local and self.local_media_pending is not None:
            self.toast("正在处理本机媒体，请稍候。", info=True)
            return
        if not local and (self.pending or self.active or self.cleanup.busy):
            self.toast("当前有任务正在处理，请稍后重试。", True)
            return
        token = self.available_other_target() if location == "headset" else None
        if location == "headset" and not token:
            return
        submit = self.submit_local_media if local else self.submit
        label = "截图" if kind == "screenshots" else "录屏"
        extensions = {".png", ".jpg", ".jpeg"} if kind == "screenshots" else {".mp4"}

        def local_snapshot():
            try:
                return {p: (p.stat().st_size, p.stat().st_mtime_ns) for p in self.media_folder.iterdir()
                        if (selected is None or p == selected) and p.suffix.lower() in extensions
                        and p.is_file() and not p.is_symlink() and self.media_is_managed(p)}
            except FileNotFoundError:
                return {}

        def planned(plan, error):
            if error or (token and token != self.token):
                self.toast("无法读取文件，请检查连接后重试。", True)
                return
            count = plan["count"] if token else len(plan)
            if not count:
                self.toast(f"没有可清除的{label}。", info=True)
                return
            scope = ("头显中匹配的" + label + "将被永久删除，无法恢复。" if token else
                     f"电脑目录 {self.media_folder} 中由本应用生成的{label}将移入回收站。")
            with wx.MessageDialog(self, f"共 {count} 个文件。\n\n{scope}", "确认清除" + label,
                                  wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING) as dialog:
                dialog.SetYesNoLabels("清除", "取消")
                if dialog.ShowModal() != wx.ID_YES:
                    return
            if self.recording_session or (token and token != self.token):
                self.toast("设备状态已变化，请重新操作。", True)
                return

            def clear():
                if token:
                    return (desk.clear_screenshots if kind == "screenshots" else desk.clear_recordings)(token, plan["stamp"])
                if local_snapshot() != plan:
                    raise RuntimeError("media changed")
                script = ("$ErrorActionPreference = 'Stop'; Add-Type -AssemblyName Microsoft.VisualBasic; "
                          "$paths = [Console]::In.ReadToEnd() | ConvertFrom-Json; "
                          "foreach ($p in $paths) { "
                          "[Microsoft.VisualBasic.FileIO.FileSystem]::DeleteFile($p, "
                          "[Microsoft.VisualBasic.FileIO.UIOption]::OnlyErrorDialogs, "
                          "[Microsoft.VisualBasic.FileIO.RecycleOption]::SendToRecycleBin, "
                          "[Microsoft.VisualBasic.FileIO.UICancelOption]::ThrowException) }")
                subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                               input=json.dumps([str(p) for p in plan]), text=True, capture_output=True,
                               check=True, creationflags=subprocess.CREATE_NO_WINDOW)
                return {"count": len(plan)}

            def cleared(result, failure):
                if not token:
                    self.refresh_media_previews()
                if token and token == self.token and not failure:
                    self.cleanup.invalidate_protection_tree()
                    self.file_refresh_needed = True
                if failure:
                    self.toast("清除未完成，请检查文件状态或回收站后重试。", True)
                else:
                    self.toast(f"已清除 {result['count']} 个{label}。")

            self.toast(f"正在清除{label}…", info=True)
            submit(clear, cleared, log=("截图、录屏与投屏", "清理录屏" if kind == "recordings" else "清理截图"))

        submit(lambda: desk.capture_plan(token, kind) if token else local_snapshot(), planned)

    def update_storages(self, targets):
        selected_ids = [self.selected_storage(control) for control in (self.install_storage, self.file_storage)]
        previous_file_id = selected_ids[1]
        self.storage_targets = [item for item in targets if item.get("id") and item.get("name")]
        self.storage_ids = [item["id"] for item in self.storage_targets]
        for control, storage_id in zip((self.install_storage, self.file_storage), selected_ids):
            control.Set([item["name"] for item in self.storage_targets])
            control.SetSelection(self.storage_ids.index(storage_id) if storage_id in self.storage_ids else 0)
        if previous_file_id not in self.storage_ids:
            self.close_file_preview()
            self.clear_file_selection()
            self.file_directory_cache.clear()
            self.file_route_generation += 1
            self.file_next_route = None
            self.file_ready = False
            self.file_items = []
            self.file_path = ""
            self.file_refresh_needed = True
            self.render_files()

    def selected_storage(self, control):
        index = control.GetSelection()
        return self.storage_ids[index] if 0 <= index < len(self.storage_ids) else "internal"

    def add_assistant_help(self, parent, row):
        dip = parent.FromDIP
        button = DeskHelpButton(parent, "头显助手连接说明")
        button.SetToolTip("查看头显助手连接说明")
        button.Bind(wx.EVT_BUTTON, self.show_assistant_guide)
        row.Add(button, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, dip(4))

    def show_assistant_guide(self, event):
        self.show_help_dialog("头显助手连接说明", (
            "“未连接”表示这台电脑还没与头显助手建立通信。“待核验”表示本机有配对记录，仍需头显确认。只要 USB 或 Wi-Fi 调试已连接，仍可安装和卸载应用、管理文件、清理空间、截图和录屏。",
            "以下操作需要头显助手通信",
            "• 每台头显只配对一台电脑。更换电脑前，请在头显助手中解除原配对。",
            "• 在头显上单独断开这台电脑的 Wi-Fi 调试。",
            "• 在头显上更新电脑名称、系统类型和 USB 调试状态。",
            "用不到以上功能时，可以在头显上退出助手，无需让它一直在后台运行。",
            "需要连接时，请让电脑和头显接入同一局域网，保持电脑客户端运行，并打开头显助手。",
        ), heading=1)

    def show_original_guide(self, event):
        self.show_help_dialog("原包安装说明", ("开启后，下一批应用会保留原始 APK 和签名，自动匹配 OBB 数据包，不做平台转换。加入安装队列后，开关会自动关闭。",
                         "仅在确认应用来源可信、适合直接安装时开启。Quest 专用应用即使安装成功，也可能无法在 PICO 上运行。"))

    def show_help_dialog(self, title, lines, heading=None):
        with wx.Dialog(self, title=title) as dialog:
            layout = wx.BoxSizer(wx.VERTICAL)
            for index, text in enumerate(lines):
                line = DeskLabel(dialog)
                if index == heading:
                    line.SetFont(desk_font(14, True))
                dc = wx.ClientDC(line)
                dc.SetFont(line.GetFont())
                line.SetLabelText(wordwrap(text, dialog.FromDIP(400), dc))
                layout.Add(line, 0, wx.LEFT | wx.RIGHT | wx.TOP, dialog.FromDIP(16))
            layout.Add(dialog_button(dialog, wx.ID_CANCEL, "知道了"), 0, wx.ALL | wx.ALIGN_RIGHT, dialog.FromDIP(16))
            dialog.SetSizerAndFit(layout)
            dialog.CentreOnParent()
            dialog.ShowModal()

    def show_install_guide(self, event):
        with wx.Dialog(self, title="安装说明", style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER) as dialog:
            dip = dialog.FromDIP
            layout = wx.BoxSizer(wx.VERTICAL)
            body = DeskScroller(dialog, style=wx.VSCROLL | wx.BORDER_NONE)
            body.SetScrollRate(0, dip(12))
            content = scroll_contents(body, 18)
            for title, steps in (
                ("安装 APK、ZIP 或文件夹", (
                    "连接头显，确认目标设备。将可信的 APK、ZIP 或文件夹拖入安装区，也可以点击「选择文件」或「选择文件夹」。拖入后即开始安装。",
                    "每个文件夹只放一个应用，保留 APK 和配套的 OBB 数据包。安装进度见队列，完成后可在「操作日志」查看结果。",
                )),
            ):
                heading = DeskLabel(body, label=title)
                heading.SetFont(desk_font(16, True))
                content.Add(heading, 0, wx.BOTTOM, dip(10))
                for number, text in enumerate(steps, 1):
                    line = DeskLabel(body)
                    dc = wx.ClientDC(line)
                    dc.SetFont(line.GetFont())
                    line.SetLabelText(wordwrap(f"{number}. {text}", dip(450), dc))
                    content.Add(line, 0, wx.BOTTOM, dip(12))
            layout.Add(body, 1, wx.EXPAND | wx.LEFT | wx.TOP | wx.BOTTOM, dip(18))
            footer = wx.BoxSizer(wx.HORIZONTAL)
            download = dialog_button(dialog, wx.ID_ANY, "overport 官方下载")
            download.Bind(wx.EVT_BUTTON, lambda _: wx.LaunchDefaultBrowser("https://github.com/ovrport/app/releases/latest"))
            footer.Add(download, 0, wx.ALIGN_CENTER_VERTICAL)
            footer.AddStretchSpacer()
            footer.Add(dialog_button(dialog, wx.ID_CANCEL, "关闭"))
            layout.Add(footer, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, dip(18))
            dialog.SetSizer(layout)
            dialog.SetMinClientSize(dip((520, 240)))
            dialog.SetClientSize(dip((520, 300)))
            body.FitInside()
            dialog.CentreOnParent()
            dialog.ShowModal()

    def show_quest_guide(self, event):
        with wx.Dialog(self, title="Quest 应用转 PICO 应用说明", style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER) as dialog:
            dip = dialog.FromDIP
            layout = wx.BoxSizer(wx.VERTICAL)
            body = DeskScroller(dialog, style=wx.VSCROLL | wx.BORDER_NONE)
            body.SetScrollRate(0, dip(12))
            content = scroll_contents(body, 18)
            lines = (
                "需要转换 Quest 应用时，请先完成转换，再回到 VR LinkDesk 安装。普通 APK、ZIP 或文件夹不需要这个流程。",
                "1. 在电脑上打开 overport，选择需要转换的 Quest APK，完成 Quest 转 PICO。",
                "2. 等待 overport 完成转换并导出结果。请保留原 APK 和配套数据包，不要覆盖原文件。",
                "3. 回到 VR LinkDesk，保持「原包安装」关闭，把转换后的 APK 或应用文件夹拖入安装区。",
                "4. VR LinkDesk 会核对转换结果、匹配数据包并开始安装。",
            )
            for text in lines:
                line = DeskLabel(body); dc = wx.ClientDC(line); dc.SetFont(line.GetFont())
                line.SetLabelText(wordwrap(text, dip(515), dc)); content.Add(line, 0, wx.BOTTOM, dip(12))
            layout.Add(body, 1, wx.EXPAND | wx.LEFT | wx.TOP | wx.BOTTOM, dip(18))
            footer = wx.BoxSizer(wx.HORIZONTAL)
            download = dialog_button(dialog, wx.ID_ANY, "overport 官方下载")
            download.Bind(wx.EVT_BUTTON, lambda _: wx.LaunchDefaultBrowser("https://github.com/ovrport/app/releases/latest"))
            footer.Add(download, 0, wx.ALIGN_CENTER_VERTICAL)
            footer.AddStretchSpacer()
            footer.Add(dialog_button(dialog, wx.ID_CANCEL, "关闭"))
            layout.Add(footer, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, dip(18))
            dialog.SetSizer(layout); dialog.SetMinClientSize(dip((580, 320))); dialog.SetClientSize(dip((590, 420))); body.FitInside()
            dialog.CentreOnParent()
            dialog.ShowModal()

    @staticmethod
    def section_pages(parent, labels, default):
        book = wx.Simplebook(parent)
        parent.GetSizer().Add(book, 1, wx.EXPAND)
        panels = []
        for label in labels:
            panel = wx.Panel(book)
            panel.SetSizer(wx.BoxSizer(wx.VERTICAL))
            book.AddPage(panel, label)
            panels.append(panel)
        book.SetSelection(default)
        return book, *panels

    def select(self, index):
        previous = self.book.GetSelection()
        if previous == SPACE_PAGE and index != SPACE_PAGE and self.cleanup.phase in ("scan", "clean"):
            return
        if previous != index:
            self.clear_content_loading()
        self.heading.SetLabel(self.names[index])
        show_other_device = index == OTHER_PAGE and bool(self.token)
        self.other_device.Show(show_other_device)
        self.other_device_dot.Show(show_other_device)
        self.page_item.SetBorder(self.FromDIP(56 if index == SETTINGS_PAGE
                                             else 24 if index == OTHER_PAGE else 20))
        self.book.SetSelection(index)
        self.log_switch.Show(index == HISTORY_PAGE)
        self.clear_log_button.Show(index == HISTORY_PAGE)
        if index == HISTORY_PAGE:
            self.render_records()
            self.record_timer.Start(1000)
        elif previous == HISTORY_PAGE:
            self.record_timer.Stop()
        for i, tab in enumerate(self.tabs):
            tab.set_selected(i == index)
        for page in self.section_switches:
            self.update_section_switches(page)
        self.update_device_header()
        self.panel.Layout()
        if previous == FILES_PAGE and index != FILES_PAGE:
            self.file_list.clear_action_hint()
            self.quiet_status_action = None
            if self.connection_deferred_button:
                self.set_connection_loading(self.connection_deferred_button, False)
                self.connection_deferred_button = None
        if index == FILES_PAGE and self.file_refresh_needed and self.token and not self.pending:
            self.load_files(self.file_path)
        elif index == FILES_PAGE and self.token and self.pending and (self.pending is self.file_request or self.file_refresh_needed):
            self.begin_content_loading(self.pending, "files")
        elif index == FILES_PAGE and previous != FILES_PAGE and self.file_list is self.file_grid:
            self.fetch_file_thumbs()
        elif index == OTHER_PAGE and previous != OTHER_PAGE:
            self.refresh_media_previews()
        elif index == DEVICE_PAGE and previous != DEVICE_PAGE:
            self.request_test_awake()
        elif index in self.section_switches:
            self.refresh_section()

    def update_section_switches(self, page):
        sections = self.app_tabs if page == APPS_PAGE else self.space_tabs
        group, switches = self.section_switches[page]
        group.Show(self.book.GetSelection() == page)
        for index, button in enumerate(switches):
            button.set_selected(index == sections.GetSelection())

    def update_device_header(self):
        page = self.book.GetSelection()
        devices = page == DEVICE_PAGE
        install = page == APPS_PAGE and self.app_tabs.GetSelection() == INSTALL_TAB
        offline = not self.token and (page in (FILES_PAGE, SPACE_PAGE) or (page == APPS_PAGE and not install))
        self.book.Show(not offline)
        self.offline.Show(offline)
        self.main_layout.Show(self.device_header, devices or install)
        connected = bool(self.token and (self.auto_status.get("usb") or self.auto_status.get("online")))
        visible = devices or install
        self.device_header_line.Show(visible)
        self.refresh.Show(devices)
        self.install_model.SetLabel((getattr(self, "model_name", "") or "未知") if connected else "未知")
        if not connected:
            self.link.SetLabel("未连接")
            self.battery_text.SetLabel("未知")
            self.storage.SetLabel("未知")
            self.meter.SetValue(0)
            self.meter.SetName("存储空间未知")
        self.install_model.SetToolTip("刷新连接状态" if devices else "查看连接详情")
        popup = getattr(getattr(self, "tray", None), "popup", None)
        if popup and popup.IsShown():
            popup.update_summary(self)

    def select_section(self, page, index):
        if self.book.GetSelection() != page:
            return
        sections = self.app_tabs if page == APPS_PAGE else self.space_tabs
        previous = sections.GetSelection()
        if page != SPACE_PAGE or self.cleanup.phase not in ("scan", "clean"):
            if previous != index:
                self.clear_content_loading()
            sections.SetSelection(index)
        self.update_section_switches(page)
        self.update_device_header()
        self.panel.Layout()
        self.refresh_section()

    def active_app_list(self):
        page = self.book.GetSelection()
        if page == APPS_PAGE and self.app_tabs.GetSelection() == UNINSTALL_TAB:
            return self.uninstall_list
        if page == SPACE_PAGE and self.space_tabs.GetSelection() == DEEP_TAB:
            return self.deep_list
        return None

    def refresh_section(self):
        if self.book.GetSelection() == SPACE_PAGE and self.space_tabs.GetSelection() == CLEANUP_TAB:
            self.cleanup.preload_root()
            self.cleanup.update_protection_view()
            self.advance_cleanup()
        else:
            listing = self.active_app_list()
            if listing is not None:
                self.render_apps(listing)
                if self.token and self.apps_token != self.token and not self.cleanup.busy:
                    if self.apps_request:
                        self.begin_content_loading(self.apps_request, "apps")
                    elif not self.pending or (self.pending_quiet_status and not self.quiet_status_action):
                        self.load_apps()
                    else:
                        self.begin_content_loading(self.pending, "apps")

    def schedule_refresh(self):
        delay = self.interval or 12000
        if delay and not self.closing:
            self.poll.StartOnce(delay)

    def paint_switch(self, button, on):
        button.SetValue(on)

    def change_option(self, key, button):
        if key == "refresh":
            value = not self.interval
            self.interval = 6000 if value else 0
            self.poll.Stop()
            self.schedule_refresh()
        else:
            self.keep = value = not self.keep
            self.save_records()
        self.prefs.WriteBool(key, value)
        self.prefs.Flush()
        self.paint_switch(button, value)

    def paint_drop(self, event):
        dc = wx.AutoBufferedPaintDC(self.drop)
        dc.SetBackground(wx.Brush(self.drop.GetParent().GetBackgroundColour()))
        dc.Clear()
        w, h = self.drop.ClientSize
        if min(w,h) < 4:
            return
        scale = self.drop.FromDIP(100) / 100
        gc = wx.GraphicsContext.Create(dc)
        gc.SetBrush(wx.Brush(self.drop.GetBackgroundColour()))
        gc.SetPen(wx.TRANSPARENT_PEN)
        gc.DrawRoundedRectangle(0, 0, w, h, 14*scale)
        # Explicit 7/4 DIP segments keep the same cadence on GDI and Wine.
        from math import pi, sin, cos
        edge = max(1.5, scale + 0.5)
        radius = min(14*scale, (min(w,h)-scale)/2)
        a, b = w-2*edge-2*radius, h-2*edge-2*radius
        x, y = edge+radius, edge+radius
        gc.SetBrush(wx.TRANSPARENT_BRUSH)
        pen = wx.Pen("#2549F8", self.FromDIP(1))
        pen.SetCap(wx.CAP_BUTT)
        gc.SetPen(pen)
        path = gc.CreatePath()
        offset = 0.25
        for side, length in enumerate((a,b,a,b)):
            angle = side*pi/2
            dx, dy = cos(angle), sin(angle)
            sx, sy = x+dx*length, y+dy*length
            def point(t):
                if t <= length:
                    return x+dx*t+dy*radius, y+dy*t-dx*radius
                theta = angle+(t-length)/radius
                return sx+radius*sin(theta), sy-radius*cos(theta)
            end = length+pi*radius/2
            while offset < end:
                path.MoveToPoint(*point(offset))
                stop = min(offset+7*scale,end)
                t = offset
                while t < stop:
                    t = min(stop, max(length,t+scale))
                    path.AddLineToPoint(*point(t))
                offset += 11*scale
            offset -= end
            x,y = sx,sy
        gc.StrokePath(path)

    def update_mode(self, event=None):
        self.note.SetLabel("仅安装可信原包，保留签名和数据包，不转换，可能无法运行"
                           if self.original.GetValue() else "普通应用文件可直接安装")
        self.drop.Layout()

    def update_drop(self):
        compact = bool(self.queue)
        self.queue_total.SetLabel(str(len(self.queue)))
        self.queue_header.Layout()
        if self.compact == compact:
            return
        self.compact = compact
        parent = self.drop.GetParent()
        parent.GetSizer().GetItem(self.drop).SetProportion(0 if compact else 1)
        self.rows.Show(compact)
        self.queue_header.Show(compact)
        if self.drop.GetSizer():
            self.drop.GetSizer().Clear(False)
        box = wx.BoxSizer(wx.HORIZONTAL if compact else wx.VERTICAL)
        self.drop.SetSizer(box)
        self.drop_title.SetLabel("拖入更多应用" if compact else "将应用拖到这里")
        for item in (self.art, self.help, self.note):
            item.Show(not compact)
        dip = self.FromDIP
        self.drop_title.SetFont(desk_font(17 if compact else 29, True))
        self.drop_title.SetInitialSize(self.drop_title.GetBestSize())
        picker = wx.BoxSizer(wx.HORIZONTAL)
        for item, width in ((self.choose,100),(self.folder,114)):
            item.SetFont(desk_font(CONTROL_TEXT_SIZE))
            item.SetMinSize(dip((width, CONTROL_HEIGHT)))
            picker.Add(item, 0, wx.ALIGN_CENTER_VERTICAL)
            if item is self.choose:
                picker.AddSpacer(dip(ACTION_GAP))
        if compact:
            box.Add(self.drop_title, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, dip(16))
            box.AddStretchSpacer()
            box.Add(picker, 0, wx.ALIGN_CENTER_VERTICAL | wx.ALL, dip(12))
        else:
            box.AddStretchSpacer()
            for item, gap in ((self.art,0),(self.drop_title,20),(self.help,10),(picker,20),(self.note,20)):
                box.Add(item, 0, wx.ALIGN_CENTER_HORIZONTAL | wx.TOP, dip(gap))
            box.AddSpacer(dip(10))
            box.AddStretchSpacer()
        self.drop.InvalidateBestSize()
        parent.Layout()
        self.drop.Layout()

    def pick(self, event):
        with wx.FileDialog(self, "选择应用", wildcard="应用文件 (*.apk, *.zip)|*.apk;*.zip",
                           style=wx.FD_OPEN | wx.FD_MULTIPLE | wx.FD_FILE_MUST_EXIST) as dlg:
            if dlg.ShowModal() == wx.ID_OK:
                self.enqueue(dlg.GetPaths())

    def pick_folder(self, event):
        with wx.DirDialog(self, "选择应用文件夹", style=wx.DD_DIR_MUST_EXIST) as dlg:
            if dlg.ShowModal() == wx.ID_OK:
                self.enqueue([dlg.GetPath()])

    @staticmethod
    def valid_saved_record(record):
        legacy = record.get("legacy") if isinstance(record, dict) else record
        if isinstance(legacy, list):
            return len(legacy) == 2 and all(isinstance(value, str) for value in legacy)
        return (isinstance(record, dict) and isinstance(record.get("events"), list)
                and bool(record["events"]) and all(events.valid_record(row) for row in record["events"]))

    @staticmethod
    def record_category(entry):
        return entry["events"][0]["category"] if isinstance(entry, dict) and entry.get("events") else "应用管理"

    @staticmethod
    def saved_application(entry):
        application = entry.get("application") if isinstance(entry, dict) else None
        if isinstance(application, dict):
            return events.application_record(application.get("package"), application.get("name"), application.get("icon"))
        return None

    def application_snapshot(self, package):
        item = next((app for app in self.app_items if app["package"] == package), {})
        return events.application_record(package, item.get("name"), item.get("icon"))

    def backfill_record_applications(self):
        changed = False
        for index, record in enumerate(self.entries):
            if self.record_category(record) != "应用管理":
                continue
            saved = self.saved_application(record)
            if saved and saved["name"] not in ("", saved["package"]) and saved["icon"]:
                continue
            legacy = record.get("legacy") if isinstance(record, dict) else record
            packages = set(findall(r"(?<![A-Za-z0-9_.])[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+(?![A-Za-z0-9_.])",
                                   legacy[1])) if legacy else set()
            package = saved["package"] if saved else next(iter(packages)) if len(packages) == 1 else None
            current = self.application_snapshot(package) if package else None
            if not current or (not current["icon"] and current["name"] in ("", package)):
                continue
            if saved:
                for field in ("name", "icon"):
                    if saved[field] and saved[field] != package:
                        current[field] = saved[field]
            if current == saved:
                continue
            if isinstance(record, list):
                self.entries[index] = record = {"legacy": record}
            record["application"] = current
            changed = True
        if changed:
            self.save_records()

    def save_records(self):
        if self.keep:
            self.prefs.Write("records", json.dumps(self.entries, ensure_ascii=False))
        elif self.prefs.HasEntry("records"):
            self.prefs.DeleteEntry("records")
        self.prefs.Flush()

    def record_menu_key(self, event):
        if event.GetKeyCode() == wx.WXK_MENU or (event.ShiftDown() and event.GetKeyCode() == wx.WXK_F10):
            self.show_record_options()
        else:
            event.Skip()

    def show_record_options(self, event=None):
        if not self.clearable_records():
            return
        menu = wx.Menu()
        try:
            item = menu.Append(wx.ID_ANY, "清空日志")
            menu.Bind(wx.EVT_MENU, lambda _: self.reset_records(), item)
            self.history.PopupMenu(menu)
        finally:
            menu.Destroy()

    def clearable_records(self):
        return [entry for entry in self.entries if not (
            isinstance(entry, dict) and entry.get("events")
            and entry["events"][0]["taskId"] in self.live_task_ids)]

    def reset_records(self):
        snapshot = self.clearable_records()
        if not snapshot:
            return
        with wx.MessageDialog(self, "将清空本机所有分类中已结束的操作日志，无法恢复。进行中的任务和文件不受影响。", "确认清空日志",
                              wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING) as dialog:
            dialog.SetYesNoLabels("清空", "取消")
            if dialog.ShowModal() != wx.ID_YES:
                return
        if self.saved_task_batch:
            self.saved_task_batch.Stop()
            self.saved_task_batch = None
        removed = {id(entry) for entry in snapshot}
        self.entries[:] = [entry for entry in self.entries if id(entry) not in removed]
        self.save_records()
        self.render_records()
        self.toast("已清空已结束的操作日志。")

    def poll_headset_logs(self, event=None):
        token = self.auto_status.get("autoToken")
        if (self.closing or not self.auto_status.get("usb") or not token or self.assistant_action
                or self.headset_log_future is not None and not self.headset_log_future.done()):
            return
        self.headset_log_future = self.headset_log_worker.submit(wireless.run, "headset-logs", token)

    def add_task_event(self, event):
        if self.closing or not events.valid_record(event):
            return
        task_id = event["taskId"]
        group = next((entry for entry in self.entries if isinstance(entry, dict) and
                      entry.get("events") and entry["events"][0]["taskId"] == task_id), None)
        if group is None:
            group = {"events": []}
            self.entries.insert(0, group)
        rows = group["events"]
        if any(row["id"] == event["id"] or (row.get("terminal") and (
                event.get("terminal") or event["at"] > row["at"])) for row in rows):
            return
        has_snapshot = False
        if "application" in event:
            event = event.copy()
            raw = event.pop("application")
            if isinstance(raw, dict):
                details = events.application_record(raw.get("package"), raw.get("name"), raw.get("icon"))
                if details:
                    group["application"] = details
                    has_snapshot = True
        rows.append(event)
        rows.sort(key=lambda row: (row["at"], bool(row.get("terminal"))))
        if event.get("terminal"):
            del rows[rows.index(event) + 1:]
        del rows[:-80]
        if self.entries[0] is not group:
            self.entries.remove(group)
            self.entries.insert(0, group)
        if rows[-1].get("terminal"):
            self.live_task_ids.discard(task_id)
        else:
            self.live_task_ids.add(task_id)
        del self.entries[100:]
        if has_snapshot and self.keep:
            self.save_records()
        if self.saved_task_batch is None:
            self.saved_task_batch = wx.CallLater(250, self.flush_task_records)

    def flush_task_records(self):
        self.saved_task_batch = None
        self.save_records()
        if self.book.GetSelection() == HISTORY_PAGE:
            self.render_records()

    def update_task_elapsed(self, event=None):
        if event is not None and (self.history.ClientSize.width != self.record_width
                                  or self.FromDIP(100) != self.record_scale):
            self.render_records()
            return
        for label, started, prefix, width in self.task_record_labels:
            height = label.GetMinSize().height
            self.wrap_record_label(label, f"{prefix}   进行中 {max(0, int(time() - started))} 秒", width)
            if event is not None and height != label.GetMinSize().height:
                self.render_records()
                return

    @staticmethod
    def wrap_record_label(label, text, width):
        dc = wx.ClientDC(label)
        dc.SetFont(label.GetFont())
        wrapped = wordwrap(text, max(1, width), dc, breakLongWords=True)
        label.SetLabelText(wrapped)
        label.SetMinSize((1, (wrapped.count("\n") + 1) * dc.GetCharHeight() + label.FromDIP(2)))

    def task_record_contents(self, entry):
        if isinstance(entry, list) or "legacy" in entry:
            date, message = entry if isinstance(entry, list) else entry["legacy"]
            name, _, result = message.partition("    ")
            text = result or message
            failed = any(word in text for word in ("失败", "错误", "未完成"))
            ok = not failed and any(word in text for word in ("成功", "完成", "已卸载"))
            state = "cancelled" if "取消" in text else "succeeded" if ok else "failed"
            return name, date, [result] if result else [], state, None
        rows = sorted(entry["events"], key=lambda row: (row["at"], bool(row.get("terminal"))))
        first, last = rows[0], rows[-1]
        date = strftime("%Y年%m月%d日 %H:%M", localtime(first["startedAt"]))
        running = first["taskId"] in self.live_task_ids and not last.get("terminal")
        state = "running" if running else last["state"] if last.get("terminal") else "cancelled"
        headset = first["category"] == "头显日志"
        badge = {"succeeded": "成功", "failed": "失败", "cancelled": "已取消",
                 "recorded": "", "running": "进行中"}[state]
        summary = "   ".join(filter(None, (first["category"], badge, date)))
        if headset:
            timing = "过程记录" if state == "recorded" else ""
        elif running:
            timing = f"进行中 {max(0, int(time() - first['startedAt']))} 秒"
        else:
            timing = f"耗时 {last['elapsedMs'] // 1000} 秒" if last.get("terminal") else "上次退出前未完成"
        details = [f"{row['stage']} · {row['message']}"
                   + (f"\n代码：{row['code']}" if row["state"] == "failed" else "")
                   + (f"\n建议：{row['action']}" if row["action"] else "")
                   for row in rows]
        return (first["task"], summary, [timing, *details], state,
                first["startedAt"] if running and not headset else None)

    def select_connection_log(self, key):
        self.connection_log_filter = key
        self.select_record_filter(self.record_filter)

    def toggle_record(self, task_id):
        self.expanded_records.symmetric_difference_update({task_id})
        self.render_records()

    def retry_connection(self, key):
        self.locate_connection(key)
        if not self.pending and not self.direct_busy:
            self.direct_request("status")
            self.start()

    def select_log_result(self, outcome):
        self.log_result = outcome
        self.select_record_filter(self.record_filter)

    def select_record_filter(self, category):
        self.record_filter = category
        self.render_records(reset_scroll=True)

    def render_records(self, *, reset_scroll=False):
        self.clear_log_button.Enable(bool(self.clearable_records()))
        host = self.history
        page = host.GetParent()
        dip = self.FromDIP
        self.record_width = host.ClientSize.width
        self.record_scale = dip(100)
        card_width = min(dip(760), max(1, self.record_width - dip(28)))
        layout = self.history_rows
        # The filter strip and list are siblings. When the second row appears,
        # Windows must repaint the strip of background formerly under card 1.
        page.Freeze()
        try:
            scroll_position = (0, 0) if reset_scroll else tuple(host.GetViewStart())
            detail_positions = {key: view.GetViewStart()[1] for key, view in self.record_detail_views.items()}
            if reset_scroll:
                host.Scroll(0, 0)
            layout.Clear(True)
            self.task_record_labels = []
            self.record_detail_views = {}
            for outcome, choice in self.log_buttons.items():
                choice.set_selected(outcome == self.log_result)
            selected = self.record_filter
            for key, button in self.step_filters.items():
                button.set_selected(key == self.connection_log_filter)
            self.log_steps.Show(selected == "连接与配对")
            page.Layout()
            for category, button in self.record_filters.items():
                active = category == selected
                button.SetBackgroundColour("#E4E9FF" if active else "#F3F3F4")
                button.SetForegroundColour("#2549F8" if active else "#282828")
                button.set_selected(active)
            visible = []
            for entry in self.entries:
                if selected != "全部" and selected != self.record_category(entry):
                    continue
                if (selected == "连接与配对" and self.connection_log_filter
                        and self.connection_log_filter not in device_flow.log_steps(entry["events"])):
                    continue
                contents = self.task_record_contents(entry)
                if self.log_result is None or contents[3] == self.log_result:
                    visible.append((entry, contents))
            if not visible:
                layout.AddStretchSpacer()
                clock = icon_bitmap(dip(40), GLYPHS["clock"], stroke="#B7B7B9", weight=1.55)
                layout.Add(wx.StaticBitmap(host, bitmap=clock), 0, wx.ALIGN_CENTER)
                title = DeskLabel(host, label="没有符合筛选条件的操作日志" if self.entries else "暂无操作日志")
                title.SetFont(desk_font(15, True))
                title.SetForegroundColour("#68686A")
                layout.Add(title, 0, wx.ALIGN_CENTER | wx.TOP, dip(20))
                layout.AddStretchSpacer()
            for entry, contents in visible:
                card = RoundedSurface(host, 12, border="#E6E6E6")
                name, date, details, state, started = contents
                row = wx.BoxSizer(wx.HORIZONTAL)
                glyph, color = {"recorded": ("clock", "#727278"), "running": ("clock", "#087BFF"), "succeeded": ("checkmark.circle", "#34C759"),
                                "failed": ("exclamationmark.circle", "#FF3B30"),
                                "cancelled": ("exclamationmark.circle", "#727278")}[state]
                mark = icon_bitmap(dip(ROW_ICON_SIZE), GLYPHS[glyph], stroke=color)
                body = wx.BoxSizer(wx.VERTICAL)
                category = self.record_category(entry)
                application = self.saved_application(entry) if category == "应用管理" else None
                heading = (application["name"] or application["package"]) if application else name
                icon = self.application_bitmap(application["icon"], dip(40), fallback=False) if application else None
                if icon:
                    art = wx.StaticBitmap(card, bitmap=icon)
                    art.SetName(heading)
                    row.Add(art, 0, wx.RIGHT, dip(12))
                row.Add(wx.StaticBitmap(card, bitmap=mark), 0, wx.RIGHT, dip(12))
                structured = isinstance(entry, dict) and entry.get("events")
                connection = bool(structured and category in ("连接与配对", "头显日志"))
                lines = [heading]
                if application:
                    if heading != application["package"]:
                        lines.append(application["package"])
                    if name != application["package"]:
                        lines.append(name)
                metadata_index = len(lines)
                if structured:
                    task_id = structured[0]["taskId"]
                    expanded = task_id in self.expanded_records
                    lines.append("   ".join(filter(None, (date, details[0]))))
                else:
                    badge = {"succeeded": "成功", "failed": "失败", "cancelled": "已取消"}[state]
                    lines.append(f"{category}   {badge}   {date}")
                failure = device_flow.failure_summary(structured) if structured else ""
                if failure:
                    lines.append(failure)
                if structured:
                    arrow = icon_bitmap(dip(14), GLYPHS["chevron.down"], stroke="#0657FF")
                    if not expanded:
                        arrow = wx.Bitmap(arrow.ConvertToImage().Rotate90(False))
                    disclosure = DeskButton(card, "收起详情" if expanded else "查看详情",
                                            kind="plain", icon=arrow)
                    disclosure.SetMinSize((-1, dip(32)))
                    disclosure.SetForegroundColour("#0657FF")
                    disclosure.Bind(wx.EVT_BUTTON, lambda _, tid=task_id: self.toggle_record(tid))
                    lines.append(None)
                text_width = max(1, card_width - dip(28 + ROW_ICON_SIZE + 12 + (52 if icon else 0)))

                def add_lines(parent, target, texts, first_index, width):
                    for i, text in enumerate(texts, first_index):
                        if text is None:
                            target.Add(disclosure, 0, wx.EXPAND | wx.TOP, dip(6))
                            continue
                        for part in text.splitlines():
                            line = DeskLabel(parent, style=wx.ST_NO_AUTORESIZE)
                            secondary = 0 < i <= metadata_index or part.startswith(("代码：", "建议："))
                            line.SetForegroundColour("#727278" if secondary else "#282828")
                            line.SetFont(desk_font(11 if secondary else CONTROL_TEXT_SIZE, i == 0))
                            if text == failure:
                                line.SetForegroundColour("#FF3B30")
                                line.SetFont(desk_font(12))
                            self.wrap_record_label(line, part, width)
                            target.Add(line, 0, wx.EXPAND | wx.TOP, dip(0 if i == 0 else 3 if i > 1 and secondary else 5))
                            if i == metadata_index and started is not None:
                                self.task_record_labels.append((line, started, date, width))

                add_lines(card, body, lines, 0, text_width)
                detail_lines = details[1:] if structured and expanded else details if not structured else []
                if detail_lines:
                    detail = DeviceScroller(card, style=wx.VSCROLL | wx.BORDER_NONE)
                    detail.SetBackgroundColour(card.GetBackgroundColour())
                    detail.SetScrollRate(0, dip(12))
                    detail_body = scroll_contents(detail, 12)
                    add_lines(detail, detail_body, detail_lines, len(lines), max(1, text_width - dip(12)))
                    detail_height = min(detail.GetSizer().CalcMin().height, dip(260))
                    detail.SetMinSize((1, detail_height))
                    body.Add(detail, 0, wx.EXPAND)
                    self.record_detail_views[task_id if structured else id(entry)] = detail

                    def forward_detail_wheel(event, view=detail):
                        position, visible, total = view.scroll_metrics()
                        up = event.GetWheelRotation() > 0
                        if total <= visible or (position == 0 if up else position + visible >= total):
                            event.SetEventObject(host)
                            host.GetEventHandler().ProcessEvent(event)
                        else:
                            event.Skip()

                    detail.Bind(wx.EVT_MOUSEWHEEL, forward_detail_wheel)
                if structured and expanded:
                    actions = wx.BoxSizer(wx.HORIZONTAL)
                    def control(label, callback):
                        button = DeskButton(card, label, kind="plain")
                        button.SetForegroundColour("#0657FF")
                        button.Bind(wx.EVT_BUTTON, callback)
                        actions.Add(button, 0, wx.RIGHT, dip(6))
                    steps = device_flow.log_steps(structured) if connection else []
                    if steps:
                        control("定位步骤", lambda _, key=steps[-1]: self.locate_connection(key))
                        if state == "failed":
                            control("重新检测", lambda _, key=steps[-1]: self.retry_connection(key))
                    control("复制诊断信息", lambda _, rows=structured:
                            self.copy_text(device_flow.diagnostic_report(rows, self.current_version), "已复制脱敏诊断信息"))
                    body.Add(actions)
                row.Add(body, 1, wx.EXPAND)
                card.SetSizer(wx.BoxSizer(wx.VERTICAL))
                card.GetSizer().Add(row, 1, wx.EXPAND | wx.ALL, dip(14))
                card.SetMinSize((card_width, card.GetSizer().CalcMin().height))
                layout.Add(card, 0, wx.ALIGN_CENTER_HORIZONTAL | wx.BOTTOM, dip(10))
            host.FitInside()
            host.Layout()
            for key, detail in self.record_detail_views.items():
                detail.FitInside()
                detail.Layout()
                detail.Scroll(0, detail_positions.get(key, 0))
                detail.overlay_bar.sync()
            if not reset_scroll and tuple(host.GetViewStart()) != scroll_position:
                host.Scroll(*scroll_position)
        finally:
            page.Thaw()
        if reset_scroll:
            page.Refresh(eraseBackground=True)
        else:
            host.Refresh(eraseBackground=True)
        self.update_task_elapsed()

    def enqueue(self, paths):
        if self.updating:
            self.toast("正在准备更新，请稍候。", info=True)
            return False
        if not self.token or self.closing:
            self.toast("请先在「我的设备」中连接并授权头显。", True)
            return False
        added = False
        for filename in paths:
            path = Path(filename)
            if not path.is_dir() and path.suffix.lower() not in (".apk", ".zip"):
                self.toast("仅支持 APK、ZIP 和应用文件夹。", True)
                continue
            row = InstallQueueRow(self.rows, path, self.original.GetValue())
            job = (self.token, path, Event(), row, row.state, row.bar, row.cancel,
                   self.original.GetValue(), self.selected_storage(self.install_storage))
            row.cancel.Bind(wx.EVT_BUTTON, lambda _, j=job: self.cancel(j))
            self.queue.append(job)
            self.install_queue_rows.Add(row, 0, wx.EXPAND)
            added = True
        if added:
            self.original.SetValue(False)
            self.update_mode()
        self.update_drop()
        self.rows.Layout()
        self.rows.FitInside()
        self.advance()
        return added

    def cancel(self, job):
        if job is self.active:
            job[2].set()
            job[3].set_cancelling()
            job[6].Disable()
        elif job in self.queue:
            events.Task("应用管理", "安装头显应用").finish("cancelled", "PACKAGE_CANCELLED", "排队中的安装任务已取消。")
            self.complete(job, "已取消")

    def complete(self, job, message):
        self.waiting.pop(job[2], None)
        self.resume.pop(job[2], None)
        self.queue.remove(job)
        self.install_queue_rows.Detach(job[3])
        job[3].Destroy()
        self.rows.Layout()
        self.rows.FitInside()
        self.update_drop()

    def progress(self, job, value, message):
        if not self.closing and self.active is job and not job[2].is_set():
            if value >= 78:
                job[6].Disable()
            job[3].set_progress(value, message)
            job[3].set_active(True)

    def observe(self, job):
        stop = job[2]
        if self.closing or stop not in self.waiting:
            return
        if monotonic() >= self.resume[stop][1]:
            message = "30 分钟内未收到转换结果，请转换后重新拖入"
            self.complete(job, message)
            self.toast(message, True)
        elif self.waiting[stop].is_file():
            self.waiting.pop(stop)
            job[3].set_message("转换结果已就绪")
        else:
            wx.CallLater(2000, self.observe, job)
            return
        self.advance()

    def advance(self):
        if self.closing or self.pending or self.cleanup.busy:
            return
        job = next((item for item in self.queue if item[2] not in self.waiting), None)
        if job is None:
            if self.active_app_list() is not None and self.token and self.apps_token != self.token:
                self.load_apps()
            elif not self.queue and self.book.GetSelection() == FILES_PAGE and self.token and self.file_refresh_needed:
                self.load_files(self.file_path)
            elif not self.advance_cleanup():
                self.schedule_refresh()
                self.fetch_file_thumbs()
            return
        if job[0] != self.token:
            events.Task("应用管理", "安装头显应用").finish("cancelled", "PACKAGE_TARGET_CHANGED",
                                                        "安装任务的原目标头显已断开。", "重新连接后再添加安装包。")
            self.complete(job, "原头显已断开，任务已取消")
            self.toast("原头显已断开，请重新连接后添加应用。", True)
            wx.CallAfter(self.advance)
            return
        for item in self.queue:
            if item is not job:
                item[3].set_active(False)
        self.active = job
        token, path, stop = job[:3]
        self.progress(job, 0, "准备安装")
        stamp = self.resume.get(stop, (None,))[0]
        def run():
            try:
                desk.install(token, str(path), lambda n, msg: wx.CallAfter(self.progress, job, n, msg),
                             stop.is_set, original=job[7], resume=stamp, storage=job[8])
            except desk.AwaitOutput as pause:
                return pause
        def done(value, error):
            self.active = None
            if isinstance(value, desk.AwaitOutput):
                if stop.is_set():
                    self.complete(job, "已取消")
                    return
                self.complete(job, "请先在 overport 完成 Quest 转 PICO，再拖入转换后的 APK 或文件夹安装")
                return
            self.apps_token = ""
            message = error or ("原包已安装，未验证运行" if job[7] else "安装完成")
            self.complete(job, message)
            self.toast(message, bool(error))
        self.submit(run, done, loading=None, log=("应用管理", "安装头显应用"))

    def advance_cleanup(self):
        if (not self.cleanup.ready() or self.queue or self.file_drag or self.file_picker_open):
            return False
        if self.cleanup_auto_token != self.token:
            self.cleanup_auto_token = self.token
            return self.cleanup.run("auto")
        if self.book.GetSelection() == SPACE_PAGE and self.space_tabs.GetSelection() == CLEANUP_TAB:
            if self.cleanup.needs_state:
                return self.cleanup.run("state")
            if (self.cleanup.sections.GetSelection() == 2 and self.cleanup.protection_request is None
                    and self.cleanup.root_read is None and not self.cleanup.protection_root_failed and "" not in self.cleanup.protected.children):
                self.cleanup.protection_request = ("list", "")
        return self.cleanup.advance_protection()

    def build_files_page(self, page):
        dip = self.FromDIP
        page.SetBackgroundColour("#FFFFFF")
        body = page.GetSizer()
        nav = wx.BoxSizer(wx.HORIZONTAL)
        self.file_up = DeskButton(page, "返回上一级", kind="circle")
        self.file_up.icon_only = True
        self.file_up.SetToolTip("返回上一级")
        self.file_reload = DeskButton(page, label="刷新", kind="circle")
        self.file_reload.SetToolTip("刷新")
        self.file_up.Bind(wx.EVT_BUTTON, lambda _: self.load_files(self.file_path.rpartition("/")[0], notify=True))
        self.file_reload.Bind(wx.EVT_BUTTON, lambda _: self.load_files(self.file_path, notify=True))
        self.file_location = DeskLabel(page, label="内部存储", style=wx.ST_ELLIPSIZE_MIDDLE | wx.ST_NO_AUTORESIZE)
        self.file_location.SetForegroundColour("#282828")
        self.file_location.SetToolTip("/sdcard")
        self.file_storage = StorageMenu(page, on_select=self.switch_storage)
        self.file_storage.SetName("文件存储位置")
        nav.Add(self.file_storage, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, dip(8))
        nav.AddStretchSpacer()
        nav.Add(self.file_reload, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, dip(8))

        modes = SegmentGroup(page)
        mode_layout = modes.GetSizer()
        mode_list = DeskButton(modes, kind="segment", icon=icon_bitmap(dip(ACTION_ICON_SIZE), GLYPHS["list.bullet"], stroke="#282828"))
        mode_grid = DeskButton(modes, kind="segment", icon=icon_bitmap(dip(ACTION_ICON_SIZE), NAV_PATHS[1], stroke="#282828", weight=1.5))
        mode_list.selected_icon = icon_bitmap(dip(ACTION_ICON_SIZE), GLYPHS["list.bullet"], stroke="#FFFFFF")
        mode_grid.selected_icon = icon_bitmap(dip(ACTION_ICON_SIZE), NAV_PATHS[1], stroke="#FFFFFF", weight=1.5)
        for button, name in ((mode_list, "列表"), (mode_grid, "缩略图")):
            button.SetMinSize(dip((CONTROL_HEIGHT, CONTROL_HEIGHT)))
            button.SetLabel(name)
            button.SetToolTip(name)
            button.icon_only = True
        mode_list.set_selected(True)

        def select_mode(grid):
            if (self.file_list is self.file_grid) != grid:
                self.switch_file_mode(grid)
            mode_list.set_selected(not grid)
            mode_grid.set_selected(grid)

        mode_list.Bind(wx.EVT_BUTTON, lambda _: select_mode(False))
        mode_grid.Bind(wx.EVT_BUTTON, lambda _: select_mode(True))
        mode_layout.Add(mode_list, 0, wx.EXPAND)
        mode_layout.Add(mode_grid, 0, wx.EXPAND)


        self.file_upload = DeskButton(page, label="上传文件", kind="primary")
        self.file_mkdir = DeskButton(page, label="新建文件夹", kind="compact")
        self.file_shared = DeskButton(page, label="快捷入口", kind="compact")
        self.file_shared.SetForegroundColour("#282828")
        self.file_shared.arrow = icon_bitmap(self.FromDIP(12), GLYPHS["chevron.down"], stroke="#282828")
        self.file_shared.InvalidateBestSize()
        self.file_shared.SetMinSize(self.file_shared.DoGetBestSize())
        self.file_shared.SetToolTip("打开头显内部存储中的常用文件夹")
        self.file_shared.Bind(wx.EVT_BUTTON, self.show_file_shortcuts)
        self.file_upload.SetToolTip("也可拖入多个文件或文件夹，直接上传到当前目录")
        self.file_upload.Bind(wx.EVT_BUTTON, self.pick_upload)
        self.file_mkdir.Bind(wx.EVT_BUTTON, self.make_folder)
        for button in (self.file_shared, self.file_mkdir, self.file_upload):
            nav.Add(button, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, dip(ACTION_GAP))
        nav.Add(modes, 0, wx.ALIGN_CENTER_VERTICAL)
        nav.AddSpacer(dip(CONTENT_RIGHT))
        body.Add(nav, 0, wx.EXPAND | wx.TOP | wx.BOTTOM, dip(16))
        location_row = wx.BoxSizer(wx.HORIZONTAL)
        location_row.Add(self.file_location, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, dip(8))
        location_row.Add(self.file_up, 0, wx.ALIGN_CENTER_VERTICAL)
        location_row.AddStretchSpacer()
        location_row.AddSpacer(dip(CONTENT_RIGHT))
        body.Add(location_row, 0, wx.EXPAND | wx.BOTTOM, dip(12))
        status_row = wx.BoxSizer(wx.HORIZONTAL)
        self.file_hint = DeskLabel(page, label="拖入本机文件或文件夹即可上传到当前目录",
                                   style=wx.ST_ELLIPSIZE_END | wx.ST_NO_AUTORESIZE)
        self.file_hint.SetForegroundColour("#747478")
        self.file_hint.SetFont(desk_font(12))
        self.file_hint.SetMinSize((1, self.file_hint.GetCharHeight()))
        status_row.Add(self.file_hint, 1, wx.ALIGN_CENTER_VERTICAL)
        self.file_count = DeskLabel(page)
        self.file_count.SetForegroundColour("#747478")
        status_row.Add(self.file_count, 0, wx.ALIGN_CENTER_VERTICAL)
        select_icon = icon_bitmap(dip(ACTION_ICON_SIZE), GLYPHS["checkmark.circle"], stroke="#282828")
        self.file_multi = DeskButton(page, label="多选", kind="compact", icon=select_icon)
        self.file_multi_all = DeskButton(page, label="全选", kind="compact", icon=select_icon)
        self.file_multi_download = DeskButton(page, label="下载", kind="compact")
        self.file_multi_delete = DeskButton(page, label="删除", kind="compact")
        self.file_multi.Bind(wx.EVT_BUTTON, self.toggle_file_mode)
        self.file_multi_all.Bind(wx.EVT_BUTTON, lambda _: self.select_all_files())
        self.file_multi_download.Bind(wx.EVT_BUTTON, lambda _: self.batch_file_change("batch-download"))
        self.file_multi_delete.Bind(wx.EVT_BUTTON, lambda _: self.batch_file_change("batch-delete"))
        for button in (self.file_multi, self.file_multi_all, self.file_multi_download, self.file_multi_delete):
            status_row.Add(button, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, dip(ACTION_GAP))
        status_row.AddSpacer(dip(CONTENT_RIGHT))
        body.Add(status_row, 0, wx.EXPAND | wx.BOTTOM, dip(10))

        self.file_report = self.file_list = FileRows(page, self)
        self.file_grid = FileGrid(page, self)
        self.file_list.SetName("头显文件列表，回车打开，Control+D 下载，Control+C 复制，Control+M 移动，Alt+Enter 详情，Delete 删除")
        self.file_grid.SetName("头显文件缩略图")
        self.file_grid.Hide()
        for view in (self.file_report, self.file_grid):
            view.SetDropTarget(HeadsetFileDrop(self, view))
            body.Add(view, 1, wx.EXPAND)
        self.file_empty = wx.Panel(page)
        self.file_empty.SetBackgroundColour("#FFFFFF")
        empty = wx.BoxSizer(wx.VERTICAL)
        empty.AddStretchSpacer()
        self.empty_caption = DeskLabel(self.file_empty, label="此文件夹为空")
        self.empty_caption.SetFont(desk_font(15, True))
        self.empty_caption.SetForegroundColour("#747478")
        empty.Add(self.empty_caption, 0, wx.ALIGN_CENTER)
        empty.AddStretchSpacer()
        self.file_empty.SetSizer(empty)
        body.Add(self.file_empty, 1, wx.EXPAND | wx.RIGHT, dip(CONTENT_RIGHT))

        def allow_file_drop(window):
            if window.GetDropTarget() is None:
                window.SetDropTarget(HeadsetFileDrop(self))
            for child in window.GetChildren():
                allow_file_drop(child)

        allow_file_drop(page)
        self.update_file_actions()

    def switch_storage(self, index):
        if (self.closing or not self.token or not 0 <= index < len(self.storage_ids)
                or (self.pending and self.pending is not self.file_request and self.pending_quiet_status is not True)):
            return
        self.load_files("", storage=self.storage_ids[index])

    def switch_file_mode(self, grid):
        self.quiet_status_action = None
        if self.connection_deferred_button:
            self.set_connection_loading(self.connection_deferred_button, False)
            self.connection_deferred_button = None
        selected = self.selected_file()
        self.file_list.clear_action_hint()
        self.file_list.Hide()
        self.file_list = self.file_grid if grid else self.file_report
        self.file_list.Show()
        self.file_list.GetParent().Layout()
        self.render_files(selected)

    def file_context(self):
        return self.file_token, self.file_path, self.selected_storage(self.file_storage)

    def file_actions_ready(self):
        return bool(self.file_ready and self.file_token and self.file_token == self.token
                    and not self.pending and not self.closing)

    def check_file_context(self, context):
        if not self.file_actions_ready() or self.file_context() != context:
            self.toast("请等待当前操作结束并刷新头显文件列表。", True)
            return False
        return True

    def selected_file(self):
        index = self.file_list.GetSelection()
        return self.file_items[index] if 0 <= index < len(self.file_items) else None

    def child_file_path(self, name):
        return f"{self.file_path}/{name}" if self.file_path else name

    def clear_file_selection(self):
        self.file_multi_mode = False
        self.file_selected_names.clear()

    def toggle_file_mode(self, event):
        if not self.file_actions_ready():
            return
        self.file_multi_mode = not self.file_multi_mode
        self.file_selected_names.clear()
        self.file_list.clear_action_hint()
        self.update_file_actions()
        self.file_list.Refresh()

    def toggle_file_selection(self, index):
        if not self.file_multi_mode or not self.file_actions_ready() or not 0 <= index < len(self.file_items):
            return
        self.file_selected_names.symmetric_difference_update({self.file_items[index]["name"]})
        self.update_file_actions()
        self.file_list.Refresh()

    def select_all_files(self):
        if not self.file_multi_mode or not self.file_actions_ready():
            return
        names = {item["name"] for item in self.file_items}
        self.file_selected_names = set() if names == self.file_selected_names else names
        self.update_file_actions()
        self.file_list.Refresh()

    def update_file_actions(self, event=None):
        connected = bool(self.token and self.file_token == self.token)
        ready = connected and self.file_ready
        item = self.selected_file()
        self.file_reload.Enable(connected)
        self.file_storage.Enable(connected)
        self.file_up.Show(bool(self.file_path))
        self.file_up.Enable(connected and bool(self.file_path))
        self.file_shared.Enable(connected)
        self.file_upload.Enable(ready)
        self.file_mkdir.Enable(ready)
        multi = self.file_multi_mode
        count = len(self.file_selected_names)
        self.file_hint.SetLabel("" if multi or not connected else "拖入本机文件或文件夹即可上传。拖动头显内的项目到文件夹即可移动")
        self.file_multi.SetLabel("取消多选" if multi else "多选")
        self.file_multi.Enable(ready)
        self.file_multi_all.SetLabel("取消全选" if self.file_items and count == len(self.file_items) else "全选")
        self.file_multi_all.Enable(ready and bool(self.file_items))
        for button in (self.file_multi_all, self.file_multi_download, self.file_multi_delete):
            button.Show(multi)
        for button in (self.file_multi_download, self.file_multi_delete):
            button.Enable(ready and count > 0)
        empty = (not self.file_items and ready
                 and self.content_loading_page is not self.file_list.GetParent())
        self.file_empty.Show(empty)
        self.file_list.Show(not empty)
        if empty:
            self.file_empty.Layout()
        self.file_count.SetLabel((f"已选 {count} 项 / 共 {len(self.file_items)} 项" if multi else f"{len(self.file_items)} 项") if ready else "")
        self.file_list.GetParent().Layout()

    def render_files(self, selected=None):
        self.invalidate_file_thumbs()
        self.file_selected_names.intersection_update(item["name"] for item in self.file_items)
        index = self.file_storage.GetSelection()
        root = self.storage_targets[index].get("root", "/sdcard") if 0 <= index < len(self.storage_targets) else "/sdcard"
        location = root
        if self.file_path:
            location += "/" + self.file_path
        storage = self.file_storage.GetLabel()
        self.file_location.SetLabelText(storage + " / " + self.file_path.replace("/", " / ") if self.file_path else storage)
        width, height = self.file_location.GetTextExtent(self.file_location.GetLabelText())
        self.file_location.SetMinSize((min(self.FromDIP(285), width + self.FromDIP(2)), height))
        self.file_location.SetToolTip(location)
        storage_id = self.selected_storage(self.file_storage)
        matches = [(len(path), label) for label, path in FILE_SHORTCUTS
                   if storage_id == "internal" and (self.file_path == path or self.file_path.startswith(path + "/"))]
        self.file_shared.SetLabel(max(matches)[1] if matches else "快捷入口")
        view = self.file_list
        grid = view is self.file_grid
        view.Freeze()
        try:
            if not grid:
                view.clear_action_hint()
                view.pressed = view.highlight = wx.NOT_FOUND
                view.origin = None
                view.SetSelection(wx.NOT_FOUND)
                view.SetItemCount(len(self.file_items))
                if selected in self.file_items:
                    view.SetSelection(self.file_items.index(selected))
                elif self.file_items:
                    view.ScrollToRow(0)
                view.Refresh()
            else:
                view.reset(self.file_items.index(selected) if selected in self.file_items else wx.NOT_FOUND)
                if storage_id == "internal":
                    context = self.file_context()
                    for index, item in enumerate(self.file_items):
                        if not item["dir"] and Path(item["name"]).suffix.lower() in MEDIA_TYPES:
                            key = (*context, item["name"], item["size"], item.get("mtime"))
                            if key in self.file_thumb_cache:
                                self.file_thumb_cache.move_to_end(key)
                                view.thumbs[index] = self.file_thumb_cache[key]
                            else:
                                self.file_thumb_rows.append((index, key))
        finally:
            view.Thaw()
        self.update_file_actions()
        self.fetch_file_thumbs()

    def invalidate_file_thumbs(self):
        self.file_thumb_epoch += 1
        self.file_thumb_rows.clear()

    def fetch_file_thumbs(self):
        if (self.closing or self.pending or self.file_thumb_pending or not self.file_thumb_rows
                or not self.file_ready or not self.token or self.token != self.file_token
                or self.file_list is not self.file_grid or self.book.GetSelection() != FILES_PAGE):
            return
        epoch = self.file_thumb_epoch
        context = self.file_context()
        token, path, storage = context
        if storage != "internal":
            return
        rows = [self.file_thumb_rows.popleft() for _ in range(min(6, len(self.file_thumb_rows)))]
        names = [key[3] for _, key in rows]
        self.file_thumb_pending = True
        result = self.thumb_worker.submit(desk.thumbs, token, path, *names)
        result.add_done_callback(lambda future: wx.CallAfter(self.finish_file_thumbs, future, epoch, context, rows))

    def finish_file_thumbs(self, future, epoch, context, rows):
        self.file_thumb_pending = False
        if self.closing:
            return
        if (epoch == self.file_thumb_epoch and context == self.file_context() and context[0] == self.token
                and self.file_list is self.file_grid):
            try:
                images = future.result()["images"]
            except (OSError, RuntimeError, ValueError):
                self.file_thumb_rows.clear()
            else:
                view = self.file_grid
                for index, key in rows:
                    encoded = images.get(key[3])
                    if not isinstance(encoded, str) or not encoded or len(encoded) > 512 * 1024:
                        continue
                    try:
                        with wx.LogNull():
                            image = wx.Image(BytesIO(b64decode(encoded, validate=True)), wx.BITMAP_TYPE_JPEG)
                        if image.IsOk():
                            preview_width = view.FromDIP(148) - 2 * view.card_inset
                            ratio = min(preview_width / image.Width, view.preview_height / image.Height)
                            bitmap = wx.Bitmap(image.Scale(max(1, round(image.Width * ratio)),
                                                                       max(1, round(image.Height * ratio)),
                                                                       wx.IMAGE_QUALITY_HIGH))
                            view.thumbs[index] = bitmap
                            self.file_thumb_cache[key] = bitmap
                            self.file_thumb_cache.move_to_end(key)
                            while len(self.file_thumb_cache) > 384:
                                self.file_thumb_cache.popitem(last=False)
                    except (ValueError, wx.wxAssertionError):
                        continue
                view.Refresh()
        if not self.advance_cleanup():
            self.fetch_file_thumbs()

    def show_file_shortcuts(self, event, *, media=False):
        token = self.token
        button = self.headset_media if media else self.file_shared
        choices = FILE_SHORTCUTS[2:4] if media else FILE_SHORTCUTS
        menu = wx.Menu()
        try:
            for label, path in choices:
                item = menu.Append(wx.ID_ANY, label)
                def choose(evt, directory=path):
                    if token and token == self.token:
                        if self.load_files(directory, notify=True, storage="internal") and media:
                            self.select(FILES_PAGE)
                menu.Bind(wx.EVT_MENU, choose, item)
            button.PopupMenu(menu, (0, button.GetSize().height))
        finally:
            menu.Destroy()

    def accept_file_root(self, token, items):
        if (self.closing or not token or self.token != token or self.file_token != token
                or not self.file_refresh_needed or self.file_path
                or self.selected_storage(self.file_storage) != "internal"):
            return
        self.file_items = items
        self.file_directory_cache[(token, "", "internal")] = items
        self.file_ready = True
        self.file_refresh_needed = False
        if self.book.GetSelection() == FILES_PAGE:
            self.clear_content_loading()
        self.render_files()

    def load_files(self, path, *, notify=False, storage=None):
        if (not self.token or self.closing or (self.pending and self.pending is not self.file_request
                                              and self.pending_quiet_status is not True)):
            if notify and not self.closing:
                self.toast("请等待当前操作结束并确认头显已连接。", info=True)
            return
        token = self.token
        target_storage = storage or self.selected_storage(self.file_storage)
        context = (token, path, target_storage)
        changed = context != self.file_context()
        self.clear_file_selection()
        if changed:
            if target_storage in self.storage_ids:
                self.file_storage.SetSelection(self.storage_ids.index(target_storage))
            self.file_path = path
            self.file_items = self.file_directory_cache.get(context, [])
            if context in self.file_directory_cache:
                self.file_directory_cache.move_to_end(context)
        elif notify:
            for key in list(self.file_thumb_cache):
                if key[:3] == context:
                    del self.file_thumb_cache[key]
        self.file_ready = False
        self.file_refresh_needed = True
        self.file_route_generation += 1
        generation = self.file_route_generation
        self.render_files()

        def done(value, error):
            if generation != self.file_route_generation or context != self.file_context() or token != self.token:
                if self.file_next_route is not None:
                    next_route, self.file_next_route = self.file_next_route, None
                    next_route()
                return
            if error:
                self.toast(error, True)
                self.update_file_actions()
                return
            self.file_ready = True
            self.file_items = value["items"]  # device_files.list_items already sorts directories first.
            self.file_directory_cache[context] = self.file_items
            self.file_directory_cache.move_to_end(context)
            while len(self.file_directory_cache) > 64:
                self.file_directory_cache.popitem(last=False)
            if not path and target_storage == "internal":
                self.cleanup.cancel_root_read()
                self.cleanup.protected.children[""] = self.file_items
                self.cleanup.protection_root_failed = False
                self.cleanup.protected.update_rows()
                self.cleanup.update_protection_view()
            self.render_files()

        def request():
            if self.closing or generation != self.file_route_generation or token != self.token or context != self.file_context():
                return
            if self.pending:
                if self.pending is self.file_request:
                    self.file_next_route = request
                elif self.pending_quiet_status is True:
                    self.quiet_status_action = request
                return
            self.file_refresh_needed = False
            if not path and target_storage == "internal" and not notify and self.cleanup.root_read is not None:
                self.submit(self.cleanup.root_read.result, done, refresh_status=False, loading="files")
            else:
                self.submit(lambda: desk.files(token, "list", path, storage=target_storage), done,
                            refresh_status=False, loading="files")

        request()
        return True

    def drag_file(self, view, index):
        if (self.file_drag or not self.file_actions_ready()
                or view is not self.file_list or not 0 <= index < len(self.file_items)):
            return
        item = self.file_items[index]
        data = wx.CustomDataObject(wx.DataFormat(DEVICE_FILE_DRAG))
        data.SetData(b"1")
        source = wx.DropSource(self.file_list)
        source.SetData(data)
        self.poll.Stop()
        self.file_drag = (self.file_context(), self.child_file_path(item["name"]))
        try:
            source.DoDragDrop(wx.Drag_DefaultMove)
        finally:
            self.file_drag = None
            self.advance()

    def pick_copy_folder(self, event):
        self.pick_move_folder(event, action="copy")

    def pick_move_folder(self, event, *, action="move"):
        label = "复制" if action == "copy" else "移动"
        context = self.file_context()
        item = self.selected_file()
        if not item or not self.check_file_context(context):
            return
        source = self.child_file_path(item["name"])
        token, path, storage = context
        destination = path
        loaded = False
        self.poll.Stop()
        self.file_picker_open = True
        try:
            with wx.Dialog(self, title=f"{label}「{item['name']}」", style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER) as dialog:
                dip = self.FromDIP
                body = wx.BoxSizer(wx.VERTICAL)
                navigation = wx.BoxSizer(wx.HORIZONTAL)
                root = DeskButton(dialog, label="根目录", kind="compact")
                up = DeskButton(dialog, label="上一级", kind="compact")
                location = DeskLabel(dialog, style=wx.ST_ELLIPSIZE_START | wx.ST_NO_AUTORESIZE)
                navigation.Add(root, 0, wx.RIGHT, dip(ACTION_GAP))
                navigation.Add(up, 0, wx.RIGHT, dip(ACTION_GAP))
                navigation.Add(location, 1, wx.ALIGN_CENTER_VERTICAL)
                body.Add(navigation, 0, wx.EXPAND | wx.ALL, dip(12))
                folders = DeskActionList(dialog, size=dip((440, 235)), available=lambda _: loaded)
                folders.SetName("目标文件夹")
                body.Add(folders, 1, wx.EXPAND | wx.LEFT | wx.RIGHT, dip(12))
                actions = wx.BoxSizer(wx.HORIZONTAL)
                enter = dialog_button(dialog, wx.ID_ANY, "打开文件夹")
                cancel = dialog_button(dialog, wx.ID_CANCEL, "取消")
                apply = dialog_button(dialog, wx.ID_OK, label + "到此")
                actions.Add(enter)
                actions.AddStretchSpacer()
                actions.Add(cancel, 0, wx.RIGHT, dip(ACTION_GAP))
                actions.Add(apply)
                body.Add(actions, 0, wx.EXPAND | wx.ALL, dip(12))

                def update(_=None):
                    root.Enable(loaded and bool(destination))
                    up.Enable(loaded and bool(destination))
                    enter.Enable(loaded and folders.GetSelection() != wx.NOT_FOUND)
                    apply.Enable(loaded and destination != path)

                def load(target):
                    nonlocal loaded
                    if self.pending:
                        return
                    loaded = False
                    update()

                    def done(value, error):
                        nonlocal destination, loaded
                        if not self.file_picker_open:
                            return
                        if error:
                            dialog.EndModal(wx.ID_CANCEL)
                            self.toast(error, True)
                            return
                        destination = target
                        index = self.file_storage.GetSelection()
                        root = self.storage_targets[index].get("root", "/sdcard") if 0 <= index < len(self.storage_targets) else "/sdcard"
                        full_path = root + ("/" + destination if destination else "")
                        location.SetLabelText(full_path)
                        location.SetToolTip(full_path)
                        prefix = destination + "/" if destination else ""
                        folders.Set(sorted((entry["name"] for entry in value["items"]
                                            if entry["dir"] and prefix + entry["name"] != source), key=str.casefold))
                        loaded = True
                        update()

                    self.submit(lambda: desk.files(token, "list", target, storage=storage), done)

                def open_folder(_):
                    if loaded and folders.GetSelection() != wx.NOT_FOUND:
                        name = folders.GetStringSelection()
                        load(f"{destination}/{name}" if destination else name)

                root.Bind(wx.EVT_BUTTON, lambda _: load(""))
                up.Bind(wx.EVT_BUTTON, lambda _: load(destination.rpartition("/")[0]))
                enter.Bind(wx.EVT_BUTTON, open_folder)
                folders.Bind(wx.EVT_LISTBOX, update)
                folders.Bind(wx.EVT_LISTBOX_DCLICK, open_folder)
                dialog.SetSizerAndFit(body)
                dialog.CentreOnParent()
                load(destination)
                chosen = dialog.ShowModal() == wx.ID_OK and loaded
        finally:
            self.file_picker_open = False
        if chosen and self.move_file(context, source, destination, action=action):
            return
        self.advance()

    def move_file(self, context, source, destination, *, action="move"):
        if (destination == source or destination.startswith(source + "/")
                or destination == source.rpartition("/")[0]):
            return False
        return self.file_change(context, action, source, "已复制" if action == "copy" else "已移动", destination)

    def pick_upload(self, event):
        context = self.file_context()
        if not self.check_file_context(context):
            return
        self.poll.Stop()
        with wx.FileDialog(self, "选择要上传的文件", style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST | wx.FD_MULTIPLE) as dlg:
            if dlg.ShowModal() == wx.ID_OK and self.upload_files(context, context[1], dlg.GetPaths()):
                return
        self.advance()

    def upload_files(self, context, destination, filenames):
        if not self.check_file_context(context):
            return False
        files = [Path(name) for name in filenames]
        if not files or not all(path.is_file() or path.is_dir() for path in files):
            self.toast("请选择要上传的文件或文件夹。", True)
            return False
        token, _, storage = context

        def upload():
            completed = 0
            for path in files:
                remote = f"{destination}/{path.name}" if destination else path.name
                try:
                    desk.files(token, "upload", remote, str(path), storage)
                except RuntimeError as exc:
                    raise RuntimeError(f"已上传 {completed}/{len(files)} 项\n{exc}") from exc
                completed += 1
            return completed

        def done(result, error):
            if context != self.file_context():
                return
            self.invalidate_file_thumbs()
            self.file_thumb_cache.clear()
            self.file_directory_cache.clear()
            self.file_refresh_needed = True
            if storage == "internal":
                self.cleanup.invalidate_protection_tree()
            if error:
                self.toast(error, True)
                return
            self.toast(f"已上传 {result} 项")

        self.toast(f"正在上传 {len(files)} 项…", info=True)
        self.submit(upload, done, log=("文件管理", "上传文件到头显"))
        return True

    def make_folder(self, event):
        context = self.file_context()
        if not self.check_file_context(context):
            return
        self.poll.Stop()
        with wx.TextEntryDialog(self, "输入文件夹名称", "新建文件夹") as dlg:
            dlg.FindWindow(wx.ID_OK).SetLabel("新建")
            dlg.FindWindow(wx.ID_CANCEL).SetLabel("取消")
            if dlg.ShowModal() == wx.ID_OK:
                name = dlg.GetValue()
                if not name.strip() or name in (".", "..") or any(char in name for char in '/\\\0'):
                    self.toast("请输入有效的文件夹名称。", True)
                elif self.file_change(context, "mkdir", self.child_file_path(name), "已新建文件夹"):
                    return
        self.advance()

    def delete_file(self, event):
        context = self.file_context()
        item = self.selected_file()
        if not item or not self.check_file_context(context):
            return
        path = self.child_file_path(item["name"])
        prompt = ("仅可删除空文件夹。确定删除？" if item["dir"] else "删除后无法撤销。确定删除？")
        self.poll.Stop()
        with wx.MessageDialog(self, f"{item['name']}\n\n{prompt}", "删除", wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING) as dlg:
            dlg.SetYesNoLabels("删除", "取消")
            if dlg.ShowModal() == wx.ID_YES and self.file_change(context, "delete", path, "已删除"):
                return
        self.advance()

    def batch_file_change(self, action):
        context = self.file_context()
        if not self.file_multi_mode or not self.check_file_context(context):
            return
        items = [{"path": self.child_file_path(item["name"]), "dir": item["dir"]}
                 for item in self.file_items if item["name"] in self.file_selected_names]
        if not items:
            return
        self.poll.Stop()
        self.file_picker_open = True
        destination = ""
        accepted = False
        try:
            if action == "batch-download":
                with wx.DirDialog(self, "选择下载到的电脑目录", style=wx.DD_DEFAULT_STYLE | wx.DD_DIR_MUST_EXIST) as dlg:
                    accepted = dlg.ShowModal() == wx.ID_OK
                    if accepted:
                        destination = dlg.GetPath()
            else:
                with wx.MessageDialog(self, f"永久删除选中的 {len(items)} 项？所选文件夹中的全部内容也将删除，删除后无法恢复。",
                                      "确认批量删除", wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING) as dlg:
                    dlg.SetYesNoLabels("删除", "取消")
                    accepted = dlg.ShowModal() == wx.ID_YES
        finally:
            self.file_picker_open = False
        if not accepted or not self.check_file_context(context):
            self.advance()
            return
        token, _, storage = context
        deleting = action == "batch-delete"
        verb = "删除" if deleting else "下载"
        payload = json.dumps(items, ensure_ascii=False, separators=(",", ":"))

        def done(result, error):
            if context != self.file_context():
                return
            self.file_selected_names.clear()
            if deleting:
                self.invalidate_file_thumbs()
                self.file_thumb_cache.clear()
                self.file_directory_cache.clear()
                self.file_refresh_needed = True
                if storage == "internal":
                    self.cleanup.invalidate_protection_tree()
            self.update_file_actions()
            self.file_list.Refresh()
            if error:
                self.toast(error, True)
                return
            succeeded, failed = result["succeeded"], result["failed"]
            if failed:
                self.file_refresh_needed = True
            self.toast(f"已{verb} {succeeded} 项，失败 {failed} 项" if failed else f"已{verb} {succeeded} 项", bool(failed))

        self.toast(f"正在{verb} {len(items)} 项…", info=True)
        self.submit(lambda: desk.files(token, action, payload, destination, storage), done,
                    log=("文件管理", f"批量{verb}头显文件"))

    def download_file(self, event):
        context = self.file_context()
        item = self.selected_file()
        if not item or not self.check_file_context(context):
            return
        name = item["name"]
        suggestion = name if (not PureWindowsPath(name).is_reserved() and name == name.rstrip(". ")
                              and fullmatch(r'[^<>:"/\\|?*\x00-\x1f]+', name)) else "头显文件"
        remote = self.child_file_path(name)
        action = "archive" if item["dir"] else "download"
        if item["dir"]:
            suggestion += ".zip"
        self.poll.Stop()
        with wx.FileDialog(self, "保存文件夹 ZIP" if item["dir"] else "保存头显文件",
                           defaultFile=suggestion, wildcard="ZIP 文件 (*.zip)|*.zip" if item["dir"] else "*.*",
                           style=wx.FD_SAVE) as dlg:
            if dlg.ShowModal() == wx.ID_OK:
                destination = dlg.GetPath()
                if os.path.lexists(destination):
                    self.toast("同名文件已存在，请另存为其他名称。", True)
                elif self.file_change(context, action, remote, "已保存文件夹 ZIP" if item["dir"] else "已保存文件", destination):
                    return
        self.advance()

    def show_file_details(self, event):
        item = self.selected_file()
        if not item or not self.check_file_context(self.file_context()):
            return
        location = self.file_location.GetToolTip().GetTip().rstrip("/")
        kind = "文件夹" if item["dir"] else "文件"
        message = f"位置：{location}/{item['name']}\n类型：{kind}"
        if not item["dir"] and item["size"] >= 0:
            message += f"\n大小：{item['size']:,} 字节"
        with wx.MessageDialog(self, message, "头显文件详情", wx.OK) as dialog:
            dialog.SetOKLabel("关闭")
            dialog.ShowModal()

    def file_change(self, context, action, path, message, local=""):
        if not self.check_file_context(context):
            return False
        token, _, storage = context

        def done(value, error):
            if context == self.file_context():
                if action not in ("download", "archive"):
                    self.invalidate_file_thumbs()
                    self.file_thumb_cache.clear()
                    self.file_directory_cache.clear()
                    self.file_refresh_needed = True
                    if storage == "internal":
                        self.cleanup.invalidate_protection_tree()
                self.toast(error or message, bool(error))

        self.toast({"download": "正在下载文件…", "mkdir": "正在新建文件夹…",
                    "delete": "正在删除文件…", "move": "正在移动文件…", "copy": "正在复制文件…",
                    "archive": "正在生成文件夹 ZIP…"}.get(action, "正在处理文件…"), info=True)
        titles = {"delete": "删除头显文件", "rename": "重命名头显文件", "move": "移动头显文件",
                  "mkdir": "新建头显文件夹", "download": "下载头显文件"}
        self.submit(lambda: desk.files(token, action, path, local, storage), done,
                    log=("文件管理", titles.get(action, "操作头显文件")))
        return True

    def preview_file(self, event=None, item=None):
        context = self.file_context()
        item = item or self.selected_file()
        if not item or item["dir"] or not self.check_file_context(context):
            return
        name = item["name"]
        suffix = Path(name).suffix.lower()
        if suffix not in IMAGE_TYPES and suffix not in VIDEO_TYPES:
            self.toast("此文件格式暂不支持预览，可下载后打开。", True)
            return
        token, _, storage = context
        remote = self.child_file_path(name)

        def fetch():
            cache = TemporaryDirectory(prefix="VR-LinkDesk-Preview-", ignore_cleanup_errors=True)
            target = Path(cache.name) / ("preview" + suffix)
            try:
                desk.files(token, "download", remote, str(target), storage)
            except Exception:
                cache.cleanup()
                raise
            return cache, target

        def done(result, error):
            if error:
                self.toast(error, True)
                return
            cache, target = result
            if context != self.file_context() or self.book.GetSelection() != FILES_PAGE:
                cache.cleanup()
                return
            self.show_file_preview(name, cache, target)

        self.toast("正在准备预览…", info=True)
        self.submit(fetch, done, log=("文件管理", "下载头显文件"))

    def show_file_preview(self, name, cache, target):
        self.close_file_preview()
        dialog = wx.Dialog(self, title=name, style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
        self.file_preview = (dialog, cache)
        dip = self.FromDIP
        body = wx.BoxSizer(wx.VERTICAL)
        dialog.SetSizer(body)
        close = dialog_button(dialog, wx.ID_CLOSE, "关闭")
        close.Bind(wx.EVT_BUTTON, lambda _: self.close_file_preview())
        dialog.Bind(wx.EVT_CLOSE, lambda _: self.close_file_preview())
        try:
            with wx.LogNull():
                if target.suffix in IMAGE_TYPES:
                    image = wx.Image(str(target), IMAGE_TYPES[target.suffix])
                    if not image.IsOk():
                        raise ValueError
                    width, height = image.GetSize()
                    max_width, max_height = dip((720, 490))
                    scale = min(1, max_width / width, max_height / height)
                    if scale < 1:
                        image = image.Scale(max(1, round(width * scale)), max(1, round(height * scale)),
                                            wx.IMAGE_QUALITY_HIGH)
                    content = wx.StaticBitmap(dialog, bitmap=wx.Bitmap(image))
                else:
                    from wx import media

                    content = media.MediaCtrl(dialog, size=dip((640, 390)))

                    def play(_):
                        content.ShowPlayerControls()
                        content.Play()

                    content.Bind(media.EVT_MEDIA_LOADED, play)
                    if not content.Load(str(target)):
                        raise ValueError
        except (ImportError, ValueError, RuntimeError, OSError, wx.wxAssertionError):
            self.close_file_preview()
            self.toast("无法预览此文件，可下载后使用本地应用打开。", True)
            return
        body.Add(content, 1, wx.EXPAND | wx.ALL, dip(12))
        body.Add(close, 0, wx.ALIGN_RIGHT | wx.RIGHT | wx.BOTTOM, dip(12))
        dialog.SetEscapeId(wx.ID_CLOSE)
        body.SetSizeHints(dialog)
        dialog.CentreOnParent()
        dialog.Show()

    def close_file_preview(self):
        if self.file_preview:
            dialog, cache = self.file_preview
            self.file_preview = None
            for child in dialog.GetChildren():
                if hasattr(child, "Stop"):
                    child.Stop()
            dialog.DestroyChildren()
            dialog.Destroy()
            if cache is not None:
                cache.cleanup()

    def defer_app_action(self, token, action):
        if not (self.pending and self.pending_quiet_status and token):
            return False
        listing = self.active_app_list()
        if listing is None:
            return False

        def after_status():
            if not self.closing and self.token == token and self.active_app_list() is listing:
                action()

        self.quiet_status_action = after_status
        return True

    def load_apps(self, *, notify=False):
        if notify and self.defer_app_action(self.token, lambda: self.load_apps(notify=True)):
            return
        parallel_status = bool(self.pending and self.pending_quiet_status and not self.quiet_status_action)
        if self.apps_request or (self.pending and not parallel_status) or self.cleanup.busy or not self.token:
            self.toast("请等待当前操作结束并确认头显已连接。", True)
            return
        token = self.token
        request_id = object()
        self.apps_request_id = request_id

        def basic(items):
            if (self.closing or self.apps_request_id is not request_id or token != self.token
                    or (self.apps_token == token and self.app_items)):
                return
            self.apps_token = token
            self.app_items = items
            self.clear_content_loading()
            self.render_apps()

        def done(items, error):
            if token != self.token:
                return
            if error and self.apps_token != token:
                self.apps_token = token
                self.app_items = []
            if not error:
                self.apps_token = token
                self.app_items = items or []
                self.backfill_record_applications()
                for item in self.app_items:
                    key = token, item["package"]
                    if key in self.cache_measurements:
                        before, _ = self.cache_measurements[key]
                        self.cache_measurements[key] = before, app_cache_size(item)
            self.render_apps(preserve_scroll=True)
            if error:
                self.toast(error, True)
            elif not items:
                self.toast("未找到第三方应用。", info=True)
        def read():
            return desk.apps(token, on_basic=lambda items: wx.CallAfter(basic, items))

        self.poll.Stop()
        self.apps_request = self.apps_worker.submit(read)
        if parallel_status:
            self.pending_quiet_status = False
        else:
            self.pending = self.apps_request
        self.set_apps_enabled(False)
        self.begin_content_loading(self.apps_request, "apps")
        self.apps_request.add_done_callback(lambda future: wx.CallAfter(self.finish_apps, future, done))

    def finish_apps(self, future, done):
        if self.apps_request is not future:
            return
        self.apps_request = None
        self.apps_request_id = None
        if self.pending is future:
            if not self.closing:
                self.set_apps_enabled(bool(self.token))
            self.finished(future, done, False)
        elif self.closing:
            if not self.pending:
                self.Destroy()
        else:
            try:
                result = future.result()
            except Exception as exc:
                done(None, str(exc) or "操作失败")
            else:
                done(result, "")
            self.set_apps_enabled(bool(self.token))

    def set_apps_enabled(self, enabled):
        for listing in (self.uninstall_list, self.deep_list):
            if listing.reload.Enable(enabled):
                listing.reload.Refresh()
            # Owner-drawn buttons inherit the parent's enabled state. On Windows
            # changing the parent alone can leave their old pixels until hover.
            if listing.view.Enable(enabled):
                for child in listing.view.GetChildren():
                    if isinstance(child, (DeskButton, DeskLabel)):
                        child.Refresh()

    @staticmethod
    def application_bitmap(icon, side, *, fallback=True):
        if icon:
            try:
                with wx.LogNull():
                    image = wx.Image(BytesIO(b64decode(icon)), wx.BITMAP_TYPE_PNG)
                if image.IsOk():
                    return app_icon_bitmap(image, side)
            except (ValueError, wx.wxAssertionError):
                pass
        if fallback:
            return wx.ArtProvider.GetBitmap(wx.ART_EXECUTABLE_FILE, wx.ART_OTHER, (side, side))

    def render_apps(self, listing=None, *, preserve_scroll=False):
        if listing is None:
            listing = self.active_app_list()
        if listing is None:
            return
        view = listing.view
        rows = listing.rows
        dip = self.FromDIP
        query = listing.search.GetValue().strip().casefold()
        deep = listing.deep
        items = self.app_items if self.apps_token and self.apps_token == self.token else []

        def by_capacity(item):
            size = app_cache_size(item) if deep else app_storage_size(item)[0]
            return size < 0, -size if listing.descending else size

        scroll = view.GetViewStart() if preserve_scroll else (0, 0)
        view.Freeze()
        try:
            rows.Clear(True)
            for item in sorted(items, key=by_capacity):
                package, name = item["package"], item["name"] or item["package"]
                if query not in name.casefold() and query not in package.casefold():
                    continue
                row = wx.BoxSizer(wx.HORIZONTAL)
                side = dip(44)
                bitmap = self.application_bitmap(item["icon"], side)
                row.Add(wx.StaticBitmap(view, bitmap=bitmap), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, dip(12))
                labels = wx.BoxSizer(wx.VERTICAL)
                texts = [name, package]
                if deep:
                    blocked = app_cache_blocked(item)
                    measured = self.cache_measurements.get((self.apps_token, package))
                    comparison = cache_comparison(*measured) if measured else ""
                    if blocked:
                        texts.append(blocked)
                for index, text in enumerate(texts):
                    primary = index == 0
                    label = DeskLabel(view, style=wx.ST_ELLIPSIZE_END | wx.ST_NO_AUTORESIZE)
                    label.SetLabelText(text)
                    label.SetToolTip(text)
                    label.SetFont(desk_font(17 if primary else 13))
                    label.SetForegroundColour("#282828" if primary else "#747478")
                    label.SetMinSize((1, label.GetCharHeight() + dip(1)))
                    labels.Add(label, 0, wx.EXPAND)
                row.Add(labels, 1, wx.ALIGN_CENTER_VERTICAL)
                if deep:
                    size = app_cache_size(item)
                    value = "缓存未知" if size < 0 else f"缓存 {space_size(size)}"
                    subtitle = comparison
                    size_hint = "Android 系统报告的应用缓存"
                else:
                    size, system_usage = app_storage_size(item)
                    value = "大小未知" if size < 0 else space_size(size)
                    subtitle = ("系统统计" if system_usage else "APK 与 OBB") if size >= 0 else ""
                    size_hint = ("Android 统计的应用本体和数据，含缓存" if system_usage
                                 else "安装包大小包含 APK、拆分包和 OBB，不含存档和缓存")
                stats = wx.BoxSizer(wx.VERTICAL)
                capsule = None if deep else RoundedSurface(view, 12, "#EFEFF0", None)
                badge = DeskLabel(capsule or view, label=value)
                badge.SetFont(desk_font(CONTROL_TEXT_SIZE))
                badge.SetToolTip(size_hint)
                if capsule:
                    capsule.SetSizer(wx.BoxSizer(wx.VERTICAL))
                    capsule.GetSizer().Add(badge, 0, wx.ALIGN_CENTER_HORIZONTAL | wx.ALL, dip(4))
                    capsule.SetMinSize((badge.GetBestSize().width + dip(18), -1))
                stats.Add(capsule or badge, 0, wx.ALIGN_RIGHT)
                if subtitle:
                    detail = DeskLabel(view, label=subtitle)
                    detail.SetFont(desk_font(12))
                    detail.SetForegroundColour("#747478")
                    stats.Add(detail, 0, wx.ALIGN_RIGHT | wx.TOP, dip(3))
                row.Add(stats, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT | wx.RIGHT, dip(12))
                if deep:
                    action = DeskButton(view, label="打开清理页", kind="compact")
                    action.SetName(f"打开 {name} 的清理页")
                    action.SetToolTip(blocked or "在头显中打开应用设置，由你手动清除缓存")
                    action.Enable(not blocked)
                    action.Bind(wx.EVT_BUTTON, lambda _, p=package, t=self.apps_token: self.open_cache_settings(p, t))
                    row.Add(action, 0, wx.ALIGN_CENTER_VERTICAL)
                else:
                    check = DeskButton(view, label="诊断", kind="compact")
                    check.SetName(f"诊断 {name}")
                    check.SetToolTip("检查启动入口和最近一次退出原因，不启动应用")
                    check.Bind(wx.EVT_BUTTON, lambda _, p=package, t=self.apps_token: self.diagnose(p, t))
                    row.Add(check, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, dip(ACTION_GAP))
                    remove = DeskButton(view, label="卸载", kind="compact")
                    remove.SetName(f"卸载 {name}")
                    remove.Bind(wx.EVT_BUTTON, lambda _, p=package, t=self.apps_token: self.uninstall(p, t))
                    row.Add(remove, 0, wx.ALIGN_CENTER_VERTICAL)
                rows.Add(row, 0, wx.EXPAND | wx.TOP | wx.BOTTOM, dip(10 if deep else 8))
                rows.Add(divider(view), 0, wx.EXPAND)
            view.FitInside()
            view.Layout()
            listing.align()
            view.Scroll(*scroll)
        finally:
            view.Thaw()

    def open_cache_settings(self, package, token):
        if self.defer_app_action(token, lambda: self.open_cache_settings(package, token)):
            return
        if (self.pending or self.cleanup.busy or not token or token != self.token or token != self.apps_token
                or self.active_app_list() is not self.deep_list):
            self.toast("请连接头显并刷新应用缓存列表。", True)
            return
        item = next((item for item in self.app_items if item["package"] == package), None)
        if item is None:
            self.toast("请刷新应用缓存列表后重试。", True)
            return
        blocked = app_cache_blocked(item)
        if blocked:
            self.toast(blocked, True)
            return

        def done(result, error):
            if token != self.token:
                return
            if error:
                self.toast(error, True)
                return
            self.cache_measurements[(token, package)] = result["before"], None
            self.render_apps()
            self.toast(result["message"])

        self.toast("正在打开头显应用设置…", info=True)
        self.submit(lambda: desk.deep(token, package), done, log=("应用管理", "深度检查头显应用"),
                    application=self.application_snapshot(package))

    def diagnose(self, package, token):
        if self.defer_app_action(token, lambda: self.diagnose(package, token)):
            return
        if (self.pending or self.cleanup.busy or not token or token != self.token or token != self.apps_token
                or self.active_app_list() is not self.uninstall_list):
            self.toast("请等待设备连接后刷新列表。", True)
            return
        def done(value, error):
            if token != self.token:
                return
            self.toast(error or value, bool(error))
        self.toast("正在诊断应用…", info=True)
        self.submit(lambda: desk.diagnose(token, package), done, log=("应用管理", "检查头显应用"),
                    application=self.application_snapshot(package))

    def uninstall(self, package, token):
        if self.defer_app_action(token, lambda: self.uninstall(package, token)):
            return
        if (not package or not token or self.token != token or self.apps_token != token or self.pending
                or self.cleanup.busy or self.active_app_list() is not self.uninstall_list):
            self.toast("请先刷新并选择要卸载的应用。", True)
            return
        self.poll.Stop()
        with wx.MessageDialog(self, f"卸载 {package} 将删除其本地数据。", "确认卸载？",
                              wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING) as dlg:
            dlg.SetYesNoLabels("卸载", "取消")
            if dlg.ShowModal() != wx.ID_YES:
                self.advance()
                return
        def done(value, error):
            self.apps_token = ""
            if not error:
                self.cache_measurements.pop((token, package), None)
            self.toast(error or "已卸载", bool(error))
        self.toast("正在卸载应用…", info=True)
        self.submit(lambda: desk.uninstall(token, package), done, log=("应用管理", "卸载头显应用"),
                    application=self.application_snapshot(package))

    def loading_page(self, scope):
        page = self.book.GetSelection()
        if scope == "apps" and not self.app_items and self.apps_token != self.token:
            listing = self.active_app_list()
            if listing is not None:
                return listing.view.GetParent()
        elif scope == "files" and page == FILES_PAGE:
            if not self.file_ready and not self.file_items:
                return self.book.GetCurrentPage()
        elif (scope == "protection" and page == SPACE_PAGE
              and self.space_tabs.GetSelection() == CLEANUP_TAB and self.cleanup.sections.GetSelection() == 2):
            if "" not in self.cleanup.protected.children and not self.cleanup.protection_root_failed:
                return self.cleanup.sections.GetCurrentPage()
        return None

    def position_content_indicator(self, page):
        indicator = self.content_indicator
        # Use the data viewport rather than the page including its toolbar.
        viewport = page
        if page is self.file_list.GetParent():
            viewport = self.file_empty if self.file_empty.IsShown() else self.file_list
        elif page is self.uninstall_list.view.GetParent():
            viewport = self.uninstall_list.view
        elif page is self.deep_list.view.GetParent():
            viewport = self.deep_list.view
        elif page is self.cleanup.protected.GetParent():
            viewport = (self.cleanup.protected if self.cleanup.protected.IsShown()
                        else self.cleanup.protection_placeholder)
        bounds = viewport.GetScreenRect()
        width, height = indicator.GetSize()
        if bounds.width < width or bounds.height < height:
            return False
        center = wx.Point(bounds.x + (bounds.width - width) // 2,
                          bounds.y + (bounds.height - height) // 2)
        indicator.Move(self.panel.ScreenToClient(center))
        return True

    def begin_content_loading(self, future, scope):
        if self.closing or (self.pending is not future and self.apps_request is not future) or future.done() or not self.book.IsShown():
            return
        page = self.loading_page(scope)
        if not page:
            return
        self.content_loading_page = page
        if page is self.file_list.GetParent():
            self.file_empty.Hide()
            self.file_list.Show()
            page.Layout()
        self.show_content_indicator()
        # A newly selected Simplebook page may not have its final bounds yet.
        wx.CallAfter(self.show_content_indicator)

    def show_content_indicator(self):
        page = self.content_loading_page
        if (self.closing or not page or self.IsIconized() or not page.IsShownOnScreen()
                or not self.position_content_indicator(page)):
            return
        if not self.content_indicator.IsShown():
            self.content_indicator.Show()
            self.content_indicator.Start()
        self.content_indicator.Raise()

    def clear_content_loading(self):
        page = self.content_loading_page
        self.content_loading_page = None
        if page and page is self.file_list.GetParent() and not self.closing:
            self.update_file_actions()
        self.content_indicator.Stop()
        self.content_indicator.Hide()

    def on_content_visibility(self, event):
        hidden = event.IsIconized() if event.GetEventType() == wx.EVT_ICONIZE.typeId else not event.IsShown()
        if hidden:
            self.content_indicator.Stop()
            self.content_indicator.Hide()
        elif self.content_loading_page is not None:
            wx.CallAfter(self.show_content_indicator)
        event.Skip()

    def on_content_size(self, event):
        if self.content_loading_page is not None:
            wx.CallAfter(self.show_content_indicator)
        event.Skip()

    def submit(self, action, done, *, refresh_status=True, loading=None, log=None, application=None):
        self.poll.Stop()
        if refresh_status:
            for button in (self.primary, self.off, self.refresh):
                button.Disable()
            self.set_apps_enabled(False)
        self.pending = (self.worker.submit(events.execute, *log, action, task_application=application)
                        if log else self.worker.submit(action))
        if loading == "files":
            self.file_request = self.pending
        if loading:
            self.begin_content_loading(self.pending, loading)
        self.pending.add_done_callback(lambda f: wx.CallAfter(self.finished, f, done, refresh_status))

    def finished(self, future, done, refresh_status=True):
        self.pending = None
        self.file_request = None
        self.clear_content_loading()
        if self.closing:
            self.Destroy()
            return
        try:
            result = future.result()
        except Exception as exc:
            refresh_status = True
            done(None, str(exc) or "操作失败")
        else:
            done(result, "")
        if not self.file_picker_open:
            if refresh_status:
                self.start(quiet=True)
            else:
                self.advance()

    def center_device(self, event):
        self.placeholder.Centre()
        if hasattr(self, "photo"):
            self.photo.Centre()
        event.Skip()

    def show_device(self, name, resize=False):
        if not resize and name == self.image_name:
            return
        self.image_name = name
        self.photo.Hide()
        self.placeholder.Show()
        if not name or not fullmatch(r"[A-Za-z0-9_-]+\.png", name):
            return
        path = Path(__file__).with_name("images") / name
        if not path.is_file():
            return
        with wx.LogNull():
            image = wx.Image(str(path), wx.BITMAP_TYPE_PNG)
        if not image.IsOk():
            return
        w, h = image.GetWidth(), image.GetHeight()
        width, height = self.preview.GetMinSize()
        factor = min(width / w, height / h)
        scaled = image.Scale(max(1, round(w * factor)), max(1, round(h * factor)),
                             wx.IMAGE_QUALITY_HIGH)
        self.photo.SetBitmap(wx.Bitmap(scaled))
        self.photo.SetSize(scaled.GetWidth(), scaled.GetHeight())
        self.photo.Centre()
        self.placeholder.Hide()
        self.photo.Show()

    def dismiss_moved_notice(self, event):
        self.notice.Hide()
        event.Skip()

    def hide_notice(self, event):
        self.notice.Hide()

    def make_notice(self, owner):
        notice = wx.PopupWindow(owner, flags=wx.BORDER_NONE)
        notice.SetBackgroundStyle(wx.BG_STYLE_PAINT)
        notice.Bind(wx.EVT_PAINT, self.paint_notice)
        notice.Bind(wx.EVT_LEFT_UP, self.notice_clicked)
        return notice

    def notice_clicked(self, event):
        self.hide_notice(None)
        if self.notice_style == self.notice_styles["error"]:
            self.show_page(HISTORY_PAGE)

    def paint_notice(self, event):
        notice = event.GetEventObject()
        dc = wx.AutoBufferedPaintDC(notice)
        bg, fg, icon = self.notice_style
        w, h = notice.GetClientSize()
        dip = notice.FromDIP
        dc.DrawBitmap(rounded_bitmap(w, h, colour_key(self.panel.GetBackgroundColour()),
                                     ((0, 0, w, h, dip(12), bg),)), 0, 0)
        dc.DrawBitmap(icon, dip(12), (h - icon.GetHeight()) // 2, True)
        dc.SetFont(notice.GetFont())
        dc.SetTextForeground(wx.Colour(fg))
        for index, line in enumerate(self.notice_lines):
            draw_text(dc, line, dip(20) + icon.GetWidth(), dip(10) + index * self.notice_line_height)

    def toast(self, text, error=False, *, info=False):
        owner = self
        if not text or not owner.IsShownOnScreen() or owner.IsIconized():
            return
        self.hide_notice(None)
        notice = owner.notice
        anchor = self.panel
        self.notice_text = text
        self.notice_style = self.notice_styles["error" if error else "info" if info else "success"]
        dc = wx.ClientDC(anchor)
        notice.SetFont(desk_font(CONTROL_TEXT_SIZE))
        dc.SetFont(notice.GetFont())
        limit = self.FromDIP(270)
        lines = []
        for line in text.split("\n"):
            start = offset = 0
            widths = dc.GetPartialTextExtents(line) if line else []
            for i, width in enumerate(widths):
                if width - offset > limit and i > start:
                    lines.append(line[start:i])
                    start, offset = i, widths[i - 1]
            lines.append(line[start:])
        if error:
            lines.append("查看日志")
        self.notice_lines = lines
        self.notice_line_height = max(dc.GetCharHeight(), dc.GetTextExtent("唤醒")[1])
        width = max(dc.GetTextExtent(line)[0] for line in lines) + self.FromDIP(32) + self.notice_style[2].GetWidth()
        height = max(self.notice_style[2].GetHeight(), len(lines) * self.notice_line_height) + self.FromDIP(20)
        margin = self.FromDIP(12)
        notice.SetClientSize((width, height))
        notice.Move(anchor.ClientToScreen((anchor.ClientSize.width - width - margin, margin)))
        notice.Show()
        notice.Refresh()
        notice.Update()
        self.expiry.StartOnce(6000 if error else 3000)

    def check_updates(self, *, manual=False):
        if self.closing or self.checking_update or self.updating:
            return
        self.checking_update = True
        self.check_update_button.Disable()
        self.check_update_button.show_ring(True)
        self.check_manual = manual
        self.update_animation_start = monotonic()
        self.check_future = (self.update_worker.submit(events.execute, "更新与设置", "检查客户端更新",
                                                       updater.check_latest, self.current_version, refresh=True)
                             if manual else self.update_worker.submit(updater.check_latest, self.current_version))
        self.spin_timer.Start(29)

    def spin_update(self, event):
        if self.closing or not (self.checking_update or self.updating):
            self.spin_timer.Stop()
            return
        elapsed = monotonic() - self.update_animation_start
        if self.checking_update and self.check_future.done() and (not self.check_manual or elapsed >= 0.7):
            self.spin_timer.Stop()
            self.finish_update_check(self.check_future, self.check_manual)
            return
        if self.updating:
            received, total = self.update_progress
            if total:
                start, sweep = 0, min(360, round(360 * received / total))
            else:
                start, sweep = int(elapsed * 30) % 60 * 6, 79
            phase = int((elapsed % 1.2) * 30 / 1.2)
            frame = update_progress_bitmap(self.FromDIP(32), start, sweep, phase)
        else:
            frames = self.check_frames
            frame = frames[int(elapsed * len(frames) / 0.7) % len(frames)]
        self.check_update_button.SetBitmapDisabled(frame)
        self.check_update_button.Refresh()

    def finish_update_check(self, future, manual):
        if self.closing:
            return
        self.checking_update = False
        self.check_update_button.show_ring(False)
        self.check_update_button.Enable()
        self.available_update = None
        error = ""
        try:
            self.available_update = future.result()
        except updater.UpdateError as exc:
            error = str(exc)
        except Exception:
            error = "无法检测更新，请稍后重试。"
        available = self.available_update
        self.release_notes.update_notes(available)
        self.update_failed = bool(available and updater.failed_update(self.current_version, available.latest_version))
        action = f"更新至 v{available.latest_version}" if available else "检测更新"
        self.update_badge.display(f"最新 v{available.latest_version}" if available else "")
        icon = self.install_icon if available else self.check_frames[0]
        self.check_update_button.SetBitmap(icon)
        self.check_update_button.SetBitmapDisabled(icon)
        self.check_update_button.SetName(action)
        self.check_update_button.SetToolTip(action)
        self.check_update_button.GetParent().GetParent().Layout()
        if manual:
            message = f"最新正式版 v{available.latest_version}。" if available else "已是最新版本。"
            if available and available.step_error:
                message += available.step_error + (" 点击更新可确认完整包或重新检测。" if available.full else " 请重试。")
            self.toast(error or message, bool(error or (available and available.step_error)))

    def show_overport_version(self, future):
        if self.closing:
            return
        try:
            version = future.result()
        except Exception:
            version = ""
        self.overport_version.SetLabel(version or "未检测到版本")
        self.overport_version.GetParent().Layout()

    def on_overport_update(self, event):
        available = self.overport_update
        if available:
            with wx.FileDialog(self, "保存已校验的 overport 压缩包",
                               defaultFile=f"overport-{available.version}-windows.zip",
                               wildcard="ZIP 压缩包 (*.zip)|*.zip", style=wx.FD_SAVE) as dialog:
                if dialog.ShowModal() != wx.ID_OK:
                    return
                destination = Path(dialog.GetPath())
            if destination.exists():
                self.toast("该位置已有同名文件，请选择其他名称。", True)
                return
            self.toast("正在下载并校验 overport 压缩包…", info=True)

            def save_archive():
                archive = updater.download(available)
                created = False
                try:
                    with archive.open("rb") as source, destination.open("xb") as output:
                        created = True
                        copyfileobj(source, output)
                except OSError:
                    if created:
                        destination.unlink(missing_ok=True)
                    raise
                finally:
                    updater.discard(archive)

            action = save_archive
        else:
            self.toast("正在检测 overport 更新…", info=True)
            action = check_overport_update
        self.overport_button.Disable()
        self.overport_button.show_ring(True)
        future = self.update_worker.submit(events.execute, "更新与设置", "更新 overport", action)
        future.add_done_callback(lambda f: wx.CallAfter(self.finish_overport_update, f, bool(available)))

    def finish_overport_update(self, future, downloading):
        if self.closing:
            return
        self.overport_button.show_ring(False)
        self.overport_button.Enable()
        try:
            result = future.result()
        except updater.UpdateError as error:
            self.toast(str(error), True)
            return
        except Exception:
            self.toast("无法保存 overport 压缩包，请检查网络和保存位置。" if downloading else
                       "无法检测 overport 更新，请稍后重试。", True)
            return
        if downloading:
            self.overport_update = None
            self.overport_badge.display("")
            self.overport_button.SetBitmap(self.check_frames[0])
            self.overport_button.SetName("检测 overport 更新")
            self.overport_button.SetToolTip("检测 overport 更新")
            self.toast("压缩包已校验并保存。请退出 overport，将新版解压到新目录后手动打开。")
            return
        version, self.overport_update = result
        self.overport_version.SetLabel(version or "未检测到版本")
        available = self.overport_update
        action = f"下载 overport {available.version}" if available else "检测 overport 更新"
        self.overport_badge.display(f"更新至 {available.version}" if available else "")
        self.overport_button.SetBitmap(self.install_icon if available else self.check_frames[0])
        self.overport_button.SetName(action)
        self.overport_button.SetToolTip(action)
        self.overport_version.GetParent().Layout()
        self.toast(f"overport {available.version} 可下载。" if available else "overport 已是最新版本。")

    def update_blocking_reason(self):
        if self.closing:
            return "程序正在退出"
        if self.pending and not self.pending_quiet_status:
            return "其他任务正在执行"
        if self.queue or self.active:
            return "安装队列正在执行"
        if self.cleanup.busy:
            return "空间管理任务正在执行"
        if self.direct_busy or (self.test_awake_future and self.test_awake_action != "status"):
            return "头显操作正在执行"
        if self.file_drag or self.file_picker_open:
            return "文件选择或拖放正在进行"
        if self.file_preview:
            return "文件预览窗口尚未关闭"
        if self.recording_session or self.live_capture:
            return "录制或投屏正在进行"
        return ""

    def can_install_update(self):
        return not self.update_blocking_reason()

    def log_update_blocked(self, stage, reason):
        task = events.Task("更新与设置", "更新客户端")
        task.emit(stage, "failed", "UPDATE_BLOCKED", reason + "。", "完成当前操作后重试。", terminal=True)

    def install_update(self, event):
        plan = self.available_update
        if self.updating or self.update_waiting or self.checking_update or not plan:
            return
        reason = self.update_blocking_reason()
        if reason:
            self.log_update_blocked("准备下载", reason)
            self.toast(reason + "，请完成后再更新。", True)
            return
        if self.pending and self.pending_quiet_status:
            if self.quiet_status_action is not None:
                self.log_update_blocked("准备下载", "已有操作等待设备状态检查")
                self.toast("已有操作等待设备状态检查，请完成后再更新。", True)
                return
            self.update_waiting = True
            self.poll.Stop()
            self.check_update_button.Disable()
            self.toast("正在等待设备状态检查完成，然后开始更新。", info=True)
            return
        full = False
        if (not plan.steps or self.update_failed) and plan.full:
            detail = plan.step_error or "之前的增量更新未完成。"
            message = (f"{detail}\n更新至最新正式版 v{plan.latest_version}，也可以下载完整安装包"
                       f"（{plan.full.size / 1048576:.1f} MB）。")
            retry = "重试增量" if plan.steps else "重新检测"
            with wx.MessageDialog(self, message, "更新 VR LinkDesk",
                                  wx.YES_NO | wx.CANCEL | wx.NO_DEFAULT) as dialog:
                dialog.SetYesNoCancelLabels("下载完整包", retry, "取消")
                choice = dialog.ShowModal()
            if choice == wx.ID_YES:
                full = True
            elif choice != wx.ID_NO:
                return
            elif not plan.steps:
                self.check_updates(manual=True)
                return
            if self.closing or self.pending or self.update_blocking_reason() or plan != self.available_update:
                self.toast("当前状态已变化，请重新点击更新。", True)
                return
        if not full and not plan.steps:
            error = plan.step_error or "无法读取连续增量包。"
            self.log_update_blocked("准备下载", error)
            self.toast(error + " 请重新检测更新。", True)
            self.check_updates(manual=True)
            return
        self.updating = True
        self.update_progress = (0, None)
        self.update_animation_start = monotonic()
        self.check_update_button.SetName(f"正在更新至 v{plan.latest_version}")
        self.check_update_button.Disable()
        self.spin_timer.Start(29)
        self.toast(f"正在下载并校验更新至 v{plan.latest_version}…", info=True)

        def report(received, total):
            # The timer reads one complete sample without scheduling a UI event for each chunk.
            self.update_progress = (received, total)

        def done(installers, error):
            self.spin_timer.Stop()
            self.updating = False
            self.check_update_button.SetName(f"更新至 v{plan.latest_version}")
            self.check_update_button.SetBitmapDisabled(self.install_icon)
            self.check_update_button.Enable()
            if error:
                if not full:
                    self.update_failed = True
                self.toast(error + (" 请点击更新重试或确认完整包。" if not full else ""), True)
                return
            reason = self.update_blocking_reason()
            if reason or self.pending:
                reason = reason or "设备状态检查正在执行"
                self.log_update_blocked("启动安装向导", reason)
                self.toast(reason + "，请完成后再更新。", True)
                return
            handoff = self.direct_session.request({"op": "begin-update-handoff"})
            if not handoff.get("ok") or not handoff.get("data"):
                self.log_update_blocked("启动安装向导", "头显直连操作正在执行")
                self.toast("头显直连操作正在执行，请完成后再更新。", True)
                return
            try:
                if full:
                    updater.launch(installers, plan.full)
                else:
                    updater.launch_chain(installers, plan.steps, self.current_version)
            except (OSError, updater.UpdateError):
                self.direct_session.request({"op": "end-update-handoff"})
                if not full:
                    self.update_failed = True
                task = events.Task("更新与设置", "更新客户端")
                task.emit("启动安装向导", "failed", "UPDATE_LAUNCH_FAILED", "无法启动 Windows 更新程序。", "请重试。", terminal=True)
                self.toast("无法启动 Windows 更新程序，请重试。", True)
                return
            self.exit_application()

        self.submit(lambda: updater.download(plan.full, progress=report) if full else
                    updater.download_chain(plan.steps, progress=report), done,
                    log=("更新与设置", "下载客户端更新"))

    def copy_address(self, event):
        if not self.auto_status.get("endpoint"):
            self.toast("无线地址尚未获取。", True)
            return
        copied = False
        if wx.TheClipboard.Open():
            try:
                copied = wx.TheClipboard.SetData(wx.TextDataObject(self.auto_status.get("endpoint", "")))
            finally:
                wx.TheClipboard.Close()
        self.toast("地址已复制" if copied else "无法复制地址，请重试。", not copied)

    def size_wireless_details(self, event):
        height = self.wifi_details.GetSizer().GetMinSize().height
        self.wifi_details.SetSize((self.wifi_clip.ClientSize.width, height))
        self.wifi_details.Layout()
        event.Skip()

    def toggle_wireless_details(self, event):
        self.wifi_expanded = expanded = not self.wifi_expanded
        self.wifi_more.SetLabel("收起高级操作" if expanded else "更多操作")
        self.wifi_more.SetName("收起高级操作" if expanded else "展开高级操作")
        self.wifi_from = self.wifi_fraction
        self.wifi_started = monotonic()
        self.wifi_timer.Start(16)

    def animate_wireless_details(self, event):
        distance = int(self.wifi_expanded) - self.wifi_from
        duration = 0.18 * abs(distance)
        t = min(1.0, (monotonic() - self.wifi_started) / duration) if duration else 1.0
        self.wifi_fraction = self.wifi_from + distance * t * t * (3 - 2 * t)
        if t == 1:
            self.wifi_timer.Stop()
        height = round(self.wifi_details.GetSizer().GetMinSize().height * self.wifi_fraction)
        self.wifi_clip.SetMinSize((1, height))
        self.wifi_clip.Show(height > 0)
        self.device_scroller.Layout()
        if t == 1 and self.wifi_expanded:
            self.device_scroller.Scroll(0, self.device_scroller.scroll_metrics()[2])

    def show_page(self, index):
        self.show_from_tray()
        self.select(index)

    def locate_connection(self, key):
        self.show_page(DEVICE_PAGE)
        if key == "assistant":
            if not self.wifi_expanded:
                self.toggle_wireless_details(None)
            wx.CallLater(220, self.scroll_to_assistant)
            return
        key = "connect" if key == "wifi" else key
        if key in self.step_help:
            self.expanded_steps.add(key)
            self.render_device_flow()
            button = self.step_help[key]
            button.SetFocus()
            x, y = self.device_scroller.CalcUnscrolledPosition(button.GetPosition())
            self.device_scroller.Scroll(0, max(0, y // self.FromDIP(12) - 1))

    def scroll_to_assistant(self):
        if self and not self.closing and self.wifi_expanded and self.book.GetSelection() == DEVICE_PAGE:
            self.wifi_more.SetFocus()
            self.device_scroller.Scroll(0, self.device_scroller.scroll_metrics()[2])

    def tray_action(self, key, snapshot=None):
        self.show_from_tray()
        current = self.compute_device_flow()
        if self.direct_busy or current["busy"] or self.quiet_status_action or (self.pending and not self.pending_quiet_status):
            self.toast("请等待当前操作完成。", info=True)
            return
        if snapshot and (snapshot["target"] != current["target"] or snapshot["fingerprint"] != current["fingerprint"]
                         or not device_flow.step(current, key)["enabled"]):
            self.toast("设备状态已变化，请重新确认。", info=True)
            return
        self.menu_source = True
        try:
            if key == "connect":
                self.change_wifi_connection(None)
            elif key == "auto":
                if current["auto"]["showStop"]:
                    self.start("auto-off")
                else:
                    self.start_auto_reconnect()
            elif self.pending:
                self.quiet_status_action = lambda: self.tray_action("status")
            else:
                self.start()
            if self.quiet_status_action:
                deferred = self.quiet_status_action
                def from_menu():
                    self.menu_source = True
                    try:
                        deferred()
                    finally:
                        self.menu_source = False
                self.quiet_status_action = from_menu
        finally:
            self.menu_source = False

    def copy_paired_identity(self, event):
        text = self.paired_device_label.GetName()
        if not text:
            return
        self.copy_text(text, "设备信息已复制")

    def copy_text(self, text, message):
        copied = False
        if wx.TheClipboard.Open():
            try:
                copied = wx.TheClipboard.SetData(wx.TextDataObject(text))
            finally:
                wx.TheClipboard.Close()
        self.toast(message if copied else "复制失败，请重试。", not copied)

    def refresh_assistant_details(self, view):
        version = device_flow.companion_version(self.auto_status, self.direct_state)
        text = "版本 " + version if version else "版本未知"
        self.assistant_version.SetLabelText(text)
        self.assistant_version.SetToolTip(text)
        expanded = "assistant" in self.expanded_steps
        help_button = self.step_help["assistant"]
        help_button.SetName("头显助手连接说明，" + ("已展开" if expanded else "已收起"))
        help_button.SetToolTip("收起说明" if expanded else "展开说明")
        contacted = self.verified_assistant_at if view["pair"]["hasPairing"] else ""
        self.assistant_contact.SetLabel(f"最近通信　{contacted or '未知'}")
        self.assistant_comparison.SetLabel(
            f"客户端版本　{self.current_version}　　头显助手版本　{version or '未知'}")
        if "assistant" not in self.help_motion:
            self.assistant_comparison.Show(expanded)
            self.assistant_contact.Show(expanded)
            self.assistant_info.Show(expanded)
            self.assistant_info.SetMinSize((1, self.assistant_info.Sizer.MinSize.height))
            self.fit_assistant_details()

    def refresh_assistant_button(self, view):
        token = device_flow.companion_target(self.auto_status, self.direct_state)
        if token != self.assistant_update_token:
            self.assistant_update_token = None
        available = bool(self.assistant_update_token)
        button = self.check_assistant
        button.Enable(bool(token and not view["busy"] and not self.pending
                           and not self.assistant_action))
        if self.assistant_action:
            name = "正在更新头显助手" if self.assistant_action == "update-companion" else "正在检查头显助手"
        else:
            name = "更新头显助手" if available else "检查助手更新"
            icon = self.install_icon if available else self.check_frames[0]
            button.SetBitmap(icon)
            button.SetBitmapDisabled(icon)
        button.SetName(name)
        button.SetToolTip(name)

    def spin_assistant(self, event):
        if self.closing or not self.assistant_action:
            self.assistant_timer.Stop()
            return
        elapsed = monotonic() - self.assistant_started
        if self.assistant_action == "update-companion":
            frame = update_progress_bitmap(self.FromDIP(32), int(elapsed * 30) % 60 * 6, 79,
                                           int((elapsed % 1.2) * 30 / 1.2))
        else:
            frames = self.check_frames
            frame = frames[int(elapsed * len(frames) / 0.7) % len(frames)]
        self.check_assistant.SetBitmapDisabled(frame)

    def recheck_assistant(self, event):
        view = self.compute_device_flow()
        token = device_flow.companion_target(self.auto_status, self.direct_state)
        if (self.pending or self.direct_busy or self.assistant_action or view["busy"] or self.file_drag
                or self.file_picker_open or self.cleanup.busy or self.reconnect_prompt_open):
            self.toast("请等待当前操作完成。", info=True)
            return
        if not token:
            self.toast("请先通过 USB 或 Wi-Fi 连接目标头显。", True)
            return
        mode = "update-companion" if token == self.assistant_update_token else "check-companion"
        self.start(mode, quiet=True, auto_token=token)

    def complete_assistant_action(self, future, token):
        delay = 0.7 - (monotonic() - self.assistant_started)
        if not self.closing and delay > 0:
            wx.CallLater(max(1, int(delay * 1000)), self.complete_assistant_action, future, token)
            return
        self.assistant_timer.Stop()
        self.check_assistant.show_ring(False)
        action, self.assistant_action = self.assistant_action, ""
        self.finish(future, True, token, action)

    def assistant_result(self, mode, token, message, failed):
        updating = mode == "update-companion"
        if token != device_flow.companion_target(self.auto_status, self.direct_state):
            self.assistant_update_token = None
            return "头显连接已变化，请重新检查助手更新。", True
        if failed:
            return ("更新头显助手失败，" if updating else "检查头显助手失败，") + (message or "请重试。"), True
        if updating:
            self.assistant_update_token = None
            return message or "头显助手更新完成。", False
        self.assistant_update_token = token if message == "available" else None
        return {
            "current": ("头显助手版本与当前客户端版本一致", False),
            "available": ("发现新版头显助手，请点击上箭头更新。", False),
            "newer": ("头显助手版本更高，请升级电脑客户端。", False),
            "missing": ("未找到头显助手，请连接 USB 并重新配对。", True),
        }.get(message, ("未能识别头显助手版本，请重新检查。", True))

    def maybe_check_companion(self):
        state = self.auto_status
        token = device_flow.companion_target(state, {})
        key = ((token, "usb", state.get("usbSession")) if state.get("usb") else
               (token, "wifi", state.get("endpoint"))) if token else None
        if not key:
            if not state.get("wifiVerificationPending"):
                self.checked_companion_session = None
            return False
        if (key == self.checked_companion_session or token != device_flow.companion_target(state, self.direct_state)
                or self.pending or self.direct_busy or self.closing
                or self.file_drag or self.file_picker_open or self.cleanup.busy or self.reconnect_prompt_open):
            return False
        self.checked_companion_session = key
        self.start("repair-companion", quiet=True, auto_token=token)
        return True

    def toggle_step_help(self, key):
        control = {"usb": self.usb_hint, "pair": self.direct_pair_hint,
                   "wireless": self.headset_wifi_guidance,
                   "connect": self.wifi_connect_hint, "auto": self.auto_hint,
                   "assistant": self.assistant_info}[key]
        start = control.Size.height if control.IsShown() else 0
        previous = getattr(control, "text", "")
        interrupted = self.help_motion.pop(key, None)
        if interrupted and interrupted[1] == interrupted[2]:
            for label in control.Children:
                label.SetForegroundColour("#747478")
        self.expanded_steps.symmetric_difference_update({key})
        self.render_device_flow()
        end = control.MinSize.height if control.IsShown() else 0
        if not (start or end):
            return
        if key == "assistant":
            self.assistant_contact.Show()
            self.assistant_comparison.Show()
        elif key not in self.expanded_steps and previous:
            control.SetLabel(previous)
        control.Show()
        self.help_motion[key] = (control, start, end, monotonic(), 0.0)
        self.help_timer.Start(16)
        self.animate_help(None)

    def fit_assistant_details(self):
        if self.wifi_expanded and self.wifi_fraction == 1:
            height = self.wifi_details.Sizer.MinSize.height
            self.wifi_clip.SetMinSize((1, height))

    def animate_help(self, event):
        finished = False
        reveal_bottom = "assistant" in self.help_motion and "assistant" in self.expanded_steps
        now = monotonic()
        for key, (control, start, end, last, progress) in list(self.help_motion.items()):
            # Keep intermediate frames when the event loop stalls during a resize.
            t = min(1.0, progress + min(0.25, (now - last) / 0.16))
            self.help_motion[key] = (control, start, end, now, t)
            fraction = t * t * (3 - 2 * t)
            control.SetMinSize((1, round(start + (end - start) * fraction)))
            if start == end:
                for label in control.Children:
                    label.SetForegroundColour(wx.Colour(*(round(255 - (255 - channel) * fraction)
                                                          for channel in (116, 116, 120))))
                    label.Refresh()
            if t == 1:
                del self.help_motion[key]
                if key != "assistant":
                    control.layout_key = None
                finished = True
        if not self.help_motion:
            self.help_timer.Stop()
        if finished:
            self.render_device_flow()
        else:
            self.fit_assistant_details()
            self.device_scroller.Layout()
        if reveal_bottom and self.wifi_expanded:
            self.device_scroller.Scroll(0, self.device_scroller.scroll_metrics()[2])

    def device_hint(self, panel, body, text):
        hint = DeviceInstruction(panel, text)
        hint.SetToolTip(text)
        body.Add(hint, 0, wx.EXPAND | wx.LEFT, self.FromDIP(32))
        return hint

    def fit_connection_summary(self, summary, overflow):
        if not summary or not overflow:
            return
        text = summary.GetName()
        available = summary.GetClientSize().width
        wrap = bool(text and available > 0 and summary.GetTextExtent(text)[0] > available)
        if wrap == overflow.IsShown() and (text, available) == getattr(overflow, "summary_key", None):
            if wrap and summary.GetLabelText():
                summary.SetLabelText("")
                summary.SetName(text)
            return
        overflow.summary_key = (text, available)
        summary.SetLabelText("" if wrap else text)
        summary.SetName(text)
        if wrap:
            dc = wx.ClientDC(overflow)
            dc.SetFont(overflow.GetFont())
            width = max(self.FromDIP(180), self.device_scroller.ClientSize.width - self.FromDIP(66))
            value = wordwrap(text, width, dc)
            overflow.SetLabelText(value)
            overflow.SetMinSize((1, self.FromDIP(18) * len(value.splitlines())))
        overflow.Show(wrap)
        self.device_scroller.Layout()

    def add_step_help(self, panel, row, key, title):
        dip = self.FromDIP
        button = DeskHelpButton(panel, title + "说明")
        button.Bind(wx.EVT_BUTTON, lambda event: self.toggle_step_help(key))
        self.step_help[key] = button
        row.Add(button, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, dip(10))

    def device_connection_row(self, panel, body, key, icon, *, separator=True):
        dip = self.FromDIP
        row = wx.BoxSizer(wx.HORIZONTAL)
        step = device_flow.step(self.device_flow_view, key)
        badge = self.step_badges[key] = DeviceStepBadge(panel, step)
        row.Add(badge, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, dip(10))
        row.Add(wx.StaticBitmap(panel, bitmap=icon), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, dip(8))
        title = DeskLabel(panel, label=step["title"])
        title.SetFont(desk_font(13))
        title.SetForegroundColour("#282828")
        row.Add(title, 0, wx.ALIGN_CENTER_VERTICAL)
        self.add_step_help(panel, row, key, step["title"])
        if key == "pair":
            summary = DeskLabel(panel, label="", style=wx.ST_ELLIPSIZE_MIDDLE | wx.ST_NO_AUTORESIZE)
            summary.SetMinSize(dip((1, 20)))
            summary.SetFont(desk_font(12))
            summary.SetForegroundColour("#737378")
            self.paired_device_label = summary
            summary.Bind(wx.EVT_LEFT_UP, self.copy_paired_identity)
            bind_hand_cursor(summary)
            row.Add(summary, 1, wx.ALIGN_CENTER_VERTICAL | wx.LEFT | wx.RIGHT, dip(10))
        else:
            row.AddStretchSpacer()
        if separator:
            body.Add(divider(panel), 0, wx.EXPAND | wx.TOP, dip(12))
        row.SetMinSize(dip((-1, CONTROL_HEIGHT)))
        body.Add(row, 0, wx.EXPAND | wx.TOP, dip(12))
        if key == "pair":
            overflow = DeskLabel(panel, label="", style=wx.ST_NO_AUTORESIZE)
            overflow.SetFont(desk_font(12))
            overflow.SetForegroundColour("#737378")
            overflow.Hide()
            body.Add(overflow, 0, wx.EXPAND | wx.LEFT, dip(32))
            overflow.Bind(wx.EVT_LEFT_UP, self.copy_paired_identity)
            bind_hand_cursor(overflow)
            def resize_summary(event):
                event.Skip()
                wx.CallAfter(self.fit_connection_summary, summary, overflow)
            summary.Bind(wx.EVT_SIZE, resize_summary)
            summary.overflow = overflow
        return row

    def direct_row_setup(self, panel, body, icon):
        dip = self.FromDIP
        self.connection_loading = set()
        self.connection_loading_frame = 0
        self.connection_deferred_button = None
        self.connection_loading_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self.animate_connection_loading, self.connection_loading_timer)
        self.direct_session = direct_session.Session()
        self.direct_pool = ThreadPoolExecutor(max_workers=1)
        self.direct_busy = False
        self.direct_status_pending = False
        self.direct_pair_token = None
        self.pair_refresh_attempts = 0
        self.direct_state = {}
        line = self.device_connection_row(panel, body, "pair", icon)
        self.direct_pair_label = DeviceStatusLabel(panel, label="检测中")
        line.Add(self.direct_pair_label, 0, wx.ALIGN_CENTER_VERTICAL)
        self.direct_pair = DeskButton(panel, "配对", kind="compact")
        self.direct_forget = DeskButton(panel, "解除配对", kind="compact")
        for button, callback in [(self.direct_pair, self.pair_direct), (self.direct_forget, self.forget_direct)]:
            line.Add(button, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, dip(10))
            button.Bind(wx.EVT_BUTTON, callback)
            button.Disable()
        self.direct_forget.Hide()
        self.cancel_pair = DeskButton(panel, "取消请求", kind="compact")
        self.resend_pair = DeskButton(panel, "重新发送", kind="compact")
        for button in (self.cancel_pair, self.resend_pair):
            line.Add(button, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, dip(ACTION_GAP))
            button.Bind(wx.EVT_BUTTON, self.cancel_pair_request)
            button.Hide()
        self.direct_pair_hint = self.device_hint(
            panel, body, device_flow.hint(device_flow.describe({}), "pair"))
        self.direct_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self.refresh_shared_status, self.direct_timer)
        self.direct_timer.Start(3000)
        wx.CallAfter(self.direct_request, "status")

    def set_connection_loading(self, button, active):
        if active:
            self.connection_loading.add(button)
            button.Disable()
            self.animate_connection_loading(None)
            if not self.connection_loading_timer.IsRunning():
                self.connection_loading_timer.Start(80)
        else:
            self.connection_loading.discard(button)
            button.loading_icon = None
            button.Refresh()
            if not self.connection_loading:
                self.connection_loading_timer.Stop()

    def animate_connection_loading(self, event):
        self.connection_loading_frame = (self.connection_loading_frame + 1) % 12
        for button in tuple(self.connection_loading):
            button.loading_icon = icon_bitmap(button.FromDIP(ACTION_ICON_SIZE), CHECK_PATH,
                                              angle=self.connection_loading_frame * 30, stroke="#A5A5A8")
            button.Refresh()

    def refresh_shared_status(self, event):
        self.direct_request("status")

    def cancel_pair_request(self, event):
        state = self.direct_state
        token = state.get("headsetToken")
        if self.direct_busy or not state.get("awaitingConfirmation") or not state.get("pairingGeneration"):
            return
        self.pending_resend = token if event.GetEventObject() is self.resend_pair else None
        self.setup_pair_token = None
        self.direct_request("pair-cancel", pairingGeneration=state["pairingGeneration"])

    def direct_request(self, op, *, expected_pairing=None, **args):
        if self.closing or self.direct_busy:
            return
        if op == "status":
            if self.direct_status_pending:
                return
            self.direct_status_pending = True
            state = self.auto_status
            args["usbToken"] = (state.get("autoToken") or state.get("token") or "") if state.get("usb") else ""
            args["verifyPairing"] = self.current_pairing_needs_repair() or bool(self.setup_pair_token)
            args["wifiVerificationPending"] = bool(state.get("wifiVerificationPending"))
            args["wirelessToken"] = (state.get("token") or "") if state.get("online") else ""
        else:
            if ((self.device_flow_operation and self.device_flow_operation != "pair") or
                    (self.quiet_status_action is not None and self.pending and self.pending_quiet_status is True)):
                self.toast("请等待当前操作完成。", info=True)
                return
            self.direct_busy = True
            self.device_flow_operation = op
            if op == "pair":
                self.direct_pair_token = args.get("token")
            self.render_device_flow()
            self.direct_action_button = (self.direct_pair if op == "pair" else self.cancel_pair if op == "pair-cancel"
                                         else self.direct_forget)
            self.set_connection_loading(self.direct_action_button, True)

        def perform():
            if expected_pairing is not None:
                peer = self.direct_session.pending or self.direct_session.peer
                if not peer or (peer.get("headsetToken") or "", peer.get("host") or "") != expected_pairing:
                    return {"ok": False, "error": "头显配对已变化，请重新确认后再解除。"}
            result = self.direct_session.request(dict(op=op, **args))
            if op == "status" and not result.get("ok"):
                return self.direct_session.request(dict(op=op, **args))
            return result

        future = self.direct_pool.submit(perform)
        def complete(future):
            try:
                result = future.result()
            except Exception:
                result = {"ok": False, "error": "头显助手操作失败，请重试。"}
            wx.CallAfter(self.direct_done, op, result)
        future.add_done_callback(complete)

    def direct_done(self, op, result):
        if op == "status":
            self.direct_status_pending = False
            if self.direct_busy:
                return
            if self.device_flow_operation in ("pair", "pair-cancel", "unpair", "unpair-local"):
                self.device_flow_operation = ""
        else:
            self.direct_busy = False
            if not (op == "pair" and result.get("ok")):
                self.device_flow_operation = ""
            if op != "pair" or not result.get("ok"):
                self.set_connection_loading(self.direct_pair if op == "pair" else self.direct_action_button, False)
        if self.closing:
            return
        if (not result.get("ok") and op == "pair"
                and result.get("errorCode") == "PAIR_OTHER_COMPUTER_BOUND"):
            token = self.direct_pair_token
            self.direct_pair_token = None
            status = self.auto_status
            if (token and status.get("autoToken") == token and status.get("autoAvailable")):
                self.direct_timer.Stop()
                try:
                    with wx.MessageDialog(
                        self,
                        "这台头显已绑定另一台电脑。\n\n继续会解除上一台电脑的配对，再与这台电脑配对。"
                        "上一台电脑将失去访问权限，头显文件会保留。",
                        "解除上一台电脑并配对？",
                        wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING,
                    ) as dialog:
                        dialog.SetYesNoLabels("解除并配对", "取消")
                        confirmed = dialog.ShowModal() == wx.ID_YES
                finally:
                    self.direct_timer.Start(3000)
                if confirmed:
                    self.direct_request("pair", token=token, replaceExisting=True)
                else:
                    self.setup_pair_token = None
                    self.pair_refresh_attempts = 0
                    self.render_device_flow()
                return
        if op == "status":
            old = self.direct_state
            self.cast_direct_checked_at = monotonic() if result["ok"] else None
            if result["ok"]:
                self.direct_state = result["data"]
                if self.direct_state.get("online"):
                    self.verified_assistant_at = strftime("%Y年%m月%d日 %H:%M:%S")
                elif old.get("headsetToken") != self.direct_state.get("headsetToken"):
                    self.verified_assistant_at = ""
            elif old.get("online") or old.get("usbPairingVerified"):
                self.direct_state = dict(old, online=False, wirelessReady=False, usbPairingVerified=False)
            self.set_connection_loading(self.direct_pair, bool(self.direct_state.get("awaitingConfirmation")))
            if (result["ok"] and old.get("awaitingConfirmation") and not self.direct_state.get("awaitingConfirmation")
                    and not (self.direct_state.get("online") or self.direct_state.get("usbPairingVerified"))
                    and not self.setup_pair_token and self.direct_state.get("pairingHint")):
                self.toast(self.direct_state["pairingHint"], True)
            if any(old.get(k) != self.direct_state.get(k) for k in ("online", "awakeRevision", "headsetToken")):
                if self.test_awake_future:
                    self.awake_refresh_pending = True
                else:
                    self.request_test_awake()
            paired_headset = self.direct_state.get("headsetToken")
            if paired_headset and self.direct_state.get("paired") and (self.direct_state.get("online") or self.direct_state.get("usbPairingVerified")):
                key = "repairedHeadset/" + paired_headset
                if self.prefs.ReadBool(key, False):
                    self.prefs.DeleteEntry(key)
                    self.prefs.Flush()
        if not result["ok"]:
            if op == "pair":
                self.setup_pair_token = None
                self.direct_pair_token = None
                self.pair_refresh_attempts = 0
            if op == "pair-cancel":
                self.pending_resend = None
            if op != "status":
                self.toast(result.get("error", "头显助手操作失败，请重试。"), True)
        elif op != "status":
            if op == "pair":
                self.direct_pair_token = None
                self.pair_refresh_attempts = 2
            if op in ("unpair", "unpair-local"):
                self.direct_state = {}
                self.verified_assistant_at = ""
                self.pair_refresh_attempts = 0
                self.setup_pair_token = None
                self.reconnect_requested = None
                self.auto_status = dict(self.auto_status, online=False, autoEnabled=False, autoPaused=False,
                                        wirelessPrepared=False, pairingVerified=False, enrolled=False,
                                        endpoint="", wifiPairingRevoked=True)
                self.expanded_steps.clear()
                self.refresh_after_unpair()
            elif op == "pair-cancel":
                self.direct_state = {}
                self.pair_refresh_attempts = 0
                token, self.pending_resend = self.pending_resend, None
                if token and self.auto_status.get("usb") and self.auto_status.get("autoToken") == token:
                    self.setup_pair_token = token
                    self.direct_request("pair", token=token)
                    return
            self.toast(result["data"])
        self.render_device_flow()
        pairing_confirmed = bool(self.direct_state.get("paired")
                                 and self.direct_state.get("headsetToken") == self.setup_pair_token)
        if pairing_confirmed:
            self.pair_refresh_attempts = 0
        elif op == "status":
            attempts = getattr(self, "pair_refresh_attempts", 0)
            if isinstance(attempts, int) and attempts > 0:
                self.pair_refresh_attempts = attempts - 1
            if isinstance(attempts, int) and attempts > 1:
                self.direct_request("status")
                return
        if op in ("pair", "pair-cancel", "unpair", "unpair-local"):
            self.direct_request("status")
        elif result["ok"]:
            self.finish_setup_pair()
            self.maybe_offer_first_setup()

    def is_paired(self):
        return bool(self.compute_device_flow()["pair"]["verified"])

    def is_wireless_prepared(self):
        return bool(self.compute_device_flow()["pair"]["prepared"])

    def compute_device_flow(self, operation=None):
        current = (getattr(self, "device_flow_operation", "")
                   if operation is None else operation)
        return device_flow.describe(
            getattr(self, "auto_status", {}),
            direct=getattr(self, "direct_state", {}),
            needs_repair=self.current_pairing_needs_repair(),
            operation=current,
        )

    def choose_usb_headset(self, event):
        choices = device_flow.usb_choices(self.auto_status)
        if len(choices) < 2:
            self.toast("可选头显已变化，请刷新后重试。", True)
            return
        menu = wx.Menu()
        try:
            tokens = {}
            for token, identity in choices.items():
                label = "  ·  ".join(identity.values()).replace("&", "&&")
                item = menu.Append(wx.ID_ANY, label)
                tokens[item.GetId()] = token
            selected = tokens.get(self.usb_picker.GetPopupMenuSelectionFromUser(
                menu, (0, self.usb_picker.GetSize().height)))
        finally:
            menu.Destroy()
        if selected:
            self.start("select-usb", auto_token=selected)

    def render_device_flow(self):
        if not hasattr(self, "direct_pair_label"):
            return
        view = self.compute_device_flow()
        self.device_flow_view = view
        target = view["target"] or self.direct_state.get("headsetToken")
        if target and target != self.connection_target:
            self.expanded_steps.clear()
            if self.direct_state.get("headsetToken") != target:
                self.verified_assistant_at = ""
            self.connection_target = target
        steps = {item["id"]: item for item in view["steps"]}
        for key, badge in self.step_badges.items():
            badge.set_active(steps[key]["active"])
        state = self.auto_status

        identity = state.get("deviceIdentity")
        token = state.get("autoToken") or state.get("token")
        if state.get("wifiPairingRevoked") or self.direct_state.get("paired") is False:
            self.saved_identity_token = self.saved_identity = None
        elif token and identity:
            self.saved_identity_token, self.saved_identity = token, dict(identity)
        offline = bool(not identity and self.saved_identity and self.direct_state.get("paired")
                       and self.direct_state.get("headsetToken") == self.saved_identity_token
                       and (not token or token == self.saved_identity_token))
        self.identity_last_read.Show(offline)
        values = device_flow.identity_values(self.saved_identity if offline else identity)
        for key, label in device_flow.IDENTITY_FIELDS:
            field = self.identity_values[key]
            field.SetLabelText(values[key])
            field.SetName(f"{label} {values[key]}")
            field.SetToolTip(values[key])
        self.usb_retry.Show(steps["usb"]["label"] in ("无法唯一确认设备", "头显离线", "身份冲突", "不支持", "无法核验"))
        self.usb_retry.Enable(not view["busy"] and not self.pending)
        self.usb_picker.Show(len(device_flow.usb_choices(state)) > 1)
        self.usb_picker.Enable(not view["busy"] and not view["pair"]["awaiting"]
                               and not self.direct_busy and not self.quiet_status_action)

        def show_hint(control, step):
            key = step["id"]
            expanded = key in self.expanded_steps
            button = self.step_help[key]
            button.SetName(step["title"] + "说明，" + ("已展开" if expanded else "已收起"))
            button.SetToolTip("收起说明" if expanded else "展开说明")
            if key in self.help_motion:
                return
            text = step["hint"] if expanded else step["brief"]
            if expanded:
                verified = self.last_verified
                if verified:
                    text += f"\n核验：{verified}"
            control.SetLabel(text)
            control.SetToolTip(text)
            control.Show(bool(text))

        usb = steps["usb"]
        self.usb_status.SetLabel(usb["label"])
        self.usb_status.SetToolTip(usb["detail"] or usb["label"])
        self.usb_debug_status.SetLabel(usb.get("usbDebuggingStatus", ""))
        self.usb_debug_status.SetToolTip(usb["usbDebuggingStatus"])
        self.usb_badge.SetLabel({"USB 调试尚未授权": "待授权", "待选择头显": "待选择",
                                 "无法唯一确认设备": "身份待核验"}.get(usb["label"], usb["label"]))
        self.usb_badge.SetToolTip(usb["label"])
        show_hint(self.usb_hint, usb)
        pair = steps["pair"]
        pair_hint = pair["label"]
        paired_label = (self.direct_state.get("pairedDeviceLabel") or "") if view["pair"]["hasPairing"] else ""
        self.paired_device_label.SetLabelText(paired_label)
        self.paired_device_label.SetToolTip(paired_label)
        self.paired_device_label.SetName(paired_label)
        self.direct_pair_label.SetLabel(pair["label"])
        self.direct_pair_label.SetToolTip(pair["detail"] or pair["label"])
        self.pair_badge.SetLabel({"已配对，待准备": "待准备", "配对已失效": "已失效"}.get(pair["label"], pair["label"]))
        self.pair_badge.SetToolTip(pair_hint)
        assistant_label = view["pair"]["assistant"]
        self.direct_badge.SetLabel(assistant_label)
        self.direct_badge.SetToolTip(assistant_label)
        self.assistant_status.SetLabel(assistant_label)
        self.assistant_status.SetToolTip(assistant_label)
        self.refresh_assistant_details(view)
        self.refresh_assistant_button(view)
        button = pair["button"] or "配对"
        self.direct_pair.SetLabel(button)
        self.direct_pair.SetToolTip(pair["detail"] or pair["desktop"])
        self.direct_pair.Show(pair["action"] != "unpair")
        self.direct_pair.Enable(bool(pair["enabled"]) and pair["action"] != "unpair")
        self.direct_forget.Show(bool(view["pair"]["hasPairing"]))
        self.direct_forget.Enable(bool(view["advanced"]["unpair"]))
        pending_pair = view["pair"]["awaiting"]
        self.cancel_pair.Show(pending_pair)
        self.resend_pair.Show(pending_pair)
        self.cancel_pair.Enable(bool(pending_pair and not self.direct_busy and self.direct_state.get("pairingGeneration")))
        self.resend_pair.Enable(bool(self.cancel_pair.IsEnabled() and state.get("usb") and state.get("autoAvailable")))
        show_hint(self.direct_pair_hint, pair)

        wireless = steps["wireless"]
        self.headset_wifi_status.SetLabel(wireless["label"])
        self.headset_wifi_status.SetToolTip(wireless["label"])
        show_hint(self.headset_wifi_guidance, wireless)
        self.wireless_retry.Show(wireless["label"] in ("正在开启", "状态未知"))
        self.wireless_retry.Enable(not view["busy"] and not self.pending)
        summary = device_flow.headset_wireless_hint(state, self.direct_state)
        self.off.Enable(bool(view["advanced"]["off"]))
        self.off.SetToolTip(summary)

        connect = steps["connect"]
        self.wifi_status.SetLabel("取消中" if self.cancel_connect is True else connect["label"])
        self.wifi_status.SetToolTip(connect["label"])
        self.wifi_badge.SetLabel("已暂停" if not view["wifi"]["connected"] and state.get("autoPaused")
                                 and state.get("autoEnabled") and not connect["loading"] else
                                 "等待重连" if view["auto"]["retry"] and not connect["loading"] else
                                 "未连接" if connect["label"] == "可连接" else connect["label"])
        self.wifi_badge.SetToolTip(connect["label"])
        show_hint(self.wifi_connect_hint, connect)
        wifi_connected = bool(view["wifi"]["connected"])
        wifi_show_disconnect = bool(view["wifi"].get("showDisconnect", wifi_connected))
        primary_label = connect["button"] or ("断开连接" if wifi_connected else "连接")
        if self.primary.GetLabel() != primary_label:
            glyph = GLYPHS["wifi.slash" if wifi_show_disconnect else "link"]
            colour = "#282828" if wifi_show_disconnect else "#2549F8"
            self.primary.icon = icon_bitmap(self.FromDIP(ACTION_ICON_SIZE), glyph, stroke=colour)
            self.primary.disabled_icon = icon_bitmap(
                self.FromDIP(ACTION_ICON_SIZE), glyph, stroke="#A5A5A8")
            self.primary.SetBackgroundColour("#F4F4F5" if wifi_show_disconnect else "#E4ECFF")
            self.primary.SetForegroundColour(colour)
        self.primary.SetLabel(primary_label)
        self.primary.SetName(("断开" if wifi_show_disconnect else "连接") + "头显 Wi-Fi")
        self.primary.SetToolTip(connect["desktop"])
        self.primary.Enable(bool(connect["enabled"]))
        self.cancel_wifi.Show(self.device_flow_operation == "connect")
        self.cancel_wifi.Enable(bool(self.can_cancel_connect and not self.cancel_connect))
        self.retry_now.Show(view["auto"]["retry"])
        self.retry_now.Enable(view["auto"]["canRetry"])
        self.retry_now.SetToolTip("重新发现并连接当前头显" if view["auto"]["canRetry"] else "等待头显开启无线调试。")

        auto = steps["auto"]
        self.auto_label.SetLabel(auto["label"])
        self.auto_label.SetToolTip(auto["label"])
        show_hint(self.auto_hint, auto)
        auto_enabled = bool(view["auto"]["enabled"])
        auto_show_stop = bool(view["auto"].get("showStop", auto_enabled))
        self.auto_button.SetLabel("开启自动重连")
        self.auto_button.SetName("开启自动重连")
        self.auto_button.SetToolTip(auto["desktop"])
        self.auto_button.Enable(bool(auto["enabled"]) and not auto_show_stop)
        self.auto_button.Show(not auto_show_stop)
        self.auto_stop.SetLabel("关闭自动重连")
        self.auto_stop.SetName("关闭自动重连")
        self.auto_stop.SetToolTip(auto["label"])
        self.auto_stop.Enable(bool(auto["enabled"]) and auto_show_stop)
        self.auto_stop.Show(auto_show_stop)

        endpoint = state.get("endpoint")
        self.wifi_address.SetLabel(endpoint or "未获取")
        self.wifi_address.SetToolTip(endpoint or "未获取")
        source = ("无线已核验" if wifi_connected else
                  "实时读取" if state.get("live") else
                  "上次记录" if endpoint else "等待头显")
        if state.get("live"):
            source += strftime("  %H:%M")
        elif state.get("updated"):
            source += strftime("  %m月%d日 %H:%M", localtime(state["updated"]))
        self.address_source.SetLabel(source)
        self.address_source.GetParent().Layout()
        self.copy.Enable(bool(endpoint))
        self.direct_forget.SetToolTip("同时断开本机 Wi-Fi 并关闭本机自动重连。")
        for control in (self.primary, self.direct_pair, self.auto_button,
                        self.auto_stop, self.off, self.direct_forget, self.cancel_pair):
            if control in getattr(self, "connection_loading", ()):
                control.Disable()
        self.device_scroller.Layout()
        self.fit_connection_summary(self.paired_device_label, self.paired_device_label.overflow)

    def update_headset_wireless_hint(self):
        self.render_device_flow()

    def current_pairing_needs_repair(self):
        status = self.auto_status
        token = status.get("autoToken") if status.get("usb") else status.get("token")
        return bool(token and self.prefs.ReadBool("repairedHeadset/" + token, False))

    def update_direct_pair_label(self):
        self.render_device_flow()

    def maybe_offer_first_setup(self):
        # The five-step device page owns the explicit auto-reconnect action.
        return

    def finish_setup_pair(self):
        token = self.setup_pair_token
        if not token or self.direct_busy or self.direct_state.get("awaitingConfirmation"):
            return
        if self.pending:
            if self.pending_quiet_status:
                self.quiet_status_action = self.finish_setup_pair
            return
        self.setup_pair_token = None
        status = self.auto_status
        state = self.direct_state
        view = self.compute_device_flow(operation="")
        if (not status.get("autoAvailable") or status.get("autoToken") != token
                or not device_flow.can_run(view, "prepare", token)):
            self.toast(state.get("pairingHint") or "未能确认头显配对，请重新连接 USB 后再试。", True)
            return
        self.start("prepare", auto_token=token)

    def companion_setup_copy(self, action):
        state = self.auto_status.get("companionState")
        if state == "ready":
            return action, ""
        if state == "update":
            return "升级并" + action, "将通过 USB 升级 VR LinkDesk 头显助手。\n\n"
        if state == "missing":
            return "安装并" + action, "将通过 USB 安装 VR LinkDesk 头显助手。\n\n"
        return "检查并继续", "将先检查 VR LinkDesk 头显助手的状态。\n\n"

    def pair_direct(self, event):
        if self.direct_busy or self.closing:
            return
        view = self.compute_device_flow(operation="")
        pair_step = device_flow.step(view, "pair")
        action_name = pair_step["action"]
        token = view["target"]
        if (not token or not self.auto_status.get("autoAvailable")
                or action_name not in ("pair", "prepare")
                or not device_flow.can_run(view, action_name, token)):
            self.toast(pair_step["desktop"] if pair_step else "请先连接 USB 后再继续。", True)
            return
        if action_name == "prepare":
            action = "准备无线调试"
            message = "将准备头显助手权限与当前 Wi-Fi 的无线调试授权。\n\n请保持 USB 连接，并确认电脑与头显已接入同一可信 Wi-Fi。"
            title = "准备头显无线调试？"
        else:
            action, setup_note = self.companion_setup_copy(
                "重新配对" if view["pair"]["repair"] else "配对")
            message = setup_note + "如头显要求确认，请核对电脑地址后确认。"
            title = "电脑与头显配对？"
        self.direct_timer.Stop()
        try:
            with wx.MessageDialog(self, message, title,
                                  wx.YES_NO | wx.NO_DEFAULT | wx.ICON_INFORMATION) as dlg:
                dlg.SetYesNoLabels(action, "取消")
                if dlg.ShowModal() == wx.ID_YES:
                    current = self.compute_device_flow(operation="")
                    if (self.auto_status.get("autoToken") != token
                            or not self.auto_status.get("autoAvailable")
                            or not device_flow.can_run(current, action_name, token)):
                        self.toast("USB 头显连接已变化，请重新连接后再配对。", True)
                    else:
                        self.setup_pair_token = token
                        if action_name == "prepare":
                            self.finish_setup_pair()
                        else:
                            self.direct_request("pair", token=token)
                else:
                    events.Task("连接与配对", "配对电脑").finish("cancelled", "USER_CANCELLED", "已取消配对电脑。")
        finally:
            self.direct_timer.Start(3000)

    def forget_direct(self, event):
        if self.direct_busy or self.closing:
            return
        view = self.compute_device_flow(operation="")
        if not view["advanced"]["unpair"]:
            return
        state = self.direct_state
        pairing = (state.get("headsetToken") or "", state.get("host") or "")
        self.direct_timer.Stop()
        try:
            local = bool(state.get("pairingGeneration") and not (state.get("online") or self.auto_status.get("usb")
                                                                 or self.auto_status.get("online")))
            description = ("头显离线，仅移除本机记录。头显可能仍保留配对，请在头显中解除。" if local else
                           "同时断开本机 Wi-Fi 并关闭本机自动重连。确定解除？")
            label = "仅移除本机记录" if local else "解除配对"
            with wx.MessageDialog(self, description, label + "？", wx.YES_NO | wx.NO_DEFAULT) as dlg:
                dlg.SetYesNoLabels(label, "取消")
                if dlg.ShowModal() == wx.ID_YES:
                    current = self.compute_device_flow(operation="")
                    if (not current["advanced"]["unpair"] or current["fingerprint"] != view["fingerprint"]
                            or current["target"] != view["target"]):
                        self.toast("头显配对状态已变化，请刷新后再操作。", True)
                    else:
                        generation = state.get("pairingGeneration")
                        self.direct_request("unpair-local" if local else "unpair", expected_pairing=pairing,
                                            **({"pairingGeneration": generation} if generation else {}))
                else:
                    events.Task("连接与配对", "解除电脑配对").finish("cancelled", "USER_CANCELLED", "已取消解除电脑配对。")
        finally:
            self.direct_timer.Start(3000)

    def start_auto_reconnect(self, event=None):
        if self.closing or self.direct_busy:
            return
        if self.pending and self.pending_quiet_status:
            if self.quiet_status_action is not None:
                self.toast("已有操作等待执行。", info=True)
                return
            button = self.auto_button
            self.connection_deferred_button = button
            self.set_connection_loading(button, True)
            self.toast("正在刷新设备状态，随后开启自动重连。", info=True)
            previous = self.compute_device_flow()

            def after_status():
                self.connection_deferred_button = None
                current = self.compute_device_flow(operation="")
                current_step = device_flow.step(current, "auto")
                token = current["target"]
                if (previous["target"] == token and previous["fingerprint"] == current["fingerprint"]
                        and device_flow.can_run(current, "auto-on", token)):
                    self.start("auto-on", auto_token=token)
                else:
                    self.set_connection_loading(button, False)
                    self.render_device_flow()
                    self.toast(
                        current_step["desktop"] if current_step
                        else "当前无法开启自动重连。", True)

            self.quiet_status_action = after_status
            return
        view = self.compute_device_flow(operation="")
        auto_step = device_flow.step(view, "auto")
        token = view["target"]
        if not device_flow.can_run(view, "auto-on", token):
            self.toast(auto_step["desktop"] if auto_step else "当前无法开启自动重连。", True)
            return
        self.start("auto-on", auto_token=token)

    def configure_reconnect(self, first=False, expected_token=None):
        if self.closing or self.cleanup.busy or self.file_drag or self.file_picker_open or self.reconnect_prompt_open:
            return
        status = self.auto_status
        token = status.get("autoToken")
        if expected_token is not None and (token != expected_token or not status.get("autoAvailable")):
            self.toast("USB 头显连接已变化，请重新连接后再设置自动重连。", True)
            return
        if not status.get("autoAvailable") or not token:
            self.toast("请先用 USB 连接头显，在头显内允许调试并连接 Wi-Fi。", info=True)
            return
        if self.pending:
            if self.pending_quiet_status and not first:
                self.reconnect_requested = token
            return
        self.poll.Stop()
        restore = self.current_pairing_needs_repair()
        first = first or ((status.get("autoOffer") or restore) and token not in self.auto_prompted)
        pair = (restore or status.get("companionState") == "update"
                or not (self.direct_state.get("paired") or self.direct_state.get("awaitingConfirmation")))
        if first:
            self.auto_prompted.add(token)
        action, setup_note = self.companion_setup_copy(
            "重新配对并开启自动重连" if restore else "配对并开启自动重连" if pair else "开启自动重连")
        wireless = (
            "将通过 USB 授予头显助手修改系统设置的权限，并自动授权当前 Wi-Fi 的接入点，用于开启和保持无线调试。无需在头显设置中操作。"
        ) if status.get("communityAvailable") else (
            "此设备不支持自动配置系统无线调试，请继续使用 USB 连接。"
        )
        repair_note = "头显助手已补装，原有头显端配对需要重新建立。\n\n" if restore else ""
        pairing = "请先在头显上核对电脑地址并确认配对。\n\n" if pair else ""
        description = repair_note + setup_note + pairing + wireless + "\n\n" + "仅在可信网络使用。请保持电脑端运行，重启头显后请手动打开头显助手。"
        title = "重新配对并开启无线调试自动重连？" if restore else "配对并开启无线调试自动重连？" if pair else "设置无线调试自动重连？"
        self.reconnect_prompt_open = True
        try:
            with wx.MessageDialog(self, description, title,
                                  wx.YES_NO | wx.NO_DEFAULT | wx.ICON_INFORMATION) as dlg:
                dlg.SetYesNoLabels(action, "稍后")
                answer = dlg.ShowModal()
        finally:
            self.reconnect_prompt_open = False
        if answer == wx.ID_YES:
            if self.direct_state.get("awaitingConfirmation"):
                self.setup_pair_token = token
            elif pair:
                self.setup_pair_token = token
                self.direct_request("pair", token=token)
            else:
                self.start("auto-on", auto_token=token)
        elif first:
            self.start("auto-later", quiet=True, auto_token=token)
        else:
            self.schedule_refresh()

    def retry_auto_connection(self, event):
        view = self.compute_device_flow()
        if not view["auto"]["canRetry"]:
            return
        if device_flow.can_run(view, "connect"):
            self.change_wifi_connection(event)
        else:
            self.direct_request("status")
            self.start()

    def cancel_wifi_connection(self, event):
        if self.device_flow_operation == "connect" and not self.cancel_connect:
            if not self.can_cancel_connect:
                self.cancel_wifi.Disable()
                self.toast("连接核验已结束，正在刷新状态。", info=True)
                return
            self.cancel_connect = True
            self.cancel_wifi.Disable()
            self.wifi_status.SetLabel("取消中")

    def change_wifi_connection(self, event):
        if self.direct_busy or self.device_flow_operation or self.quiet_status_action:
            return
        view = self.compute_device_flow(operation="")
        connect_step = device_flow.step(view, "connect")
        action = connect_step["action"]
        token = view["target"]
        if (action not in ("connect", "disconnect")
                or not device_flow.can_run(view, action, token)):
            if connect_step:
                self.toast(connect_step["desktop"], info=True)
            return
        if action == "disconnect":
            with wx.MessageDialog(self, "断开本机 Wi-Fi，自动重连将暂停。", "断开连接？",
                                  wx.YES_NO | wx.NO_DEFAULT) as dialog:
                dialog.SetYesNoLabels("断开连接", "取消")
                if dialog.ShowModal() != wx.ID_YES:
                    events.Task("连接与配对", "断开 Wi-Fi").finish("cancelled", "USER_CANCELLED", "已取消断开 Wi-Fi。")
                    return
            current = self.compute_device_flow()
            if current["target"] != token or current["fingerprint"] != view["fingerprint"]:
                self.toast("目标或状态已变化，请重新确认。", True)
                return
        if self.pending and self.pending_quiet_status:
            if self.quiet_status_action is not None:
                self.toast("已有操作等待执行。", info=True)
                return
            fingerprint = view["fingerprint"]
            button = self.primary
            self.connection_deferred_button = button
            self.set_connection_loading(button, True)
            self.toast("正在刷新设备状态，随后继续连接。", info=True)

            def change_after_status():
                self.connection_deferred_button = None
                current = self.compute_device_flow(operation="")
                if (current["fingerprint"] == fingerprint
                        and current["target"] == token
                        and device_flow.can_run(current, action, token)):
                    self.start(action)
                else:
                    self.set_connection_loading(button, False)
                    self.render_device_flow()
                    self.toast("设备状态已变化，请重新确认后再连接。", info=True)

            self.quiet_status_action = change_after_status
        else:
            self.start(action)

    def confirm(self, event):
        view = self.compute_device_flow(operation="")
        if not view["advanced"]["off"]:
            self.toast("当前无法关闭头显无线调试，请刷新后重试。", True)
            return
        self.poll.Stop()
        with wx.MessageDialog(self, "将断开无线调试连接，并暂停自动开启和本机重连。",
                              "关闭头显无线调试？", wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING) as dlg:
            dlg.SetYesNoLabels("关闭头显无线调试", "取消")
            if dlg.ShowModal() == wx.ID_YES:
                current = self.compute_device_flow()
                if (current["advanced"]["off"] and current["target"] == view["target"]
                        and current["fingerprint"] == view["fingerprint"]):
                    self.start("off")
                else:
                    self.toast("头显连接状态已变化，请刷新后再操作。", True)
            else:
                events.Task("连接与配对", "关闭头显无线调试").finish("cancelled", "USER_CANCELLED", "已取消关闭头显无线调试。")
                self.schedule_refresh()

    def refresh_after_unpair(self):
        if not self or self.closing:
            return
        if self.pending:
            wx.CallLater(350, self.refresh_after_unpair)
        else:
            self.start(quiet=True)

    def start(self, mode="status", quiet=False, auto_token=None):
        if mode == "select-usb":
            if auto_token not in device_flow.usb_choices(self.auto_status):
                self.toast("目标头显已断开，请刷新后重新选择。", True)
                return
            if self.pending and self.pending_quiet_status and self.quiet_status_action is None:
                self.quiet_status_action = lambda: self.start("select-usb", auto_token=auto_token)
                self.usb_picker.Disable()
                return
            if self.pending or self.direct_busy or self.direct_state.get("awaitingConfirmation"):
                self.toast("请等待当前操作完成后再选择头显。", info=True)
                return
        if mode in ("on", "enable"):
            self.toast("无线调试只能在头显端开启，请在头显助手点击「开启无线调试」。", True)
            return
        if mode in device_flow.ACTIONABLE:
            view = self.compute_device_flow(operation="")
            token = auto_token if auto_token is not None else view["target"]
            if not device_flow.can_run(view, mode, token):
                step = next((item for item in view["steps"] if item["action"] == mode), None)
                self.toast(step["desktop"] if step else "当前步骤条件尚未满足，请刷新后重试。", True)
                return
        elif mode == "off":
            view = self.compute_device_flow(operation="")
            if not view["advanced"]["off"]:
                self.toast("当前无法关闭头显无线调试，请刷新后重试。", True)
                return
        connection_button = {"connect": self.primary, "disconnect": self.primary,
                             "off": self.off, "auto-on": self.auto_button, "auto-later": self.auto_button,
                             "auto-off": self.auto_stop, "prepare": self.direct_pair}.get(mode)
        if self.pending and self.pending_quiet_status and not quiet and mode in ("off", "auto-off"):
            if self.quiet_status_action is not None:
                self.toast("已有操作等待执行。", info=True)
                return
            keys = ("token", "autoToken", "endpoint")
            target = tuple(self.auto_status.get(key) for key in keys)

            def after_status():
                self.connection_deferred_button = None
                current = self.auto_status
                allowed = current.get("autoEnabled") if mode == "auto-off" else current.get("usb") or current.get("online")
                if allowed and target == tuple(current.get(key) for key in keys):
                    self.start(mode)
                else:
                    if connection_button:
                        self.set_connection_loading(connection_button, False)
                    self.render_device_flow()
                    self.toast("设备状态已变化，请重新确认后再操作。", info=True)

            self.quiet_status_action = after_status
            if connection_button:
                self.connection_deferred_button = connection_button
                self.set_connection_loading(connection_button, True)
            return
        if (self.pending or self.closing or self.file_drag or self.file_picker_open or self.cleanup.busy
                or self.reconnect_prompt_open):
            return
        assistant_job = mode in ("check-companion", "update-companion", "repair-companion")
        if assistant_job:
            self.assistant_action = mode
            self.assistant_started = monotonic()
            self.assistant_timer.Start(29)
            self.check_assistant.show_ring(mode != "update-companion")
        self.poll.Stop()
        if mode != "status":
            self.device_flow_operation = mode
        self.cancel_connect = False
        self.can_cancel_connect = mode == "connect"
        expected = self.auto_status.get("autoToken") or self.auto_status.get("token")
        generation = self.direct_state.get("pairingGeneration")
        menu = getattr(self, "menu_source", False) is True
        if connection_button:
            self.connection_operation_button = connection_button
            self.set_connection_loading(connection_button, True)
        self.pending_quiet_status = quiet and mode == "status"
        if not self.pending_quiet_status:
            self.refresh.Disable()
            self.set_apps_enabled(False)
        self.render_device_flow()
        if not quiet and mode != "status":
            progress = {"connect": "正在连接…", "disconnect": "正在断开…", "off": "正在关闭…",
                        "auto-on": "正在开启自动重连…", "auto-off": "正在关闭自动重连…",
                        "prepare": "正在准备无线调试…", "select-usb": "正在选择头显…",
                        "auto-later": "正在保存…"}
            self.link.SetLabel(progress.get(mode, connection_label(self.auto_status)))
            self.panel.Layout()
        previous_token = self.token
        storage_due = monotonic() - self.storage_checked_at >= 12

        def read():
            if mode == "connect":
                with events.tracked("连接与配对", "手动连接 Wi-Fi") as task:
                    status, message, failed = request(mode, auto_token)
                    self.can_cancel_connect = False
                    if self.cancel_connect:
                        status, message, failed = self.finish_cancel_connect(status, expected, generation, task)
                    elif failed or not status or not status.get("online") or status.get("token") != expected:
                        message = message if failed and message else "未能核验目标的无线连接。"
                        failed = True
                        task.finish("failed", "WIFI_NOT_VERIFIED", "未能核验当前头显的无线连接。")
                    else:
                        message = "Wi-Fi 已连接，可以拔下 USB。" if status.get("usb") else "Wi-Fi 已连接。"
            else:
                status, message, failed = request(mode, auto_token)
            if quiet and mode == "status" and status is None:
                status, message, failed = request(mode, auto_token)
            if failed and (task := events.current()):
                task.finish("failed", "DEVICE_STATUS_FAILED", "未能读取头显状态。", "请检查调试服务和目标头显连接。")
            elif mode == "status" and not quiet and status:
                problem = next((step for step in status.get("connectionLog", []) if step["state"] == "failed"), None)
                if problem:
                    failed = True
                    message = " ".join(filter(None, (problem["message"], problem["action"]))) or "连接检查失败，请查看日志。"
                    if task := events.current():
                        task.finish("failed", problem["code"], problem["message"], problem["action"])
            token = (status or {}).get("token")
            info, targets = {}, None
            if token:
                try:
                    info = desk.info()
                except Exception:
                    pass
                if token != previous_token or storage_due:
                    try:
                        targets = desk.storage_targets(token).get("targets")
                    except Exception:
                        pass
            return status, message, failed, info, targets
        def invoke():
            source = events.action_source.set("menu")
            try:
                return events.execute("连接与配对", "刷新设备状态", read) if mode == "status" else read()
            finally:
                events.action_source.reset(source)
        self.pending = (self.worker.submit(invoke) if menu else
                        self.worker.submit(events.execute, "连接与配对", "刷新设备状态", read)
                        if mode == "status" and not quiet else self.worker.submit(read))
        if assistant_job:
            self.pending.add_done_callback(lambda result: wx.CallAfter(self.complete_assistant_action, result, auto_token))
        else:
            self.pending.add_done_callback(lambda result: wx.CallAfter(self.finish, result, quiet))

    def finish_cancel_connect(self, status, expected, generation, task):
        same = (generation and generation == self.direct_state.get("pairingGeneration")
                and expected and status and status.get("token") == expected)
        if status and status.get("online") and same:
            try:
                with self.direct_session.pairing_lock:
                    if direct_session.pairing_generation(self.direct_session.peer) != generation:
                        raise RuntimeError("配对已变化。")
                    wireless.run("disconnect", expected_token=expected)
                status = wireless.run("status")
            except Exception:
                status = None
        if not status or status.get("online"):
            task.finish("failed", "WIFI_CANCEL_UNCONFIRMED", "无法核验取消结果，请刷新。")
            return status, "无法核验取消结果，请刷新。", True
        task.finish("cancelled", "USER_CANCELLED", "已取消连接。")
        return status, "已取消连接。", False

    def finish(self, result, quiet, companion_token=None, assistant_action=""):
        self.pending = None
        self.file_request = None
        self.clear_content_loading()
        quiet_status = quiet and self.pending_quiet_status
        self.pending_quiet_status = False
        button = getattr(self, "connection_operation_button", None)
        if button:
            self.connection_operation_button = None
            self.set_connection_loading(button, False)
        if self.closing:
            if not self.apps_request:
                self.Destroy()
            return
        try:
            s, message, failed, info, targets = result.result()
        except Exception:
            self.cast_status_checked_at = None
            if not self.direct_busy:
                self.device_flow_operation = ""
            deferred_action = self.quiet_status_action
            self.quiet_status_action = None
            if self.connection_deferred_button:
                self.set_connection_loading(self.connection_deferred_button, False)
                self.connection_deferred_button = None
            if hasattr(self, "direct_pair_label"):
                self.render_device_flow()
            if self.apps_request:
                self.pending = self.apps_request
            if self.update_waiting:
                self.update_waiting = False
                self.check_update_button.Enable()
                if deferred_action is not None:
                    self.log_update_blocked("准备下载", "设备状态检查失败，待执行操作未完成")
                    self.toast("设备状态检查失败，请重新执行之前的操作，再更新。", True)
                    if not self.pending:
                        self.schedule_refresh()
                else:
                    self.install_update(None)
            else:
                self.toast("设备状态检查失败，请重试。", True)
                if not self.pending:
                    self.schedule_refresh()
            return
        if quiet_status and self.auto_status.get("wifiPairingRevoked") and s and s.get("online") and not self.direct_state.get("paired"):
            self.cast_status_checked_at = None
            self.schedule_refresh()
            return
        self.cast_status_checked_at = monotonic() if s is not None else None
        if quiet_status and s is None and self.auto_status:
            self.quiet_status_failures += 1
            if self.quiet_status_failures < 3:
                self.schedule_refresh()
                return
        elif s is not None:
            self.quiet_status_failures = 0
        repaired = assistant_action == "repair-companion" and message == "已补装 VR LinkDesk 头显助手。"
        if repaired:
            self.prefs.WriteBool("repairedHeadset/" + companion_token, True)
            self.prefs.Flush()
            self.auto_prompted.discard(companion_token)
        if assistant_action and s is None:
            # Keep the last verified connection when a version operation cannot refresh status.
            if assistant_action != "repair-companion":
                message, failed = self.assistant_result(assistant_action, companion_token, message, True)
            if not self.direct_busy:
                self.device_flow_operation = ""
            self.refresh.Enable()
            self.set_apps_enabled(bool(self.token))
            self.render_device_flow()
            repair_succeeded = assistant_action == "repair-companion" and message in (
                "已确认头显助手可用。", "已补装 VR LinkDesk 头显助手。",
                "已同步内置头显助手，已保留原有数据。", "头显助手版本更高，请升级电脑客户端。",
                "未安装头显助手，可通过 USB 配对安装。")
            self.toast(message or "检查头显助手失败，请重试。", not repair_succeeded)
            if self.apps_request:
                self.pending = self.apps_request
                self.set_apps_enabled(False)
                self.begin_content_loading(self.apps_request, "apps")
            if self.update_waiting:
                self.update_waiting = False
                self.check_update_button.Enable()
                self.install_update(None)
            self.advance()
            return
        if s is not None:
            if quiet_status:
                self.log_connection_change(self.auto_status, s)
            if s.get("online") or s.get("usb"):
                self.last_verified = strftime("%H:%M:%S")
        previous_token = self.token
        self.token = (s or {}).get("token") or ""
        if previous_token != self.token:
            self.test_awake_state = None
            self.test_awake_future = None
            self.storage_checked_at = 0
            self.update_storages([{"id": "internal", "name": "内部存储", "root": "/sdcard"}])
        if targets:
            self.storage_checked_at = monotonic()
            self.update_storages(targets)
        if self.cleanup.token != self.token:
            self.cleanup_auto_token = ""
            self.cleanup.reset(self.token)
        if self.file_token != self.token:
            self.close_file_preview()
            self.clear_file_selection()
            self.file_thumb_cache.clear()
            self.file_directory_cache.clear()
            self.file_route_generation += 1
            self.file_next_route = None
            self.file_token = self.token
            self.file_path = ""
            self.file_items = []
            self.file_ready = False
            self.file_refresh_needed = True
            self.render_files()
        if self.apps_token != self.token:
            self.app_items = []
            self.apps_token = ""
            self.render_apps()
        self.set_apps_enabled(bool(self.token))
        self.model_name = (s or {}).get("model")
        model = self.model_name or "我的设备"
        self.other_device.SetLabel(f"{model} 已连接")
        show_other_device = self.book.GetSelection() == OTHER_PAGE and bool(self.token)
        self.other_device.Show(show_other_device)
        self.other_device_dot.Show(show_other_device)
        self.placeholder.Centre()
        self.charging = False
        self.battery_text.SetLabel("未知")
        self.battery_icon.SetBitmap(battery_bitmap(self.FromDIP((26,14)), 0))
        connection = connection_label(s)
        if self.token and info and info.get("token") == self.token:
            if info.get("battery", -1) >= 0:
                self.charging = bool(info.get("charging"))
                self.battery_icon.SetBitmap(battery_bitmap(self.FromDIP((26,14)), info["battery"], self.charging))
                self.battery_text.SetLabel(str(info["battery"]) + "%")
            total, used = info.get("total", 0), info.get("used", 0)
        else:
            total = used = 0
        self.link.SetLabel(connection)
        connected = bool(self.token and (s.get("usb") or s.get("online")))
        self.connection_dot.SetBitmap(self.connection_dots[connected])
        if self.tray:
            self.update_tray_icon(self.tray, connected)
        self.storage.SetLabel(f"{used:.1f} GB / {total:.1f} GB" if total > 0 else "未知")
        self.meter.SetValue(max(0, min(100, round(100 * used / total))) if total > 0 else 0)
        self.show_device(s.get("image", "") if connected else "")
        self.refresh.Enable()
        self.update_other_controls()
        self.update_test_awake_switch()
        route = (self.token, bool((s or {}).get("usb")), bool((s or {}).get("online")))
        if not failed and route != getattr(self, "awake_route", None):
            self.awake_route = route
            self.request_test_awake()
        self.auto_status = s or {}
        if not self.direct_busy:
            self.device_flow_operation = ""
        self.cancel_connect = False
        manual_assistant = assistant_action in ("check-companion", "update-companion")
        if manual_assistant:
            message, failed = self.assistant_result(assistant_action, companion_token, message, failed)
        elif assistant_action == "repair-companion" and not failed:
            self.assistant_update_token = None
        self.render_device_flow()
        self.update_device_header()
        self.panel.Layout()
        if manual_assistant:
            self.toast(message, failed, info=not failed and (bool(self.assistant_update_token) or "版本更高" in message))
        elif assistant_action == "repair-companion" and message and (failed or repaired or message in (
                "已同步内置头显助手，已保留原有数据。", "头显助手版本更高，请升级电脑客户端。")):
            self.toast(message, failed)
        elif not assistant_action and message and (not quiet or message != self.last_error):
            self.toast(message, failed)
        if not assistant_action:
            self.last_error = message if failed else ""
        if self.apps_request:
            self.pending = self.apps_request
            self.set_apps_enabled(False)
            self.begin_content_loading(self.apps_request, "apps")
        action, self.quiet_status_action = self.quiet_status_action, None
        if action is not None:
            action()
        if self.update_waiting:
            self.update_waiting = False
            self.check_update_button.Enable()
            self.install_update(None)
        if self.token and previous_token != self.token and not failed:
            self.cleanup.preload_root()
        if not self.maybe_check_companion():
            if self.reconnect_requested is not None:
                token, self.reconnect_requested = self.reconnect_requested, None
                self.configure_reconnect(expected_token=token)
            elif not failed:
                self.maybe_offer_first_setup()
        self.advance()
        self.fetch_file_thumbs()

    def log_connection_change(self, previous, current):
        steps = current.get("connectionLog", [])
        # Retry windows alternate even when the actual reconnect state is stable.
        def snapshot(status):
            stable = [item for item in status.get("connectionLog") or [] if item.get("code") != "AUTO_DIAGNOSTIC"]
            return stable, tuple(status.get(key) for key in ("token", "autoToken", "autoEnabled", "autoPaused", "autoPending"))
        if not steps or snapshot(previous) == snapshot(current):
            return
        task = events.Task("连接与配对", "设备连接状态")
        task.emit("开始", "running", "TASK_STARTED", "正在执行。")
        for index, step in enumerate(steps):
            task.emit(**step, terminal=index == len(steps) - 1)

    def show_from_tray(self):
        if self.closing:
            return
        was_login_background, self.login_background = self.login_background, False
        self.Show()
        if self.IsIconized():
            self.Iconize(False)
        self.Raise()
        if was_login_background:
            self.maybe_offer_first_setup()

    def footer_exit(self):
        if self.prefs.ReadBool("quitCompletely", False):
            self.exit_application()
        else:
            self.hide_to_background()

    def hide_to_background(self):
        if self.tray:
            self.Hide()
        else:
            self.Iconize(True)

    def exit_application(self):
        self.exit_requested = True
        try:
            self.Close()
        finally:
            self.exit_requested = False

    def consume_upgrade_exit(self):
        if os.name != "nt":
            return False
        remove = ctypes.windll.user32.RemovePropW
        remove.restype = ctypes.c_void_p
        return bool(remove(ctypes.c_void_p(self.GetHandle()), ctypes.c_wchar_p("VRLinkDesk.UpgradeExit")))

    def close(self, event):
        upgrading = self.consume_upgrade_exit()
        if event.CanVeto() and self.tray and not (self.exit_requested or upgrading):
            self.Hide()
            event.Veto()
            return
        if self.updating and event.CanVeto():
            self.show_from_tray()
            self.toast("正在准备更新，请等待安装向导打开。", info=True)
            event.Veto()
            return
        if self.recording_session and event.CanVeto():
            self.show_from_tray()
            self.toast("请先停止录制，等待视频保存后再关闭。", info=True)
            event.Veto()
            return
        if self.live_capture:
            self.live_capture.exiting = True
            self.live_capture.command("close")
            if event.CanVeto():
                event.Veto()
                return
        self.poll.Stop()
        self.expiry.Stop()
        self.spin_timer.Stop()
        self.assistant_timer.Stop()
        self.record_timer.Stop()
        if self.saved_task_batch:
            self.saved_task_batch.Stop()
            self.saved_task_batch = None
            self.save_records()
        self.closing = True
        self.wifi_timer.Stop()
        self.help_timer.Stop()
        self.clear_content_loading()
        if self.tray:
            self.tray.RemoveIcon()
            self.tray.Destroy()
            self.tray = None
        self.direct_timer.Stop()
        self.connection_loading_timer.Stop()
        self.direct_pool.submit(self.direct_session.close)
        self.direct_pool.shutdown(wait=False)
        self.close_file_preview()
        self.apps_worker.shutdown(wait=False, cancel_futures=True)
        self.headset_log_timer.Stop()
        self.headset_log_worker.shutdown(wait=False, cancel_futures=True)
        self.awake_worker.shutdown(wait=False, cancel_futures=True)
        self.thumb_worker.shutdown(wait=False, cancel_futures=True)
        self.update_worker.shutdown(wait=False, cancel_futures=True)
        self.media_worker.shutdown(wait=False, cancel_futures=True)
        if self.active:
            self.active[2].set()
        self.protection_worker.shutdown(wait=False, cancel_futures=True)
        self.worker.shutdown(wait=False)
        if self.pending and event.CanVeto():
            event.Veto()
            self.Hide()
        else:
            self.Destroy()


def main(login_background=False):
    if updater.chain_running():
        if not login_background:
            ctypes.windll.user32.MessageBoxW(None, "VR LinkDesk 正在安装更新，请等待更新完成。", "VR LinkDesk", 0x40)
        return
    os.environ["LINKDESK_AUTO_TRANSPORT"] = "1"
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("VRLinkDesk.Desktop")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateEventW.restype = ctypes.c_void_p
    ctypes.set_last_error(0)
    handle = kernel.CreateEventW(None, False, False, ctypes.c_wchar_p(r"Local\PicoForge.VRLinkDesk.Activate"))
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    already_running = ctypes.get_last_error() == 183  # ERROR_ALREADY_EXISTS
    activation = ctypes.c_void_p(handle)
    try:
        if already_running:
            if not login_background:
                kernel.SetEvent(activation)
            return
        app = wx.App(False)
        wx.ToolTip.SetDelay(200)
        wx.ToolTip.SetReshow(100)
        frame = Assistant(login_background)
        if not login_background:
            frame.Show()
        stopping = Event()

        def wait_for_activation():
            while kernel.WaitForSingleObject(activation, 0xFFFFFFFF) == 0 and not stopping.is_set():
                wx.CallAfter(frame.show_from_tray)

        listener = Thread(target=wait_for_activation, daemon=True)
        listener.start()
        try:
            app.MainLoop()
        finally:
            stopping.set()
            kernel.SetEvent(activation)
            listener.join()
    finally:
        kernel.CloseHandle(activation)


if __name__ == "__main__":
    main()
