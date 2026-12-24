#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MiFi 网络检测 / 自动切卡核心（由托盘程序 tray.py 与状态面板 watch_ui.py 调用）。

  - 查询本机公网出口 IP 归属运营商（多源交叉校验）
  - 自动锁定可自选目标运营商（中国移动 / 中国电信 / 中国联通，默认中国移动）
  - 出口偏离锁定目标时，通过设备本地 UDP 9090 控制接口自动切到目标设备卡并等待重拨复检
    （无需手机 / 微信小程序 / 人在设备旁）
  - 结果写入 state.json 与 watch.log；全程静默，不弹任何系统通知
  - 设备控制协议逆向自上赞 fyapp（UDP 192.168.0.1:9090，ASCII 报文）：
      查询：goform_get_cmd_process?cmd=getDevInfo
      设置：goform_set_cmd_process?goformId=switchSim&mode=l（本地移动卡）
            goform_set_cmd_process?goformId=setDeviceConfig&configOption=setPriorityMnc&priorityMnc=7|9|11
  支持源码运行与 PyInstaller 单文件 exe（冻结后数据目录为 exe 所在目录）。

命令行调试：
  python.exe watch.py                    单次巡检（仅在已开启自动锁定时尝试矫正）
  python.exe watch.py --no-switch        单次检测（只检测，不自动切卡）
  python.exe watch.py --simulate 中国联通 用指定运营商名模拟一次检测（不联网）
  python.exe watch.py --device           查看设备侧状态
  python.exe watch.py --switch [目标]     手动切换并等待复检（mobile/telecom/unicom）
