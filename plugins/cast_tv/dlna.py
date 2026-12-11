# -*- coding: utf-8 -*-
"""DLNA / UPnP AV 协议实现（仅标准库）。

职责：
  1. SSDP M-SEARCH 发现局域网 MediaRenderer（电视 / 盒子）；
  2. 读取设备描述 XML，筛选带 AVTransport 服务的设备；
  3. SOAP 控制：SetAVTransportURI / Play / Stop / GetTransportInfo。

设计约束：
  - 只读局域网、不下发任何写设备参数；
  - 每个操作都带超时与异常兜底，任一设备异常不影响其它设备；
  - SOAPAction 使用完整 URN（部分电视如三星要求，实测本机 TCL 也兼容）。
"""
from __future__ import annotations

import html
import socket
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from urllib.parse import urljoin, urlsplit

MCAST_GRP = "239.255.255.250"
MCAST_PORT = 1900
USER_AGENT = "DLVPlayer-CastTV/1.0"

_ST = (
    "ssdp:all",
    "urn:schemas-upnp-org:device:MediaRenderer:1",
)


def _tag(el) -> str:
    return (el.tag or "").split("}")[-1]


def _children_by_tag(root, tag: str):
    return [el for el in root.iter() if _tag(el) == tag]


def local_ips() -> list[str]:
    """枚举可用于投屏的本机 IPv4；排除回环 / APIPA / VPN 网段。"""
    found: list[str] = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip not in found:
                found.append(ip)
    except OSError:
        pass
    for probe in ("223.255.255.255", "192.168.31.1", "10.255.255.255"):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(0.2)
            s.connect((probe, 9))          # UDP connect 只选路，不发数据
            ip = s.getsockname()[0]
            if ip not in found:
                found.append(ip)
            s.close()
        except OSError:
            pass
    out = []
    for ip in found:
        if ip.startswith("127.") or ip.startswith("169.254.") or ip.startswith("198.18."):
            continue
        out.append(ip)
    return out


def ip_toward(target_ip: str) -> str:
    """返回到指定设备所使用的本机 IP（UDP connect 选路，不发数据）。"""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.3)
        s.connect((target_ip, MCAST_PORT))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        ips = local_ips()
        return ips[0] if ips else ""


