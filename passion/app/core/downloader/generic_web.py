# -*- coding: utf-8 -*-
"""通用视频解析 / 下载（TS 分片列表解析合并方案）。

通用模式的兜底方案：给到一个网址后，尽可能把它解析成可下载的媒体。按优先级依次
尝试三条路径：

1. **直链 / 普通网页**（移植 ``download_video.py``）：HTML 里的 <video>/<source> src、
   og:video、指向 mp4/ts 的 <a href>，以及 mp4/webm 等直链；
2. **接口链发现**：页面 HTML 与内联 / 外链脚本里没有媒体标签时，说明资源要靠接口
   获取。本模块从脚本中提取接口样式字符串，并用页面 query 里的数字 ID 生成常见
   播放接口模板，按关键词排序后做有限深度的广度探测；对每个 JSON 响应递归扫描
   m3u8 / TS 列表 / 媒体直链，并把 id、timestamp、key、auth 等参数转发到下一跳。
   接口名不写死，靠内容特征识别；
3. **HLS / TS 分片**：m3u8 跟随 master 选最高码率，校验完整性（ENDLIST），支持
   未加密与 AES-128 加密（EXT-X-KEY 取 key + IV，逐片 CBC 解密并剥离 PKCS#7 填充，
   保证 188 字节 TS 包对齐）；JSON 里直接给出 TS 分片数组时逐片下载。最终顺序拼接
   成完整 TS，下载层可再无损重封装成 MP4 供播放器直接使用。

安全边界：只接受 http/https（拒绝 URL 内嵌用户名密码）；HTML 10 MiB、脚本 4 MiB、
接口响应 2 MiB、playlist 5 MiB；接口请求 ≤20 次、链深 ≤3、候选 ≤32、分片 ≤20000。
不执行 JS、不处理 SAMPLE-AES / DRM / fMP4(BYTERANGE) / 独立音轨，这类交给 yt-dlp。
所有下载都写 <name>.*.part 临时文件，成功后 os.replace 原子转正，失败 / 取消清理，
绝不留下「看起来完整的坏文件」。
"""
from __future__ import annotations

import html
import json
import mimetypes
import os
import re
import subprocess
import tempfile
import time
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
CHUNK_SIZE = 256 * 1024
MAX_DOCUMENT_SIZE = 10 * 1024 * 1024
MAX_SCRIPT_SIZE = 4 * 1024 * 1024
MAX_API_SIZE = 2 * 1024 * 1024
MAX_PLAYLIST_SIZE = 5 * 1024 * 1024
MAX_PEEK_SIZE = 2048
MAX_SEGMENTS = 20000
MAX_VARIANT_DEPTH = 5
MAX_API_CANDIDATES = 32
MAX_API_REQUESTS = 20
MAX_CHAIN_DEPTH = 3
MAX_SCRIPTS = 6

VIDEO_SUFFIXES = frozenset({".mp4", ".m4v", ".mov", ".webm", ".mkv", ".ts"})
PLAYLIST_TYPES = frozenset({
    "application/vnd.apple.mpegurl",
    "application/x-mpegurl",
    "audio/mpegurl",
    "audio/x-mpegurl",
})
MEDIA_SUFFIXES = tuple(sorted(VIDEO_SUFFIXES | {".m3u8"}))
STATIC_SUFFIXES = frozenset({
    ".js", ".css", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico",
    ".woff", ".woff2", ".ttf", ".eot", ".map", ".mp3", ".wav", ".pdf", ".zip",
})
# 接口字符串关键词：命中即优先探测（不要求固定 API 名）
API_HINTS = re.compile(
    r"(api|play|video|vod|detail|stream|manifest|m3u8|source|media|"
    r"content|view|episode|sdk|url|link)", re.I,
)
# JSON 字段名特征：这些字段的字符串值可能就是媒体地址 / 分片
MEDIA_KEY_HINTS = re.compile(
    r"(url|uri|src|href|link|path|file|source|video|stream|playback|"
    r"manifest|m3u8|playlist|media|segment|ts|part|list|data|content)", re.I,
)
TOKEN_KEY_HINTS = re.compile(
    r"^(id|vid|video_?id|key|video_?key|timestamp|time|ts|auth|auth_?key|"
    r"auth_?value|token|sign|signature|nonce|salt|iv|version|app|app_?id|"
    r"key_?version|method|mode|uid|user_?id|session|seq|index)$", re.I,
)
NEXT_API_HINTS = re.compile(r"(api|play|video|vod|detail|stream|manifest|source|url)", re.I)


class GenericWebError(Exception):
    """通用解析 / 下载的预期错误（message 面向用户）。"""


class GenericWebCancelled(GenericWebError):
    """下载被用户停止（引擎侧映射为 DownloadCancelled）。"""


# ---------------------------------------------------------------------------
# HTML 候选抽取
# ---------------------------------------------------------------------------


