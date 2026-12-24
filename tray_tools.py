"""托盘维护功能。诊断文件按字段重建，不复制原始日志或配置。"""
import json
import os
import re
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

import watch

VERSION = "1.4.1"
PROJECT = "sunday1516/MiFi-Net-Watch"
RELEASES = f"https://github.com/{PROJECT}/releases"
API = f"https://api.github.com/repos/{PROJECT}/releases?per_page=30"


def version_key(tag):
    if isinstance(tag, str) and re.fullmatch(r"[vV]?[0-9]{1,6}(?:\.[0-9]{1,6}){2,3}", tag):
        parts = tuple(map(int, tag.lstrip("vV").split(".")))
        return parts + (0,) * (4 - len(parts))
    return None


def latest_windows(items):
    if not isinstance(items, list):
        raise ValueError("无法解析发行列表")
    versions = []
    for item in items:
        if not isinstance(item, dict) or item.get("draft") or item.get("prerelease"):
            continue
        tag = item.get("tag_name")
        key = version_key(tag)
        if not key or not isinstance(item.get("assets"), list):
            continue
        for asset in item["assets"]:
            if not isinstance(asset, dict):
                continue
            name = str(asset.get("name", "")).lower()
            if ("android" not in name and name.endswith((".exe", ".msi", ".zip"))
                    and (name.endswith((".exe", ".msi")) or re.search(r"(?:^|[-_.])(windows|win64|win|all)(?:[-_.]|$)", name))):
                versions.append((key, tag))
                break
    if not versions:
        raise ValueError("未找到 Windows 正式版")
    return max(versions)[1]


