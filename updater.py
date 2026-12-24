"""Windows 原位更新。临时助手从独立的 PyInstaller 进程运行。"""
import ctypes
import ctypes.wintypes as wt
import hashlib
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import uuid
import zipfile

import tray_tools as tools
import watch

EXE = "MiFiPilot.exe"
LIMIT = 128 * 1024 * 1024
PREFIX = ".MiFiPilot-update-"
STAGE_VAR = "MIFIPILOT_RESTART_STAGE"


class UpdateError(Exception):
    pass


class Cancelled(Exception):
    pass


def check_cancel(stop):
    if stop.is_set():
        raise Cancelled()


def select_asset(items):
    tag = tools.latest_windows(items)
    if tools.version_key(tag) <= tools.version_key(tools.VERSION):
        return tag, None
    name = "MiFiPilot-" + tag + "-Windows.zip"
    for item in items:
        if not isinstance(item, dict) or item.get("tag_name") != tag or item.get("draft") or item.get("prerelease"):
            continue
        for a in item.get("assets", []):
            if not isinstance(a, dict) or a.get("name") != name:
                continue
            digest, size = a.get("digest"), a.get("size")
            if (isinstance(digest, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
                    and type(size) is int and 0 < size <= LIMIT):
                return tag, (name, size, digest[7:])
    raise UpdateError("发行包缺少匹配的 Windows ZIP 或 SHA-256，已停止更新。")


def file_version(path):
    lib = ctypes.WinDLL("version", use_last_error=True)
    lib.GetFileVersionInfoSizeW.argtypes = [wt.LPCWSTR, wt.LPVOID]
    lib.GetFileVersionInfoW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.LPVOID]
    lib.VerQueryValueW.argtypes = [wt.LPVOID, wt.LPCWSTR, ctypes.POINTER(wt.LPVOID), ctypes.POINTER(wt.UINT)]
    size = lib.GetFileVersionInfoSizeW(str(path), None)
    if not 0 < size <= 4_000_000:
        raise UpdateError("无法读取程序的版本信息。")
    buf = ctypes.create_string_buffer(size)
    if not lib.GetFileVersionInfoW(str(path), 0, size, buf):
        raise UpdateError("程序版本资源损坏。")

    def field(key):
        ptr, length = wt.LPVOID(), wt.UINT()
        if not lib.VerQueryValueW(buf, "\\StringFileInfo\\080404B0\\" + key, ctypes.byref(ptr), ctypes.byref(length)):
            raise UpdateError("程序未包含 MiFiPilot 版本信息。")
        return ctypes.wstring_at(ptr.value)
    if field("OriginalFilename") != EXE or "MiFiPilot" not in field("ProductName"):
        raise UpdateError("程序名称与 MiFiPilot 不匹配。")
    version = tools.version_key(field("FileVersion"))
    if not version:
        raise UpdateError("版本号格式无效。")
    return version


def unpack(package, dest, tag):
    with zipfile.ZipFile(package) as z:
        valid = {EXE, f"MiFiPilot-{tag}-Windows/{EXE}"}
        files = [f for f in z.infolist() if f.filename in valid]
        if len(files) != 1 or not 0 < files[0].file_size <= LIMIT:
            raise UpdateError("更新包内没有唯一有效的 MiFiPilot.exe。")
        # 不提取其余条目，尤其不覆盖用户数据。
        with z.open(files[0]) as src, dest.open("xb") as out:
            shutil.copyfileobj(src, out)
    if file_version(dest) != tools.version_key(tag):
        raise UpdateError("EXE 版本与发行标签不一致。")


def download(stage, tag, asset, progress, stop):
    name, size, digest = asset
    url = f"{tools.RELEASES}/download/{tag}/{name}"
    sha, total = hashlib.sha256(), 0
    package = stage / "package.zip"
    req = urllib.request.Request(url, headers={"User-Agent": "MiFiPilot-Windows"})
    with urllib.request.urlopen(req, timeout=20) as response, package.open("xb") as out:
        final = urllib.parse.urlsplit(response.geturl())
        if final.scheme != "https" or final.hostname not in (
                "github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com"):
            raise UpdateError("下载地址异常，已停止更新。")
        while True:
            check_cancel(stop)
            block = response.read(128 * 1024)
            if not block:
                break
            total += len(block)
            if total > size:
                raise UpdateError("下载文件超过预期大小。")
            sha.update(block)
            out.write(block)
            progress("正在下载 " + tag, f"{total/1048576:.1f} / {size/1048576:.1f} MB", total * 100 / size)
    check_cancel(stop)
    if total != size or sha.hexdigest() != digest:
        raise UpdateError("文件大小或 SHA-256 校验失败，未安装。")
    progress("正在验证更新", "核对程序名称和版本…", 100)
    unpack(package, stage / EXE, tag)
    check_cancel(stop)