class MediaPageParser(HTMLParser):
    """抽取媒体候选、页面标题与脚本地址。

    媒体候选按可信度分三级：0=<video>/<source> 的 src；1=og:video 等 meta；
    2=指向媒体文件的 <a href>。另外记录内联脚本与 <script src>，供接口链发现使用。
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.candidates: list[tuple[int, str]] = []
        self.title_parts: list[str] = []
        self.inline_scripts: list[str] = []
        self.script_urls: list[str] = []
        self._in_title = False
        self._in_script = False
        self._script_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {key.lower(): value for key, value in attrs if value is not None}
        tag = tag.lower()
        if tag == "title":
            self._in_title = True
        elif tag == "script":
            self._in_script = True
            self._script_parts = []
            src = values.get("src")
            if src:
                self.script_urls.append(src)
        if tag in {"video", "source"} and values.get("src"):
            self.candidates.append((0, values["src"]))
        if tag == "meta":
            name = (values.get("property") or values.get("name") or "").lower()
            if name in {"og:video", "og:video:url", "og:video:secure_url",
                        "twitter:player:stream"}:
                content = values.get("content")
                if content:
                    self.candidates.append((1, content))
        if tag == "a":
            href = values.get("href")
            if href and urlsplit(href).path.lower().endswith(MEDIA_SUFFIXES):
                self.candidates.append((2, href))

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "title":
            self._in_title = False
        elif tag == "script" and self._in_script:
            joined = "".join(self._script_parts).strip()
            if joined:
                self.inline_scripts.append(joined)
            self._in_script = False
            self._script_parts = []

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)
        if self._in_script:
            self._script_parts.append(data)


# ---------------------------------------------------------------------------
# HTTP / 分类基础工具
# ---------------------------------------------------------------------------


def _request(url: str, referer: str = "", peek: int = 0,
             accept: str = "*/*", extra: dict | None = None,
             data: bytes | None = None) -> Request:
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise GenericWebError("仅支持带主机名的 HTTP/HTTPS 地址")
    if parsed.username is not None or parsed.password is not None:
        raise GenericWebError("不支持在 URL 中内嵌用户名 / 密码的地址")
    headers = {"User-Agent": USER_AGENT, "Accept": accept}
    if referer:
        headers["Referer"] = referer
    if extra:
        headers.update(extra)
    if peek:
        headers["Range"] = f"bytes=0-{max(0, peek - 1)}"
    return Request(url, headers=headers, data=data)


def _read_limited(response, limit: int) -> bytes:
    data = response.read(limit + 1)
    if len(data) > limit:
        raise GenericWebError(f"响应超过解析上限 {limit // (1024 * 1024)} MiB")
    return data


def _is_playlist(url: str, content_type: str) -> bool:
    path = urlsplit(url).path.lower()
    return path.endswith(".m3u8") or content_type.split(";", 1)[0].strip().lower() in PLAYLIST_TYPES


def _looks_media(url: str) -> bool:
    return urlsplit(url).path.lower().endswith(MEDIA_SUFFIXES)


def _safe_name(value: str, fallback: str) -> str:
    name = Path(value).name
    name = "".join("_" if ch in '<>:"/\\|?*' or ord(ch) < 32 else ch for ch in name)
    name = name.strip(" .")
    return name or fallback


def _output_name(url: str, title: str, suffix: str) -> str:
    path_name = Path(urlsplit(url).path).name
    if path_name and Path(path_name).suffix.lower() in VIDEO_SUFFIXES:
        return _safe_name(path_name, "video" + suffix)
    if title.strip():
        return _safe_name(title.strip(), "video") + suffix
    return "video" + suffix


def _guess_suffix(url: str, content_type: str) -> str:
    suffix = Path(urlsplit(url).path).suffix.lower()
    if suffix in VIDEO_SUFFIXES:
        return suffix
    guessed = mimetypes.guess_extension(content_type.split(";", 1)[0].strip())
    return guessed if guessed in VIDEO_SUFFIXES else ".mp4"


def _open_with_retry(url: str, referer: str, timeout: float,
                     attempts: int = 3, cancel=None, peek: int = 0,
                     accept: str = "*/*", extra: dict | None = None,
                     data: bytes | None = None):
    """打开网络流；瞬时错误重试，HTTP 4xx/5xx 直接失败。"""
    last: Exception | None = None
    for index in range(attempts):
        if cancel and cancel():
            raise GenericWebCancelled("下载已由用户停止")
        try:
            return urlopen(_request(url, referer, peek=peek, accept=accept,
                                    extra=extra, data=data), timeout=timeout)
        except HTTPError:
            raise  # 确定性错误，不重试
        except (URLError, OSError) as exc:
            last = exc
            if index + 1 < attempts:
                time.sleep(0.4 * (index + 1))
    raise GenericWebError(f"网络请求失败：{getattr(last, 'reason', None) or last}")


def _peek(url: str, referer: str, timeout: float,
          extra: dict | None = None) -> dict:
    """只读前 2 KiB 探测目标：返回 {url, content_type, head}。"""
    try:
        with _open_with_retry(url, referer, timeout, peek=MAX_PEEK_SIZE,
                              extra=extra) as response:
            final_url = response.geturl()
            content_type = response.headers.get("Content-Type", "").lower()
            head = response.read(MAX_PEEK_SIZE)
    except HTTPError as exc:
        if exc.code == 416:  # 服务器不支持 Range：退回普通 GET
            with _open_with_retry(url, referer, timeout, extra=extra) as response:
                final_url = response.geturl()
                content_type = response.headers.get("Content-Type", "").lower()
                head = response.read(MAX_PEEK_SIZE)
        else:
            raise
    return {"url": final_url, "content_type": content_type, "head": head}


def _decode(body: bytes, charset: str) -> str:
    try:
        return body.decode(charset, errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


def _find_media(page_url: str, body: bytes, charset: str) -> tuple[list[str], str]:
    parser = MediaPageParser()
    parser.feed(_decode(body, charset))
    candidates: list[str] = []
    seen: set[str] = set()
    for _priority, raw in sorted(parser.candidates, key=lambda item: item[0]):
        resolved = urljoin(page_url, html.unescape(raw.strip()))
        if urlsplit(resolved).scheme in {"http", "https"} and resolved not in seen:
            seen.add(resolved)
            candidates.append(resolved)
    return candidates, "".join(parser.title_parts).strip()


# ---------------------------------------------------------------------------
# HLS 播放列表解析（支持 AES-128）
# ---------------------------------------------------------------------------


def _parse_playlist(data: bytes, base_url: str) -> tuple[str | None, list[str] | None, dict]:
    """返回 (master 变体 URL | None, 分片列表 | None, 元信息)。

    元信息含 ``key``（AES-128 的 uri/iv/method）与 ``sequence``。仍拒绝非 AES-128
    加密、独立音轨、直播（无 ENDLIST）、BYTERANGE 与 fMP4 MAP。
    """
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise GenericWebError("HLS 播放列表不是有效的 UTF-8 文本") from exc
    lines = [line.strip() for line in text.splitlines()]
    if not any(line == "#EXTM3U" for line in lines):
        raise GenericWebError("该地址没有返回有效的 HLS 播放列表（缺少 #EXTM3U）")

    key_info: dict | None = None
    for line in lines:
        if line.startswith(("#EXT-X-KEY:", "#EXT-X-SESSION-KEY:")):
            content = line.partition(":")[2]
            method_match = re.search(r"(?:^|,)METHOD=([^,]+)", content)
            method = method_match.group(1).strip().upper() if method_match else "NONE"
            if method not in {"NONE", "AES-128"}:
                raise GenericWebError(
                    f"该 HLS 使用 {method} 加密，通用解析不支持；请换用其它线路"
                )
            if method == "AES-128":
                uri_match = re.search(r'(?:^|,)URI="?([^",]+)"?', content)
                if not uri_match:
                    raise GenericWebError("HLS 加密信息缺少 key 地址，无法解密")
                iv_match = re.search(r"(?:^|,)IV=0x([0-9a-fA-F]+)", content)
                iv = bytes.fromhex(iv_match.group(1)) if iv_match else None
                if iv is not None and len(iv) != 16:
                    raise GenericWebError("HLS 加密 IV 长度无效，无法解密")
                key_info = {
                    "uri": urljoin(base_url, html.unescape(uri_match.group(1).strip())),
                    "iv": iv.hex() if iv else "",
                    "method": "AES-128",
                }
        if line.startswith("#EXT-X-MEDIA:") and re.search(
                r"(?:^|[:,])TYPE=AUDIO(?:,|$)", line):
            if re.search(r"(?:^|[:,])URI=", line):
                raise GenericWebError("该 HLS 使用独立音轨，通用解析暂不支持")

    variants: list[tuple[int, str]] = []
    for index, line in enumerate(lines):
        if line.startswith("#EXT-X-STREAM-INF:"):
            match = re.search(r"(?:^|,)BANDWIDTH=(\d+)", line.partition(":")[2])
            next_uri = next(
                (entry for entry in lines[index + 1:] if entry and not entry.startswith("#")),
                None,
            )
            if next_uri:
                variants.append((int(match.group(1)) if match else 0, next_uri))
    if variants:
        bandwidth, uri = max(variants, key=lambda variant: variant[0])
        return urljoin(base_url, uri), None, {"master": True, "bandwidth": bandwidth}

    meta: dict = {"master": False, "segments": 0, "key": key_info, "sequence": 0}
    if not any(line == "#EXT-X-ENDLIST" for line in lines):
        raise GenericWebError("这是直播 / 未完成的 HLS，无法保证下载到完整视频")
    if any(line.startswith("#EXT-X-BYTERANGE") for line in lines):
        raise GenericWebError("该 HLS 使用 BYTERANGE 分片，通用解析暂不支持")
    if any(line.startswith("#EXT-X-MAP:") for line in lines):
        raise GenericWebError("该 HLS 是 fMP4 格式（EXT-X-MAP），通用解析暂不支持")
    sequence_match = next(
        (re.search(r"(\d+)", line) for line in lines
         if line.startswith("#EXT-X-MEDIA-SEQUENCE:")), None,
    )
    if sequence_match:
        meta["sequence"] = int(sequence_match.group(1))
    segments = [urljoin(base_url, line) for line in lines if line and not line.startswith("#")]
    if not segments:
        raise GenericWebError("HLS 播放列表中没有媒体分片")
    if len(segments) > MAX_SEGMENTS:
        raise GenericWebError(f"HLS 分片数超过 {MAX_SEGMENTS} 个，已拒绝解析")
    meta["segments"] = len(segments)
    if key_info:
        meta["encrypted"] = True
    return None, segments, meta


def _follow_variants(url: str, referer: str, timeout: float,
                     extra: dict | None = None) -> tuple[str, bytes, dict]:
    """跟随 master playlist 到最终 media playlist（选最高码率）。"""
    current = url
    data: bytes | None = None
    meta: dict = {"master": False, "segments": 0}
    for _ in range(MAX_VARIANT_DEPTH):
        if data is None:
            with _open_with_retry(current, referer, timeout, extra=extra) as response:
                current = response.geturl()
                data = _read_limited(response, MAX_PLAYLIST_SIZE)
        variant, _segments, meta = _parse_playlist(data, current)
        if variant is None:
            return current, data, meta
        current = variant
        data = None
    raise GenericWebError("HLS master 变体层级过深，已停止解析")


# ---------------------------------------------------------------------------
# 接口链发现：脚本里的接口字符串 + 页面 ID 生成模板候选
# ---------------------------------------------------------------------------


def _fetch_scripts(page_url: str, parser: MediaPageParser,
                   timeout: float) -> list[str]:
    """取内联脚本与前 MAX_SCRIPTS 个外链脚本的文本（限大小）。"""
    texts = list(parser.inline_scripts)
    for raw in parser.script_urls:
        if urlsplit(raw).scheme not in {"http", "https", ""}:
            continue
        if len(texts) >= MAX_SCRIPTS:
            break
        script_url = urljoin(page_url, html.unescape(raw.strip()))
        if urlsplit(script_url).netloc != urlsplit(page_url).netloc:
            continue  # 只读同源脚本，避免把第三方 SDK 全部拉下来
        try:
            with _open_with_retry(script_url, page_url, min(timeout, 15)) as response:
                data = _read_limited(response, MAX_SCRIPT_SIZE)
            texts.append(_decode(data, response.headers.get_content_charset() or "utf-8"))
        except (HTTPError, URLError, OSError, ValueError, GenericWebError):
            continue
        if len(texts) >= MAX_SCRIPTS:
            break
    return texts[:MAX_SCRIPTS]


_STRING_RE = re.compile(
    r"""["'`](https?://[^"'`\s]{4,300}|/(?!/(?:www\.)?w3\.org)[A-Za-z0-9_./?=&%{}:$<>-]{3,300}|[A-Za-z0-9_./-]+\.(?:php|jsp|ashx|aspx|json)[^"'`\s]{0,200})["'`]"""
)
_PATH_RE = re.compile(r"/[A-Za-z0-9_./?=&%{}:$<>-]{3,200}")


def _normalize_candidate(raw: str, page_url: str) -> str:
    raw = html.unescape(raw.strip().rstrip("\\"))
    if raw.startswith("//"):
        raw = urlsplit(page_url).scheme + ":" + raw
    resolved = urljoin(page_url, raw)
    parsed = urlsplit(resolved)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return ""
    if Path(parsed.path).suffix.lower() in STATIC_SUFFIXES:
        return ""
    return resolved.split("#", 1)[0]


def _collect_api_candidates(page_url: str, scripts: list[str],
                            extra_ids: list[str] | None = None) -> list[tuple[int, str]]:
    """从脚本文本收集接口候选，并用页面 ID 生成常见模板路径。"""
    values: list[str] = []
    for text in scripts:
        values.extend(match.group(1) for match in _STRING_RE.finditer(text))
        values.extend(match.group(0) for match in _PATH_RE.finditer(text))

    query = dict(parse_qsl(urlsplit(page_url).query, keep_blank_values=True))
    ids = [value for value in query.values() if re.fullmatch(r"\d{2,12}", value)]
    ids += re.findall(r"(?<!\d)(\d{4,12})(?!\d)", urlsplit(page_url).path)
    ids += [value for value in (extra_ids or []) if re.fullmatch(r"\d{2,12}", value)]
    seen: set[str] = set()
    candidates: list[tuple[int, str]] = []

    def add(raw: str, boost: int = 0) -> None:
        url = _normalize_candidate(raw, page_url)
        if not url or url in seen:
            return
        seen.add(url)
        score = boost + (10 if API_HINTS.search(url) else 0)
        # 媒体地址不是接口，降到末尾（但仍可由 media 提取逻辑命中）
        if _looks_media(url):
            score -= 8
        candidates.append((score, url))

    for raw in values:
        add(raw)
    # 脚本里常见的拼接写法："/api/videos/" + id + "/playback" —— 用页面 ID 补模板
    for item_id in dict.fromkeys(ids):
        templates = (
            f"{urljoin(page_url, '/')}api/videos/{item_id}/playback",
            f"{urljoin(page_url, '/')}api/video/{item_id}/playback",
            f"{urljoin(page_url, '/')}api/videos/{item_id}",
            f"{urljoin(page_url, '/')}api/video/{item_id}",
            f"{urljoin(page_url, '/')}api/playback/{item_id}",
            f"{urljoin(page_url, '/')}api/play/{item_id}",
            f"{urljoin(page_url, '/')}api/videos/playback?id={item_id}",
            f"{urljoin(page_url, '/')}api/video/playback?id={item_id}",
            f"{urljoin(page_url, '/')}api/videos/{item_id}/manifest",
        )
        for index, template in enumerate(templates):
            add(template, boost=6 - min(5, index // 2))
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[:MAX_API_CANDIDATES]


def _cdn_headers(payload) -> dict:
    """从接口 JSON 提取 CDN 防盗链请求头（如 x-cdn-auth / x-cdn-app）。"""
    def walk(node, depth: int = 0) -> dict:
        if depth > 8:
            return {}
        if isinstance(node, dict):
            auth_key = node.get("authKey") or node.get("auth_key")
            auth_value = node.get("authValue") or node.get("auth_value")
            if auth_key and auth_value:
                found = {str(auth_key): str(auth_value)}
                if node.get("app"):
                    found["x-cdn-app"] = str(node["app"])
                return found
            for value in node.values():
                found = walk(value, depth + 1)
                if found:
                    return found
        elif isinstance(node, list):
            for value in node:
                found = walk(value, depth + 1)
                if found:
                    return found
        return {}

    return walk(payload)


def _with_params(url: str, tokens: dict) -> str:
    """把上一跳的 id/timestamp/key 等参数补到下一跳接口。"""
    parsed = urlsplit(url)
    existing = dict(parse_qsl(parsed.query, keep_blank_values=True))
    added = False
    for key, value in tokens.items():
        lowered = key.lower()
        if lowered in {"id", "key", "timestamp", "time", "auth", "token", "sign"}:
            target = {"key": "key", "time": "timestamp"}.get(lowered, lowered)
            if target not in existing and str(value):
                existing[target] = str(value)[:128]
                added = True
    if not added:
        return url
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path,
                       urlencode(existing), parsed.fragment))


def _probe_api(url: str, referer: str, timeout: float,
               body: dict | None = None) -> tuple[dict | str | None, bool]:
    """请求一个接口，返回 (解析后的 JSON / m3u8 文本, 是否是 JSON)。

    body 不为 None 时用 POST + application/json（不少站点的播放接口只收 POST）；
    失败返回 (None, False)，由调用方继续尝试其它候选。
    """
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    try:
        with _open_with_retry(
                url, referer, min(timeout, 20), attempts=2,
                accept="application/json, text/plain, */*", data=payload,
                extra={"Content-Type": "application/json"} if payload else None) as response:
            final_url = response.geturl()
            content_type = response.headers.get("Content-Type", "").lower()
            data = _read_limited(response, MAX_API_SIZE)
    except (HTTPError, URLError, OSError, ValueError, GenericWebError):
        return None, False
    stripped = data.lstrip()
    if stripped.startswith(b"#EXTM3U"):
        return _decode(data, "utf-8"), False
    if "json" in content_type or stripped[:1] in {b"{", b"["}:
        try:
            payload = json.loads(data.decode("utf-8-sig", errors="replace"))
            if isinstance(payload, (dict, list)):
                if isinstance(payload, dict):
                    payload["_api_url"] = final_url
                return payload, True
        except (ValueError, TypeError):
            pass
    return None, False


def _scan_payload(node, base_url: str, media: list[str], segments: list[str],
                  tokens: dict, next_apis: list[str], key: str = "",
                  depth: int = 0) -> None:
    """递归扫描接口响应：提取媒体地址 / TS 列表 / token / 下一跳接口。"""
    if depth > 8:
        return
    if isinstance(node, str):
        value = node.strip()
        if value.startswith("#EXTM3U"):
            media.append("playlist_text:" + value)
            return
        # 只处理看起来像 URL / 路径的字符串，避免把标题等普通文本当成接口
        if not (value.startswith(("/", "http://", "https://"))
                or re.match(r"^[\w./-]+\.(?:php|jsp|ashx|aspx|json)(?:\?|$)", value)):
            return
        candidate = _normalize_candidate(value, base_url)
        if not candidate:
            return
        if _looks_media(candidate) or _is_playlist(candidate, ""):
            media.append(candidate)
        elif NEXT_API_HINTS.search(candidate) and MEDIA_KEY_HINTS.search(key):
            next_apis.append(candidate)
        return
    if isinstance(node, list):
        ts_urls = []
        for index, item in enumerate(node):
            if isinstance(item, str):
                candidate = _normalize_candidate(item, base_url)
                if candidate and Path(urlsplit(candidate).path).suffix.lower() == ".ts":
                    ts_urls.append(candidate)
            else:
                _scan_payload(item, base_url, media, segments, tokens, next_apis,
                              key=f"{key}[{index}]", depth=depth + 1)
        if ts_urls:
            segments.extend(ts_urls)
        return
    if isinstance(node, dict):
        for item_key, value in node.items():
            if item_key == "_api_url":
                continue
            if isinstance(value, (str, int, float)) and TOKEN_KEY_HINTS.match(str(item_key)):
                text = str(value).strip()
                if text and len(text) <= 128:
                    tokens[item_key] = text
            _scan_payload(value, base_url, media, segments, tokens, next_apis,
                          key=str(item_key), depth=depth + 1)


def _resolve_api_chain(
    page_url: str, body: bytes, charset: str, timeout: float,
) -> dict:
    """接口链兜底：从页面脚本发现接口 → 请求 JSON → 递归找 m3u8 / TS 列表。"""
    parser = MediaPageParser()
    parser.feed(_decode(body, charset))
    scripts = _fetch_scripts(page_url, parser, timeout)
    queue = [(0, url) for _score, url in _collect_api_candidates(page_url, scripts)]
    seen: set[str] = set()
    requests = 0
    post_attempts = 0
    known_tokens: dict = {}
    cdn_headers: dict = {}
    collected_segments: list[str] = []
    title = "".join(parser.title_parts).strip()
    last_reason = "页面脚本中没有发现可用的播放接口"

    while queue and requests < MAX_API_REQUESTS:
        depth, api_url = queue.pop(0)
        if api_url in seen or depth > MAX_CHAIN_DEPTH:
            continue
        seen.add(api_url)
        requests += 1
        payload, is_json = _probe_api(api_url, page_url, timeout)
        if payload is None and post_attempts < 8:
            # 大量站点的播放接口只接受 POST JSON（本案例 /api/videos/{id}/playback 即如此）
            post_attempts += 1
            post_body = {
                key: known_tokens[key]
                for key in ("id", "video_id", "video_key", "key", "timestamp")
                if key in known_tokens
            }
            payload, is_json = _probe_api(api_url, page_url, timeout, body=post_body)
        if payload is None:
            continue

        media: list[str] = []
        segments: list[str] = []
        tokens: dict = {}
        next_apis: list[str] = []
        cdn_headers: dict = {}
        if is_json:
            _scan_payload(payload, api_url, media, segments, tokens, next_apis)
            known_tokens.update(tokens)
            cdn_headers = _cdn_headers(payload)
            if payload.get("status") not in (None, 0, 1, "1", "ok", "success"):
                last_reason = "接口返回失败状态"
        else:
            media.append(str(payload))

        # m3u8 文本直接嵌在接口响应里：缓存成本地可解析的 data URL 分支
        for candidate in media:
            if candidate.startswith("playlist_text:"):
                text = candidate.split(":", 1)[1]
                urls = re.findall(r"(?m)^(https?://[^\s]+)$", text)
                valid = [url for url in urls if _looks_media(url)]
                if valid:
                    segments = list(dict.fromkeys(valid))
                    media = []
                    break

        if segments:
            found = _confirm_segments(segments, page_url, page_url, timeout, cdn_headers)
            if found:
                return _ts_list_plan(found, page_url, page_url, title, cdn_headers)
        for candidate in media:
            found = _confirm_media(candidate, page_url, page_url, timeout, title, cdn_headers)
            if found:
                return found
        # 没拿到媒体：把 token 转发给下一跳，并把脚本里发现的接口续入队列
        for nxt in next_apis:
            if nxt not in seen:
                queue.append((depth + 1, _with_params(nxt, tokens)))
        collected_segments.extend(segments)
        # 接口可能返回与页面 URL 不同的真实 ID（页面用 slug 时尤其常见）：
        # 只有出现「新 ID」才再生成一轮模板，避免把请求预算浪费在同模板的不同 query 上。
        token_id = str(tokens.get("id") or tokens.get("video_id")
                       or tokens.get("key") or "").strip()
        if token_id.isdigit() and token_id not in page_url:
            for _score, url in _collect_api_candidates(
                    page_url, scripts, extra_ids=[token_id])[:8]:
                enriched = _with_params(url, tokens)
                if enriched not in seen:
                    queue.append((depth + 1, enriched))
        last_reason = "接口链中未找到 m3u8 / TS 分片列表 / 媒体直链"

    # 聚合多地出现的分片（例如分页接口返回多批 TS）
    if collected_segments:
        found = _confirm_segments(collected_segments, page_url, page_url, timeout, cdn_headers)
        if found:
            return _ts_list_plan(found, page_url, page_url, title, cdn_headers)
    return {"status": "skip", "reason": last_reason}


def _confirm_media(candidate: str, api_url: str, page_url: str,
                   timeout: float, title: str = "",
                   headers: dict | None = None) -> dict | None:
    """确认接口提取出来的候选确实是 m3u8 / 媒体，并返回 resolve 结果。"""
    if candidate.startswith("playlist_text:"):
        return None
    try:
        peeked = _peek(candidate, api_url, min(timeout, 15), extra=headers)
    except (HTTPError, URLError, OSError, ValueError, GenericWebError):
        return None
    if _is_playlist(peeked["url"], peeked["content_type"]) or peeked["head"].lstrip().startswith(b"#EXTM3U"):
        try:
            media_url, _unused, meta = _follow_variants(
                peeked["url"], api_url, timeout, extra=headers)
        except (HTTPError, URLError, OSError, ValueError, GenericWebError):
            return None
        return {
            "status": "ok", "kind": "hls", "media_url": media_url,
            "page_url": page_url, "referer": api_url,
            "title": title, "candidates": [media_url], "ext": ".ts", "playlist": meta,
            "headers": headers or {},
        }
    if peeked["content_type"].startswith("video/") or Path(urlsplit(peeked["url"]).path).suffix.lower() in VIDEO_SUFFIXES:
        return {
            "status": "ok", "kind": "direct", "media_url": peeked["url"],
            "page_url": page_url, "referer": api_url, "title": title,
            "candidates": [peeked["url"]],
            "ext": _guess_suffix(peeked["url"], peeked["content_type"]), "playlist": None,
            "headers": headers or {},
        }
    return None


def _confirm_segments(segments: list[str], api_url: str, page_url: str,
                      timeout: float, headers: dict | None = None) -> list[str]:
    """抽样确认分片列表能访问（最多前 2 个），避免把随机字符串当成 TS 列表。"""
    unique = list(dict.fromkeys(segments))
    if not unique or len(unique) > MAX_SEGMENTS:
        return []
    for candidate in unique[:2]:
        try:
            _peek(candidate, api_url, min(timeout, 12), extra=headers)
        except (HTTPError, URLError, OSError, ValueError, GenericWebError):
            return []
    return unique


def _ts_list_plan(segments: list[str], api_url: str, page_url: str,
                  title: str, headers: dict | None = None) -> dict:
    return {
        "status": "ok", "kind": "ts_list", "media_url": segments[0],
        "page_url": page_url, "referer": api_url, "title": title,
        "candidates": segments[:20], "segments": segments,
        "ext": ".ts", "playlist": {"master": False, "segments": len(segments)},
        "headers": headers or {},
    }


# ---------------------------------------------------------------------------
# 对外入口：resolve（只读解析） + download（流式落盘）
# ---------------------------------------------------------------------------

_CACHE: dict[str, tuple[float, dict]] = {}
_CACHE_TTL = 120.0
_CACHE_MAX = 24


def _cache_get(url: str) -> dict | None:
    hit = _CACHE.get(url)
    if not hit or time.time() - hit[0] > _CACHE_TTL:
        _CACHE.pop(url, None)
        return None
    return dict(hit[1])


def _cache_put(url: str, result: dict) -> None:
    if len(_CACHE) >= _CACHE_MAX:
        oldest = min(_CACHE, key=lambda key: _CACHE[key][0])
        _CACHE.pop(oldest, None)
    _CACHE[url] = (time.time(), dict(result))


def resolve(url: str, *, timeout: float = 30, use_cache: bool = True) -> dict:
    """解析任意 http(s) 地址，返回 ``status='ok'|'skip'`` 的结果字典。

    ok 时 kind 为 ``direct`` / ``hls`` / ``ts_list``；skip 时含 reason，调用方回退
    yt-dlp。本函数不写文件。
    """
    url = (url or "").strip()
    try:
        parsed = urlsplit(url)
    except ValueError:
        return {"status": "skip", "reason": "地址格式无效"}
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return {"status": "skip", "reason": "仅支持 HTTP/HTTPS 地址"}
    if parsed.username or parsed.password:
        return {"status": "skip", "reason": "不支持 URL 内嵌用户名 / 密码"}
    if use_cache:
        cached = _cache_get(url)
        if cached:
            return cached

    result: dict
    try:
        with urlopen(_request(url), timeout=timeout) as response:
            final_url = response.geturl()
            content_type = response.headers.get("Content-Type", "").lower()
            is_html = content_type.startswith("text/html")
            if _is_playlist(final_url, content_type):
                playlist = _read_limited(response, MAX_PLAYLIST_SIZE)
                media_url, _segments, meta = _follow_variants(final_url, "", timeout)
                result = {
                    "status": "ok", "kind": "hls", "media_url": media_url,
                    "page_url": url, "referer": "", "title": "", "candidates": [media_url],
                    "ext": ".ts", "playlist": meta,
                }
            elif not is_html and (
                    content_type.startswith("video/")
                    or Path(urlsplit(final_url).path).suffix.lower() in VIDEO_SUFFIXES):
                result = {
                    "status": "ok", "kind": "direct", "media_url": final_url,
                    "page_url": url, "referer": "", "title": "", "candidates": [final_url],
                    "ext": _guess_suffix(final_url, content_type), "playlist": None,
                }
            else:
                charset = response.headers.get_content_charset() or "utf-8"
                body = _read_limited(response, MAX_DOCUMENT_SIZE)
                candidates, title = _find_media(final_url, body, charset)
                found = None
                for candidate in candidates:
                    try:
                        peeked = _peek(candidate, final_url, min(timeout, 15))
                    except (HTTPError, URLError, OSError, ValueError, GenericWebError):
                        continue
                    found = _confirm_media_from_peek(
                        peeked, final_url, url, title, candidates, timeout)
                    if found:
                        break
                if found:
                    result = found
                elif is_html or content_type.startswith(("text/plain", "application/json")):
                    # 页面里没有直接媒体：进入接口链发现
                    result = _resolve_api_chain(final_url, body, charset, timeout)
                else:
                    result = {"status": "skip",
                              "reason": f"不支持的内容类型：{content_type.split(';', 1)[0] or '未知'}"}
    except (GenericWebError, HTTPError, URLError, OSError, ValueError) as exc:
        reason = str(getattr(exc, "reason", None) or exc)
        result = {"status": "skip", "reason": reason[:200]}
    if use_cache:
        _cache_put(url, result)
    return result


def _confirm_media_from_peek(peeked: dict, page_url: str, original_url: str,
                             title: str, candidates: list[str], timeout: float) -> dict | None:
    if _is_playlist(peeked["url"], peeked["content_type"]) or peeked["head"].lstrip().startswith(b"#EXTM3U"):
        try:
            media_url, _unused, meta = _follow_variants(peeked["url"], page_url, timeout)
        except (HTTPError, URLError, OSError, ValueError, GenericWebError):
            return None
        return {
            "status": "ok", "kind": "hls", "media_url": media_url,
            "page_url": original_url, "referer": page_url, "title": title,
            "candidates": candidates, "ext": ".ts", "playlist": meta,
        }
    if peeked["content_type"].startswith("video/") or Path(urlsplit(peeked["url"]).path).suffix.lower() in VIDEO_SUFFIXES:
        return {
            "status": "ok", "kind": "direct", "media_url": peeked["url"],
            "page_url": original_url, "referer": page_url, "title": title,
            "candidates": candidates,
            "ext": _guess_suffix(peeked["url"], peeked["content_type"]), "playlist": None,
        }
    return None


def resolve_list(url: str, *, timeout: float = 30) -> dict | None:
    """把网页里的全部媒体候选解析成列表预览结构（列表模式兜底）。"""
    url = (url or "").strip()
    try:
        with urlopen(_request(url), timeout=timeout) as response:
            final_url = response.geturl()
            content_type = response.headers.get("Content-Type", "").lower()
            if not content_type.startswith(("text/html", "text/plain")):
                return None
            charset = response.headers.get_content_charset() or "utf-8"
            body = _read_limited(response, MAX_DOCUMENT_SIZE)
    except (HTTPError, URLError, OSError, ValueError, GenericWebError):
        return None
    candidates, title = _find_media(final_url, body, charset)
    videos: list[dict] = []
    seen: set[str] = set()
    for candidate in candidates:
        try:
            peeked = _peek(candidate, final_url, min(timeout, 15))
        except (HTTPError, URLError, OSError, ValueError, GenericWebError):
            continue
        playable = (
            _is_playlist(peeked["url"], peeked["content_type"])
            or peeked["head"].lstrip().startswith(b"#EXTM3U")
            or peeked["content_type"].startswith("video/")
            or Path(urlsplit(peeked["url"]).path).suffix.lower() in VIDEO_SUFFIXES
        )
        if not playable or peeked["url"] in seen:
            continue
        seen.add(peeked["url"])
        videos.append({
            "url": peeked["url"],
            "title": Path(urlsplit(peeked["url"]).path).name or f"视频 {len(videos) + 1}",
            "thumbnail": "", "duration": 0,
        })
    if not videos:
        single = resolve(url, timeout=timeout)
        if single.get("status") == "ok" and single.get("kind") in {"hls", "ts_list"}:
            return {
                "title": title or single.get("title") or "网页视频列表",
                "videos": [{
                    "url": url, "title": title or Path(urlsplit(url).path).name or "视频 1",
                    "thumbnail": "", "duration": 0,
                }],
            }
        return None
    return {"title": title or "网页视频列表", "videos": videos}


# ---------------------------------------------------------------------------
# AES-128 解密
# ---------------------------------------------------------------------------


def _aes_decryptor(key: bytes, iv: bytes):
    """返回 AES-128-CBC 解密器；缺依赖时抛出可理解的 GenericWebError。"""
    if len(key) != 16:
        raise GenericWebError("HLS key 长度不是 16 字节，无法解密")
    if len(iv) != 16:
        raise GenericWebError("HLS IV 长度不是 16 字节，无法解密")
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        return Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    except ImportError:
        pass
    try:
        from Cryptodome.Cipher import AES
        return AES.new(key, AES.MODE_CBC, iv).decrypt
    except ImportError as exc:
        raise GenericWebError(
            "该视频使用 AES-128 加密，但缺少解密依赖 cryptography，无法完成下载"
        ) from exc


def _load_key(key_info: dict, referer: str, timeout: float,
              extra: dict | None = None) -> bytes:
    uri = str(key_info.get("uri") or "")
    if not uri.startswith(("http://", "https://")):
        raise GenericWebError("HLS key 地址无效，无法解密")
    with _open_with_retry(uri, referer, min(timeout, 30), attempts=2,
                          extra=extra) as response:
        data = _read_limited(response, 1024)
    if len(data) != 16:
        raise GenericWebError("HLS key 内容长度异常（应为 16 字节）")
    return data


def _strip_pkcs7(data: bytes) -> bytes:
    """去掉 HLS AES-128 分片末尾的 PKCS#7 填充。

    RFC 8216 的 AES-128 用 CBC + PKCS#7：分片明文不是 16 字节整数倍时会补 1~16
    字节。解密后必须剥掉，否则每片末尾的填充字节会插进 TS 流，破坏 188 字节包
    对齐，导致后续分片全部错位（表现为 ffmpeg 报 ADTS 头错误、播放器无法解码）。
    只有末尾 pad 个字节全部等于 pad 时才视为填充，避免误删正常媒体数据。
    """
    if not data:
        return data
    pad = data[-1]
    if 1 <= pad <= 16 and len(data) >= pad and data[-pad:] == bytes([pad]) * pad:
        return data[:-pad]
    return data


def _decrypt_segment(data: bytes, key: bytes, iv_hex: str, sequence: int) -> bytes:
    """解密单个完整分片并去填充；调用方须在写入前对每个分片单独调用。"""
    iv = bytes.fromhex(iv_hex) if iv_hex else sequence.to_bytes(16, "big")
    decryptor = _aes_decryptor(key, iv)
    if callable(getattr(decryptor, "update", None)):
        plain = decryptor.update(data) + decryptor.finalize()
    else:
        plain = decryptor(data)
    return _strip_pkcs7(plain)


# ---------------------------------------------------------------------------
# download：直链 / HLS / TS 列表统一走 .part 原子转正
# ---------------------------------------------------------------------------


def download(
    info: dict,
    output: Path,
    *,
    progress=None,
    cancel=None,
    timeout: float = 60,
    skip_existing: bool = False,
) -> Path:
    """把 resolve() 的 ok 结果流式下载到 output（原子转正）。

    - progress(done_bytes, total_bytes, seg_index, seg_count)：进度回调；
    - cancel() -> bool：返回 True 时抛 GenericWebCancelled 并清理半成品；
    - 已存在 output 且 skip_existing=True 时直接返回，不覆盖。
    """
    output = Path(output)
    if skip_existing and output.is_file() and output.stat().st_size > 0:
        return output
    media_url = str(info.get("media_url") or "")
    referer = str(info.get("referer") or "")
    extra_headers = info.get("headers") or {}
    if not media_url.startswith(("http://", "https://")):
        raise GenericWebError("媒体地址无效，无法下载")

    temporary: Path | None = None
    done = 0
    total = 0

    def _check_cancel() -> None:
        if cancel and cancel():
            raise GenericWebCancelled("下载已由用户停止")

    def _report(index: int = 0, count: int = 0) -> None:
        if progress:
            progress(done, total, index, count)

    try:
        output.parent.mkdir(parents=True, exist_ok=True)
        try:
            with output.open("xb"):
                pass
        except FileExistsError as exc:
            raise GenericWebError(f"目标文件已存在，拒绝覆盖：{output.name}") from exc
        try:
            descriptor, temp_name = tempfile.mkstemp(
                prefix=output.name + ".", suffix=".part", dir=str(output.parent))
        except Exception:
            output.unlink(missing_ok=True)
            raise
        os.close(descriptor)
        temporary = Path(temp_name)

        kind = info.get("kind")
        if kind in {"hls", "ts_list"}:
            key: bytes | None = None
            iv_hex = ""
            sequence = 0
            if kind == "ts_list":
                segments = list(info.get("segments") or [])
                if not segments:
                    raise GenericWebError("TS 分片列表为空")
                if len(segments) > MAX_SEGMENTS:
                    raise GenericWebError(f"TS 分片数超过 {MAX_SEGMENTS} 个，已拒绝下载")
            else:
                media_playlist, _data, meta = _follow_variants(
                    media_url, referer, min(timeout, 30), extra=extra_headers)
                with _open_with_retry(media_playlist, referer, min(timeout, 30),
                                      cancel=cancel, extra=extra_headers) as response:
                    playlist_data = _read_limited(response, MAX_PLAYLIST_SIZE)
                parsed = _parse_playlist(playlist_data, media_playlist)
                segments = parsed[1] or []
                meta = parsed[2]
                if not segments:
                    raise GenericWebError("HLS 播放列表中没有可下载的分片")
                key_info = meta.get("key") or {}
                if key_info:
                    key = _load_key(key_info, referer, timeout, extra=extra_headers)
                    iv_hex = str(key_info.get("iv") or "")
                    sequence = int(meta.get("sequence") or 0)

            with temporary.open("wb") as target:
                for index, segment in enumerate(segments, start=1):
                    _check_cancel()
                    buffer = bytearray()
                    with _open_with_retry(segment, referer, timeout, cancel=cancel,
                                          extra=extra_headers) as response:
                        while True:
                            _check_cancel()
                            chunk = response.read(CHUNK_SIZE)
                            if not chunk:
                                break
                            buffer.extend(chunk)
                    piece = bytes(buffer)
                    if key is not None:
                        # 必须按「整个分片」解密后去 PKCS#7 填充，再写进合并文件；
                        # 按流式 chunk 逐段解密会把填充留在分片边界，破坏 TS 包对齐。
                        piece = _decrypt_segment(piece, key, iv_hex, sequence + index - 1)
                    if not piece:
                        raise GenericWebError(f"第 {index} 个分片解密后为空，已停止以免产出坏文件")
                    target.write(piece)
                    done += len(piece)
                    _report(index, len(segments))
        else:
            with _open_with_retry(media_url, referer, timeout, cancel=cancel,
                                  extra=extra_headers) as response:
                try:
                    total = int(response.headers.get("Content-Length") or 0)
                except (TypeError, ValueError):
                    total = 0
                with temporary.open("wb") as target:
                    while True:
                        _check_cancel()
                        chunk = response.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        target.write(chunk)
                        done += len(chunk)
                        _report()

        if temporary.stat().st_size == 0:
            raise GenericWebError("下载到的媒体文件为空")
        os.replace(temporary, output)
        temporary = None
        return output
    except Exception:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
        try:
            output.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def remux_ts_to_mp4(source: Path, ffmpeg: str) -> Path:
    """把合并好的 TS 无损重封装为 MP4（-c copy，不重编码、不损画质）。

    浏览器 <video> 不支持 MPEG-TS 容器，且 TS 直接上传网盘后其它设备也常播不了；
    下载完成后立即 remux 成 MP4，播放器与网盘都能直接用。失败时抛错由调用方保留
    原 TS（下载本身仍然算成功）。

    - 目标 MP4 已存在且非空时直接返回，不重复转换、不删源文件（skip_existing 场景）；
    - 写 <name>.mp4.part，成功后原子转正并删除源 TS；
    - ffmpeg 调用带 -nostdin 且限时，避免异常时挂住下载线程。
    """
    source = Path(source)
    if not source.is_file():
        raise GenericWebError("待转换的 TS 文件不存在")
    target = source.with_suffix(".mp4")
    if target.is_file() and target.stat().st_size > 0:
        return target
    temporary = target.with_name(target.name + ".part")
    temporary.unlink(missing_ok=True)
    cmd = [
        ffmpeg, "-hide_banner", "-nostats", "-nostdin", "-y",
        "-i", str(source), "-map", "0:v:0", "-map", "0:a:0?",
        "-c", "copy", "-movflags", "+faststart", "-f", "mp4", str(temporary),
    ]
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=1800,
            encoding="utf-8", errors="ignore",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        temporary.unlink(missing_ok=True)
        raise GenericWebError(f"启动 TS 转 MP4 失败：{exc}") from exc
    if proc.returncode != 0 or not temporary.is_file() or temporary.stat().st_size == 0:
        temporary.unlink(missing_ok=True)
        raise GenericWebError(
            "TS 转 MP4 失败：" + (proc.stderr or "").strip()[-300:]
        )
    os.replace(temporary, target)
    try:
        source.unlink(missing_ok=True)
    except OSError:
        pass
    return target