"""
from __future__ import annotations

import ctypes
import http.client
import urllib.parse
import ctypes.wintypes as wt
import json
import msvcrt
import os
import re
import socket
import struct
import sys
import threading
import time
import urllib.request
import winreg
from datetime import datetime, timedelta
from pathlib import Path

def _resolve_base_dir() -> Path:
    """可写数据目录：源码运行在脚本目录；打包成 exe 后在 exe 所在目录（不可写时回退 LOCALAPPDATA）。"""
    if not getattr(sys, "frozen", False):
        return Path(__file__).resolve().parent
    try:
        d = Path(sys.executable).resolve().parent
        probe = d / ".mifi_write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return d
    except Exception:
        d2 = Path(os.environ.get("LOCALAPPDATA") or str(Path.home())) / "MiFiNetWatch"
        try:
            d2.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        return d2


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


BASE_DIR = _resolve_base_dir()
# 只读资源目录（打包后图标等资源解压在 sys._MEIPASS）
RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", str(BASE_DIR)))
LOG_FILE = BASE_DIR / "watch.log"
STATE_FILE = BASE_DIR / "state.json"
SETTINGS_FILE = BASE_DIR / "settings.json"
METRICS_FILE = BASE_DIR / "metrics.json"
ARCHIVE_DIR = BASE_DIR / "logs"

TIMEOUT = 6
MAX_LOG_LINES = 500
SWITCH_WAIT_TOTAL = 70.0   # 发出切回指令后最多等待设备重拨 + 复检的秒数

# 运行数据（日志、指标、状态等）占用的磁盘上限，默认 1GB；可用环境变量 MIFI_STORAGE_LIMIT_MB 调整，0 表示不限制
STORAGE_LIMIT_BYTES = int(max(0.0, float(os.environ.get("MIFI_STORAGE_LIMIT_MB") or 1024)) * 1024 * 1024)
MAX_BATTERY_HISTORY = 2016   # 电量/温度历史采样上限（约 33 小时，每分钟 1 条）

ALLOWED_INTERVALS = (5, 10, 15, 20, 30, 60)   # 巡检频率（分钟）
DEFAULT_INTERVAL = 15
BATTERY_LOW = 20        # 看护：电量偏低阈值（未充电）
TEMP_WARN = 45          # 看护：机身偏热提示
TEMP_HIGH = 48          # 看护：机身温度偏高警戒
AUTOSTART_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_NAME = "MiFiNetWatch"

DEFAULT_SETTINGS = {
    "lock_enabled": False,      # 自动锁定开关（旧版字段名 patrol_enabled 仍兼容读取）
    "lock_target": "mobile",   # 锁定目标：mobile / telecom / unicom
    "manual_target": "",       # 临时手动切换暂停自动锁定："" / "mobile" / "telecom" / "unicom"
    "interval_min": DEFAULT_INTERVAL,
    "game_mode": False,        # 手动开启的游戏模式（用户开关，持久保存）
    "game_detect": True,       # 自动识别运行中的游戏并开关游戏模式
    "game_processes": [],      # 自定义游戏进程名（可填 xxx.exe 或 xxx）
    "game_auto": False,        # 运行状态：当前是否因检测到游戏而自动进入游戏模式
    "game_detected": [],       # 运行状态：当前检测到的游戏名称
}
_settings_lock = threading.Lock()
_metrics_lock = threading.Lock()
_ICMP = None

LOCK_TARGET_KEYS = ("mobile", "telecom", "unicom")
# 设备卡槽：本地移动 5G / 本地电信 5G / 远端联通 5G 云卡
CARD_MNC = {"mobile": 7, "telecom": 9, "unicom": 11}
CARD_NAMES = {"mobile": "本地移动卡", "telecom": "本地电信卡", "unicom": "远端联通云卡"}
CARD_DESC = {
    "mobile": "本地移动 5G 卡（mnc=7）",
    "telecom": "本地电信 5G 卡（mnc=9）",
    "unicom": "远端联通 5G 云卡（mnc=11，需云端可用）",
}


def _norm_manual_target(raw) -> str:
    v = str(raw or "")
    return v if v in ("mobile", "telecom", "unicom") else ""


def _norm_interval(v) -> int:
    try:
        n = int(v)
    except Exception:
        return DEFAULT_INTERVAL
    return n if n in ALLOWED_INTERVALS else DEFAULT_INTERVAL


def _norm_game_processes(raw) -> list:
    if isinstance(raw, str):
        raw = re.split(r"[,，;；\n]+", raw)
    out = []
    if isinstance(raw, list):
        for x in raw:
            v = str(x or "").strip().lower()
            if v and v not in out:
                out.append(v)
    return out[:80]


def _norm_names(raw) -> list:
    if isinstance(raw, str):
        raw = [raw]
    out = []
    if isinstance(raw, list):
        for x in raw:
            v = str(x or "").strip()
            if v and v not in out:
                out.append(v)
    return out[:10]


def load_settings() -> dict:
    """读取持久设置。"""
    data = dict(DEFAULT_SETTINGS)
    data["game_processes"] = []
    data["game_detected"] = []
    try:
        raw = json.loads(SETTINGS_FILE.read_text(encoding="utf-8-sig"))
        if isinstance(raw, dict):
            # 兼容旧版字段 patrol_enabled
            enabled = raw.get("lock_enabled", raw.get("patrol_enabled", DEFAULT_SETTINGS["lock_enabled"]))
            data["lock_enabled"] = enabled is True or enabled == 1
            lt = str(raw.get("lock_target") or "mobile")
            data["lock_target"] = lt if lt in LOCK_TARGET_KEYS else "mobile"
            data["manual_target"] = _norm_manual_target(raw.get("manual_target"))
            data["interval_min"] = _norm_interval(raw.get("interval_min", DEFAULT_INTERVAL))
            data["game_mode"] = bool(raw.get("game_mode", False))
            data["game_detect"] = bool(raw.get("game_detect", True))
            data["game_processes"] = _norm_game_processes(raw.get("game_processes"))
            data["game_auto"] = bool(raw.get("game_auto", False))
            data["game_detected"] = _norm_names(raw.get("game_detected"))
    except Exception:
        pass
    return data


def save_settings(data: dict) -> bool:
    """仅写入传入的字段，避免托盘和面板并发更新时覆盖自动锁定开关。"""
    tmp = SETTINGS_FILE.with_suffix(".json.tmp")
    try:
        with _settings_lock, SETTINGS_FILE.with_suffix(".lock").open("a+b") as guard:
            guard.seek(0)
            msvcrt.locking(guard.fileno(), msvcrt.LK_LOCK, 1)
            merged = load_settings()
            merged.update(data or {})
            merged["interval_min"] = _norm_interval(merged.get("interval_min"))
            merged["manual_target"] = _norm_manual_target(merged.get("manual_target"))
            merged["lock_enabled"] = bool(merged.get("lock_enabled", False))
            lt = str(merged.get("lock_target") or "mobile")
            merged["lock_target"] = lt if lt in LOCK_TARGET_KEYS else "mobile"
            merged["game_mode"] = bool(merged.get("game_mode", False))
            merged["game_detect"] = bool(merged.get("game_detect", True))
            merged["game_processes"] = _norm_game_processes(merged.get("game_processes"))
            merged["game_auto"] = bool(merged.get("game_auto", False))
            merged["game_detected"] = _norm_names(merged.get("game_detected"))
            merged.pop("patrol_enabled", None)
            merged.pop("custom_carrier", None)
            tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
            # 同目录原子替换。Windows 上读者可能短暂占用目标文件。
            for attempt in range(5):
                try:
                    tmp.replace(SETTINGS_FILE)
                    return True
                except PermissionError:
                    if attempt == 4:
                        raise
                    time.sleep(0.05)
    except Exception as exc:
        append_log(f"{datetime.now():%Y-%m-%d %H:%M:%S} [ERROR] settings: {type(exc).__name__}")
        return False


def lock_target_spec(settings: dict = None) -> dict:
    """把锁定设置解析成统一的目标描述（供检测、自动矫正、托盘、面板共用）。

    锁定目标仅支持三大运营商：mobile（中国移动）/ telecom（中国电信）/ unicom（中国联通）。
    返回字段：
      enabled     是否开启自动锁定（定时巡检 + 自动矫正）
      key         锁定目标 mobile / telecom / unicom
      name        显示名称
      cls         判定类别（等于 key）
      mnc         自动矫正时使用的设备卡 mnc（7/9/11）
      card        设备卡类型 mobile/telecom/unicom
      card_cls    该设备卡对应的运营商 cls
      card_note   设备卡说明
    """
    s = settings if isinstance(settings, dict) else load_settings()
    enabled = bool(s.get("lock_enabled", False))
    key = str(s.get("lock_target") or "mobile")
    if key not in LOCK_TARGET_KEYS:
        key = "mobile"
    return {
        "enabled": enabled,
        "key": key,
        "name": CARRIER_NAMES[key],
        "cls": key,
        "mnc": CARD_MNC[key],
        "card": key,
        "card_cls": key,
        "card_note": CARD_DESC[key],
    }


def game_mode_active(settings: dict = None) -> bool:
    """当前是否处于游戏模式（手动开启 或 自动检测到游戏运行）。"""
    s = settings if isinstance(settings, dict) else load_settings()
    return bool(s.get("game_mode") or s.get("game_auto"))


# ---------------------------------------------------------------- 自动识别运行中的游戏

# 常见游戏可执行文件名（小写）→ 展示名；启动器（Steam/Wegame/Battle.net 等）不算游戏
GAME_PROCESS_NAMES = {
    "league of legends.exe": "英雄联盟", "leagueclient.exe": "英雄联盟", "leagueclientux.exe": "英雄联盟",
    "leagueclientuxrender.exe": "英雄联盟", "valorant.exe": "VALORANT", "valorant-win64-shipping.exe": "VALORANT",
    "cs2.exe": "CS2", "csgo.exe": "CS:GO", "dota2.exe": "Dota 2",
    "overwatch.exe": "守望先锋", "r5apex.exe": "Apex 英雄", "r5apex_dx12.exe": "Apex 英雄",
    "pubg.exe": "绝地求生", "tslgame.exe": "绝地求生", "narakabladepoint.exe": "永劫无间", "naraka.exe": "永劫无间",
    "genshinimpact.exe": "原神", "yuanshen.exe": "原神", "starrail.exe": "崩坏：星穹铁道",
    "zenlesszonezero.exe": "绝区零", "bh3.exe": "崩坏3",
    "client-win64-shipping.exe": "鸣潮", "wuthering waves.exe": "鸣潮",
    "b1-win64-shipping.exe": "黑神话：悟空", "black myth wukong.exe": "黑神话：悟空",
    "eldenring.exe": "艾尔登法环", "sekiro.exe": "只狼", "darksoulsiii.exe": "黑暗之魂3", "darksouls3.exe": "黑暗之魂3",
    "gta5.exe": "GTA V", "rdr2.exe": "荒野大镖客2", "rustclient.exe": "Rust",
    "minecraft.windows.exe": "Minecraft", "ffxiv_dx11.exe": "最终幻想14", "ffxiv.exe": "最终幻想14",
    "destiny2.exe": "命运2", "warframe.x64.exe": "Warframe", "crossfire.exe": "穿越火线",
    "dnf.exe": "地下城与勇士", "qqspeed.exe": "QQ飞车",
    "cyberpunk2077.exe": "赛博朋克2077", "witcher3.exe": "巫师3",
    "monsterhunterworld.exe": "怪物猎人：世界", "monsterhunterrise.exe": "怪物猎人：崛起",
    "helldivers2.exe": "绝地潜兵2", "forzahorizon5.exe": "极限竞速：地平线5",
    "deadbydaylight-win64-shipping.exe": "黎明杀机", "rainbowsix.exe": "彩虹六号：围攻",
    "escapefromtarkov.exe": "逃离塔科夫", "wow.exe": "魔兽世界", "wowclassic.exe": "魔兽世界",
    "hearthstone.exe": "炉石传说", "d2r.exe": "暗黑破坏神2重制版", "diablo iv.exe": "暗黑破坏神4",
    "pathofexile.exe": "流放之路", "pathofexile_x64.exe": "流放之路",
    "eurotrucks2.exe": "欧洲卡车模拟2", "americantrucks.exe": "美国卡车模拟",
    "stardew valley.exe": "星露谷物语", "terraria.exe": "泰拉瑞亚", "left4dead2.exe": "求生之路2",
    "robloxplayerbeta.exe": "Roblox", "robloxplayer.exe": "Roblox",
    "battlefield2042.exe": "战地2042", "battlefield1.exe": "战地1", "bfv.exe": "战地5",
    "titanfall2.exe": "泰坦陨落2", "arma3_x64.exe": "武装突袭3", "dayz.exe": "DayZ",
    "squadgame.exe": "Squad", "rocketleague.exe": "火箭联盟", "acecombat7.exe": "皇牌空战7",
    "theforest.exe": "森林", "sonsoftheforest.exe": "森林之子", "baldursgate3.exe": "博德之门3",
    "bg3.exe": "博德之门3", "bg3_dx11.exe": "博德之门3", "palworld.exe": "幻兽帕鲁",
    "toweroffantasy.exe": "幻塔", "snowbreak.exe": "尘白禁区", "oncehuman.exe": "七日世界",
    "hades.exe": "哈迪斯", "hades2.exe": "哈迪斯2", "hollowknight.exe": "空洞骑士", "deadcells.exe": "死亡细胞",
    "maplestory.exe": "冒险岛", "eve.exe": "星战前夜", "elite dangerous.exe": "精英：危险",
    "flight simulator.exe": "微软模拟飞行", "microsoft flight simulator.exe": "微软模拟飞行",
    "aoe2de.exe": "帝国时代2：决定版", "aoe4.exe": "帝国时代4", "age of empires iv.exe": "帝国时代4",
    "civilization vi.exe": "文明6", "civilizationvi.exe": "文明6", "civilizationvi_dx12.exe": "文明6",
    "totalwar warhammer 3.exe": "全面战争：战锤3", "three kingdoms.exe": "全面战争：三国",
    "dyson sphere program.exe": "戴森球计划", "satisfactory.exe": "幸福工厂", "valheim.exe": "英灵神殿",
    "phasmophobia.exe": "恐鬼症", "lethal company.exe": "致命公司", "content warning.exe": "内容警告",
    "it takes two.exe": "双人成行", "ittakestwo.exe": "双人成行", "portal2.exe": "传送门2",
    "brawlhalla.exe": "Brawlhalla", "fallguys_client_game.exe": "糖豆人", "fallguysclient.exe": "糖豆人",
    "the finals.exe": "THE FINALS", "thefinals.exe": "THE FINALS", "marvel rivals.exe": "漫威争锋",
    "marvelrivals.exe": "漫威争锋", "deltarune.exe": "Deltarune", "undertale.exe": "Undertale",
    "farcry6.exe": "孤岛惊魂6", "farcry5.exe": "孤岛惊魂5", "assassinscreedvalhalla.exe": "刺客信条：英灵殿",
    "acvalhalla.exe": "刺客信条：英灵殿", "acorigins.exe": "刺客信条：起源", "acodyssey.exe": "刺客信条：奥德赛",
    "hitman3.exe": "杀手3", "resident evil 4.exe": "生化危机4重制版", "re4.exe": "生化危机4重制版",
    "re2.exe": "生化危机2重制版", "re3.exe": "生化危机3重制版", "re8.exe": "生化危机8",
    "devilmaycry5.exe": "鬼泣5", "dmc5.exe": "鬼泣5", "nierautomata.exe": "尼尔：机械纪元",
    "persona5r.exe": "女神异闻录5皇家版", "p5r.exe": "女神异闻录5皇家版",
    "ghostoftsushima.exe": "对马岛之魂", "godofwar.exe": "战神4", "gowr.exe": "战神：诸神黄昏",
    "horizonzerodawn.exe": "地平线：零之曙光", "forzahorizon4.exe": "极限竞速：地平线4",
    "needforspeed.exe": "极品飞车", "nfsheat.exe": "极品飞车：热度", "nfsunbound.exe": "极品飞车：不羁",
    "beamng.drive.x64.exe": "BeamNG.drive", "assettocorsa.exe": "神力科莎",
    "tabletop simulator.exe": "桌游模拟器", "unturned.exe": "未转变者", "7daystodie.exe": "七日杀",
    "projectzomboid64.exe": "僵尸毁灭工程", "rimworldwin64.exe": "环世界",
    "factorio.exe": "异星工厂", "oxygennotincluded.exe": "缺氧", "dontstarve_steam.exe": "饥荒联机版",
    "slaythespire.exe": "杀戮尖塔", "slaythespire2.exe": "杀戮尖塔2",
}

# 前景全屏时也不当作游戏的程序（浏览器、播放器、通讯、桌面与开发工具等）
NON_GAME_EXES = {
    "explorer.exe", "chrome.exe", "msedge.exe", "firefox.exe", "iexplore.exe", "opera.exe", "brave.exe",
    "vivaldi.exe", "360se.exe", "360chrome.exe", "qqbrowser.exe", "sogouexplorer.exe", "quark.exe",
    "code.exe", "code - insiders.exe", "devenv.exe", "idea64.exe", "pycharm64.exe", "webstorm64.exe",
    "notepad.exe", "notepad++.exe", "windowsterminal.exe", "powershell.exe", "pwsh.exe", "cmd.exe",
    "wechat.exe", "weixin.exe", "qq.exe", "tim.exe", "dingtalk.exe", "feishu.exe", "lark.exe",
    "teams.exe", "ms-teams.exe", "zoom.exe", "discord.exe", "kook.exe", "yy.exe", "telegram.exe",
    "potplayer.exe", "potplayermini.exe", "potplayermini64.exe", "vlc.exe", "mpv.exe", "wmplayer.exe",
    "bilibili.exe", "dandanplay.exe", "iqiyi.exe", "youku.exe", "qqvideo.exe", "hplayer.exe",
    "obs64.exe", "obs32.exe", "obs-browser-page.exe", "streamlabs.exe", "systemsettings.exe",
    "taskmgr.exe", "applicationframehost.exe", "searchhost.exe", "gamebar.exe", "gamebarftserver.exe",
    "shellexperiencehost.exe", "startmenuexperiencehost.exe", "lockapp.exe", "python.exe", "pythonw.exe",
    "java.exe", "javaw.exe", "node.exe", "spotify.exe", "cloudmusic.exe", "qqmusic.exe",
    "steam.exe", "wegame.exe", "battle.net.exe", "epicgameslauncher.exe", "upc.exe", "riotclientux.exe",
    "microsoft.store.exe", "winword.exe", "excel.exe", "powerpnt.exe", "wps.exe", "chrome_proxy.exe",
}


def list_process_names() -> list:
    """枚举当前运行中的进程文件名（均为小写，如 game.exe）。"""
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        TH32CS_SNAPPROCESS = 0x00000002

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wt.DWORD),
                ("cntUsage", wt.DWORD),
                ("th32ProcessID", wt.DWORD),
                ("th32DefaultHeapID", ctypes.c_void_p),
                ("th32ModuleID", wt.DWORD),
                ("cntThreads", wt.DWORD),
                ("th32ParentProcessID", wt.DWORD),
                ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", wt.DWORD),
                ("szExeFile", wt.WCHAR * 260),
            ]

        kernel32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
        kernel32.CreateToolhelp32Snapshot.restype = wt.HANDLE
        kernel32.Process32FirstW.argtypes = [wt.HANDLE, ctypes.c_void_p]
        kernel32.Process32FirstW.restype = wt.BOOL
        kernel32.Process32NextW.argtypes = [wt.HANDLE, ctypes.c_void_p]
        kernel32.Process32NextW.restype = wt.BOOL
        kernel32.CloseHandle.argtypes = [wt.HANDLE]
        snap = kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if not snap or snap == wt.HANDLE(-1).value:
            return []
        names = []
        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            ok = kernel32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                if entry.szExeFile:
                    names.append(entry.szExeFile.lower())
                ok = kernel32.Process32NextW(snap, ctypes.byref(entry))
        finally:
            kernel32.CloseHandle(snap)
        return names
    except Exception:
        return []


def _foreground_info():
    """返回前台窗口所属进程名，以及该窗口是否以无边框全屏方式覆盖整个显示器。"""
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        class MONITORINFO(ctypes.Structure):
            _fields_ = [("cbSize", wt.DWORD), ("rcMonitor", wt.RECT), ("rcWork", wt.RECT), ("dwFlags", wt.DWORD)]

        user32.GetForegroundWindow.restype = wt.HWND
        h = user32.GetForegroundWindow()
        if not h:
            return "", False
        pid = wt.DWORD()
        user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
        user32.GetWindowThreadProcessId(h, ctypes.byref(pid))
        exe = ""
        if pid.value:
            kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
            kernel32.OpenProcess.restype = wt.HANDLE
            kernel32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
            kernel32.QueryFullProcessImageNameW.restype = wt.BOOL
            kernel32.CloseHandle.argtypes = [wt.HANDLE]
            hp = kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
            if hp:
                try:
                    buf = ctypes.create_unicode_buffer(520)
                    n = wt.DWORD(520)
                    if kernel32.QueryFullProcessImageNameW(hp, 0, buf, ctypes.byref(n)):
                        exe = os.path.basename(buf.value).lower()
                finally:
                    kernel32.CloseHandle(hp)
        # 客户端区域是否恰好覆盖所在显示器
        full = False
        rect = wt.RECT()
        user32.GetClientRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
        if user32.GetClientRect(h, ctypes.byref(rect)):
            pt = wt.POINT(0, 0)
            user32.ClientToScreen.argtypes = [wt.HWND, ctypes.POINTER(wt.POINT)]
            if user32.ClientToScreen(h, ctypes.byref(pt)):
                user32.MonitorFromWindow.argtypes = [wt.HWND, wt.DWORD]
                user32.MonitorFromWindow.restype = wt.HANDLE
                mon = user32.MonitorFromWindow(h, 2)  # MONITOR_DEFAULTTONEAREST
                if mon:
                    user32.GetMonitorInfoW.argtypes = [wt.HANDLE, ctypes.POINTER(MONITORINFO)]
                    mi = MONITORINFO()
                    mi.cbSize = ctypes.sizeof(MONITORINFO)
                    if user32.GetMonitorInfoW(mon, ctypes.byref(mi)):
                        m = mi.rcMonitor
                        tol = 4
                        full = (
                            abs(pt.x - m.left) <= tol
                            and abs(pt.y - m.top) <= tol
                            and abs((pt.x + rect.right) - m.right) <= tol
                            and abs((pt.y + rect.bottom) - m.bottom) <= tol
                        )
        return exe, full
    except Exception:
        return "", False


def detect_running_games() -> list:
    """检测当前运行中的游戏，返回展示名列表（如 ["英雄联盟"]）。"""
    settings = load_settings()
    custom = _norm_game_processes(settings.get("game_processes"))
    custom_set = set()
    for c in custom:
        custom_set.add(c)
        if not c.endswith(".exe"):
            custom_set.add(c + ".exe")
    found = []
    seen = set()

    def add(label):
        if label and label not in seen:
            seen.add(label)
            found.append(label)

    for exe in list_process_names():
        stem = exe[:-4] if exe.endswith(".exe") else exe
        label = GAME_PROCESS_NAMES.get(exe) or GAME_PROCESS_NAMES.get(stem)
        if label is None and (exe in custom_set or stem in custom_set):
            label = stem
        if label:
            add(label)
    try:
        exe, full = _foreground_info()
        if exe and full and exe not in NON_GAME_EXES:
            stem = exe[:-4] if exe.endswith(".exe") else exe
            if stem not in NON_GAME_EXES:
                label = GAME_PROCESS_NAMES.get(exe) or GAME_PROCESS_NAMES.get(stem) or stem
                add(label)
    except Exception:
        pass
    return found[:8]


def add_event(kind: str, title: str, detail: str = "") -> None:
    """向事件时间线追加一条事件（供托盘线程等调用）。"""
    try:
        with _metrics_lock:
            m = load_metrics()
            _event(m, kind, title, detail)
            save_metrics(m)
    except Exception:
        pass


def next_aligned_ts(now_ts: float = None, interval_min: int = None, offset: float = 2.0) -> float:
    """下一次对齐到整点的巡检时间戳：如 15 分钟 → :00:02/:15:02/...；60 分钟 → 每小时 :00:02。"""
    now_ts = time.time() if now_ts is None else now_ts
    if interval_min is None:
        interval_min = load_settings().get("interval_min", DEFAULT_INTERVAL)
    period = max(60, _norm_interval(interval_min) * 60)
    now = datetime.fromtimestamp(now_ts)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    sec = (now - day_start).total_seconds()
    k = int((sec - offset) // period) + 1
    return (day_start + timedelta(seconds=k * period + offset)).timestamp()


def _pythonw_path() -> str:
    exe = sys.executable or "pythonw.exe"
    cand = os.path.join(os.path.dirname(exe), "pythonw.exe")
    return cand if os.path.exists(cand) else exe


def tray_command() -> list:
    """启动托盘实例的命令（源码运行用 pythonw + tray.py；exe 运行直接用自身）。"""
    if is_frozen():
        return [sys.executable]
    return [_pythonw_path(), str(BASE_DIR / "tray.py")]


PANEL_SHOW = "Local\\MiFiNetWatchPanelShow"
PANEL_TITLE = "MiFiPilot 随航"


def wake_panel():
    """由托盘或第二个面板进程通知已有 Tk 主线程恢复窗口。"""
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenEventW.argtypes = [wt.DWORD, wt.BOOL, wt.LPCWSTR]
    k.OpenEventW.restype = wt.HANDLE
    k.SetEvent.argtypes = [wt.HANDLE]
    k.CloseHandle.argtypes = [wt.HANDLE]
    event = k.OpenEventW(0x0002, False, PANEL_SHOW)
    if not event:
        return False
    try:
        user = ctypes.WinDLL("user32", use_last_error=True)
        user.FindWindowW.argtypes = [wt.LPCWSTR, wt.LPCWSTR]
        user.FindWindowW.restype = wt.HWND
        user.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
        user.AllowSetForegroundWindow.argtypes = [wt.DWORD]
        window = user.FindWindowW("TkTopLevel", PANEL_TITLE)
        if window:
            pid = wt.DWORD()
            if user.GetWindowThreadProcessId(window, ctypes.byref(pid)) and pid.value:
                user.AllowSetForegroundWindow(pid)
        return bool(k.SetEvent(event))
    finally:
        k.CloseHandle(event)


def panel_command(managed: bool = True) -> list:
    """启动状态面板实例的命令（exe 运行时通过 --panel 复用同一个 exe）。"""
    if is_frozen():
        cmd = [sys.executable, "--panel"]
    else:
        cmd = [_pythonw_path(), str(BASE_DIR / "watch_ui.py")]
    if managed:
        cmd.append("--managed")
    return cmd


def launch_detached(cmd: list):
    """后台分离启动子进程（不弹黑框、不继承句柄）。"""
    import subprocess

    flags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    return subprocess.Popen(
        cmd,
        cwd=str(BASE_DIR),
        creationflags=flags,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )


def migrate_legacy_autostart():
    """仅迁移同目录的旧版 EXE 自启项。保留未开启、其他路径及自定义命令。"""
    exe = Path(sys.executable)
    if not is_frozen() or exe.name.lower() != "mifipilot.exe":
        return
    legacy = str(exe.with_name("MiFiNetWatch.exe")).casefold()
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY, 0,
                            winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE) as k:
            value, kind = winreg.QueryValueEx(k, AUTOSTART_NAME)
            if kind == winreg.REG_SZ and value.strip().casefold() in (legacy, f'"{legacy}"'):
                winreg.SetValueEx(k, AUTOSTART_NAME, 0, winreg.REG_SZ, f'"{exe}"')
    except OSError:
        pass


def get_autostart() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY) as k:
            val, _ = winreg.QueryValueEx(k, AUTOSTART_NAME)
            return bool(val)
    except Exception:
        return False


def set_autostart(enabled: bool) -> bool:
    """开启/关闭当前用户开机自启（HKCU Run 项）；返回最终状态。"""
    try:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY, 0, winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE) as k:
            if enabled:
                if is_frozen():
                    value = f'"{sys.executable}"'
                else:
                    value = f'"{_pythonw_path()}" "{BASE_DIR / "tray.py"}"'
                winreg.SetValueEx(k, AUTOSTART_NAME, 0, winreg.REG_SZ, value)
            else:
                try:
                    winreg.DeleteValue(k, AUTOSTART_NAME)
                except FileNotFoundError:
                    pass
    except Exception:
        pass
    return get_autostart()


CARRIER_NAMES = {
    "mobile": "中国移动",
    "unicom": "中国联通",
    "telecom": "中国电信",
    "other": "中国广电",
    "vpn": "VPN/代理出口",
}

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

RULES = (
    ("mobile", ("中国移动", "移动通信", "中移", "china mobile", "chinamobile", "cmcc", "移动")),
    ("unicom", ("中国联通", "联通", "unicom", "china169")),
    ("telecom", ("中国电信", "电信", "telecom", "chinanet", "ctcc")),
    # 广电：中文名、英文旧称 China Cable Television Network（ip-api 的 org 字段常用）、新英文名 China Broadnet、
    # APNIC 网段名 CHINABTN（广电自有 IPv4 段）以及有线电视/广电宽带常见写法
    ("other", ("中国广电", "中国广播电视网络", "广电", "cbn", "broadnet", "broadcast network",
               "china cable", "cable television", "catv", "chinabtn")),
)
_RULES_MAP = dict(RULES)

# ---------------------------------------------------------------- 设备控制常量

# 设备地址：默认 192.168.0.1，可用环境变量 MIFI_DEVICE_HOST 覆盖（如 192.168.1.1）
DEVICE_HOST = (os.environ.get("MIFI_DEVICE_HOST") or "").strip() or "192.168.0.1"
DEVICE_PORT = 9090
DEVICE_ADMIN = "admin"   # 来自设备 commoncfg: cfg_common_applets_admin / pwd
DEVICE_PWD = "admin"

# usemnc / cfg_common_snet_use（SIM_PRIMNC_* 枚举）
SNET_NAMES = {
    1: "自动",
    2: "本地移动 4G",
    3: "本地联通 4G",
    4: "本地电信 4G",
    5: "远端移动 4G",
    6: "远端联通 4G",
    7: "本地移动 5G",
    8: "本地联通 5G",
    9: "本地电信 5G",
    10: "远端移动 5G",
    11: "远端联通 5G",
    12: "远端电信 5G",
}
LOCAL_MOBILE_SNET = 7                 # switchSim mode=l 的目标：本地移动卡（5G）
MOBILE_SNET = {2, 5, 7, 10}           # 这些取值表示设备当前走的是移动卡

# 手动切换目标：用户名 -> (设备 mnc 枚举值, 期望运营商类别, 显示名, 说明)
MANUAL_SWITCH_TARGETS = {
    "mobile": (7, "mobile", "中国移动", "本地移动 5G 卡"),
    "telecom": (9, "telecom", "中国电信", "本地电信 5G 卡（SIM 槽 1）"),
    "unicom": (11, "unicom", "中国联通", "远端联通 5G 虚卡（需云端可用）"),
}

# gispid（MCC+MNC）-> 运营商类别
MNC_CARRIER = {
    46000: "mobile", 46002: "mobile", 46004: "mobile", 46007: "mobile",
    46008: "mobile", 46013: "mobile",
    46001: "unicom", 46006: "unicom", 46009: "unicom", 46010: "unicom",
    46003: "telecom", 46005: "telecom", 46011: "telecom", 46012: "telecom",
    46015: "other",
}

_CYCLE_LOCK = threading.Lock()


# ---------------------------------------------------------------- 网络查询

def _query_interface(resp):
    """按实际连接的远端地址查询 Windows 路由。无可用套接字时保留旧判定。"""
    try:
        sock = resp.fp.raw._sock
        host = sock.getpeername()[0]
        family = sock.family
        if family == socket.AF_INET:
            address = struct.pack("=HH4s8x", family, 0, socket.inet_pton(family, host))
        elif family == socket.AF_INET6:
            address = struct.pack("=HHI16sI", family, 0, 0, socket.inet_pton(family, host), 0)
        else:
            return None
        fn = ctypes.WinDLL("iphlpapi").GetBestInterfaceEx
        fn.argtypes = [ctypes.c_void_p, ctypes.POINTER(wt.ULONG)]
        fn.restype = wt.ULONG
        index = wt.ULONG()
        if fn(ctypes.create_string_buffer(address), ctypes.byref(index)) == 0 and index.value:
            return (family, index.value)
    except (AttributeError, OSError, ValueError, TypeError, IndexError, ctypes.ArgumentError):
        pass
    return None


def http_get(url: str, timeout: float = TIMEOUT, *, route=None) -> bytes:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": UA, "Accept": "*/*", "Cache-Control": "no-cache"},
    )
    # 不走系统代理，直接反映本机出口网络
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        if route is not None:
            route["interface"] = _query_interface(resp)
        return resp.read()


def _parse_ipip(raw: bytes):
    # 示例响应使用文档专用地址：当前 IP：203.0.113.10  来自于：中国 示例省 联通
    text = raw.decode("utf-8", errors="replace")
    m = re.search(r"当前\s*IP[：:]\s*([0-9a-fA-F:.]+)\s*来自于[：:]\s*(.+)", text)
    if not m:
        return None
    return {"source": "ipip.net", "ip": m.group(1), "desc": m.group(2).strip()}


def _parse_pconline(raw: bytes):
    # {"ip":"203.0.113.10","pro":"示例省","city":"示例市","addr":"示例省示例市 联通"}  (GBK)
    d = json.loads(raw.decode("gbk", errors="replace"))
    ip = str(d.get("ip") or "").strip()
    desc = str(d.get("addr") or "").strip()
    if not desc:
        desc = " ".join(str(x) for x in (d.get("pro"), d.get("city")) if x)
    if not ip and not desc:
        return None
    return {"source": "pconline", "ip": ip, "desc": desc}


def _parse_ipapi(raw: bytes):
    d = json.loads(raw.decode("utf-8", errors="replace"))
    if d.get("status") != "success":
        return None
    desc = " ".join(
        str(x)
        for x in (
            d.get("country"),
            d.get("regionName"),
            d.get("city"),
            d.get("isp"),
            d.get("org"),
        )
        if x
    )
    return {
        "source": "ip-api.com",
        "ip": str(d.get("query") or ""),
        "desc": desc,
        # 以下字段用于识别 VPN / 代理 / 机房出口，避免把 VPN 出口误判成运营商
        "country": str(d.get("country") or ""),
        "countryCode": str(d.get("countryCode") or ""),
        "isp": str(d.get("isp") or ""),
        "org": str(d.get("org") or ""),
        "as": str(d.get("as") or ""),
        "proxy": bool(d.get("proxy")),
        "hosting": bool(d.get("hosting")),
        "mobile": bool(d.get("mobile")),
    }


SOURCES = (
    (
        "ip-api.com",
        "http://ip-api.com/json/?lang=zh-CN&fields=status,country,countryCode,regionName,city,isp,org,as,query,proxy,hosting,mobile",
        _parse_ipapi,
    ),
    (
        "pconline",
        "https://whois.pconline.com.cn/ipJson.jsp?ip=&json=true",
        _parse_pconline,
    ),
    ("ipip.net", "https://myip.ipip.net/", _parse_ipip),
)


def classify(desc: str):
    """返回 (运营商类别, 是否命中已知运营商关键字)。

    先判断联通 / 电信，再判断其它已知运营商（广电等归入 other），最后判断移动（含裸词“移动”），
    避免把“中国联通……移动业务”之类误判成移动；纯地名（无任何运营商关键字）返回 known=False，
    不参与多数票（例如查询结果只有省市名称）。
    """
    t = (desc or "").lower()
    for key in ("unicom", "telecom", "other"):
        for kw in _RULES_MAP[key]:
            if kw in t:
                return key, True
    for kw in _RULES_MAP["mobile"]:
        if kw in t:
            return "mobile", True
    return "other", False


def _proxy_endpoint(server):
    """Windows 手动代理。只向支持 HTTPS 隧道的 HTTP 代理发请求。"""
    entries = [x.strip() for x in server.split(";") if x.strip()]
    if len(entries) == 1 and "=" not in entries[0]:
        address = entries[0]
    else:
        mapping = {}
        for item in entries:
            key, sep, val = item.partition("=")
            if sep:
                mapping[key.strip().lower()] = val.strip()
        address = mapping.get("https", "")
    parsed = urllib.parse.urlsplit(address if "://" in address else "http://" + address)
    if (parsed.scheme != "http" or not parsed.hostname or parsed.username is not None or
            parsed.path not in ("", "/") or parsed.query or parsed.fragment or parsed.port == 0):
        raise ValueError("unsupported proxy")
    return parsed.hostname, parsed.port or 80


def _proxy_ip(endpoint, site, timeout):
    """仅经 CONNECT 查询，代理失败时禁止悄悄改用直连。"""
    from ip_risk import public_ip
    conn = http.client.HTTPSConnection(*endpoint, timeout=timeout)
    try:
        conn.set_tunnel(site, 443)
        conn.request("GET", "/", headers={"Host": site, "User-Agent": UA, "Cache-Control": "no-cache"})
        resp = conn.getresponse()
        if resp.status != 200:
            return ""
        body = resp.read(2049)
        if len(body) > 2048:
            return ""
        if site == "myip.ipip.net":
            return public_ip((_parse_ipip(body) or {}).get("ip"))
        return public_ip(body.decode("ascii").strip())
    finally:
        conn.close()


def _proxy_sample(server, timeout):
    sample = {"source": "Windows", "cls": "unknown", "known": False, "ip": "",
              "system_proxy": "unverified", "desc": "系统代理未验证，请检查代理连接"}
    try:
        endpoint = _proxy_endpoint(server)
    except (TypeError, ValueError):
        sample["desc"] = "当前代理配置不支持 HTTPS 隧道检测"
        return sample
    attempted = False
    for site in ("api.ipify.org", "myip.ipip.net"):
        try:
            if urllib.request.proxy_bypass_registry(site):
                continue
            attempted = True
            ip = _proxy_ip(endpoint, site, timeout)
            if ip:
                sample.update(ip=ip, system_proxy="verified", cls="vpn", source=site,
                              desc="系统代理已验证 · " + site)
                return sample
        except (OSError, ValueError, http.client.HTTPException, re.error):
            # 代理异常可能包含地址或认证信息，不保留原始异常。
            continue
    if not attempted:
        sample["desc"] = "系统代理规则排除了出口检测站点"
    return sample


def collect(timeout: float = TIMEOUT):
    """启用手动系统代理时验证其出口，否则使用原有多源检测。"""
    server, _ = _proxy_config()
    if server:
        return [_proxy_sample(server, timeout)]
    results = []

    def add(name, url, parser):
        try:
            route = {}
            r = parser(http_get(url, timeout, route=route))
        except Exception:
            return False
        if not r or not r.get("desc"):
            return False
        r["interface"] = route.get("interface")
        r["cls"], r["known"] = classify(r["desc"])
        results.append(r)
        return True

    add(*SOURCES[0])
    add(*SOURCES[1])
    # 两个已返回源里“可识别的运营商”不唯一（含冲突或不足）时才请求第三个
    if len({r["cls"] for r in results if r.get("known")}) != 1:
        add(*SOURCES[2])
    return results


def decide(results):
    """多数票决定最终运营商；平票时以先返回的数据源为准。

    只统计识别出运营商关键字的结果（known=True），纯地名结果不参与投票，
    但仍会保留在 sources 里供排查。
    """
    if not results:
        return None
    # 只统计识别出运营商关键字的结果；若全部是纯地名 / 无法识别，返回 None（判为未知），
    # 不能当成“其他运营商（非移动）”，否则 pconline 偶尔只回地名时会误报非移动。
    pool = [r for r in results if r.get("known")]
    if not pool:
        return None
    counts = {}
    first_seen = {}
    for idx, r in enumerate(pool):
        c = r["cls"]
        counts[c] = counts.get(c, 0) + 1
        first_seen.setdefault(c, idx)
    best = max(counts, key=lambda c: (counts[c], -first_seen[c]))
    # 展示用中文描述优先取国内数据源
    same = [r for r in pool if r["cls"] == best]
    primary = (
        next((r for r in same if r["source"] == "pconline"), None)
        or next((r for r in same if r["source"] == "ipip.net"), None)
        or same[0]
    )
    return {
        "is_mobile": best == "mobile",
        "carrier": CARRIER_NAMES.get(best, CARRIER_NAMES["other"]),
        "cls": best,
        "ip": primary.get("ip", ""),
        "desc": primary["desc"],
        "sources": "; ".join(
            f'{r["source"]}:{r["desc"]}' + ("" if r.get("known") else "（无运营商信息）")
            for r in results
        ),
    }


def _dev_on_target(dev, spec: dict) -> bool:
    """设备当前是否稳定驻留在锁定目标对应的设备卡上（严格：usemnc 与运营商类别都匹配）。"""
    if not dev or not spec:
        return False
    mnc = spec.get("mnc")
    if not mnc:
        return False
    want_cls = spec.get("card_cls") or spec.get("cls")
    return bool(dev.get("usemnc") == mnc and dev.get("carrier_cls") == want_cls)


def device_on_target(dev, spec: dict) -> bool:
    """设备侧是否已在锁定目标的网络上（给 60 秒探针判断是否需要触发巡检用，容忍 usemnc 枚举差异）。"""
    if not dev or not spec or not spec.get("mnc"):
        return False
    want_cls = spec.get("card_cls") or spec.get("cls")
    if dev.get("carrier_cls") and dev.get("carrier_cls") == want_cls:
        return True
    return dev.get("usemnc") == spec.get("mnc")


def verdict_matches_target(verdict, spec: dict = None, dev=None) -> bool:
    """判断某次出口检测结果是否满足锁定目标。"""
    if not verdict or verdict.get("is_vpn"):
        return False
    spec = spec or lock_target_spec()
    return verdict.get("cls") == spec.get("cls")


# ---------------------------------------------------------------- VPN / 代理出口识别

# 常见 VPN / 代理 / 组网工具的活动虚拟网卡名称（小写匹配）
VPN_NAME_HINTS = (
    "wintun", "tap-windows", "tap adapter", "wireguard", "openvpn",
    "clash", "mihomo", "sing-box", "singbox", "v2ray", "xray",
    "shadowsocks", "tailscale", "zerotier", "anyconnect", "globalprotect",
    "fortinet", "sangfor", "easyconnect", "vpn",
    "ikev2", "sstp", "l2tp", "pptp", "hiddify", "nekoray",
)
_VPN_EXCLUDE = ("vethernet", "hyper-v", "vmware", "virtualbox", "loopback", "bluetooth")
_TUN_RE = re.compile(r"(?:^|[^a-z0-9])tun[0-9]*(?:[^a-z0-9]|$)")
# IFNUM: 131=隧道，53=专有虚拟网卡（多数 TUN / WireGuard / Clash TUN 属于这两类）
_VPN_IFTYPES = (131, 53)


def _looks_like_vpn(name: str, desc: str, if_type: int) -> bool:
    text = (name + " " + desc).lower()
    if any(x in text for x in _VPN_EXCLUDE):
        return False
    if any(x in text for x in VPN_NAME_HINTS):
        return True
    if _TUN_RE.search(text):
        return True
    return if_type in _VPN_IFTYPES


def _vpn_interfaces():
    """返回活动隧道网卡的 IPv4 和 IPv6 索引，仅在内存中用于路由匹配。"""
    if ctypes.sizeof(ctypes.c_void_p) != 8:
        return []
    try:
        iphlpapi = ctypes.WinDLL("iphlpapi")
        fn = iphlpapi.GetAdaptersAddresses
        fn.argtypes = [
            ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p,
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong),
        ]
        fn.restype = ctypes.c_ulong
        size = ctypes.c_ulong(32768)
        buf = None
        ret = 111  # ERROR_BUFFER_OVERFLOW
        for _ in range(3):
            buf = ctypes.create_string_buffer(max(4096, size.value))
            size = ctypes.c_ulong(len(buf))
            ret = fn(0, 0x1 | 0x2 | 0x4 | 0x8, None,
                     ctypes.cast(buf, ctypes.c_void_p), ctypes.byref(size))
            if ret != 111:
                break
        if ret != 0 or buf is None:
            return []
        out = []
        addr = ctypes.addressof(buf)
        for _ in range(256):
            if not addr:
                break
            nxt = ctypes.c_void_p.from_address(addr + 8).value
            desc_ptr = ctypes.c_void_p.from_address(addr + 64).value
            name_ptr = ctypes.c_void_p.from_address(addr + 72).value
            if_type = ctypes.c_uint32.from_address(addr + 100).value
            oper = ctypes.c_uint32.from_address(addr + 104).value
            desc = ctypes.wstring_at(desc_ptr) if desc_ptr else ""
            name = ctypes.wstring_at(name_ptr) if name_ptr else ""
            if oper == 1 and _looks_like_vpn(name, desc, if_type):
                if4 = ctypes.c_uint32.from_address(addr + 4).value
                if6 = ctypes.c_uint32.from_address(addr + 108).value
                if if4:
                    out.append((socket.AF_INET, if4))
                if if6:
                    out.append((socket.AF_INET6, if6))
            addr = nxt
        return out
    except Exception:
        return []


def _proxy_config():
    """代理配置仅在内存中使用，不读取 PAC 内容。"""
    key = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as reg:
            def value(name):
                try:
                    return winreg.QueryValueEx(reg, name)[0]
                except OSError:
                    return None
            server = str(value("ProxyServer") or "").strip() if value("ProxyEnable") == 1 else ""
            return server, bool(str(value("AutoConfigURL") or "").strip())
    except OSError:
        return "", False


def _proxy_mode():
    server, pac = _proxy_config()
    return "系统代理已启用" if server else ("已配置 PAC" if pac else "")


def local_network_status():
    """面板独立刷新，仅读取本机状态，不触发公网查询或切卡。"""
    return " · ".join(filter(None, ("VPN 网卡在线" if _vpn_interfaces() else "", _proxy_mode())))


def detect_vpn(results=None):
    """判断当前出口是否经过 VPN / 代理。

    两路信号：
      1) 本机有活动的 VPN/代理虚拟网卡（Clash / Mihomo / WireGuard / OpenVPN / TAP 等）
      2) 公网出口 IP 被标记为代理/数据中心，或归属地不在中国大陆
    运营商结果不能覆盖已命中的隧道路由。未命中时仍保留游戏加速器过滤。
    """
    for sample in results or ():
        if sample.get("system_proxy"):
            return {"system_proxy": sample["system_proxy"], "reasons": [sample["desc"]],
                    "ip": sample["ip"], "desc": sample["desc"]}
    interfaces = set(_vpn_interfaces())
    routed = [r for r in results or [] if r.get("interface") in interfaces]
    reasons = []
    exit_ip = ""
    exit_desc = ""
    if routed:
        reasons.append("出口查询命中 VPN 网卡路由")
        if any(r.get("interface") and r["interface"] not in interfaces for r in results):
            reasons.append("查询走了不同网卡，可能存在分流")
        exit_ip = routed[0].get("ip") or ""
        exit_desc = routed[0].get("desc") or ""
    elif interfaces:
        reasons.append("检测到活动虚拟网卡")
    for r in results or []:
        if r.get("source") != "ip-api.com":
            continue
        cc = str(r.get("countryCode") or "").upper()
        is_foreign = bool(cc and cc != "CN")
        if r.get("proxy"):
            reasons.append("出口 IP 被标记为代理/VPN")
        if r.get("hosting"):
            reasons.append("出口 IP 属于数据中心/托管机房")
        if is_foreign:
            reasons.append("出口位于中国境外（" + (r.get("country") or cc) + "）")
        if not routed and (r.get("proxy") or r.get("hosting") or is_foreign):
            exit_ip = r.get("ip") or exit_ip
            exit_desc = r.get("desc") or exit_desc
    if not reasons:
        return None

    # 只有网卡在线、查询没有命中隧道路由时，仍允许国内运营商结果覆盖弱信号。
    if interfaces and not routed and not exit_ip:
        known_cn = any(
            r.get("known") and r.get("cls") in ("mobile", "unicom", "telecom", "other")
            for r in (results or [])
        )
        if known_cn:
            return None

    # 去重并保持顺序
    seen = []
    for x in reasons:
        if x not in seen:
            seen.append(x)
    if not exit_ip:
        pick = next((r for r in (results or []) if r.get("ip")), None)
        if pick:
            exit_ip = pick.get("ip") or ""
            exit_desc = exit_desc or pick.get("desc") or ""
    return {"reasons": seen, "ip": exit_ip, "desc": exit_desc}


def current_verdict():
    """查询当前出口：VPN/代理生效时返回 VPN verdict，否则返回运营商 verdict（可能为 None）。"""
    rs = collect()
    vpn = detect_vpn(rs)
    if vpn:
        return vpn_verdict(vpn, rs)
    return decide(rs)


def vpn_verdict(vpn: dict, results=None, fallback: dict = None):
    """构造 VPN 状态下的展示 verdict（不参与运营商判定，不会触发自动切换）。"""
    results = results or []
    pick = next((r for r in results if r.get("ip")), None) or (results[0] if results else None)
    fallback = fallback or {}
    ip = vpn.get("ip") or (pick.get("ip") if pick else "") or fallback.get("ip") or ""
    desc = vpn.get("desc") or (pick.get("desc") if pick else "") or fallback.get("desc") or ""
    return {
        "is_mobile": False,
        "is_vpn": True,
        "carrier": ("系统代理未验证" if vpn.get("system_proxy") == "unverified" else CARRIER_NAMES["vpn"]),
        "cls": "vpn",
        "ip": ip,
        "desc": desc,
        "sources": "; ".join(f'{r["source"]}:{r["desc"]}' for r in results) or "VPN 检测",
        "vpn": vpn,
    }


# ---------------------------------------------------------------- 设备本地控制

def _to_int(v):
    try:
        return int(v)
    except Exception:
        return None


def _udp_call(payload: str, timeout: float = 4.0):
    """向设备 fyapp（UDP 9090）发一条 ASCII 请求并解析 JSON 响应；失败返回 None。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    try:
        s.sendto(payload.encode("utf-8"), (DEVICE_HOST, DEVICE_PORT))
        raw = s.recvfrom(16384)[0]
        return json.loads(raw.decode("utf-8", errors="replace"))
    except Exception:
        return None
    finally:
        try:
            s.close()
        except Exception:
            pass


