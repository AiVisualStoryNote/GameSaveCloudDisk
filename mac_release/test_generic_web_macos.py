# -*- coding: utf-8 -*-
"""macOS 上验证 v1.65.0「TS 分片列表解析合并方案」端到端可用性。

场景 A：HLS master → 选最高码率 → AES-128 加密分片 → 解密去填充 → 合并 → ffmpeg 重封装 MP4
场景 B：页面无媒体标签 → 仅接受 POST 的播放接口 + CDN 自定义鉴权头 → JSON TS 列表 → 下载合并
"""
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

def _find_root() -> Path:
    """定位工程根：既支持仓库内 mac_release/ 下运行，也支持解压后的包根目录。"""
    for base in (Path(__file__).resolve().parent, Path(__file__).resolve().parent.parent):
        if (base / "passion" / "app" / "__init__.py").is_file():
            return base
    raise SystemExit("找不到 passion/app 目录，请在工程根或包根目录下运行")


ROOT = _find_root()
WORK = Path("/tmp/gscd_165_test")
sys.path.insert(0, str(ROOT / "passion"))

from app.core.downloader import generic_web  # noqa: E402
from app.core.platform_compat import mac_ffmpeg_binary  # noqa: E402

FFMPEG = str(mac_ffmpeg_binary())
BASE = "http://127.0.0.1:8899"
AES_KEY = bytes(range(16))
IV = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
CDN_AUTH = "secret-cdn-token"


# ---------------- 素材生成 ----------------
def make_base_ts(path: Path) -> None:
    subprocess.run(
        [FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "testsrc=size=160x120:rate=10",
         "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
         "-t", "4", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-b:a", "64k", "-f", "mpegts", str(path)],
        check=True,
    )


def split_ts(data: bytes, parts: int) -> list[bytes]:
    total_packets = len(data) // 188
    per = total_packets // parts
    out = []
    for i in range(parts):
        start = i * per * 188
        end = len(data) if i == parts - 1 else (i + 1) * per * 188
        out.append(data[start:end])
    return out


def aes_encrypt(plain: bytes) -> bytes:
    from cryptography.hazmat.primitives import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    padder = padding.PKCS7(128).padder()
    padded = padder.update(plain) + padder.finalize()
    enc = Cipher(algorithms.AES(AES_KEY), modes.CBC(IV)).encryptor()
    return enc.update(padded) + enc.finalize()


# ---------------- mock 服务 ----------------
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_a):
        pass

    def _send(self, payload: bytes, ctype: str, code: int = 200) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/watch":
            body = """<!doctype html><html><head><title>测试影片</title></head><body>
<h1>测试影片</h1>
<script>
  window.__CFG__ = {"vid": "12345", "api": "/api/videos/12345/playback"};
  var player = new Player({url: "/api/videos/12345/playback", id: "12345"});
</script></body></html>"""
            return self._send(body.encode(), "text/html; charset=utf-8")
        if path.startswith("/api/"):
            # 播放接口只接受 POST，GET 一律 405（真实站点常见）
            return self._send(b"method not allowed", "text/plain", 405)
        if path == "/hls/master.m3u8":
            body = (
                "#EXTM3U\n"
                '#EXT-X-STREAM-INF:BANDWIDTH=500000,RESOLUTION=160x120\nv360/index.m3u8\n'
                '#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=160x120\nv720/index.m3u8\n'
            )
            return self._send(body.encode(), "application/vnd.apple.mpegurl")
        if path == "/hls/v720/index.m3u8":
            lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:2",
                     "#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-PLAYLIST-TYPE:VOD",
                     '#EXT-X-KEY:METHOD=AES-128,URI="/hls/key.bin",IV=0x' + IV.hex()]
            for i in range(4):
                lines += ["#EXTINF:1.0,", "seg%d.ts" % i]
            lines.append("#EXT-X-ENDLIST")
            return self._send(("\n".join(lines) + "\n").encode(), "application/vnd.apple.mpegurl")
        if path == "/hls/v360/index.m3u8":
            return self._send(b"#EXTM3U\n#EXT-X-ENDLIST\n", "application/vnd.apple.mpegurl")
        if path == "/hls/key.bin":
            return self._send(AES_KEY, "application/octet-stream")
        if path.startswith("/hls/v720/seg"):
            idx = int(path.rsplit("seg", 1)[1].split(".")[0])
            return self._send(ENC_SEGMENTS[idx], "video/mp2t")
        if path.startswith("/cdn/seg"):
            # 必须带 CDN 鉴权头，否则 403
            if self.headers.get("x-cdn-auth") != CDN_AUTH:
                return self._send(b"forbidden", "text/plain", 403)
            idx = int(path.rsplit("seg", 1)[1].split(".")[0])
            return self._send(TS_SEGMENTS[idx], "video/mp2t")
        return self._send(b"not found", "text/plain", 404)

    def do_POST(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length)
        if path.startswith("/api/") and path.endswith(("playback", "manifest")):
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                return self._send(b"unsupported media type", "text/plain", 415)
            try:
                req = json.loads(raw.decode() or "{}")
            except ValueError:
                return self._send(b"bad json", "text/plain", 400)
            payload = {
                "status": 1,
                "id": "12345",
                "title": "测试影片",
                "authKey": "x-cdn-auth",
                "authValue": CDN_AUTH,
                "app": "mock",
                "data": {
                    "total": len(TS_SEGMENTS),
                    "list": ["%s/cdn/seg%d.ts" % (BASE, i) for i in range(len(TS_SEGMENTS))],
                },
                "_echo": req,
            }
            return self._send(json.dumps(payload).encode(), "application/json")
        return self._send(b"not found", "text/plain", 404)


