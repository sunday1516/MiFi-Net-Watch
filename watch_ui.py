#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MiFi 网络状态面板（按需启动，只在打开期间运行）。

双击快捷方式后：
  1. 在 127.0.0.1:17520 启动一个仅本机可访问的小型状态服务
  2. 自动用默认浏览器打开状态面板
  3. 页面关闭 / 无请求超过 150 秒后服务自动退出，不额外占用后台资源

数据来自托盘巡警写入的 state.json / watch.log / metrics.json，设备侧状态实时向
192.168.0.1:9090 查询（1 秒超时、4 秒缓存）。页面上的按钮通过本地事件通知托盘：
  - 立即检测 / 切换到中国移动 / 中国电信 / 中国联通（手动切换前需二次确认）
  - 自动锁定开关与锁定目标（中国移动 / 中国电信 / 中国联通）、巡检频率、开机自启
  - 延迟与丢包、实时网速与流量、电量温度看护、事件时间线、日志按天归档 / 导出 CSV
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import csv
import io
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import watch

HOST = "127.0.0.1"
PORT = 17520
IDLE_TIMEOUT = 150  # 秒；页面轮询停止后自动退出
CHECK_WAIT = 95     # 立即检测最长等待（自动锁定开启且目标可切卡、当前偏离时会自动矫正并复检）
SWITCH_WAIT = 100   # 切换网络最长等待

TRAY_MUTEX = "Local\\MiFiNetWatchTray"
EVENT_WAKE = "Local\\MiFiNetWatchWake"
EVENT_SWITCH = "Local\\MiFiNetWatchSwitch"
EVENT_SWITCH_TELECOM = "Local\\MiFiNetWatchSwitchTelecom"
EVENT_SWITCH_UNICOM = "Local\\MiFiNetWatchSwitchUnicom"
EVENT_SETTINGS = "Local\\MiFiNetWatchSettings"
EVENT_RESCHEDULE = "Local\\MiFiNetWatchReschedule"
EVENT_GAME_MODE = "Local\\MiFiNetWatchGameMode"

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.OpenMutexW.argtypes = [wt.DWORD, wt.BOOL, wt.LPCWSTR]
_kernel32.OpenMutexW.restype = wt.HANDLE
_kernel32.OpenEventW.argtypes = [wt.DWORD, wt.BOOL, wt.LPCWSTR]
_kernel32.OpenEventW.restype = wt.HANDLE
_kernel32.SetEvent.argtypes = [wt.HANDLE]
_kernel32.SetEvent.restype = wt.BOOL
_kernel32.CloseHandle.argtypes = [wt.HANDLE]

BASE = watch.BASE_DIR
LOG_FILE = watch.LOG_FILE
STATE_FILE = watch.STATE_FILE

CARRIER_LABEL = {"mobile": "中国移动", "telecom": "中国电信", "unicom": "中国联通", "other": "其他运营商"}


# ---------------------------------------------------------------- 数据整理

def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


_LOG_RE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) \[(出口|未知|VPN|MOBILE|NON-MOBILE|UNKNOWN)\] (.*)$")