def device_get(cmd: str, timeout: float = 4.0, attempts: int = 2):
    """设备查询接口（getDevInfo / getSimInfo / ...）。"""
    for _ in range(max(1, attempts)):
        d = _udp_call("goform_get_cmd_process?cmd=" + cmd, timeout)
        if isinstance(d, dict) and _to_int(d.get("code")) == 200:
            return d
    return None


def device_info(timeout: float = 4.0, attempts: int = 2):
    """查询设备当前状态并整理成精简 dict；设备不可达返回 None。"""
    d = device_get("getDevInfo", timeout=timeout, attempts=attempts)
    if not d:
        return None
    data = d.get("data") or {}
    usemnc = _to_int(data.get("usemnc"))
    primnc = _to_int(data.get("primnc"))
    gispid = _to_int(data.get("gispid"))
    gstatus = data.get("gstatus")
    gsigtype = str(data.get("gsigtype") or "")
    gsigdbm = data.get("gsigdbm")
    band = str(data.get("band") or "")
    iccid = str(data.get("giccid") or data.get("iccid1") or "")
    carrier_cls = MNC_CARRIER.get(gispid, "") if gispid is not None else ""
    is_local_mobile = usemnc == LOCAL_MOBILE_SNET
    if usemnc is not None:
        is_mobile = usemnc in MOBILE_SNET
    else:
        is_mobile = carrier_cls == "mobile"
    sig_parts = [p for p in (gsigtype, (f"{gsigdbm} dBm" if gsigdbm not in (None, "") else ""), band) if p]
    clients = []
    try:
        raw_clients = data.get("clients") or []
        if isinstance(raw_clients, list):
            for item in raw_clients[:24]:
                if isinstance(item, dict):
                    clients.append(
                        {
                            "ip": str(item.get("IP") or item.get("ip") or ""),
                            "mac": str(item.get("MAC") or item.get("mac") or ""),
                            "name": str(item.get("NAME") or item.get("name") or ""),
                        }
                    )
    except Exception:
        clients = []
    wificonnt = _to_int(data.get("wificonnt"))
    return {
        "usemnc": usemnc,
        "snet": SNET_NAMES.get(usemnc, f"未知({usemnc})" if usemnc is not None else "未知"),
        "primnc": primnc,
        "is_local_mobile": is_local_mobile,
        "is_mobile": is_mobile,
        "gispid": gispid,
        "carrier_cls": carrier_cls,
        "carrier": CARRIER_NAMES.get(carrier_cls, CARRIER_NAMES["other"]) if carrier_cls else "未知",
        "gstatus": gstatus,
        "sig": " · ".join(sig_parts),
        "sig_dbm": _to_int(gsigdbm),
        "sig_pct": _to_int(data.get("gsigint")),
        "sig_type": gsigtype,
        "band": band,
        "iccid": iccid,
        "ssid": str(data.get("wifissid") or ""),
        "clients": clients,
        "client_count": wificonnt if wificonnt is not None else len(clients),
        "battery": _to_int(data.get("battery")),
        "charging": _to_int(data.get("charging")),
        "temp": _to_int(data.get("temp")),
        "voltage": _to_int(data.get("voltage")),
        "uptime": _to_int(data.get("uptime")),
        "rate_up": _to_int(data.get("rateup")),
        "rate_down": _to_int(data.get("ratedown")),
        "data_up": _to_int(data.get("dataup")),        # 累计上行字节
        "data_down": _to_int(data.get("datadown")),    # 累计下行字节
        "gdata_up": _to_int(data.get("gdataup")),
        "gdata_down": _to_int(data.get("gdatadown")),
        "supportmnc": str(data.get("supportmnc") or ""),
    }