def start(executable, *args, stage=None):
    env = dict(os.environ, PYINSTALLER_RESET_ENVIRONMENT="1")
    env.pop(STAGE_VAR, None)
    if stage:
        env[STAGE_VAR] = stage.name
    return subprocess.Popen([str(executable), *args], cwd=str(executable.parent), env=env,
                            close_fds=True, creationflags=subprocess.CREATE_NO_WINDOW)


def valid_stage(name):
    return re.fullmatch(re.escape(PREFIX) + "[a-f0-9]{32}", name)


def cleanup(stage):
    # 限定到本程序本次生成的文件名，绝不递归清理目标目录。
    if not valid_stage(stage.name) or stage.is_symlink() or stage.resolve() != stage or not stage.is_dir():
        return
    for name in ("agent.exe", EXE, "package.zip", "request", "accepted", "ready"):
        try:
            (stage/name).unlink(missing_ok=True)
        except OSError:
            pass
    try:
        stage.rmdir()
    except OSError:
        pass


def notify_ready():
    name = os.environ.pop(STAGE_VAR, "")
    if not valid_stage(name):
        return
    stage = Path(sys.executable).resolve().parent / name
    if not stage.is_dir() or stage.resolve() != stage:
        return
    (stage/"ready").touch(exist_ok=False)
    def later():
        for _ in range(90):
            time.sleep(1)
            if not stage.exists():
                break
            if not (stage/"ready").exists():
                cleanup(stage)
                if not (stage/"agent.exe").exists():
                    break
    threading.Thread(target=later, daemon=True).start()


def make_stage(target):
    stage = target.parent / (PREFIX + uuid.uuid4().hex)
    stage.mkdir()
    return stage


def launch(quit_tray):
    target = Path(sys.executable).resolve()
    if not watch.is_frozen() or target.name.lower() != EXE.lower():
        raise UpdateError("原位更新仅适用于 Windows 发行版 MiFiPilot.exe。")
    try:
        stage = make_stage(target)
    except OSError:
        raise UpdateError("程序目录不可写，请检查文件夹权限后重试。")
    accepted = False
    try:
        agent = stage/"agent.exe"
        shutil.copyfile(target, agent)
        proc = start(agent, "--updater")
        while proc.poll() is None:
            if (stage/"request").exists():
                if watch._CYCLE_LOCK.acquire(timeout=1):
                    try:
                        (stage/"accepted").touch(exist_ok=False)
                        accepted = True
                        quit_tray()
                        return
                    finally:
                        watch._CYCLE_LOCK.release()
            time.sleep(.12)
    finally:
        if not accepted:
            cleanup(stage)


def active():
    k = ctypes.WinDLL("kernel32")
    k.OpenMutexW.argtypes = [wt.DWORD, wt.BOOL, wt.LPCWSTR]
    k.OpenMutexW.restype = wt.HANDLE
    k.CloseHandle.argtypes = [wt.HANDLE]
    for name in (r"Local\MiFiNetWatchTray", r"Local\MiFiNetWatchPanelWindow"):
        handle = k.OpenMutexW(0x100000, False, name)
        if handle:
            k.CloseHandle(handle)
            return True
    return False


def replace_retry(src, dst, timeout=12):
    end = time.monotonic() + timeout
    while True:
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if time.monotonic() >= end:
                raise
            time.sleep(.2)


def restart(target, stage):
    ready = stage/"ready"
    ready.unlink(missing_ok=True)
    proc = start(target, stage=stage)
    end = time.monotonic() + 45
    while time.monotonic() < end:
        if ready.exists():
            ready.unlink(missing_ok=True)
            return
        if proc.poll() is not None:
            break
        time.sleep(.15)
    raise UpdateError("新版托盘未能正常启动。")


def install(target, stage, progress):
    backup = stage/"previous.exe"
    replaced = False
    try:
        progress("正在安装", "备份当前程序，保留设置和历史记录…", 100)
        shutil.copyfile(target, backup)
        replace_retry(stage/EXE, target)
        replaced = True
        progress("正在重启", "等待新版托盘就绪…", 100)
        restart(target, stage)
    except Exception as exc:
        if replaced:
            try:
                replace_retry(backup, target)
            except OSError:
                raise UpdateError(f"程序仍被占用，无法自动回退。旧版备份保存在\n{backup}") from exc
        else:
            backup.unlink(missing_ok=True)
        if not active():
            start(target)
        raise UpdateError("更新未完成，已保留或恢复原程序。请检查目录权限和文件占用。") from exc
    try:
        backup.unlink(missing_ok=True)
    except OSError:
        pass


