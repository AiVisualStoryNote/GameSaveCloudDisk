# -*- coding: utf-8 -*-
"""视频播放媒体服务：浏览器兼容性探测、音/视频转码代理、Range 流式响应。

移植自参考工程 video_cut_tool 的 mediaprox.py + ffmpegx.py：
- 媒体探测不依赖 ffprobe：解析 `ffmpeg -hide_banner -i` 的 stderr 获取
  容器时长、视频/音频编码（发行包仅自带 ffmpeg.exe）；
- 浏览器原生可解码白名单：音频 aac/mp3/opus/flac/vorbis，视频 h264/vp8/vp9/av01，
  容器 mp4/m4v/mov/webm/mkv。无音轨或探测失败按兼容处理（宁可无声不阻断播放）；
- 不兼容时后台 ffmpeg 生成代理 mp4（按 case 分三档：仅音频→视频流 copy + 音频转
  AAC；仅容器→流复制 remux；视频不兼容→重编码 H.264 + AAC），
  缓存文件名 = md5(源绝对路径+大小+mtime).mp4，失败冷却 60 秒；
- 转码进度经 -progress pipe:1 解析，前端轮询 /media/status 显示"解码中"进度条；
- /media/stream 请求时若代理未就绪会阻塞等待转码完成（上限 1800 秒），
  失败或冷却期内回退原文件。
"""
from __future__ import annotations

import hashlib
import os
import re
import subprocess
import threading
import time
from pathlib import Path

from . import store
from .engine import ffmpeg_path

# 浏览器原生可解码的编码（其余如 ac3/eac3/dts/hevc/mpeg4 走代理转码）
COMPATIBLE_AUDIO = {"aac", "mp3", "opus", "flac", "vorbis"}
COMPATIBLE_VIDEO = {"h264", "vp8", "vp9", "vp9.2", "av01"}
# 浏览器 <video> 可直接播放的容器扩展名（avi/flv/ts/wmv 等需转封装）
PLAYABLE_CONTAINERS = {".mp4", ".m4v", ".mov", ".webm", ".mkv"}

FAIL_RETRY_SEC = 60.0     # 转码失败后的重试冷却（秒）
WAIT_TIMEOUT_SEC = 1800.0  # 等待转码完成的兜底上限（秒）
CACHE_MAX_BYTES = 2 * 1024 ** 3  # 代理缓存上限（2 GB，超过清理最旧）

_MEDIA_TYPE = {
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime",
    ".webm": "video/webm", ".mkv": "video/x-matroska", ".flv": "video/x-flv",
    ".ts": "video/mp2t", ".m2ts": "video/mp2t", ".mts": "video/mp2t",
    ".avi": "video/x-msvideo", ".3gp": "video/3gpp",
    ".wmv": "video/x-ms-wmv", ".mpg": "video/mpeg", ".mpeg": "video/mpeg",
    ".m2v": "video/mpeg", ".vob": "video/mpeg", ".f4v": "video/x-flv",
    ".asf": "video/x-ms-asf", ".ogv": "video/ogg", ".ogm": "video/ogg",
    ".rmvb": "application/vnd.rn-realmedia-vbr", ".rm": "application/vnd.rn-realmedia",
    ".divx": "video/x-msvideo", ".qt": "video/quicktime",
}

_probe_cache: dict[str, tuple] = {}      # abs_path -> (mtime, size, 探测结果 dict)
_probe_lock = threading.Lock()
_transcodes: dict[str, dict] = {}        # abs_path -> {"progress","stage","status","error","event"}
_transcodes_lock = threading.Lock()
_failures: dict[str, tuple] = {}         # abs_path -> (冷却截止 ts, 错误文本)
_failures_lock = threading.Lock()


class MediaError(Exception):
    """媒体服务业务错误（message 面向用户）。"""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


# ============ 媒体探测（解析 ffmpeg -i stderr，无 ffprobe 依赖） ============

_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_DIM_RE = re.compile(r"(\d{2,5})x(\d{2,5})")
_FPS_RE = re.compile(r"([\d.]+)\s*fps")
_AUDIO_RE = re.compile(r"Audio:\s*([^,\n]+)")
_VIDEO_RE = re.compile(r"Video:\s*([^,\n]+)")


def _norm_codec(codec: str) -> str:
    text = (codec or "").strip()
    return text.split()[0].split("(")[0].lower() if text else ""


