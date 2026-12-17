#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MiFi 运营商托盘监控（单进程、无第三方依赖；可打包为单文件 exe）。

- 开机登录后由注册表 Run 项静默启动（可在面板或右键菜单里开关“开机自启”），仅常驻托盘图标
- 已开启自动锁定时，启动约 8 秒后先检测一次（网络/设备未就绪会每 10 秒重试，最多 2 分钟），
  此后按设置的巡检频率（5/10/15/20/30/60 分钟，对齐整点后 2 秒）检测一次
- “自动锁定运营商”开启时（首次默认关闭，之后沿用上次设置，默认目标中国移动）：出口偏离锁定目标时，
  通过设备本地 UDP 9090 控制接口自动切卡，等待重拨后复检；锁定目标可在右键菜单子菜单或状态面板
  自选（中国移动 / 中国电信 / 中国联通）
- 托盘图标随出口运营商变化：移动/联通/电信对应 logo，其他运营商“非”，查询失败“?”，VPN 显示“V”，
  电脑使用普通网络（未连接随身 WiFi）时显示蓝色“网”
- 全程静默：不弹任何系统通知，只看托盘图标和悬停提示
- 手动切换：移动 / 电信 / 联通三家一致，切换前二次确认；切到非锁定目标后自动锁定暂停，
  直到切回锁定目标或点“恢复自动锁定”；也可切换游戏模式、开机自启、创建开始菜单快捷方式
- 每 60 秒轻量查询设备：记录实时速率/流量、电量/温度历史采样与看护、重启/断连事件时间线
- 左键单击图标或用托盘菜单打开独立状态窗口（watch_ui.py，本地桌面窗口，不启动网页服务）
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import os
import subprocess
import sys
import threading
import time
import zlib
import struct
from datetime import datetime

import watch

BASE_DIR = watch.BASE_DIR
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

MUTEX_NAME = "Local\\MiFiNetWatchTray"
EVENT_WAKE = "Local\\MiFiNetWatchWake"
EVENT_SWITCH = "Local\\MiFiNetWatchSwitch"
EVENT_SWITCH_TELECOM = "Local\\MiFiNetWatchSwitchTelecom"
EVENT_SWITCH_UNICOM = "Local\\MiFiNetWatchSwitchUnicom"
EVENT_SETTINGS = "Local\\MiFiNetWatchSettings"
EVENT_RESCHEDULE = "Local\\MiFiNetWatchReschedule"
EVENT_GAME_MODE = "Local\\MiFiNetWatchGameMode"
WINDOW_TITLE = "MiFiNetWatchTrayWindow"
CLASS_NAME = "MiFiNetWatchTrayClass"

START_DELAY = 8          # 启动后等待网络就绪
STARTUP_RETRY = 120      # 开机阶段查询失败时的重试窗口（秒）
ALIGN_OFFSET = 2
DEVICE_PROBE_PERIOD = 60   # 设备侧遥测采样间隔（秒）
DEVICE_PROBE_COOLDOWN = 300  # 出口仍为移动时，设备探针触发完整检测的最小间隔（秒）
GAME_SCAN_PERIOD = 8       # 自动检测运行中游戏的间隔（秒）

WM_APP_TRAY = 0x8000
WM_APP_DONE = 0x8001
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
WM_NULL = 0x0000

NIM_ADD = 0
NIM_MODIFY = 1
NIM_DELETE = 2
NIF_MESSAGE = 0x01
NIF_ICON = 0x02
NIF_TIP = 0x04

MF_STRING = 0x0000
MF_CHECKED = 0x0008
MF_POPUP = 0x0010
MF_SEPARATOR = 0x0800
TPM_RIGHTBUTTON = 0x0002
TPM_RETURNCMD = 0x0100

DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200

user32 = ctypes.WinDLL("user32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

user32.MessageBoxW.argtypes = [wt.HWND, wt.LPCWSTR, wt.LPCWSTR, wt.UINT]
user32.MessageBoxW.restype = ctypes.c_int

wt.HCURSOR = wt.HANDLE  # wintypes 未定义该别名

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)


# ------------------------------------------------------------------ 结构体

class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD),
        ("hWnd", wt.HWND),
        ("uID", wt.UINT),
        ("uFlags", wt.UINT),
        ("uCallbackMessage", wt.UINT),
        ("hIcon", wt.HICON),
        ("szTip", wt.WCHAR * 128),
        ("dwState", wt.DWORD),
        ("dwStateMask", wt.DWORD),
        ("szInfo", wt.WCHAR * 256),
        ("uVersion", wt.UINT),
        ("szInfoTitle", wt.WCHAR * 64),
        ("dwInfoFlags", wt.DWORD),
        ("guidItem", ctypes.c_byte * 16),
        ("hBalloonIcon", wt.HICON),
    ]


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.UINT),
        ("style", wt.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wt.HINSTANCE),
        ("hIcon", wt.HICON),
        ("hCursor", wt.HCURSOR),
        ("hbrBackground", wt.HBRUSH),
        ("lpszMenuName", wt.LPCWSTR),
        ("lpszClassName", wt.LPCWSTR),
        ("hIconSm", wt.HICON),
    ]


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wt.DWORD),
        ("biWidth", wt.LONG),
        ("biHeight", wt.LONG),
        ("biPlanes", wt.WORD),
        ("biBitCount", wt.WORD),
        ("biCompression", wt.DWORD),
        ("biSizeImage", wt.DWORD),
        ("biXPelsPerMeter", wt.LONG),
        ("biYPelsPerMeter", wt.LONG),
        ("biClrUsed", wt.DWORD),
        ("biClrImportant", wt.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wt.DWORD * 3)]


class ICONINFO(ctypes.Structure):
    _fields_ = [
        ("fIcon", wt.BOOL),
        ("xHotspot", wt.DWORD),
        ("yHotspot", wt.DWORD),
        ("hbmMask", wt.HBITMAP),
        ("hbmColor", wt.HBITMAP),
    ]