def fetch_releases():
    request = urllib.request.Request(API, headers={
        "User-Agent": "MiFiPilot-Windows", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(request, timeout=10) as response:
        raw = response.read(2_000_001)
    if len(raw) > 2_000_000:
        raise ValueError("发行列表过大")
    return json.loads(raw)


def check_update():
    return latest_windows(fetch_releases())


def _read(path, limit, tail=False):
    with path.open("rb") as f:
        size = f.seek(0, os.SEEK_END)
        if size > limit and not tail:
            raise ValueError("oversized")
        f.seek(max(size - limit, 0))
        return f.read(limit).decode("utf-8-sig", errors="replace")


def _choice(value, choices):
    return value if isinstance(value, str) and value in choices else None


def _stamp(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}", value):
        return value
    return None


def _number(value, low, high):
    if type(value) in (float, int) and low <= value <= high:
        return round(value, 2)
    return None


def _flags(data, keys):
    return {k: data[k] for k in keys if type(data.get(k)) is bool}


def _rows(data, key, count):
    rows = data.get(key)
    return [r for r in rows[-count:] if isinstance(r, dict)] if isinstance(rows, list) else []


_CARRIERS = ("mobile", "unicom", "telecom", "other", "vpn", "unknown")
_ACTIONS = ("ok", "switched", "pending", "failed", "unknown", "vpn")
_KINDS = ("health", "device", "game", "reboot", "outage", "recover", "switch", "warn", "carrier")
_ERROR = re.compile(r"\b(ValueError|TypeError|KeyError|OSError|PermissionError|FileNotFoundError|"
                    r"TimeoutError|ConnectionError|URLError|HTTPError|RuntimeError|AttributeError|"
                    r"TclError|IndexError|UnicodeDecodeError|JSONDecodeError|ImportError|NameError|"
                    r"UnboundLocalError|AssertionError|ZeroDivisionError|OverflowError|MemoryError)\b")
_FRAME = re.compile(r'(?:["\\/])(watch_ui|watch|app|tray|tray_tools)\.py", line ([0-9]{1,5})\b')
_LOG = re.compile(r"^([0-9 :-]{19}) \[(出口|未知|VPN|ERROR|SWITCH|GAME|WARN|MOBILE|NON-MOBILE|UNKNOWN)\] (.*)$")


def _error_details(text):
    names = list(dict.fromkeys(_ERROR.findall(text)))[:4]
    frames = [f"{name}.py:{line}" for name, line in _FRAME.findall(text)[-10:]]
    codes = re.findall(r"\[(?:WinError|Errno) ([0-9]{1,5})\]", text)[:3]
    return {"exceptions": names, "frames": frames, "codes": codes}


def safe_log(text):
    records = []
    for line in text.splitlines()[-500:]:
        m = _LOG.match(line)
        if not m or not _stamp(m[1]):
            continue
        ts, kind, detail = m.groups()
        record = {"time": ts, "kind": kind}
        if kind == "ERROR":
            for component in ("ui render", "ui action", "ui check", "ui switch", "settings",
                              "open panel", "check", "tray", "app", "switch", "panel"):
                if detail.startswith((component + ":", component + "(")):
                    record["component"] = component
                    break
            record.update(_error_details(detail))
        else:
            for label in ("中国移动", "中国联通", "中国电信", "中国广电", "VPN/代理出口", "系统代理未验证"):
                if label in detail.split("|", 1)[0]:
                    record["carrier"] = label
                    break
            for key, allowed in (("action", _ACTIONS), ("mode", ("auto", "manual"))):
                value = re.search(r"\b" + key + r"=(\w+)", detail)
                if value and value[1] in allowed:
                    record[key] = value[1]
            if kind == "SWITCH":
                record["result"] = next((r for r in ("失败", "成功", "超时", "已发送") if r in detail), "未确认")
        records.append(record)
    return records


def diagnostic_files(base):
    base = Path(base)
    inputs = {}

    def read(name, parse_json=False):
        try:
            text = _read(base / name, 4_194_304 if parse_json else 524_288, not parse_json)
            result = json.loads(text) if parse_json else text
            if parse_json and not isinstance(result, dict):
                raise ValueError()
            inputs[name] = "ok"
            return result
        except FileNotFoundError:
            inputs[name] = "missing"
        except (OSError, ValueError, RecursionError):
            inputs[name] = "unreadable"
        return {} if parse_json else ""

    settings = read("settings.json", True)
    state = read("state.json", True)
    metrics = read("metrics.json", True)
    logs = safe_log(read("watch.log"))
    ui_error = _error_details(read("ui-error.log"))
    config = _flags(settings, ("lock_enabled", "patrol_enabled", "game_mode", "game_detect", "game_auto"))
    for key in ("manual_target", "lock_target"):
        config[key] = _choice(settings.get(key), watch.LOCK_TARGET_KEYS)
    interval = settings.get("interval_min")
    config["interval_min"] = interval if interval in watch.ALLOWED_INTERVALS else None
    current = _flags(state, ("normal_net",))
    current.update(time=_stamp(state.get("time")), cls=_choice(state.get("cls"), _CARRIERS),
                   status=_choice(state.get("status"), ("ok", "vpn", "unknown")),
                   action=_choice(state.get("action"), _ACTIONS),
                   mode=_choice(state.get("mode"), ("auto", "manual")))
    vpn = state.get("vpn")
    if isinstance(vpn, dict) and vpn.get("system_proxy") in ("verified", "unverified"):
        current["system_proxy"] = vpn["system_proxy"]
    reasons = vpn.get("reasons") if isinstance(vpn, dict) else None
    if isinstance(reasons, list):
        current["signals"] = [key for key in ("命中 VPN 网卡路由", "可能存在分流", "活动虚拟网卡",
                              "被标记为代理", "托管机房", "出口位于中国境外")
                              if any(isinstance(r, str) and key in r for r in reasons)]
    device = metrics.get("device")
    if not isinstance(device, dict):
        device = {}
    samples = {
        "device": {k: _number(device.get(k), lo, hi) for k, lo, hi in
                   (("battery", 0, 100), ("temp", -50, 150), ("sig_dbm", -200, 0), ("charging", 0, 1))},
        "events": [{"t": _stamp(r.get("t")), "kind": _choice(r.get("kind"), _KINDS)}
                   for r in _rows(metrics, "events", 80)],
        "latency": [dict(t=_stamp(r.get("t")), **{k: _number(r.get(k), 0, 60000 if k.endswith("ms") else 100)
                    for k in ("gw_ms", "net_ms", "gw_loss", "net_loss")}) for r in _rows(metrics, "latency", 30)],
    }
    info = {"format": 1, "app_version": VERSION, "windows_build": sys.getwindowsversion().build,
            "bits": 64 if sys.maxsize > 2**32 else 32, "inputs": inputs,
            "local_network": watch.local_network_status(), "settings": config, "last_check": current}
    files = {"diagnostics.json": info, "metrics-summary.json": samples, "ui-error-summary.json": ui_error}
    result = {name: json.dumps(data, ensure_ascii=False, indent=2) for name, data in files.items()}
    result["watch.redacted.log"] = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in logs)
    result["README.txt"] = (
        "MiFiPilot 随航 反馈包 · 仅在本机生成，未上传。\n"
        "发送前请检查内容，并补充问题发生时间、操作步骤、预期和实际结果。\n"
        "包含版本、部分选项、网络状态、设备与延迟摘要、最近事件和最多 500 条脱敏日志。\n"
        "保留时间和运营商类别。原始日志、网络地址、设备标识、地名和文件路径均未打包。\n"
        "inputs 中 missing 表示无此文件，unreadable 表示读取或解析失败，空日志表示暂无可解析记录。\n")
    return result


def export_feedback(destination, base):
    path = Path(destination)
    if path.suffix.lower() != ".zip":
        raise ValueError("请选择 ZIP 文件")
    files = diagnostic_files(base)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as fp:
            temporary = Path(fp.name)
            with zipfile.ZipFile(fp, "w", zipfile.ZIP_DEFLATED) as archive:
                for name, text in files.items():
                    archive.writestr(name, text.encode("utf-8"))
        os.replace(temporary, path)
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)