def previous_installation():
    """仅识别正在运行的本程序或同一用户注册的标准自启路径。"""
    import winreg
    user = ctypes.WinDLL("user32")
    k = ctypes.WinDLL("kernel32")
    user.FindWindowW.argtypes = [wt.LPCWSTR, wt.LPCWSTR]
    user.FindWindowW.restype = wt.HWND
    user.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
    k.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    k.OpenProcess.restype = wt.HANDLE
    k.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
    k.CloseHandle.argtypes = [wt.HANDLE]
    h = user.FindWindowW("MiFiNetWatchTrayClass", "MiFiNetWatchTrayWindow")
    paths = []
    if h:
        pid = wt.DWORD()
        user.GetWindowThreadProcessId(h, ctypes.byref(pid))
        handle = k.OpenProcess(0x1000, False, pid)
        if handle:
            try:
                buf = ctypes.create_unicode_buffer(32768)
                n = wt.DWORD(len(buf))
                if k.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(n)):
                    paths.append(Path(buf.value))
            finally:
                k.CloseHandle(handle)
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, watch.AUTOSTART_KEY) as reg:
            paths.append(Path(winreg.QueryValueEx(reg, watch.AUTOSTART_NAME)[0].strip('"')))
    except (OSError, AttributeError):
        pass
    for p in paths:
        if p.name.lower() == EXE.lower() and p.is_file():
            return p.resolve()
    return None


def transition(target, stage, legacy, progress, cancel):
    if legacy:
        while active():
            progress("等待原版退出", "请右键旧版托盘选择「退出程序」，随后会自动安装。", 100)
            if cancel.wait(.4):
                raise Cancelled()
    else:
        progress("准备安装", "等待当前检测结束，正在关闭托盘和面板…", 100)
        if not active():
            raise UpdateError("原程序已经退出。请重新启动后检查更新。")
        (stage/"request").touch(exist_ok=False)
        end = time.monotonic() + 150
        while not (stage/"accepted").exists():
            if time.monotonic() >= end or not active():
                if (stage/"accepted").exists():
                    break
                raise UpdateError("原程序没有响应更新请求，请重新启动后再试。")
            time.sleep(.15)
    end = time.monotonic() + 25
    while active():
        if time.monotonic() > end:
            raise UpdateError("旧窗口尚未退出，未替换程序。请退出后重新启动。")
        time.sleep(.15)
    install(target, stage, progress)