class RECT(ctypes.Structure):
    _fields_ = [("left", wt.LONG), ("top", wt.LONG), ("right", wt.LONG), ("bottom", wt.LONG)]


# ------------------------------------------------------------------ 函数签名

user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.DefWindowProcW.restype = LRESULT
user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
user32.RegisterClassExW.restype = wt.ATOM
user32.CreateWindowExW.argtypes = [
    wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int, ctypes.c_int,
    ctypes.c_int, ctypes.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID,
]
user32.CreateWindowExW.restype = wt.HWND
user32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
user32.GetMessageW.restype = wt.BOOL
user32.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
user32.DispatchMessageW.restype = LRESULT
user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.PostQuitMessage.argtypes = [ctypes.c_int]
user32.RegisterWindowMessageW.argtypes = [wt.LPCWSTR]
user32.RegisterWindowMessageW.restype = wt.UINT
user32.LoadIconW.argtypes = [wt.HINSTANCE, wt.LPCWSTR]
user32.LoadIconW.restype = wt.HICON
user32.CreateIconIndirect.argtypes = [ctypes.POINTER(ICONINFO)]
user32.CreateIconIndirect.restype = wt.HICON
user32.DestroyIcon.argtypes = [wt.HICON]
user32.CreatePopupMenu.restype = wt.HMENU
user32.AppendMenuW.argtypes = [wt.HMENU, wt.UINT, ctypes.c_size_t, wt.LPCWSTR]
user32.TrackPopupMenu.argtypes = [wt.HMENU, wt.UINT, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HWND, ctypes.c_void_p]
user32.TrackPopupMenu.restype = wt.BOOL
user32.DestroyMenu.argtypes = [wt.HMENU]
user32.GetCursorPos.argtypes = [ctypes.POINTER(wt.POINT)]
user32.SetForegroundWindow.argtypes = [wt.HWND]

shell32.Shell_NotifyIconW.argtypes = [wt.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
shell32.Shell_NotifyIconW.restype = wt.BOOL

kernel32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
kernel32.GetModuleHandleW.restype = wt.HMODULE
kernel32.CreateMutexW.argtypes = [wt.LPVOID, wt.BOOL, wt.LPCWSTR]
kernel32.CreateMutexW.restype = wt.HANDLE
kernel32.CreateEventW.argtypes = [wt.LPVOID, wt.BOOL, wt.BOOL, wt.LPCWSTR]
kernel32.CreateEventW.restype = wt.HANDLE
kernel32.SetEvent.argtypes = [wt.HANDLE]
kernel32.ResetEvent.argtypes = [wt.HANDLE]
kernel32.WaitForMultipleObjects.argtypes = [wt.DWORD, ctypes.POINTER(wt.HANDLE), wt.BOOL, wt.DWORD]
kernel32.WaitForMultipleObjects.restype = wt.DWORD

gdi32.CreateCompatibleDC.argtypes = [wt.HDC]
gdi32.CreateCompatibleDC.restype = wt.HDC
gdi32.DeleteDC.argtypes = [wt.HDC]
gdi32.CreateDIBSection.argtypes = [wt.HDC, ctypes.POINTER(BITMAPINFO), wt.UINT, ctypes.POINTER(ctypes.c_void_p), wt.HANDLE, wt.DWORD]
gdi32.CreateDIBSection.restype = wt.HBITMAP
gdi32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
gdi32.SelectObject.restype = wt.HGDIOBJ
gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
gdi32.CreateBitmap.argtypes = [ctypes.c_int, ctypes.c_int, wt.UINT, wt.UINT, ctypes.c_void_p]
gdi32.CreateBitmap.restype = wt.HBITMAP
gdi32.CreateFontW.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                              wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, wt.LPCWSTR]
gdi32.CreateFontW.restype = wt.HFONT
gdi32.SetTextColor.argtypes = [wt.HDC, wt.DWORD]
gdi32.SetBkMode.argtypes = [wt.HDC, ctypes.c_int]
user32.DrawTextW.argtypes = [wt.HDC, wt.LPCWSTR, ctypes.c_int, ctypes.POINTER(RECT), wt.UINT]


def _tooltip(text: str) -> str:
    return text[:127]


# ------------------------------------------------------------------ 托盘图标绘制

ICON_SIZE = 32
ICON_SPEC = {
    "mobile": ((22, 163, 74), "移"),
    "unicom": ((220, 38, 38), "联"),
    "telecom": ((234, 88, 12), "电"),
    "other": ((219, 39, 119), "非"),
    "unknown": ((100, 116, 139), "?"),
    "vpn": ((79, 70, 229), "V"),
    "normal": ((2, 132, 199), "网"),   # 普通网络（电脑未连接随身 WiFi 设备）
}

# 三大运营商真实 logo（32x32 RGBA 原始像素，由 build_icons 脚本从官方标志图生成）
LOGO_DIR = watch.RESOURCE_DIR / "icons"
LOGO_FILES = {c: LOGO_DIR / f"{c}.rgba" for c in ("mobile", "unicom", "telecom")}


