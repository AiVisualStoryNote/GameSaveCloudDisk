"""启动终端展示的本机 / 局域网访问地址。

只使用标准库，既能被 run.py 导入，也能由「一键启动.bat」单独调用。
局域网地址优先取 RFC1918 私网地址，排除代理 TUN、链路本地与 Tailscale 等
不适合手机直连的地址，避免终端把 198.18.x.x 之类的虚拟网卡当成局域网 IP。
"""
from __future__ import annotations

import argparse
import ipaddress
import os
import socket
import sys

# 常见家庭 / 办公局域网网段，按可访问概率排序
_PREFERRED_NETWORKS = (
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("10.0.0.0/8"),
)
# 不是手机同 Wi-Fi 能直连的地址：代理 TUN / 基准测试、链路本地、运营商级 NAT
_EXCLUDED_NETWORKS = (
    ipaddress.ip_network("198.18.0.0/15"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),
)


def _candidate_addresses() -> list[str]:
    """收集本机 IPv4 候选地址，不依赖第三方网卡枚举库。"""
    found: list[str] = []
    try:
        found.extend(socket.gethostbyname_ex(socket.gethostname())[2])
    except OSError:
        pass
    # UDP connect 只用于让系统选出默认路由对应的网卡，不会真的发包；
    # 多试几个目标，避免某个 DNS / 路由不可达时拿不到地址。
    for target in ("223.5.5.5", "8.8.8.8", "1.1.1.1"):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.settimeout(0.25)
            sock.connect((target, 80))
            found.append(sock.getsockname()[0])
        except OSError:
            pass
        finally:
            sock.close()
    return found


def _rank(address: str) -> tuple[int, int] | None:
    """返回排序键；不是可用的局域网 IPv4 时返回 None。"""
    try:
        addr = ipaddress.ip_address(address)
    except ValueError:
        return None
    if (
        addr.version != 4
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_unspecified
        or addr.is_multicast
    ):
        return None
    if any(addr in network for network in _EXCLUDED_NETWORKS):
        return None
    for index, network in enumerate(_PREFERRED_NETWORKS):
        if addr in network:
            return index, int(addr)
    return None


def lan_ipv4_addresses() -> list[str]:
    """返回可用的局域网 IPv4 地址（去重、按常见网段优先排序）。"""
    ranked: dict[str, tuple[int, int]] = {}
    for raw in _candidate_addresses():
        key = _rank(raw)
        if key is not None:
            ranked[raw] = key
    return [ip for ip, _ in sorted(ranked.items(), key=lambda item: item[1])]


def _firewall_hint() -> str:
    """各平台「手机打不开」时的放行指引（文案必须与实际系统设置项一致）。"""
    if sys.platform == "darwin":
        # macOS 15+ 首次监听局域网会弹「允许查找本地网络设备」；若曾点拒绝，
        # 需去「隐私与安全性 → 本地网络」重新打开；防火墙拦截则允许传入连接。
        return ("  若手机打不开：系统设置 → 隐私与安全性 → 本地网络，允许 Python/终端；"
                "或在「防火墙」中允许 Python 接受传入连接")
    return "  首次访问若被防火墙拦截，请允许本程序的“专用网络”访问"


def access_lines(port: int, include_lan: bool = True) -> list[str]:
    """生成终端展示的访问地址文本行。"""
    lines = [f"  本机访问：http://127.0.0.1:{port}/"]
    if not include_lan:
        lines.append("  局域网访问：已关闭（仅本机可用）")
        return lines
    addresses = lan_ipv4_addresses()
    if addresses:
        for address in addresses:
            lines.append(f"  局域网访问：http://{address}:{port}/")
        lines.append("  手机/平板请与电脑连接同一 Wi-Fi，打开上面的局域网地址")
        lines.append(_firewall_hint())
    else:
        lines.append("  局域网访问：未检测到可用 IPv4 地址，请检查网络连接")
    return lines


def print_access_info(port: int, include_lan: bool = True) -> None:
    print("\n".join(access_lines(port, include_lan=include_lan)))


def main() -> int:
    parser = argparse.ArgumentParser(description="显示 DLVPlayer 本机与局域网访问地址")
    parser.add_argument("--port", type=int, default=8765, help="服务端口，默认 8765")
    args = parser.parse_args()
    bind_host = os.environ.get("GSCD_BIND_HOST", "0.0.0.0").strip() or "0.0.0.0"
    print_access_info(args.port, include_lan=bind_host not in ("127.0.0.1", "localhost", "::1"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
