"""回归测试只用本机模拟数据，不请求公网，不修改系统设置。"""
import unittest
from unittest.mock import patch, MagicMock
import app
import tray
import updater
import watch as w
import watch_ui as ui


class Startup(unittest.TestCase):
    def test_names_do_not_select_legacy_setup(self):
        with patch.object(app.sys, "frozen", True, create=True), \
                patch.object(updater, "run_window") as setup, patch.object(tray, "main",return_value=0) as normal:
            for name in ["MiFiPilot.exe","MiFiPilot-v1.4.1-Setup.exe","MiFiPilot (1).exe"]:
                with patch.object(app.sys,"argv",[name]), patch.object(app.sys,"executable",name):
                    self.assertEqual(app.main(),0)
            setup.assert_not_called()
            self.assertEqual(normal.call_count,3)
            with patch.object(app.sys,"argv",["agent.exe","--updater"]):
                app.main()
            setup.assert_called_once_with(legacy=False)


class SystemProxyTests(unittest.TestCase):
    def setUp(self):
        for key, obj, attr, kw in (
            ("config", w, "_proxy_config", dict(return_value=("127.0.0.1:12345",False))),
            ("direct",w, "http_get",dict(side_effect=AssertionError("direct network request"))),
            ("bypass",w.urllib.request, "proxy_bypass_registry",dict(return_value=False)),
            ("https",w.http.client, "HTTPSConnection",{}),
            ("switch",w, "switch_to_target",dict(side_effect=AssertionError("unexpected switch"))),
            ("spec",w, "lock_target_spec",dict(return_value=dict(enabled=True,cls="telecom"))),
            ("available",w,"device_available",dict(return_value=True)),
            ("dev",w,"device_info",dict(return_value={"carrier":"中国移动"})),
            ("report",w,"report",{}),
        ):
            m = patch.object(obj,attr,**kw)
            setattr(self,key,m.start())
            self.addCleanup(m.stop)
        self.response = self.https.return_value.getresponse.return_value
        self.response.status = 200
        self.response.read.return_value = b"8.8.8.8"

    def check(self):
        result = w.run_check(auto_switch=True)
        self.switch.assert_not_called()
        self.direct.assert_not_called()
        self.assertEqual(result["device"]["carrier"],"中国移动")
        return result["verdict"]

    def test_system_proxy_only(self):
        v = self.check()
        self.assertEqual(v["carrier"],"VPN/代理出口")
        self.assertEqual(v["ip"],"8.8.8.8")
        self.assertEqual(v["vpn"]["system_proxy"],"verified")
        self.assertEqual(tray._icon_cls(v),"vpn")
        self.https.return_value.set_tunnel.assert_called_once_with("api.ipify.org",443)
        self.assertNotIn("127.0.0.1",str(v))

    def test_protocol_map(self):
        self.config.return_value = ("http=localhost:1000; https=localhost:2000;", False)
        self.check()
        self.assertEqual(self.https.call_args.args, ("localhost",2000))

    def test_domestic_fallback_over_proxy(self):
        self.response.read.side_effect = [b"incomplete", "当前 IP：1.1.1.1 来自于：中国移动".encode()]
        v = self.check()
        self.assertEqual(v["carrier"],"VPN/代理出口")
        self.assertEqual(v["ip"],"1.1.1.1")
        self.https.return_value.set_tunnel.assert_called_with("myip.ipip.net",443)

    def assert_pending(self):
        v = self.check()
        self.assertEqual(v["carrier"],"系统代理未验证")
        self.assertFalse(v["ip"])
        self.assertEqual(tray._icon_cls(v),"unknown")
        self.assertIn("未验证",tray._tip_text(v,""))
        self.assertNotIn("private",str(v))

    def test_proxy_offline(self):
        self.https.side_effect=OSError("private")
        self.assert_pending()

    def test_bypass(self):
        self.bypass.return_value=True
        self.assert_pending()
        self.https.assert_not_called()

    def test_untrusted_response(self):
        self.response.read.return_value = b"127.0.0.1"
        self.assert_pending()

    def test_unsupported_proxy(self):
        for proxy in ("http://user:private@example.invalid:1000","socks=localhost:1080","bad:999999"):
            self.config.return_value=(proxy,False)
            self.assert_pending()
        self.https.assert_not_called()

    def test_toggle(self):
        local="系统代理已启用"
        self.assertTrue(ui._proxy_changed(local, {"cls":"mobile"}))
        proxy=self.check()
        self.assertFalse(ui._proxy_changed(local,proxy))
        self.assertTrue(ui._proxy_changed("",proxy))
        self.assertFalse(ui._proxy_changed("",{"cls":"mobile"}))