def icon_from_rgba(data: bytes, size: int = ICON_SIZE):
    """把 32x32 RGBA 像素直接做成 HICON（保留透明通道）。"""
    w = h = size
    if len(data) != w * h * 4:
        raise ValueError("bad rgba size")
    bmi = BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = w
    bmi.bmiHeader.biHeight = -h
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    bmi.bmiHeader.biCompression = 0
    hdc = gdi32.CreateCompatibleDC(None)
    bits = ctypes.c_void_p()
    hbmp = gdi32.CreateDIBSection(hdc, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
    if not hdc or not hbmp or not bits.value:
        raise OSError("CreateDIBSection failed")
    ctypes.memmove(bits.value, data, w * h * 4)
    mask = gdi32.CreateBitmap(w, h, 1, 1, None)
    if not mask:
        gdi32.DeleteObject(hbmp)
        gdi32.DeleteDC(hdc)
        raise OSError("CreateBitmap failed")
    info = ICONINFO()
    info.fIcon = True
    info.hbmMask = mask
    info.hbmColor = hbmp
    hicon = user32.CreateIconIndirect(ctypes.byref(info))
    gdi32.DeleteObject(hbmp)
    gdi32.DeleteObject(mask)
    gdi32.DeleteDC(hdc)
    if not hicon:
        raise OSError("CreateIconIndirect failed")
    return hicon


def make_icon(cls: str):
    """Rasterize tray status glyphs directly at the notification area's DPI."""
    try:
        from PIL import Image, ImageDraw, ImageFont
        rgb, glyph = ICON_SPEC.get(cls,ICON_SPEC["unknown"])
        dpi = getattr(user32, "GetDpiForSystem", lambda:96)() or 96
        size = max(16, round(dpi/6))
        w = 5*size
        img = Image.new("RGBA",(w,w))
        pen = ImageDraw.Draw(img)
        pen.ellipse((0,0,w-1,w-1),fill=rgb)
        font = ImageFont.truetype("msyhbd.ttc",round(w*0.62))
        l,t,r,b = pen.textbbox((0,0),glyph,font=font)
        pen.text(((w-r-l)/2,(w-b-t)/2),glyph,font=font,fill="white")
        r,g,b,a = img.resize((size,size),Image.Resampling.LANCZOS).convert("RGBa").split()
        return icon_from_rgba(Image.merge("RGBA",(b,g,r,a)).tobytes(),size)
    except (OSError,ValueError,ImportError):
        return _gdi_icon(cls)


def _gdi_icon(cls: str):
    """用 GDI 画一个 32x32 的圆形文字图标，返回 HICON（调用方负责 DestroyIcon）。"""
    (r, g, b), glyph = ICON_SPEC.get(cls, ICON_SPEC["unknown"])
    w = h = ICON_SIZE

    bmi = BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = w
    bmi.bmiHeader.biHeight = -h  # top-down
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    bmi.bmiHeader.biCompression = 0

    hdc = gdi32.CreateCompatibleDC(None)
    bits = ctypes.c_void_p()
    hbmp = gdi32.CreateDIBSection(hdc, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
    if not hdc or not hbmp or not bits.value:
        if hbmp:
            gdi32.DeleteObject(hbmp)
        if hdc:
            gdi32.DeleteDC(hdc)
        raise OSError("CreateDIBSection failed")

    old = gdi32.SelectObject(hdc, hbmp)
    buf = (ctypes.c_ubyte * (w * h * 4)).from_address(bits.value)
    for i in range(w * h):
        buf[i * 4] = b
        buf[i * 4 + 1] = g
        buf[i * 4 + 2] = r

    font = gdi32.CreateFontW(
        -17, 0, 0, 0, 700, 0, 0, 0, 1, 0, 0, 4, 0, "Microsoft YaHei"
    )
    old_font = gdi32.SelectObject(hdc, font)
    gdi32.SetBkMode(hdc, 1)  # TRANSPARENT
    gdi32.SetTextColor(hdc, 0x00FFFFFF)
    rect = RECT(0, 0, w, h)
    # DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_NOCLIP
    user32.DrawTextW(hdc, glyph, -1, ctypes.byref(rect), 0x00000001 | 0x00000004 | 0x00000020 | 0x00000100)
    gdi32.SelectObject(hdc, old_font)
    gdi32.DeleteObject(font)

    # 圆形 alpha 蒙版（边缘抗锯齿）
    cx = cy = (w - 1) / 2.0
    radius = w / 2.0 - 0.5
    for y in range(h):
        for x in range(w):
            d = ((x - cx) ** 2 + (y - cy) ** 2) ** 0.5
            a = radius + 0.5 - d
            a = 0 if a <= 0 else (255 if a >= 1 else int(a * 255))
            buf[(y * w + x) * 4 + 3] = a

    gdi32.SelectObject(hdc, old)

    zeros = ctypes.create_string_buffer(0)
    mask = gdi32.CreateBitmap(w, h, 1, 1, None)
    if not mask:
        raise OSError("CreateBitmap failed")
    info = ICONINFO()
    info.fIcon = True
    info.hbmMask = mask
    info.hbmColor = hbmp
    hicon = user32.CreateIconIndirect(ctypes.byref(info))
    gdi32.DeleteObject(hbmp)
    gdi32.DeleteObject(mask)
    gdi32.DeleteDC(hdc)
    if not hicon:
        raise OSError("CreateIconIndirect failed")
    return hicon


def write_png(path, cls: str):
    """调试用：把图标画到 PNG 便于人工检查。"""
    (r, g, b), glyph = ICON_SPEC.get(cls, ICON_SPEC["unknown"])
    w = h = ICON_SIZE
    # 先画图标到一个位图里读回像素
    bmi = BITMAPINFO()
    bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    bmi.bmiHeader.biWidth = w
    bmi.bmiHeader.biHeight = -h
    bmi.bmiHeader.biPlanes = 1
    bmi.bmiHeader.biBitCount = 32
    hdc = gdi32.CreateCompatibleDC(None)
    bits = ctypes.c_void_p()
    hbmp = gdi32.CreateDIBSection(hdc, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
    old = gdi32.SelectObject(hdc, hbmp)
    buf = (ctypes.c_ubyte * (w * h * 4)).from_address(bits.value)
    for i in range(w * h):
        buf[i * 4], buf[i * 4 + 1], buf[i * 4 + 2] = b, g, r
    font = gdi32.CreateFontW(-17, 0, 0, 0, 700, 0, 0, 0, 1, 0, 0, 4, 0, "Microsoft YaHei")
    old_font = gdi32.SelectObject(hdc, font)
    gdi32.SetBkMode(hdc, 1)
    gdi32.SetTextColor(hdc, 0x00FFFFFF)
    rect = RECT(0, 0, w, h)
    user32.DrawTextW(hdc, glyph, -1, ctypes.byref(rect), 0x125)
    gdi32.SelectObject(hdc, old_font)
    gdi32.DeleteObject(font)
    gdi32.SelectObject(hdc, old)
    cx = cy = (w - 1) / 2.0
    radius = w / 2.0 - 0.5
    raw = bytearray()
    for y in range(h):
        raw.append(0)
        for x in range(w):
            d = ((x - cx) ** 2 + (y - cy) ** 2) ** 0.5
            edge = max(0.0, min(1.0, radius + 0.5 - d))
            i = (y * w + x) * 4
            # 背景是深色桌面时按 alpha 合成
            bg = 40
            out = []
            for c in range(3):
                px = buf[i + c]
                out.append(int(px * edge + bg * (1 - edge)))
            raw += bytes((out[2], out[1], out[0], 255))
    gdi32.DeleteObject(hbmp)
    gdi32.DeleteDC(hdc)

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)) + chunk(
        b"IDAT", zlib.compress(bytes(raw), 9)
    ) + chunk(b"IEND", b"")
    with open(path, "wb") as f:
        f.write(png)


# ------------------------------------------------------------------ 全局状态

hwnd = None
tray_added = False
icon_handles = {}          # cls -> HICON
current_icon = None        # 当前显示的 HICON
state_lock = threading.Lock()
last_result = {"cls": "unknown", "tip": "MiFi 网络：正在检测…"}
last_status = "unknown"    # 最近一次巡检结论：mobile / non-mobile / unknown
last_verdict = None        # 最近一次完整 verdict（用于暂停巡检后恢复图标提示）
last_dev_trigger = 0.0     # 设备探针最近一次触发完整检测的时间戳
_wndproc_ref = None
WM_TASKBAR_CREATED = 0
cmd_event = None


def _nid(flags: int, **kw) -> NOTIFYICONDATAW:
    n = NOTIFYICONDATAW()
    n.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
    n.hWnd = hwnd
    n.uID = 1
    n.uFlags = flags
    n.uCallbackMessage = WM_APP_TRAY
    if "icon" in kw:
        n.hIcon = kw["icon"]
    if "tip" in kw:
        n.szTip = _tooltip(kw["tip"])
    if "title" in kw:
        n.szInfoTitle = kw["title"][:63]
    if "info" in kw:
        n.szInfo = kw["info"][:255]
    if "info_flags" in kw:
        n.dwInfoFlags = kw["info_flags"]
    return n


def tray_add(icon, tip):
    global tray_added
    n = _nid(NIF_MESSAGE | NIF_ICON | NIF_TIP, icon=icon, tip=tip)
    ok = shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(n))
    tray_added = bool(ok)
    return ok


