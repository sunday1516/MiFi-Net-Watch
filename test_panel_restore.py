"""Run manually on Windows. Exercise a real Tk window with isolated state and no network."""
import os
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import watch
import watch_ui as ui
import tray


def smoke():
    ui._enable_dpi_awareness()
    root = ui.tk.Tk()
    root.attributes("-alpha", 0.0)
    errors = []
    def fail(exc, value, tb):
        errors.append(str(value) or repr(exc))
        root.quit()
    root.report_callback_exception = fail
    elapsed = []
    frames = []
    start = time.perf_counter()

    def cards(widget):
        for child in widget.winfo_children():
            if isinstance(child, ui.Card) and child.winfo_viewable():
                yield child
            yield from cards(child)

    def geometry():
        visible = list(cards(panel._tabs[panel._active_tab]))
        assert visible, "page is still empty"
        result = {}
        for c in visible:
            size = c.winfo_width(), c.winfo_height()
            assert c._painted_size == size, (c, c._painted_size, size)
            assert size[1] >= c.body.winfo_reqheight() + 2 * ui.sp(c._pad), c
            result[c] = size
        return result

    def check_stable():
        assert geometry() == frames[-1], "cards resized after reveal"
        if len(frames) == 1:
            root.iconify()
        elif len(frames) == 2:
            panel._hide()
        else:
            panel.close()
            return
        root.after(300, wake)

    # Keep the real window invisible while testing the exact point of reveal.
    attributes = root.attributes
    def intercept(*args):
        if args == ("-alpha",):
            return 1.0
        if args == ("-alpha", 1.0):
            assert not root._presenting
            elapsed.append(round((time.perf_counter()-start)*1000, 1))
            frames.append(geometry())
            root.after(600, check_stable)
            return
        return attributes(*args)

    def wake():
        nonlocal start
        assert root.state() == "withdrawn", root.state()
        assert not panel._visible.is_set()
        start = time.perf_counter()
        tray.open_panel()
        tray.open_panel()

    root.attributes = intercept
    panel = ui.PanelApp(root, managed=True)
    root.after(10000, root.quit)
    root.mainloop()
    print("first frame and two restores (ms)", elapsed, "errors", errors)
    assert not errors and len(frames) == 3
    assert frames[0] == frames[1] == frames[2]
    assert panel._closing


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder, \
         patch.object(watch, "PANEL_SHOW", f"Local\\MiFiTest-{os.getpid()}"), \
         patch.object(watch, "PANEL_TITLE", "MiFi panel test"), \
         patch.object(ui, "WINDOW_TITLE", "MiFi panel test"), \
         patch.object(ui, "UI_PREFS_FILE", Path(folder)/"ui_prefs.json"), \
         patch.object(ui, "watcher_alive", return_value=True), \
         patch.object(ui, "build_state", return_value={
             "state": {}, "watcher_alive": True, "device": {"snet": "测试卡"},
             "device_live": True, "settings": {}, "lock": {"key": "mobile"},
             "local_network": "系统代理已启用", "lock_enabled": False,
         }), \
         patch.object(watch, "launch_detached", side_effect=AssertionError("unexpected process")), \
         patch.object(watch, "append_log", side_effect=AssertionError("unexpected log")):
        smoke()
