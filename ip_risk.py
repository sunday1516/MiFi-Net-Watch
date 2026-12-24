"""用户手动发起的 ProxyCheck v3 风险查询。结果只用于本次展示。"""
import ipaddress
import json
import urllib.error
import urllib.request


class Unavailable(Exception):
    pass


def public_ip(value):
    try:
        ip = ipaddress.ip_address(str(value))
        if ip.is_global and not ip.is_multicast and "%" not in str(ip):
            return str(ip)
    except ValueError:
        pass
    return ""


def parse(data, target=""):
    if not isinstance(data, dict) or data.get("status") not in ("ok","warning"):
        raise Unavailable("服务暂不可用或已达到查询限额，请稍后重试。")
    matches = [(public_ip(k), v) for k,v in data.items() if public_ip(k) and isinstance(v,dict)]
    if len(matches) != 1 or (target and matches[0][0] != target):
        raise Unavailable("返回的地址与检测目标不符，未显示结果。")
    ip, record = matches[0]
    det = record.get("detections")
    if not isinstance(det,dict):
        raise Unavailable("该地址暂无风险数据。")
    score = det.get("risk")
    if type(score) is not int or not 0 <= score <= 100:
        raise Unavailable("服务未提供有效评分，请稍后重试。")
    tags = [label for key,label in (("vpn","VPN"), ("proxy","代理"), ("tor","Tor"),
             ("hosting","机房"), ("compromised","疑似受控")) if det.get(key) is True]
    return ip, score, tags


def query(ip=""):
    target = public_ip(ip)
    if ip and not target:
        raise Unavailable("上次检测未获得有效公网 IP，请刷新出口。")
    req = urllib.request.Request("https://proxycheck.io/v3/" + target,
                                 headers={"User-Agent":"MiFiPilot-Windows","Accept":"application/json"})
    try:
        with urllib.request.urlopen(req, timeout=12) as response:
            raw = response.read(131073)
        if len(raw) > 131072:
            raise ValueError()
        return parse(json.loads(raw), target)
    except urllib.error.HTTPError as exc:
        if exc.code in (403,429):
            raise Unavailable("查询受限或今日额度已用完，请稍后重试。") from exc
        raise Unavailable("ProxyCheck 服务暂不可用。") from exc
    except (OSError,ValueError) as exc:
        raise Unavailable("无法取得评分，请检查网络连接及系统代理。") from exc