def tray_modify(icon=None, tip=None):
    flags = 0
    kw = {}
    if icon is not None:
        flags |= NIF_ICON
        kw["icon"] = icon
    if tip is not None:
        flags |= NIF_TIP
        kw["tip"] = tip
    if flags:
        n = _nid(flags, **kw)
        shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(n))


def get_icon(cls: str):
    global current_icon
    if cls not in icon_handles:
        icon = None
        logo = LOGO_FILES.get(cls)
        if logo is not None and logo.exists():
            try:
                from PIL import Image
                # Windows DIBs store premultiplied BGRA. Resample once to the tray slot.
                base = Image.frombytes("RGBA", (32, 32), logo.read_bytes())
                dpi = getattr(user32,"GetDpiForSystem",lambda:96)() or 96
                size = max(16,round(dpi/6))
                small = base.resize((size,size),Image.Resampling.LANCZOS).convert("RGBa")
                red,green,blue,alpha=small.split()
                pixels = Image.merge("RGBA",(blue,green,red,alpha)).tobytes()
                icon = icon_from_rgba(pixels,size)
            except Exception:
                icon = None
        if icon is None:
            try:
                icon = make_icon(cls)
            except Exception:
                icon = user32.LoadIconW(None, ctypes.cast(32516, wt.LPCWSTR))  # IDI_WARNING fallback
        icon_handles[cls] = icon
    return icon_handles[cls]


def apply_tray_state(cls: str, tip: str):
    global current_icon
    icon = get_icon(cls)
    current_icon = icon
    if tray_added:
        tray_modify(icon=icon, tip=tip)
    else:
        tray_add(icon, tip)


# ------------------------------------------------------------------ 业务动作

def _icon_cls(verdict, normal: bool = False):
    """选择托盘图标类别：普通网络（未连接随身 WiFi）显示蓝色「网」图标，VPN 仍显示「V」。"""
    cls = (verdict or {}).get("cls") or "unknown"
    if cls == "vpn":
        return "vpn"
    if normal:
        return "normal" if cls != "unknown" or verdict is None else "unknown"
    return cls


def _tip_text(verdict, ts: str, settings=None, health_note: str = "", normal: bool = False) -> str:
    is_vpn = bool(verdict and (verdict.get("is_vpn") or verdict.get("cls") == "vpn"))
    if verdict is None and settings and not settings.get("lock_enabled") and not watch.STATE_FILE.exists():
        if normal:
            base = "普通网络（未连接随身 WiFi）：点击「立即检测」查看出口"
        else:
            base = "MiFi 网络：点击「立即检测」查看出口"
    elif verdict is None:
        if normal:
            base = f"普通网络（未连接随身 WiFi）：查询失败（{ts[11:16]}）"
        else:
            base = f"MiFi 网络：查询失败（{ts[11:16]}）"
    elif is_vpn:
        if normal:
            base = f"普通网络（未连接随身 WiFi）｜VPN/代理出口 · 已跳过判定（{ts[11:16]} 检测）"
        else:
            base = f"MiFi 网络：VPN/代理出口 · 已跳过判定（{ts[11:16]} 检测）"
    elif normal:
        base = f"普通网络（未连接随身 WiFi）：{verdict.get('carrier') or '未知'}（{ts[11:16]} 检测）"
    else:
        base = f"MiFi 网络：{verdict.get('carrier') or '未知'}（{ts[11:16]} 检测）"
    if settings:
        spec = watch.lock_target_spec(settings)
        mt = settings.get("manual_target")
        if mt:
            mt_label = watch.CARRIER_NAMES.get(mt, mt)
            base = f"手动锁定·{mt_label}｜" + base
        if settings.get("game_mode"):
            base = "游戏模式·不自动切换｜" + base
        elif settings.get("game_auto"):
            names = settings.get("game_detected") or []
            tag = f"游戏模式·自动（{names[0]}）" if names else "游戏模式·自动"
            base = tag + "｜" + base
        if not spec.get("enabled", False):
            base += "｜自动锁定已关闭"
        elif normal:
            base += "｜未连接随身 WiFi，仅检测不切卡"
        elif verdict is not None and not is_vpn and verdict.get("cls") != "vpn":
            if not watch.verdict_matches_target(verdict, spec):
                base += f"｜偏离锁定目标：{spec['name']}"
    if health_note and not normal:
        base += "｜" + health_note
    return base