def parse_log_text(text: str, limit: int = None):
    """解析检测日志（兼容新格式 [出口] 与旧格式 [MOBILE]/[NON-MOBILE]）。"""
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
                "time": ts, "judge": "VPN/代理出口", "carrier": "VPN/代理出口", "ip": ip,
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
        if judge == "非移动运营商":       # 旧日志里的旧叫法统一成中性称呼
            judge = "其他运营商"
        rows.append({
            "time": ts,
            "judge": judge,
            "carrier": carrier,
            "ip": ip,
            "desc": desc,
            "action": am.group(1) if am else "",
            "mode": mm.group(1) if mm else "",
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
    """合并全部按天归档 + 当前 watch.log，按时间升序去重。"""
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
        h = _kernel32.OpenEventW(0x0002, False, event_name)  # EVENT_MODIFY_STATE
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
        # 首次检测前 state.json 不存在（cur 为空）：必须等到确实写入新的检测时间才算完成
        if cur and cur != old_time:
            return True
        time.sleep(0.25)
    return False


_dev_cache = {"t": 0.0, "v": None}


def live_device():
    """实时查询设备侧状态（4 秒缓存，1.2 秒短超时）；不可达返回 None。"""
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


def build_state() -> dict:
    now = time.time()
    alive = watcher_alive()
    settings = watch.load_settings()
    spec = watch.lock_target_spec(settings)
    lock_enabled = bool(spec.get("enabled", False))
    game_mode = watch.game_mode_active(settings)
    interval = settings.get("interval_min", watch.DEFAULT_INTERVAL)
    nxt = watch.next_aligned_ts(now, interval)
    st = load_state()
    dev = live_device()
    dev_live = dev is not None
    if dev is None:
        dev = st.get("device") or None
    try:
        tele = watch.metrics_summary()
    except Exception:
        tele = {}
    if dev is not None:
        tele["health"] = watch.health_info(dev)
    active = alive and lock_enabled
    return {
        "state": st,
        "device": dev,
        "device_live": dev_live,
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
    """应用 /api/lock 的锁定设置（开关 / 目标）；返回是否发生变更。"""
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
                # 重新选择锁定目标等价于恢复自动锁定，清除手动暂停
                s["manual_target"] = ""
                changed = True
    if changed:
        if not watch.save_settings({k: v for k, v in s.items() if v != before.get(k)}):
            return False
        if watcher_alive():
            signal_tray(EVENT_SETTINGS)
    return changed


# ---------------------------------------------------------------- 页面

PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>MiFi 网络状态</title>
<style>
:root{--bg:#f1f5f9;--card:#ffffff;--text:#0f172a;--muted:#64748b;--border:#e2e8f0;--accent:#2563eb;--ok:#16a34a;--bad:#dc2626;--warn:#d97706}
*{box-sizing:border-box}
html,body{margin:0}
body{background:var(--bg);color:var(--text);font-family:"Microsoft YaHei UI","Segoe UI",system-ui,sans-serif;font-size:14px;-webkit-font-smoothing:antialiased}
.wrap{max-width:980px;margin:0 auto;padding:24px 20px 38px}
header{display:flex;align-items:flex-start;justify-content:space-between;gap:12px;margin-bottom:14px;flex-wrap:wrap}
h1{font-size:22px;margin:0;letter-spacing:.5px}
.sub{color:var(--muted);font-size:12px;margin-top:5px;line-height:1.6}
.pill{display:inline-flex;align-items:center;gap:7px;padding:7px 13px;border-radius:999px;font-size:12px;font-weight:600;background:#fff;border:1px solid var(--border);white-space:nowrap}
.dot{width:9px;height:9px;border-radius:50%;background:var(--muted);flex:none}
.dot.ok{background:var(--ok)}.dot.bad{background:var(--bad)}.dot.warn{background:var(--warn)}.dot.vpn{background:#4f46e5}
.banner{display:none;background:#fef3c7;color:#92400e;border:1px solid #fde68a;border-radius:10px;padding:10px 14px;font-size:13px;margin-bottom:14px}
.card{background:var(--card);border:1px solid var(--border);border-radius:16px;box-shadow:0 1px 2px rgba(15,23,42,.04),0 10px 28px rgba(15,23,42,.05)}
.ctrlcard{display:flex;flex-wrap:wrap;gap:12px 26px;align-items:center;padding:13px 20px;margin-bottom:14px}
.ctrlitem{display:flex;align-items:center;gap:10px;font-size:13px}
.ctrlitem .lbl{font-weight:600}
.ctrlitem small{display:block;color:var(--muted);font-weight:400;font-size:11.5px;margin-top:1px}
.switch{position:relative;display:inline-block;width:40px;height:22px;flex:none}
.switch input{opacity:0;width:0;height:0}
.switch .sl{position:absolute;inset:0;background:#cbd5e1;border-radius:999px;transition:.18s;cursor:pointer}
.switch .sl:before{content:"";position:absolute;width:16px;height:16px;left:3px;top:3px;background:#fff;border-radius:50%;transition:.18s;box-shadow:0 1px 3px rgba(0,0,0,.25)}
.switch input:checked + .sl{background:var(--accent)}
.switch input:checked + .sl:before{transform:translateX(18px)}
.switch input:disabled + .sl{opacity:.45;cursor:default}
select{font:inherit;font-size:13px;font-weight:600;padding:6px 10px;border-radius:9px;border:1px solid var(--border);background:#fff;color:var(--text);cursor:pointer}
.hero{padding:20px 24px 18px;margin-bottom:14px}
.devcard{padding:18px 24px;margin-bottom:14px}
.devhead{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap}
.devtitle{font-size:17px;font-weight:700;margin-top:5px;letter-spacing:.3px}
.kicker{font-size:12px;color:var(--muted);letter-spacing:1px}
.hero-main{display:flex;align-items:center;gap:14px;margin-top:8px;flex-wrap:wrap}
.bigdot{width:18px;height:18px;border-radius:50%;background:#cbd5e1;flex:none}
.bigdot.ok{background:#2563eb}
.bigdot.warn{background:var(--warn)}
.bigdot.vpn{background:#4f46e5}
.carrier{font-size:34px;font-weight:800;line-height:1.15;letter-spacing:1px}
.badge{font-size:12px;font-weight:700;padding:5px 12px;border-radius:999px;background:#eef2f7;color:var(--muted);white-space:nowrap}
.badge.ok{background:#dcfce7;color:#15803d}
.badge.bad{background:#fee2e2;color:#b91c1c}
.badge.warn{background:#fef3c7;color:#b45309}
.badge.accent{background:#dbeafe;color:#1d4ed8}
.badge.neutral{background:#eef2f7;color:#334155}
.badge.vpn{background:#e0e7ff;color:#3730a3}
.meta{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:12px 26px;margin-top:16px;padding-top:15px;border-top:1px dashed var(--border)}
.devcard .meta{margin-top:14px;padding-top:14px}
.meta .k{font-size:12px;color:var(--muted);margin-bottom:3px}
.meta .v{font-weight:600;font-size:13.5px;word-break:break-all;line-height:1.5}
.actions{display:flex;gap:9px;flex-wrap:wrap;align-items:center;margin-bottom:20px}
button{font:inherit;font-weight:600;cursor:pointer;border-radius:10px;padding:10px 18px;border:1px solid transparent;transition:filter .15s,background .15s}
button:disabled{opacity:.55;cursor:default}
.btn-primary{background:var(--accent);color:#fff}
.btn-primary:hover:not(:disabled){filter:brightness(.93)}
.btn-net{background:#fff;border-color:#cbd5e1;color:var(--text)}
.btn-net:hover:not(:disabled){background:#f1f5f9}
.btn-ghost{background:#fff;border-color:var(--border);color:var(--text)}
.btn-ghost:hover:not(:disabled){background:#f8fafc}
.btn-patrol{padding:7px 12px;font-size:12px;background:#fff;border:1px solid var(--border);color:var(--text)}
.btn-patrol:hover:not(:disabled){background:#f8fafc}
.btn-mini{display:inline-block;padding:4px 10px;font-size:12px;font-weight:600;background:#fff;border:1px solid var(--border);color:#334155;border-radius:8px;cursor:pointer;text-decoration:none}
.btn-mini:hover{background:#f8fafc}
.holdbar{display:none;align-items:center;gap:10px;flex-wrap:wrap;background:#fff7ed;border:1px solid #fed7aa;color:#9a3412;border-radius:12px;padding:10px 14px;font-size:13px;font-weight:600;margin-bottom:14px}
.holdbar button{padding:5px 11px;font-size:12px;background:#fff;border:1px solid #fdba74;color:#9a3412}
.vpnbar{display:none;align-items:center;gap:10px;flex-wrap:wrap;background:#eef2ff;border:1px solid #c7d2fe;color:#3730a3;border-radius:12px;padding:10px 14px;font-size:13px;font-weight:600;margin-bottom:14px;line-height:1.6}
.gamebar{display:none;align-items:center;gap:10px;flex-wrap:wrap;background:#eff6ff;border:1px solid #bfdbfe;color:#1e40af;border-radius:12px;padding:10px 14px;font-size:13px;font-weight:600;margin-bottom:14px}
.gamebar button{padding:5px 11px;font-size:12px;background:#fff;border:1px solid #93c5fd;color:#1e40af}
.sigbar{display:inline-flex;align-items:flex-end;gap:2px;height:16px;vertical-align:-2px;margin-right:5px}
.sigbar i{width:4px;border-radius:1px;background:#e2e8f0;display:block}
.sigbar i:nth-child(1){height:5px}.sigbar i:nth-child(2){height:8px}.sigbar i:nth-child(3){height:11px}.sigbar i:nth-child(4){height:14px}.sigbar i:nth-child(5){height:17px}
.sigbar.strong i.on{background:#16a34a}
.sigbar.med i.on{background:#d97706}
.sigbar.weak i.on{background:#dc2626}
.clients{margin-top:12px;padding-top:12px;border-top:1px dashed var(--border);display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.clientchip{display:inline-flex;align-items:center;gap:5px;background:#f8fafc;border:1px solid var(--border);border-radius:999px;padding:5px 10px;font-size:12px;color:#334155}
.hint{margin-left:auto;color:var(--muted);font-size:12px;min-height:16px}
.panel{padding:16px 20px;margin-bottom:14px}
.sechead{display:flex;justify-content:space-between;align-items:baseline;gap:10px;margin-bottom:10px;flex-wrap:wrap}
.sechead h3{margin:0;font-size:14px}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(120px,1fr));gap:10px}
.stat{background:#f8fafc;border:1px solid var(--border);border-radius:10px;padding:9px 11px}
.stat .k{font-size:11.5px;color:var(--muted)}
.stat .v{font-size:17px;font-weight:700;margin-top:2px;font-variant-numeric:tabular-nums}
.stat .s{font-size:11px;color:var(--muted);margin-top:2px}
.stat.warn .v{color:#b45309}.stat.bad .v{color:#b91c1c}.stat.ok .v{color:#15803d}
.chart{width:100%;height:auto;display:block;margin-top:10px}
.legend{display:flex;gap:16px;font-size:11.5px;color:var(--muted);margin-top:4px;flex-wrap:wrap}
.legend i{display:inline-block;width:14px;height:3px;border-radius:2px;vertical-align:middle;margin-right:4px}
.grid2{display:grid;grid-template-columns:1fr 1fr;gap:14px;margin-bottom:14px}
.grid2 .panel{margin-bottom:0}
@media(max-width:780px){.grid2{grid-template-columns:1fr}}
.trafficDays{display:flex;gap:6px;flex-wrap:wrap;margin-top:9px}
.daychip{font-size:11px;background:#f8fafc;border:1px solid var(--border);border-radius:8px;padding:3px 8px;color:#475569;white-space:nowrap}
.timeline{max-height:270px;overflow:auto}
.ev{display:flex;gap:10px;padding:8px 2px;border-bottom:1px dashed #eef2f7;font-size:12.5px;align-items:flex-start}
.ev:last-child{border-bottom:none}
.ev .edot{width:8px;height:8px;border-radius:50%;margin-top:5px;flex:none;background:#94a3b8}
/* 事件类型 class 统一加 k- 前缀，避免与页面里的 .switch / .carrier 等通用类名冲突 */
.ev.k-reboot .edot{background:#d97706}.ev.k-outage .edot{background:#dc2626}.ev.k-recover .edot{background:#16a34a}
.ev.k-switch .edot{background:#2563eb}.ev.k-health .edot{background:#d97706}.ev.k-warn .edot{background:#d97706}.ev.k-carrier .edot{background:#64748b}.ev.k-game .edot{background:#7c3aed}
.ev .et{color:var(--muted);white-space:nowrap;font-variant-numeric:tabular-nums;font-size:12px;min-width:104px}
.ev b{font-weight:600}
.ev small{display:block;color:var(--muted);margin-top:1px;line-height:1.5}
.section-title{display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;margin:0 4px 8px}
.section-title h2{font-size:15px;margin:0}
.sec-actions{display:flex;align-items:center;gap:8px;flex-wrap:wrap;font-size:12px;color:var(--muted)}
.tablebox{overflow:auto;max-height:360px}
table{width:100%;border-collapse:collapse;font-size:13px}
th{position:sticky;top:0;background:#f8fafc;text-align:left;font-size:12px;color:var(--muted);padding:10px 16px;border-bottom:1px solid var(--border);font-weight:600;white-space:nowrap;z-index:1}
td{padding:9px 16px;border-bottom:1px solid #f1f5f9;white-space:nowrap}
tr:last-child td{border-bottom:none}
tbody tr:hover{background:#f8fafc}
td.desc{max-width:300px;overflow:hidden;text-overflow:ellipsis;color:var(--muted);font-size:12px}
.chip{display:inline-block;padding:2px 9px;border-radius:999px;font-size:12px;font-weight:700}
.chip.inf{background:#e0f2fe;color:#0369a1}
.chip.unk{background:#fef3c7;color:#b45309}
.chip.vpn{background:#e0e7ff;color:#3730a3}
.t-warn{color:var(--warn);font-weight:600}
.empty{padding:26px 16px;text-align:center;color:var(--muted);font-size:12.5px}
footer{margin-top:16px;color:var(--muted);font-size:12px;line-height:1.8;padding:0 4px}
.modal{position:fixed;inset:0;background:rgba(15,23,42,.45);display:none;align-items:center;justify-content:center;padding:24px;z-index:10}
.modal.show{display:flex}
.modal .box{background:#fff;border-radius:14px;width:min(900px,100%);max-height:82vh;display:flex;flex-direction:column;overflow:hidden;box-shadow:0 20px 50px rgba(15,23,42,.3)}
.modal .box.small{width:min(440px,100%)}
.modal .hd{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:13px 18px;border-bottom:1px solid var(--border);font-weight:700}
.modal .hd .hdact{display:flex;align-items:center;gap:8px}
.modal .hd button{padding:5px 12px;background:#fff;border:1px solid var(--border);color:var(--text);border-radius:8px;font-size:12px}
.modal pre{margin:0;padding:16px 18px;overflow:auto;font:12px/1.75 Consolas,"Cascadia Mono",monospace;white-space:pre-wrap;word-break:break-all;color:#334155}
.cfbody{padding:16px 18px;font-size:13.5px;line-height:1.75;color:#334155}
.cfactions{display:flex;justify-content:flex-end;gap:10px;padding:12px 18px;border-top:1px solid var(--border)}
.cfactions button{padding:8px 16px;font-size:13px}
.archbox{overflow:auto;max-height:60vh}
.archrow{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:10px 18px;border-bottom:1px solid #f1f5f9;font-size:13px}
.archrow:last-child{border-bottom:none}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>MiFi 网络状态</h1>
      <div class="sub">本机出口运营商巡检 · 自选锁定目标自动矫正 · VPN 出口保护 / 游戏模式 · 延迟 / 流量 / 健康看护 · 托盘图标随状态变色</div>
    </div>
    <div style="display:flex;align-items:center;gap:8px">
      <button class="btn-patrol" id="btnStart" style="display:none" onclick="startWatcher()">启动托盘程序</button>
      <div class="pill" id="pill"><span class="dot"></span>连接中…</div>
    </div>
  </header>

  <div class="card ctrlcard">
    <div class="ctrlitem">
      <label class="switch"><input type="checkbox" id="lockToggle" onchange="toggleLock()"><span class="sl"></span></label>
      <div><span class="lbl">自动锁定运营商</span><small id="lockDesc">开启后按频率巡检，出口不是锁定目标时自动矫正；关闭则仅保留手动检测与切换</small></div>
    </div>
    <div class="ctrlitem">
      <span class="lbl">锁定目标</span>
      <select id="lockTargetSel" onchange="changeLockTarget()">
        <option value="mobile">中国移动</option>
        <option value="telecom">中国电信</option>
        <option value="unicom">中国联通</option>
      </select>
    </div>
    <div class="ctrlitem">
      <span class="lbl">巡检频率</span>
      <select id="intervalSel" onchange="changeInterval()">
        <option value="5">每 5 分钟</option>
        <option value="10">每 10 分钟</option>
        <option value="15">每 15 分钟</option>
        <option value="20">每 20 分钟</option>
        <option value="30">每 30 分钟</option>
        <option value="60">每 60 分钟</option>
      </select>
    </div>
    <div class="ctrlitem">
      <label class="switch"><input type="checkbox" id="autostartToggle" onchange="toggleAutostart()"><span class="sl"></span></label>
      <div><span class="lbl">开机自启</span><small>登录 Windows 后静默启动托盘</small></div>
    </div>
    <div class="ctrlitem">
      <label class="switch"><input type="checkbox" id="gameToggle" onchange="toggleGameMode()"><span class="sl"></span></label>
      <div><span class="lbl">游戏模式</span><small>手动开启：仍按频率检测但绝不自动切换网络；关闭后恢复开启前的状态（自动锁定开则恢复自动矫正，关则保持关闭）</small></div>
    </div>
    <div class="ctrlitem">
      <label class="switch"><input type="checkbox" id="gameDetectToggle" onchange="toggleGameDetect()"><span class="sl"></span></label>
      <div><span class="lbl">自动识别游戏</span><small>检测到游戏运行时自动开启游戏模式；退出游戏后仅恢复开启前的状态，不改动自动锁定等任何开关</small></div>
    </div>
  </div>

  <div class="banner" id="banner">本地状态服务已停止（长时间无操作会自动退出）。点击托盘图标或开始菜单里的“MiFi 网络状态”即可重新打开。</div>
  <div class="holdbar" id="holdbar">
    <span id="holdtext"></span>
    <button onclick="resumeLock()">恢复自动锁定</button>
  </div>
  <div class="vpnbar" id="vpnbar"><span id="vpntext"></span></div>
  <div class="gamebar" id="gamebar">
    <span id="gametext">游戏模式已开启：仅按频率检测，不会自动切换网络，也不会触发设备侧自动矫正。</span>
    <button id="gameOffBtn" onclick="setGameMode(false)">关闭游戏模式</button>
  </div>

  <div class="card hero">
    <div class="kicker">当前出口运营商</div>
    <div class="hero-main">
      <div class="bigdot" id="heroDot"></div>
      <div class="carrier" id="carrier">—</div>
      <div class="badge neutral" id="badge">加载中…</div>
    </div>
    <div class="meta">
      <div><div class="k">出口 IP</div><div class="v" id="ip">—</div></div>
      <div><div class="k">识别信息</div><div class="v" id="desc">—</div></div>
      <div><div class="k">上次检测</div><div class="v" id="last">—</div></div>
      <div><div class="k">下次自动检测</div><div class="v" id="nextVal">—</div></div>
    </div>
  </div>

  <div class="card devcard">
    <div class="devhead">
      <div>
        <div class="kicker">随身 WiFi 设备（192.168.0.1）</div>
        <div class="devtitle" id="devTitle">读取中…</div>
      </div>
      <span class="badge neutral" id="devBadge">—</span>
    </div>
    <div class="meta">
      <div><div class="k">设备当前选用卡片</div><div class="v" id="devSnet">—</div></div>
      <div><div class="k">设备侧运营商</div><div class="v" id="devCarrier">—</div></div>
      <div><div class="k">信号强度</div><div class="v" id="devSig">—</div></div>
      <div><div class="k">网络 / 频段</div><div class="v" id="devBand">—</div></div>
      <div><div class="k">已连接设备数量</div><div class="v" id="devCount">—</div></div>
      <div><div class="k">电池 / 温度</div><div class="v" id="devPower">—</div></div>
      <div><div class="k">实时速率</div><div class="v" id="devSpeed">—</div></div>
      <div><div class="k">当前 ICCID</div><div class="v" id="devIccid">—</div></div>
      <div><div class="k">设备运行时长</div><div class="v" id="devUptime">—</div></div>
    </div>
    <div class="clients" id="devClients"></div>
  </div>

  <div class="actions">
    <button class="btn-primary" id="btnCheck" onclick="runCheck()">立即检测</button>
    <button class="btn-net" id="btnMobile" onclick="askSwitch('mobile')">切换到中国移动</button>
    <button class="btn-net" id="btnTelecom" onclick="askSwitch('telecom')">切换到中国电信</button>
    <button class="btn-net" id="btnUnicom" onclick="askSwitch('unicom')">切换到中国联通</button>
    <button class="btn-ghost" onclick="showLog()">查看日志</button>
    <span class="hint" id="hint"></span>
  </div>

  <div class="card panel">
    <div class="sechead"><h3>延迟与丢包监测</h3><span class="sub" style="margin:0" id="latSummary">—</span></div>
    <div class="stats">
      <div class="stat" id="gwStat"><div class="k">网关 192.168.0.1</div><div class="v" id="gwVal">—</div><div class="s" id="gwSub">—</div></div>
      <div class="stat" id="netStat"><div class="k">公网 ICMP</div><div class="v" id="netVal">—</div><div class="s" id="netSub">—</div></div>
      <div class="stat"><div class="k">最近采样</div><div class="v" id="latLastT" style="font-size:13px;padding-top:4px">—</div><div class="s">每次完整巡检后记录</div></div>
    </div>
    <svg class="chart" id="latChart" viewBox="0 0 640 140"></svg>
    <div class="legend"><span><i style="background:#2563eb"></i>网关延迟</span><span><i style="background:#0d9488"></i>公网延迟</span><span>纵轴：毫秒（自动缩放）· 最近 48 次采样</span></div>
  </div>

  <div class="grid2">
    <div class="card panel">
      <div class="sechead"><h3>实时网速与流量</h3><span class="sub" style="margin:0" id="speedSrc">实时</span></div>
      <div class="stats">
        <div class="stat"><div class="k">当前下行</div><div class="v" id="spDown">—</div><div class="s">实时采样</div></div>
        <div class="stat"><div class="k">当前上行</div><div class="v" id="spUp">—</div><div class="s">实时采样</div></div>
        <div class="stat"><div class="k">今日下行</div><div class="v" id="todayRx">—</div><div class="s" id="todayDate">—</div></div>
        <div class="stat"><div class="k">今日上行</div><div class="v" id="todayTx">—</div><div class="s">设备累计差值</div></div>
      </div>
      <div class="sub" style="margin-top:10px" id="devTotal">设备累计：—</div>
      <svg class="chart" id="speedChart" viewBox="0 0 400 70" style="margin-top:8px"></svg>
      <div class="legend"><span><i style="background:#0d9488"></i>下行速率</span><span><i style="background:#d97706"></i>上行速率</span><span>每分钟采样（最近 40 次）</span></div>
      <div class="trafficDays" id="trafficDays"></div>
    </div>
    <div class="card panel">
      <div class="sechead"><h3>电量与温度看护</h3><span class="badge neutral" id="healthBadge">—</span></div>
      <div class="stats">
        <div class="stat" id="battStat"><div class="k">设备电量</div><div class="v" id="battVal">—</div><div class="s" id="battSub">—</div></div>
        <div class="stat" id="tempStat"><div class="k">机身温度</div><div class="v" id="tempVal">—</div><div class="s" id="tempSub">—</div></div>
      </div>
      <div class="sub" style="margin-top:10px" id="healthMsg">—</div>
      <div class="sub" style="margin-top:2px">看护阈值：电量 ≤20%（未充电）提醒、温度 ≥45℃ 偏热、≥48℃ 警戒</div>
    </div>
  </div>

  <div class="card panel">
    <div class="sechead"><h3>事件时间线</h3><span class="sec-actions"><span class="sub" style="margin:0" id="evCount"></span><a class="btn-mini" href="/api/export-events.csv">导出事件 CSV</a></span></div>
    <div class="timeline" id="timeline"><div class="empty">加载中…</div></div>
  </div>

  <div class="section-title">
    <h2>最近检测记录</h2>
    <span class="sec-actions">
      <span id="count"></span>
      <button class="btn-mini" onclick="showArchives()">按天归档</button>
      <a class="btn-mini" href="/api/export.csv?date=all">导出 CSV</a>
    </span>
  </div>
  <div class="card tablebox">
    <table>
      <thead><tr><th>时间</th><th>出口 IP</th><th>判定</th><th>处理</th><th>说明</th></tr></thead>
      <tbody id="hist"><tr><td colspan="5" class="empty">加载中…</td></tr></tbody>
    </table>
  </div>

  <footer>
    首次启动时自动锁定默认关闭。重新打开程序或登录 Windows 自动启动时沿用上次设置。开启自动锁定后，切卡可能造成短暂断网。<br>
    “自动锁定运营商”开启时，程序会按上方频率巡检；当出口不是所选的锁定目标时，通过本机向随身 WiFi（192.168.0.1:9090）发送本地切卡指令并复检。锁定目标可在控制栏或托盘右键菜单自选，仅支持三大运营商：中国移动 / 中国电信 / 中国联通。关闭自动锁定后仅保留手动检测 / 切换。三家运营商一视同仁：手动按钮统一为“切换到中国移动 / 中国电信 / 中国联通”，切换前需二次确认；手动切到非锁定目标的网络后自动锁定暂停，直到切回锁定目标或点“恢复自动锁定”。<br>
    全程不弹系统通知：托盘图标随状态显示对应运营商 logo，其他运营商“非”，查询失败“?”，VPN/代理出口显示靛蓝“V”。VPN 开启时自动跳过运营商判定与自动矫正（避免把 VPN 出口误判成运营商），退出 VPN 后下一轮巡检自动恢复；“游戏模式”开启后只检测、不自动切换网络。自动识别游戏只临时暂停自动切换，退出游戏后恢复的是开启前的原状态（自动锁定、锁定目标、手动锁定、手动游戏模式等开关一概不改动）。手动切换前仍需二次确认。<br>
    延迟/流量/看护数据保存在 metrics.json，检测日志按天归档到 logs/ 目录，可在本页查看或导出 CSV。页面关闭后本地服务约 2 分钟自动退出，不影响托盘后台巡检。
  </footer>
</div>

<div class="modal" id="modal" onclick="if(event.target===this)closeLog()">
  <div class="box">
    <div class="hd"><span id="logTitle">检测日志</span>
      <span class="hdact"><a class="btn-mini" id="logExport" href="/api/export.csv?date=all">导出 CSV</a><button onclick="closeLog()">关闭</button></span>
    </div>
    <pre id="logPre">加载中…</pre>
  </div>
</div>

<div class="modal" id="archiveModal" onclick="if(event.target===this)closeArchives()">
  <div class="box">
    <div class="hd"><span>按天归档（logs/日期.log）</span><button onclick="closeArchives()">关闭</button></div>
    <div class="archbox" id="archiveList"></div>
  </div>
</div>

<div class="modal" id="confirmModal" onclick="if(event.target===this)closeConfirm(false)">
  <div class="box small">
    <div class="hd"><span id="confirmTitle">确认切换网络</span><button onclick="closeConfirm(false)">取消</button></div>
    <div class="cfbody" id="confirmText"></div>
    <div class="cfactions">
      <button class="btn-ghost" onclick="closeConfirm(false)">取消</button>
      <button class="btn-primary" id="confirmOk" onclick="closeConfirm(true)">确认切换</button>
    </div>
  </div>
</div>

<script>
const $ = id => document.getElementById(id);
let data = null, deadline = 0, hintTimer = 0, confirmCb = null, focusSeq = null;
let prevLive = null, liveSpeed = { up: 0, down: 0 };
const TARGET_LABEL = { mobile: '中国移动', telecom: '中国电信', unicom: '中国联通' };

const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const fmtSec = sec => { sec = Math.max(0, Math.ceil(sec)); const m = Math.floor(sec / 60), s = sec % 60; return m > 0 ? (m + ' 分 ' + s + ' 秒') : (s + ' 秒'); };
function fmtBytes(n) {
  n = Number(n) || 0;
  if (n < 1024) return n.toFixed(0) + ' B';
  const u = ['KB', 'MB', 'GB', 'TB']; let i = -1;
  do { n /= 1024; i++; } while (n >= 1024 && i < u.length - 1);
  return n.toFixed(n >= 100 ? 0 : (n >= 10 ? 1 : 2)) + ' ' + u[i];
}
function setHint(text, autoClear) {
  $('hint').textContent = text || '';
  if (hintTimer) { clearTimeout(hintTimer); hintTimer = 0; }
  if (text && autoClear) hintTimer = setTimeout(() => { $('hint').textContent = ''; }, 5000);
}
function fmtDuration(sec) {
  sec = Math.max(0, Math.floor(Number(sec) || 0));
  const dd = Math.floor(sec / 86400), hh = Math.floor((sec % 86400) / 3600), mm = Math.floor((sec % 3600) / 60);
  if (dd > 0) return dd + ' 天 ' + hh + ' 小时';
  if (hh > 0) return hh + ' 小时 ' + mm + ' 分';
  return mm + ' 分 ' + (sec % 60) + ' 秒';
}
function signalHtml(db) {
  if (db == null || db >= 0) return '<span style="color:var(--muted)">无信号数据</span>';
  let level = '弱', cls = 'weak', bars = 1;
  if (db >= -80) { level = '强'; cls = 'strong'; bars = 5; }
  else if (db >= -90) { level = '良'; cls = 'strong'; bars = 4; }
  else if (db >= -100) { level = '中'; cls = 'med'; bars = 3; }
  else if (db >= -110) { level = '弱'; cls = 'weak'; bars = 2; }
  let h = '<span class="sigbar ' + cls + '">';
  for (let i = 0; i < 5; i++) h += '<i class="' + (i < bars ? 'on' : '') + '"></i>';
  h += '</span>' + level + ' · ' + Number(db) + ' dBm';
  return h;
}

// ---------------- 二次确认 ----------------
function openConfirm(title, text, cb) {
  $('confirmTitle').textContent = title;
  $('confirmText').textContent = text;
  $('confirmOk').textContent = '确认切换';
  confirmCb = cb;
  $('confirmModal').classList.add('show');
}
function closeConfirm(ok) {
  $('confirmModal').classList.remove('show');
  const cb = confirmCb; confirmCb = null;
  if (cb) cb(ok);
}
function askSwitch(target) {
  if (window.__busy) return;
  const label = TARGET_LABEL[target] || target;
  const cur = data && data.state ? (data.state.cls || '') : '';
  if (cur === target) { switchTo(target); return; }
  const lock = (data && data.lock) || {};
  let extra;
  if (lock.enabled !== true) {
    extra = '当前未开启自动锁定，切换后不会自动切回。';
  } else if (lock.key === target) {
    extra = '当前锁定目标为' + (lock.name || label) + '，切换后仍保持自动锁定。';
  } else {
    extra = '当前锁定目标为' + (lock.name || '—') + '：切换到' + label + '后自动锁定会暂停，直到切回' + (lock.name || '锁定目标') + '或点“恢复自动锁定”。';
  }
  const gm = data && data.game_mode ? '当前游戏模式开启中；手动切换仍会断网约 20–60 秒。' : '';
  openConfirm('确认切换到' + label + '？',
    '切换期间网络会短暂断开（约 20–60 秒），完成后页面会自动刷新出口运营商。' + extra + gm,
    ok => { if (ok) switchTo(target); });
}

// ---------------- 锁定设置 ----------------
async function toggleLock() {
  if (!data) return;
  const enable = $('lockToggle').checked;
  const t = $('lockToggle'); t.disabled = true;
  try {
    const r = await fetch('/api/lock', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ enabled: enable }) });
    const j = await r.json(); render(j);
    if (j.lock_enabled !== enable) {
      t.checked = j.lock_enabled === true;
      setHint('未能保存自动锁定设置，请检查数据目录写入权限', true);
      return;
    }
    const name = (j.lock && j.lock.name) || '锁定目标';
    if (enable) { setHint('自动锁定已开启（目标：' + name + '），正在执行一次检测…', true); setTimeout(load, 3500); }
    else setHint('自动锁定已关闭：巡检与自动矫正暂停，手动检测/切换仍可使用', true);
  } catch (e) { t.checked = data.lock_enabled === true; setHint('操作失败：本地服务无响应', true); }
  finally { t.disabled = false; }
}
async function changeLockTarget() {
  const sel = $('lockTargetSel');
  const target = sel.value;
  sel.disabled = true;
  try {
    const r = await fetch('/api/lock', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ target: target }) });
    const j = await r.json(); render(j);
    const lock = j.lock || {};
    setHint('锁定目标已设为：' + (lock.name || target) + (lock.enabled ? '（偏离时自动切换）' : '（自动锁定仍关闭）'), true);
    if (lock.enabled === true) setTimeout(load, 3500);
  } catch (e) { setHint('设置失败：本地服务无响应', true); }
  sel.disabled = false;
}
async function resumeLock() {
  try {
    const r = await fetch('/api/resume-lock', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
    const j = await r.json(); render(j);
    setHint('已恢复自动锁定：正在执行一次检测/矫正…', true);
    setTimeout(load, 3500);
  } catch (e) { setHint('操作失败：本地服务无响应', true); }
}

// ---------------- 控制开关 ----------------
async function changeInterval() {
  const val = Number($('intervalSel').value);
  const sel = $('intervalSel'); sel.disabled = true;
  try {
    const r = await fetch('/api/interval', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ interval_min: val }) });
    const j = await r.json(); render(j);
    setHint('巡检频率已设为每 ' + (j.interval_min || val) + ' 分钟', true);
  } catch (e) { setHint('设置失败：本地服务无响应', true); }
  sel.disabled = false;
}
async function toggleAutostart() {
  const enable = $('autostartToggle').checked;
  const t = $('autostartToggle'); t.disabled = true;
  try {
    const r = await fetch('/api/autostart', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ enabled: enable }) });
    const j = await r.json(); render(j);
    if (!!j.autostart_enabled === enable) setHint(enable ? '已开启开机自启' : '已关闭开机自启', true);
    else setHint('开机自启设置未生效（注册表写入失败）', true);
  } catch (e) { setHint('设置失败：本地服务无响应', true); }
  t.disabled = false;
}

async function toggleGameMode() {
  if (!data) return;
  const enable = $('gameToggle').checked;
  await setGameMode(enable);
}
async function setGameMode(enable) {
  const t = $('gameToggle'); if (t) t.disabled = true;
  try {
    const r = await fetch('/api/game-mode', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ enabled: !!enable }) });
    const j = await r.json(); render(j);
    if (enable) setHint('游戏模式已开启：不会自动切换网络', true);
    else if (j.game_mode) setHint('手动游戏模式已关闭；当前仍检测到游戏，自动游戏模式继续生效', true);
    else setHint('游戏模式已关闭：' + (j.lock_enabled === true ? '恢复开启前的自动矫正设置' : '自动锁定关闭中，保持不自动切换'), true);
  } catch (e) { setHint('设置失败：本地服务无响应', true); }
  if (t) t.disabled = false;
}

async function toggleGameDetect() {
  const enable = $('gameDetectToggle').checked;
  const t = $('gameDetectToggle'); if (t) t.disabled = true;
  try {
    const r = await fetch('/api/game-detect', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ enabled: !!enable }) });
    const j = await r.json(); render(j);
    setHint(enable ? '已开启自动识别游戏：检测到游戏运行时自动暂停自动切换' : '已关闭自动识别游戏（不会改动自动锁定等开关）', true);
  } catch (e) { setHint('设置失败：本地服务无响应', true); }
  if (t) t.disabled = false;
}

// ---------------- 渲染 ----------------
function updateLiveSpeed(dev, live) {
  const nowMs = Date.now();
  if (live && dev && dev.data_up != null && dev.data_down != null) {
    if (prevLive && prevLive.up != null) {
      const dt = (nowMs - prevLive.t) / 1000;
      const du = dev.data_up - prevLive.up, dd = dev.data_down - prevLive.down;
      if (dt >= 0.5 && du >= 0 && dd >= 0) { liveSpeed.up = du / dt; liveSpeed.down = dd / dt; }
    }
    prevLive = { t: nowMs, up: dev.data_up, down: dev.data_down };
  } else if (!live) {
    prevLive = null;
  }
}

function renderLatency(tel) {
  const lat = tel.latency || [];
  const last = lat[lat.length - 1];
  const svg = $('latChart');
  if (!last) {
    $('gwVal').textContent = '—'; $('gwSub').textContent = '等待巡检采样';
    $('netVal').textContent = '—'; $('netSub').textContent = '等待巡检采样';
    $('latLastT').textContent = '—'; $('latSummary').textContent = '暂无采样';
    svg.innerHTML = '<text x="320" y="72" text-anchor="middle" font-size="12" fill="#94a3b8">下一次巡检后开始记录延迟与丢包</text>';
    return;
  }
  const fmtMs = (v, loss) => v == null ? '不可达' : (v.toFixed(1) + ' ms');
  $('gwVal').textContent = fmtMs(last.gw_ms, last.gw_loss);
  $('gwSub').textContent = '丢包 ' + (last.gw_loss != null ? last.gw_loss + '%' : '—');
  $('gwStat').className = 'stat ' + (last.gw_loss >= 100 ? 'bad' : (last.gw_loss > 0 ? 'warn' : ''));
  $('netVal').textContent = fmtMs(last.net_ms, last.net_loss);
  $('netSub').textContent = '丢包 ' + (last.net_loss != null ? last.net_loss + '%' : '—') + ' · ' + (last.target || '公网');
  $('netStat').className = 'stat ' + (last.net_loss >= 100 ? 'bad' : (last.net_loss > 0 ? 'warn' : ''));
  $('latLastT').textContent = (last.t || '').slice(11, 19);
  $('latSummary').textContent = '共 ' + lat.length + ' 条采样';

  const latGrid = lat;
  const W = 640, H = 140, PL = 10, PR = 12, PT = 12, PB = 20;
  const vals = [];
  latGrid.forEach(s => { if (s.gw_ms != null) vals.push(s.gw_ms); if (s.net_ms != null) vals.push(s.net_ms); });
  const rawMax = Math.max(10, Math.max.apply(null, vals.concat([10])));
  const ymax = Math.max(50, Math.ceil(rawMax * 1.15 / 10) * 10);
  const n = latGrid.length;
  const X = i => n <= 1 ? (W - PR + PL) / 2 : PL + (W - PL - PR) * i / (n - 1);
  const Y = v => H - PB - (Math.min(v, ymax) / ymax) * (H - PT - PB);
  let s = '';
  [0, 0.5, 1].forEach(k => {
    const y = Y(ymax * k);
    s += '<line x1="' + PL + '" y1="' + y + '" x2="' + (W - PR) + '" y2="' + y + '" stroke="#e2e8f0" stroke-width="1" stroke-dasharray="3 4"/>';
  });
  function pathFor(key) {
    let d = '', pen = false;
    latGrid.forEach((pt, i) => {
      const v = pt[key];
      if (v == null) { pen = false; return; }
      d += (pen ? ' L' : ' M') + X(i).toFixed(1) + ',' + Y(v).toFixed(1);
      pen = true;
    });
    return d;
  }
  [['gw_ms', '#2563eb'], ['net_ms', '#0d9488']].forEach(p => {
    const d = pathFor(p[0]);
    if (d) s += '<path d="' + d + '" fill="none" stroke="' + p[1] + '" stroke-width="1.9" stroke-linejoin="round" stroke-linecap="round"/>';
  });
  const lastP = latGrid[n - 1];
  if (lastP.gw_ms != null) s += '<circle cx="' + X(n - 1).toFixed(1) + '" cy="' + Y(lastP.gw_ms).toFixed(1) + '" r="2.8" fill="#2563eb"/>';
  if (lastP.net_ms != null) s += '<circle cx="' + X(n - 1).toFixed(1) + '" cy="' + Y(lastP.net_ms).toFixed(1) + '" r="2.8" fill="#0d9488"/>';
  s += '<text x="' + (W - PR) + '" y="' + (PT - 2) + '" text-anchor="end" font-size="10" fill="#94a3b8">' + ymax + ' ms</text>';
  svg.innerHTML = s;
}

function renderTraffic(tel, dev, live) {
  const tr = tel.traffic || {};
  $('spDown').textContent = live ? fmtBytes(liveSpeed.down) + '/s' : '—';
  $('spUp').textContent = live ? fmtBytes(liveSpeed.up) + '/s' : '—';
  $('speedSrc').textContent = live ? '约 3 秒实时采样' : '设备不可达';
  $('todayRx').textContent = fmtBytes(tr.rx_bytes || 0);
  $('todayTx').textContent = fmtBytes(tr.tx_bytes || 0);
  $('todayDate').textContent = (tr.date || '今天') + ' 累计';
  $('devTotal').textContent = (dev && dev.data_up != null)
    ? ('设备累计计数器：上行 ' + fmtBytes(dev.data_up) + ' · 下行 ' + fmtBytes(dev.data_down))
    : '设备累计：—';
  const days = (tr.days || []).slice(-7).reverse();
  $('trafficDays').innerHTML = days.length
    ? days.map(x => '<span class="daychip">' + esc((x.date || '').slice(5)) + ' · ↑' + fmtBytes(x.tx) + ' ↓' + fmtBytes(x.rx) + '</span>').join('')
    : '';

  // 速率采样小图（每分钟一个点）
  const sp = (tr.samples || []).slice(-40);
  const sc = $('speedChart');
  if (sp.length < 2) {
    sc.innerHTML = '<text x="200" y="38" text-anchor="middle" font-size="10" fill="#94a3b8">采样积累中：每分钟记录一次设备速率</text>';
    return;
  }
  let mx = 1;
  sp.forEach(p => { mx = Math.max(mx, Number(p.up) || 0, Number(p.down) || 0); });
  mx = mx * 1.15;
  const SW = 400, SH = 70, SP = 4;
  const SX = i => SP + (SW - SP * 2) * i / (sp.length - 1);
  const SY = v => SH - SP - (Math.max(0, Math.min(mx, Number(v) || 0)) / mx) * (SH - SP * 2);
  let sh = '<line x1="' + SP + '" y1="' + (SH - SP) + '" x2="' + (SW - SP) + '" y2="' + (SH - SP) + '" stroke="#e2e8f0" stroke-width="1"/>';
  [['down', '#0d9488'], ['up', '#d97706']].forEach(kv => {
    let d = '';
    sp.forEach((p, i) => { d += (i ? ' L' : 'M') + SX(i).toFixed(1) + ',' + SY(p[kv[0]]).toFixed(1); });
    sh += '<path d="' + d + '" fill="none" stroke="' + kv[1] + '" stroke-width="1.7" stroke-linejoin="round" stroke-linecap="round"/>';
  });
  sc.innerHTML = sh;
}

function renderHealth(tel) {
  const h = tel.health || {};
  if (h.battery != null) {
    $('battVal').textContent = h.battery + '%';
    $('battSub').textContent = h.charging ? '充电中' : (h.battery_level === 'bad' ? '电量告急' : (h.battery_level === 'warn' ? '电量偏低' : '放电中'));
    $('battStat').className = 'stat ' + (h.battery_level === 'bad' ? 'bad' : (h.battery_level === 'warn' ? 'warn' : (h.charging ? 'ok' : '')));
  } else { $('battVal').textContent = '—'; $('battSub').textContent = '无数据'; $('battStat').className = 'stat'; }
  if (h.temp != null) {
    $('tempVal').textContent = h.temp + '℃';
    $('tempSub').textContent = h.temp_level === 'bad' ? '温度偏高' : (h.temp_level === 'warn' ? '偏热' : '温度正常');
    $('tempStat').className = 'stat ' + (h.temp_level === 'bad' ? 'bad' : (h.temp_level === 'warn' ? 'warn' : ''));
  } else { $('tempVal').textContent = '—'; $('tempSub').textContent = '无数据'; $('tempStat').className = 'stat'; }
  const msgs = h.messages || [];
  const hb = $('healthBadge');
  if (msgs.length) {
    hb.className = 'badge ' + (h.level === 'bad' ? 'bad' : 'warn');
    hb.textContent = h.level === 'bad' ? '需要处理' : '有提醒';
    $('healthMsg').textContent = '提醒：' + msgs.join('；');
    $('healthMsg').style.color = h.level === 'bad' ? '#b91c1c' : '#b45309';
  } else {
    hb.className = 'badge ok'; hb.textContent = '状态良好';
    $('healthMsg').textContent = '设备电量与温度状态正常';
    $('healthMsg').style.color = '';
  }
}

const EV_KIND = { reboot: '设备重启', outage: '断网', recover: '恢复', switch: '切换', carrier: '运营商变化', health: '看护提醒', device: '设备', warn: '异常' };
function renderTimeline(tel) {
  const evs = (tel.events || []).slice().reverse();
  $('evCount').textContent = evs.length ? ('最近 ' + evs.length + ' 条') : '';
  if (!evs.length) {
    $('timeline').innerHTML = '<div class="empty">暂无事件：设备重启、断网/恢复、网络切换、电量温度提醒会自动记录在这里</div>';
    return;
  }
  $('timeline').innerHTML = evs.map(e =>
    '<div class="ev k-' + esc(e.kind || '') + '"><span class="edot"></span><span class="et">' + esc((e.t || '').slice(5, 19)) + '</span>' +
    '<div><b>' + esc(e.title || '') + '</b>' + (e.detail ? '<small>' + esc(e.detail) + '</small>' : '') + '</div></div>'
  ).join('');
}

function matchesLockTarget(st, lock) {
  if (!lock || !st || !st.cls || st.cls === 'vpn' || st.cls === 'unknown') return true;
  return st.cls === lock.key;
}

function render(d) {
  data = d;
  const st = d.state || {};
  const settings = d.settings || {};
  const tel = d.telemetry || {};
  const lock = d.lock || {};

  if (document.activeElement !== $('lockToggle')) $('lockToggle').checked = d.lock_enabled === true;
  if (document.activeElement !== $('lockTargetSel')) $('lockTargetSel').value = lock.key || 'mobile';
  if (lock.key) {
    $('lockDesc').textContent = '目标：' + lock.name + ' · 出口偏离时自动切换到' + (lock.card_note || '对应设备卡') + '；关闭后仅保留手动检测与切换';
  } else {
    $('lockDesc').textContent = '开启后按频率巡检，出口不是锁定目标时自动矫正；关闭则仅保留手动检测与切换';
  }
  if (document.activeElement !== $('intervalSel')) $('intervalSel').value = String(d.interval_min || 15);
  if (document.activeElement !== $('autostartToggle')) $('autostartToggle').checked = !!d.autostart_enabled;
  if (document.activeElement !== $('gameToggle')) $('gameToggle').checked = !!d.game_mode_manual;
  if (document.activeElement !== $('gameDetectToggle')) $('gameDetectToggle').checked = d.game_detect !== false;

  const pill = $('pill');
  if (!d.watcher_alive) pill.innerHTML = '<span class="dot bad"></span>托盘未运行';
  else if (d.game_mode) pill.innerHTML = '<span class="dot vpn"></span>' + (d.game_auto && !d.game_mode_manual ? '游戏模式 · 自动' : '游戏模式 · 不自动切换');
  else if (d.lock_enabled !== true) pill.innerHTML = '<span class="dot warn"></span>自动锁定已关闭';
  else pill.innerHTML = '<span class="dot ok"></span>锁定' + esc(lock.name || '目标') + ' · 每 ' + (d.interval_min || 15) + ' 分钟';
  $('btnStart').style.display = d.watcher_alive ? 'none' : 'inline-block';
  $('banner').style.display = 'none';

  const cls = st.cls || '';
  const isVpn = st.status === 'vpn' || cls === 'vpn';
  let dotCls = '', badgeCls = 'neutral', badge = '等待首次检测';
  if (isVpn) {
    dotCls = 'vpn';
    if (st.action === 'switched') {
      badgeCls = 'accent'; badge = '已手动切换（VPN 下按设备侧确认）';
    } else if (st.action === 'failed') {
      badgeCls = 'warn'; badge = '手动切换失败';
    } else if (st.action === 'pending') {
      badgeCls = 'warn'; badge = '切换尚未生效';
    } else {
      badgeCls = 'vpn'; badge = 'VPN 出口 · 已跳过判定';
    }
  } else if (st.action === 'switched') {
    dotCls = 'ok'; badgeCls = 'accent';
    badge = (st.mode === 'manual' ? '已手动切换到' : '已自动矫正到') + (st.carrier || '');
  } else if (st.action === 'failed') {
    badgeCls = 'warn'; badge = st.mode === 'manual' ? '手动切换失败' : '自动矫正失败';
  } else if (st.action === 'pending') {
    badgeCls = 'warn'; badge = '切换尚未生效';
  } else if (d.lock_enabled === true && lock.name && st.time && !matchesLockTarget(st, lock)) {
    badgeCls = 'warn';
    badge = '偏离锁定目标：' + lock.name;
    dotCls = 'warn';
  } else if (st.status === 'unknown' || (st.status && !cls) || !st.time) {
    if (st.time) { badgeCls = 'warn'; badge = '查询失败'; dotCls = 'warn'; }
  } else {
    badge = '当前出口运营商'; dotCls = 'ok';
  }
  $('heroDot').className = 'bigdot ' + dotCls;
  $('carrier').textContent = st.carrier || (st.time ? '未知' : '—');
  const b = $('badge'); b.className = 'badge ' + badgeCls; b.textContent = badge;
  $('ip').textContent = st.ip || '—';
  $('desc').textContent = st.desc || '—';
  $('last').textContent = st.time || '—';

  const manual = settings.manual_target || '';
  const holdbar = $('holdbar');
  if (d.lock_enabled === true && manual && manual !== lock.key) {
    holdbar.style.display = 'flex';
    $('holdtext').textContent = '手动切换暂停中：当前停在' + (TARGET_LABEL[manual] || manual) +
      ' · 自动锁定到' + lockLabel(lock.name) + ' 已暂停';
  } else {
    holdbar.style.display = 'none';
  }

  const vpnbar = $('vpnbar');
  if (isVpn) {
    const reasons = ((st.vpn || {}).reasons || []);
    vpnbar.style.display = 'flex';
    $('vpntext').textContent = '检测到 VPN / 代理出口' + (reasons.length ? '（' + reasons.join('；') + '）' : '') +
      ' · 已跳过运营商判定与自动矫正，不会因 VPN 出口误切网络；退出 VPN 后自动恢复。';
  } else {
    vpnbar.style.display = 'none';
  }
  const gamebar = $('gamebar');
  gamebar.style.display = d.game_mode ? 'flex' : 'none';
  if (d.game_mode) {
    const names = (d.game_detected || []).join('、');
    if (d.game_auto) {
      $('gametext').textContent = '自动检测到游戏正在运行' + (names ? '：' + names : '') +
        ' · 已开启游戏模式并暂停自动切换网络' + (d.game_mode_manual ? '（手动游戏模式也已开启）' : '') +
        '；退出游戏后仅恢复开启前的状态，不改动自动锁定等开关。';
      $('gameOffBtn').style.display = d.game_mode_manual ? '' : 'none';
    } else {
      $('gametext').textContent = '游戏模式已开启：仅按频率检测，不会自动切换网络，也不会触发设备侧自动矫正。';
      $('gameOffBtn').style.display = '';
    }
  }

  // 点击托盘图标时复用已打开的标签页：服务端递增 focus_seq，这里把页面带到前台
  if (d.focus_seq != null) {
    if (focusSeq == null) focusSeq = d.focus_seq;
    else if (d.focus_seq !== focusSeq) {
      focusSeq = d.focus_seq;
      const pageHidden = document.visibilityState !== 'visible';
      if (!document.hasFocus || !document.hasFocus()) {
        try { window.focus(); } catch (e) {}
      }
      // 页面本来就显示在当前标签页（例如浏览器全屏停在本页）时保持不动：不滚动、不改标题
      if (pageHidden) {
        try {
          document.title = '● MiFi 网络状态';
          setTimeout(() => { document.title = 'MiFi 网络状态'; }, 2500);
        } catch (e) {}
        try { window.scrollTo({ top: 0, behavior: 'smooth' }); } catch (e) {}
        setHint('已切换到已打开的面板', true);
      }
    }
  }

  // 设备侧状态（三家运营商一视同仁，只显示实际运营商 / 卡槽）
  const dev = d.device;
  const live = d.device_live === true;
  updateLiveSpeed(dev, live);
  const dTitle = $('devTitle'), dBadge = $('devBadge');
  if (dev) {
    dTitle.textContent = (dev.snet || dev.carrier || '设备') + (live ? ' · 实时' : '（上次记录）');
    if (dev.carrier && dev.carrier !== '未知') { dBadge.className = 'badge neutral'; dBadge.textContent = '设备侧：' + dev.carrier; }
    else if (dev.snet) { dBadge.className = 'badge neutral'; dBadge.textContent = '设备侧：' + dev.snet; }
    else { dBadge.className = 'badge neutral'; dBadge.textContent = '设备侧'; }
    $('devSnet').textContent = (dev.snet || '—') + (dev.usemnc != null ? '（usemnc=' + dev.usemnc + '）' : '');
    $('devCarrier').textContent = (dev.carrier || '—') + (dev.gispid ? '（' + dev.gispid + '）' : '');
    $('devSig').innerHTML = signalHtml(dev.sig_dbm) + (dev.sig_pct != null ? ' <span style="color:var(--muted);font-weight:400">· ' + dev.sig_pct + '%</span>' : '');
    $('devBand').textContent = [dev.sig_type, dev.band].filter(Boolean).join(' · ') || '—';
    $('devCount').textContent = (dev.client_count != null ? dev.client_count : 0) + ' 台' + (dev.ssid ? ' · WiFi「' + dev.ssid + '」' : '');
    const pows = [];
    if (dev.battery != null) pows.push(dev.battery + '%' + (dev.charging ? ' · 充电中' : ''));
    if (dev.temp != null) pows.push(dev.temp + '℃');
    $('devPower').textContent = pows.join(' · ') || '—';
    $('devSpeed').textContent = live ? ('↓ ' + fmtBytes(liveSpeed.down) + '/s · ↑ ' + fmtBytes(liveSpeed.up) + '/s') : '—';
    $('devIccid').textContent = dev.iccid || '—';
    $('devUptime').textContent = dev.uptime != null ? fmtDuration(dev.uptime) : '—';
    const cs = Array.isArray(dev.clients) ? dev.clients : [];
    $('devClients').innerHTML = cs.length
      ? '<span style="font-size:12px;color:var(--muted)">已连接设备：</span>' + cs.map(c => '<span class="clientchip"><b>' + esc(c.name || c.mac || '未知设备') + '</b>' + (c.ip ? ' · ' + esc(c.ip) : '') + '</span>').join('')
      : '<span style="font-size:12px;color:var(--muted)">暂无已连接设备列表</span>';
  } else {
    dTitle.textContent = '未连上随身 WiFi 设备';
    dBadge.className = 'badge warn'; dBadge.textContent = '设备不可达';
    ['devSnet','devCarrier','devSig','devBand','devCount','devPower','devSpeed','devIccid','devUptime'].forEach(id => { $(id).textContent = '—'; });
    $('devClients').innerHTML = '';
  }

  const patrolOn = d.watcher_alive && d.lock_enabled === true;
  deadline = patrolOn && d.next_seconds != null ? Date.now() + d.next_seconds * 1000 : 0;

  renderLatency(tel);
  renderTraffic(tel, dev, live);
  renderHealth(tel);
  renderTimeline(tel);

  const rows = (d.history || []).slice().reverse();
  const tb = $('hist');
  if (!rows.length) {
    tb.innerHTML = '<tr><td colspan="5" class="empty">还没有检测记录，点“立即检测”试试</td></tr>';
  } else {
    tb.innerHTML = rows.map(r => {
      let note = '—';
      if (r.action === 'switched') note = r.mode === 'manual' ? '手动切换' : '自动矫正';
      else if (r.action === 'failed') note = '<span class="t-warn">切换失败</span>';
      else if (r.action === 'pending') note = '<span class="t-warn">未生效</span>';
      const unk = (r.judge === '查询失败' || !r.judge);
      const vpnRow = r.judge === 'VPN/代理出口';
      const chip = '<span class="chip ' + (unk ? 'unk' : (vpnRow ? 'vpn' : 'inf')) + '">' + esc(r.judge || '查询失败') + '</span>';
      return '<tr><td>' + esc(r.time) + '</td><td>' + esc(r.ip) + '</td><td>' + chip + '</td><td>' + note +
             '</td><td class="desc" title="' + esc(r.desc) + '">' + esc(r.desc || '—') + '</td></tr>';
    }).join('');
  }
  $('count').textContent = '共 ' + rows.length + ' 条（最新在前）';
  updateCountdown();
}

function updateCountdown() {
  if (!data) return;
  if (!data.watcher_alive) { $('nextVal').textContent = '托盘未运行'; return; }
  if (data.lock_enabled !== true) { $('nextVal').textContent = '自动锁定已关闭'; return; }
  if (!deadline) { $('nextVal').textContent = data.next_time || '—'; return; }
  const remain = (deadline - Date.now()) / 1000;
  if (remain <= 0) { $('nextVal').textContent = '即将检测…'; return; }
  $('nextVal').textContent = data.next_time + '（约 ' + fmtSec(remain) + ' 后）';
}

async function load() {
  try {
    const r = await fetch('/api/state', { cache: 'no-store' });
    render(await r.json());
  } catch (e) {
    $('banner').style.display = 'block';
    $('pill').innerHTML = '<span class="dot bad"></span>状态服务已停止';
  }
}

function setBusy(on) {
  ['btnCheck', 'btnMobile', 'btnTelecom', 'btnUnicom'].forEach(id => {
    const el = $(id);
    if (el) el.disabled = on;
  });
}

async function runCheck() {
  const btn = $('btnCheck');
  if (btn.disabled) return;
  setBusy(true);
  btn.textContent = '检测中…';
  const gm = data && data.game_mode;
  const lk = (data && data.lock) || {};
  let autoNote = '';
  if (gm) autoNote = '（游戏模式：仅检测，不自动切换网络）';
  else if (data && data.lock_enabled === true && !((data.settings || {}).manual_target)) {
    autoNote = '（自动锁定：偏离' + (lk.name || '目标') + '时自动矫正）';
  }
  setHint('正在查询本机出口运营商' + autoNote + '…', false);
  try {
    const r = await fetch('/api/check', { method: 'POST' });
    const j = await r.json();
    render(j);
    if (j.error) setHint(j.error, true);
    else if (j.timed_out) setHint('检测/矫正仍在进行中，页面稍后会自动刷新结果', true);
    else if (j.state && j.state.action === 'switched') {
      const verb = j.state.mode === 'manual' ? '已手动切换到' : '已自动矫正到';
      setHint('检测完成：' + verb + (j.state.carrier || ''), true);
    } else setHint('检测完成 ' + new Date().toLocaleTimeString('zh-CN', { hour12: false }), true);
  } catch (e) {
    setHint('检测失败：本地服务无响应', true);
  }
  btn.textContent = '立即检测';
  setBusy(false);
}

async function switchTo(target) {
  if (window.__busy) return;
  window.__busy = true;
  setBusy(true);
  const btnId = { mobile: 'btnMobile', telecom: 'btnTelecom', unicom: 'btnUnicom' }[target] || 'btnMobile';
  const btn = $(btnId);
  const oldText = btn ? btn.textContent : '';
  if (btn) btn.textContent = '切换中…';
  const label = TARGET_LABEL[target] || target;
  const tips = {
    mobile: '正在切换到中国移动（设备重拨约 20–60 秒）…',
    telecom: '正在切换到中国电信（设备重拨约 20–60 秒）…',
    unicom: '正在尝试切换到中国联通（远端云卡，不可用时设备会自动留在原网络）…'
  };
  setHint(tips[target] || '正在切换…', false);
  try {
    const r = await fetch('/api/switch', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ target })
    });
    const j = await r.json();
    render(j);
    const st = j.state || {};
    const res = j.result || {};
    if (res.timed_out) {
      setHint('操作仍在进行中，完成后本页会自动刷新结果', true);
    } else if (st.action === 'switched' && st.mode === 'manual') {
      if (st.status === 'vpn') setHint('已切换到' + label + '（VPN 开启中，按设备侧确认）', true);
      else setHint('已切换到' + (st.carrier || label) + (st.ip ? '（' + st.ip + '）' : ''), true);
    } else if (st.action === 'failed') {
      setHint('切换未成功：' + (st.reason || res.reason || '设备未切换'), true);
    } else if (st.cls === target) {
      setHint('当前已在' + label + (st.ip ? '（' + st.ip + '）' : ''), true);
    } else if (st.status === 'vpn' && j.device && j.device.carrier_cls === target) {
      setHint('当前已在' + label + '（VPN 开启中，设备侧确认）', true);
    } else {
      setHint('切换未成功：' + (st.reason || res.reason || '设备未切换'), true);
    }
  } catch (e) {
    setHint('切换请求失败：本地服务无响应', true);
  }
  if (btn) btn.textContent = oldText;
  setBusy(false);
  window.__busy = false;
}

async function startWatcher() {
  try {
    const r = await fetch('/api/start-watcher', { method: 'POST' });
    const j = await r.json();
    setHint(j.ok ? '托盘程序已启动' : ('启动失败：' + (j.error || '未知原因')), true);
  } catch (e) { setHint('启动失败：本地服务无响应', true); }
  setTimeout(load, 1500);
}

// ---------------- 日志 / 归档 / 导出 ----------------
async function showLog(date) {
  $('modal').classList.add('show');
  $('logTitle').textContent = date ? ('检测日志 · ' + date + '（按天归档）') : '检测日志（watch.log 最近记录）';
  const exp = $('logExport');
  exp.href = '/api/export.csv?date=' + encodeURIComponent(date || 'all');
  exp.textContent = date ? '导出当日 CSV' : '导出全部 CSV';
  $('logPre').textContent = '加载中…';
  try {
    const r = await fetch('/api/log' + (date ? '?date=' + encodeURIComponent(date) : ''), { cache: 'no-store' });
    if (!r.ok) { $('logPre').textContent = '（没有找到该日归档）'; return; }
    $('logPre').textContent = (await r.text()) || '（暂无日志记录）';
  } catch (e) { $('logPre').textContent = '读取日志失败'; }
}
function closeLog() { $('modal').classList.remove('show'); }

async function showArchives() {
  $('archiveModal').classList.add('show');
  $('archiveList').innerHTML = '<div class="empty">加载中…</div>';
  try {
    const r = await fetch('/api/archives', { cache: 'no-store' });
    const list = await r.json();
    if (!list.length) {
      $('archiveList').innerHTML = '<div class="empty">还没有按天归档。产生检测记录后会自动写入 logs/日期.log</div>';
      return;
    }
    $('archiveList').innerHTML = list.map(a =>
      '<div class="archrow"><div><b>' + esc(a.date) + '</b><span class="sub" style="margin-left:8px">' + a.lines + ' 条 · ' + fmtBytes(a.bytes) + '</span></div>' +
      '<div style="display:flex;gap:8px"><button class="btn-mini" onclick="closeArchives();showLog(\'' + esc(a.date) + '\')">查看</button>' +
      '<a class="btn-mini" href="/api/export.csv?date=' + encodeURIComponent(a.date) + '">导出 CSV</a></div></div>'
    ).join('');
  } catch (e) { $('archiveList').innerHTML = '<div class="empty">读取归档失败</div>'; }
}
function closeArchives() { $('archiveModal').classList.remove('show'); }

document.addEventListener('keydown', e => {
  if (e.key !== 'Escape') return;
  if ($('confirmModal').classList.contains('show')) closeConfirm(false);
  else if ($('archiveModal').classList.contains('show')) closeArchives();
  else closeLog();
});

window.addEventListener('pagehide', () => {
  try { navigator.sendBeacon('/api/bye'); } catch (e) {}
});

load();
setInterval(load, 3000);
setInterval(updateCountdown, 500);
</script>
</body>
</html>
"""

# 页面里的设备地址跟随 watch.DEVICE_HOST（默认 192.168.0.1，可用环境变量 MIFI_DEVICE_HOST 覆盖）
PAGE_HTML = PAGE.replace("192.168.0.1", watch.DEVICE_HOST)


# ---------------------------------------------------------------- HTTP

def _focus_panel_window() -> bool:
    """若已有浏览器窗口正在显示本面板（窗口标题含页面标题），把它切到前台。

    只改变前台/焦点，不改变窗口显示状态：仅在窗口最小化时才 SW_RESTORE，
    绝不调用 SW_RESTORE 去“还原”最大化或全屏（F11）的浏览器窗口，避免全屏被缩小。
    """
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        user32.EnumWindows.argtypes = [WNDENUMPROC, wt.LPARAM]
        user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
        user32.IsWindowVisible.argtypes = [wt.HWND]
        user32.IsIconic.argtypes = [wt.HWND]
        user32.IsIconic.restype = wt.BOOL
        user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
        user32.SetForegroundWindow.argtypes = [wt.HWND]
        user32.BringWindowToTop.argtypes = [wt.HWND]
        user32.GetForegroundWindow.restype = wt.HWND
        user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
        user32.GetWindowThreadProcessId.restype = wt.DWORD
        user32.AttachThreadInput.argtypes = [wt.DWORD, wt.DWORD, wt.BOOL]
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentThreadId.restype = wt.DWORD

        hits = []

        def _cb(hwnd, _lparam):
            try:
                if not user32.IsWindowVisible(hwnd):
                    return True
                buf = ctypes.create_unicode_buffer(512)
                user32.GetWindowTextW(hwnd, buf, 512)
                title = buf.value or ""
                if "MiFi 网络状态" in title:
                    hits.append(hwnd)
            except Exception:
                pass
            return True

        user32.EnumWindows(WNDENUMPROC(_cb), 0)
        if not hits:
            return False

        fg = user32.GetForegroundWindow()
        # 多个候选时优先当前前台窗口，其次第一个（通常就是正在显示面板的浏览器窗口）
        target = fg if fg in hits else hits[0]
        if fg == target:
            return True  # 已经在前台：什么都不做（不滚动、不改标题、不动窗口尺寸）

        # 仅当窗口最小化时才还原；最大化 / 全屏（F11）窗口保持原状，只切前台
        if user32.IsIconic(target):
            user32.ShowWindow(target, 9)  # SW_RESTORE

        fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
        cur_tid = kernel32.GetCurrentThreadId()
        try:
            if fg_tid and fg_tid != cur_tid:
                user32.AttachThreadInput(fg_tid, cur_tid, True)
            user32.SetForegroundWindow(target)
            user32.BringWindowToTop(target)
            if fg_tid and fg_tid != cur_tid:
                user32.AttachThreadInput(fg_tid, cur_tid, False)
        except Exception:
            try:
                user32.SetForegroundWindow(target)
            except Exception:
                pass
        return True
    except Exception:
        return False


CLIENT_WINDOW = 100  # 秒；多久内有页面轮询就认为已有打开的标签页


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False  # Windows 下避免两个实例同时监听同一端口

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.last_activity = time.time()
        self.last_client = 0.0
        self.focus_seq = 0


def _csv_bytes(rows, header):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    for r in rows:
        w.writerow(r)
    return b"\xef\xbb\xbf" + buf.getvalue().encode("utf-8")


def _action_label(row):
    a = row.get("action") or ""
    if a == "switched":
        return "手动切换" if row.get("mode") == "manual" else "自动矫正"
    if a == "failed":
        return "切换失败"
    if a == "pending":
        return "未生效"
    return ""


class Handler(BaseHTTPRequestHandler):
    server_version = "MiFiNetWatchUI/2.0"

    def log_message(self, *args):  # 不写访问日志
        pass

    def _send(self, code: int, body: bytes, ctype: str, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _json(self, obj):
        self._send(200, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _read_json(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n > 0:
                return json.loads(self.rfile.read(min(n, 2048)).decode("utf-8"))
        except Exception:
            pass
        return {}

    def do_GET(self):
        self.server.last_activity = time.time()
        parts = urlsplit(self.path)
        path = parts.path
        qs = parse_qs(parts.query)
        date = (qs.get("date") or [""])[0].strip()
        if path in ("/", "/index.html"):
            self._send(200, PAGE_HTML.encode("utf-8"), "text/html; charset=utf-8")
        elif path == "/api/state":
            self.server.last_client = time.time()
            st = build_state()
            st["focus_seq"] = self.server.focus_seq
            self._json(st)
        elif path == "/api/activate":
            # 托盘图标被点击：若已有页面在轮询就不新开标签页，只把现有页面/窗口带到前台
            now = time.time()
            has_client = (now - self.server.last_client) < CLIENT_WINDOW
            self.server.focus_seq += 1
            focused = _focus_panel_window()
            self._json({"ok": True, "clients": has_client, "focused": focused})
        elif path == "/api/log":
            if date:
                text = watch.read_archive(date)
                if text is None:
                    self._send(404, "没有找到该日归档".encode("utf-8"), "text/plain; charset=utf-8")
                    return
            else:
                try:
                    text = LOG_FILE.read_text(encoding="utf-8", errors="replace") if LOG_FILE.exists() else ""
                except Exception:
                    text = ""
            self._send(200, text.encode("utf-8"), "text/plain; charset=utf-8")
        elif path == "/api/archives":
            self._json(watch.list_archives())
        elif path == "/api/export.csv":
            if date and date != "all":
                text = watch.read_archive(date) or ""
                rows = parse_log_text(text)
                fname = f"mifi-log-{date}.csv"
            else:
                rows = parse_log_text("\n".join(all_log_lines()))
                fname = "mifi-log-all.csv"
            out = [[r["time"], r["ip"], r["judge"], _action_label(r), "手动" if r["mode"] == "manual" else ("自动" if r["mode"] == "auto" else ""), r["desc"], r["reason"]] for r in rows]
            body = _csv_bytes(out, ["时间", "出口IP", "判定", "处理", "方式", "识别信息", "原因"])
            self._send(200, body, "text/csv; charset=utf-8",
                       {"Content-Disposition": f'attachment; filename="{fname}"'})
        elif path == "/api/export-events.csv":
            try:
                evs = watch.load_metrics().get("events") or []
            except Exception:
                evs = []
            kmap = {"reboot": "设备重启", "outage": "断网", "recover": "恢复", "switch": "切换",
                    "carrier": "运营商变化", "health": "看护提醒", "device": "设备", "warn": "异常", "game": "游戏模式"}
            body = _csv_bytes([[e.get("t", ""), kmap.get(e.get("kind", ""), e.get("kind", "")), e.get("title", ""), e.get("detail", "")] for e in evs],
                              ["时间", "类型", "事件", "详情"])
            self._send(200, body, "text/csv; charset=utf-8",
                       {"Content-Disposition": 'attachment; filename="mifi-events.csv"'})
        elif path == "/favicon.ico":
            self._send(204, b"", "image/x-icon")
        else:
            self._send(404, b"not found", "text/plain; charset=utf-8")

    def do_POST(self):
        self.server.last_activity = time.time()
        path = urlsplit(self.path).path
        if path == "/api/check":
            old_time = str(load_state().get("time") or "")
            timed_out = False
            err = ""
            if watcher_alive() and signal_tray(EVENT_WAKE):
                # 托盘做完整巡检：自动锁定开启且目标可切卡、当前偏离时会自动矫正并复检
                timed_out = not wait_state_change(old_time, CHECK_WAIT)
            elif not watcher_alive():
                # 托盘已退出：不再做任何检测或日志记录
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
                    watch.append_log(
                        datetime.now().strftime("%Y-%m-%d %H:%M:%S") + f" [ERROR] ui check: {exc!r}"
                    )
            _dev_cache["t"] = 0.0
            st = build_state()
            st["timed_out"] = timed_out
            if err:
                st["error"] = err
            self._json(st)
        elif path in ("/api/switch", "/api/switch-mobile"):
            target = "mobile"
            body = self._read_json()
            if path == "/api/switch":
                target = str(body.get("target") or "mobile")
            if target not in ("mobile", "telecom", "unicom"):
                target = "mobile"
            old_time = str(load_state().get("time") or "")
            res = None
            event_name = {
                "mobile": EVENT_SWITCH,
                "telecom": EVENT_SWITCH_TELECOM,
                "unicom": EVENT_SWITCH_UNICOM,
            }[target]
            if watcher_alive() and signal_tray(event_name):
                switched_in_time = wait_state_change(old_time, SWITCH_WAIT)
            elif not watcher_alive():
                switched_in_time = True
                res = {"ok": False, "reason": "托盘程序未运行，已停止后台切换与记录", "target": target, "label": ""}
            else:
                switched_in_time = True
                try:
                    res = watch.manual_switch(target)
                    try:
                        watch.record_device(watch.device_info(timeout=1.5, attempts=1))
                    except Exception:
                        pass
                except Exception as exc:
                    watch.append_log(
                        datetime.now().strftime("%Y-%m-%d %H:%M:%S") + f" [ERROR] ui switch: {exc!r}"
                    )
                    res = {"ok": False, "reason": "切换过程出错", "target": target}
            _dev_cache["t"] = 0.0
            st = build_state()
            if res is not None:
                st["result"] = {
                    "delegated": False,
                    "target": target,
                    "timed_out": False,
                    "ok": bool(res.get("ok")),
                    "already": bool(res.get("already")),
                    "switched": bool(res.get("switched")),
                    "reason": res.get("reason", ""),
                    "label": res.get("label", ""),
                }
            else:
                st["result"] = {"delegated": True, "target": target, "timed_out": not switched_in_time}
            self._json(st)
        elif path in ("/api/patrol", "/api/lock"):
            body = self._read_json()
            if path == "/api/patrol":
                body = {"enabled": bool(body.get("enabled"))} if "enabled" in body else {}
            _apply_lock_settings(body)
            self._json(build_state())
        elif path == "/api/resume-lock":
            s = watch.load_settings()
            if s.get("manual_target"):
                watch.save_settings({"manual_target": ""})
                if watcher_alive():
                    signal_tray(EVENT_SETTINGS)
            self._json(build_state())
        elif path == "/api/game-mode":
            body = self._read_json()
            if "enabled" in body:
                watch.save_settings({"game_mode": bool(body.get("enabled"))})
                if watcher_alive():
                    signal_tray(EVENT_GAME_MODE)
            self._json(build_state())
        elif path == "/api/game-detect":
            body = self._read_json()
            if "enabled" in body:
                enabled = bool(body.get("enabled"))
                s = {"game_detect": enabled}
                if not enabled:
                    s["game_auto"] = False
                    s["game_detected"] = []
                watch.save_settings(s)
                if watcher_alive():
                    signal_tray(EVENT_GAME_MODE)
            self._json(build_state())
        elif path == "/api/interval":
            body = self._read_json()
            try:
                v = int(body.get("interval_min"))
            except Exception:
                v = None
            if v in watch.ALLOWED_INTERVALS:
                watch.save_settings({"interval_min": v})
                if watcher_alive():
                    signal_tray(EVENT_RESCHEDULE)
            self._json(build_state())
        elif path == "/api/autostart":
            body = self._read_json()
            if "enabled" in body:
                watch.set_autostart(bool(body.get("enabled")))
            self._json(build_state())
        elif path == "/api/bye":
            # 标签页关闭/离开：清空在线标记，下次点击托盘可立即重新打开标签页
            self.server.last_client = 0.0
            self._json({"ok": True})
        elif path == "/api/start-watcher":
            if watcher_alive():
                self._json({"ok": True, "already": True})
            else:
                try:
                    watch.launch_detached(watch.tray_command())
                    self._json({"ok": True})
                except Exception as exc:
                    self._json({"ok": False, "error": repr(exc)})
        else:
            self._send(404, b"not found", "text/plain; charset=utf-8")


def _watchdog(server: Server, managed: bool = False):
    while True:
        time.sleep(2)
        if managed and not watcher_alive():
            # 托盘已退出：面板服务随之退出，不再保留任何后台进程
            server.shutdown()
            return
        if time.time() - server.last_activity > IDLE_TIMEOUT:
            server.shutdown()
            return


def _port_in_use() -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.3)
    try:
        return s.connect_ex((HOST, PORT)) == 0
    finally:
        s.close()


def _activate_existing():
    """通知已运行的面板服务：把已打开的页面/窗口带到前台，而不是新开标签页。"""
    try:
        with urllib.request.urlopen(f"http://{HOST}:{PORT}/api/activate", timeout=1.5) as r:
            return json.loads(r.read().decode("utf-8", errors="replace"))
    except Exception:
        return None


def _open_or_activate():
    """已有面板页面时只激活旧标签页；否则才新开浏览器标签页。"""
    info = _activate_existing()
    if info and info.get("clients") and not info.get("focused"):
        # 已有页面轮询：服务端已递增 focus_seq，页面会把自身切到前台；不新开标签页
        return
    if info and info.get("clients"):
        return
    webbrowser.open(f"http://{HOST}:{PORT}/")


def main():
    url = f"http://{HOST}:{PORT}/"
    managed = "--managed" in sys.argv
    no_browser = "--no-browser" in sys.argv or os.environ.get("MIFI_NO_BROWSER") == "1"
    if _port_in_use():
        if no_browser:
            _activate_existing()
        else:
            _open_or_activate()
        return
    try:
        server = Server((HOST, PORT), Handler)
    except OSError:
        if no_browser:
            _activate_existing()
        else:
            _open_or_activate()
        return
    threading.Thread(target=_watchdog, args=(server, managed), daemon=True).start()
    if not no_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    finally:
        try:
            server.server_close()
        except Exception:
            pass


if __name__ == "__main__":
    try:
        main()
    except Exception:
        import traceback

        (BASE / "ui-error.log").write_text(traceback.format_exc(), encoding="utf-8")