_avail_cache = {"t": 0.0, "v": None}


def device_available(timeout: float = 0.8, attempts: int = 1, cache: float = 2.0) -> bool:
    """当前电脑是否连在随身 WiFi 设备网络上（设备 UDP 9090 fyapp 接口可响应）。

    返回 False 说明电脑正在使用普通网络（家用/办公 WiFi、有线宽带、手机热点等），
    而不是随身 WiFi；此时仅公网出口检测可用，切卡与设备遥测不可用。
    """
    now = time.time()
    if cache and _avail_cache["v"] is not None and now - _avail_cache["t"] < cache:
        return bool(_avail_cache["v"])
    try:
        d = device_get("getDevInfo", timeout=timeout, attempts=attempts)
        ok = isinstance(d, dict)
    except Exception:
        ok = False
    _avail_cache["t"] = now
    _avail_cache["v"] = ok
    return ok


def switch_to_mobile(timeout: float = 6.0, attempts: int = 2):
    """让设备切回本地移动卡（LOC ISIM，usemnc=7）。返回 (是否成功, 原因/说明)。"""
    payload = (
        f"goform_set_cmd_process?admin={DEVICE_ADMIN}&pwd={DEVICE_PWD}"
        "&goformId=switchSim&mode=l"
    )
    last_reason = "设备无响应"
    for _ in range(max(1, attempts)):
        d = _udp_call(payload, timeout)
        if isinstance(d, dict):
            result = _to_int(d.get("result"))
            reason = str(d.get("reason") or "")
            if result is None and _to_int(d.get("code")) == 200:
                result = 0
            if result == 0:
                return True, reason or "SUCCESS"
            last_reason = f"{reason or '失败'}({d.get('result')})"
            return False, last_reason
    return False, last_reason