def _saved_verdict_stub():
    """从 state.json 重建轻量 verdict（启动时锁定已关闭 / 关闭后保留上次图标）。"""
    try:
        st = json.loads(watch.STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return None
    status = st.get("status")
    if not status:
        return None
    normal_net = st.get("normal_net") if "normal_net" in st else None
    cls = st.get("cls") or ""
    if not cls:
        # 兼容旧版 state.json
        cls = "mobile" if status == "mobile" else ("unknown" if status in ("unknown", "non-mobile") else "unknown")
        if status == "non-mobile":
            cls = "other"
    if cls == "unknown" and st.get("carrier"):
        cls = "other"
    if status == "vpn" or cls == "vpn":
        return {
            "cls": "vpn",
            "is_mobile": False,
            "is_vpn": True,
            "carrier": watch.CARRIER_NAMES["vpn"],
            "ip": st.get("ip") or "",
            "desc": st.get("desc") or "",
            "vpn": st.get("vpn") or {},
            "normal_net": normal_net,
        }
    return {
        "cls": cls,
        "is_mobile": cls == "mobile",
        "carrier": st.get("carrier") or watch.CARRIER_NAMES.get(cls, "未知"),
        "ip": st.get("ip") or "",
        "desc": st.get("desc") or "",
        "normal_net": normal_net,
    }


def do_check():
    """一次完整巡检（自动矫正仅在自动锁定开启、未手动暂停且未进入游戏模式时进行；静默无通知）。"""
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    settings = watch.load_settings()
    auto_switch = (
        bool(settings.get("lock_enabled", False))
        and not settings.get("manual_target")
        and not watch.game_mode_active(settings)
    )

    verdict = None
    try:
        res = watch.run_check(auto_switch=auto_switch)
        verdict = res.get("verdict") if isinstance(res, dict) else None
    except Exception as exc:
        watch.append_log(ts + f" [ERROR] check: {exc!r}")
        try:
            verdict = watch.current_verdict()
        except Exception:
            verdict = None
        try:
            watch.report(verdict, datetime.now())
        except Exception:
            pass
    # 遥测：延迟/丢包 + 设备侧状态（流量、健康、事件）
    try:
        watch.record_latency()
    except Exception:
        pass
    try:
        watch.record_device(watch.device_info(timeout=1.5, attempts=1))
    except Exception:
        pass
    _apply_result(verdict)
    return verdict


def do_switch(target: str = "mobile"):
    """手动切换网络（mobile / telecom / unicom），静默无通知。返回最终 verdict 或 None。"""
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    verdict = None
    try:
        res = watch.manual_switch(target)
        if isinstance(res, dict):
            verdict = res.get("verdict")
    except Exception as exc:
        watch.append_log(ts + f" [ERROR] switch({target}): {exc!r}")

    if verdict is None:
        try:
            verdict = watch.current_verdict()
        except Exception:
            verdict = None
    try:
        watch.record_device(watch.device_info(timeout=1.5, attempts=1))
    except Exception:
        pass
    _apply_result(verdict)
    return verdict


def device_probe():
    """每 60 秒轻量探针：采样设备遥测（速率/流量/电量/温度/重启事件）。

    自动锁定开启时，如发现设备不在目标卡且未手动暂停，立即安排一次完整检测/矫正；
    5 分钟内不重复触发，避免出口未跟上时刷屏。
    """
    global last_dev_trigger
    settings = watch.load_settings()
    spec = watch.lock_target_spec(settings)
    try:
        d = watch.device_info(timeout=1.2, attempts=1)
    except Exception:
        d = None
    try:
        watch.record_device(d)
    except Exception:
        pass
    if not spec.get("enabled", False):
        return
    if d is None or settings.get("manual_target") or watch.game_mode_active(settings):
        return
    if watch.device_on_target(d, spec):
        return
    now = time.time()
    if now - last_dev_trigger < DEVICE_PROBE_COOLDOWN:
        return
    last_dev_trigger = now
    do_check()


def _resolve_normal(verdict) -> bool:
    """当前是否为普通网络（未连接随身 WiFi 设备）；优先用检测结果里的标记，缺失时探测设备。"""
    if isinstance(verdict, dict) and "normal_net" in verdict and verdict.get("normal_net") is not None:
        return bool(verdict.get("normal_net"))
    try:
        return not watch.device_available(timeout=0.8, attempts=1)
    except Exception:
        return False


def _apply_result(verdict):
    global last_verdict
    normal = _resolve_normal(verdict)
    if verdict is not None:
        if "normal_net" not in verdict or verdict.get("normal_net") is None:
            verdict = dict(verdict)
            verdict["normal_net"] = normal
        last_verdict = verdict
    settings = watch.load_settings()
    now = datetime.now()
    ts = now.strftime("%Y-%m-%d %H:%M:%S")
    cls = _icon_cls(verdict, normal)
    try:
        snap = watch.load_metrics().get("device") or {}
        health_note = "" if normal else watch.health_brief(snap)
    except Exception:
        health_note = ""
    tip = _tip_text(verdict, ts, settings, health_note, normal)
    with state_lock:
        last_result["cls"] = cls
        last_result["tip"] = tip
    if hwnd:
        user32.PostMessageW(hwnd, WM_APP_DONE, 0, 0)


def _on_settings_changed():
    """设置变化（自动锁定开关 / 锁定目标 / 手动暂停）后刷新托盘；若自动锁定开启则立即检测一次。"""
    settings = watch.load_settings()
    if settings.get("lock_enabled", False):
        do_check()
        return
    v = last_verdict
    if v is None:
        v = _saved_verdict_stub()
    _apply_result(v)


def _on_game_mode_changed():
    """游戏模式开关：只刷新托盘提示，不额外发起检测（避免游戏中途产生任何网络动作）。"""
    v = last_verdict
    if v is None:
        v = _saved_verdict_stub()
    _apply_result(v)


def open_panel():
    try:
        watch.launch_detached(watch.panel_command(managed=True))
    except Exception as exc:
        watch.append_log(datetime.now().strftime("%Y-%m-%d %H:%M:%S") + f" [ERROR] open panel: {exc!r}")


def create_start_menu_shortcut() -> tuple:
    """创建开始菜单快捷方式「MiFi 网络状态」（当前用户，无需管理员权限）；返回 (是否成功, 路径/说明)。"""
    lnk_dir = os.path.join(
        os.environ.get("APPDATA") or str(BASE_DIR),
        "Microsoft", "Windows", "Start Menu", "Programs",
    )
    lnk_path = os.path.join(lnk_dir, "MiFi 网络状态.lnk")
    try:
        os.makedirs(lnk_dir, exist_ok=True)
        if watch.is_frozen():
            target = sys.executable
            arguments = ""
            icon = sys.executable + ",0"
        else:
            target = watch._pythonw_path()
            arguments = f'"{BASE_DIR / "tray.py"}"'
            ico = BASE_DIR / "shortcut.ico"
            icon = f"{ico},0" if ico.exists() else f"{watch._pythonw_path()},0"
        ps = (
            "$ws = New-Object -ComObject WScript.Shell; "
            "$s = $ws.CreateShortcut($env:MIFI_LNK); "
            "$s.TargetPath = $env:MIFI_TARGET; "
            "$s.Arguments = $env:MIFI_ARGS; "
            "$s.WorkingDirectory = $env:MIFI_WORKDIR; "
            "$s.WindowStyle = 7; "
            "$s.Description = 'MiFi 网络状态监控'; "
            "$s.IconLocation = $env:MIFI_ICON; "
            "$s.Save()"
        )
        env = dict(os.environ)
        env.update({
            "MIFI_LNK": lnk_path, "MIFI_TARGET": target, "MIFI_ARGS": arguments,
            "MIFI_WORKDIR": str(BASE_DIR), "MIFI_ICON": icon,
        })
        import subprocess
        r = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
            env=env, creationflags=0x08000000,  # CREATE_NO_WINDOW
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20,
        )
        if r.returncode == 0 and os.path.exists(lnk_path):
            return True, lnk_path
        return False, "PowerShell 创建快捷方式失败"
    except Exception as exc:
        return False, repr(exc)


