#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MiFiPilot 随航窗口（独立桌面窗口，Tkinter + Pillow；可打包进单文件 exe）。

桌面面板：浅灰画布、白色圆角卡片、分组开关、胶囊按钮与分段标签栏；
  - 窗口尺寸按屏幕工作区自适应并记住上次尺寸 / 位置 / 页签；图表带坐标轴刻度与时间刻度
  - 自绘控件支持 Tab 聚焦、回车 / 空格操作与开关、分段的缓动动画；弹窗居中并支持 Esc 关闭
  - 托盘左键 / 菜单“打开状态面板”启动时自动带上 --managed，托盘退出后窗口随之关闭
  - 窗口直接读取 state.json / watch.log / metrics.json，并实时探测随身 WiFi 设备
  - 电脑使用普通网络（未连接随身 WiFi）时：仍正常检测公网出口 / 延迟 / 事件时间线，
    设备卡片明确显示未连接，网关延迟 / 流量 / 电量温度显示为不适用，切卡按钮禁用
"""
from __future__ import annotations

import csv
import ctypes
import ctypes.wintypes as wt
import json
import queue
import re
import sys
import threading
import time
from datetime import datetime

from PIL import Image, ImageDraw, ImageTk
import tkinter as tk
import tkinter.font as tkfont

import watch

CHECK_WAIT = 95
SWITCH_WAIT = 100
TRAY_MUTEX = "Local\\MiFiNetWatchTray"
PANEL_MUTEX = "Local\\MiFiNetWatchPanelWindow"
EVENT_WAKE = "Local\\MiFiNetWatchWake"
EVENT_SWITCH = "Local\\MiFiNetWatchSwitch"
EVENT_SWITCH_TELECOM = "Local\\MiFiNetWatchSwitchTelecom"
EVENT_SWITCH_UNICOM = "Local\\MiFiNetWatchSwitchUnicom"
EVENT_SETTINGS = "Local\\MiFiNetWatchSettings"
EVENT_RESCHEDULE = "Local\\MiFiNetWatchReschedule"
EVENT_GAME_MODE = "Local\\MiFiNetWatchGameMode"
WINDOW_TITLE = watch.PANEL_TITLE

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.OpenMutexW.argtypes = [wt.DWORD, wt.BOOL, wt.LPCWSTR]
_kernel32.OpenMutexW.restype = wt.HANDLE
_kernel32.OpenEventW.argtypes = [wt.DWORD, wt.BOOL, wt.LPCWSTR]
_kernel32.OpenEventW.restype = wt.HANDLE
_kernel32.SetEvent.argtypes = [wt.HANDLE]
_kernel32.SetEvent.restype = wt.BOOL
_kernel32.CloseHandle.argtypes = [wt.HANDLE]
_kernel32.CreateMutexW.argtypes = [wt.LPVOID, wt.BOOL, wt.LPCWSTR]
_kernel32.CreateMutexW.restype = wt.HANDLE
_kernel32.CreateEventW.argtypes = [wt.LPVOID, wt.BOOL, wt.BOOL, wt.LPCWSTR]
_kernel32.CreateEventW.restype = wt.HANDLE
_kernel32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
_kernel32.WaitForSingleObject.restype = wt.DWORD

BASE = watch.BASE_DIR
LOG_FILE = watch.LOG_FILE
STATE_FILE = watch.STATE_FILE
UI_PREFS_FILE = BASE / "ui_prefs.json"

TARGET_LABEL = {"mobile": "中国移动", "telecom": "中国电信", "unicom": "中国联通"}
TARGET_KEYS = ("mobile", "telecom", "unicom")
INTERVALS = (5, 10, 15, 20, 30, 60)
EV_COLORS = {
    "reboot": "#ff9500", "outage": "#ff3b30", "recover": "#0aaa80", "switch": "#1469de",
    "health": "#ff9500", "warn": "#ff9500", "carrier": "#8e8e93", "device": "#8e8e93",
    "game": "#af52de",
}

# ---- Apple 风格配色 ----
BG = "#f2f5fa"
CARD = "#ffffff"
BORDER = "#dce4ef"
SUB_BG = "#f5f8fc"
SUB_BORDER = "#e6edf6"
TEXT = "#12263f"
MUTED = "#485f79"
FAINT = "#576c86"       # 与背景对比 ≥4.5:1（WCAG AA）
PRIMARY = "#1469de"
PRIMARY_D = "#1058ba"
GREEN = "#0aaa80"
ORANGE = "#ff9500"
RED = "#ff3b30"
INDIGO = "#5856d6"
TEAL = "#30b0c7"
FAMILY = "Microsoft YaHei UI"

# 状态色 token：(浅底, 深字, 圆点/强调色)
ST = {
    "ok": ("#e3f6e8", "#1e7b34", GREEN),
    "warn": ("#fff1db", "#a05a00", ORANGE),
    "bad": ("#ffe5e3", "#c01c10", RED),
    "info": ("#e3f0ff", "#1058ba", PRIMARY),
    "vpn": ("#ecebff", "#3f3bbf", INDIGO),
    "game": ("#f1e8ff", "#6b34b8", "#af52de"),
    "neutral": ("#f0f0f3", "#55555c", "#98989d"),
}

# ---- 高 DPI：按系统缩放比例放大像素尺寸，并以物理分辨率渲染，避免系统位图拉伸发糊 ----
SCALE = 1.0
_SCALE_HOOKED = False
_DPI_ENABLED = False


def _enable_dpi_awareness():
    """必须在创建 Tk 根窗口之前调用，让窗口按物理像素渲染（不再被系统整体拉伸）。"""
    global _DPI_ENABLED
    if _DPI_ENABLED:
        return
    _DPI_ENABLED = True
    if sys.platform != "win32":
        return
    try:
        if not ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            ctypes.windll.user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
    except AttributeError:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _query_scale() -> float:
    if sys.platform != "win32":
        return 1.0
    dpi = 0
    try:
        dpi = int(ctypes.windll.user32.GetDpiForSystem())
    except Exception:
        dpi = 0
    if not dpi:
        try:
            hdc = ctypes.windll.user32.GetDC(0)
            dpi = int(ctypes.windll.gdi32.GetDeviceCaps(hdc, 88))  # LOGPIXELSX
            ctypes.windll.user32.ReleaseDC(0, hdc)
        except Exception:
            dpi = 0
    if not dpi:
        return 1.0
    return max(1.0, min(3.0, dpi / 96.0))


def sp(v):
    """逻辑像素 → 物理像素（整数）。"""
    return int(round(float(v) * SCALE))


def spf(v):
    """逻辑像素 → 物理像素（浮点，用于 Canvas 坐标）。"""
    return float(v) * SCALE


def _scale_len(v):
    if isinstance(v, (tuple, list)):
        return tuple(sp(x) if isinstance(x, (int, float)) else x for x in v)
    if isinstance(v, (int, float)):
        return sp(v)
    return v


_GEOM_OPTS = ("padx", "pady", "ipadx", "ipady")


def _scale_geom(kw):
    for k in _GEOM_OPTS:
        if k in kw:
            kw[k] = _scale_len(kw[k])
    return kw


def _scale_pts(v):
    if isinstance(v, (tuple, list)):
        if v and isinstance(v[0], (tuple, list)):
            return [_scale_pts(p) for p in v]
        return [spf(x) for x in v]
    return spf(v)


def _install_scale_hooks():
    """一次性包装 Tk 的布局留白、Canvas 宽高与 Canvas 绘图坐标，使现有像素数值按 SCALE 等比放大。"""
    global _SCALE_HOOKED
    if _SCALE_HOOKED:
        return
    _SCALE_HOOKED = True

    orig_pack, orig_grid, orig_place = tk.Pack.pack, tk.Grid.grid, tk.Place.place

    def pack(self, cnf=None, **kw):
        if isinstance(cnf, dict):
            cnf = _scale_geom(dict(cnf))
        kw = _scale_geom(kw)
        return orig_pack(self, cnf if cnf is not None else {}, **kw)

    def grid(self, cnf=None, **kw):
        if isinstance(cnf, dict):
            cnf = _scale_geom(dict(cnf))
        kw = _scale_geom(kw)
        return orig_grid(self, cnf if cnf is not None else {}, **kw)

    def place(self, cnf=None, **kw):
        if isinstance(cnf, dict):
            cnf = dict(cnf)
            for k in ("x", "y", "width", "height"):
                if k in cnf and isinstance(cnf[k], (int, float)):
                    cnf[k] = sp(cnf[k])
        for k in ("x", "y", "width", "height"):
            if k in kw and isinstance(kw[k], (int, float)):
                kw[k] = sp(kw[k])
        return orig_place(self, cnf if cnf is not None else {}, **kw)

    tk.Pack.pack = tk.Pack.pack_configure = pack
    tk.Grid.grid = tk.Grid.grid_configure = grid
    tk.Place.place = place

    orig_canvas_init = tk.Canvas.__init__

    def canvas_init(self, master=None, cnf=None, **kw):
        if isinstance(cnf, dict):
            cnf = dict(cnf)
            for k in ("width", "height"):
                if k in cnf and isinstance(cnf[k], (int, float)):
                    cnf[k] = sp(cnf[k])
        for k in ("width", "height"):
            if k in kw and isinstance(kw[k], (int, float)):
                kw[k] = sp(kw[k])
        orig_canvas_init(self, master, cnf if cnf is not None else {}, **kw)

    tk.Canvas.__init__ = canvas_init

    for name in ("create_line", "create_oval", "create_rectangle", "create_polygon",
                 "create_arc", "create_text", "create_window", "create_image"):
        orig = getattr(tk.Canvas, name)

        def _make(fn):
            def meth(self, *args, **kw):
                if args:
                    args = tuple(_scale_pts(a) for a in args)
                return fn(self, *args, **kw)
            return meth

        setattr(tk.Canvas, name, _make(orig))


# ---------------------------------------------------------------- 数据整理

def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


_LOG_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) \[(出口|未知|VPN|MOBILE|NON-MOBILE|UNKNOWN)\] (.*)$")


def parse_log_text(text: str, limit: int = None):
    rows = []
    lines = text.splitlines()
    if limit:
        lines = lines[-limit:]
    for line in lines:
        m = _LOG_RE.match(line)
        if not m:
            continue
        ts, tag, rest = m.groups()
        if tag in ("未知", "UNKNOWN"):
            am = re.search(r"(?:^| )action=(\w+)", rest)
            rows.append({
                "time": ts, "judge": "查询失败", "carrier": "—", "ip": "—",
                "desc": rest.split(" | action=")[0].strip(), "action": am.group(1) if am else "",
                "mode": "", "reason": "",
            })
            continue
        if tag == "VPN":
            parts = [p.strip() for p in rest.split(" | ")]
            ip = next((p[3:].strip() for p in parts[1:] if p.startswith("ip=")), "—")
            desc = parts[2] if len(parts) > 2 and not parts[2].startswith("已跳过") else ""
            am = re.search(r"(?:^| )action=(\w+)", rest)
            mm = re.search(r"(?:^| )mode=(\w+)", rest)
            rm = re.search(r"(?:^| )reason=(.*)$", rest)
            rows.append({
                "time": ts, "judge": "系统代理未验证" if parts[0] == "系统代理未验证" else "VPN/代理出口",
                "carrier": parts[0], "ip": ip,
                "desc": desc, "action": am.group(1) if am else "",
                "mode": mm.group(1) if mm else "", "reason": rm.group(1).strip() if rm else "",
            })
            continue
        parts = [p.strip() for p in rest.split(" | ")]
        carrier = parts[0] if parts else "—"
        ip = parts[1][3:].strip() if len(parts) > 1 and parts[1].startswith("ip=") else "—"
        desc = parts[2] if len(parts) > 2 else ""
        am = re.search(r"(?:^| )action=(\w+)", rest)
        mm = re.search(r"(?:^| )mode=(\w+)", rest)
        rm = re.search(r"(?:^| )reason=(.*)$", rest)
        judge = carrier if carrier and carrier != "—" else "查询失败"
        if judge == "非移动运营商":
            judge = "其他运营商"
        rows.append({
            "time": ts, "judge": judge, "carrier": carrier, "ip": ip, "desc": desc,
            "action": am.group(1) if am else "", "mode": mm.group(1) if mm else "",
            "reason": rm.group(1).strip() if rm else "",
        })
    return rows


def load_history(limit: int = 40):
    if not LOG_FILE.exists():
        return []
    try:
        text = LOG_FILE.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return []
    return parse_log_text(text, limit)


def all_log_lines():
    files = []
    try:
        if watch.ARCHIVE_DIR.exists():
            files.extend(sorted(watch.ARCHIVE_DIR.glob("*.log")))
    except Exception:
        pass
    if LOG_FILE.exists():
        files.append(LOG_FILE)
    seen = set()
    lines = []
    for p in files:
        try:
            for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
                if ln and ln not in seen:
                    seen.add(ln)
                    lines.append(ln)
        except Exception:
            pass
    lines.sort(key=lambda s: s[:19])
    return lines


def watcher_alive() -> bool:
    try:
        handle = _kernel32.OpenMutexW(0x00100000, False, TRAY_MUTEX)
        if handle:
            _kernel32.CloseHandle(handle)
            return True
    except Exception:
        pass
    return False


def signal_tray(event_name: str) -> bool:
    try:
        h = _kernel32.OpenEventW(0x0002, False, event_name)
        if not h:
            return False
        try:
            return bool(_kernel32.SetEvent(h))
        finally:
            _kernel32.CloseHandle(h)
    except Exception:
        return False


def wait_state_change(old_time: str, timeout: float = 15.0) -> bool:
    end = time.time() + timeout
    old_time = str(old_time or "")
    while time.time() < end:
        cur = str(load_state().get("time") or "")
        if cur and cur != old_time:
            return True
        time.sleep(0.25)
    return False


_dev_cache = {"t": 0.0, "v": None}


def live_device():
    now = time.time()
    if now - _dev_cache["t"] < 4.0:
        return _dev_cache["v"]
    try:
        v = watch.device_info(timeout=1.2, attempts=1)
    except Exception:
        v = None
    _dev_cache["t"] = now
    _dev_cache["v"] = v
    return v


def _proxy_changed(local, st):
    return ("系统代理已启用" in local) != bool((st.get("vpn") or {}).get("system_proxy"))


def build_state(*, cached=False) -> dict:
    now = time.time()
    alive = watcher_alive()
    settings = watch.load_settings()
    spec = watch.lock_target_spec(settings)
    lock_enabled = bool(spec.get("enabled", False))
    game_mode = watch.game_mode_active(settings)
    interval = settings.get("interval_min", watch.DEFAULT_INTERVAL)
    nxt = watch.next_aligned_ts(now, interval)
    st = load_state()
    dev = None if cached else live_device()
    dev_live = dev is not None
    if "normal_net" in st:
        normal_net = bool(st.get("normal_net"))
    else:
        normal_net = not (cached or dev_live)
    if dev is None:
        dev = st.get("device") or None
    try:
        tele = watch.metrics_summary()
    except Exception:
        tele = {}
    if dev is not None and not normal_net:
        tele["health"] = watch.health_info(dev)
    try:
        net = watch.net_live_sample()
    except Exception:
        net = None
    active = alive and lock_enabled
    return {
        "state": st,
        "local_network": watch.local_network_status(),
        "device": dev,
        "device_live": dev_live,
        "device_pending": cached,
        "sample_time": _dev_cache["t"],
        "net": net,
        "normal_net": normal_net,
        "history": load_history(40),
        "watcher_alive": alive,
        "settings": settings,
        "lock": spec,
        "lock_enabled": lock_enabled,
        "game_mode": game_mode,
        "game_mode_manual": bool(settings.get("game_mode")),
        "game_auto": bool(settings.get("game_auto")),
        "game_detected": settings.get("game_detected") or [],
        "game_detect": bool(settings.get("game_detect", True)),
        "interval_min": interval,
        "autostart_enabled": watch.get_autostart(),
        "frozen": watch.is_frozen(),
        "telemetry": tele,
        "next_seconds": max(0.0, nxt - now) if active else None,
        "next_time": datetime.fromtimestamp(nxt).strftime("%H:%M:%S") if active else None,
        "server_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def _apply_lock_settings(body: dict) -> bool:
    s = watch.load_settings()
    before = dict(s)
    changed = False
    if "enabled" in body:
        en = bool(body.get("enabled"))
        if bool(s.get("lock_enabled", False)) != en:
            s["lock_enabled"] = en
            changed = True
        if en and s.get("manual_target"):
            s["manual_target"] = ""
            changed = True
    if "target" in body:
        t = str(body.get("target") or "")
        if t in watch.LOCK_TARGET_KEYS:
            if s.get("lock_target") != t:
                s["lock_target"] = t
                changed = True
            if s.get("manual_target"):
                s["manual_target"] = ""
                changed = True
    if changed:
        if not watch.save_settings({k: v for k, v in s.items() if v != before.get(k)}):
            return False
        if watcher_alive():
            signal_tray(EVENT_SETTINGS)
    return changed


def _action_label(row):
    a = row.get("action") or ""
    if a == "switched":
        return "手动切换" if row.get("mode") == "manual" else "自动矫正"
    if a == "failed":
        return "切换失败"
    if a == "pending":
        return "未生效"
    return ""


# ---------------------------------------------------------------- 通用格式化

def fmt_sec(sec) -> str:
    sec = max(0, int(sec + 0.999))
    m, s = divmod(sec, 60)
    return f"{m} 分 {s} 秒" if m > 0 else f"{s} 秒"


def fmt_countdown(sec) -> str:
    """倒计时按分钟取整，避免秒级数字每秒跳动。"""
    sec = max(0.0, float(sec))
    if sec < 1:
        return "即将检测…"
    mins = max(1, int((sec + 59.0) // 60))
    return f"约 {mins} 分钟后"


def fmt_axis_rate(v) -> str:
    v = float(v or 0)
    if v >= 1048576:
        return f"{v / 1048576.0:.1f} MB/s"
    if v >= 1024:
        return f"{v / 1024.0:.0f} KB/s"
    return f"{v:.0f} B/s"


def _work_area():
    """返回 Windows 工作区（不含任务栏）的物理像素 (left, top, width, height)。"""
    if sys.platform != "win32":
        return None
    try:
        r = wt.RECT()
        if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(r), 0):
            w, h = r.right - r.left, r.bottom - r.top
            if w > 100 and h > 100:
                return r.left, r.top, w, h
    except Exception:
        pass
    return None


def _mix(c1, c2, t):
    """两个 #rrggbb 颜色按 t(0..1) 线性混合。"""
    try:
        t = max(0.0, min(1.0, float(t)))
        a = (int(c1[1:3], 16), int(c1[3:5], 16), int(c1[5:7], 16))
        b = (int(c2[1:3], 16), int(c2[3:5], 16), int(c2[5:7], 16))
        return "#%02x%02x%02x" % tuple(int(round(a[i] + (b[i] - a[i]) * t)) for i in range(3))
    except Exception:
        return c2


def shorten(text, n):
    s = str(text or "").strip()
    return s if len(s) <= n else s[: max(1, n - 1)].rstrip() + "…"