def media_info(path: str) -> dict:
    """`ffmpeg -i` stderr 解析 → {duration,width,height,fps,video_codec,has_audio,audio_codec}。"""
    ffmpeg = ffmpeg_path()
    if not ffmpeg:
        raise MediaError("未检测到 FFmpeg，无法解析媒体信息")
    p = subprocess.run(
        [ffmpeg, "-hide_banner", "-i", str(path)],
        capture_output=True, text=True, encoding="utf-8", errors="ignore",
        timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    text = (p.stderr or "") + (p.stdout or "")
    info = {"duration": 0.0, "width": 0, "height": 0, "fps": 0.0,
            "video_codec": "", "has_audio": False, "audio_codec": ""}
    m = _DURATION_RE.search(text)
    if m:
        info["duration"] = int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    for line in text.splitlines():
        if "Video:" in line and not info["video_codec"]:
            m2 = _VIDEO_RE.search(line)
            if m2:
                info["video_codec"] = m2.group(1).strip()
            m3 = _DIM_RE.search(line)
            if m3:
                info["width"], info["height"] = int(m3.group(1)), int(m3.group(2))
        if "Audio:" in line:
            m4 = _AUDIO_RE.search(line)
            if m4:
                info["has_audio"] = True
                info["audio_codec"] = m4.group(1).strip()
    m = _FPS_RE.search(text)
    if m:
        try:
            info["fps"] = float(m.group(1))
        except ValueError:
            pass
    return info


def probe(path: str) -> dict:
    """探测编码兼容性（进程内缓存，mtime/size 变化自动失效）。"""
    abspath = os.path.abspath(path)
    st = os.stat(abspath)
    with _probe_lock:
        hit = _probe_cache.get(abspath)
        if hit and hit[0] == st.st_mtime and hit[1] == st.st_size:
            return hit[2]
    data = {
        "audio_codec": "", "video_codec": "", "has_audio": False,
        "duration": 0.0, "width": 0, "height": 0,
        "compatible_audio": True, "compatible_video": True,
        "container_ok": True, "compatible": True,
    }
    try:
        info = media_info(abspath)
        data.update({k: info.get(k, data.get(k)) for k in
                     ("audio_codec", "video_codec", "has_audio", "duration", "width", "height")})
        audio_ok = (not data["has_audio"]) or (_norm_codec(data["audio_codec"]) in COMPATIBLE_AUDIO)
        video_ok = (not data["video_codec"]) or (_norm_codec(data["video_codec"]) in COMPATIBLE_VIDEO)
        container_ok = Path(abspath).suffix.lower() in PLAYABLE_CONTAINERS
        data["compatible_audio"] = audio_ok
        data["compatible_video"] = video_ok
        data["container_ok"] = container_ok
        # 探测失败（ffmpeg 报错）时字段为空 → 全按兼容处理，原样流
        data["compatible"] = audio_ok and video_ok and container_ok
    except Exception:  # noqa: BLE001
        data["compatible"] = True
    with _probe_lock:
        _probe_cache[abspath] = (st.st_mtime, st.st_size, data)
    return data


def proxy_path(src: str) -> Path:
    """代理缓存文件路径：md5(源绝对路径 + 大小 + mtime).mp4。"""
    st = os.stat(src)
    key = "%s|%d|%.6f" % (os.path.abspath(src).lower(), st.st_size, st.st_mtime)
    return Path(hashlib.md5(key.encode("utf-8")).hexdigest() + ".mp4")


# ============ 转码任务 ============

def _transcode(abspath: str, dst: Path, info: dict) -> None:
    """后台转码生成代理 mp4（-progress pipe:1 解析进度；.part 临时文件原子替换）。"""
    ffmpeg = ffmpeg_path()
    if not ffmpeg:
        raise MediaError("未检测到 FFmpeg，无法生成播放代理")
    cache_dir = dst.parent
    cache_dir.mkdir(parents=True, exist_ok=True)
    tmp = str(dst) + ".part"
    total_sec = float(info.get("duration") or 0.0) or None

    need_video = not info.get("compatible_video", True)
    need_audio = not info.get("compatible_audio", True)
    if need_video:
        # 视频编码不兼容（如 HEVC/MPEG4）：重编码 H.264 + AAC
        args = ["-i", abspath, "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "192k", "-ac", "2",
                "-movflags", "+faststart", "-f", "mp4", tmp]
    elif need_audio:
        # 仅音频不兼容：视频流 copy（不损画质、CPU 占用极低）+ 音频转 AAC 立体声
        args = ["-i", abspath, "-map", "0:v:0", "-map", "0:a:0", "-sn", "-dn",
                "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-ac", "2",
                "-movflags", "+faststart", "-f", "mp4", tmp]
    else:
        # 编码均兼容、仅容器不兼容：流复制 remux
        args = ["-i", abspath, "-c", "copy", "-movflags", "+faststart", "-f", "mp4", tmp]

    cmd = [ffmpeg, "-hide_banner", "-nostats", "-y", "-progress", "pipe:1"] + args
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="ignore",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    err_tail: list[str] = []

    def _drain_err():
        for line in proc.stderr:
            line = line.rstrip()
            if line:
                err_tail.append(line)
                if len(err_tail) > 300:
                    del err_tail[: len(err_tail) - 300]

    threading.Thread(target=_drain_err, daemon=True).start()

    def _set(**kv):
        with _transcodes_lock:
            rec = _transcodes.get(abspath)
            if rec:
                rec.update(kv)

    last_stage = 0.0
    try:
        while True:
            line = proc.stdout.readline()
            if not line:
                if proc.poll() is not None:
                    break
                continue
            line = line.strip()
            if line.startswith("out_time_us="):
                try:
                    cur = int(line.split("=", 1)[1]) / 1_000_000
                    if total_sec and total_sec > 0:
                        _set(progress=min(0.999, cur / total_sec))
                    now = time.time()
                    if now - last_stage > 1.0:
                        _set(stage="视频、音频解码中 %.0f%%" % (min(99.9, cur / total_sec * 100) if total_sec else 0))
                        last_stage = now
                except ValueError:
                    pass
            elif line.strip() == "progress=end":
                _set(progress=1.0)
        proc.wait()
        if proc.returncode != 0:
            raise MediaError("ffmpeg 转码失败：%s" % ("\n".join(err_tail[-8:])[-400:] or "未知错误"))
        os.replace(tmp, dst)
    finally:
        try:
            if os.path.isfile(tmp):
                os.remove(tmp)
        except OSError:
            pass
        with _transcodes_lock:
            rec = _transcodes.get(abspath)
            if rec:
                rec["event"].set()


def _cleanup_cache(cache_dir: Path) -> None:
    """缓存超过上限时按 mtime 清理最旧的代理文件。"""
    try:
        files = [p for p in cache_dir.glob("*.mp4") if p.is_file()]
        total = sum(p.stat().st_size for p in files)
        if total <= CACHE_MAX_BYTES:
            return
        for p in sorted(files, key=lambda x: x.stat().st_mtime):
            if total <= CACHE_MAX_BYTES * 0.8:
                break
            total -= p.stat().st_size
            p.unlink(missing_ok=True)
    except OSError:
        pass


def _start_transcode_if_needed(abspath: str, info: dict, cache_dir: Path) -> bool:
    """若无运行中任务、代理未生成且不在失败冷却期 → 启动后台转码线程。返回是否有任务在跑。"""
    with _failures_lock:
        fail = _failures.get(abspath)
        if fail and time.time() < fail[0]:
            return False
    with _transcodes_lock:
        if abspath in _transcodes:
            return True
        rec = {"progress": 0.0, "stage": "准备转码…", "status": "running",
               "error": "", "event": threading.Event()}
        _transcodes[abspath] = rec

    def _run():
        try:
            _transcode(abspath, cache_dir / proxy_path(abspath), info)
            with _failures_lock:
                _failures.pop(abspath, None)
            _cleanup_cache(cache_dir)
        except Exception as e:  # noqa: BLE001
            with _failures_lock:
                _failures[abspath] = (time.time() + FAIL_RETRY_SEC, str(getattr(e, "message", e)))
        finally:
            with _transcodes_lock:
                rec2 = _transcodes.get(abspath)
                if rec2:
                    rec2["event"].set()
                    _transcodes.pop(abspath, None)

    threading.Thread(target=_run, daemon=True, name="gscd-transcode").start()
    return True


def _resolve_stream_path(project: str, cloud: str, source: Path) -> Path:
    """/media/stream 入口：兼容→原文件；不兼容→确保转码已启动并等待完成（失败回退原文件）。"""
    abspath = os.path.abspath(str(source))
    try:
        info = probe(abspath)
    except OSError:
        return source
    if info["compatible"]:
        return source
    cache_dir = store.media_cache_root(project, cloud)
    dst = cache_dir / proxy_path(abspath)
    if dst.is_file():
        return dst
    try:
        running = _start_transcode_if_needed(abspath, info, cache_dir)
        if running:
            # 等待转码完成（上限兜底，防止卡死流接口线程）
            deadline = time.time() + WAIT_TIMEOUT_SEC
            while time.time() < deadline:
                with _transcodes_lock:
                    rec = _transcodes.get(abspath)
                if rec is None:
                    break
                rec["event"].wait(timeout=0.5)
        else:
            time.sleep(0.3)  # 冷却期：稍候直接回退原文件
    except Exception:  # noqa: BLE001
        pass
    return dst if dst.is_file() else source


def media_status(project: str, cloud: str, source: Path) -> dict:
    """编码检测 + 代理转码进度；不兼容且未转码时自动启动后台转码（前端"解码中"进度条轮询用）。"""
    out = {
        "audio_codec": "", "video_codec": "", "has_audio": False,
        "compatible": True, "compatible_audio": True, "compatible_video": True,
        "container_ok": True, "transcoding": False, "progress": 0.0,
        "stage": "", "ready": False, "error": "", "duration": 0.0,
    }
    if not source.is_file():
        out["error"] = "文件不存在"
        return out
    abspath = os.path.abspath(str(source))
    try:
        info = probe(abspath)
    except OSError:
        out["error"] = "文件不存在"
        return out
    out.update({k: info.get(k) for k in
                ("audio_codec", "video_codec", "has_audio", "compatible",
                 "compatible_audio", "compatible_video", "container_ok", "duration")})
    if info["compatible"]:
        out["ready"] = True
        return out
    cache_dir = store.media_cache_root(project, cloud)
    dst = cache_dir / proxy_path(abspath)
    if dst.is_file():
        out["ready"] = True
        return out
    with _failures_lock:
        fail = _failures.get(abspath)
    if fail and time.time() < fail[0]:
        out["error"] = fail[1] or "视频、音频解码失败"
        return out
    # 自动启动后台转码（status 轮询即触发；stream 请求同任务互斥等待）
    _start_transcode_if_needed(abspath, info, cache_dir)
    with _transcodes_lock:
        rec = _transcodes.get(abspath)
    if rec:
        out["transcoding"] = True
        out["progress"] = round(float(rec.get("progress", 0)) * 100, 1)
        out["stage"] = str(rec.get("stage") or "")
    return out


# ============ 文件解析与 Range 流式响应 ============

def resolve_media_file(project: str, cloud: str, rel: str) -> Path:
    """把记录里的相对路径（sub_dir/file 或 file）解析为同步目录下的真实文件，防穿越。"""
    rel = (rel or "").replace("\\", "/").strip("/")
    if not rel or ".." in rel.split("/"):
        raise MediaError("非法的文件路径")
    from .. import project_store

    try:
        pdata = project_store.load(project)
    except Exception as e:  # noqa: BLE001
        raise MediaError(getattr(e, "message", str(e)), 404)
    sync_path = pdata.get("sync_path")
    if not sync_path:
        raise MediaError("项目尚未配置同步目录")
    root = Path(sync_path).resolve()
    target = (root / rel).resolve()
    if not str(target).startswith(str(root)):
        raise MediaError("非法的文件路径")
    if not target.is_file():
        raise MediaError("本地文件不存在（可能已被移动或删除）", 404)
    return target


def stream_file_response(path: Path, range_header: str | None):
    """带 Range 断点支持的流式响应（206/200），供浏览器 <video> 拖动进度条。"""
    from fastapi.responses import StreamingResponse

    size = path.stat().st_size
    start, end = 0, size - 1
    status = 200
    headers = {"Accept-Ranges": "bytes"}
    if range_header:
        m = re.match(r"bytes=(\d*)-(\d*)$", range_header.strip())
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
            else:
                # 后缀 range：bytes=-N 表示最后 N 字节
                length = int(m.group(2))
                start = max(0, size - length)
                end = size - 1
            start = max(0, min(start, size - 1))
            end = min(end, size - 1)
            if start > end:
                from fastapi.responses import Response

                return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
            status = 206
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"

    def _gen():
        remaining = end - start + 1
        with open(path, "rb") as f:
            f.seek(start)
            while remaining > 0:
                chunk = f.read(min(512 * 1024, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    headers["Content-Length"] = str(end - start + 1)
    media_type = _MEDIA_TYPE.get(path.suffix.lower(), "application/octet-stream")
    return StreamingResponse(_gen(), status_code=status, media_type=media_type, headers=headers)
