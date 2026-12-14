# -*- coding: utf-8 -*-
"""投屏用局域网媒体服务（仅标准库）。

电视无法访问主程序的 127.0.0.1，因此插件在投屏期间临时启动一个只绑定
本机局域网 IP 的 HTTP 服务，把电视的 Range 请求转发给主程序自身的
`/media/stream` / `/player/stream`。这样本地文件、云盘直链、
ffmpeg 转码三条既有链路全部复用，插件不重复实现任何媒体解析逻辑。

关于「上游地址」（手机端投屏修复）：
  上游统一归一化成 `127.0.0.1:<端口>`，与页面 origin 用的是回环还是局域网 IP 无关。
  原因是手机 / 平板通过 `http://192.168.x.x:8765` 打开页面时，页面 origin 不是回环，
  但宿主服务仍然跑在这台电脑上——上游走回环既等价又更快，还不受 Windows 防火墙
  入站规则影响；电视那一侧永远拿 `http://<局域网 IP>:<端口>/t/<token>` 拉流。
  这样桌面端与移动端的投屏链路完全一致，桌面端行为不变。

安全约束：
  - 只绑定选中的局域网 IP，不监听 0.0.0.0；
  - 每次会话生成随机 token，路径固定 /t/<token>；
  - upstream 固定为「本机地址 + 播放器自己的相对路径」，不接受任意 host / 任意 URL；
  - 一次只服务一个视频，停止投屏即关闭服务。
"""
from __future__ import annotations

import shutil
import socket
import threading
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

_UPSTREAM_HEADERS = ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges", "Last-Modified")

# 回环写法：localhost 与 IPv6 字面量都视为本机
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})


def _local_names() -> frozenset:
    """本机主机名（如 http://DESKTOP-XXX:8765 这种访问方式）。"""
    try:
        name = (socket.gethostname() or "").strip().lower()
    except OSError:
        return frozenset()
    return frozenset({name} - {""})


_LOCAL_NAMES = _local_names()


def _is_self_host(host: str, self_hosts) -> bool:
    """判断 origin 的 host 是否指向本机（回环 / 本机网卡 IP / 本机主机名）。"""
    host = (host or "").strip().lower()
    if not host:
        return False
    if host in _LOOPBACK_HOSTS or host in _LOCAL_NAMES:
        return True
    if host in self_hosts:
        return True
    # 其余写法（含 FQDN / mDNS 名）：解析后落在本机网卡 IP 上同样放行
    try:
        ip = socket.gethostbyname(host)
    except OSError:
        return False
    return ip in self_hosts or ip.startswith("127.")


class _CastHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _token_path(self) -> bool:
        return self.path.split("?", 1)[0] == "/t/" + self.server.gscd_token  # type: ignore[attr-defined]

    def _reply_upstream(self, method: str) -> None:
        srv = self.server  # type: ignore[attr-defined]
        if not self._token_path():
            self.send_error(404, "Not Found")
            return
        url = srv.gscd_upstream  # type: ignore[attr-defined]
        headers = {}
        rng = self.headers.get("Range")
        if rng:
            headers["Range"] = rng
        headers["User-Agent"] = srv.gscd_ua  # type: ignore[attr-defined]
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            resp = urllib.request.urlopen(req, timeout=15)
        except Exception as exc:
            code = getattr(exc, "code", 502)
            try:
                body = str(exc).encode("utf-8", "replace")
            except Exception:
                body = b"upstream error"
            self.send_response(code if isinstance(code, int) else 502)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if method == "GET":
                try:
                    self.wfile.write(body)
                except OSError:
                    pass
            return
        with resp:
            self.send_response(resp.status)
            mime = srv.gscd_mime  # type: ignore[attr-defined]
            self.send_header("Content-Type", mime)
            for key in _UPSTREAM_HEADERS:
                if key == "Content-Type":
                    continue
                val = resp.headers.get(key)
                if val:
                    self.send_header(key, val)
            self.end_headers()
            if method == "HEAD":
                return
            try:
                shutil.copyfileobj(resp, self.wfile, 1024 * 1024)
            except (BrokenPipeError, ConnectionResetError, OSError):
                return

    def do_GET(self) -> None:  # noqa: N802
        self._reply_upstream("GET")

    def do_HEAD(self) -> None:  # noqa: N802
        self._reply_upstream("HEAD")

    def log_message(self, fmt, *args):
        return  # 投屏期间 Range 请求非常密集，不打日志


class CastMediaServer:
    """一次投屏会话对应一个实例；stop() 后不可复用。"""

    def __init__(self, bind_ip: str, origin: str, src_url: str, mime: str,
                 ua: str = "DLVPlayer-CastTV/1.0", self_hosts=()):
        self.bind_ip = bind_ip
        self.token = uuid.uuid4().hex
        self.upstream = self._safe_upstream(origin, src_url, self_hosts)
        self.mime = mime
        self.ua = ua
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @staticmethod
    def _safe_upstream(origin: str, src_url: str, self_hosts=()) -> str:
        """upstream 固定为「本机回环 + 播放器自己的相对路径」。

        origin 只用来确认「页面确实是从本机打开的」并取端口，host 一律替换成
        127.0.0.1：桌面端 origin 本来就是 127.0.0.1（替换后不变）；手机端
        origin 是 192.168.x.x（替换后走回环，不再依赖局域网回抓与防火墙）。
        """
        parts = urlsplit(str(origin or ""))
        host = (parts.hostname or "").lower()
        if not _is_self_host(host, set(self_hosts or ())):
            raise ValueError(
                f"页面来源 {host or '未知'} 不属于本机：请用 127.0.0.1 或本机局域网 IP "
                f"打开本页面后再投屏")
        path = str(src_url or "")
        if not path.startswith("/") or "//" in path or ".." in path:
            raise ValueError("媒体源路径非法")
        scheme = parts.scheme or "http"
        try:
            port = parts.port or (443 if scheme == "https" else 80)
        except ValueError:
            raise ValueError("页面来源端口非法") from None
        return f"{scheme}://127.0.0.1:{port}" + path

    @property
    def media_url(self) -> str:
        if not self._server:
            return ""
        port = self._server.server_address[1]
        return f"http://{self.bind_ip}:{port}/t/{self.token}"

    def start(self) -> str:
        bind = self.bind_ip or "127.0.0.1"
        srv = ThreadingHTTPServer((bind, 0), _CastHandler)
        srv.daemon_threads = True
        srv.gscd_token = self.token  # type: ignore[attr-defined]
        srv.gscd_upstream = self.upstream  # type: ignore[attr-defined]
        srv.gscd_mime = self.mime  # type: ignore[attr-defined]
        srv.gscd_ua = self.ua  # type: ignore[attr-defined]
        self._server = srv
        self._thread = threading.Thread(target=srv.serve_forever, name="gscd-cast-http", daemon=True)
        self._thread.start()
        # 确认端口已就绪（Windows 上 bind 0 由系统选端口）
        try:
            with socket.create_connection(("127.0.0.1", srv.server_address[1]), timeout=1):
                pass
        except OSError:
            pass
        return self.media_url

    def stop(self) -> None:
        srv, th = self._server, self._thread
        self._server, self._thread = None, None
        if srv:
            try:
                srv.shutdown()
            except Exception:
                pass
            try:
                srv.server_close()
            except Exception:
                pass
        if th and th is not threading.current_thread():
            th.join(timeout=2)