def signal_event(name: str):
    if not cmd_event:
        return
    idx = {
        EVENT_WAKE: 0,
        EVENT_SWITCH: 1,
        EVENT_SWITCH_TELECOM: 2,
        EVENT_SWITCH_UNICOM: 3,
        EVENT_SETTINGS: 4,
        EVENT_RESCHEDULE: 5,
        EVENT_GAME_MODE: 6,
    }.get(name)
    if idx is not None and idx < len(cmd_event):
        kernel32.SetEvent(cmd_event[idx])


# ------------------------------------------------------------------ 后台巡检线程

def _dispatch_tray_event(events, idx):
    kernel32.ResetEvent(events[idx])
    if idx == 0:
        return do_check()
    if idx == 1:
        do_switch("mobile")
    elif idx == 2:
        do_switch("telecom")
    elif idx == 3:
        do_switch("unicom")
    elif idx == 4:
        _on_settings_changed()
    elif idx == 6:
        _on_game_mode_changed()
    # idx == 5（EVENT_RESCHEDULE）：仅让主循环按新频率重新计算下次巡检时间
    return None


def game_watcher():
    """后台线程：自动识别运行中的游戏并开关游戏模式（每 8 秒轻量扫描一次进程列表）。

    只在自动状态发生变化时写入 settings.json（game_auto / game_detected）、记一条时间线事件并刷新托盘；
    与用户手动开关的游戏模式（game_mode）相互独立：有效游戏模式 = game_mode or game_auto。
    """
    while True:
        try:
            settings = watch.load_settings()
            detect_on = bool(settings.get("game_detect", True))
            games = watch.detect_running_games() if detect_on else []
            active = bool(games)
            prev_active = bool(settings.get("game_auto"))
            prev_games = settings.get("game_detected") or []
            if active != prev_active or games != prev_games:
                cur = watch.load_settings()
                # 只记录“当前是否检测到游戏”：不改动 lock_enabled / lock_target / manual_target / game_mode 等用户设置，
                # 因此退出游戏后自动恢复的是开启前的原状态，而不是强制恢复自动矫正。
                watch.save_settings({"game_auto": active, "game_detected": games})
                if active != prev_active:
                    if active:
                        watch.add_event(
                            "game", "自动开启游戏模式",
                            "检测到游戏运行：" + "、".join(games) + "，已暂停自动切换网络（不改动锁定目标等开关）",
                        )
                    else:
                        spec = watch.lock_target_spec(cur)
                        if not spec.get("enabled", False):
                            detail = "已恢复开启前的状态：自动锁定当前为关闭，不会自动切换"
                        elif cur.get("manual_target"):
                            detail = "已恢复开启前的状态：当前处于手动锁定（{}），自动锁定暂停中".format(
                                watch.CARRIER_NAMES.get(cur.get("manual_target"), cur.get("manual_target"))
                            )
                        elif cur.get("game_mode"):
                            detail = "已恢复开启前的状态：手动游戏模式仍开启，继续保持不自动切换"
                        else:
                            detail = "已恢复开启前的状态：自动锁定开启（目标：{}），自动矫正恢复".format(spec["name"])
                        watch.add_event("game", "自动游戏模式结束", detail)
                signal_event(EVENT_GAME_MODE)
        except Exception:
            pass
        time.sleep(GAME_SCAN_PERIOD)