def wait_mobile_recheck(total: float = SWITCH_WAIT_TOTAL, http_timeout: float = 4.0):
    """等待设备完成切卡并复检公网出口。返回 (verdict | None, device_info | None)。"""
    start = time.time()
    deadline = start + total
    dev = None
    last = None
    bad_collects = 0
    while time.time() < deadline:
        elapsed = time.time() - start
        d = device_info(timeout=3.0, attempts=1)
        if d is not None:
            dev = d
        local_ready = bool(dev and dev.get("is_local_mobile"))
        # 设备已确认选本地移动卡，或已等待 25 秒以上（设备应已切好/正在重拨）才查公网出口
        if local_ready or elapsed >= 25.0:
            rs = collect(timeout=http_timeout)
            vpn = detect_vpn(rs)
            if vpn:
                last = vpn_verdict(vpn, rs, fallback=last)
                if local_ready:
                    return last, dev
                bad_collects += 1
                if not local_ready and elapsed >= 25.0 and bad_collects >= 2:
                    return last, dev
                time.sleep(3.0)
                continue
            v = decide(rs)
            if v is not None:
                last = v
                if v.get("is_mobile"):
                    return v, dev
                bad_collects += 1
                if local_ready and bad_collects >= 3:
                    return last, dev       # 设备已是本地移动卡，但出口连续 3 次仍非移动
                if not local_ready and elapsed >= 25.0 and bad_collects >= 2:
                    return last, dev       # 设备仍不在本地移动卡，且出口仍是原网络
            time.sleep(3.0)
        else:
            time.sleep(2.5)
    return last, dev


def set_priority_mnc(mnc: int, timeout: float = 6.0, attempts: int = 2):
    """设置设备网络优先级（本地控制接口 setDeviceConfig/setPriorityMnc）。

    mnc: 7=本地移动5G、9=本地电信5G、11=远端联通5G。
    返回 (是否成功, 说明)。
    """
    payload = (
        f"goform_set_cmd_process?admin={DEVICE_ADMIN}&pwd={DEVICE_PWD}"
        f"&goformId=setDeviceConfig&configOption=setPriorityMnc&priorityMnc={int(mnc)}"
    )
    last_reason = "设备无响应"
    for _ in range(max(1, attempts)):
        d = _udp_call(payload, timeout)
        if isinstance(d, dict):
            result = _to_int(d.get("result"))
            reason = str(d.get("reason") or "")
            if result == 0:
                return True, reason or "SUCCESS"
            if result == 3 or "FREQUENT" in reason.upper():
                ex = _to_int(d.get("exetime"))
                tip = f"，请约 {ex} 秒后再试" if ex else "，请稍后再试"
                return False, f"设备切换过于频繁{tip}"
            if result is None and _to_int(d.get("code")) == 200:
                return True, reason or "SUCCESS"
            return False, f"{reason or '失败'}({d.get('result')})"
    return False, last_reason


def target_spec_by_key(key: str) -> dict:
    """按运营商 key（mobile / telecom / unicom）构造目标描述；其它值回退到当前锁定目标。"""
    key = str(key or "mobile")
    if key in CARD_MNC:
        return {
            "enabled": True, "key": key, "name": CARRIER_NAMES[key], "cls": key,
            "mnc": CARD_MNC[key], "card": key, "card_cls": key,
            "card_note": CARD_DESC[key],
        }
    return lock_target_spec()


def switch_to_target(spec: dict):
    """按目标描述向设备下发切卡指令，返回 (是否成功, 说明/原因)。"""
    mnc = spec.get("mnc")
    if not mnc:
        return False, "该目标没有可用的设备卡，不执行切卡"
    if mnc == 7:
        return switch_to_mobile()   # 本地移动卡沿用 switchSim mode=l（实测最稳）
    return set_priority_mnc(mnc)


def wait_target_recheck(target, total: float = 70.0):
    """等待设备切换到指定目标（目标 key / 目标描述 dict）并复检公网出口。

    返回 (verdict | None, device | None, vpn_info | None)。
    VPN/代理生效时公网出口无法反映设备卡片，此时只按设备侧（usemnc + carrier_cls）确认。
    """
    spec = target if isinstance(target, dict) else target_spec_by_key(target)
    mnc = spec.get("mnc")
    start = time.time()
    dev = None
    last = None
    vpn_info = None if _proxy_config()[0] else detect_vpn(None)
    while time.time() - start < total:
        time.sleep(2.5)
        d = device_info(timeout=3.0, attempts=1)
        if d is not None:
            dev = d
        elapsed = time.time() - start
        dev_ready = _dev_on_target(dev, spec)
        if dev_ready or elapsed >= 22.0:
            if vpn_info is None:
                rs = collect(timeout=4)
                vpn = detect_vpn(rs)
                if vpn:
                    vpn_info = vpn
                    last = vpn_verdict(vpn, rs, fallback=last)
                else:
                    v = decide(rs)
                    if v is not None:
                        last = v
                        if verdict_matches_target(v, spec, dev) and dev_ready:
                            return v, dev, None
            if vpn_info is not None and dev_ready:
                return last, dev, vpn_info
        if spec.get("key") == "unicom" and elapsed >= 26.0 and dev is not None and mnc:
            # 远端虚卡需云端下发；设备未驻留联通卡（已回落原网络），说明云卡不可用
            if dev.get("usemnc") != mnc:
                return last, dev, vpn_info
    if dev is None:
        dev = device_info(timeout=2.0, attempts=1)
    if last is None and vpn_info is None:
        last = current_verdict()
    return last, dev, vpn_info

def _archive_file_for(line: str) -> Path:
    date = datetime.now().strftime("%Y-%m-%d")
    m = re.match(r"^(\d{4}-\d{2}-\d{2}) ", line)
    if m:
        date = m.group(1)
    return ARCHIVE_DIR / f"{date}.log"


def _runtime_data_files():
    """运行数据文件：检测日志、按天归档、指标与状态、错误日志（不含用户导出的 CSV 与 settings.json）。"""
    files = []
    for p in (LOG_FILE, METRICS_FILE, STATE_FILE, BASE_DIR / "ui-error.log"):
        try:
            if p.exists():
                files.append(p)
        except Exception:
            pass
    try:
        if ARCHIVE_DIR.exists():
            files.extend(sorted(ARCHIVE_DIR.glob("*.log")))
    except Exception:
        pass
    return files


def storage_usage() -> dict:
    """当前运行数据占用与上限（字节）。"""
    used = 0
    for p in _runtime_data_files():
        try:
            used += p.stat().st_size
        except Exception:
            pass
    return {"used_bytes": used, "limit_bytes": STORAGE_LIMIT_BYTES}


