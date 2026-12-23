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
    panel = ui.PanelApp(root, managed=True)
    elapsed = []
    start = None

    def restored(event):
        nonlocal start
        if start is None or event.widget is not root:
            return
        elapsed.append(round((time.perf_counter()-start)*1000, 1))
        start = None
        if len(elapsed) == 1:
            root.after(500, panel._hide)
            root.after(800, wake)
        else:
            root.after(250, panel.close)

    def wake():
        nonlocal start
        assert root.state() == "withdrawn", root.state()
        assert not panel._visible.is_set()
        start = time.perf_counter()
        tray.open_panel()
        tray.open_panel()

    root.bind("<Map>", restored, add="+")
    root.after(800, root.iconify)
    root.after(1300, wake)
    root.after(6000, root.quit)
    root.mainloop()
    print("restore event to window map (ms)", elapsed, "errors", errors)
    assert not errors and len(elapsed) == 2
    assert panel._closing


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder, \
         patch.object(watch, "PANEL_SHOW", f"Local\\MiFiTest-{os.getpid()}"), \
         patch.object(watch, "PANEL_TITLE", "MiFi panel test"), \
         patch.object(ui, "WINDOW_TITLE", "MiFi panel test"), \
         patch.object(ui, "UI_PREFS_FILE", Path(folder)/"ui_prefs.json"), \
         patch.object(ui, "watcher_alive", return_value=True), \
         patch.object(ui, "build_state", return_value=None), \
         patch.object(watch, "launch_detached", side_effect=AssertionError("unexpected process")), \
         patch.object(watch, "append_log", side_effect=AssertionError("unexpected log")):
        smoke()