def worker(events):
    nevents = len(events)
    handles = (wt.HANDLE * nevents)(*events)

    settings = watch.load_settings()
    if settings.get("lock_enabled", False):
        # 等待网络就绪
        end = time.time() + START_DELAY
        while time.time() < end:
            time.sleep(min(1.0, max(0.05, end - time.time())))
        verdict = do_check()
        # 开机阶段设备/网络可能还没就绪：查询失败时每 10 秒重试，最多 2 分钟
        retry_until = time.time() + STARTUP_RETRY if verdict is None else 0.0
    else:
        _apply_result(_saved_verdict_stub())
        retry_until = 0.0

    while True:
        now = time.time()
        settings = watch.load_settings()
        patrol = bool(settings.get("lock_enabled", False))
        interval = settings.get("interval_min", watch.DEFAULT_INTERVAL)
        cur_nxt = None
        in_retry = False
        if patrol and retry_until and now < retry_until:
            in_retry = True
            wait_ms = int(min(10.0, max(0.05, retry_until - now)) * 1000)
        elif not patrol:
            retry_until = 0.0
            wait_ms = 60000
        else:
            cur_nxt = watch.next_aligned_ts(now, interval, ALIGN_OFFSET)
            wake_at = min(cur_nxt, now + DEVICE_PROBE_PERIOD)
            wait_ms = int(max(5.0, wake_at - now) * 1000)

        r = kernel32.WaitForMultipleObjects(nevents, handles, False, wait_ms)
        if 0 <= r < nevents:
            _dispatch_tray_event(events, r)
        elif r == 258:  # WAIT_TIMEOUT
            if in_retry:
                if watch.load_settings().get("lock_enabled", False):
                    if do_check() is not None:
                        retry_until = 0.0
                else:
                    retry_until = 0.0
            elif cur_nxt is not None:
                if time.time() >= cur_nxt - 0.5:
                    do_check()
                else:
                    device_probe()
            else:
                # 未开启自动锁定时也每分钟采样一次设备遥测（电量/温度历史、流量、重启事件）
                device_probe()
        elif r == 0xFFFFFFFF:  # WAIT_FAILED
            time.sleep(60)
            if watch.load_settings().get("lock_enabled", False):
                do_check()


# ------------------------------------------------------------------ 窗口过程

def _confirm_switch(target: str) -> bool:
    """手动切换到其它网络前的二次确认；当前已在目标网络时直接放行。"""
    cur_cls = (last_verdict or {}).get("cls")
    if cur_cls == target:
        return True
    label = watch.MANUAL_SWITCH_TARGETS.get(target, (0, "", target, ""))[2]
    spec = watch.lock_target_spec()
    if not spec.get("enabled", False):
        lock_note = "当前未开启自动锁定，切换后不会自动切回。\n"
    elif spec.get("key") == target:
        lock_note = f"当前锁定目标为{spec['name']}，切换后仍保持自动锁定。\n"
    else:
        lock_note = f"当前锁定目标为{spec['name']}，切换后自动锁定会暂停，直到切回{spec['name']}或点“恢复自动锁定”。\n"
    text = (
        f"确定要切换到{label}吗？\n\n"
        "切换期间网络会短暂断开（约 20–60 秒）。\n" + lock_note
    )
    # MB_YESNO(0x4) | MB_ICONQUESTION(0x20) | MB_DEFBUTTON2(0x100)
    try:
        return user32.MessageBoxW(hwnd, text, "MiFi 网络状态 - 确认切换", 0x124) == 6
    except Exception:
        return False