def _shrink_metrics_file() -> bool:
    """裁剪 metrics.json 内的大列表，返回是否写入。"""
    try:
        raw = json.loads(METRICS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return False
    if not isinstance(raw, dict):
        return False
    changed = False
    for key, keep in (("events", 120), ("latency", 300), ("battery_history", 600)):
        seq = raw.get(key)
        if isinstance(seq, list) and len(seq) > keep:
            raw[key] = seq[-keep:]
            changed = True
    tr = raw.get("traffic")
    if isinstance(tr, dict):
        smp = tr.get("samples")
        if isinstance(smp, list) and len(smp) > 40:
            tr["samples"] = smp[-40:]
            changed = True
    if not changed:
        return False
    try:
        METRICS_FILE.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        return True
    except Exception:
        return False


def enforce_storage_limit(force: bool = False) -> bool:
    """运行数据总占用超过 STORAGE_LIMIT_BYTES 时自动清理最旧的数据，返回是否发生了清理。

    顺序：删除最旧的历史归档日志（保留当天）→ 裁剪 metrics.json 大列表 →
    清空错误日志 → 截断当天归档 / watch.log（保留最后一段，按行对齐）。
    """
    if STORAGE_LIMIT_BYTES <= 0:
        return False
    now = time.time()
    if not force:
        last = getattr(enforce_storage_limit, "_last", 0.0)
        if now - last < 20.0:
            return False
    enforce_storage_limit._last = now
    cleaned = False
    try:
        total = storage_usage()["used_bytes"]
        if total <= STORAGE_LIMIT_BYTES:
            return False
        today_name = datetime.now().strftime("%Y-%m-%d") + ".log"
        # 1) 删除最旧的历史归档
        try:
            archives = sorted(ARCHIVE_DIR.glob("*.log")) if ARCHIVE_DIR.exists() else []
        except Exception:
            archives = []
        for p in archives:
            if total <= STORAGE_LIMIT_BYTES:
                break
            if p.name == today_name:
                continue
            try:
                sz = p.stat().st_size
                p.unlink()
                total -= sz
                cleaned = True
            except Exception:
                pass
        # 2) 裁剪指标文件
        if total > STORAGE_LIMIT_BYTES:
            try:
                before = METRICS_FILE.stat().st_size
            except Exception:
                before = 0
            if _shrink_metrics_file():
                try:
                    after = METRICS_FILE.stat().st_size
                except Exception:
                    after = before
                total -= max(0, before - after)
                cleaned = True
        # 3) 清空错误日志
        err_file = BASE_DIR / "ui-error.log"
        if total > STORAGE_LIMIT_BYTES:
            try:
                if err_file.exists() and err_file.stat().st_size > 0:
                    sz = err_file.stat().st_size
                    err_file.write_text("", encoding="utf-8")
                    total -= sz
                    cleaned = True
            except Exception:
                pass
        # 4) 仍超出：截断当天归档与 watch.log，保留最后一段（按行对齐）
        for p in (ARCHIVE_DIR / today_name, LOG_FILE):
            if total <= STORAGE_LIMIT_BYTES:
                break
            try:
                if not p.exists():
                    continue
                sz = p.stat().st_size
                keep = max(4096, int(STORAGE_LIMIT_BYTES * 0.5))
                if sz <= keep:
                    continue
                with open(p, "rb") as f:
                    f.seek(-keep, os.SEEK_END)
                    data = f.read()
                nl = data.find(b"\n")
                if nl >= 0:
                    data = data[nl + 1:]
                p.write_bytes(data)
                total -= max(0, sz - len(data))
                cleaned = True
            except Exception:
                pass
    except Exception:
        pass
    return cleaned


def append_log(line: str) -> None:
    try:
        if LOG_FILE.exists() and LOG_FILE.stat().st_size > 64 * 1024:
            lines = LOG_FILE.read_text(
                encoding="utf-8", errors="replace"
            ).splitlines()[-MAX_LOG_LINES:]
            LOG_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    # 按天归档：logs/YYYY-MM-DD.log（追加写入）
    try:
        ARCHIVE_DIR.mkdir(exist_ok=True)
        with open(_archive_file_for(line), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    enforce_storage_limit()


def list_archives():
    """返回按天归档列表（最新在前）：[{date, lines, bytes}]。"""
    out = []
    try:
        if ARCHIVE_DIR.exists():
            for p in sorted(ARCHIVE_DIR.glob("*.log"), reverse=True):
                try:
                    lines = sum(1 for _ in open(p, "r", encoding="utf-8", errors="replace"))
                    out.append({"date": p.stem, "lines": lines, "bytes": p.stat().st_size})
                except Exception:
                    pass
    except Exception:
        pass
    return out


def read_archive(date: str):
    """读取某天归档日志（date=YYYY-MM-DD）；非法或不存在返回 None。"""
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", date or ""):
        return None
    p = ARCHIVE_DIR / f"{date}.log"
    if p.exists():
        try:
            return p.read_text(encoding="utf-8", errors="replace")
        except Exception:
            return None
    if date == datetime.now().strftime("%Y-%m-%d") and LOG_FILE.exists():
        try:
            return LOG_FILE.read_text(encoding="utf-8", errors="replace")
        except Exception:
            return None
    return None


def write_state(state: dict) -> None:
    try:
        STATE_FILE.write_text(
            json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception:
        pass


# ---------------------------------------------------------------- 遥测：延迟 / 流量 / 事件时间线 / 健康看护

def _empty_metrics() -> dict:
    return {
        "latency": [],
        "events": [],
        "battery_history": [],
        "traffic": {
            "src": "",             # 空 = 旧版设备计数器格式（load 后由 record_net_traffic 迁移）；"local" = 本机网卡（GetIfTable2）
            "date": "",
            "tx_bytes": 0,         # 今日上行（本机发送）
            "rx_bytes": 0,         # 今日下行（本机接收）
            "last_up": None,       # 上次采样的原始 OutOctets
            "last_down": None,     # 上次采样的原始 InOctets
            "last_t": 0.0,
            "last_if": None,       # 上次采样的接口索引（切换网卡/隧道时重置基线）
            "last_alias": "",
            "samples": [],
            "days": {},
        },
        "device": {},
        "flags": {
            "last_cls": "",
            "last_unknown": False,
            "device_down": False,
            "net_down": False,
            "batt_low": False,
            "temp_high": False,
        },
    }


def load_metrics() -> dict:
    base = _empty_metrics()
    try:
        raw = json.loads(METRICS_FILE.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for k, v in raw.items():
                if isinstance(v, dict) and isinstance(base.get(k), dict):
                    base[k].update(v)
                elif isinstance(v, list) and isinstance(base.get(k), list):
                    base[k] = v[-1500:]
                else:
                    base[k] = v
    except Exception:
        pass
    return base


def save_metrics(m: dict) -> None:
    try:
        METRICS_FILE.write_text(json.dumps(m, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    enforce_storage_limit()


def _event(m: dict, kind: str, title: str, detail: str = "", t: str = None) -> None:
    ev = {"t": t or datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "kind": kind, "title": title, "detail": detail}
    evs = m.setdefault("events", [])
    evs.append(ev)
    if len(evs) > 300:
        del evs[:-300]


def health_info(dev) -> dict:
    """根据设备快照判断电量/温度看护状态。"""
    dev = dev or {}
    battery = _to_int(dev.get("battery"))
    temp = _to_int(dev.get("temp"))
    charging = bool(_to_int(dev.get("charging")))
    messages = []
    level = "ok"
    battery_level = "ok"
    temp_level = "ok"
    if battery is not None:
        if battery <= 10 and not charging:
            battery_level = "bad"
            messages.append(f"电量仅 {battery}%，请尽快充电")
        elif battery <= BATTERY_LOW and not charging:
            battery_level = "warn"
            messages.append(f"电量偏低（{battery}%），建议充电")
        elif charging:
            battery_level = "chg"
    if temp is not None:
        if temp >= TEMP_HIGH:
            temp_level = "bad"
            messages.append(f"机身温度偏高（{temp}℃）")
        elif temp >= TEMP_WARN:
            temp_level = "warn"
            messages.append(f"机身偏热（{temp}℃）")
    for lv in (battery_level, temp_level):
        if lv == "bad":
            level = "bad"
        elif lv in ("warn", "chg") and level == "ok":
            level = "warn" if lv == "warn" else "ok"
    return {
        "battery": battery,
        "charging": charging,
        "temp": temp,
        "battery_level": battery_level,
        "temp_level": temp_level,
        "level": level,
        "messages": messages,
        "thresholds": {"battery_low": BATTERY_LOW, "temp_warn": TEMP_WARN, "temp_high": TEMP_HIGH},
    }


def health_brief(dev) -> str:
    """给托盘提示用的一行健康摘要（无异常返回空串）。"""
    h = health_info(dev)
    if not h["messages"]:
        return ""
    return "、".join(h["messages"][:2])


def fmt_duration(sec) -> str:
    sec = max(0, int(sec or 0))
    d, h, m = sec // 86400, (sec % 86400) // 3600, (sec % 3600) // 60
    if d:
        return f"{d} 天 {h} 小时"
    if h:
        return f"{h} 小时 {m} 分"
    return f"{m} 分 {sec % 60} 秒"


# ---------------------------------------------------------------- 本机网卡流量（GetIfTable2）
# 实测上赞 SZ50 Air（SRB876 / 71.101.2899）等固件 getDevInfo 的 dataup/datadown 并不反映真实
# WAN 流量（10MB 下载只计到几百字节，疑似硬件 NAT/流卸载绕过统计），因此实时网速与流量累计
# 一律改用 Windows IP Helper 的网卡 64 位字节计数：锁定承载公网默认路由的网卡（WLAN / 以太网 /
# VPN 隧道网卡），按前后两次采样的 OUT/IN OCTETS 差值计算。

NET_SAMPLE_MIN_GAP = 30.0   # 速率曲线最短采样间隔（秒）；更密的调用只累加字节，不插采样点

class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wt.DWORD),
        ("Data2", wt.WORD),
        ("Data3", wt.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _MIB_IF_ROW2(ctypes.Structure):
    """netioapi.h 的 MIB_IF_ROW2（行大小 1352 字节，64 位 InOctets/OutOctets）。"""
    _fields_ = [
        ("InterfaceLuid", ctypes.c_uint64),
        ("InterfaceIndex", wt.ULONG),
        ("InterfaceGuid", _GUID),
        ("Alias", ctypes.c_wchar * 257),
        ("Description", ctypes.c_wchar * 257),
        ("PhysicalAddressLength", wt.ULONG),
        ("PhysicalAddress", ctypes.c_ubyte * 32),
        ("PermanentPhysicalAddress", ctypes.c_ubyte * 32),
        ("Mtu", wt.ULONG),
        ("Type", wt.ULONG),
        ("TunnelType", ctypes.c_int),
        ("MediaType", ctypes.c_int),
        ("PhysicalMediumType", ctypes.c_int),
        ("AccessType", ctypes.c_int),
        ("DirectionType", ctypes.c_int),
        ("InterfaceAndOperStatusFlags", ctypes.c_ubyte),
        ("OperStatus", ctypes.c_int),
        ("AdminStatus", ctypes.c_int),
        ("MediaConnectState", ctypes.c_int),
        ("NetworkGuid", _GUID),
        ("ConnectionType", ctypes.c_int),
        ("TransmitLinkSpeed", ctypes.c_uint64),
        ("ReceiveLinkSpeed", ctypes.c_uint64),
        ("InOctets", ctypes.c_uint64),
        ("InUcastPkts", ctypes.c_uint64),
        ("InNUcastPkts", ctypes.c_uint64),
        ("InDiscards", ctypes.c_uint64),
        ("InErrors", ctypes.c_uint64),
        ("InUnknownProtos", ctypes.c_uint64),
        ("InUcastOctets", ctypes.c_uint64),
        ("InMulticastOctets", ctypes.c_uint64),
        ("InBroadcastOctets", ctypes.c_uint64),
        ("OutOctets", ctypes.c_uint64),
        ("OutUcastPkts", ctypes.c_uint64),
        ("OutNUcastPkts", ctypes.c_uint64),
        ("OutDiscards", ctypes.c_uint64),
        ("OutErrors", ctypes.c_uint64),
        ("OutQLen", ctypes.c_uint64),
        ("OutUcastOctets", ctypes.c_uint64),
        ("OutMulticastOctets", ctypes.c_uint64),
        ("OutBroadcastOctets", ctypes.c_uint64),
    ]


_IF_API = None


def _if_api():
    global _IF_API
    if _IF_API is None:
        lib = ctypes.WinDLL("iphlpapi", use_last_error=True)
        lib.GetBestInterface.argtypes = [wt.DWORD, ctypes.POINTER(wt.ULONG)]
        lib.GetBestInterface.restype = wt.DWORD
        lib.GetIfTable2.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
        lib.GetIfTable2.restype = wt.DWORD
        lib.FreeMibTable.argtypes = [ctypes.c_void_p]
        lib.FreeMibTable.restype = None
        _IF_API = lib
    return _IF_API


def net_if_counters():
    """读取承载公网默认路由的网卡累计字节：返回 {index, alias, in, out} 或 None。

    in = 本机接收（下行）字节，out = 本机发送（上行）字节，均为 64 位、自网卡初始化起累计。
    默认路由查不到时（如断网、切网瞬间）返回 None，由调用方按「无采样」处理。
    """
    try:
        lib = _if_api()
        best = wt.ULONG(0)
        dest = struct.unpack("<I", socket.inet_aton("223.5.5.5"))[0]
        if lib.GetBestInterface(dest, ctypes.byref(best)) != 0 or not best.value:
            return None
        table = ctypes.c_void_p()
        if lib.GetIfTable2(ctypes.byref(table)) != 0 or not table.value:
            return None
        try:
            n = wt.ULONG.from_address(table.value).value
            base = table.value + 8  # MIB_IF_TABLE2: ULONG NumEntries + 4 字节对齐填充
            row_size = ctypes.sizeof(_MIB_IF_ROW2)
            for i in range(min(int(n), 512)):
                row = _MIB_IF_ROW2.from_address(base + i * row_size)
                if row.InterfaceIndex == best.value:
                    return {
                        "index": int(row.InterfaceIndex),
                        "alias": str(row.Alias or ""),
                        "in": int(row.InOctets),
                        "out": int(row.OutOctets),
                    }
            return None
        finally:
            lib.FreeMibTable(table)
    except Exception:
        return None


def net_live_sample():
    """供界面计算实时速率的轻量采样（不落盘）。"""
    c = net_if_counters()
    if not c:
        return None
    return {"t": time.time(), "idx": c["index"], "alias": c["alias"], "in": c["in"], "out": c["out"]}


def record_net_traffic(now_ts: float = None) -> None:
    """采样本机默认出口网卡，按增量累计当日上下行并记录速率采样点（每分钟一次）。"""
    now_ts = time.time() if now_ts is None else now_ts
    ts = datetime.fromtimestamp(now_ts).strftime("%Y-%m-%d %H:%M:%S")
    try:
        cur = net_if_counters()
    except Exception:
        cur = None
    try:
        with _metrics_lock:
            m = load_metrics()
            tr = m.get("traffic")
            if not isinstance(tr, dict):
                tr = {}
                m["traffic"] = tr
            # 旧版本用设备固件计数器累计，数值失真：升级后首次运行清空并改为本机网卡口径
            if tr.get("src") != "local":
                tr.clear()
                tr.update({
                    "src": "local", "date": "", "tx_bytes": 0, "rx_bytes": 0,
                    "last_up": None, "last_down": None, "last_t": 0.0,
                    "last_if": None, "last_alias": "", "samples": [], "days": {},
                })
            today = ts[:10]
            if not tr.get("date"):
                tr["date"] = today
            elif tr["date"] != today:
                tr.setdefault("days", {})[tr["date"]] = {"tx": tr.get("tx_bytes", 0), "rx": tr.get("rx_bytes", 0)}
                days = tr["days"]
                for k in sorted(days)[:-31]:
                    days.pop(k, None)
                tr["date"] = today
                tr["tx_bytes"] = 0
                tr["rx_bytes"] = 0
                tr["last_up"] = None
                tr["last_down"] = None
                tr["last_t"] = 0.0
                tr["last_if"] = None
            if cur is not None:
                cur_up_b, cur_dn_b = cur["out"], cur["in"]   # 上行 = 发送，下行 = 接收
                last_up, last_dn = tr.get("last_up"), tr.get("last_down")
                last_t = tr.get("last_t") or 0.0
                if (last_up is not None and last_dn is not None and last_t > 0
                        and tr.get("last_if") == cur["index"]):
                    du = cur_up_b - last_up
                    dd = cur_dn_b - last_dn
                    dt = now_ts - last_t
                    if du >= 0 and dd >= 0 and dt > 0:
                        tr["tx_bytes"] = tr.get("tx_bytes", 0) + du
                        tr["rx_bytes"] = tr.get("rx_bytes", 0) + dd
                        if dt >= NET_SAMPLE_MIN_GAP:
                            samples = tr.setdefault("samples", [])
                            samples.append({"t": int(now_ts), "up": round(du / dt, 1), "down": round(dd / dt, 1)})
                            if len(samples) > 180:
                                del samples[:-180]
                    # 计数器回退（罕见）或为负时只重置基线，不计入
                tr["last_up"] = cur_up_b
                tr["last_down"] = cur_dn_b
                tr["last_t"] = now_ts
                tr["last_if"] = cur["index"]
                tr["last_alias"] = cur.get("alias") or ""
            save_metrics(m)
    except Exception:
        pass


def record_device(dev, now_ts: float = None) -> None:
    """记录设备遥测：重启检测、断连/恢复、电量/温度看护（流量已改由 record_net_traffic 统计）。"""
    now_ts = time.time() if now_ts is None else now_ts
    ts = datetime.fromtimestamp(now_ts).strftime("%Y-%m-%d %H:%M:%S")
    try:
        with _metrics_lock:
            m = load_metrics()
            flags = m["flags"]
            if dev is None:
                if not flags.get("device_down"):
                    flags["device_down"] = True
                    _event(m, "device", "未连接随身 WiFi 设备",
                           "当前为普通网络（或设备已断电、重启中、WiFi 断开），无法读取设备遥测", ts)
                    save_metrics(m)
                return

            if flags.get("device_down"):
                flags["device_down"] = False
                _event(m, "recover", "随身 WiFi 恢复连接",
                       f"当前：{dev.get('snet') or '—'} · {dev.get('carrier') or '未知'}", ts)

            prev = m.get("device") or {}
            prev_up = _to_int(prev.get("uptime"))
            cur_up = _to_int(dev.get("uptime"))
            if prev_up is not None and cur_up is not None and cur_up + 30 < prev_up:
                _event(m, "reboot", "随身 WiFi 发生重启",
                       f"运行时长由 {fmt_duration(prev_up)} 重置为 {fmt_duration(cur_up)}；重启后：{dev.get('snet') or '—'} / {dev.get('carrier') or '未知'}", ts)

            cur_up_b = _to_int(dev.get("data_up"))
            cur_dn_b = _to_int(dev.get("data_down"))

            # ---- 健康看护（状态变化时才记录事件）----
            battery = _to_int(dev.get("battery"))
            charging = bool(_to_int(dev.get("charging")))
            temp = _to_int(dev.get("temp"))
            batt_low = battery is not None and not charging and battery <= BATTERY_LOW
            temp_high = temp is not None and temp >= TEMP_HIGH
            if batt_low and not flags.get("batt_low"):
                _event(m, "health", "设备电量偏低", f"电量 {battery}%（未充电），建议及时充电", ts)
            elif flags.get("batt_low") and not batt_low:
                if battery is not None and battery > BATTERY_LOW + 2 or charging:
                    _event(m, "recover", "设备电量恢复", f"当前电量 {battery}%{'（充电中）' if charging else ''}", ts)
                    flags["batt_low"] = False
            if batt_low:
                flags["batt_low"] = True
            if temp_high and not flags.get("temp_high"):
                _event(m, "health", "设备温度偏高", f"机身温度 {temp}℃（警戒 {TEMP_HIGH}℃）", ts)
            elif flags.get("temp_high") and temp is not None and temp <= TEMP_HIGH - 3:
                _event(m, "recover", "设备温度恢复", f"机身温度 {temp}℃", ts)
                flags["temp_high"] = False
            if temp_high:
                flags["temp_high"] = True

            # ---- 电量/温度历史采样（约每分钟 1 条；电量或温度变化 ≥2 时提前采样）----
            hist = m.setdefault("battery_history", [])
            if not isinstance(hist, list):
                hist = []
                m["battery_history"] = hist
            if battery is not None or temp is not None:
                last_h = hist[-1] if hist and isinstance(hist[-1], dict) else None
                need = False
                if last_h is None:
                    need = True
                else:
                    try:
                        gap = now_ts - float(last_h.get("ts") or 0)
                    except Exception:
                        gap = 9999.0
                    if gap >= 55.0:
                        need = True
                    elif gap >= 10.0:
                        lb, lt = last_h.get("battery"), last_h.get("temp")
                        if (battery is not None and lb is not None and abs(int(battery) - int(lb)) >= 2) or \
                           (temp is not None and lt is not None and abs(int(temp) - int(lt)) >= 2):
                            need = True
                if need:
                    hist.append({
                        "ts": round(now_ts, 1),
                        "t": ts,
                        "battery": battery,
                        "charging": 1 if charging else 0,
                        "temp": temp,
                    })
                    if len(hist) > MAX_BATTERY_HISTORY:
                        del hist[:-MAX_BATTERY_HISTORY]

            m["device"] = {
                "uptime": cur_up,
                "battery": battery,
                "charging": 1 if charging else 0,
                "temp": temp,
                "snet": dev.get("snet") or "",
                "carrier": dev.get("carrier") or "",
                "sig_dbm": _to_int(dev.get("sig_dbm")),
                "sig_type": dev.get("sig_type") or "",
                "usemnc": _to_int(dev.get("usemnc")),
                "iccid": dev.get("iccid") or "",
                "seen_t": ts,
                "seen_ts": now_ts,
                "data_up": cur_up_b,
                "data_down": cur_dn_b,
            }
            save_metrics(m)
    except Exception:
        pass


def _icmp_api():
    global _ICMP
    if _ICMP is not None:
        return _ICMP
    iphlp = ctypes.WinDLL("iphlpapi", use_last_error=True)
    iphlp.IcmpCreateFile.restype = wt.HANDLE
    iphlp.IcmpCloseHandle.argtypes = [wt.HANDLE]
    iphlp.IcmpCloseHandle.restype = wt.BOOL
    iphlp.IcmpSendEcho.argtypes = [
        wt.HANDLE, wt.DWORD, ctypes.c_void_p, wt.WORD, ctypes.c_void_p,
        ctypes.c_void_p, wt.DWORD, wt.DWORD,
    ]
    iphlp.IcmpSendEcho.restype = wt.DWORD
    _ICMP = iphlp
    return iphlp


def ping_stats(host: str, count: int = 3, timeout_ms: int = 1000):
    """ICMP ping（不依赖管理员权限）：返回 (平均延迟 ms | None, 丢包率 0~1)。"""
    try:
        ip_int = struct.unpack("<I", socket.inet_aton(socket.gethostbyname(host)))[0]
    except Exception:
        return None, 1.0
    try:
        api = _icmp_api()
        handle = api.IcmpCreateFile()
        if not handle or handle in (0, -1):
            return None, 1.0
        try:
            payload = ctypes.create_string_buffer(b"mifi", 4)
            size = 64 + 8 + 16
            ok = 0
            rtts = []
            for i in range(max(1, count)):
                buf = ctypes.create_string_buffer(size)
                n = api.IcmpSendEcho(handle, ip_int, payload, 4, None, buf, size, timeout_ms)
                if n and n > 0:
                    raw = buf.raw
                    status = struct.unpack_from("<I", raw, 4)[0]
                    rtt = struct.unpack_from("<I", raw, 8)[0]
                    if status == 0:
                        ok += 1
                        rtts.append(float(rtt))
            loss = 1.0 - ok / float(max(1, count))
            avg = round(sum(rtts) / len(rtts), 1) if rtts else None
            return avg, round(loss, 3)
        finally:
            api.IcmpCloseHandle(handle)
    except Exception:
        return None, 1.0


def record_latency(now_ts: float = None) -> dict:
    """采集一次延迟/丢包（网关 + 公网），追加到历史并检测断网/恢复事件。"""
    now_ts = time.time() if now_ts is None else now_ts
    ts = datetime.fromtimestamp(now_ts).strftime("%Y-%m-%d %H:%M:%S")
    normal = not device_available(timeout=0.6, attempts=1)
    if normal:
        # 普通网络（未连接随身 WiFi）：192.168.0.1 不是随身 WiFi 网关，跳过网关探测
        gw_ms, gw_loss = None, None
    else:
        gw_ms, gw_loss = ping_stats(DEVICE_HOST, 3, 800)
    net_ms, net_loss = ping_stats("223.5.5.5", 3, 1200)
    target = "223.5.5.5"
    if net_loss >= 1.0:
        alt_ms, alt_loss = ping_stats("119.29.29.29", 2, 1200)
        if alt_loss < 1.0:
            net_ms, net_loss, target = alt_ms, alt_loss, "119.29.29.29"
    sample = {
        "t": ts,
        "gw_ms": gw_ms,
        "gw_loss": round(gw_loss * 100) if gw_loss is not None else None,
        "net_ms": net_ms,
        "net_loss": round(net_loss * 100),
        "target": target,
        "normal_net": normal,
    }
    try:
        with _metrics_lock:
            m = load_metrics()
            lat = m.setdefault("latency", [])
            lat.append(sample)
            if len(lat) > 1008:
                del lat[:-1008]
            flags = m["flags"]
            down = net_loss >= 1.0
            if down and not flags.get("net_down"):
                gw_text = f"{round(gw_loss * 100)}%" if gw_loss is not None else "不适用（未连接随身 WiFi）"
                _event(m, "outage", "公网连接中断",
                       f"延迟探测 {target} 丢包 100%（网关丢包 {gw_text}）", ts)
            elif not down and flags.get("net_down"):
                _event(m, "recover", "公网连接恢复",
                       f"{target} 平均延迟 {net_ms if net_ms is not None else '—'} ms，丢包 {round(net_loss * 100)}%", ts)
            flags["net_down"] = bool(down)
            save_metrics(m)
    except Exception:
        pass
    return sample


def _note_report(m: dict, verdict, outcome: str, mode: str, from_carrier: str, reason: str, ts: str, dev=None) -> None:
    flags = m["flags"]
    if verdict is not None and verdict.get("is_vpn"):
        pending = (verdict.get("vpn") or {}).get("system_proxy") == "unverified"
        if not flags.get("last_vpn") or flags.get("proxy_pending") != pending:
            reasons = (verdict.get("vpn") or {}).get("reasons") or []
            _event(m, "warn", "系统代理未验证" if pending else "检测到 VPN/代理出口",
                   "已跳过运营商判定与自动矫正" + ("：" + "；".join(reasons) if reasons else ""), ts)
        flags["last_vpn"] = True
        flags["proxy_pending"] = pending
        flags["last_unknown"] = False
        if outcome == "switched":
            dinfo = dev or {}
            _event(m, "switch", "手动切换完成（VPN 下按设备侧确认）",
                   f"设备当前：{dinfo.get('carrier') or '未知'} · {dinfo.get('snet') or ''}", ts)
        elif outcome == "failed":
            _event(m, "warn", "手动切换失败", reason or "切换指令未生效", ts)
        elif outcome == "pending":
            _event(m, "warn", "手动切换未生效", reason or "等待设备重拨后设备侧仍未切到目标网络", ts)
        return
    if flags.get("last_vpn"):
        flags["last_vpn"] = False
        _event(m, "recover", "VPN/代理出口已关闭", "恢复出口运营商判定与自动矫正", ts)
    cur_cls = verdict["cls"] if verdict is not None else "unknown"
    prev_cls = flags.get("last_cls", "")
    if cur_cls != prev_cls:
        if prev_cls and prev_cls != "unknown" and cur_cls != "unknown" and outcome != "switched":
            _event(m, "carrier",
                   f"出口运营商变化：{CARRIER_NAMES.get(prev_cls, prev_cls)} → {verdict['carrier']}",
                   f"IP {verdict.get('ip', '')}", ts)
        flags["last_cls"] = cur_cls
    if verdict is None:
        if not flags.get("last_unknown"):
            _event(m, "warn", "出口查询失败", "所有出口查询源均未返回可识别结果，暂无法判断当前运营商", ts)
        flags["last_unknown"] = True
    else:
        flags["last_unknown"] = False
    if outcome == "switched" and verdict is not None:
        verb = "手动切换到" if mode == "manual" else "自动矫正到"
        detail = f"出口 IP {verdict.get('ip', '')}"
        if from_carrier and from_carrier != verdict["carrier"]:
            detail = f"原网络 {from_carrier} → {verdict['carrier']}（IP {verdict.get('ip', '')}）"
        _event(m, "switch", f"{verb}{verdict['carrier']}", detail, ts)
    elif outcome == "failed":
        title = "手动切换失败" if mode == "manual" else "自动矫正失败"
        _event(m, "warn", title, reason or "切换指令未生效", ts)
    elif outcome == "pending":
        title = "手动切换未生效" if mode == "manual" else "自动矫正未生效"
        _event(m, "warn", title, reason or "等待设备重拨后出口仍未变化", ts)


def metrics_summary(limit_lat: int = 48, limit_events: int = 40) -> dict:
    m = load_metrics()
    tr = m.get("traffic") or {}
    tx_now = int(tr.get("tx_bytes") or 0)
    rx_now = int(tr.get("rx_bytes") or 0)
    # 界面显示用：在落盘采样（每分钟一次）之间叠加当前网卡的实时增量，让「今日累计」连续增长
    if tr.get("src") == "local":
        try:
            cur = net_if_counters()
        except Exception:
            cur = None
        if (cur is not None and tr.get("date") == datetime.now().strftime("%Y-%m-%d")
                and tr.get("last_if") == cur["index"]
                and tr.get("last_up") is not None and tr.get("last_down") is not None):
            tx_now += max(0, cur["out"] - int(tr["last_up"]))
            rx_now += max(0, cur["in"] - int(tr["last_down"]))
    days = tr.get("days") or {}
    if tr.get("date"):
        days = dict(days)
        days[tr["date"]] = {"tx": tx_now, "rx": rx_now}
    day_list = [{"date": k, "tx": int(v.get("tx", 0)), "rx": int(v.get("rx", 0))}
                for k, v in sorted(days.items())[-7:]]
    return {
        "latency": (m.get("latency") or [])[-limit_lat:],
        "events": (m.get("events") or [])[-limit_events:],
        "traffic": {
            "src": tr.get("src") or "",
            "date": tr.get("date") or "",
            "tx_bytes": tx_now,
            "rx_bytes": rx_now,
            "alias": tr.get("last_alias") or "",
            "samples": (tr.get("samples") or [])[-60:],
            "days": day_list,
        },
        "health": health_info(m.get("device") or {}),
        "battery_history": (m.get("battery_history") or [])[-MAX_BATTERY_HISTORY:],
        "storage": storage_usage(),
        "thresholds": {"battery_low": BATTERY_LOW, "temp_warn": TEMP_WARN, "temp_high": TEMP_HIGH},
    }


def report(verdict, now: datetime, ctx=None) -> int:
    """写入日志 / state.json（静默，不发送任何系统通知）。

    ctx 可选字段：
      outcome: "" | "switched" | "pending" | "failed"
      mode:    "" | "auto" | "manual"
      from_carrier: 切回前的运营商名
      reason:  失败 / 未生效说明
      device:  设备侧状态 dict（可空）
    """
    ctx = ctx or {}
    ts = now.strftime("%Y-%m-%d %H:%M:%S")
    outcome = ctx.get("outcome") or ""
    mode = ctx.get("mode") or ""
    from_carrier = ctx.get("from_carrier") or ""
    reason = ctx.get("reason") or ""
    dev = ctx.get("device")
    normal_net = ctx.get("normal_net")
    if normal_net is None:
        try:
            normal_net = not device_available(timeout=0.6, attempts=1)
        except Exception:
            normal_net = False
    normal_net = bool(normal_net)

    if verdict is None:
        note = f" | action={outcome}" if outcome else ""
        append_log(f"{ts} [未知] 所有查询接口均失败{note}")
        write_state(
            {
                "time": ts, "status": "unknown", "carrier": "未知", "ip": "", "desc": "",
                "cls": "unknown", "sources": "",
                "action": outcome, "mode": mode,
                "switched_from": from_carrier, "reason": reason, "device": dev,
                "normal_net": normal_net,
            }
        )
        try:
            with _metrics_lock:
                m = load_metrics()
                _note_report(m, None, outcome, mode, from_carrier, reason, ts, dev)
                save_metrics(m)
        except Exception:
            pass
        return 0

    tail = ""
    if outcome:
        tail += f" | action={outcome}"
        if mode:
            tail += f" mode={mode}"
        if from_carrier:
            tail += f" from={from_carrier}"
        if reason and outcome in ("failed", "pending"):
            tail += f" reason={reason}"

    if verdict.get("is_vpn"):
        vpn = verdict.get("vpn") or {}
        reasons = vpn.get("reasons") or []
        note = "已跳过运营商判定与自动矫正"
        if reasons:
            note += "：" + "；".join(reasons)
        append_log(
            f"{ts} [VPN] {verdict['carrier']} | ip={verdict.get('ip', '')} | "
            f"{verdict.get('desc', '')} | {note}{tail}"
        )
        write_state(
            {
                "time": ts,
                "status": "vpn",
                "carrier": verdict["carrier"],
                "ip": verdict.get("ip", ""),
                "desc": verdict.get("desc", ""),
                "cls": "vpn",
                "sources": verdict.get("sources", ""),
                "vpn": vpn,
                "action": outcome,
                "mode": mode,
                "switched_from": from_carrier,
                "reason": reason if outcome in ("failed", "pending") else "",
                "device": dev,
                "normal_net": normal_net,
            }
        )
        try:
            with _metrics_lock:
                m = load_metrics()
                _note_report(m, verdict, outcome, mode, from_carrier, reason, ts, dev)
                save_metrics(m)
        except Exception:
            pass
        return 0

    carrier = verdict["carrier"]
    append_log(
        f"{ts} [出口] {carrier} | ip={verdict['ip']} | "
        f"{verdict['desc']}{tail}"
    )
    write_state(
        {
            "time": ts,
            "status": "ok",
            "carrier": carrier,
            "ip": verdict["ip"],
            "desc": verdict["desc"],
            "cls": verdict["cls"],
            "sources": verdict["sources"],
            "action": outcome,
            "mode": mode,
            "switched_from": from_carrier,
            "reason": reason if outcome in ("failed", "pending") else "",
            "device": dev,
            "normal_net": normal_net,
        }
    )
    try:
        with _metrics_lock:
            m = load_metrics()
            _note_report(m, verdict, outcome, mode, from_carrier, reason, ts, dev)
            save_metrics(m)
    except Exception:
        pass
    return 0


def run_check(auto_switch: bool = True):
    """一次完整巡检：检测 → 偏离锁定目标且允许自动矫正时切到目标卡 → 复检 → 记录。

    锁定目标由 settings 的 lock_target 决定（mobile / telecom / unicom，默认中国移动）。
    返回 {"verdict": verdict|None, "action": "ok|switched|pending|failed|unknown|vpn",
          "from_carrier": str, "device": dict|None}
    """
    with _CYCLE_LOCK:
        now = datetime.now()
        spec = lock_target_spec()
        normal_net = not device_available(timeout=0.8, attempts=1)
        results = collect()
        vpn = detect_vpn(results)
        if vpn:
            # VPN / 代理生效时出口 IP 与运营商无关：跳过判定与自动切换，避免误切/无效重拨
            v = dict(vpn_verdict(vpn, results))
            v["normal_net"] = normal_net
            dev = None if normal_net else device_info(timeout=2.0, attempts=1)
            report(v, now, ctx={"device": dev, "normal_net": normal_net})
            return {"verdict": v, "action": "vpn", "from_carrier": "", "device": dev, "normal_net": normal_net}
        verdict = decide(results)
        if verdict is not None:
            verdict = dict(verdict)
            verdict["normal_net"] = normal_net
        dev = None

        if verdict is not None and verdict_matches_target(verdict, spec, dev):
            report(verdict, now, ctx={"device": dev, "normal_net": normal_net})
            return {"verdict": verdict, "action": "ok", "from_carrier": "", "device": dev, "normal_net": normal_net}

        # 普通网络（未连接随身 WiFi）时无法切卡：仅检测并记录，绝不尝试自动矫正
        if auto_switch and spec["enabled"] and not normal_net:
            if verdict is None:
                # 公网查询失败：看设备是否已经在目标卡（例如开机被云端切到其它卡）
                dev = device_info()
                need_switch = dev is not None and not device_on_target(dev, spec)
            else:
                need_switch = True
        else:
            need_switch = False

        if not need_switch:
            report(verdict, now, ctx={"device": dev, "normal_net": normal_net})
            return {
                "verdict": verdict,
                "action": "ok" if verdict is not None else "unknown",
                "from_carrier": "",
                "device": dev,
                "normal_net": normal_net,
            }

        from_carrier = verdict["carrier"] if verdict is not None else "未知网络"
        from_ip = verdict.get("ip", "") if verdict is not None else ""
        ok, reason = switch_to_target(spec)
        append_log(
            f"{now.strftime('%Y-%m-%d %H:%M:%S')} [SWITCH] 检测到{from_carrier}"
            f"{'（' + from_ip + '）' if from_ip else ''} → 自动切换到锁定目标{spec['name']}"
            f"（{spec.get('card_note') or '设备卡'}）："
            f"{'指令已发送' if ok else '指令失败'}（{reason}）"
        )
        if not ok:
            if dev is None:
                dev = device_info(timeout=2.0, attempts=1)
            report(
                verdict, datetime.now(),
                ctx={"outcome": "failed", "mode": "auto", "from_carrier": from_carrier,
                     "reason": reason, "device": dev, "normal_net": False},
            )
            return {"verdict": verdict, "action": "failed", "from_carrier": from_carrier, "device": dev, "normal_net": False}

        final, dev2, _vpn2 = wait_target_recheck(spec)
        if dev2 is not None:
            dev = dev2
        done_at = datetime.now()
        if final is not None and (
            verdict_matches_target(final, spec, dev)
            or (final.get("is_vpn") and _dev_on_target(dev, spec))
        ):
            report(
                final, done_at,
                ctx={"outcome": "switched", "mode": "auto", "from_carrier": from_carrier,
                     "reason": "", "device": dev, "normal_net": False},
            )
            return {"verdict": final, "action": "switched", "from_carrier": from_carrier, "device": dev, "normal_net": False}
        report(
            final if final is not None else verdict, done_at,
            ctx={"outcome": "pending", "mode": "auto", "from_carrier": from_carrier,
                 "reason": "", "device": dev, "normal_net": False},
        )
        return {
            "verdict": final if final is not None else verdict,
            "action": "pending", "from_carrier": from_carrier, "device": dev, "normal_net": False,
        }


def _update_manual_hold(target: str) -> None:
    """手动切换成功后同步“手动暂停自动锁定”状态。

    切到的网络就是当前锁定目标 → 清除暂停、恢复自动锁定；
    切到其它网络且自动锁定开启 → 暂停自动锁定，直到切回目标或手动恢复；
    自动锁定关闭时不需要暂停标记。
    """
    st = load_settings()
    spec = lock_target_spec(st)
    hold = ""
    if st.get("lock_enabled", False):
        on_target = target == spec.get("key")
        if not on_target and target in ("mobile", "telecom", "unicom"):
            hold = target
    if _norm_manual_target(st.get("manual_target")) != hold:
        save_settings({"manual_target": hold})


def manual_switch(target: str = "mobile"):
    """手动切换网络（mobile/telecom/unicom）：改设备优先级 → 等重拨 → 复检 → 记录。返回 dict。"""
    spec = MANUAL_SWITCH_TARGETS.get(target)
    if spec is None:
        return {"ok": False, "already": False, "switched": False, "reason": "未知目标网络",
                "verdict": None, "device": None, "target": target, "label": str(target)}
    mnc, want_cls, label, note = spec
    with _CYCLE_LOCK:
        now = datetime.now()
        ts = now.strftime("%Y-%m-%d %H:%M:%S")
        dev0 = device_info()
        if dev0 is None:
            reason = f"无法连接随身 WiFi 设备（{DEVICE_HOST}）"
            append_log(f"{ts} [SWITCH] 手动切换到{label}失败：{reason}")
            v = current_verdict()
            report(
                v, datetime.now(),
                ctx={"outcome": "failed", "mode": "manual", "from_carrier": "",
                     "reason": reason, "device": None, "normal_net": True},
            )
            return {"ok": False, "already": False, "switched": False, "reason": reason,
                    "verdict": v, "device": None, "target": target, "label": label}

        if dev0.get("usemnc") == mnc and dev0.get("carrier_cls") == want_cls:
            # 设备已经在目标网络：刷新一次检测，并同步手动锁定状态
            if target == "mobile" and _to_int(dev0.get("primnc")) != mnc:
                # 清除残留的优先级（例如尝试联通失败后 primnc 仍为 11），避免重启后又跑回旧策略
                ok_r, reason_r = set_priority_mnc(mnc, attempts=1)
                append_log(
                    f"{ts} [SWITCH] 设备已在{label}，重置网络优先级为 {mnc}："
                    f"{'成功' if ok_r else '未生效'}（{reason_r}）"
                )
                if ok_r:
                    d_new = device_info(timeout=3.0, attempts=1)
                    if d_new is not None:
                        dev0 = d_new
            v = current_verdict()
            _update_manual_hold(target)
            report(v, datetime.now(), ctx={"device": dev0, "normal_net": False})
            return {"ok": True, "already": True, "switched": False, "reason": "",
                    "verdict": v, "device": dev0, "target": target, "label": label}

        ok, reason = set_priority_mnc(mnc)
        append_log(
            f"{ts} [SWITCH] 手动切换到{label}（{note}，设备当前：{dev0.get('snet')} / {dev0.get('carrier')}）："
            f"{'指令已发送' if ok else '指令失败'}（{reason}）"
        )
        if not ok:
            v = current_verdict()
            report(
                v, datetime.now(),
                ctx={"outcome": "failed", "mode": "manual",
                     "from_carrier": dev0.get("carrier") or "", "reason": reason, "device": dev0,
                     "normal_net": False},
            )
            return {"ok": False, "already": False, "switched": False, "reason": reason,
                    "verdict": v, "device": dev0, "target": target, "label": label}

        final, dev, vpn_info = wait_target_recheck(target)
        if dev is None:
            dev = dev0
        dev_ok = bool(
            dev.get("usemnc") == mnc and dev.get("carrier_cls") == want_cls
        )
        matched = bool(
            dev_ok
            and (
                vpn_info is not None
                or (final is not None and final.get("cls") == want_cls)
            )
        )
        if matched:
            _update_manual_hold(target)
            reported = final if final is not None else vpn_verdict(vpn_info, fallback=dev)
            report(
                reported, datetime.now(),
                ctx={"outcome": "switched", "mode": "manual",
                     "from_carrier": dev0.get("carrier") or "", "device": dev, "normal_net": False},
            )
            return {"ok": True, "already": False, "switched": True, "reason": "",
                    "verdict": reported, "device": dev, "target": target, "label": label}

        cur = dev.get("carrier") or dev.get("snet") or "原网络"
        if target == "unicom":
            reason = "远端联通云卡当前不可用（云端未下发可用虚卡），设备仍为" + cur
        elif target == "telecom":
            reason = "指令已发送但设备未能驻留中国电信（当前：" + cur + "）"
        else:
            reason = "指令已发送但出口仍非中国移动（当前：" + cur + "）"
        # 切目标失败：把残留的优先级恢复为设备原本的卡（如 mobile=7），避免重启后又尝试失败目标
        restore_mnc = _to_int(dev0.get("usemnc"))
        if restore_mnc in (7, 9, 11) and restore_mnc != mnc:
            ok_r, reason_r = set_priority_mnc(restore_mnc, attempts=1)
            append_log(
                f"{ts} [SWITCH] 切换失败，恢复原网络优先级 {restore_mnc}："
                f"{'成功' if ok_r else '未生效'}（{reason_r}）"
            )
        v = final if final is not None else current_verdict()
        report(
            v, datetime.now(),
            ctx={"outcome": "failed", "mode": "manual",
                 "from_carrier": dev0.get("carrier") or "", "reason": reason, "device": dev,
                 "normal_net": False},
        )
        return {"ok": False, "already": False, "switched": False, "reason": reason,
                "verdict": v, "device": dev, "target": target, "label": label}


def main(argv) -> int:
    now = datetime.now()

    if "--device" in argv:
        d = device_info()
        out = json.dumps(d, ensure_ascii=False, indent=2) if d else "设备不可达"
        if sys.stdout is not None:
            print(out)
        return 0

    if "--switch" in argv:
        i = argv.index("--switch")
        target = argv[i + 1] if len(argv) > i + 1 and not argv[i + 1].startswith("-") else "mobile"
        res = manual_switch(target)
        if sys.stdout is not None:
            print(json.dumps(res, ensure_ascii=False, indent=2, default=str))
        return 0

    if "--simulate" in argv:
        i = argv.index("--simulate")
        fake = argv[i + 1] if len(argv) > i + 1 else ""
        cls, known = classify(fake)
        verdict = decide(
            [{"source": "simulate", "ip": "0.0.0.0", "desc": fake, "cls": cls, "known": known}]
        )
        return report(verdict, now)

    res = run_check(auto_switch="--no-switch" not in argv)
    if sys.stdout is not None:
        v = res.get("verdict") or {}
        print(f'{res.get("action")} | {v.get("carrier", "-")} | {v.get("ip", "-")}')
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Exception:
        import traceback

        append_log(
            datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            + " [ERROR] "
            + traceback.format_exc().replace("\n", " | ")
        )
        sys.exit(0)