def run_window(legacy=False):
    import tkinter as tk
    from tkinter import filedialog, ttk
    from watch_ui import _enable_dpi_awareness
    _enable_dpi_awareness()
    here = Path(sys.executable).resolve()
    root = tk.Tk()
    root.withdraw()
    root.title("MiFiPilot 随航 · 软件更新")
    root.resizable(False, False)
    root.configure(bg="white")
    try:
        root.iconbitmap(str(watch.RESOURCE_DIR/"shortcut.ico"))
    except tk.TclError:
        pass
    if legacy:
        target = previous_installation()
        if not target:
            selected = filedialog.askopenfilename(parent=root, title="选择原目录中的 MiFiPilot.exe",
                                                 filetypes=[("MiFiPilot", "MiFiPilot.exe")])
            if not selected:
                root.destroy()
                return
            target = Path(selected).resolve()
        stage = None
    else:
        stage = here.parent
        if here.name != "agent.exe" or not valid_stage(stage.name):
            root.destroy()
            return
        target = stage.parent/EXE
    messages = queue.Queue()
    stop = threading.Event()
    answer = threading.Event()
    scale = max(1, root.winfo_fpixels("1i")/96)
    width = int(410*scale)
    pad = int(26*scale)
    body = tk.Frame(root, bg="white")
    body.pack(padx=pad, pady=pad)
    def label(text, size, color, weight="normal"):
        x = tk.Label(body, text=text, bg="white", fg=color, font=("Microsoft YaHei UI", size, weight),
                     justify="left", anchor="w", wraplength=width)
        x.pack(fill="x", pady=3)
        return x
    label("MiFiPilot  随航    /    软件更新", 10, "#1261c9", "bold")
    headline = label("正在检查更新…", 16, "#112743", "bold")
    detail = label("正在读取发行版本信息", 10, "#485d78")
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure("Update.Horizontal.TProgressbar", troughcolor="#e6eef9", background="#1469de",
                    lightcolor="#1469de", darkcolor="#1469de", borderwidth=0, thickness=int(9*scale))
    bar = ttk.Progressbar(body, style="Update.Horizontal.TProgressbar", length=width, mode="indeterminate")
    bar.pack(fill="x", pady=int(16*scale))
    bar.start(15)
    foot = tk.Frame(body, bg="white")
    foot.pack(fill="x")
    percent = tk.Label(foot, text="", bg="white", fg="#1261c9", font=("Segoe UI", 11, "bold"))
    percent.pack(side="left")
    phase = "checking"
    def close():
        if phase == "install":
            return
        if phase == "done":
            root.destroy()
            return
        stop.set()
        answer.set()
        ok.pack_forget()
        cancel.configure(text="正在取消…", state="disabled")
    def approve():
        ok.pack_forget()
        answer.set()
    def button(text, command, bg, fg):
        return tk.Button(foot, text=text, command=command, bg=bg, fg=fg, relief="flat", bd=0,
                         font=("Microsoft YaHei UI",10), padx=16, pady=6, cursor="hand2")
    ok = button("安装并重启" if legacy else "下载并更新", approve, "#1469de", "white")
    cancel = button("取消", close, "#eef3f9", "#263f5c")
    cancel.pack(side="right")
    root.protocol("WM_DELETE_WINDOW", close)
    def send(kind, title="", text="", value=0):
        messages.put((kind,title,text,value))
    def work():
        nonlocal stage
        try:
            if target.name.lower()!=EXE.lower() or target == here:
                raise UpdateError("请选择旧版 MiFiPilot.exe。")
            current = file_version(target)
            if legacy:
                tag, asset = "v"+tools.VERSION, None
            else:
                tag, asset = select_asset(tools.fetch_releases())
            check_cancel(stop)
            old = ".".join(map(str, current[:3]))
            if tools.version_key(tag) <= current:
                send("done", "已是最新版本", f"当前版本 v{old}，暂无更新的 Windows 正式版。")
                return
            size = "" if legacy else f"   ·   {asset[1]/1048576:.1f} MB"
            send("offer", f"v{old}   →   {tag}{size}", f"更新后自动重启，保留设置与历史记录。\n{target}")
            answer.wait()
            check_cancel(stop)
            if legacy:
                stage = make_stage(target)
                shutil.copyfile(here,stage/EXE)
                if file_version(stage/EXE) != tools.version_key(tag):
                    raise UpdateError("升级助手版本不匹配。")
            else:
                send("download", "正在连接 GitHub", "等待下载…")
                download(stage, tag, asset, lambda *a: send("download",*a),stop)
            check_cancel(stop)
            def progress(title, text, value):
                send("waiting" if title=="等待原版退出" else "install",title,text,value)
            transition(target,stage,legacy,progress,stop)
            send("success","更新完成",f"MiFiPilot {tag} 已重新启动，可从托盘打开。",100)
        except Cancelled:
            send("cancel")
        except UpdateError as exc:
            send("done","未完成更新",str(exc))
        except PermissionError:
            send("done","无法写入安装目录","请检查原目录权限和程序占用情况。")
        except (zipfile.BadZipFile, ValueError):
            send("done","校验失败","发行信息或更新包格式异常，未安装。")
        except Exception:
            send("done","更新未完成","请检查 GitHub 连接、磁盘空间和安装目录权限后重试。")
        finally:
            if legacy and stage:
                cleanup(stage)

    def poll():
        nonlocal phase
        while not messages.empty():
            phase, title, text, value = messages.get()
            if phase=="cancel":
                root.destroy()
                return
            bar.stop()
            bar.configure(mode="determinate", value=value)
            headline.configure(text=title)
            detail.configure(text=text)
            percent.configure(text=f"{value:.0f}%" if phase=="download" else "")
            if phase=="offer":
                ok.pack(side="right", padx=(0,10))
            elif phase in ("install","success"):
                cancel.configure(text="完成" if phase=="success" else "安装中…",state="disabled")
            elif phase=="done":
                ok.pack_forget()
                cancel.configure(text="关闭",state="normal")
            if phase in ("done", "offer", "success"):
                root.update_idletasks()
                root.geometry(f"+{max(0,(root.winfo_screenwidth()-root.winfo_reqwidth())//2)}+{max(0,(root.winfo_screenheight()-root.winfo_reqheight())//2)}")
            if phase=="success":
                root.after(1600,root.destroy)
                return
        root.after(60,poll)
    root.update_idletasks()
    root.geometry(f"+{max(0,(root.winfo_screenwidth()-root.winfo_reqwidth())//2)}+{max(0,(root.winfo_screenheight()-root.winfo_reqheight())//2)}")
    root.deiconify()
    root.lift()
    threading.Thread(target=work,daemon=True).start()
    root.after(50,poll)
    root.mainloop()