def tidy_desc(text):
    """折叠多余空格并去掉尾部连续重复的片段（ISP 英文名常被返回两次）。"""
    raw = " ".join(str(text or "").split())
    if not raw:
        return ""
    toks = raw.split(" ")
    changed = True
    while changed and len(toks) >= 2:
        changed = False
        for L in range(len(toks) // 2, 0, -1):
            if toks[-L:] == toks[-2 * L:-L]:
                del toks[-L:]
                changed = True
                break
    return " ".join(toks)


def split_desc(text):
    """拆成「中文位置」与「英文 ISP 名」两段，用于两行紧凑展示。"""
    raw = tidy_desc(text)
    if not raw:
        return "", ""
    toks = raw.split(" ")
    cn = [t for t in toks if re.search(r"[\u4e00-\u9fff]", t)]
    en = [t for t in toks if not re.search(r"[\u4e00-\u9fff]", t)]
    if cn:
        return " ".join(cn), " ".join(en).strip(" ·|/-")
    return raw, ""


def mask_iccid(value):
    s = str(value or "").strip()
    if len(s) <= 10:
        return s
    return s[:6] + " " + "•" * 8 + " " + s[-4:]


def fmt_bytes(n) -> str:
    n = float(n or 0)
    if n < 1024:
        return f"{int(n)} B"
    units = ["KB", "MB", "GB", "TB"]
    i = -1
    while n >= 1024 and i < len(units) - 1:
        n /= 1024.0
        i += 1
    prec = 0 if n >= 100 else (1 if n >= 10 else 2)
    return f"{n:.{prec}f} {units[i]}"


def fmt_duration(sec) -> str:
    sec = max(0, int(sec or 0))
    dd, rem = divmod(sec, 86400)
    hh, rem = divmod(rem, 3600)
    mm, ss = divmod(rem, 60)
    if dd > 0:
        return f"{dd} 天 {hh} 小时"
    if hh > 0:
        return f"{hh} 小时 {mm} 分"
    return f"{mm} 分 {ss} 秒"


def signal_text(db, pct=None) -> str:
    if db is None or db >= 0:
        return "无信号数据"
    if db >= -80:
        level = "强"
    elif db >= -90:
        level = "良"
    elif db >= -100:
        level = "中"
    else:
        level = "弱"
    s = f"{level} · {int(db)} dBm"
    if pct is not None:
        s += f" · {pct}%"
    return s


def _write_csv(path: str, rows, header) -> None:
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(header)
        for r in rows:
            w.writerow(r)


# ---------------------------------------------------------------- Apple 风格小部件

def _round_rect(canvas, x1, y1, x2, y2, r, **kw):
    # Rasterize just the corners for large cards. Text stays native at screen DPI.
    width, height = max(1,sp(x2-x1)),max(1,sp(y2-y1))
    radius = max(1,min(sp(r),width//2,height//2))
    k = 4
    stroke = sp(kw.get("width",1)) if kw.get("outline") else 0
    edge = min(radius+3, width//2, height//2)
    def tile(w,h):
        im = Image.new("RGBA",(w*k,h*k))
        ImageDraw.Draw(im).rounded_rectangle((0,0,w*k-1,h*k-1),radius*k,
            fill=kw.get("fill") or None,outline=kw.get("outline") or None,width=stroke*k)
        return im.resize((w,h),Image.Resampling.LANCZOS)
    if height>sp(60) and edge>0:
        # Nine-slice border so resizing doesn't supersample the whole window.
        side=edge*2+1
        patch=tile(side,side)
        img=Image.new("RGBA",(width,height),kw.get("fill") or None)
        for i in range(3):
            for j in range(3):
                if i==j==1: continue
                sx,sy=(0,edge,edge+1)[i],(0,edge,edge+1)[j]
                dx,dy=(0,edge,width-edge)[i],(0,edge,height-edge)[j]
                dw,dh=(edge,width-2*edge,edge)[i],(edge,height-2*edge,edge)[j]
                if dw and dh:
                    part=patch.crop((sx,sy,sx+(1 if i==1 else edge),sy+(1 if j==1 else edge)))
                    img.paste(part.resize((dw,dh),Image.Resampling.NEAREST),(dx,dy))
    else:
        img=tile(width,height)
    photo=ImageTk.PhotoImage(img,master=canvas)
    if not hasattr(canvas,"_layers"):
        canvas._layers={}
    key=canvas.create_image(x1,y1,image=photo,anchor="nw",tags=kw.get("tags",()))
    canvas._layers[key]=photo
    return key


class PlotLayer:
    """Supersample the plot in device pixels; leave the labels to Tk."""
    def __init__(self, canvas):
        self.canvas = canvas
        self.size = (canvas.winfo_width(), canvas.winfo_height())
        w, h = self.size
        self.k = 4 if w*h < 500000 else 3
        self.scale = SCALE * self.k
        self.image = Image.new("RGB", (w*self.k,h*self.k), CARD)
        self.pen = ImageDraw.Draw(self.image)

    def points(self, coords):
        return [round(v*self.scale) for v in coords]

    def create_polygon(self, *coords, fill, **kw):
        self.pen.polygon(self.points(coords), fill)

    def create_line(self, *coords, fill, width=1, dash=None, **kw):
        pts = self.points(coords)
        weight = max(1,round(self.scale*width))
        if dash:
            x,y,end,_ = pts
            length, gap = self.points(dash)
            for start in range(x,end,length+gap):
                self.pen.line((start,y,min(start+length,end),y),fill,weight)
        else:
            self.pen.line(pts,fill,weight,joint="curve")
            if width > 1:
                r = weight//2
                for x,y in (pts[:2],pts[-2:]):
                    self.pen.ellipse((x-r,y-r,x+r,y+r),fill)

    def create_oval(self, *coords, fill, outline="", width=1):
        self.pen.ellipse(self.points(coords),fill,outline or None,round(width*self.scale))

    def finish(self):
        c = self.canvas
        photo = ImageTk.PhotoImage(self.image.resize(self.size,Image.Resampling.LANCZOS),master=c)
        item = c.create_image(0,0,image=photo,anchor="nw")
        c.tag_lower(item)
        c._plot = photo


class LiveLabel(tk.Label):
    """Keep a changing reading from invalidating neighboring text."""
    def configure(self, cnf=None, **kw):
        if cnf is None and kw:
            kw={k:v for k,v in kw.items() if str(self.cget(k))!=str(v)}
            if not kw:
                return
        return super().configure(cnf,**kw)


def _sync(var,value):
    if var.get()!=value:
        var.set(value)


def _canvas_bg(widget, default=BG):
    try:
        return widget.cget("bg")
    except Exception:
        return default


def _reset_frame_height(frame):
    """Tk 移除最后一个子节点后不会立即重算 Frame 请求高度；用临时 1px 子节点触发回收。"""
    try:
        if frame.pack_slaves():
            return
        tmp = tk.Frame(frame, bg=_canvas_bg(frame), height=1, width=1)
        tmp.pack()
        frame.update_idletasks()
        tmp.destroy()
        frame.update_idletasks()
    except Exception:
        pass


class Tooltip:
    """轻量悬停提示：用于被截断的说明文字、技术字段与完整 ICCID。"""

    def __init__(self, widget, text_fn, delay=420):
        self.widget = widget
        self.text_fn = text_fn
        self.delay = delay
        self._job = None
        self._win = None
        self._shown = ""
        self._last_event = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")
        widget.bind("<Motion>", self._motion, add="+")

    def _text(self):
        try:
            return str(self.text_fn(self._last_event) or "")
        except TypeError:
            try:
                return str(self.text_fn() or "")
            except Exception:
                return ""
        except Exception:
            return ""

    def _cancel(self):
        if self._job is not None:
            try:
                self.widget.after_cancel(self._job)
            except Exception:
                pass
            self._job = None

    def _schedule(self, e=None):
        self._last_event = e
        self._cancel()
        try:
            self._job = self.widget.after(self.delay, self._show)
        except Exception:
            pass

    def _motion(self, e=None):
        self._last_event = e
        if self._win is not None:
            try:
                if self._win.winfo_exists():
                    if self._text() != self._shown:
                        self._hide()
                        self._schedule(e)
                    else:
                        self._move(e)
                    return
            except Exception:
                pass
            self._win = None
        self._schedule(e)

    def _move(self, e=None):
        try:
            if self._win is None or not self._win.winfo_exists():
                return
            sw = self.widget.winfo_screenwidth()
            x = self.widget.winfo_rootx() + sp(10)
            y = self.widget.winfo_rooty() + self.widget.winfo_height() + sp(6)
            if e is not None:
                x, y = e.x_root + sp(12), e.y_root + sp(16)
            if x + self._win.winfo_width() > sw - sp(10):
                x = max(sp(10), sw - self._win.winfo_width() - sp(10))
            self._win.geometry(f"+{int(x)}+{int(y)}")
        except Exception:
            pass

    def _show(self):
        self._job = None
        txt = self._text()
        if not txt or not self.widget.winfo_exists():
            return
        try:
            if self._win is not None:
                try:
                    self._win.destroy()
                except Exception:
                    pass
            win = tk.Toplevel(self.widget)
            win.overrideredirect(True)
            win.configure(bg="#2c2c2e")
            try:
                win.attributes("-topmost", True)
            except Exception:
                pass
            lbl = tk.Label(win, text=txt, bg="#2c2c2e", fg="#ffffff", font=(FAMILY, 9),
                           justify="left", padx=sp(10), pady=sp(6), wraplength=sp(380))
            lbl.pack()
            self._win = win
            self._shown = txt
            self._move(self._last_event)
        except Exception:
            self._win = None

    def _hide(self, _e=None):
        self._cancel()
        try:
            if self._win is not None and self._win.winfo_exists():
                self._win.destroy()
        except Exception:
            pass
        self._win = None
        self._shown = ""


class Card(tk.Canvas):
    """让 Tk 按内容分配卡片空间，背景随最终尺寸绘制。"""

    def __init__(self, master, outer=BG, fill=CARD, border=BORDER, radius=16, pad=8, shadow=False):
        super().__init__(master, bg=outer, highlightthickness=0, bd=0, width=1, height=1)
        self._fill, self._border, self._radius, self._pad, self._shadow = fill, border, radius, pad, shadow
        self.body = tk.Frame(self, bg=fill)
        # 子控件参与布局，首帧即可获得所需高度。同一行的卡片由 grid 自动等高。
        self.body.pack(fill="both", expand=True, padx=pad, pady=pad)
        self._paint_job = None
        self._painted_size = None
        self.bind("<Configure>", self._request_redraw)

    def _request_redraw(self, event):
        if self._paint_job is not None:
            return
        if (self.winfo_width(), self.winfo_height()) != self._painted_size:
            self._paint_job = self.after_idle(self._redraw)

    def _redraw(self):
        self._paint_job = None
        w, h = self.winfo_width(), self.winfo_height()
        if min(w, h) <= 2 or self._painted_size == (w, h):
            return
        self.delete("bgshape")
        self._draw_background(w, h)
        self._painted_size = (w, h)

    def _draw_background(self, w, h):
        # 仅四角需要抗锯齿。直边和填充由 Canvas 绘制，窗口变宽时复用原来的角。
        radius = min(sp(self._radius), w // 2, h // 2)
        edge = min(radius + 3, w // 2, h // 2)
        stroke = sp(1) if self._border else 0
        shadow = sp(1) if self._shadow else 0
        top = self.winfo_toplevel()
        if not hasattr(top, "_card_corners"):
            top._card_corners = {}
        cache = top._card_corners
        key = (radius, edge, self._fill, self._border, stroke, shadow)
        if key not in cache:
            side = edge * 2
            k = 4
            image = Image.new("RGBA", (side*k, side*k))
            pen = ImageDraw.Draw(image)
            if shadow:
                pen.rounded_rectangle((0, shadow*k, side*k-1, side*k-1), radius*k, fill="#ececf2")
            pen.rounded_rectangle((0, 0, side*k-1, (side-shadow)*k-1), radius*k, fill=self._fill,
                                  outline=self._border or None, width=stroke*k)
            image = image.resize((side, side), Image.Resampling.LANCZOS)
            cache[key] = tuple(ImageTk.PhotoImage(image.crop((x, y, x+edge, y+edge)), master=top)
                               for y in (0, edge) for x in (0, edge))

        def rect(x1, y1, x2, y2, color):
            self.create_rectangle(x1/SCALE, y1/SCALE, x2/SCALE, y2/SCALE,
                                  fill=color, outline="", tags="bgshape")

        rect(edge, 0, w-edge, h-shadow, self._border or self._fill)
        rect(0, edge, w, h-edge, self._border or self._fill)
        if stroke:
            rect(edge, stroke, w-edge, h-shadow-stroke, self._fill)
            rect(stroke, edge, w-stroke, h-edge, self._fill)
        if shadow:
            rect(edge, h-shadow, w-edge, h, "#ececf2")
        for pos, photo in zip(((0, 0), (w-edge, 0), (0, h-edge), (w-edge, h-edge)), cache[key]):
            self.create_image(pos[0]/SCALE, pos[1]/SCALE, image=photo, anchor="nw", tags="bgshape")


class Pill(tk.Canvas):
    """胶囊徽章 / 状态胶囊（可带圆点）。"""

    def __init__(self, master, text="", bg="#f0f0f3", fg="#55555c", outer=CARD, family=FAMILY,
                 size=9, padx=11, height=24, dot=None, bold=False):
        super().__init__(master, bg=outer, highlightthickness=0, bd=0, width=10, height=height)
        self._font = (family, size, "bold" if bold else "normal")
        self._padx, self._h = padx, height
        self._text, self._bg, self._fg, self._dot = str(text), bg, fg, dot
        self._cw = 10
        self._fit()

    def _fit(self):
        try:
            f = tkfont.Font(family=self._font[0], size=self._font[1],
                            weight=("bold" if self._font[2] == "bold" else "normal"))
            tw = f.measure(self._text) / SCALE
        except Exception:
            tw = len(self._text) * 9
        extra = 12 if self._dot else 0
        w = int(round(tw + 2 * self._padx + extra))
        self._cw = w
        try:
            tk.Canvas.configure(self, width=max(1, sp(w)))
        except Exception:
            pass
        self._paint()

    def _paint(self):
        try:
            w, h = self._cw, self._h
            self.delete("all")
            self._layers = {}
            _round_rect(self, 0.5, 0.5, w - 0.5, h - 0.5, h / 2.0, fill=self._bg, outline="")
            x = self._padx
            if self._dot:
                cy = h / 2.0
                self.create_oval(x - 1, cy - 3.5, x + 6, cy + 3.5, fill=self._dot, outline="")
                x += 12
            self.create_text(x, h / 2.0, text=self._text, anchor="w", fill=self._fg, font=self._font)
        except Exception:
            pass

    def set(self, text=None, bg=None, fg=None, dot=None):
        if text is not None:
            self._text = str(text)
        if bg is not None:
            self._bg = bg
        if fg is not None:
            self._fg = fg
        if dot is not None:
            self._dot = dot
        signature = (self._text,self._bg,self._fg,self._dot)
        if signature != getattr(self,"_last",None):
            self._last = signature
            self._fit()

    def configure(self, **kw):
        handled = {}
        for k in ("text", "bg", "fg", "dot"):
            if k in kw:
                handled[k] = kw.pop(k)
        if handled:
            self.set(handled.get("text"), handled.get("bg"), handled.get("fg"), handled.get("dot"))
        if kw:
            return super().configure(**kw)


class PillButton(tk.Canvas):
    """圆角胶囊按钮。兼容 configure(state=.../text=...)、cget('state')。"""

    _KINDS = {
        "primary": dict(fill=PRIMARY, fg="#ffffff", hover="#0077ed", border="", radius=10, h=34, padx=18,
                        size=10, bold=True, dis_fill="#aacdf5"),
        "secondary": dict(fill="#ffffff", fg=TEXT, hover="#f2f5fa", border="#c9d6e6", radius=10, h=34, padx=15,
                          size=10, bold=False, dis_fill="#ffffff"),
        "net": dict(fill="#ffffff", fg=TEXT, hover="#f2f5fa", border="#c9d6e6", radius=10, h=34, padx=12,
                    size=10, bold=False, dis_fill="#ffffff"),
        "gray": dict(fill="#f0f0f3", fg=TEXT, hover="#dce4ef", border="", radius=10, h=34, padx=14,
                     size=10, bold=False, dis_fill="#f7f7f9"),
        "ghost": dict(fill="#f0f0f3", fg=TEXT, hover="#dce4ef", border="", radius=10, h=34, padx=14,
                      size=10, bold=False, dis_fill="#f7f7f9"),
        "tint": dict(fill="#e8f2ff", fg="#1058ba", hover="#d8e9ff", border="", radius=8, h=28, padx=12,
                     size=9, bold=False, dis_fill="#f0f0f3"),
        "tiny": dict(fill="#f0f0f3", fg="#55555c", hover="#e4e4e9", border="", radius=8, h=28, padx=11,
                     size=9, bold=False, dis_fill="#f2f5fa"),
        "warn": dict(fill="#fff1db", fg="#a05a00", hover="#ffe6c2", border="#ffd9a8", radius=9, h=30, padx=12,
                     size=9, bold=True, dis_fill="#fff7eb"),
    }

    def __init__(self, master, text, command=None, kind="ghost", width=None, outer=None, family=FAMILY):
        st = self._KINDS.get(kind, self._KINDS["ghost"])
        self._kind, self._family, self._text, self._command = kind, family, str(text), command
        self._state, self._hover, self._explicit_w = "normal", False, width
        self._focused = False
        self._h = st["h"]
        self._cw = 10
        super().__init__(master, bg=_canvas_bg(master) if outer is None else outer,
                         highlightthickness=0, bd=0, width=10, height=self._h, takefocus=1)
        self.bind("<Button-1>", self._click)
        self.bind("<Enter>", self._enter)
        self.bind("<Leave>", self._leave)
        self.bind("<FocusIn>", self._focus_in)
        self.bind("<FocusOut>", self._focus_out)
        for seq in ("<Return>", "<space>", "<KP_Enter>"):
            self.bind(seq, self._key)
        self._measure()

    def _focus_in(self, _e=None):
        self._focused = True
        self._paint()

    def _focus_out(self, _e=None):
        self._focused = False
        self._paint()

    def _key(self, _e=None):
        if self._state == "normal":
            self._click()
        return "break"

    def _measure(self):
        st = self._KINDS.get(self._kind, self._KINDS["ghost"])
        try:
            f = tkfont.Font(family=self._family, size=st["size"], weight=("bold" if st["bold"] else "normal"))
            tw = f.measure(self._text) / SCALE
        except Exception:
            tw = len(self._text) * 12
        w = int(round(self._explicit_w or (tw + 2 * st["padx"])))
        self._cw = w
        try:
            tk.Canvas.configure(self, width=max(1, sp(w)))
        except Exception:
            pass
        self._paint()

    def _paint(self):
        try:
            w, h = self._cw, self._h
            st = self._KINDS.get(self._kind, self._KINDS["ghost"])
            fill, fg, border = st["fill"], st["fg"], st["border"]
            if self._state != "normal":
                fill, fg = st.get("dis_fill", "#f0f0f3"), "#a1a1a6"
                border = border or ""
            elif self._hover:
                fill = st["hover"]
            self.delete("all")
            self._layers = {}
            _round_rect(self, 0.5, 0.5, w - 0.5, h - 0.5, st["radius"], fill=fill, outline=border, width=1)
            if self._focused and self._state == "normal":
                _round_rect(self, 2.0, 2.0, w - 2.0, h - 2.0, max(3, st["radius"] - 2),
                            fill="", outline=PRIMARY, width=2)
            self.create_text(w / 2.0, h / 2.0, text=self._text, fill=fg,
                             font=(self._family, st["size"], "bold" if st["bold"] else "normal"))
        except Exception:
            pass

    def _click(self, _e=None):
        if self._state == "normal" and self._command is not None:
            try:
                self._command()
            except Exception:
                pass

    def _enter(self, _e=None):
        self._hover = True
        if self._state == "normal":
            self.configure(cursor="hand2")
        self._paint()

    def _leave(self, _e=None):
        self._hover = False
        self.configure(cursor="arrow" if self._state != "normal" else "hand2")
        self._paint()

    def configure(self, **kw):
        touched = False
        if "state" in kw:
            self._state = kw.pop("state")
            touched = True
            try:
                super().configure(cursor="hand2" if self._state == "normal" else "arrow")
            except Exception:
                pass
        if "text" in kw:
            t = kw.pop("text")
            if t is not None and str(t) != self._text:
                self._text = str(t)
                self._measure()
        if "command" in kw:
            self._command = kw.pop("command")
        if "cursor" in kw:
            kw.pop("cursor")
            touched = True
            self._paint()
        elif touched:
            self._paint()
        if kw:
            return super().configure(**kw)

    def cget(self, key):
        if key == "state":
            return self._state
        if key == "text":
            return self._text
        return super().cget(key)


class ToggleSwitch(tk.Canvas):
    """iOS 风格开关，绑定 BooleanVar，带 150ms 缓动与键盘操作。"""

    def __init__(self, master, variable, command=None, outer=None, width=44, height=24):
        super().__init__(master, bg=_canvas_bg(master) if outer is None else outer,
                         highlightthickness=0, bd=0, width=width, height=height, takefocus=1)
        self.var = variable
        self.command = command
        self._cw, self._h = width, height
        self._hover = False
        self._focused = False
        self._anim = None
        try:
            self._pos = 1.0 if bool(variable.get()) else 0.0
        except Exception:
            self._pos = 0.0
        self.bind("<Button-1>", self._toggle)
        self.bind("<Enter>", lambda _e: self._set_hover(True))
        self.bind("<Leave>", lambda _e: self._set_hover(False))
        self.bind("<FocusIn>", self._focus_in)
        self.bind("<FocusOut>", self._focus_out)
        for seq in ("<Return>", "<space>", "<KP_Enter>"):
            self.bind(seq, self._key)
        try:
            variable.trace_add("write", lambda *_a: self._on_var())
        except Exception:
            pass
        try:
            self.configure(cursor="hand2")
        except Exception:
            pass
        self._paint()

    def _set_hover(self, on):
        self._hover = on
        self._paint()

    def _focus_in(self, _e=None):
        self._focused = True
        self._paint()

    def _focus_out(self, _e=None):
        self._focused = False
        self._paint()

    def _key(self, _e=None):
        self._toggle()
        return "break"

    def _on_var(self):
        try:
            target = 1.0 if bool(self.var.get()) else 0.0
        except Exception:
            return
        if abs(target - self._pos) < 0.002 and self._anim is None:
            return
        if getattr(self.winfo_toplevel(), "_presenting", False):
            if self._anim is not None:
                self.after_cancel(self._anim)
                self._anim = None
            self._pos = target
            self._paint()
            return
        self._animate(target)

    def _animate(self, target):
        if self._anim is not None:
            try:
                self.after_cancel(self._anim)
            except Exception:
                pass
            self._anim = None
        start, steps, delay = self._pos, 7, 14

        def step(k):
            self._anim = None
            try:
                if not self.winfo_exists():
                    return
                t = k / float(steps)
                e = 1.0 - (1.0 - t) ** 3  # ease-out cubic
                self._pos = start + (target - start) * e
                self._paint()
                if k < steps:
                    self._anim = self.after(delay, lambda: step(k + 1))
            except Exception:
                pass

        self._anim = self.after(delay, lambda: step(1))

    def _toggle(self, _e=None):
        try:
            self.var.set(not bool(self.var.get()))
        except Exception:
            return
        if self.command is not None:
            try:
                self.command()
            except Exception:
                pass

    def _paint(self):
        w,h=sp(self._cw),sp(self._h)
        p=max(0,min(1,self._pos))
        k=5
        frame=Image.new("RGB",(w*k,h*k),self.cget("bg"))
        pen=ImageDraw.Draw(frame)
        off="#a7b7cc" if self._hover else "#becbdc"
        inset=sp(2)*k
        if self._focused:
            pen.rounded_rectangle((0,0,w*k-1,h*k-1),h*k//2,outline=PRIMARY,width=max(1,sp(1))*k)
        else:
            inset=0
        pen.rounded_rectangle((inset,inset,w*k-1-inset,h*k-1-inset),h*k//2-inset,
                              fill=_mix(off,"#0866df" if self._hover else PRIMARY,p))
        gap=round(2.6*SCALE*k)+inset
        x=round((w-h)*k*p)+gap
        size=h*k-2*gap-1
        pen.ellipse((x,gap+k,x+size,gap+size+k),fill=_mix("#92a6c0","#0f51ad",p))
        pen.ellipse((x,gap,x+size,gap+size),fill="white")
        pic=ImageTk.PhotoImage(frame.resize((w,h),Image.Resampling.LANCZOS),master=self)
        if hasattr(self,"_track"):
            self.itemconfigure(self._track,image=pic)
        else:
            self._track=self.create_image(0,0,anchor="nw",image=pic)
        self._picture=pic


class Dropdown(tk.Canvas):
    """胶囊风下拉选择器，绑定 StringVar。"""

    def __init__(self, master, variable, values, command=None, outer=None, family=FAMILY,
                 width=124, height=34, size=10):
        super().__init__(master, bg=_canvas_bg(master) if outer is None else outer,
                         highlightthickness=0, bd=0, width=width, height=height, takefocus=1)
        self.var = variable
        self.values = list(values)
        self.command = command
        self._tfamily, self._tsize = family, size
        self._cw, self._h, self._hover = width, height, False
        self._enabled = True
        self._focused = False
        self.bind("<Button-1>", self._open)
        self.bind("<Enter>", lambda _e: self._set_hover(True))
        self.bind("<Leave>", lambda _e: self._set_hover(False))
        self.bind("<FocusIn>", self._focus_in)
        self.bind("<FocusOut>", self._focus_out)
        for seq in ("<Return>", "<space>", "<KP_Enter>"):
            self.bind(seq, self._key)
        try:
            variable.trace_add("write", lambda *_a: self._paint())
        except Exception:
            pass
        try:
            self.configure(cursor="hand2")
        except Exception:
            pass
        self._paint()

    def _focus_in(self, _e=None):
        self._focused = True
        self._paint()

    def _focus_out(self, _e=None):
        self._focused = False
        self._paint()

    def _key(self, _e=None):
        if self._enabled:
            self._open()
        return "break"

    def set_enabled(self, on):
        if self._enabled == bool(on):
            return
        self._enabled = bool(on)
        try:
            self.configure(cursor="hand2" if self._enabled else "arrow")
        except Exception:
            pass
        self._paint()

    def _set_hover(self, on):
        self._hover = on
        self._paint()

    def _paint(self):
        try:
            w, h = self._cw, self._h
            self.delete("all")
            self._layers = {}
            fill = "#fbfbfd" if (self._hover and self._enabled) else "#ffffff"
            border = "#b6b6bd" if (self._hover and self._enabled) else "#c9d6e6"
            if not self._enabled:
                fill, border = "#f7f7f9", SUB_BORDER
            _round_rect(self, 0.5, 0.5, w - 0.5, h - 0.5, 9, fill=fill, outline=border, width=1)
            if self._focused:
                _round_rect(self, 1.5, 1.5, w - 1.5, h - 1.5, 8, fill="", outline=PRIMARY, width=2)
            txt = str(self.var.get() or "").removeprefix("切换到")
            self.create_text(12, h / 2.0, text=txt, anchor="w", fill=TEXT if self._enabled else "#a1a1a6",
                             font=(self._tfamily, self._tsize))
            cx, cy = w - 17, h / 2.0
            self.create_line(cx - 4, cy - 1.8, cx, cy + 2.2, cx + 4, cy - 1.8,
                             fill="#86868b" if self._enabled else "#c2c2c7", width=1.5,
                             capstyle=tk.ROUND, joinstyle=tk.ROUND)
        except Exception:
            pass

    def _open(self, _e=None):
        if not self._enabled or getattr(self, "_popup", None):
            return
        root = self.winfo_toplevel()
        pop = self._popup = tk.Toplevel(root)
        pop.withdraw()
        pop.overrideredirect(True)
        pop.transient(root)
        pop.configure(bg="#cdd9e8")
        current = self.var.get()
        if self.values[0].startswith("切换"):
            current = "切换到" + current
        idx = self.values.index(current) if current in self.values else 0
        times = self.values[0].startswith("每 ")
        manual = self.values[0].startswith("切换")
        pane = tk.Frame(pop, bg=CARD)
        pane.pack(fill="both", expand=True, padx=1, pady=1)
        heading = "巡检频率" if times else ("手动切卡" if manual else "锁定目标")
        tk.Label(pane,text=heading, font=(self._tfamily,10,"bold"),fg=TEXT,bg=CARD).pack(anchor="w",padx=14,pady=(10,6))
        rows = []
        def close(event=None):
            if self._popup is not pop:
                return
            self._popup = None
            pop.grab_release()
            pop.destroy()
            if self.winfo_exists():
                self.focus_set()

        def choose(i):
            value = self.values[i]
            close()
            if manual and self._enabled:
                self.command(value.removeprefix("切换到"))
            elif value != self.var.get() and self._enabled:
                self.var.set(value)
                if self.command:
                    self.after_idle(self.command)

        def highlight(i):
            nonlocal idx
            idx = i % len(rows)
            for j,(row,title,mark) in enumerate(rows):
                selected = self.values[j] == current
                bg = "#e5f0ff" if j == idx else ("#f0f6ff" if selected else CARD)
                for el in (row,*row.winfo_children()):
                    el.configure(bg=bg)
                title.configure(fg=PRIMARY_D if selected else TEXT)
                mark.configure(text="✓" if selected else ("›" if j==idx else ""))

        for i,val in enumerate(self.values):
            row = tk.Frame(pane, bg=CARD, cursor="hand2")
            row.pack(fill="x",padx=6,pady=1)
            mark=tk.Label(row,width=2,bg=CARD,fg=PRIMARY,font=("Segoe UI",12,"bold"))
            mark.pack(side="right",padx=(4,8))
            subtitle = "" if times else ("本地卡","本地卡","云卡")[i]
            color = PRIMARY
            n=sp(20)
            if times:
                pic = Image.new("RGBA",(4*n,4*n))
                pen=ImageDraw.Draw(pic)
                pen.ellipse((6,6,4*n-6,4*n-6),outline=color,width=max(4,n//4))
                pen.line((2*n,n,2*n,2*n,round(2.7*n),round(2.4*n)),fill=color,width=max(4,n//4))
            else:
                try:
                    raw=(watch.RESOURCE_DIR/"icons"/(TARGET_KEYS[i]+".rgba")).read_bytes()
                    pic=Image.frombytes("RGBA",(32,32),raw)
                except (OSError,ValueError):
                    pic=Image.open(watch.RESOURCE_DIR/"shortcut.png")
            badge=tk.Label(row,bg=CARD,bd=0)
            badge.art=ImageTk.PhotoImage(pic.resize((n,n),Image.Resampling.LANCZOS),master=row)
            badge.configure(image=badge.art)
            badge.pack(side="left",padx=(10,8))
            title=tk.Label(row,text=val.removeprefix("切换到"),bg=CARD,font=(self._tfamily,10))
            title.pack(side="left",pady=8)
            if subtitle:
                tk.Label(row,text=subtitle,bg=CARD,fg=FAINT,font=(self._tfamily,9)).pack(side="left",padx=(9,0))
            rows.append((row,title,mark))
            for w in (row,*row.winfo_children()):
                w.bind("<Enter>", lambda e,i=i:highlight(i))
                w.bind("<Button-1>",lambda e,i=i:choose(i))
        tk.Frame(pane,height=5,bg=CARD).pack()
        highlight(idx)
        pop.bind("<Escape>",close)
        pop.bind("<Tab>",close)
        pop.bind("<Up>",lambda e:highlight(idx-1))
        pop.bind("<Down>",lambda e:highlight(idx+1))
        for key in ("<Return>","<KP_Enter>","<space>"):
            pop.bind(key,lambda e:choose(idx))
        def outside(e):
            if self._popup is pop and not (pop.winfo_rootx() <= e.x_root < pop.winfo_rootx()+pop.winfo_width()
                    and pop.winfo_rooty() <= e.y_root < pop.winfo_rooty()+pop.winfo_height()):
                close()
        pop.bind("<ButtonPress>",outside)
        pop.bind("<MouseWheel>",lambda e:"break")
        pop.bind("<FocusOut>",lambda e:close() if e.widget is pop else None)
        pop.update_idletasks()
        w=max(pop.winfo_reqwidth(),sp(180 if times else 226))
        h=pop.winfo_reqheight()
        x=self.winfo_rootx()+self.winfo_width()-w
        y=self.winfo_rooty()+self.winfo_height()+sp(5)
        left,top,ww,hh=_work_area() or (0,0,self.winfo_screenwidth(),self.winfo_screenheight())
        if y+h>top+hh:
            y=self.winfo_rooty()-h-sp(5)
        x=max(left,min(x,left+ww-w))
        pop.geometry(f"{w}x{h}+{x}+{max(y,top)}")
        try:
            frame=ctypes.windll.user32.GetParent(pop.winfo_id())
            ctypes.windll.dwmapi.DwmSetWindowAttribute(frame,33,ctypes.byref(ctypes.c_int(2)),4)
        except (OSError,AttributeError):
            pass
        pop.deiconify()
        pop.lift()
        pop.grab_set()
        pop.focus_force()


class Segmented(tk.Canvas):
    """分段标签栏（网络状态 / 延迟与流量 / 事件与记录），选中块带 150ms 滑动缓动。"""

    def __init__(self, master, labels, command=None, outer=None, family=FAMILY, seg_width=118, height=36):
        self.labels = list(labels)
        self.command = command
        self._seg_w, self._h = seg_width, height
        self._idx = 0
        self._pos = 0.0
        self._anim = None
        self._focused = False
        self._family = family
        w = seg_width * len(self.labels) + 6
        super().__init__(master, bg=_canvas_bg(master) if outer is None else outer,
                         highlightthickness=0, bd=0, width=w, height=height, takefocus=1)
        self._cw = w
        self.bind("<Button-1>", self._click)
        self.bind("<FocusIn>", self._focus_in)
        self.bind("<FocusOut>", self._focus_out)
        self.bind("<Left>", lambda _e: (self.select(self._idx - 1), "break")[1])
        self.bind("<Right>", lambda _e: (self.select(self._idx + 1), "break")[1])
        self.bind("<Home>", lambda _e: (self.select(0), "break")[1])
        self.bind("<End>", lambda _e: (self.select(len(self.labels) - 1), "break")[1])
        try:
            self.configure(cursor="hand2")
        except Exception:
            pass
        self._paint()

    def _focus_in(self, _e=None):
        self._focused = True
        self._paint()

    def _focus_out(self, _e=None):
        self._focused = False
        self._paint()

    def _set_index_now(self, idx):
        idx = max(0, min(len(self.labels) - 1, int(idx)))
        self._idx = idx
        self._pos = float(idx)
        self._paint()

    def _paint(self):
        if not hasattr(self, "_thumb"):
            w,h = self._cw,self._h
            self._rail = _round_rect(self,0.5,0.5,w-0.5,h-0.5,9,fill="#e2e9f3",outline="#d9e2ef")
            self._thumb = _round_rect(self,3,3,self._seg_w+2,h-3,7,fill=CARD,outline="#dcdce2")
            self._outline = _round_rect(self,1,1,w-1,h-1,8,fill="",outline=PRIMARY,width=2)
            self._titles = [
                self.create_text(3+(i+0.5)*self._seg_w,h/2,text=label)
                for i,label in enumerate(self.labels)]
        self.itemconfigure(self._outline,state="normal" if self._focused else "hidden")
        for i,item in enumerate(self._titles):
            active = i == self._idx
            self.itemconfigure(item,fill=PRIMARY_D if active else MUTED,
                               font=(self._family,10,"bold" if active else "normal"))
        self.coords(self._thumb,sp(3+self._pos*self._seg_w),sp(3))

    def _animate(self, old, new):
        if self._anim is not None:
            self.after_cancel(self._anim)
        start = time.perf_counter()
        origin = self._pos
        self._paint()
        def frame():
            t = min(1.,(time.perf_counter()-start)/0.15)
            self._pos = origin+(new-origin)*(1-(1-t)**3)
            self.coords(self._thumb,sp(3+self._pos*self._seg_w),sp(3))
            self._anim = self.after(12,frame) if t < 1 else None
        frame()

    def select(self, idx):
        idx = max(0, min(len(self.labels) - 1, int(idx)))
        if idx == self._idx:
            return
        old = self._idx
        self._idx = idx
        self._animate(float(old), float(idx))
        if self.command is not None:
            try:
                self.command(idx)
            except Exception:
                pass

    def _click(self, e):
        idx = int((e.x / SCALE - 3) // self._seg_w)
        self.select(idx)


# ---------------------------------------------------------------- 窗口

class PanelApp:
    def __init__(self, root, managed: bool = False):
        from tkinter import ttk, messagebox, filedialog

        global SCALE
        _enable_dpi_awareness()
        try:
            SCALE = _query_scale()
            try:
                dpi = ctypes.windll.user32.GetDpiForWindow(root.winfo_id())
                if dpi:
                    SCALE = dpi / 96
            except AttributeError:
                pass
        except Exception:
            SCALE = 1.0
        _install_scale_hooks()
        try:
            root.tk.call("tk", "scaling", SCALE * 96.0 / 72.0)
        except Exception:
            pass

        self.tk = tk
        self.ttk = ttk
        self.messagebox = messagebox
        self.filedialog = filedialog
        self.root = root
        self.managed = managed
        self.family = FAMILY
        try:
            fams = set(tkfont.families())
            if self.family not in fams:
                self.family = "Microsoft YaHei" if "Microsoft YaHei" in fams else "Segoe UI"
        except Exception:
            pass

        self.latest = None
        self.seq = 0
        self.lock = threading.Lock()
        self.ui_queue = queue.Queue()
        self.busy = False
        self.deadline = 0.0
        self._closing = False
        self._visible = threading.Event()
        self._visible.set()
        self._show_event = _kernel32.CreateEventW(None, False, False, watch.PANEL_SHOW)
        self._rendered_seq = -1
        self._sig_timeline = None
        self._sig_history = None
        self._ui_hold_until = 0.0
        self._scrolls = []
        self._prev_live = None
        self._live_speed = {"up": 0.0, "down": 0.0}
        self._lat_data = []
        self._sp_data = []
        self._sp_normal = False
        self._bh_data = []
        self._bh_normal = False
        self._hint_job = None
        self._iccid_full = ""
        self._iccid_shown = False
        self._hero_desc_full = ""
        self._hist_full = {}
        self._clients_full = ""
        self._ready = False
        self._frame_id = 0
        self.root._presenting = False
        self._alpha = root.attributes("-alpha")
        self._begin_frame()
        threading.Thread(target=self._state_loop, daemon=True, name="mifi-ui-state").start()

        root.title(WINDOW_TITLE)
        prefs = self._load_prefs()
        wa = _work_area()
        if wa:
            awx, awy, aww, ahh = wa
        else:
            sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
            awx, awy, aww, ahh = 0, 0, sw, sh
        max_w = max(sp(720), aww - sp(16))
        max_h = max(sp(480), ahh - sp(48))
        min_w = max(sp(640), min(sp(1120), max_w))
        min_h = max(sp(480), min(sp(720), max_h))
        w = max(min_w, min(sp(1160), max_w))
        h = max(min_h, min(sp(820), max_h))
        x = awx + max(0, (aww - w) // 2)
        y = awy + max(0, (ahh - h) // 2 - sp(8))
        try:
            if isinstance(prefs, dict) and prefs.get("w") and prefs.get("h"):
                w = max(min_w, min(max_w, sp(prefs["w"])))
                h = max(min_h, min(max_h, sp(prefs["h"])))
            if isinstance(prefs, dict) and prefs.get("x") is not None and prefs.get("y") is not None:
                x, y = sp(prefs["x"]), sp(prefs["y"])
        except Exception:
            pass
        x = max(awx, min(int(x), awx + max(0, aww - w)))
        y = max(awy, min(int(y), awy + max(0, ahh - h - sp(40))))
        root.geometry(f"{int(w)}x{int(h)}+{int(x)}+{int(y)}")
        root.minsize(int(min_w), int(min_h))
        root.configure(bg=BG)
        self._set_window_icon()
        root.protocol("WM_DELETE_WINDOW", self._hide if managed and self._show_event else self.close)
        if self._show_event:
            root.bind("<<MiFiRestore>>", self._restore)
            if managed:
                root.bind("<Unmap>", self._on_unmap, add="+")
        root.bind_all("<MouseWheel>", self._on_mousewheel)

        self._setup_style()
        self._init_vars()
        self._build_ui()
        try:
            tab0 = int(prefs.get("tab") or 0) if isinstance(prefs, dict) else 0
        except Exception:
            tab0 = 0
        if tab0 not in (0, 1, 2):
            tab0 = 0
        if tab0:
            self.seg._set_index_now(tab0)
        self._switch_tab(tab0)
        self._ready = True
        self._render_latest()
        self._queue_frame()
        if managed:
            threading.Thread(target=self._watchdog, daemon=True, name="mifi-ui-watch").start()
        if self._show_event:
            threading.Thread(target=self._wait_restore, daemon=True, name="mifi-ui-restore").start()
        root.after(120, self._drain_queue)
        root.after(150, self._poll_snapshot)
        root.after(300, self._countdown_loop)

    def _load_prefs(self):
        try:
            data = json.loads(UI_PREFS_FILE.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_prefs(self, tab=None):
        try:
            d = self._load_prefs()
            try:
                ww, wh = self.root.winfo_width(), self.root.winfo_height()
                if self.root.state() == "normal" and ww > sp(200) and wh > sp(200):
                    d["w"] = int(round(ww / SCALE))
                    d["h"] = int(round(wh / SCALE))
                    d["x"] = int(round(self.root.winfo_rootx() / SCALE))
                    d["y"] = int(round(self.root.winfo_rooty() / SCALE))
            except Exception:
                pass
            if tab is not None:
                d["tab"] = int(tab)
            UI_PREFS_FILE.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

    def _native_icons(self, ico):
        """Set exact system icon sizes after Tk has created the wrapper HWND."""
        if sys.platform != "win32":
            return
        user = ctypes.WinDLL("user32",use_last_error=True)
        user.GetAncestor.argtypes = [wt.HWND,wt.UINT]
        user.GetAncestor.restype = wt.HWND
        hwnd = user.GetAncestor(self.root.winfo_id(),2)
        user.LoadImageW.argtypes = [wt.HINSTANCE,wt.LPCWSTR,wt.UINT,ctypes.c_int,ctypes.c_int,wt.UINT]
        user.LoadImageW.restype = wt.HICON
        user.SendMessageW.argtypes = [wt.HWND,wt.UINT,wt.WPARAM,wt.LPARAM]
        user.SendMessageW.restype = ctypes.c_ssize_t
        dpi = round(96*SCALE)
        if hasattr(user,"GetDpiForWindow"):
            dpi = user.GetDpiForWindow(hwnd) or dpi
        if getattr(self,"_icon_key",None)==(hwnd,dpi):
            return
        self._icon_key = (hwnd,dpi)
        previous = getattr(self,"_icon_handles",[])
        self._icon_handles = []
        for mode,metric in ((0,49),(1,11)):
            px = user.GetSystemMetricsForDpi(metric,dpi) if hasattr(user,"GetSystemMetricsForDpi") else user.GetSystemMetrics(metric)
            icon = user.LoadImageW(None,str(ico),1,px,px,0x10)
            if icon:
                self._icon_handles.append(icon)
                user.SendMessageW(hwnd,0x80,mode,icon)
        if len(self._icon_handles)==2:
            for old in previous:
                user.DestroyIcon(wt.HICON(old))

    def _set_window_icon(self):
        bases = []
        for b in (getattr(watch, "RESOURCE_DIR", None), getattr(watch, "BASE_DIR", None), BASE):
            try:
                if b is not None and b not in bases:
                    bases.append(b)
            except Exception:
                pass
        for b in bases:
            try:
                ico = b / "shortcut.ico"
                if ico.exists():
                    self.root.iconbitmap(default=str(ico))
                    def mapped(e):
                        if e.widget is self.root:
                            self.root.after(40,lambda:self._native_icons(ico))
                    self.root.bind("<Map>",mapped,add="+")
                    return
            except Exception:
                continue

    def _setup_style(self):
        ttk = self.ttk
        st = ttk.Style()
        try:
            st.theme_use("clam")
        except Exception:
            pass
        try:
            st.configure("Treeview", rowheight=sp(36), font=(self.family, 10), background=CARD,
                         fieldbackground=CARD, foreground=TEXT, borderwidth=0, relief="flat")
            st.configure("Treeview.Heading", font=(self.family, 9), background=CARD, foreground=FAINT,
                         relief="flat", borderwidth=0, padding=(sp(10), sp(8)))
            st.map("Treeview.Heading", background=[("active", CARD)], foreground=[("active", MUTED)])
            st.map("Treeview", background=[("selected", "#e3efff")], foreground=[("selected", TEXT)])
            st.layout("Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
            for sb in ("Vertical.TScrollbar", "Horizontal.TScrollbar"):
                st.configure(sb, troughcolor=BG, background="#dcdce2", darkcolor="#dcdce2",
                             lightcolor="#dcdce2", bordercolor=BG, arrowcolor=BG, gripcount=0,
                             borderwidth=0, relief="flat", arrowsize=sp(8), width=sp(8))
                st.map(sb, background=[("active", "#c6c6ce")])
        except Exception:
            pass

    def _init_vars(self):
        self.lock_var = tk.BooleanVar(value=False)
        self.autostart_var = tk.BooleanVar(value=False)
        self.game_var = tk.BooleanVar(value=False)
        self.game_detect_var = tk.BooleanVar(value=True)
        self.target_var = tk.StringVar(value="中国移动")
        self.interval_var = tk.StringVar(value="每 15 分钟")
        self.switch_var = tk.StringVar(value="待检测")
        self.hint_var = tk.StringVar(value="")
        self.next_var = tk.StringVar(value="—")

    # ------------------------------------------------------------ 小部件工厂
    def _label(self, parent, text="", size=10, bold=False, fg=TEXT, bg=CARD, **kw):
        font = (self.family, size, "bold") if bold else (self.family, size)
        if kw.get("wraplength"):
            kw["wraplength"] = sp(kw["wraplength"])
            kw.setdefault("justify", "left")
        return LiveLabel(parent, text=text, font=font, fg=fg, bg=bg, **kw)

    def _card(self, parent, **kw):
        return Card(parent, outer=_canvas_bg(parent), **kw)

    def _button(self, parent, text, command, kind="ghost", width=None):
        return PillButton(parent, text, command=command, kind=kind, width=width, family=self.family)

    def _check(self, parent, text, var, command=None, bg=CARD):
        """返回一行「开关 + 文字」容器，调用方用 .pack(...) 布局。"""
        row = tk.Frame(parent, bg=bg)
        sw = ToggleSwitch(row, var, command=command, outer=bg)
        sw.pack(side="left")
        self._label(row, text, size=10, fg=TEXT, bg=bg).pack(side="left", padx=(8, 0))
        row.switch = sw
        return row

    def _make_scroll(self, parent):
        tk, ttk = self.tk, self.ttk
        canvas = tk.Canvas(parent, bg=BG, highlightthickness=0, bd=0)
        vsb = ttk.Scrollbar(parent, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=vsb.set)
        inner = tk.Frame(canvas, bg=BG)
        win = None

        def on_inner(_e=None):
            try:
                canvas.configure(scrollregion=canvas.bbox("all"))
            except Exception:
                pass

        def on_canvas(e):
            nonlocal win
            if win is None:
                win = canvas.create_window((0, 0), window=inner, width=e.width, anchor="nw")
            else:
                canvas.itemconfigure(win, width=e.width)

        inner.bind("<Configure>", on_inner)
        canvas.bind("<Configure>", on_canvas)
        canvas.pack(side="left", fill="both", expand=True, pady=(8, 0))
        vsb.pack(side="right", fill="y", pady=(8, 0))
        self._scrolls.append((canvas, inner))
        return inner

    def _on_mousewheel(self, e):
        try:
            w = self.root.winfo_containing(e.x_root, e.y_root)
            if w is None:
                return
            path = str(w)
            for canvas, inner in self._scrolls:
                if path.startswith(str(canvas)) or path.startswith(str(inner)):
                    canvas.yview_scroll(int(-e.delta / 120) * 3, "units")
                    return
        except Exception:
            pass

    # ------------------------------------------------------------ 界面搭建
    def _build_ui(self):
        tk = self.tk
        top = tk.Frame(self.root, bg=BG)
        top.pack(fill="x", padx=28, pady=(14, 2))
        left = tk.Frame(top, bg=BG)
        left.pack(side="left")
        self._brand = ImageTk.PhotoImage(Image.open(watch.RESOURCE_DIR / "shortcut.png").resize((sp(42),sp(42)), Image.Resampling.LANCZOS),master=self.root)
        tk.Label(left,image=self._brand,bg=BG,bd=0).pack(side="left",padx=(0,12))
        self._label(left, "MiFiPilot 随航", size=17, bold=True, fg=TEXT, bg=BG).pack(anchor="w")
        self._label(
            left, "网络监控与设备管理 · v1.4.2",
            size=10, fg=MUTED, bg=BG,
        ).pack(anchor="w", pady=(1, 0))
        right = tk.Frame(top, bg=BG)
        right.pack(side="right")
        self.btn_log_top = self._button(right, "查看日志", lambda: self.show_log(), kind="gray")
        self.btn_log_top.pack(side="right")
        self.pill_lbl = Pill(right, "连接中…", bg="#f0f0f3", fg=MUTED, outer=BG, family=self.family,
                             size=10, dot="#98989d", height=28, padx=13, bold=True)
        self.pill_lbl.pack(side="right", padx=(0, 8))
        self.start_btn = self._button(right, "启动托盘程序", self.start_watcher, kind="primary")

        segbar = tk.Frame(self.root, bg=BG)
        segbar.pack(fill="x", padx=28, pady=(6, 10))
        self.seg = Segmented(segbar, ("网络状态", "延迟与流量", "事件与记录"), command=self._switch_tab,
                             outer=BG, family=self.family)
        self.seg.pack(side="left")
        self.nb = self.seg

        tk.Frame(self.root, bg=BORDER, height=1).pack(fill="x")
        self.tab_holder = tk.Frame(self.root, bg=BG)
        self.tab_holder.pack(fill="both", expand=True)
        tab1 = tk.Frame(self.tab_holder, bg=BG)
        tab2 = tk.Frame(self.tab_holder, bg=BG)
        tab3 = tk.Frame(self.tab_holder, bg=BG)
        self._tabs = [tab1, tab2, tab3]
        self.tab_holder.rowconfigure(0,weight=1)
        self.tab_holder.columnconfigure(0,weight=1)
        self._save_job = None
        self._active_tab = None
        self._build_tab_status(tab1)
        self._build_tab_metrics(tab2)
        self._build_tab_records(tab3)

    def _switch_tab(self, idx):
        if self._ready:
            if self._save_job:
                self.root.after_cancel(self._save_job)
            self._save_job = self.root.after(350,lambda:self._save_prefs(tab=idx))
            if self.latest:
                self.render(self.latest)
        if idx != self._active_tab:
            if self._active_tab is not None:
                self._tabs[self._active_tab].grid_remove()
            self._tabs[idx].grid(row=0, column=0, sticky="nsew")
            self._active_tab = idx

    # ---------------- Tab 1
    def _build_tab_status(self, tab):
        tk = self.tk
        inner = self._make_scroll(tab)

        ctrl = self._card(inner)
        ctrl.pack(fill="x", padx=24, pady=(6, 12))
        cb = ctrl.body
        row_a = tk.Frame(cb, bg=CARD)
        row_a.pack(fill="x", padx=16, pady=(10, 10))
        c1 = tk.Frame(row_a, bg=CARD)
        c1.pack(side="left", fill="x", expand=True)
        lock_row = tk.Frame(c1, bg=CARD)
        lock_row.pack(anchor="w")
        self.lock_sw = ToggleSwitch(lock_row, self.lock_var, command=self.toggle_lock, outer=CARD)
        self.lock_sw.pack(side="left")
        self._label(lock_row, "自动锁定运营商", size=12, bold=True, fg=TEXT, bg=CARD).pack(side="left", padx=(10, 0))
        self.lock_desc = self._label(
            c1, "开启后按频率巡检，出口不是锁定目标时自动矫正；关闭则仅保留手动检测与切换",
            size=9, fg=MUTED, bg=CARD, wraplength=540,
        )
        self.lock_desc.pack(anchor="w", padx=(56, 0), pady=(5, 0))

        c2 = tk.Frame(row_a, bg=CARD)
        c2.pack(side="left", padx=(10, 0))
        self._label(c2, "自动锁定目标", size=9, fg=FAINT, bg=CARD).pack(anchor="w")
        self.target_cb = Dropdown(c2, self.target_var, [TARGET_LABEL[k] for k in TARGET_KEYS],
                                  command=self.change_target, outer=CARD, family=self.family, width=132)
        self.target_cb.pack(anchor="w", pady=(5, 0))

        c3 = tk.Frame(row_a, bg=CARD)
        c3.pack(side="left", padx=(14, 0))
        self._label(c3, "巡检频率", size=9, fg=FAINT, bg=CARD).pack(anchor="w")
        self.interval_cb = Dropdown(c3, self.interval_var, [f"每 {v} 分钟" for v in INTERVALS],
                                    command=self.change_interval, outer=CARD, family=self.family, width=132)
        self.interval_cb.pack(anchor="w", pady=(5, 0))

        sep = tk.Frame(cb, bg=SUB_BORDER, height=1)
        sep.pack(fill="x", padx=16)

        # 第二行拆成「系统偏好」与「手动检测与切卡」两组，避免开关与操作按钮混排
        body2 = tk.Frame(cb, bg=CARD)
        body2.pack(fill="x", padx=16, pady=(10, 2))
        pref_g = tk.Frame(body2, bg=CARD)
        pref_g.pack(side="left")
        self._label(pref_g, "系统偏好", size=9, fg=FAINT, bg=CARD).pack(anchor="w",pady=(0,4))
        row_b = tk.Frame(pref_g, bg=CARD)
        row_b.pack(anchor="w", pady=(5, 5))
        self.autostart_cb = self._check(row_b, "开机自启", self.autostart_var, self.toggle_autostart)
        self.autostart_cb.pack(side="left", padx=(0, 30))
        self.game_cb = self._check(row_b, "游戏模式", self.game_var, self.toggle_game_mode)
        self.game_cb.pack(side="left", padx=(0, 30))
        self.game_detect_cb = self._check(row_b, "自动识别游戏", self.game_detect_var, self.toggle_game_detect)
        self.game_detect_cb.pack(side="left")



        act_g = tk.Frame(body2, bg=CARD)
        act_g.pack(side="right")
        self._label(act_g, "手动操作", size=9, fg=FAINT, bg=CARD).pack(anchor="w")
        act = tk.Frame(act_g, bg=CARD)
        act.pack(anchor="e", pady=(4, 0))
        self.btn_check = self._button(act, "立即检测", self.do_check, kind="primary", width=132)
        self.btn_check.pack(side="left")
        self.switch_cb = Dropdown(act, self.switch_var,
                                  [f"切换到{TARGET_LABEL[k]}" for k in TARGET_KEYS],
                                  command=self.change_switch_pick, outer=CARD, family=self.family, width=132)
        self.switch_cb.pack(side="left", padx=(14, 0))
        Tooltip(self.switch_cb, lambda: "当前运营商 · 点击手动切换卡片")

        self._label(
            cb, "游戏模式下暂停自动切卡。开启自动识别后，退出游戏即恢复原设置。",
            size=9, fg=MUTED, bg=CARD, wraplength=1000,
        ).pack(anchor="w", padx=16, pady=(9, 8))
        self.hint_lbl = self._label(cb, "", size=9, fg=PRIMARY, bg=CARD, textvariable=self.hint_var,
                                    wraplength=1000)
        try:
            self.hint_var.trace_add("write", lambda *_a: self._sync_hint())
        except Exception:
            pass

        self.banners = tk.Frame(inner, bg=BG)
        self.banners.pack(fill="x", padx=24)
        self.normal_bar = self._make_bar(self.banners, "#e8f3ff", "#0b5cad")
        self.vpn_bar = self._make_bar(self.banners, "#eef0ff", "#3f3bbf")
        self.hold_bar = self._make_bar(self.banners, "#fff4e5", "#9a5b00")
        self.hold_btn = self._button(self.hold_bar.body, "恢复自动锁定", self.resume_lock, kind="warn")
        self.game_bar = self._make_bar(self.banners, "#f3ecff", "#6b34b8")
        self.game_off_btn = self._button(self.game_bar.body, "关闭游戏模式", lambda: self.set_game_mode(False),
                                         kind="tiny")
        self._bar_labels = {bar: bar.lbl for bar in
                            (self.normal_bar, self.vpn_bar, self.hold_bar, self.game_bar)}

        hero = self._card(inner, shadow=True)
        hero.pack(fill="x", before=ctrl, padx=24, pady=(6, 6))
        hb = hero.body
        summary = tk.Frame(hb,bg=CARD)
        summary.pack(fill="x",padx=16,pady=(7,3))
        self.rates = {}
        for key,title,color in [("up","↑  上传","#007d72"),("down","↓  下载",PRIMARY_D)]:
            block = tk.Frame(summary,bg=CARD,width=sp(157),height=sp(62))
            block.pack(side="right",padx=(14,0))
            block.pack_propagate(False)
            self._label(block,title,size=10,fg=color,bold=True).pack(anchor="w",pady=(3,0))
            rate = self._label(block,"—",size=15,bold=True)
            rate.configure(font=("Consolas",16,"bold"))
            rate.pack(anchor="w",pady=(3,0))
            self.rates[key] = rate
            tk.Frame(summary,bg=BORDER,width=1).pack(side="right",fill="y",pady=8)
        hb_left=tk.Frame(summary,bg=CARD)
        hb_left.pack(side="left",fill="x",expand=True)
        self.exit_caption = self._label(hb_left, "上次检测的公网出口", size=9, fg=FAINT, bg=CARD)
        self.exit_caption.pack(anchor="w", pady=(3,0))
        hrow = tk.Frame(hb_left, bg=CARD)
        hrow.pack(fill="x",pady=(1,0))
        self.carrier_lbl = self._label(hrow, "—", size=24, bold=True, fg=TEXT, bg=CARD)
        self.carrier_lbl.pack(side="left")
        self.badge_lbl = Pill(hrow, "加载中…", bg="#f0f0f3", fg="#55555c", outer=CARD, family=self.family,
                              size=9, padx=11, height=24, bold=True)
        self.badge_lbl.pack(side="left", padx=(14, 0), anchor="center")

        tk.Frame(hb, bg=SUB_BORDER, height=1).pack(fill="x", padx=22, pady=(6, 0))
        meta = tk.Frame(hb, bg=CARD)
        meta.pack(fill="x", padx=16, pady=(8, 10))
        for i, wt in enumerate((100, 150, 105, 125)):
            meta.grid_columnconfigure(i, weight=wt, uniform="meta")
        self.meta_vals = {}
        for i, key in enumerate(("出口 IP", "识别信息", "上次检测", "下次自动检测")):
            cell = tk.Frame(meta, bg=CARD)
            cell.grid(row=0, column=i, sticky="nw", padx=(0, 10))
            if key == "出口 IP":
                header = tk.Frame(cell, bg=CARD)
                header.pack(anchor="w")
                self._label(header,key,size=9,fg=FAINT,bg=CARD).pack(side="left")
                link = self._label(header,"纯净度检测",size=9,fg=PRIMARY,bg=CARD,cursor="hand2",takefocus=1)
                link.pack(side="left",padx=(10,0))
                for event in ("<Button-1>", "<Return>", "<space>"):
                    link.bind(event, lambda _e: self.show_ip_risk())
            else:
                self._label(cell, key, size=9, fg=FAINT, bg=CARD).pack(anchor="w")
            val = self._label(cell, "—", size=10 if i == 1 else 11, bold=(i != 1),
                              fg="#3a3a3c" if i == 1 else TEXT, bg=CARD,
                              wraplength=300 if i == 1 else 250)
            val.pack(anchor="w", pady=(3, 0))
            if key == "下次自动检测":
                val.configure(textvariable=self.next_var, wraplength=0, font=(self.family,11,"bold"))
            self.meta_vals[key] = val
        Tooltip(self.meta_vals["识别信息"], lambda: self._hero_desc_full)

        devcard = self._card(inner)
        devcard.pack(fill="x", padx=24, pady=(0, 12))
        db = devcard.body
        dhead = tk.Frame(db, bg=CARD)
        dhead.pack(fill="x", padx=16, pady=(10, 6))
        dleft = tk.Frame(dhead, bg=CARD)
        dleft.pack(side="left")
        self._label(dleft, f"随身 WiFi 设备 · {watch.DEVICE_HOST}", size=9, fg=FAINT, bg=CARD).pack(anchor="w")
        self.dev_title = self._label(dleft, "读取中…", size=15, bold=True, fg=TEXT, bg=CARD)
        self.dev_title.pack(anchor="w", pady=(3, 0))
        self.dev_badge = Pill(dhead, "—", bg="#f0f0f3", fg="#55555c", outer=CARD, family=self.family,
                              size=9, padx=11, height=24, bold=True)
        self.dev_badge.pack(side="right", anchor="center")

        dmeta = tk.Frame(db, bg=CARD)
        dmeta.pack(fill="x", padx=16, pady=(0, 4))
        for i in range(3):
            dmeta.grid_columnconfigure(i, weight=1, uniform="devmeta")
        self.dev_vals = {}
        dev_fields = [
            "设备当前选用卡片", "设备侧运营商", "信号强度",
            "网络 / 频段", "WiFi 名称", "电池 / 温度",
            "本机今日流量", "当前 ICCID", "设备运行时长",
        ]
        for idx, key in enumerate(dev_fields):
            cell = Card(dmeta, outer=CARD, fill=SUB_BG, border=SUB_BORDER, radius=12, pad=6)
            cell.grid(row=idx // 3, column=idx % 3, sticky="nsew", padx=(0 if idx % 3 == 0 else 8, 0),
                      pady=(0 if idx < 3 else 8, 0))
            cbody = tk.Frame(cell.body, bg=SUB_BG)
            cbody.pack(fill="both", expand=True, padx=8, pady=5)
            self._label(cbody, key, size=9, fg=FAINT, bg=SUB_BG).pack(anchor="w")
            val = self._label(cbody, "—", size=11, bold=True, fg=TEXT, bg=SUB_BG, wraplength=280)
            val.pack(anchor="w", pady=(2, 0))
            self.dev_vals[key] = val
            if key == "当前 ICCID":
                val.configure(cursor="hand2")
                val.bind("<Button-1>", self._toggle_iccid)
                Tooltip(val, self._iccid_tip)
            elif key == "设备当前选用卡片":
                Tooltip(val, lambda: self._dev_tip("snet"))
            elif key == "设备侧运营商":
                Tooltip(val, lambda: self._dev_tip("carrier"))
        clients = self._card(inner)
        clients.pack(fill="x",padx=24,pady=(0,12))
        cb = clients.body
        head = tk.Frame(cb,bg=CARD)
        head.pack(fill="x",padx=16,pady=(8,4))
        self._label(head,"已连接设备",size=14,bold=True).pack(side="left")
        self.client_count = self._label(head,"",size=10,fg=MUTED)
        self.client_count.pack(side="right")
        tk.Frame(cb,height=1,bg=SUB_BORDER).pack(fill="x",padx=16,pady=4)
        self.dev_clients = self._label(cb,"等待设备信息",size=10,fg=TEXT,wraplength=940,justify="left")
        self.dev_clients.pack(anchor="w",padx=16,pady=(5,10))
        Tooltip(self.dev_clients,lambda:self._clients_full)

        self._label(
            inner,
            "首次启动时自动锁定默认关闭，之后沿用上次设置。开启自动锁定后，出口偏离目标时会通过本机向随身 WiFi 发送切卡指令并复检；"
            "未连接随身 WiFi（普通网络）时仅监测出口，不会切卡。手动切换前需二次确认。",
            size=9, fg=FAINT, bg=BG, wraplength=1040,
        ).pack(anchor="w", padx=28, pady=(2, 2))
        self.storage_lbl = self._label(inner, "运行数据占用：—", size=9, fg=FAINT, bg=BG)
        self.storage_lbl.pack(anchor="w", padx=28, pady=(0, 16))

    def _make_bar(self, parent, bg, fg):
        bar = Card(parent, outer=BG, fill=bg, border="", radius=12, pad=6)
        lbl = self._label(bar.body, "", size=10, fg=fg, bg=bg, wraplength=840)
        lbl.pack(side="left", padx=(10, 6), pady=4)
        bar.lbl = lbl
        return bar

    # ---------------- 设备字段交互
    def _toggle_iccid(self, _e=None):
        if not self._iccid_full:
            return
        self._iccid_shown = not self._iccid_shown
        self._render_iccid()

    def _render_iccid(self):
        try:
            lbl = self.dev_vals["当前 ICCID"]
            if not self._iccid_full:
                lbl.configure(text="—")
            elif self._iccid_shown:
                lbl.configure(text=self._iccid_full)
            else:
                lbl.configure(text=mask_iccid(self._iccid_full))
        except Exception:
            pass

    def _iccid_tip(self):
        if not self._iccid_full:
            return ""
        return (self._iccid_full + "\n点击隐藏完整 ICCID") if self._iccid_shown else "点击显示完整 ICCID"

    def _dev_tip(self, kind):
        dev = (self.latest or {}).get("device") or {}
        parts = []
        if kind == "snet":
            if dev.get("snet"):
                parts.append(f"选网：{dev.get('snet')}")
            if dev.get("usemnc") is not None:
                parts.append(f"usemnc={dev.get('usemnc')}")
        else:
            if dev.get("carrier"):
                parts.append(f"设备侧运营商：{dev.get('carrier')}")
            if dev.get("gispid"):
                parts.append(f"gispid={dev.get('gispid')}")
        return " · ".join(parts)

    # ---------------- Tab 2
    def _build_tab_metrics(self, tab):
        tk = self.tk
        inner = self._make_scroll(tab)

        lat = self._card(inner)
        lat.pack(fill="x", padx=24, pady=(6, 12))
        lb = lat.body
        lhead = tk.Frame(lb, bg=CARD)
        lhead.pack(fill="x", padx=16, pady=(10, 6))
        self._label(lhead, "延迟与丢包监测", size=15, bold=True, fg=TEXT, bg=CARD).pack(side="left")
        self.lat_summary = self._label(lhead, "—", size=9, fg=FAINT, bg=CARD)
        self.lat_summary.pack(side="right")
        lstats = tk.Frame(lb, bg=CARD)
        lstats.pack(fill="x", padx=16, pady=(0, 4))
        for i in range(3):
            lstats.grid_columnconfigure(i, weight=1, uniform="latstat")
        self.gw_val = self._make_stat(lstats, 0, f"网关 {watch.DEVICE_HOST}", cols=3)
        self.net_val = self._make_stat(lstats, 1, "公网 ICMP", cols=3)
        self.lat_last = self._make_stat(lstats, 2, "最近采样", sub="每次完整巡检后记录", cols=3)
        self.lat_canvas = tk.Canvas(lb, height=164, bg=CARD, highlightthickness=0)
        self.lat_canvas.pack(fill="x", padx=14, pady=(6, 2))
        self.lat_canvas.bind("<Configure>", lambda _e: self._draw_latency())
        key = tk.Frame(lb,bg=CARD)
        key.pack(fill="x",padx=16,pady=(2,10))
        for text,color in (("● 网关延迟",PRIMARY),("● 公网延迟","#007c94")):
            self._label(key,text,size=9,fg=color).pack(side="left",padx=(0,12))
        self.lat_legend = self._label(key,"",size=9,fg=FAINT)
        self.lat_legend.pack(side="left")

        grid = tk.Frame(inner, bg=BG)
        grid.pack(fill="x", padx=24, pady=(0, 16))
        grid.grid_columnconfigure(0, weight=1, uniform="g2")
        grid.grid_columnconfigure(1, weight=1, uniform="g2")

        tr = self._card(grid)
        tr.grid(row=0, column=0, sticky="nsew", padx=(0, 7))
        tb = tr.body
        thead = tk.Frame(tb, bg=CARD)
        thead.pack(fill="x", padx=16, pady=(10, 4))
        self._label(thead, "实时网速与流量", size=15, bold=True, fg=TEXT, bg=CARD).pack(side="left")
        self.speed_src = self._label(thead, "—", size=9, fg=FAINT, bg=CARD)
        self.speed_src.pack(side="right")
        tstats = tk.Frame(tb, bg=CARD)
        tstats.pack(fill="x", padx=16, pady=(0, 4))
        for i in range(2):
            tstats.grid_columnconfigure(i, weight=1, uniform="tstat")
        self.sp_down = self._make_stat(tstats, 0, "当前下行", sub="本机网卡实时")
        self.sp_up = self._make_stat(tstats, 1, "当前上行", sub="本机网卡实时")
        self.today_rx = self._make_stat(tstats, 2, "今日下行", sub="本机今日累计")
        self.today_tx = self._make_stat(tstats, 3, "今日上行", sub="本机今日累计")
        self.dev_total = self._label(tb, "设备自报累计：—", size=9, fg=FAINT, bg=CARD, wraplength=470)
        self.dev_total.pack(anchor="w", padx=22, pady=(8, 0))
        self.sp_canvas = tk.Canvas(tb, height=106, bg=CARD, highlightthickness=0)
        self.sp_canvas.pack(fill="both", expand=True, padx=14, pady=(4, 0))
        self.sp_canvas.bind("<Configure>", lambda _e: self._draw_speed())
        speed_key = tk.Frame(tb,bg=CARD)
        speed_key.pack(fill="x",padx=16,pady=(3,4))
        for text,color in (("● 下行速率","#007c94"),("● 上行速率","#bf6400"),("每分钟采样 · 最近 40 次",FAINT)):
            self._label(speed_key,text,size=9,fg=color).pack(side="left",padx=(0,12))
        self.days_lbl = self._label(tb, "", size=9, fg=MUTED, bg=CARD, wraplength=470)
        self.days_lbl.pack(anchor="w", padx=22, pady=(0, 12))

        hl = self._card(grid)
        hl.grid(row=0, column=1, sticky="nsew", padx=(7, 0))
        hb2 = hl.body
        hhead = tk.Frame(hb2, bg=CARD)
        hhead.pack(fill="x", padx=16, pady=(10, 4))
        self._label(hhead, "电池电量与温度", size=15, bold=True, fg=TEXT, bg=CARD).pack(side="left")
        self.health_badge = Pill(hhead, "—", bg="#f0f0f3", fg="#55555c", outer=CARD, family=self.family,
                                 size=9, padx=11, height=24, bold=True)
        self.health_badge.pack(side="right")
        hstats = tk.Frame(hb2, bg=CARD)
        hstats.pack(fill="x", padx=16, pady=(0, 4))
        for i in range(2):
            hstats.grid_columnconfigure(i, weight=1, uniform="hstat")
        self.batt_val = self._make_stat(hstats, 0, "设备电量")
        self.temp_val = self._make_stat(hstats, 1, "机身温度")
        legend = tk.Frame(hb2,bg=CARD)
        legend.pack(fill="x",padx=16,pady=(10,2))
        for label,color in (("电量 %", PRIMARY),("温度 ℃","#bf6400"),("充电中","#008461")):
            self._label(legend,"● "+label,size=9,fg=color).pack(side="left",padx=(0,10))
        self.bh_summary = self._label(legend,"",size=9,fg=FAINT)
        self.bh_summary.pack(side="right")
        self.bh_canvas = tk.Canvas(hb2,height=174,bg=CARD,highlightthickness=0)
        self.bh_canvas.pack(fill="both",expand=True,padx=14,pady=(5,2))
        self.bh_canvas.bind("<Configure>",lambda e:self._draw_battery())
        self.health_msg = self._label(hb2, "—", size=10, fg=MUTED, bg=CARD, wraplength=470)
        self.health_msg.pack(anchor="w", padx=22, pady=(10, 2))
        self._label(hb2, "看护阈值：电量 ≤20%（未充电）提醒、温度 ≥45℃ 偏热、≥48℃ 警戒", size=9, fg=FAINT,
                    bg=CARD, wraplength=470).pack(anchor="w", padx=22, pady=(0, 12))

    def _make_stat(self, parent, idx, title, sub="—", cols=2):
        tk = self.tk
        row, col = divmod(idx, cols)
        cell = Card(parent, outer=_canvas_bg(parent), fill=SUB_BG, border=SUB_BORDER, radius=12, pad=6)
        cell.grid(row=row, column=col, sticky="nsew", padx=(0 if col == 0 else 8, 0),
                  pady=(0 if row == 0 else 8, 0))
        inner = tk.Frame(cell.body, bg=SUB_BG)
        inner.pack(fill="both", expand=True, padx=8, pady=5)
        self._label(inner, title, size=9, fg=FAINT, bg=SUB_BG).pack(anchor="w")
        val = self._label(inner, "—", size=16, bold=True, fg=TEXT, bg=SUB_BG)
        val.pack(anchor="w", pady=(2, 0))
        subl = self._label(inner, sub, size=9, fg=MUTED, bg=SUB_BG, wraplength=230)
        subl.pack(anchor="w", pady=(1, 0))
        return val, subl, cell

    # ---------------- Tab 3
    def _build_tab_records(self, tab):
        tk, ttk = self.tk, self.ttk
        outer = tk.Frame(tab, bg=BG)
        outer.pack(fill="both", expand=True, padx=24, pady=(12, 18))

        tl = self._card(outer)
        tl.pack(fill="x", pady=(0, 12))
        tb = tl.body
        thead = tk.Frame(tb, bg=CARD)
        thead.pack(fill="x", padx=16, pady=(10, 4))
        self._label(thead, "事件时间线", size=15, bold=True, fg=TEXT, bg=CARD).pack(side="left")
        self._button(thead, "导出事件 CSV", self.export_events_csv, kind="tiny").pack(side="right")
        self.ev_count_lbl = self._label(thead, "", size=9, fg=FAINT, bg=CARD)
        self.ev_count_lbl.pack(side="right", padx=(0, 10))
        body = tk.Frame(tb, bg=CARD)
        body.pack(fill="x", padx=16, pady=(0, 12))
        self.tl_text = tk.Text(body, height=9, bg=CARD, fg=TEXT, relief="flat", bd=0, wrap="word",
                               font=(self.family, 10), state="disabled", cursor="arrow",
                               padx=sp(2), pady=sp(2), highlightthickness=0, spacing1=sp(3), spacing3=sp(3),
                               selectbackground="#dcecff", selectforeground=TEXT)
        tsb = ttk.Scrollbar(body, orient="vertical", command=self.tl_text.yview)
        self.tl_text.configure(yscrollcommand=tsb.set)
        self.tl_text.pack(side="left", fill="both", expand=True)
        tsb.pack(side="right", fill="y")
        self.tl_text.tag_configure("time", foreground=FAINT, font=(self.family, 9))
        self.tl_text.tag_configure("title", foreground=TEXT, font=(self.family, 10, "bold"))
        self.tl_text.tag_configure("detail", foreground=MUTED, font=(self.family, 9), lmargin1=26, lmargin2=26)
        self.tl_text.tag_configure("day", foreground=FAINT, font=(self.family, 9, "bold"), spacing1=sp(6),
                                   spacing3=sp(3))
        self.tl_text.tag_configure("muted", foreground=FAINT, font=(self.family, 10))
        for kind, color in list(EV_COLORS.items()) + [("", "#c7c7cc")]:
            self.tl_text.tag_configure("dot_" + kind, foreground=color, font=(self.family, 10))

        hist = self._card(outer)
        hist.pack(fill="both", expand=True)
        hb = hist.body
        hhead = tk.Frame(hb, bg=CARD)
        hhead.pack(fill="x", padx=16, pady=(10, 4))
        self._label(hhead, "最近检测记录", size=15, bold=True, fg=TEXT, bg=CARD).pack(side="left")
        self.hist_count_lbl = self._label(hhead, "", size=9, fg=FAINT, bg=CARD)
        self.hist_count_lbl.pack(side="left", padx=(10, 0))
        self._button(hhead, "导出 CSV", lambda: self.export_log_csv("all"), kind="tiny").pack(side="right")
        self._button(hhead, "按天归档", self.show_archives, kind="tiny").pack(side="right", padx=(0, 8))

        tbox = tk.Frame(hb, bg=CARD)
        tbox.pack(fill="both", expand=True, padx=16, pady=(0, 12))
        cols = ("time", "ip", "judge", "desc")
        self.hist = ttk.Treeview(tbox, columns=cols, show="headings", height=11)
        for cid, txt, w, anchor in (
            ("time", "时间", 140, "w"), ("ip", "出口 IP", 122, "w"), ("judge", "判定", 104, "w"),
            ("desc", "说明（含处理结果）", 460, "w"),
        ):
            self.hist.heading(cid, text=txt, anchor=anchor)
            self.hist.column(cid, width=sp(w), anchor=anchor, stretch=(cid == "desc"))
        hsb = ttk.Scrollbar(tbox, orient="vertical", command=self.hist.yview)
        self.hist.configure(yscrollcommand=hsb.set)
        self.hist.pack(side="left", fill="both", expand=True)
        hsb.pack(side="right", fill="y")
        try:
            self.hist.tag_configure("warn", foreground="#a05a00")
            self.hist.tag_configure("vpn", foreground="#3f3bbf")
            self.hist.tag_configure("unk", foreground=FAINT)
            self.hist.tag_configure("odd", background="#fafafc")
        except Exception:
            pass
        Tooltip(self.hist, self._hist_tip_text, delay=500)

    # ------------------------------------------------------------ 主循环 / 线程
    def _wait_restore(self):
        """内核事件唤醒 Tk，无需在隐藏期间轮询窗口。"""
        handle = self._show_event
        try:
            while _kernel32.WaitForSingleObject(handle, 0xFFFFFFFF) == 0:
                if self._closing:
                    return
                self.root.event_generate("<<MiFiRestore>>", when="tail")
        except (RuntimeError, tk.TclError):
            if not self._closing:
                self.post(self._restore)
        finally:
            _kernel32.CloseHandle(handle)
            self._show_event = None

    def _begin_frame(self):
        """透明状态下映射真正的窗口，完成布局和绘制后一次显示。"""
        if self.root._presenting:
            return
        self.root._presenting = True
        self._frame_id += 1
        try:
            self.root.attributes("-alpha", 0.0)
        except tk.TclError:
            pass

    def _queue_frame(self):
        # 让 Tk 先消化本次 Map 带来的 Configure / Expose 事件。
        frame = self._frame_id
        self._frame_deadline = time.monotonic() + 0.5
        self.root.after_idle(lambda: self.root.after(0, self._finish_frame, frame))

    def _finish_frame(self, frame):
        if self._closing or not self.root._presenting or self._frame_id != frame:
            return
        # 滚动区内嵌窗口可能在根窗口之后才收到 Map。只在未就绪时让出事件循环。
        tab = self._tabs[self._active_tab]
        page = next((inner for canvas, inner in self._scrolls if canvas.master is tab), tab)
        if not page.winfo_viewable() and time.monotonic() < self._frame_deadline:
            self.root.after(1, self._finish_frame, frame)
            return
        try:
            self._render_latest()
            self.root.update_idletasks()
            if sys.platform == "win32" and self.root.winfo_ismapped():
                # 把尚未处理的子窗口重绘一并提交，不重新作废整页。
                user = ctypes.WinDLL("user32")
                user.RedrawWindow.argtypes = [wt.HWND, wt.LPVOID, wt.HANDLE, wt.UINT]
                user.RedrawWindow(self.root.winfo_id(), None, None, 0x0080 | 0x0100)
                self.root.update_idletasks()
        finally:
            self.root._presenting = False
            if not self._closing and self._visible.is_set():
                self.root.attributes("-alpha", self._alpha)

    def _on_unmap(self, event):
        if event.widget is self.root and not self._closing and self._visible.is_set():
            self.root.after_idle(self._hide_minimized)

    def _hide_minimized(self):
        if not self._closing and self.root.state() == "iconic":
            self._hide()

    def _hide(self):
        if self._closing or not self._visible.is_set():
            return
        if not self._show_event:
            self.close()
            return
        if self.root.state() in ("normal", "zoomed"):
            self._save_prefs(tab=self.seg._idx)
        self._visible.clear()
        self.root._presenting = False
        self.root.withdraw()

    def _restore(self, _event=None):
        if self._closing:
            return
        if not self._visible.is_set():
            self._prev_live = None
            self._has_rate = False
            self._visible.set()
        if self.root.state() in ("withdrawn", "iconic"):
            self._begin_frame()
            self._render_latest()
            self.root.deiconify()
            self._queue_frame()
        window = self.root.grab_current() or self.root
        window = window.winfo_toplevel()
        window.lift()
        window.focus_force()

    def _state_loop(self):
        # 先读缓存，与界面创建并行。首帧不等待设备 UDP 超时。
        cached = True
        while not self._closing:
            self._visible.wait()
            if self._closing:
                break
            try:
                snap = build_state(cached=cached)
            except Exception:
                snap = None
            if snap is not None:
                snap["_recv_ts"] = time.time()
                with self.lock:
                    self.latest = snap
                    self.seq += 1
            if cached:
                cached = False
                continue
            time.sleep(0.8)

    def _watchdog(self):
        while not self._closing:
            time.sleep(2.0)
            if not watcher_alive():
                self.post(self.close)
                return

    def post(self, fn):
        self.ui_queue.put(fn)

    def _drain_queue(self):
        if self._closing:
            return
        try:
            while True:
                try:
                    fn = self.ui_queue.get_nowait()
                except queue.Empty:
                    break
                try:
                    fn()
                except Exception:
                    pass
        finally:
            if not self._closing:
                self.root.after(100, self._drain_queue)

    def _render_latest(self):
        if self._closing:
            return
        with self.lock:
            seq, snap = self.seq, self.latest
        if self._visible.is_set() and snap is not None and seq != self._rendered_seq:
            self._rendered_seq = seq
            try:
                self.render(snap)
            except Exception as exc:
                try:
                    watch.append_log(f"{datetime.now():%Y-%m-%d %H:%M:%S} [ERROR] ui render: {exc!r}")
                except Exception:
                    pass

    def _poll_snapshot(self):
        if not self._closing:
            self._render_latest()
            self.root.after(150, self._poll_snapshot)

    def _countdown_loop(self):
        if self._closing:
            return
        try:
            if self._visible.is_set():
                self._update_countdown()
        except Exception:
            pass
        self.root.after(500, self._countdown_loop)

    def run_bg(self, fn):
        def wrap():
            try:
                fn()
            except Exception as exc:
                try:
                    watch.append_log(f"{datetime.now():%Y-%m-%d %H:%M:%S} [ERROR] ui action: {exc!r}")
                except Exception:
                    pass
        threading.Thread(target=wrap, daemon=True).start()

    def close(self):
        if self._closing:
            return
        try:
            self._save_prefs(tab=self.seg._idx)
        except Exception:
            pass
        self._closing = True
        self._visible.set()
        if self._show_event:
            _kernel32.SetEvent(self._show_event)
        try:
            self.root.destroy()
        except Exception:
            pass

    # ------------------------------------------------------------ 提示与按钮
    def _sync_hint(self):
        try:
            if self.hint_var.get().strip():
                if not self.hint_lbl.winfo_manager():
                    self.hint_lbl.pack(anchor="w", padx=22, pady=(0, 10))
            elif self.hint_lbl.winfo_manager():
                parent = self.hint_lbl.master
                self.hint_lbl.pack_forget()
                _reset_frame_height(parent)
        except Exception:
            pass

    def set_hint(self, text, auto_clear=False):
        self.hint_var.set(text or "")
        if self._hint_job is not None:
            try:
                self.root.after_cancel(self._hint_job)
            except Exception:
                pass
            self._hint_job = None
        if text and auto_clear:
            def clear():
                self._hint_job = None
                if self.hint_var.get() == text:
                    self.hint_var.set("")
            self._hint_job = self.root.after(5000, clear)

    def change_switch_pick(self, val):
        key = next((k for k in TARGET_KEYS if val == TARGET_LABEL[k]), None)
        if key and not self.busy and self.latest is not None:
            self.ask_switch(key)

    def set_busy(self, on: bool):
        self.busy = bool(on)
        data = self.latest or {}
        normal = bool(data.get("normal_net") or data.get("device_pending"))
        if (self.busy,normal) == getattr(self,"_busy_key",None):
            return
        self._busy_key = (self.busy,normal)
        state = "disabled" if on else "normal"
        try:
            self.btn_check.configure(state=state, text="检测中…" if on else "立即检测")
            self.switch_cb.set_enabled(bool(not on and not normal))
        except Exception:
            pass

    # ------------------------------------------------------------ 设置动作
    def _hold_ui(self):
        self._ui_hold_until = time.time() + 1.8

    def toggle_lock(self):
        enable = bool(self.lock_var.get())
        self._hold_ui()
        def work():
            _apply_lock_settings({"enabled": enable})
            st = build_state()
            def done():
                self.render(st)
                if bool(st.get("lock_enabled")) != enable:
                    _sync(self.lock_var, bool(st.get("lock_enabled")))
                    self.set_hint("未能保存自动锁定设置，请检查数据目录写入权限", True)
                    return
                name = (st.get("lock") or {}).get("name") or "锁定目标"
                if enable:
                    self.set_hint(f"自动锁定已开启（目标：{name}）" +
                                  ("；普通网络下仅按频率检测，不会切卡" if st.get("normal_net") else "，正在执行一次检测…"), True)
                else:
                    self.set_hint("自动锁定已关闭：巡检与自动矫正暂停，手动检测/切换仍可使用", True)
            self.post(done)
        self.run_bg(work)

    def change_target(self):
        label = self.target_var.get()
        key = next((k for k, v in TARGET_LABEL.items() if v == label), "mobile")
        self._hold_ui()
        def work():
            _apply_lock_settings({"target": key})
            st = build_state()
            def done():
                self.render(st)
                lock = st.get("lock") or {}
                extra = "（偏离时自动切换）" if lock.get("enabled") else "（自动锁定仍关闭）"
                if st.get("normal_net") and lock.get("enabled"):
                    extra = "（普通网络下仅检测，不会切卡）"
                self.set_hint(f"锁定目标已设为：{lock.get('name') or label}{extra}", True)
            self.post(done)
        self.run_bg(work)

    def change_interval(self):
        txt = self.interval_var.get()
        m = re.search(r"\d+", txt)
        val = int(m.group()) if m else 15
        self._hold_ui()
        def work():
            if val in watch.ALLOWED_INTERVALS:
                watch.save_settings({"interval_min": val})
                if watcher_alive():
                    signal_tray(EVENT_RESCHEDULE)
            st = build_state()
            def done():
                self.render(st)
                self.set_hint(f"巡检频率已设为每 {st.get('interval_min') or val} 分钟", True)
            self.post(done)
        self.run_bg(work)

    def toggle_autostart(self):
        enable = bool(self.autostart_var.get())
        self._hold_ui()
        def work():
            watch.set_autostart(enable)
            st = build_state()
            def done():
                self.render(st)
                if bool(st.get("autostart_enabled")) == enable:
                    self.set_hint("已开启开机自启" if enable else "已关闭开机自启", True)
                else:
                    self.set_hint("开机自启设置未生效（注册表写入失败）", True)
            self.post(done)
        self.run_bg(work)

    def toggle_game_mode(self):
        self.set_game_mode(bool(self.game_var.get()))

    def set_game_mode(self, enable: bool):
        self._hold_ui()
        def work():
            watch.save_settings({"game_mode": bool(enable)})
            if watcher_alive():
                signal_tray(EVENT_GAME_MODE)
            st = build_state()
            def done():
                self.render(st)
                if enable:
                    self.set_hint("游戏模式已开启：不会自动切换网络", True)
                elif st.get("game_mode"):
                    self.set_hint("手动游戏模式已关闭；当前仍检测到游戏，自动游戏模式继续生效", True)
                else:
                    self.set_hint("游戏模式已关闭：" + ("恢复开启前的自动矫正设置" if st.get("lock_enabled") else "自动锁定关闭中，保持不自动切换"), True)
            self.post(done)
        self.run_bg(work)

    def toggle_game_detect(self):
        enable = bool(self.game_detect_var.get())
        self._hold_ui()
        def work():
            data = {"game_detect": bool(enable)}
            if not enable:
                data["game_auto"] = False
                data["game_detected"] = []
            watch.save_settings(data)
            if watcher_alive():
                signal_tray(EVENT_GAME_MODE)
            st = build_state()
            def done():
                self.render(st)
                self.set_hint("已开启自动识别游戏：检测到游戏运行时自动暂停自动切换" if enable else "已关闭自动识别游戏（不会改动自动锁定等开关）", True)
            self.post(done)
        self.run_bg(work)

    def resume_lock(self):
        def work():
            s = watch.load_settings()
            if s.get("manual_target"):
                watch.save_settings({"manual_target": ""})
                if watcher_alive():
                    signal_tray(EVENT_SETTINGS)
            st = build_state()
            def done():
                self.render(st)
                self.set_hint("已恢复自动锁定：正在执行一次检测/矫正…", True)
            self.post(done)
        self.run_bg(work)

    def start_watcher(self):
        try:
            if watcher_alive():
                self.set_hint("托盘程序已在运行", True)
            else:
                watch.launch_detached(watch.tray_command())
                self.set_hint("托盘程序已启动", True)
                self.root.after(1500, self._force_refresh)
        except Exception as exc:
            self.set_hint("启动失败：" + repr(exc), True)

    def _force_refresh(self):
        _dev_cache["t"] = 0.0

    # ------------------------------------------------------------ 检测 / 切换
    def do_check(self):
        if self.busy:
            return
        self.set_busy(True)
        self.set_hint("正在查询本机出口运营商…", False)
        def work():
            old_time = str(load_state().get("time") or "")
            timed_out = False
            err = ""
            if watcher_alive() and signal_tray(EVENT_WAKE):
                timed_out = not wait_state_change(old_time, CHECK_WAIT)
            elif not watcher_alive():
                err = "托盘程序未运行，已停止检测与记录；请先点击“启动托盘程序”"
            else:
                try:
                    st0 = watch.load_settings()
                    auto = (
                        bool(st0.get("lock_enabled", False))
                        and not st0.get("manual_target")
                        and not watch.game_mode_active(st0)
                    )
                    watch.run_check(auto_switch=auto)
                    try:
                        watch.record_latency()
                        watch.record_device(watch.device_info(timeout=1.5, attempts=1))
                    except Exception:
                        pass
                except Exception as exc:
                    try:
                        watch.append_log(f"{datetime.now():%Y-%m-%d %H:%M:%S} [ERROR] ui check: {exc!r}")
                    except Exception:
                        pass
            _dev_cache["t"] = 0.0
            st = build_state()
            def done():
                self.set_busy(False)
                self.render(st)
                if err:
                    self.set_hint(err, True)
                elif timed_out:
                    self.set_hint("检测/矫正仍在进行中，窗口稍后会自动刷新结果", True)
                else:
                    state = st.get("state") or {}
                    if state.get("action") == "switched":
                        verb = "已手动切换到" if state.get("mode") == "manual" else "已自动矫正到"
                        self.set_hint("检测完成：" + verb + (state.get("carrier") or ""), True)
                    else:
                        self.set_hint("检测完成 " + time.strftime("%H:%M:%S"), True)
            self.post(done)
        self.run_bg(work)

    def ask_switch(self, target):
        if self.busy or self.latest is None:
            return
        d = self.latest
        if d.get("normal_net"):
            self.set_hint("当前为普通网络（未连接随身 WiFi 设备），无法切换设备卡片", True)
            return
        label = TARGET_LABEL[target]
        cur = (d.get("state") or {}).get("cls") or ""
        if cur == target:
            self.switch_to(target)
            return
        lock = d.get("lock") or {}
        if lock.get("enabled") is not True:
            extra = "当前未开启自动锁定，切换后不会自动切回。"
        elif lock.get("key") == target:
            extra = f"当前锁定目标为{lock.get('name') or label}，切换后仍保持自动锁定。"
        else:
            extra = (f"当前锁定目标为{lock.get('name') or '—'}：切换到{label}后自动锁定会暂停，"
                     f"直到切回{lock.get('name') or '锁定目标'}或点“恢复自动锁定”。")
        gm = "当前游戏模式开启中；手动切换仍会断网约 20–60 秒。" if d.get("game_mode") else ""
        text = f"切换期间网络会短暂断开（约 20–60 秒），完成后窗口会自动刷新出口运营商。\n\n{extra}{gm}"
        if self.messagebox.askyesno(f"确认切换到{label}？", text, parent=self.root, default=self.messagebox.NO):
            self.switch_to(target)

    def switch_to(self, target):
        if self.busy:
            return
        if (self.latest or {}).get("normal_net"):
            self.set_hint("当前为普通网络（未连接随身 WiFi 设备），无法切换设备卡片", True)
            return
        label = TARGET_LABEL.get(target, target)
        self.busy = True
        self.set_busy(True)
        self.set_hint(f"正在切换到{label}（设备重拨约 20–60 秒）…", False)
        def work():
            old_time = str(load_state().get("time") or "")
            res = None
            event_name = {"mobile": EVENT_SWITCH, "telecom": EVENT_SWITCH_TELECOM, "unicom": EVENT_SWITCH_UNICOM}[target]
            switched_in_time = True
            if watcher_alive() and signal_tray(event_name):
                switched_in_time = wait_state_change(old_time, SWITCH_WAIT)
            elif not watcher_alive():
                res = {"ok": False, "reason": "托盘程序未运行，已停止后台切换与记录", "target": target, "label": ""}
            else:
                try:
                    res = watch.manual_switch(target)
                    try:
                        watch.record_device(watch.device_info(timeout=1.5, attempts=1))
                    except Exception:
                        pass
                except Exception as exc:
                    try:
                        watch.append_log(f"{datetime.now():%Y-%m-%d %H:%M:%S} [ERROR] ui switch: {exc!r}")
                    except Exception:
                        pass
                    res = {"ok": False, "reason": "切换过程出错", "target": target}
            _dev_cache["t"] = 0.0
            st = build_state()
            def done():
                self.busy = False
                self.set_busy(False)
                self.render(st)
                s2 = st.get("state") or {}
                timed_out = (res is None and not switched_in_time)
                reason = (res or {}).get("reason") or s2.get("reason") or ""
                if timed_out:
                    self.set_hint("操作仍在进行中，完成后窗口会自动刷新结果", True)
                elif s2.get("action") == "switched" and s2.get("mode") == "manual":
                    if s2.get("status") == "vpn":
                        self.set_hint(f"已切换到{label}（VPN 开启中，按设备侧确认）", True)
                    else:
                        self.set_hint(f"已切换到{s2.get('carrier') or label}" + (f"（{s2.get('ip')}）" if s2.get("ip") else ""), True)
                elif s2.get("action") == "failed":
                    self.set_hint("切换未成功：" + (reason or "设备未切换"), True)
                elif s2.get("cls") == target:
                    self.set_hint(f"当前已在{label}" + (f"（{s2.get('ip')}）" if s2.get("ip") else ""), True)
                else:
                    self.set_hint("切换未成功：" + (reason or "设备未切换"), True)
            self.post(done)
        self.run_bg(work)

    # ------------------------------------------------------------ 日志 / 归档 / 导出
    def export_log_csv(self, date="all", parent=None):
        from tkinter import filedialog
        fname = f"MiFiPilot-log-{date}.csv" if (date and date != "all") else "MiFiPilot-log-all.csv"
        path = filedialog.asksaveasfilename(parent=parent or self.root, title="导出检测记录 CSV",
                                             defaultextension=".csv", initialfile=fname,
                                             filetypes=[("CSV 文件", "*.csv")])
        if not path:
            return
        try:
            if date and date != "all":
                rows = parse_log_text(watch.read_archive(date) or "")
            else:
                rows = parse_log_text("\n".join(all_log_lines()))
            out = [
                [r["time"], r["ip"], r["judge"], _action_label(r),
                 "手动" if r["mode"] == "manual" else ("自动" if r["mode"] == "auto" else ""),
                 r["desc"], r["reason"]]
                for r in rows
            ]
            _write_csv(path, out, ["时间", "出口IP", "判定", "处理", "方式", "识别信息", "原因"])
            self.set_hint(f"已导出 {len(out)} 条记录：" + path, True)
        except Exception as exc:
            self.set_hint("导出失败：" + repr(exc), True)

    def export_events_csv(self):
        from tkinter import filedialog
        path = filedialog.asksaveasfilename(parent=self.root, title="导出事件 CSV",
                                             defaultextension=".csv", initialfile="MiFiPilot-events.csv",
                                             filetypes=[("CSV 文件", "*.csv")])
        if not path:
            return
        try:
            evs = watch.load_metrics().get("events") or []
            kmap = {"reboot": "设备重启", "outage": "断网", "recover": "恢复", "switch": "切换",
                    "carrier": "运营商变化", "health": "看护提醒", "device": "设备", "warn": "异常",
                    "game": "游戏模式"}
            out = [[e.get("t", ""), kmap.get(e.get("kind", ""), e.get("kind", "")), e.get("title", ""),
                    e.get("detail", "")] for e in evs]
            _write_csv(path, out, ["时间", "类型", "事件", "详情"])
            self.set_hint(f"已导出 {len(out)} 条事件：" + path, True)
        except Exception as exc:
            self.set_hint("导出失败：" + repr(exc), True)

    def _place_dialog(self, win, w, h):
        """把弹窗居中到主窗口（并限制在工作区内）。"""
        try:
            rw, rh = self.root.winfo_width(), self.root.winfo_height()
            rx, ry = self.root.winfo_rootx(), self.root.winfo_rooty()
        except Exception:
            rw, rh, rx, ry = 0, 0, 0, 0
        x = rx + max(0, (rw - w) // 2)
        y = ry + max(0, (rh - h) // 2)
        wa = _work_area()
        if wa:
            awx, awy, aww, ahh = wa
            x = max(awx, min(x, awx + max(0, aww - w)))
            y = max(awy, min(y, awy + max(0, ahh - h)))
        win.geometry(f"{int(w)}x{int(h)}+{int(x)}+{int(y)}")

    def _show_modal(self, win):
        try:
            win.transient(self.root)
        except Exception:
            pass
        try:
            win.attributes("-alpha", 0.0)

            def fade(v):
                try:
                    if win.winfo_exists():
                        win.attributes("-alpha", v)
                except Exception:
                    pass

            win.after(10, lambda: fade(0.55))
            win.after(30, lambda: fade(0.85))
            win.after(50, lambda: fade(1.0))
        except Exception:
            pass
        try:
            win.grab_set()
            win.focus_set()
        except Exception:
            pass
        win.bind("<Escape>", lambda _e: win.destroy())

    def show_ip_risk(self):
        import ip_risk
        win = tk.Toplevel(self.root)
        win.withdraw()
        win.title("IP 纯净度检测 · MiFiPilot")
        win.configure(bg=CARD)
        win.resizable(False, False)
        box = tk.Frame(win, bg=CARD)
        box.pack(fill="both", expand=True, padx=24, pady=20)
        def line(text, size=10, color=MUTED, bold=False):
            widget = self._label(box, text, size=size, fg=color, bold=bold, bg=CARD,
                                 wraplength=450, justify="left", anchor="w")
            widget.pack(fill="x", pady=(0, 8))
            return widget
        line("IP 纯净度检测", 16, TEXT, True)
        line("选择要检测的出口。ProxyCheck 会看到请求来源，选择上次出口时还会提交该 IP。结果仅在本窗口显示。", 10)
        saved = ip_risk.public_ip(((self.latest or {}).get("state") or {}).get("ip"))
        selected = tk.StringVar(win, value="")
        radios = []
        for value, text in [("", "本次访问 ProxyCheck 的出口（跟随系统代理设置）"),
                            (saved, "上次检测的出口  " + saved)]:
            if not value and radios:
                break
            radio = tk.Radiobutton(box, text=text, font=(self.family,10), value=value, variable=selected,
                                   bg=CARD, fg=TEXT, activebackground=CARD, anchor="w", highlightthickness=0)
            radio.pack(fill="x", pady=2)
            radios.append(radio)
        tk.Frame(box, height=1, bg=BORDER).pack(fill="x", pady=14)
        score_label = line("等待检测", 15, TEXT, True)
        meter = tk.Canvas(box, height=sp(7), width=sp(450), bg=SUB_BG, highlightthickness=0)
        meter.pack(fill="x", pady=(0,12))
        info = line("服务商风险分为 0–100，分数越低风险越低。")
        tip = line("分流、浏览器专用代理或 PAC 可能让不同请求使用不同出口。", 9, FAINT)
        bottom = tk.Frame(box,bg=CARD)
        bottom.pack(fill="x",pady=(8,0))
        def size_dialog():
            win.update_idletasks()
            self._place_dialog(win, max(sp(510), win.winfo_reqwidth()), win.winfo_reqheight())
        def reset():
            meter.delete("all")
            score_label.configure(text="等待检测", fg=TEXT)
            info.configure(text="服务商风险分为 0–100，分数越低风险越低。")
            tip.configure(text="分流、浏览器专用代理或 PAC 可能让不同请求使用不同出口。")
            size_dialog()
        def done(result, error):
            if not win.winfo_exists():
                return
            btn.configure(state="normal",text="重新检测")
            for r in radios:
                r.configure(state="normal")
            if error:
                score_label.configure(text="本次未取得评分",fg=ORANGE)
                info.configure(text=error)
                tip.configure(text="检测失败不会影响网络判定或自动切卡。")
            else:
                ip, score, tags = result
                color = GREEN if score <= 25 else ORANGE if score <= 50 else RED
                score_label.configure(text=f"风险分  {score} / 100",fg=color)
                meter.create_rectangle(0,0,meter.winfo_width()*score/100,sp(7),fill=color,outline="")
                info.configure(text=f"{ip}   ·   " + (" / ".join(tags) if tags else "未返回所列风险标签"))
                mismatch = saved and saved != ip
                tip.configure(text=("本次出口与上次检测不同，可能存在分流。 " if mismatch else "") +
                              "分数越低风险越低。此结果仅供参考，无法保证网站放行。")
            size_dialog()
        def check():
            ip = selected.get()
            for r in radios:
                r.configure(state="disabled")
            btn.configure(state="disabled", text="检测中…")
            meter.delete("all")
            score_label.configure(text="正在查询 ProxyCheck…", fg=PRIMARY)
            info.configure(text=ip or "使用本次请求出口")
            tip.configure(text="本次查询不会改变代理或切卡设置。")
            def work():
                try:
                    result = ip_risk.query(ip)
                except ip_risk.Unavailable as exc:
                    self.post(lambda error=str(exc): done(None,error))
                except Exception:
                    self.post(lambda: done(None,"服务暂时不可用，请稍后重试。"))
                else:
                    self.post(lambda: done(result,""))
            self.run_bg(work)
        for r in radios:
            r.configure(command=reset)
        btn = self._button(bottom,"开始检测",check,kind="primary",width=120)
        btn.pack(side="right")
        self._button(bottom,"关闭",win.destroy).pack(side="right",padx=(0,10))
        size_dialog()
        win.deiconify()
        self._show_modal(win)

    def show_log(self, date=None):
        tk, ttk = self.tk, self.ttk
        win = tk.Toplevel(self.root)
        win.title("检测日志" + (f" · {date}" if date else ""))
        win.configure(bg=BG)
        head = tk.Frame(win, bg=BG)
        head.pack(fill="x", padx=24, pady=(18, 10))
        hl = tk.Frame(head, bg=BG)
        hl.pack(side="left")
        self._label(hl, "检测日志 · " + ("按天归档" if date else "最近记录"), size=15, bold=True,
                    fg=TEXT, bg=BG).pack(anchor="w")
        sub_txt = (f"{date} · logs/{date}.log" if date else "watch.log 最近记录 · 行首为时间，方括号为出口判定")
        self._label(hl, sub_txt, size=9, fg=FAINT, bg=BG).pack(anchor="w", pady=(2, 0))
        self._button(head, "关闭", win.destroy, kind="gray").pack(side="right")
        self._button(head, "导出当日 CSV" if date else "导出全部 CSV",
                     lambda: self.export_log_csv(date or "all", parent=win), kind="tint").pack(side="right", padx=(0, 8))
        body = self._card(win, radius=16)
        body.pack(fill="both", expand=True, padx=24, pady=(0, 20))
        txt = tk.Text(body.body, bg=CARD, fg=TEXT, relief="flat", bd=0, wrap="word", font=("Consolas", 9),
                      padx=sp(10), pady=sp(8), highlightthickness=0, selectbackground="#dcecff",
                      selectforeground=TEXT, spacing1=sp(2), spacing3=sp(2))
        ysb = ttk.Scrollbar(body.body, orient="vertical", command=txt.yview)
        txt.configure(yscrollcommand=ysb.set)
        txt.pack(side="left", fill="both", expand=True)
        ysb.pack(side="right", fill="y")
        txt.tag_configure("err", foreground="#c01c10")
        txt.tag_configure("warn", foreground="#a05a00")
        txt.tag_configure("ok", foreground="#1e7b34")
        txt.tag_configure("info", foreground="#3f3bbf")
        txt.tag_configure("dim", foreground=FAINT)
        if date:
            content = watch.read_archive(date)
            content = content if content is not None else "（没有找到该日归档）"
        else:
            try:
                content = LOG_FILE.read_text(encoding="utf-8", errors="replace") if LOG_FILE.exists() else ""
            except Exception:
                content = ""
            content = content or "（暂无日志记录）"
        lines = content.splitlines() or [""]
        for i, line in enumerate(lines):
            if any(k in line for k in ("[ERROR]", "Traceback", "失败", "ERROR", "FAILED")):
                tag = "err"
            elif "[VPN]" in line:
                tag = "info"
            elif any(k in line for k in ("[SWITCH]", "切换", "矫正")):
                tag = "warn"
            elif any(k in line for k in ("恢复", "成功", "SUCCESS")):
                tag = "ok"
            else:
                tag = ""
            txt.insert("end", line + ("\n" if i < len(lines) - 1 else ""), tag)
        txt.configure(state="disabled")
        self._place_dialog(win, sp(980), sp(650))
        try:
            win.minsize(sp(740), sp(470))
        except Exception:
            pass
        self._show_modal(win)
        try:
            txt.focus_set()
        except Exception:
            pass

    def show_archives(self):
        tk = self.tk
        win = tk.Toplevel(self.root)
        win.title("按天归档")
        win.configure(bg=BG)
        head = tk.Frame(win, bg=BG)
        head.pack(fill="x", padx=24, pady=(18, 10))
        hl = tk.Frame(head, bg=BG)
        hl.pack(side="left")
        self._label(hl, "按天归档", size=15, bold=True, fg=TEXT, bg=BG).pack(anchor="w")
        self._label(hl, "logs/日期.log · 可查看或导出为 CSV", size=9, fg=FAINT, bg=BG).pack(anchor="w", pady=(2, 0))
        self._button(head, "关闭", win.destroy, kind="gray").pack(side="right")
        body = tk.Frame(win, bg=BG)
        body.pack(fill="both", expand=True, padx=24, pady=(0, 20))
        try:
            archives = watch.list_archives()
        except Exception:
            archives = []
        if archives:
            for a in archives:
                row = self._card(body, radius=14, pad=6)
                row.pack(fill="x", pady=(0, 8))
                left = tk.Frame(row.body, bg=CARD)
                left.pack(side="left", padx=10, pady=6)
                self._label(left, str(a.get("date")), size=10, bold=True, fg=TEXT, bg=CARD).pack(side="left")
                self._label(left, f"  {a.get('lines')} 条 · {fmt_bytes(a.get('bytes'))}", size=9, fg=FAINT,
                            bg=CARD).pack(side="left")
                btns = tk.Frame(row.body, bg=CARD)
                btns.pack(side="right", padx=8)
                self._button(btns, "查看", lambda d=a.get("date"): self.show_log(d), kind="tint").pack(side="left", padx=(0, 6))
                self._button(btns, "导出 CSV", lambda d=a.get("date"): self.export_log_csv(d, parent=win),
                             kind="tiny").pack(side="left")
        else:
            self._label(body, "还没有按天归档。产生检测记录后会自动写入 logs/日期.log", size=10, fg=MUTED,
                        bg=BG).pack(anchor="w", pady=10)
        self._place_dialog(win, sp(650), sp(510))
        try:
            win.minsize(sp(530), sp(370))
        except Exception:
            pass
        self._show_modal(win)

    # ------------------------------------------------------------ 渲染
    def _update_banners(self, d, st, normal, is_vpn):
        settings = d.get("settings") or {}
        hold_show = (
            d.get("lock_enabled") is True
            and bool(settings.get("manual_target"))
            and settings.get("manual_target") != (d.get("lock") or {}).get("key")
        )
        local = d.get("local_network") or ""
        signature=(local,d.get("lock_enabled"),normal,is_vpn,hold_show,settings.get("manual_target"),(d.get("lock") or {}).get("key"),
                   str(st.get("vpn")),d.get("game_mode"),d.get("game_auto"),d.get("game_mode_manual"),tuple(d.get("game_detected") or []))
        if signature == getattr(self,"_banner_key",None):
            return
        self._banner_key = signature
        self.exit_caption.configure(
            text=(local + "  |  " if local else "") + "上次检测的公网出口",
            fg=ST["vpn"][1] if local else FAINT)
        for child in self.banners.pack_slaves():
            child.pack_forget()
        self.banners.configure(height=1)
        if normal:
            self._bar_labels[self.normal_bar].configure(
                text="当前为普通网络（未连接随身 WiFi 设备）：公网出口检测、延迟与事件时间线正常；自动切卡与设备遥测不可用。")
            self.normal_bar.pack(fill="x", pady=(0, 8))
        if local or is_vpn:
            parts = [local] if local else []
            proxy = (st.get("vpn") or {}).get("system_proxy")
            if _proxy_changed(local, st):
                parts.append("系统代理状态与上次记录不同，请重新检测出口")
            elif proxy == "unverified":
                parts.append("代理请求未成功，已暂停自动切卡，请检查代理客户端或代理规则")
            elif proxy == "verified":
                parts.append("已通过系统代理查到出口，分流时其他应用的出口可能不同。已跳过自动切卡")
            elif is_vpn:
                reasons = (st.get("vpn") or {}).get("reasons") or []
                parts.append("上次检测为 VPN / 代理出口，已跳过自动切卡")
                if reasons:
                    parts.append("，".join(reasons))
            else:
                parts.append("仅配置 PAC 或虚拟网卡在线时，实际查询可能仍走运营商网络")
            if not d.get("lock_enabled"):
                parts.append("点击「立即检测」更新出口")
            self._bar_labels[self.vpn_bar].configure(text="  ·  ".join(parts))
            self.vpn_bar.pack(fill="x", pady=(0, 8))
        if hold_show:
            manual = settings.get("manual_target") or ""
            lock = d.get("lock") or {}
            self._bar_labels[self.hold_bar].configure(
                text=f"手动切换暂停中：当前停在{TARGET_LABEL.get(manual, manual)} · 自动锁定到{lock.get('name') or '目标'} 已暂停")
            self.hold_btn.pack_forget()
            self.hold_btn.pack(side="right", padx=(6, 10), pady=4)
            self.hold_bar.pack(fill="x", pady=(0, 8))
        if d.get("game_mode"):
            names = "、".join(d.get("game_detected") or [])
            if d.get("game_auto"):
                text = ("自动检测到游戏正在运行" + (f"：{names}" if names else "") +
                        " · 已开启游戏模式并暂停自动切换网络" +
                        ("（手动游戏模式也已开启）" if d.get("game_mode_manual") else "") +
                        "；退出游戏后仅恢复开启前的状态，不改动自动锁定等开关。")
                self.game_off_btn.pack_forget()
                if d.get("game_mode_manual"):
                    self.game_off_btn.pack(side="right", padx=(6, 10), pady=4)
            else:
                text = "游戏模式已开启：仅按频率检测，不会自动切换网络，也不会触发设备侧自动矫正。"
                self.game_off_btn.pack_forget()
                self.game_off_btn.pack(side="right", padx=(6, 10), pady=4)
            self._bar_labels[self.game_bar].configure(text=text)
            self.game_bar.pack(fill="x", pady=(0, 8))

    @staticmethod
    def _matches_lock(st, lock):
        if not lock or not st or not st.get("cls") or st.get("cls") in ("vpn", "unknown"):
            return True
        return st.get("cls") == lock.get("key")

    def render(self, d):
        st = d.get("state") or {}
        settings = d.get("settings") or {}
        tel = d.get("telemetry") or {}
        lock = d.get("lock") or {}
        normal = bool(d.get("normal_net"))
        alive = bool(d.get("watcher_alive"))
        cls = st.get("cls") or ""
        is_vpn = st.get("status") == "vpn" or cls == "vpn"
        try:
            storage = tel.get("storage") or {}
            if storage:
                used = int(storage.get("used_bytes") or 0)
                lim = int(storage.get("limit_bytes") or 0)
                if lim > 0:
                    self.storage_lbl.configure(
                        text=f"运行数据占用：{fmt_bytes(used)} / 上限 {fmt_bytes(lim)}（日志、归档与指标超过上限时自动清理最旧的数据，不删除导出的 CSV）")
                else:
                    self.storage_lbl.configure(text=f"运行数据占用：{fmt_bytes(used)}（未设置上限）")
        except Exception:
            pass

        if time.time() >= self._ui_hold_until:
            _sync(self.lock_var, d.get("lock_enabled") is True)
            _sync(self.autostart_var, bool(d.get("autostart_enabled")))
            _sync(self.game_var, bool(d.get("game_mode_manual")))
            _sync(self.game_detect_var, d.get("game_detect") is not False)
            _sync(self.target_var, TARGET_LABEL.get(lock.get("key") or "mobile", "中国移动"))
            _sync(self.interval_var, f"每 {d.get('interval_min') or 15} 分钟")

        if lock.get("key"):
            if normal:
                self.lock_desc.configure(
                    text="当前使用普通网络，仅检测出口，不会自动切卡。")
            else:
                self.lock_desc.configure(
                    text=(f"出口偏离目标时，自动切回{lock.get('name')}。" if d.get("lock_enabled") else "当前仅手动检测和切卡。开启后将按设定频率巡检。"))
        else:
            self.lock_desc.configure(text="开启后按频率巡检，出口不是锁定目标时自动矫正；关闭则仅保留手动检测与切换")

        if not alive:
            pill_text, pbg, pfg, pdot = "托盘未运行", *ST["bad"]
        elif d.get("game_mode"):
            ctx = "自动" if (d.get("game_auto") and not d.get("game_mode_manual")) else "不自动切换"
            pill_text, pbg, pfg, pdot = f"游戏模式 · {ctx}", *ST["game"]
        elif d.get("lock_enabled") is not True:
            pill_text, pbg, pfg, pdot = "自动锁定已关闭", *ST["warn"]
        elif normal:
            pill_text, pbg, pfg, pdot = "普通网络 · 仅检测不切卡", *ST["info"]
        else:
            pill_text, pbg, pfg, pdot = (f"锁定{lock.get('name') or '目标'} · 每 {d.get('interval_min') or 15} 分钟",
                                         *ST["ok"])
        self.pill_lbl.configure(text=pill_text, bg=pbg, fg=pfg, dot=pdot)
        try:
            if alive and self.start_btn.winfo_manager():
                self.start_btn.pack_forget()
            elif not alive and not self.start_btn.winfo_manager():
                self.start_btn.pack(side="right", padx=(0, 10))
        except Exception:
            pass

        self._update_banners(d, st, normal, is_vpn)

        dot_cls = ""
        badge_text, badge_bg, badge_fg = "等待首次检测", ST["neutral"][0], ST["neutral"][1]
        if is_vpn:
            dot_cls = "vpn"
            if st.get("action") == "switched":
                badge_text, badge_bg, badge_fg = "已手动切换（VPN 下按设备侧确认）", ST["ok"][0], ST["ok"][1]
                dot_cls = "ok"
            elif st.get("action") == "failed":
                badge_text, badge_bg, badge_fg = "手动切换失败", ST["warn"][0], ST["warn"][1]
            elif st.get("action") == "pending":
                badge_text, badge_bg, badge_fg = "切换尚未生效", ST["warn"][0], ST["warn"][1]
            else:
                badge_text = "待确认 · 已暂停自动切卡" if (st.get("vpn") or {}).get("system_proxy") == "unverified" else "VPN/代理 · 已跳过判定"
                badge_bg, badge_fg = ST["vpn"][0], ST["vpn"][1]
        elif st.get("action") == "switched":
            dot_cls = "ok"
            badge_text = ("已手动切换到" if st.get("mode") == "manual" else "已自动矫正到") + (st.get("carrier") or "")
            badge_bg, badge_fg = ST["ok"][0], ST["ok"][1]
        elif st.get("action") == "failed":
            badge_text = "手动切换失败" if st.get("mode") == "manual" else "自动矫正失败"
            badge_bg, badge_fg = ST["warn"][0], ST["warn"][1]
        elif st.get("action") == "pending":
            badge_text, badge_bg, badge_fg = "切换尚未生效", ST["warn"][0], ST["warn"][1]
        elif (not normal) and d.get("lock_enabled") is True and lock.get("name") and st.get("time") and not self._matches_lock(st, lock):
            dot_cls = "warn"
            badge_text, badge_bg, badge_fg = f"偏离锁定目标：{lock.get('name')}", ST["warn"][0], ST["warn"][1]
        elif st.get("status") == "unknown" or (st.get("status") and not cls) or not st.get("time"):
            if st.get("time"):
                dot_cls = "warn"
                badge_text, badge_bg, badge_fg = "查询失败", ST["warn"][0], ST["warn"][1]
        elif normal:
            dot_cls = "ok" if st.get("time") else ""
            badge_text, badge_bg, badge_fg = "普通网络 · 仅监测", ST["neutral"][0], ST["neutral"][1]
        elif d.get("lock_enabled") is True and lock.get("name"):
            dot_cls = "ok"
            badge_text, badge_bg, badge_fg = "已锁定目标", ST["ok"][0], ST["ok"][1]
        elif d.get("lock_enabled") is not True:
            dot_cls = "warn"
            badge_text, badge_bg, badge_fg = "自动锁定已关闭 · 手动检测", ST["neutral"][0], ST["neutral"][1]
        else:
            dot_cls = "ok" if st.get("time") else ""
            badge_text, badge_bg, badge_fg = "当前出口", ST["neutral"][0], ST["neutral"][1]
        device = d.get("device") or {}
        carrier = device.get("carrier") if d.get("device_live") and not normal else None
        if not carrier or carrier == "未知":
            carrier = st.get("carrier") if not is_vpn else None
        _sync(self.switch_var,carrier or ("未知运营商" if st.get("time") else "待检测"))
        local = d.get("local_network") or ""
        changed = _proxy_changed(local, st)
        headline = st.get("carrier") or ("未知" if st.get("time") else "—")
        if changed:
            headline = "系统代理已启用" if "系统代理已启用" in local else "系统代理已关闭"
            dot_cls = "warn"
            badge_text, badge_bg, badge_fg = "出口待检测", ST["warn"][0], ST["warn"][1]
        self.carrier_lbl.configure(text=headline)
        self.badge_lbl.configure(text=badge_text, bg=badge_bg, fg=badge_fg, dot={"ok":GREEN,"warn":ORANGE,"vpn":INDIGO,"bad":RED}.get(dot_cls,"#94a6bc"))
        self.meta_vals["出口 IP"].configure(text="—" if changed else st.get("ip") or "—")
        desc_full = "点击「立即检测」刷新出口" if changed else tidy_desc(st.get("desc") or "")
        self._hero_desc_full = desc_full
        cn, en = split_desc(desc_full)
        if cn and en:
            desc_show = cn + "\n" + shorten(en, 34)
        elif desc_full:
            desc_show = shorten(desc_full, 44)
        else:
            desc_show = "—"
        self.meta_vals["识别信息"].configure(text=desc_show)
        self.meta_vals["上次检测"].configure(text=st.get("time") or "—")
        patrol_on = alive and d.get("lock_enabled") is True
        self.deadline = (time.time() + float(d.get("next_seconds"))) if (patrol_on and d.get("next_seconds") is not None) else 0.0
        self._update_countdown()

        dev = d.get("device")
        live = bool(d.get("device_live"))
        count = (dev or {}).get("client_count")
        if count is None:
            count = len((dev or {}).get("clients") or [])
        self.client_count.configure(text=(f"{count} 台" + ("" if live else " · 上次记录")) if dev and not normal else "")
        if normal:
            self.dev_title.configure(text="未连接随身 WiFi 设备（当前为普通网络）")
            self.dev_badge.configure(text="普通网络", bg=ST["info"][0], fg=ST["info"][1])
            for k in self.dev_vals:
                self.dev_vals[k].configure(text="不适用" if k=="本机今日流量" else "—")
            self._iccid_full = ""
            self._clients_full = ""
            self.dev_clients.configure(text="当前为普通网络，未连接随身 WiFi 设备，无设备连接信息")
            self._update_live_speed(d, False, normal)
        elif dev:
            self.dev_title.configure(text=(dev.get("snet") or dev.get("carrier") or "设备") + (" · 实时" if live else "（上次记录）"))
            if dev.get("carrier") and dev.get("carrier") != "未知":
                btxt = "设备侧：" + dev.get("carrier")
            elif dev.get("snet"):
                btxt = "设备侧：" + dev.get("snet")
            else:
                btxt = "设备侧"
            self.dev_badge.configure(text=btxt, bg=ST["neutral"][0], fg=ST["neutral"][1])
            self.dev_vals["设备当前选用卡片"].configure(text=dev.get("snet") or "—")
            self.dev_vals["设备侧运营商"].configure(text=dev.get("carrier") or "—")
            sig_txt = signal_text(dev.get("sig_dbm"), dev.get("sig_pct"))
            if dev.get("sig_type") and not sig_txt.startswith("无信号"):
                sig_txt += " · " + dev.get("sig_type")
            self.dev_vals["信号强度"].configure(text=sig_txt)
            self.dev_vals["网络 / 频段"].configure(text=" · ".join([x for x in (dev.get("sig_type"), dev.get("band")) if x]) or "—")
            self.dev_vals["WiFi 名称"].configure(text=dev.get("ssid") or "—")
            pows = []
            if dev.get("battery") is not None:
                pows.append(f"{dev.get('battery')}%" + (" · 充电中" if dev.get("charging") else ""))
            if dev.get("temp") is not None:
                pows.append(f"{dev.get('temp')}℃")
            self.dev_vals["电池 / 温度"].configure(text=" · ".join(pows) or "—")
            self._update_live_speed(d, live, normal)
            traffic = tel.get("traffic") or {}
            self.dev_vals["本机今日流量"].configure(text=fmt_bytes((traffic.get("rx_bytes") or 0)+(traffic.get("tx_bytes") or 0)) if traffic else "—")
            self._iccid_full = str(dev.get("iccid") or "")
            self._render_iccid()
            self.dev_vals["设备运行时长"].configure(text=fmt_duration(dev.get("uptime")) if dev.get("uptime") is not None else "—")
            cs = dev.get("clients") if isinstance(dev.get("clients"), list) else []
            self._clients_full = ""
            if cs:
                parts, fulls = [], []
                for c in cs:
                    name = c.get("name") or ""
                    if not name or re.fullmatch(r"(?:[0-9a-fA-F]{2}[:-]){5}[0-9a-fA-F]{2}", name.strip()):
                        name = "未知设备"
                    ip, mac = c.get("ip"), c.get("mac")
                    parts.append(name + (f" · {ip}" if ip else ""))
                    fulls.append(name + (f" · {mac}" if mac else "") + (f" · {ip}" if ip else ""))
                self.dev_clients.configure(text="\n".join(f"{i:02d}    {part}" for i,part in enumerate(parts,1)))
                if any(c.get("mac") for c in cs):
                    self._clients_full = "已连接设备：\n" + "\n".join(fulls)
            else:
                self.dev_clients.configure(text="暂无已连接设备列表")
        elif d.get("device_pending"):
            self.dev_title.configure(text="正在读取随身 WiFi 设备…")
            self.dev_badge.configure(text="连接中", bg=ST["neutral"][0], fg=ST["neutral"][1])
            self._update_live_speed(d, False, normal)
        else:
            self.dev_title.configure(text="未连上随身 WiFi 设备")
            self.dev_badge.configure(text="设备不可达", bg=ST["warn"][0], fg=ST["warn"][1])
            for k in self.dev_vals:
                self.dev_vals[k].configure(text="—")
            self._iccid_full = ""
            self._clients_full = ""
            self.dev_clients.configure(text="设备不可达")
            self._update_live_speed(d, False, normal)

        for key, label in self.rates.items():
            value = fmt_bytes(self._live_speed[key]) + "/s" if getattr(self, "_has_rate",False) else "—"
            label.configure(text=value)
        self.set_busy(self.busy)

        if self.seg._idx == 1:
            self.render_latency(tel, d, normal)
            self.render_traffic(tel, dev, live, normal)
            self.render_health(tel, dev, normal)
        if self.seg._idx == 2:
            self.render_timeline(tel)
            self.render_history(d.get("history") or [])

    def _update_live_speed(self, d, live=None, normal=None):
        """实时速率取自本机默认出口网卡的累计字节（GetIfTable2），不依赖随身 WiFi 设备。"""
        net = d.get("net") if isinstance(d, dict) else None
        if net and net.get("in") is not None and net.get("out") is not None:
            now_t = float(net.get("t") or 0.0)
            p = self._prev_live
            if p and p.get("t") == now_t:
                return
            self._live_speed = {"up": 0.0, "down": 0.0}
            self._has_rate = False
            if p and p.get("idx") == net.get("idx") and p.get("in") is not None:
                dt = now_t - p["t"]
                du = net["out"] - p["out"]
                dd = net["in"] - p["in"]
                if dt >= 0.3 and du >= 0 and dd >= 0:
                    self._live_speed = {"up": du / dt, "down": dd / dt}
                    self._has_rate = True
            self._prev_live = {"t": now_t, "idx": net.get("idx"), "in": net["in"], "out": net["out"]}
        else:
            self._prev_live = None
            self._has_rate = False
            self._live_speed = {"up": 0.0, "down": 0.0}

    def _update_countdown(self):
        d = self.latest
        if not d:
            return
        if not d.get("watcher_alive"):
            _sync(self.next_var, "托盘未运行")
            return
        if d.get("lock_enabled") is not True:
            _sync(self.next_var, "自动锁定已关闭")
            return
        if not self.deadline:
            _sync(self.next_var, d.get("next_time") or "—")
            return
        remain = self.deadline - time.time()
        if remain <= 0:
            _sync(self.next_var, "即将检测…")
        else:
            _sync(self.next_var, f"{d.get('next_time') or ''}（{fmt_countdown(remain)}）")

    # ---------------- 遥测渲染
    def render_latency(self, tel, d, normal):
        lat = tel.get("latency") or []
        self._lat_data = lat
        last = lat[-1] if lat else None
        gwv, gws, _ = self.gw_val
        netv, nets, _ = self.net_val
        ltv, lts, _ = self.lat_last
        if not last:
            gwv.configure(text="—", fg=TEXT)
            gws.configure(text="未连接随身 WiFi" if normal else "等待巡检采样")
            netv.configure(text="—", fg=TEXT)
            nets.configure(text="等待巡检采样")
            ltv.configure(text="—")
            lts.configure(text="每次完整巡检后记录")
            self.lat_summary.configure(text="暂无采样")
            self.lat_legend.configure(text="普通网络下仅检测公网延迟" if normal else "等待首次采样")
            self._draw_latency()
            return
        gw_loss = last.get("gw_loss")
        if last.get("gw_ms") is None and gw_loss is None:
            gwv.configure(text="不适用", fg=FAINT)
            gws.configure(text="未连接随身 WiFi（不监测网关）")
        else:
            gwv.configure(text="不可达" if last.get("gw_ms") is None else f"{float(last.get('gw_ms')):.1f} ms",
                          fg="#d70015" if (gw_loss or 0) >= 100 else ("#c93400" if (gw_loss or 0) > 0 else TEXT))
            gws.configure(text=f"丢包 {gw_loss}%" if gw_loss is not None else "丢包 —")
        net_loss = last.get("net_loss")
        netv.configure(text="不可达" if last.get("net_ms") is None else f"{float(last.get('net_ms')):.1f} ms",
                       fg="#d70015" if (net_loss or 0) >= 100 else ("#c93400" if (net_loss or 0) > 0 else TEXT))
        nets.configure(text=f"丢包 {net_loss}%" + (f" · {last.get('target') or '公网'}"))
        ltv.configure(text=str(last.get("t") or "")[11:19])
        self.lat_summary.configure(text=f"共 {len(lat)} 条采样")
        if normal and not any(s.get("gw_ms") is not None for s in lat[-10:]):
            self.lat_legend.configure(text="普通网络下仅检测公网延迟 · 最近 48 次采样")
        else:
            self.lat_legend.configure(text="纵轴为毫秒 · 最近 48 次采样")
        self._draw_latency()

    @staticmethod
    def _series_runs(data, key):
        runs, cur = [], []
        for i, s in enumerate(data):
            v = s.get(key)
            if v is None:
                if cur:
                    runs.append(cur)
                    cur = []
            else:
                cur.append((i, float(v)))
        if cur:
            runs.append(cur)
        return runs

    def _draw_latency(self):
        c = self.lat_canvas
        if c is None:
            return
        try:
            signature = (c.winfo_width(), c.winfo_height(), self._lat_data)
            if signature == getattr(c, "_last_chart", None):
                return
            c._last_chart = signature
            if min(c.winfo_width(), c.winfo_height()) < 10:
                return
            c.delete("all")
            c._plot = None
            W = max(200, c.winfo_width() / SCALE)
            H = max(80, (c.winfo_height() / SCALE) or 150)
        except Exception:
            return
        lat = self._lat_data
        if not lat:
            c.create_text(W / 2, H / 2 + 4, text="下一次巡检后开始记录延迟与丢包", fill=FAINT,
                          font=(self.family, 9))
            return
        plot = PlotLayer(c)
        PL, PR, PT, PB = 68, 18, 16, 24
        vals = []
        for s in lat:
            if s.get("gw_ms") is not None:
                vals.append(s["gw_ms"])
            if s.get("net_ms") is not None:
                vals.append(s["net_ms"])
        raw_max = max([10.0] + vals)
        ymax = max(50.0, __import__("math").ceil(raw_max * 1.15 / 10.0) * 10.0)
        n = len(lat)

        def X(i):
            return (PL + (W - PR)) / 2.0 if n <= 1 else PL + (W - PL - PR) * i / (n - 1)

        def Y(v):
            return H - PB - (min(float(v), ymax) / ymax) * (H - PT - PB)

        base = H - PB
        # 面积填充（公网延迟）
        for run in self._series_runs(lat, "net_ms"):
            pts = [X(run[0][0]), base]
            for i, v in run:
                pts.extend([X(i), Y(v)])
            pts.extend([X(run[-1][0]), base])
            if len(run) >= 2:
                plot.create_polygon(*pts, fill="#e4f6fa", outline="")
        # 网格与纵轴刻度（单位只在顶部标注一次，不再在右侧重复）
        for k in (0, 0.5, 1.0):
            y = Y(ymax * k)
            plot.create_line(PL, y, W - PR, y, fill="#f0f0f3")
            lab = f"{int(ymax)} ms" if k == 1.0 else f"{int(ymax * k)}"
            c.create_text(PL - 8, y, text=lab, anchor="e", fill=FAINT, font=(self.family, 9))
        # 横轴时间刻度（首 / 中 / 末）
        ticks = [(0, "center")] if n <= 1 else [(0, "w"), (n // 2, "center"), (n - 1, "e")]
        for idx, anchor in ticks:
            tstr = str(lat[idx].get("t") or "")
            label = tstr[11:16] if len(tstr) >= 16 else tstr
            c.create_text(X(idx), base + 12, text=label, anchor=anchor, fill=FAINT, font=(self.family, 9))
        # 折线
        for key, color in (("gw_ms", PRIMARY), ("net_ms", TEAL)):
            for run in self._series_runs(lat, key):
                if len(run) >= 2:
                    pts = []
                    for i, v in run:
                        pts.extend([X(i), Y(v)])
                    plot.create_line(*pts, fill=color, width=2, capstyle=tk.ROUND, joinstyle=tk.ROUND)
                else:
                    i, v = run[0]
                    plot.create_oval(X(i) - 2.5, Y(v) - 2.5, X(i) + 2.5, Y(v) + 2.5, fill=color, outline="")
        # 末端标记点
        lastp = lat[-1]
        for key, color in (("gw_ms", PRIMARY), ("net_ms", TEAL)):
            v = lastp.get(key)
            if v is not None:
                plot.create_oval(X(n - 1) - 4, Y(v) - 4, X(n - 1) + 4, Y(v) + 4, fill="#ffffff", outline=color, width=2)
        plot.finish()

    def render_traffic(self, tel, dev, live, normal):
        tr = tel.get("traffic") or {}
        has_rate = bool(getattr(self, "_has_rate", False))
        speed = self._live_speed
        self.sp_down[0].configure(text=(fmt_bytes(speed["down"]) + "/s") if has_rate else "—")
        self.sp_up[0].configure(text=(fmt_bytes(speed["up"]) + "/s") if has_rate else "—")
        alias = str(tr.get("alias") or "")
        self.speed_src.configure(text=("本机网卡 " + alias + " · 实时采样") if alias else "本机网卡 · 实时采样")
        self.today_rx[0].configure(text=fmt_bytes(tr.get("rx_bytes") or 0))
        self.today_tx[0].configure(text=fmt_bytes(tr.get("tx_bytes") or 0))
        today_sub = "本机今日累计（程序运行期间）"
        self.today_rx[1].configure(text=today_sub)
        self.today_tx[1].configure(text=today_sub)
        if dev and dev.get("data_up") is not None and not normal:
            self.dev_total.configure(
                text=f"设备自报累计（固件计数器，仅供参考）：上行 {fmt_bytes(dev.get('data_up'))} · 下行 {fmt_bytes(dev.get('data_down'))}")
        elif normal:
            self.dev_total.configure(text="设备自报累计：—（未连接随身 WiFi 设备）")
        else:
            self.dev_total.configure(text="设备自报累计：—")
        days = (tr.get("days") or [])[-7:][::-1]
        self.days_lbl.configure(text="  ·  ".join(
            f"{str(x.get('date') or '')[5:]} ↑{fmt_bytes(x.get('tx'))} ↓{fmt_bytes(x.get('rx'))}" for x in days
        ) if days else "")
        self._sp_data = (tr.get("samples") or [])[-40:]
        self._sp_normal = False
        self._draw_speed()

    def _draw_speed(self):
        c = self.sp_canvas
        if c is None:
            return
        try:
            signature = (c.winfo_width(), c.winfo_height(), self._sp_data,self._sp_normal)
            if signature == getattr(c, "_last_chart", None):
                return
            c._last_chart = signature
            if min(c.winfo_width(), c.winfo_height()) < 10:
                return
            c.delete("all")
            c._plot = None
            W = max(160, c.winfo_width() / SCALE)
            H = max(60, (c.winfo_height() / SCALE) or 106)
        except Exception:
            return
        sp = self._sp_data
        if len(sp) < 2:
            c.create_text(W / 2, H / 2, text="采样积累中：每分钟记录一次本机网速",
                          fill=FAINT, font=(self.family, 9))
            return
        mx = 1.0
        for p in sp:
            mx = max(mx, float(p.get("up") or 0), float(p.get("down") or 0))
        mx *= 1.15
        plot = PlotLayer(c)
        PL, PR, PT, PB = 88, 14, 12, 22
        n = len(sp)
        SX = lambda i: PL + (W - PL - PR) * i / (n - 1)
        SY = lambda v: H - PB - (max(0.0, min(mx, float(v or 0))) / mx) * (H - PT - PB)
        base = H - PB

        def axis_lab(v, unit=False):
            if mx >= 1048576:
                s_, u_ = f"{v / 1048576.0:.1f}", "MB/s"
            elif mx >= 1024:
                s_, u_ = f"{v / 1024.0:.0f}", "KB/s"
            else:
                s_, u_ = f"{v:.0f}", "B/s"
            return (s_ + " " + u_) if unit else s_

        pts = [SX(0), base]
        for i, p in enumerate(sp):
            pts.extend([SX(i), SY(p.get("down"))])
        pts.extend([SX(n - 1), base])
        plot.create_polygon(*pts, fill="#e4f6fa", outline="")
        # 网格与纵轴刻度（画在面积之上，保持可见）
        for k in (0.0, 0.5, 1.0):
            y = H - PB - k * (H - PT - PB)
            plot.create_line(PL, y, W - PR, y, fill="#e9eef2" if k > 0 else "#e2e9f3")
            if k == 1.0:
                lab = axis_lab(mx, True)
            elif k == 0.0:
                lab = "0"
            else:
                lab = axis_lab(mx * 0.5)
            c.create_text(PL - 8, y, text=lab, anchor="e", fill=FAINT, font=(self.family, 9))

        def tlabel(p):
            try:
                ts = p.get("t")
                if isinstance(ts,str) and ":" in ts:
                    return ts.split()[-1][:5]
                return datetime.fromtimestamp(float(ts)).strftime("%H:%M")
            except Exception:
                return ""

        for idx, anchor in ((0, "w"), (n // 2, "center"), (n - 1, "e")):
            c.create_text(SX(idx), base + 12, text=tlabel(sp[idx]), anchor=anchor, fill=FAINT,
                          font=(self.family, 9))
        for key, color in (("down", TEAL), ("up", ORANGE)):
            pts = []
            for i, p in enumerate(sp):
                pts.extend([SX(i), SY(p.get(key))])
            if len(pts) >= 4:
                plot.create_line(*pts, fill=color, width=2, capstyle=tk.ROUND, joinstyle=tk.ROUND)
        plot.finish()

    def render_health(self, tel, dev, normal):
        h = tel.get("health") or {}
        bv, bs, _ = self.batt_val
        tv, tsub, _ = self.temp_val
        msgs = h.get("messages") or []
        self._bh_data = tel.get("battery_history") or []
        self._bh_normal = bool(normal)
        try:
            if self._bh_data:
                ts0 = float(self._bh_data[0].get("ts") or 0)
                ts1 = float(self._bh_data[-1].get("ts") or 0)
                span = max(0, int(ts1 - ts0))
                tail = " · 历史" if normal else ""
                self.bh_summary.configure(
                    text=f"{len(self._bh_data)} 条采样" + (f" · 近 {watch.fmt_duration(span)}" if span > 0 else "") + tail)
            else:
                self.bh_summary.configure(text="暂无历史采样")
        except Exception:
            pass
        self._draw_battery()
        if normal or (h.get("battery") is None and h.get("temp") is None):
            bv.configure(text="—", fg=TEXT)
            bs.configure(text="未连接设备")
            tv.configure(text="—", fg=TEXT)
            tsub.configure(text="未连接设备")
            self.health_badge.configure(text="未连接设备", bg=ST["neutral"][0], fg=ST["neutral"][1])
            self.health_msg.configure(text="当前为普通网络（未连接随身 WiFi），无电量与温度数据", fg=MUTED)
            return
        if h.get("battery") is not None:
            bv.configure(text=f"{h.get('battery')}%",
                         fg=("#d70015" if h.get("battery_level") == "bad" else ("#c93400" if h.get("battery_level") == "warn" else TEXT)))
            bs.configure(text="充电中" if h.get("charging") else ("电量告急" if h.get("battery_level") == "bad" else ("电量偏低" if h.get("battery_level") == "warn" else "放电中")))
        else:
            bv.configure(text="—", fg=TEXT)
            bs.configure(text="无数据")
        if h.get("temp") is not None:
            tv.configure(text=f"{h.get('temp')}℃",
                         fg=("#d70015" if h.get("temp_level") == "bad" else ("#c93400" if h.get("temp_level") == "warn" else TEXT)))
            tsub.configure(text="温度偏高" if h.get("temp_level") == "bad" else ("偏热" if h.get("temp_level") == "warn" else "温度正常"))
        else:
            tv.configure(text="—", fg=TEXT)
            tsub.configure(text="无数据")
        if msgs:
            sty = ST["bad"] if h.get("level") == "bad" else ST["warn"]
            self.health_badge.configure(text="需要处理" if h.get("level") == "bad" else "有提醒",
                                         bg=sty[0], fg=sty[1])
            self.health_msg.configure(text="提醒：" + "；".join(msgs), fg=sty[1])
        else:
            self.health_badge.configure(text="状态良好", bg=ST["ok"][0], fg=ST["ok"][1])
            self.health_msg.configure(text="设备电量与温度状态正常", fg=MUTED)

    def _draw_battery(self):
        c = self.bh_canvas
        if c is None:
            return
        try:
            signature = (c.winfo_width(), c.winfo_height(), self._bh_data,self._bh_normal)
            if signature == getattr(c, "_last_chart", None):
                return
            c._last_chart = signature
            if min(c.winfo_width(), c.winfo_height()) < 10:
                return
            c.delete("all")
            c._plot = None
            W = max(240, c.winfo_width() / SCALE)
            H = max(90, (c.winfo_height() / SCALE) or 160)
        except Exception:
            return
        hist = self._bh_data or []
        if not hist:
            c.create_text(
                W / 2, H / 2,
                text=("普通网络下不采集设备电量和温度"
                      if self._bh_normal else "连接随身 WiFi 后每分钟采样一次"),
                fill=FAINT, font=(self.family, 9))
            return
        plot = PlotLayer(c)
        PL, PR, PT, PB = 42, 52, 14, 24
        n = len(hist)
        try:
            ts0 = float(hist[0].get("ts") or 0)
            ts1 = float(hist[-1].get("ts") or 0)
        except Exception:
            ts0, ts1 = 0.0, 0.0
        span = max(1.0, ts1 - ts0)
        flat = n <= 1 or ts1 <= ts0

        def X(i):
            if flat:
                return PL + (W - PL - PR) / 2
            return PL + (W - PL - PR) * (float(hist[i].get("ts") or ts0) - ts0) / span

        def YB(v):
            return H - PB - (max(0.0, min(100.0, float(v))) / 100.0) * (H - PT - PB)

        temps = [float(x.get("temp")) for x in hist if x.get("temp") is not None]
        if temps:
            tmin = max(0.0, min(temps) - 2)
            tmax = max(temps) + 2
            if tmax - tmin < 8:
                mid = (tmin + tmax) / 2.0
                tmin, tmax = max(0.0, mid - 4), mid + 4
        else:
            tmin, tmax = 20.0, 50.0

        def YT(v):
            return H - PB - ((min(max(float(v), tmin), tmax) - tmin) / (tmax - tmin)) * (H - PT - PB)

        base = H - PB
        # 电量面积填充（按连续段）
        run = []
        for i, h in enumerate(hist):
            v = h.get("battery")
            if v is None:
                if len(run) >= 2:
                    pts = [X(run[0][0]), base]
                    for ii, vv in run:
                        pts.extend([X(ii), YB(vv)])
                    pts.extend([X(run[-1][0]), base])
                    plot.create_polygon(*pts, fill="#eaf3ff", outline="")
                run = []
                continue
            run.append((i, float(v)))
        if len(run) >= 2:
            pts = [X(run[0][0]), base]
            for ii, vv in run:
                pts.extend([X(ii), YB(vv)])
            pts.extend([X(run[-1][0]), base])
            plot.create_polygon(*pts, fill="#eaf3ff", outline="")

        # 电量刻度（左轴）与网格
        for v in (0, 25, 50, 75, 100):
            y = YB(v)
            plot.create_line(PL, y, W - PR, y, fill="#f0f0f3")
            c.create_text(PL - 8, y, text=str(v), anchor="e", fill=FAINT, font=(self.family, 9))
        # 电量提醒阈值线
        low = float(watch.BATTERY_LOW)
        plot.create_line(PL, YB(low), W - PR, YB(low), fill="#ffb3ad", dash=(4, 3))
        c.create_text(PL + 6, YB(low) - 9, text=f"电量提醒 {int(low)}%", anchor="w", fill="#c01c10",
                      font=(self.family, 9))
        # 温度刻度（右轴，仅保留坐标轴刻度，避免与系列末端标注重复）
        seen_t = set()
        for k in (0.0, 0.5, 1.0):
            tvv = tmin + (tmax - tmin) * k
            lab = f"{tvv:.0f}℃"
            if lab in seen_t:
                continue
            seen_t.add(lab)
            c.create_text(W - PR + 8, YT(tvv), text=lab, anchor="w", fill="#a05a00",
                          font=(self.family, 9))
        if tmin < watch.TEMP_WARN < tmax:
            plot.create_line(PL, YT(watch.TEMP_WARN), W - PR, YT(watch.TEMP_WARN), fill="#ffd7a8", dash=(4, 3))
        if tmin < watch.TEMP_HIGH < tmax:
            plot.create_line(PL, YT(watch.TEMP_HIGH), W - PR, YT(watch.TEMP_HIGH), fill="#ff9e97", dash=(4, 3))
            c.create_text(W - PR - 4, YT(watch.TEMP_HIGH) - 8, text=f"温度警戒 {int(watch.TEMP_HIGH)}℃",
                          anchor="e", fill="#c01c10", font=(self.family, 9))
        # 时间刻度（按时间等分，避免采样间隔不均导致刻度时间跳跃）
        for frac, anchor in ((0.0, "w"), (0.5, "center"), (1.0, "e")):
            if flat:
                label = str(hist[0].get("t") or "")[5:16]
            else:
                try:
                    dt = datetime.fromtimestamp(ts0 + span * frac)
                    label = dt.strftime("%H:%M") if span <= 86400 else dt.strftime("%m-%d %H:%M")
                except Exception:
                    label = ""
            c.create_text(PL + (W - PL - PR) * frac, H - PB + 11, text=label, anchor=anchor,
                          fill=FAINT, font=(self.family, 9))

        # 温度折线（右轴，橙色）
        if temps:
            seg = []
            for i, h in enumerate(hist):
                v = h.get("temp")
                if v is None:
                    if len(seg) >= 4:
                        plot.create_line(*seg, fill=ORANGE, width=2, capstyle=tk.ROUND, joinstyle=tk.ROUND)
                    seg = []
                    continue
                seg.extend([X(i), YT(float(v))])
            if len(seg) >= 4:
                plot.create_line(*seg, fill=ORANGE, width=2, capstyle=tk.ROUND, joinstyle=tk.ROUND)

        # 电量折线（左轴，蓝色）与充电标记（绿点）
        seg = []
        chg_pts = []
        for i, h in enumerate(hist):
            v = h.get("battery")
            if v is None:
                if len(seg) >= 4:
                    plot.create_line(*seg, fill=PRIMARY, width=2.5, capstyle=tk.ROUND, joinstyle=tk.ROUND)
                seg = []
                continue
            if h.get("charging"):
                chg_pts.append((X(i), YB(float(v))))
            seg.extend([X(i), YB(float(v))])
        if len(seg) >= 4:
            plot.create_line(*seg, fill=PRIMARY, width=2.5, capstyle=tk.ROUND, joinstyle=tk.ROUND)
        for px, py in chg_pts:
            plot.create_oval(px - 3, py - 3, px + 3, py + 3, fill=GREEN, outline="#ffffff", width=1)

        # 末端数值标注：只保留电量（温度当前值已在上方统计卡片与右轴刻度中体现）
        last_b = next((h.get("battery") for h in reversed(hist) if h.get("battery") is not None), None)
        try:
            if last_b is not None:
                lx = min(W - PR - 12, X(n - 1))
                anchor = "e" if lx > W * 0.72 else "w"
                c.create_text(lx, YB(float(last_b)) - 10, text=f"{int(last_b)}%", anchor=anchor,
                              fill=PRIMARY, font=(self.family, 9, "bold"))
        except Exception:
            pass
        plot.finish()

    def render_timeline(self, tel):
        evs = list(reversed(tel.get("events") or []))
        sig = tuple((e.get("t"), e.get("kind"), e.get("title"), e.get("detail")) for e in evs)
        self.ev_count_lbl.configure(text=f"最近 {len(evs)} 条" if evs else "")
        if sig == self._sig_timeline:
            return
        self._sig_timeline = sig
        t = self.tl_text
        t.configure(state="normal")
        t.delete("1.0", "end")
        lines_needed = 3
        if not evs:
            t.insert("end", "暂无事件：设备重启、断网/恢复、网络切换、电量温度提醒会自动记录在这里", "muted")
        else:
            last_day = None
            today = datetime.now().strftime("%Y-%m-%d")
            cnt = 0
            for e in evs:
                ts = str(e.get("t") or "")
                day = ts[:10]
                if day and day != last_day:
                    last_day = day
                    dlabel = ("今天 · " if day == today else "") + (day[5:] if len(day) >= 10 else day)
                    t.insert("end", dlabel + "\n", "day")
                    cnt += 1
                kind = e.get("kind") or ""
                tag = "dot_" + kind
                if tag not in t.tag_names():
                    tag = "dot_"
                t.insert("end", "● ", tag)
                t.insert("end", (ts[11:19] if len(ts) >= 19 else ts[5:19]) + "  ", "time")
                t.insert("end", str(e.get("title") or ""), "title")
                cnt += 1
                detail = str(e.get("detail") or "")
                if detail:
                    t.insert("end", "\n" + detail, "detail")
                    cnt += max(1, (len(detail) + 43) // 44)
                t.insert("end", "\n")
                cnt += 1
            lines_needed = cnt
        # 高度自适应：少量事件不留大片空白，超过 9 行再滚动
        try:
            want_h = max(3, min(9, lines_needed + 1))
            if int(float(t.cget("height"))) != want_h:
                t.configure(height=want_h)
        except Exception:
            pass
        t.configure(state="disabled")
        try:
            t.yview_moveto(0.0)
        except Exception:
            pass

    def _hist_tip_text(self, ev=None):
        if ev is None:
            return ""
        try:
            iid = self.hist.identify_row(ev.y)
        except Exception:
            return ""
        return self._hist_full.get(iid, "")

    def render_history(self, rows_in):
        rows = list(reversed(rows_in or []))
        sig = tuple((r.get("time"), r.get("ip"), r.get("judge"), r.get("action"), r.get("mode"), r.get("desc")) for r in rows)
        self.hist_count_lbl.configure(text=f"共 {len(rows)} 条（最新在前）")
        if sig == self._sig_history:
            return
        self._sig_history = sig
        tree = self.hist
        for iid in tree.get_children():
            tree.delete(iid)
        self._hist_full = {}
        if not rows:
            tree.insert("", "end", values=("还没有检测记录，点“立即检测”试试", "", "", ""))
            return
        notes = []
        for r in rows:
            act = r.get("action") or ""
            if act == "switched":
                note = "手动切换" if r.get("mode") == "manual" else "自动矫正"
            elif act == "failed":
                note = "切换失败"
            elif act == "pending":
                note = "未生效"
            else:
                note = ""
            notes.append((act, note))
        for idx, (r, (act, note)) in enumerate(zip(rows, notes)):
            judge = r.get("judge") or "查询失败"
            tags = []
            if act in ("failed", "pending"):
                tags.append("warn")
            elif judge == "VPN/代理出口":
                tags.append("vpn")
            elif judge == "查询失败":
                tags.append("unk")
            if idx % 2 == 1:
                tags.append("odd")
            full = tidy_desc(r.get("desc") or "")
            disp = shorten(full, 54) if full else ""
            if note:
                disp = f"【{note}】" + (disp or "")
            elif not disp:
                disp = "—"
            iid = tree.insert("", "end", values=(r.get("time") or "", r.get("ip") or "", judge, disp),
                              tags=tuple(tags))
            if full and disp != full and not note:
                self._hist_full[iid] = full
            elif note and full:
                self._hist_full[iid] = f"【{note}】{full}"
        try:
            self.hist.yview_moveto(0.0)
        except Exception:
            pass


# ---------------------------------------------------------------- 单实例 / 入口

def _activate_existing() -> bool:
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.FindWindowW.argtypes = [wt.LPCWSTR, wt.LPCWSTR]
        user32.FindWindowW.restype = wt.HWND
        user32.IsIconic.argtypes = [wt.HWND]
        user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
        user32.SetForegroundWindow.argtypes = [wt.HWND]
        h = user32.FindWindowW(None, WINDOW_TITLE)
        if not h:
            return False
        if user32.IsIconic(h):
            user32.ShowWindow(h, 9)
        user32.SetForegroundWindow(h)
        return True
    except Exception:
        return False


def main() -> int:
    managed = "--managed" in sys.argv
    mutex = _kernel32.CreateMutexW(None, False, PANEL_MUTEX)
    if mutex and ctypes.get_last_error() == 183:
        if not watch.wake_panel():
            _activate_existing()
        return 0
    _enable_dpi_awareness()
    root = tk.Tk()
    PanelApp(root, managed=managed)
    root.mainloop()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        import traceback
        try:
            (BASE / "ui-error.log").write_text(traceback.format_exc(), encoding="utf-8")
        except Exception:
            pass