ENC_SEGMENTS: list[bytes] = []
TS_SEGMENTS: list[bytes] = []


def main() -> int:
    if WORK.exists():
        shutil.rmtree(WORK)
    WORK.mkdir(parents=True)

    base = WORK / "base.ts"
    make_base_ts(base)
    data = base.read_bytes()
    print("base.ts: %.2f MiB, 188 对齐余数=%d" % (len(data) / 1048576, len(data) % 188))
    assert len(data) % 188 == 0

    global ENC_SEGMENTS, TS_SEGMENTS
    TS_SEGMENTS = split_ts(data, 4)
    ENC_SEGMENTS = [aes_encrypt(seg) for seg in TS_SEGMENTS]
    for i, seg in enumerate(TS_SEGMENTS):
        print("  明文分片 %d: %d B (188%%=%d)" % (i, len(seg), len(seg) % 188))

    server = ThreadingHTTPServer(("127.0.0.1", 8899), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    time.sleep(0.4)
    ok = True
    try:
        # ---------- 场景 A：HLS + AES-128 ----------
        print("\n=== 场景 A：HLS master + AES-128 加密分片 ===")
        plan = generic_web.resolve(BASE + "/hls/master.m3u8", timeout=20, use_cache=False)
        print("  status:", plan.get("status"), "| kind:", plan.get("kind"),
              "| reason:", plan.get("reason"))
        assert plan.get("status") == "ok", plan
        meta = plan.get("playlist") or {}
        print("  选中码率:", meta.get("bandwidth"), "| 分片:", meta.get("segments"),
              "| 加密:", bool(meta.get("key")))
        assert "v720" in plan["media_url"], plan["media_url"]
        assert meta.get("segments") == 4 and meta.get("key")

        out_a = WORK / "out_hls [aaaaaaaaaa].ts"
        downloaded = generic_web.download(plan, out_a, timeout=30)
        merged = Path(downloaded).read_bytes()
        print("  合并结果: %d B (188 %% = %d) | 期望 %d B" %
              (len(merged), len(merged) % 188, len(data)))
        assert merged == data, "合并结果与原始 TS 不一致（填充未剥净或分片顺序错）"
        print("  解密+去填充+合并：字节级完全一致 ✔")

        mp4 = generic_web.remux_ts_to_mp4(Path(downloaded), FFMPEG)
        # 包内只带 ffmpeg（无 ffprobe）：用 ffmpeg -i 的 stderr 校验流与时长
        probe = subprocess.run(
            [FFMPEG, "-hide_banner", "-i", str(mp4), "-f", "null", "-"],
            capture_output=True, text=True)
        err = probe.stderr or ""
        has_video = "Video: h264" in err
        has_audio = "Audio: aac" in err
        duration = ""
        for line in err.splitlines():
            if line.strip().startswith("Duration:"):
                duration = line.strip().split(",")[0].replace("Duration:", "").strip()
                break
        print("  MP4:", mp4.name, "| size:", mp4.stat().st_size, "| duration:", duration)
        print("  流: video=%s audio=%s | 解码返回码=%d" % (has_video, has_audio, probe.returncode))
        assert mp4.is_file() and mp4.stat().st_size > 0
        assert not Path(downloaded).exists(), "转换成功后应清理中间 TS"
        assert has_video and probe.returncode == 0, "MP4 无有效视频流或解码失败"

        # ---------- 场景 B：POST-only 接口 + CDN 鉴权头 + JSON TS 列表 ----------
        print("\n=== 场景 B：页面无媒体标签 → POST 接口 + CDN 头 → TS 列表 ===")
        plan_b = generic_web.resolve(BASE + "/watch?vid=12345", timeout=25, use_cache=False)
        print("  status:", plan_b.get("status"), "| kind:", plan_b.get("kind"),
              "| reason:", plan_b.get("reason"))
        print("  headers 透传:", plan_b.get("headers"))
        assert plan_b.get("status") == "ok", plan_b
        assert plan_b.get("kind") == "ts_list", plan_b
        assert plan_b["headers"].get("x-cdn-auth") == CDN_AUTH, plan_b.get("headers")
        assert len(plan_b.get("segments") or []) == 4

        out_b = WORK / "out_api [bbbbbbbbbb].ts"
        downloaded_b = generic_web.download(plan_b, out_b, timeout=30)
        merged_b = Path(downloaded_b).read_bytes()
        print("  下载结果: %d B (188 %% = %d) | 期望 %d B" %
              (len(merged_b), len(merged_b) % 188, len(data)))
        assert merged_b == data, "接口链下载结果与原始 TS 不一致"
        print("  接口链 + 鉴权头 + 合并：字节级完全一致 ✔")

        mp4_b = generic_web.remux_ts_to_mp4(Path(downloaded_b), FFMPEG)
        print("  MP4:", mp4_b.name, "| size:", mp4_b.stat().st_size)
        assert mp4_b.is_file() and mp4_b.stat().st_size > 0
        print("\n全部断言通过")
    except AssertionError as exc:
        ok = False
        print("\n[FAIL]", exc)
    finally:
        server.shutdown()
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