def _msearch(st: str, bind_ip: str, timeout: float) -> dict[str, tuple]:
    msg = (
        "M-SEARCH * HTTP/1.1\r\n"
        f"HOST: {MCAST_GRP}:{MCAST_PORT}\r\n"
        'MAN: "ssdp:discover"\r\n'
        "MX: 3\r\n"
        f"ST: {st}\r\n"
        f"USER-AGENT: {USER_AGENT}\r\n"
        "\r\n"
    ).encode("ascii")
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((bind_ip, 0))
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        try:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(bind_ip))
        except OSError:
            pass
        sock.sendto(msg, (MCAST_GRP, MCAST_PORT))
        sock.sendto(msg, (MCAST_GRP, MCAST_PORT))
        sock.settimeout(0.5)
        found: dict[str, tuple] = {}
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                data, addr = sock.recvfrom(8192)
            except socket.timeout:
                continue
            except OSError:
                break
            text = data.decode("utf-8", "replace")
            headers = {}
            for line in text.split("\r\n")[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            loc = headers.get("location") or ""
            if loc.lower().startswith("http://"):
                found.setdefault(loc, (addr, headers))
        return found
    finally:
        sock.close()


def _msearch_unicast(st: str, target_ip: str, timeout: float) -> list[str]:
    """向指定 IP 单播 M-SEARCH（手动 IP 兜底），返回响应里的 LOCATION 列表。"""
    msg = (
        "M-SEARCH * HTTP/1.1\r\n"
        f"HOST: {target_ip}:{MCAST_PORT}\r\n"
        'MAN: "ssdp:discover"\r\n'
        "MX: 2\r\n"
        f"ST: {st}\r\n"
        f"USER-AGENT: {USER_AGENT}\r\n"
        "\r\n"
    ).encode("ascii")
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    locations: list[str] = []
    try:
        sock.bind(("", 0))
        sock.settimeout(0.5)
        sock.sendto(msg, (target_ip, MCAST_PORT))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                data, _ = sock.recvfrom(8192)
            except socket.timeout:
                continue
            except OSError:
                break
            for line in data.decode("utf-8", "replace").split("\r\n"):
                if line.lower().startswith("location:"):
                    loc = line.split(":", 1)[1].strip()
                    if loc.lower().startswith("http://") and loc not in locations:
                        locations.append(loc)
    finally:
        sock.close()
    return locations


def _describe(location: str) -> dict | None:
    try:
        req = urllib.request.Request(location, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=3) as resp:
            raw = resp.read(300000)
        root = ET.fromstring(raw)
    except Exception:
        return None

    def first(tag: str, default: str = "") -> str:
        for el in _children_by_tag(root, tag):
            if el.text and el.text.strip():
                return el.text.strip()
        return default

    device_type = first("deviceType")
    if "MediaRenderer" not in device_type:
        return None
    services = {}
    for svc in _children_by_tag(root, "service"):
        stype = ""
        control = ""
        for child in svc:
            if _tag(child) == "serviceType" and child.text:
                stype = child.text.strip()
            elif _tag(child) == "controlURL" and child.text:
                control = child.text.strip()
        if stype:
            services[stype.split(":")[-2] if ":" in stype else stype] = urljoin(location, control)
    if "AVTransport" not in services:
        return None
    host = urlsplit(location).hostname or ""
    name = first("friendlyName") or host
    return {
        "udn": first("UDN") or name,
        "name": name,
        "model": first("modelName"),
        "manufacturer": first("manufacturer"),
        "ip": host,
        "location": location,
        "avt_control": services["AVTransport"],
        "rendering_control": services.get("RenderingControl", ""),
        "is_tv": any(k in name.lower() for k in ("tv", "电视", "tcl", "sony", "hisense", "xiaomi", "lg", "samsung", "philips")),
    }


def scan(timeout: float = 6.0, target_ip: str = "") -> tuple[list[dict], str]:
    """发现设备；target_ip 非空时优先对该 IP 做单播 M-SEARCH（手动 IP 兜底）。"""
    ips = local_ips()
    locations: dict[str, tuple] = {}
    for ip in ips:
        try:
            # ssdp:all 已能收到 MediaRenderer；对每个网卡只发一次，避免逐接口翻倍等待
            locations.update(_msearch("ssdp:all", ip, min(timeout, 5.0)))
        except Exception:
            continue
    if target_ip:
        # 单播 M-SEARCH 到指定 IP，从响应头 LOCATION 拿到真实的动态端口，
        # 不猜端口（实测电视描述端口会漂移，如 16194）。
        for st in _ST:
            for loc in _msearch_unicast(st, target_ip, min(timeout, 4.0)):
                locations.setdefault(loc, ((target_ip, MCAST_PORT), {}))
        if not any(urlsplit(loc).hostname == target_ip for loc in locations):
            # 单播无响应时再试常见描述路径（部分设备关闭了 SSDP 单播应答）
            for port in (80, 8080, 8008, 8200):
                loc = f"http://{target_ip}:{port}/description.xml"
                if loc not in locations:
                    locations[loc] = ((target_ip, port), {})
    devices = []
    seen = set()
    for loc in list(locations.keys()):
        d = _describe(loc)
        if d is None:
            continue
        key = d["udn"] or d["ip"]
        if key in seen:
            continue
        seen.add(key)
        if target_ip and d["ip"] != target_ip:
            continue
        devices.append(d)
    devices.sort(key=lambda x: (not x["is_tv"], x["ip"]))
    return devices, (ips[0] if ips else "")


def soap(control_url: str, service: str, action: str, params: dict, timeout: float = 6.0) -> tuple[int, dict]:
    """调用 UPnP SOAP 动作，返回 (HTTP 状态码, 解析后的字段字典)。"""
    body = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        "<s:Body>"
        f'<u:{action} xmlns:u="urn:schemas-upnp-org:service:{service}:1">'
        + "".join(f"<{k}>{html.escape(str(v))}</{k}>" for k, v in params.items())
        + f"</u:{action}></s:Body></s:Envelope>"
    )
    req = urllib.request.Request(
        control_url,
        data=body.encode("utf-8"),
        headers={
            "Content-Type": 'text/xml; charset="utf-8"',
            "SOAPACTION": f'"urn:schemas-upnp-org:service:{service}:1#{action}"',
            "USER-AGENT": USER_AGENT,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = resp.status
            text = resp.read(200000).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        status = exc.code
        try:
            text = exc.read(200000).decode("utf-8", "replace")
        except Exception:
            text = ""
    except Exception as exc:
        return -1, {"error": str(exc)}
    out = {}
    try:
        root = ET.fromstring(text)
        for el in root.iter():
            tag = _tag(el)
            if tag in ("Envelope", "Body", "Response"):
                continue
            if el.text and el.text.strip():
                out.setdefault(tag, el.text.strip())
    except ET.ParseError:
        out = {"raw": text[:500]}
    return status, out


def didl_metadata(title: str, mime: str, url: str) -> str:
    """生成 DIDL-Lite 元数据（多数电视要求带 res/protocolInfo）。"""
    return (
        '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
        '<item id="0" parentID="-1" restricted="1">'
        f"<dc:title>{html.escape(title or 'DLVPlayer 投屏')}</dc:title>"
        "<upnp:class>object.item.videoItem</upnp:class>"
        f'<res protocolInfo="http-get:*:{mime}:*">{html.escape(url)}</res>'
        "</item></DIDL-Lite>"
    )


_MIME = {
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime",
    ".mkv": "video/x-matroska", ".avi": "video/x-msvideo", ".webm": "video/webm",
    ".ts": "video/mp2t", ".flv": "video/x-flv", ".wmv": "video/x-ms-wmv",
    ".rmvb": "video/vnd.rn-realvideo", ".rm": "video/x-pn-realvideo",
}


def mime_of(name: str) -> str:
    low = (name or "").lower()
    for ext, mime in _MIME.items():
        if low.endswith(ext):
            return mime
    return "video/mp4"


def parse_time(value) -> float:
    """把 UPnP 的 H:MM:SS / HH:MM:SS 时间字符串解析为秒；无效值返回 -1。

    真实设备差异很大：TCL 返回 00:01:23，部分盒子返回 1:05，
    尚未就绪时返回 NOT_IMPLEMENTED / NOT_AVAILABLE / 空串，都要宽容处理。
    """
    s = str(value or "").strip()
    if not s:
        return -1.0
    if s.upper() in ("NOT_IMPLEMENTED", "NOT_AVAILABLE", "UNKNOWN"):
        return -1.0
    parts = s.split(":")
    if not 1 <= len(parts) <= 3:
        return -1.0
    try:
        nums = [float(p) for p in parts]
    except ValueError:
        return -1.0
    total = 0.0
    for n in nums:
        total = total * 60.0 + n
    return total


def position(control_url: str) -> dict:
    """读取电视当前播放位置 / 总时长 / 传输状态，供控制点判断本集是否播完。

    行业实践（UPnP AVTransport 规范 2.3.1 + StackOverflow 多路实测）：
    LastChange 事件订阅在真实硬件上经常缺失或值不更新，SetNextAVTransportURI
    是可选特性；最可靠的做法是控制点每 2~3 秒轮询 GetPositionInfo，
    用 RelTime / TrackDuration 判断进度，并辅以 GetTransportInfo 的状态。
    """
    rel = duration = -1.0
    state = ""
    try:
        st, info = soap(control_url, "AVTransport", "GetPositionInfo",
                        {"InstanceID": "0"}, timeout=3.0)
        if st == 200:
            duration = parse_time(info.get("TrackDuration"))
            rel = parse_time(info.get("RelTime"))
    except Exception:
        pass
    try:
        st2, info2 = soap(control_url, "AVTransport", "GetTransportInfo",
                          {"InstanceID": "0"}, timeout=3.0)
        if st2 == 200:
            state = info2.get("CurrentTransportState") or ""
    except Exception:
        pass
    return {"rel": rel, "duration": duration, "state": state}
