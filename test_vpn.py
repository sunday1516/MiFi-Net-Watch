import socket
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch, MagicMock
import watch as w
import watch_ui as ui

TUN = (socket.AF_INET, 45)
WIFI = (socket.AF_INET, 8)
CN = dict(source='ip-api.com', countryCode='CN', ip='203.0.113.9',
          desc='中国移动', cls='mobile', known=True, interface=WIFI)


class VpnTests(unittest.TestCase):
    def setUp(self):
        mock = patch.object(w, '_vpn_interfaces', return_value=[TUN])
        self.ifaces = mock.start()
        self.addCleanup(mock.stop)

    def test_direct_and_split(self):
        self.assertIsNone(w.detect_vpn([CN]))
        self.assertIsNone(w.detect_vpn([dict(CN, interface=None)]))
        self.ifaces.return_value = []
        self.assertIsNone(w.detect_vpn([CN]))

    def test_tun_cn(self):
        self.assertTrue(w.detect_vpn([dict(CN, interface=TUN)]))

    def test_ipv6(self):
        self.ifaces.return_value = [(socket.AF_INET6, 8)]
        self.assertIsNone(w.detect_vpn([CN]))
        self.assertTrue(w.detect_vpn([dict(CN, interface=(socket.AF_INET6, 8))]))

    def test_mixed(self):
        v = w.detect_vpn([CN, dict(CN, source='pconline', interface=TUN, ip='203.0.113.10')])
        self.assertEqual(v['ip'], '203.0.113.10')
        self.assertIn('分流', str(v['reasons']))

    def test_old_signals(self):
        self.ifaces.return_value = []
        for fields in (dict(proxy=True), dict(hosting=True), dict(countryCode="US")):
            self.assertTrue(w.detect_vpn([dict(CN, **fields)]))
        self.assertIsNone(w.detect_vpn([]))

    def test_switch_guard(self):
        with patch.object(w,'lock_target_spec',return_value=dict(enabled=True, cls='telecom')), \
             patch.object(w,'device_available',return_value=True), \
             patch.object(w,'device_info',return_value={}), patch.object(w,'report'), \
             patch.object(w,'switch_to_target',side_effect=AssertionError), \
             patch.object(w,'collect',return_value=[dict(CN,interface=TUN)]):
            self.assertEqual(w.run_check(auto_switch=True)['action'],'vpn')

    def test_proxy_and_pac(self):
        self.ifaces.return_value = []
        for registry, expected in [
            ({'ProxyEnable':1, 'ProxyServer':'fixture'},'系统代理已启用'),
            ({'ProxyEnable':0, 'ProxyServer':'fixture'},''),
            ({'AutoConfigURL':'fixture'},'已配置 PAC'),
            ({},'')]:
            with patch.object(w.winreg,'OpenKey'), \
                 patch.object(w.winreg,'QueryValueEx',side_effect=lambda key,name:(registry.get(name),1)), \
                 patch.object(w,'http_get',side_effect=AssertionError):
                self.assertEqual(w.local_network_status(), expected)
                self.assertIsNone(w.detect_vpn([CN]))

    def test_names(self):
        self.assertTrue(w._looks_like_vpn('Office', 'WAN Miniport (IKEv2)', 23))
        self.assertTrue(w._looks_like_vpn('Mihomo', 'Wintun', 53))
        self.assertFalse(w._looks_like_vpn('vEthernet', 'Hyper-V', 53))

    def test_collect(self):
        def http(url, timeout, *, route):
            route["interface"] = TUN
            if 'ip-api.com' in url:
                return json.dumps(dict(status='success',countryCode='CN',isp='中国移动',query=CN['ip'])).encode()
            return json.dumps(dict(ip=CN['ip'],addr='中国移动')).encode()
        with patch.object(w,'_proxy_config',return_value=('', False)), patch.object(w,'http_get',side_effect=http):
            self.assertEqual(w.current_verdict()['cls'],'vpn')

    def test_banner_changes(self):
        panel=SimpleNamespace(exit_caption=MagicMock(),banners=MagicMock(),vpn_bar=MagicMock())
        label=MagicMock()
        panel._bar_labels={panel.vpn_bar:label}
        for status, locked in [('VPN 网卡在线',False),('系统代理已启用',False),('系统代理已启用',True),('',False)]:
            ui.PanelApp._update_banners(panel,dict(local_network=status,lock_enabled=locked),CN,False,False)
            text=panel.exit_caption.configure.call_args.kwargs['text']
            self.assertEqual(text, (status+'  |  ' if status else '')+'上次检测的公网出口')
            if status:
                self.assertEqual('立即检测' in label.configure.call_args.kwargs['text'],not locked)

    def test_route_missing(self):
        self.assertIsNone(w._query_interface(object()))


if __name__ == '__main__':
    unittest.main()