def _popup_menu():
    settings = watch.load_settings()
    spec = watch.lock_target_spec(settings)
    lock_on = bool(spec.get("enabled", False))
    game_on = bool(settings.get("game_mode", False))
    auto_on = watch.get_autostart()
    menu = user32.CreatePopupMenu()
    user32.AppendMenuW(menu, MF_STRING, 1, "打开状态面板")
    user32.AppendMenuW(menu, MF_STRING, 2, "立即检测")
    user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
    user32.AppendMenuW(menu, MF_STRING, 3, "切换到中国移动")
    user32.AppendMenuW(menu, MF_STRING, 4, "切换到中国电信")
    user32.AppendMenuW(menu, MF_STRING, 5, "切换到中国联通")
    user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)

    sub = user32.CreatePopupMenu()
    user32.AppendMenuW(sub, MF_STRING | (MF_CHECKED if not lock_on else 0), 20, "不锁定（仅手动检测）")
    user32.AppendMenuW(sub, MF_SEPARATOR, 0, None)
    for cid, key, label in (
        (21, "mobile", "中国移动"),
        (22, "telecom", "中国电信"),
        (23, "unicom", "中国联通"),
    ):
        checked = lock_on and spec.get("key") == key
        user32.AppendMenuW(sub, MF_STRING | (MF_CHECKED if checked else 0), cid, label)
    lock_label = f"自动锁定：{spec['name']}" if lock_on else "自动锁定：已关闭"
    user32.AppendMenuW(menu, MF_POPUP, sub, lock_label)

    user32.AppendMenuW(menu, MF_STRING | (MF_CHECKED if game_on else 0), 7, "游戏模式（不自动切换）")
    user32.AppendMenuW(menu, MF_STRING | (MF_CHECKED if auto_on else 0), 8, "开机自启")
    user32.AppendMenuW(menu, MF_STRING, 10, "创建开始菜单快捷方式")
    user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
    user32.AppendMenuW(menu, MF_STRING, 9, "退出程序（停止巡检与记录）")
    pt = wt.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    user32.SetForegroundWindow(hwnd)
    cmd = user32.TrackPopupMenu(menu, TPM_RIGHTBUTTON | TPM_RETURNCMD, pt.x, pt.y, 0, hwnd, None)
    user32.PostMessageW(hwnd, WM_NULL, 0, 0)
    user32.DestroyMenu(menu)
    target_ids = {21: "mobile", 22: "telecom", 23: "unicom"}
    if cmd == 1:
        open_panel()
    elif cmd == 2:
        signal_event(EVENT_WAKE)
    elif cmd == 3:
        if _confirm_switch("mobile"):
            signal_event(EVENT_SWITCH)
    elif cmd == 4:
        if _confirm_switch("telecom"):
            signal_event(EVENT_SWITCH_TELECOM)
    elif cmd == 5:
        if _confirm_switch("unicom"):
            signal_event(EVENT_SWITCH_UNICOM)
    elif cmd == 20:
        watch.save_settings({"lock_enabled": False})
        signal_event(EVENT_SETTINGS)
    elif cmd in target_ids:
        watch.save_settings({"lock_enabled": True, "lock_target": target_ids[cmd], "manual_target": ""})
        signal_event(EVENT_SETTINGS)
    elif cmd == 7:
        st = watch.load_settings()
        watch.save_settings({"game_mode": not st.get("game_mode", False)})
        signal_event(EVENT_GAME_MODE)
    elif cmd == 8:
        watch.set_autostart(not auto_on)
    elif cmd == 10:
        ok, info = create_start_menu_shortcut()
        msg = ("已创建开始菜单快捷方式：\n" + info) if ok else ("创建快捷方式失败：\n" + info)
        try:
            user32.MessageBoxW(hwnd, msg, "MiFi 网络状态", 0x40)  # MB_OK | MB_ICONINFORMATION
        except Exception:
            pass
    elif cmd == 9:
        quit_app()


def quit_app():
    """完全退出：移除托盘图标并结束进程（后台巡检线程、遥测与日志记录都会停止）。

    面板进程（watch_ui.py --managed）会在发现托盘互斥体消失后数秒内自动退出；
    退出后不会再有定时巡检、设备探针、遥测记录或日志写入。
    """
    global tray_added
    try:
        if tray_added:
            n = _nid(0)
            shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(n))
            tray_added = False
    finally:
        user32.PostQuitMessage(0)


def wnd_proc(h, msg, wparam, lparam):
    if msg == WM_APP_DONE:
        with state_lock:
            cls = last_result["cls"]
            tip = last_result["tip"]
        try:
            apply_tray_state(cls, tip)
        except Exception:
            pass
        return 0
    if msg == WM_TASKBAR_CREATED and msg != 0:
        # 资源管理器重启后重新挂上图标
        global tray_added
        tray_added = False
        with state_lock:
            icon = get_icon(last_result["cls"])
            tip = last_result["tip"]
        tray_add(icon, tip)
        return 0
    if msg == WM_APP_TRAY:
        ev = lparam & 0xFFFF
        if ev == WM_LBUTTONUP or ev == WM_LBUTTONDBLCLK:
            open_panel()
        elif ev == WM_RBUTTONUP:
            _popup_menu()
        return 0
    return user32.DefWindowProcW(h, msg, wparam, lparam)


# ------------------------------------------------------------------ 入口

def main() -> int:
    global hwnd, _wndproc_ref, WM_TASKBAR_CREATED, cmd_event

    if "--dump-icons" in sys.argv:
        out = BASE_DIR / "icons-preview"
        out.mkdir(exist_ok=True)
        for cls in ICON_SPEC:
            write_png(str(out / f"{cls}.png"), cls)
        print("icons written to", out)
        return 0

    try:
        user32.SetProcessDPIAware()
    except AttributeError:
        pass
    # 单实例
    mutex = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if mutex and ctypes.get_last_error() == 183:
        return 0

    hinst = kernel32.GetModuleHandleW(None)
    WM_TASKBAR_CREATED = user32.RegisterWindowMessageW("TaskbarCreated")

    _wndproc_ref = WNDPROC(wnd_proc)
    wc = WNDCLASSEXW()
    wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
    wc.lpfnWndProc = _wndproc_ref
    wc.hInstance = hinst
    wc.lpszClassName = CLASS_NAME
    user32.RegisterClassExW(ctypes.byref(wc))

    hwnd = user32.CreateWindowExW(
        0, CLASS_NAME, WINDOW_TITLE, 0, 0, 0, 0, 0, None, None, hinst, None
    )
    if not hwnd:
        return 1

    events = (
        kernel32.CreateEventW(None, True, False, EVENT_WAKE),
        kernel32.CreateEventW(None, True, False, EVENT_SWITCH),
        kernel32.CreateEventW(None, True, False, EVENT_SWITCH_TELECOM),
        kernel32.CreateEventW(None, True, False, EVENT_SWITCH_UNICOM),
        kernel32.CreateEventW(None, True, False, EVENT_SETTINGS),
        kernel32.CreateEventW(None, True, False, EVENT_RESCHEDULE),
        kernel32.CreateEventW(None, True, False, EVENT_GAME_MODE),
    )
    cmd_event = events

    icon = get_icon("unknown")
    tray_add(icon, "MiFi 网络：正在启动…")

    threading.Thread(target=worker, args=(events,), daemon=True, name="mifi-worker").start()
    threading.Thread(target=game_watcher, daemon=True, name="mifi-game").start()

    msg = wt.MSG()
    while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        user32.TranslateMessage(ctypes.byref(msg))
        user32.DispatchMessageW(ctypes.byref(msg))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        import traceback

        try:
            watch.append_log(
                datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                + " [ERROR] tray: "
                + traceback.format_exc().replace("\n", " | ")
            )
        except Exception:
            pass
        sys.exit(0)
