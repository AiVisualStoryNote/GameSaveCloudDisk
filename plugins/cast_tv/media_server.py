# -*- coding: utf-8 -*-
"""投屏用局域网媒体服务（仅标准库）。

电视无法访问主程序的 127.0.0.1，因此插件在投屏期间临时启动一个只绑定
本机局域网 IP 的 HTTP 服务，把电视的 Range 请求转发给主程序自身的
`/media/stream` / `/player/stream`（loopback）。这样本地文件、云盘直链、
ffmpeg 转码三条既有链路全部复用，插件不重复实现任何媒体解析逻辑。

安全约束：
  - 只绑定选中的局域网 IP，不监听 0.0.0.0；
  - 每次会话生成随机 token，路径固定 /t/<token>；
  - upstream 固定为本次播放的 srcUrl + loopback origin，不接受任意 URL；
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

    def __init__(self, bind_ip: str, origin: str, src_url: str, mime: str, ua: str = "DLVPlayer-CastTV/1.0"):
        self.bind_ip = bind_ip
        self.token = uuid.uuid4().hex
        self.upstream = self._safe_upstream(origin, src_url)
        self.mime = mime
        self.ua = ua
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @staticmethod
    def _safe_upstream(origin: str, src_url: str) -> str:
        """upstream 只能是本机回环地址 + 播放器自己的相对路径。"""
        host = (urlsplit(origin).hostname or "").lower()
        if host not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("媒体源必须来自本机回环地址")
        path = str(src_url or "")
        if not path.startswith("/") or "//" in path or ".." in path:
            raise ValueError("媒体源路径非法")
        return origin.rstrip("/") + path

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
