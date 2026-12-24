#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""统一入口（单文件 exe 与源码共用）。

  MiFiPilot.exe              启动托盘程序（默认）
  MiFiPilot.exe --panel      启动独立状态窗口（托盘打开窗口时自动调用，带 --managed）
  MiFiPilot.exe --panel --managed
源码运行（python app.py）等价于 python tray.py / python watch_ui.py。
"""
from __future__ import annotations

import sys
from datetime import datetime


def _log_error(tag: str, exc_text: str) -> None:
    try:
        import watch

        watch.append_log(
            datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            + f" [ERROR] {tag}: "
            + exc_text.replace("\n", " | ")
        )
    except Exception:
        pass


def main() -> int:
    args = list(sys.argv[1:])
    if getattr(sys, "frozen", False):
        from pathlib import Path
        setup = Path(sys.executable).name.lower().endswith("-setup.exe")
        if setup or args == ["--updater"]:
            import updater
            updater.run_window(legacy=setup)
            return 0
    if "--panel" in args:
        rest = [a for a in args if a != "--panel"]
        sys.argv = [sys.argv[0]] + rest
        import watch_ui

        watch_ui.main()
        return 0
    if "--watch" in args:
        args = [a for a in args if a != "--watch"]
    sys.argv = [sys.argv[0]] + args
    import tray

    return tray.main() or 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception:
        import traceback

        _log_error("app", traceback.format_exc())
        sys.exit(0)
