import hashlib
import io
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import ip_risk
import updater as u


class Response(io.BytesIO):
    def geturl(self):
        return "https://release-assets.githubusercontent.com/sample"


class UpdateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.target = self.root/u.EXE
        self.target.write_bytes(b"original")
        self.stage = u.make_stage(self.target)
        self.stop = threading.Event()
        self.name = "MiFiPilot-v1.5.0-Windows.zip"
        self.tag = "v1.5.0"
        bio = io.BytesIO()
        with zipfile.ZipFile(bio,"w") as z:
            z.writestr(self.name[:-4]+"/MiFiPilot.exe",b"replacement")
            z.writestr("../settings.json",b"unexpected")
        self.data = bio.getvalue()
        self.asset = self.name,len(self.data),hashlib.sha256(self.data).hexdigest()
        self.progress = []

    def run_download(self, version=(1,5,0,0), data=None):
        with patch.object(u.urllib.request,"urlopen",return_value=Response(self.data if data is None else data)), \
             patch.object(u,"file_version",return_value=version):
            u.download(self.stage,self.tag,self.asset,lambda *x:self.progress.append(x),self.stop)

    def test_selection(self):
        a = dict(name=self.name,size=len(self.data),digest="sha256:"+self.asset[-1])
        r = dict(tag_name=self.tag,assets=[dict(name="MiFiPilot-v1.5.0-Setup.exe"),a])
        self.assertEqual(u.select_asset([r]),(self.tag,self.asset))
        a.pop("digest")
        with self.assertRaises(u.UpdateError):
            u.select_asset([r])

    def test_no_downgrade(self):
        r = dict(tag_name="v1.3.0",assets=[dict(name="MiFiPilot-v1.3.0-Windows.zip")])
        self.assertIsNone(u.select_asset([r])[1])

    def test_hash_rejection(self):
        with self.assertRaises(u.UpdateError):
            self.run_download(data=b"x"*len(self.data))
        self.assertFalse((self.stage/u.EXE).exists())

    def test_incomplete(self):
        with self.assertRaises(u.UpdateError):
            self.run_download(data=self.data[:-1])

    def test_file_version(self):
        with self.assertRaises(u.UpdateError):
            self.run_download(version=(1,3,0,0))

    def test_cancel(self):
        self.stop.set()
        with self.assertRaises(u.Cancelled):
            self.run_download()

    def test_preserve(self):
        settings = self.root/"settings.json"
        settings.write_bytes(b"preserve")
        self.run_download()
        with patch.object(u,"restart") as restart:
            u.install(self.target,self.stage,lambda *x:None)
            restart.assert_called_once_with(self.target,self.stage)
        self.assertEqual(self.target.read_bytes(),b"replacement")
        self.assertEqual(settings.read_bytes(),b"preserve")
        self.assertEqual(self.progress[0][2],100)

    def test_rollback(self):
        self.run_download()
        with patch.object(u,"restart",side_effect=OSError()), patch.object(u,"active",return_value=False), \
             patch.object(u,"start") as launch, self.assertRaises(u.UpdateError):
            u.install(self.target,self.stage,lambda *x:None)
        self.assertEqual(self.target.read_bytes(),b"original")
        launch.assert_called_once_with(self.target)

    def test_unexpected_archive(self):
        f = self.stage/"test.zip"
        with zipfile.ZipFile(f,"w") as z:
            z.writestr("../MiFiPilot.exe",b"x")
        with self.assertRaises(u.UpdateError):
            u.unpack(f,self.stage/u.EXE,self.tag)

    def test_handoff(self):
        def mark(*_):
            (self.stage/"accepted").touch()
        with patch.object(u,"active",side_effect=[True,True,False]),patch.object(u.time,"sleep",side_effect=mark), \
             patch.object(u,"install") as install:
            u.transition(self.target,self.stage,False,lambda *a:None,self.stop)
            install.assert_called_once()


class RiskTests(unittest.TestCase):
    def test_invalid(self):
        for address in ["127.0.0.1","192.168.0.1","::1","fe80::1","8.8.8.8/24","not a real IP"]:
            with patch.object(ip_risk.urllib.request,"urlopen") as http, self.assertRaises(ip_risk.Unavailable):
                ip_risk.query(address)
            http.assert_not_called()

    def test_zero(self):
        with patch.object(ip_risk.urllib.request,"urlopen",return_value=Response(
                b'{"status":"ok","8.8.8.8":{"detections":{"risk":0,"vpn":true}}}')) as get:
            self.assertEqual(ip_risk.query(),("8.8.8.8",0,["VPN"]))
            self.assertEqual(get.call_args.args[0].full_url,"https://proxycheck.io/v3/")

    def test_mismatch(self):
        with self.assertRaises(ip_risk.Unavailable):
            ip_risk.parse({"status":"ok","8.8.8.8":{"detections":{"risk":12}}},"1.1.1.1")

    def test_unavailable(self):
        for score in (None,"24",-1,101,True):
            with self.assertRaises(ip_risk.Unavailable):
                ip_risk.parse({"status":"ok","8.8.8.8":{"detections":{"risk":score}}})

    def test_ipv6(self):
        ip = "2606:4700:4700::1111"
        self.assertEqual(ip_risk.parse({"status":"warning",ip:{"detections":{"risk":88,"tor":True}}},ip),
                         (ip,88,["Tor"]))
