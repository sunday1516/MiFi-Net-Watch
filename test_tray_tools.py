import ctypes
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import tray
import tray_tools as tools
import watch


def release(tag, file="mifi-net-watch-v9.0.0-windows.zip", **kw):
    return dict(tag_name=tag, assets=[dict(name=file)], **kw)


class SupportTests(unittest.TestCase):
    def test_upgrade_autostart(self):
        new = r"C:\Program Files\MiFiPilot\MiFiPilot.exe"
        old = str(Path(new).with_name("MiFiNetWatch.exe"))
        with patch.object(watch, "is_frozen", return_value=True), \
             patch.object(watch.sys, "executable", new), patch.object(watch.winreg, "OpenKey"), \
             patch.object(watch.winreg, "QueryValueEx") as read, patch.object(watch.winreg, "SetValueEx") as write:
            for value in (old, f'"{old}"', "", old + " --custom", r"C:\Other\MiFiNetWatch.exe", new, None):
                write.reset_mock()
                read.side_effect = FileNotFoundError if value is None else None
                read.return_value = value, watch.winreg.REG_SZ
                watch.migrate_legacy_autostart()
                if value in (old, f'"{old}"'):
                    self.assertEqual(write.call_args.args[-1], f'"{new}"')
                else:
                    write.assert_not_called()

    def test_brand_update(self):
        self.assertEqual(tools.VERSION, "1.3.0")
        self.assertEqual(tools.latest_windows([release("v1.3.0", "MiFiPilot-v1.3.0-Windows.zip")]), "v1.3.0")

    def test_privacy(self):
        with tempfile.TemporaryDirectory() as folder, patch.object(watch, "local_network_status", return_value="VPN 网卡在线"):
            base = Path(folder)
            tokens = ["203.0.113.101", "2001:db8::1234", "11:22:33:44:55:66", "测试市", "secret-user",
                      "89860000123456789123", "secret-token", "secret-game.exe", "private.example"]
            private = " ".join(tokens)
            stamp = "2026-01-01 11:22:33"
            def write(name, data):
                (base / name).write_text(json.dumps(data, ensure_ascii=False), "utf-8")
            write("settings.json", dict(lock_enabled=True, game_processes=tokens, game_detected=tokens,
                                        interval_min=10, manual_target=private, lock_target="mobile"))
            write("state.json", dict(status="vpn", time=stamp, desc=private, ip=tokens[0],
                                     device=dict(iccid=tokens[5]), vpn=dict(reasons=["检测到活动虚拟网卡"+private])))
            write("metrics.json", dict(device=dict(iccid=tokens[5], battery=75, temp=33, clients=tokens),
                                       events=[dict(kind="warn", detail=private, t=stamp)],
                                       latency=[dict(t=stamp, net_ms=15, target=tokens[0])]*35))
            trace = 'File "C:\\Users\\secret-user\\watch.py", line 212, in check | OSError: [WinError 5] '+private
            (base/"watch.log").write_text(f"{stamp} [出口] 中国移动 | ip={private} | action=ok\n"
                                          f"{stamp} [ERROR] ui render: {trace}\n{private}\n", "utf-8")
            (base/"ui-error.log").write_text(trace, "utf-8")
            (base/"random.log").write_text(private, "utf-8")
            out = base/"test.zip"
            with patch.object(tools.urllib.request,"urlopen",side_effect=AssertionError("unexpected request")):
                tools.export_feedback(out, base)
            with zipfile.ZipFile(out) as z:
                self.assertIsNone(z.testzip())
                self.assertEqual(len(z.namelist()), 5)
                texts = "\n".join(z.read(n).decode() for n in z.namelist())
                for token in tokens:
                    self.assertNotIn(token, texts)
                for item in ("watch.py:212", "OSError", "ui render", stamp, "中国移动", "活动虚拟网卡"):
                    self.assertIn(item, texts)
                self.assertEqual(len(json.loads(z.read("metrics-summary.json"))["latency"]),30)
                self.assertEqual(json.loads(z.read("diagnostics.json"))["settings"]["lock_enabled"],True)
            self.assertIn(private,(base/"watch.log").read_text("utf-8"))

    def test_empty_and_corrupt(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            (base/"metrics.json").write_text("[]")
            (base/"state.json").write_text("{")
            info = json.loads(tools.diagnostic_files(base)["diagnostics.json"])
            self.assertEqual(info["inputs"]["watch.log"],"missing")
            self.assertEqual(info["inputs"]["state.json"],"unreadable")
            self.assertEqual(info["inputs"]["metrics.json"],"unreadable")
            with self.assertRaises(ValueError):
                tools.export_feedback(base/"state.json",base)
            self.assertEqual((base/"state.json").read_text(),"{")

    def test_cancel_and_dialog_layout(self):
        dialog = MagicMock()
        dialog.CommDlgExtendedError.return_value = 0
        def cancel(arg):
            f=arg._obj
            self.assertEqual(f.lStructSize, 152 if ctypes.sizeof(ctypes.c_void_p)==8 else 88)
            self.assertTrue(f.lpstrFile.endswith(".zip"))
            self.assertTrue(f.Flags & 2)
            return 0
        dialog.GetSaveFileNameW.side_effect=cancel
        with patch("ctypes.WinDLL",return_value=dialog),patch.object(tools,"export_feedback") as export:
            tray._feedback()
            export.assert_not_called()

    def test_atomic_write_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            out=Path(folder)/"report.zip"
            out.write_bytes(b"old")
            with patch.object(tools.os,"replace",side_effect=PermissionError()),self.assertRaises(PermissionError):
                tools.export_feedback(out, folder)
            self.assertEqual(out.read_bytes(),b"old")
            self.assertEqual(list(out.parent.iterdir()),[out])

    def test_version_sort(self):
        self.assertEqual(tools.version_key("1.2.6.0"),tools.version_key("v1.2.6"))
        self.assertGreater(tools.version_key("v1.2.10"),tools.version_key("1.2.7"))
        self.assertEqual(tools.latest_windows([release("v2.0.0","MiFiNetWatch-android-2.0.0.apk"),
            release("v3.1.0",prerelease=True),release("v4.1.1",draft=True),release("v5.1.0-rc"),
            release("v6.1.0/redirect"),release("v1.2.10"),release("v1.2.9","mifi-v1.2.9-all.zip")]),"v1.2.10")
        with self.assertRaises(ValueError):
            tools.latest_windows([release("v3.1.0","app.apk")])

    def test_no_unrequested_open(self):
        with patch.object(tray.user32, "MessageBoxW",return_value=7), patch.object(tray.os, "startfile") as start:
            for response in ["v1.2.0","v1.3.0","v1.3.1"]:
                with patch.object(tools,"check_update",return_value=response):
                    tray._update()
            with patch.object(tools,"check_update",side_effect=TimeoutError()):
                tray._update()
            start.assert_not_called()

    def test_update_link(self):
        with patch.object(tray.user32,"MessageBoxW",return_value=6),patch.object(tray.os,"startfile") as start, \
             patch.object(tools.urllib.request,"urlopen") as get:
            get.return_value.__enter__.return_value.read.return_value=json.dumps([release("v1.3.1")]).encode()
            tray._update()
            start.assert_called_once_with(tools.RELEASES+"/tag/v1.3.1")
            self.assertEqual(get.call_args.args[0].full_url,tools.API)

    def test_launch_merge(self):
        with patch.object(tray,"_last_open",-1), patch.object(tray,"_panel_process",None), \
             patch.object(watch,"wake_panel",return_value=False) as wake, \
             patch.object(watch,"launch_detached") as launch, patch.object(tray.time,"monotonic",side_effect=[1,1.1,1.2,1.5,3]):
            launch.return_value.poll.return_value=None
            for i in range(4):
                tray.open_panel()
            wake.return_value=True
            tray.open_panel()
            self.assertEqual(wake.call_count,3)
            launch.assert_called_once()

    def test_menu_dispatch(self):
        for cmd in (11,12):
            with patch.object(tray,"user32") as api, patch.object(tray,"_start_tool") as start, \
                 patch.object(watch,"get_autostart",return_value=False):
                api.TrackPopupMenu.return_value=cmd
                tray._popup_menu()
                labels={args.args[2]:args.args[3] for args in api.AppendMenuW.call_args_list}
                self.assertIn("反馈包",labels[11])
                self.assertIn("检查更新",labels[12])
                start.assert_called_once_with(cmd)


if __name__ == "__main__":
    unittest.main()
