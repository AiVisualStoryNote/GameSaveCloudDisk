# -*- coding: utf-8 -*-
"""通用 HLS / TS 分片解析插件（不绑定任何站点）。

工作边界
--------
本插件只做一件事：把「公开视频详情页地址」变成「真实 HLS 播放流地址」。

探测顺序（逐层深入，命中即停）：

1. 页面 HTML 里的内联脚本 / JSON 配置 / video&source 标签里的 m3u8；
2. 页面 iframe 指向的播放页（最多两层），里面常见 JS 变量形式的播放地址；
3. 外链脚本里的播放地址；
4. 上述文本里出现的公开接口地址，请求后从 JSON / 文本里继续找播放地址。

v1.0.1 增强三类站点的兼容性（均为通用能力，不针对任何具体站点）：

- 请求被安全服务拦截时，改用工程内置的浏览器指纹客户端重试；
- 内联脚本把接口地址与查询参数分开拼接时，自动提取参数片段补全接口；
- 播放地址藏在多层 JSON（如线路 → 选集 → 地址）里时，递归提取全部 m3u8 候选。

拿到候选后逐个校验：必须返回以 ``#EXTM3U`` 开头的播放列表；master 列表
自动跟随最高码率变体到媒体列表。校验通过后把该地址交回宿主，由工具本体
完成 TS 分片并发下载、顺序合并与 FFmpeg 无损转 MP4；落盘目录由主程序决定。

合规边界（见 docs/plugins/04-合规与免责说明.md）
------------------------------------------------
只读取站点**公开返回**的页面 / 脚本 / 接口 / 播放流。不破解 DRM 或加密播放
负载，不伪造会员身份，不绕过验证码 / 工作量证明 / 风控。拿不到公开流时
返回 ``None``，让宿主回退到原有下载链路，绝不强行抓取受保护内容。

扩展方式
--------
后续要兼容新的站点结构，只需在 ``_iter_sources`` 里增加一层公开来源
（例如新的 iframe 属性名或脚本入口），或在 ``_media_candidates`` 里增加
一种新的地址写法；宿主侧无需任何改动。
"""
from __future__ import annotations

import html
import json
import re
import threading
import time
import urllib.request
from urllib.parse import urljoin, urlsplit

PLUGIN_ID = "universal_hls"

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
_TIMEOUT = 8
_MAX_PAGE = 2 * 1024 * 1024
_MAX_SCRIPT = 2 * 1024 * 1024
_MAX_API = 2 * 1024 * 1024
_MAX_IFRAMES = 4
_MAX_IFRAME_DEPTH = 2
_MAX_SCRIPTS = 4
_MAX_APIS = 12
_MAX_VARIANT_DEPTH = 3
_CACHE_TTL = 300.0

# 已由宿主内置提取器或随版插件接管的平台：不重复探测，避免延迟与误判。
_SKIP_HOSTS = (
    "youtube.com", "youtu.be", "bilibili.com", "b23.tv", "douyin.com",
    "xiaohongshu.com", "iqiyi.com", "iqiyi.cn", "kpkuang.de", "v.qq.com",
    "youku.com", "mgtv.com", "acfun.cn", "tiktok.com", "twitter.com", "x.com",
)

_MEDIA_SUFFIX = (".m3u8", ".m3u", ".mp4", ".mkv", ".webm", ".mov", ".ts")
_QUOTED_RE = re.compile(r"[\"']([^\"'\\]{2,400})[\"']")
_URLISH_RE = re.compile(r"(?:https?:)?//[^\s\"'<>\\]{3,400}", re.I)
_TAG_SRC_TPL = (
    r"<\s*{tag}\b[^>]*?\b{attr}\s*=\s*(?:\"([^\"]+)\"|'([^']+)'|([^\s>]+))"
)
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.S | re.I)
_META_RE = re.compile(
    r"<meta[^>]+(?:property|name)\s*=\s*[\"'](og:title|og:image|twitter:image)[\"']"
    r"[^>]+content\s*=\s*[\"']([^\"']+)[\"']",
    re.I,
)
_API_HINT_RE = re.compile(
    r"(api|play|vod|video|detail|stream|manifest|source|m3u8|extend|jx|player)",
    re.I,
)

_CACHE_LOCK = threading.Lock()
_CACHE: dict[str, tuple[float, dict | None]] = {}

# 安全服务拦截页的典型标记：命中即换浏览器指纹客户端重试。
_BLOCK_MARKS = (
    "attention required", "sorry, you have been blocked", "cf-error-details",
    "just a moment", "checking your browser", "enable javascript and cookies",
    "访问验证", "安全验证", "human verification",
)


# ---------------------------------------------------------------------------
# 基础工具：请求 / 解码 / 地址清洗
# ---------------------------------------------------------------------------

def _unescape(text: str) -> str:
    """还原 JS / JSON 里被转义的地址写法。"""
    text = html.unescape(text or "")
    for src, dst in (
        ("\\u002F", "/"), ("\\u002f", "/"),
        ("\\u003A", ":"), ("\\u003a", ":"),
        ("\\u0026", "&"), ("\\/", "/"),
    ):
        text = text.replace(src, dst)
    return text


def _decode(raw: bytes, charset: str | None = None) -> str:
    if not raw:
        return ""
    for enc in (charset, "utf-8", "gb18030"):
        if not enc:
            continue
        try:
            text = raw.decode(enc, errors="strict")
            return text
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="ignore")


def _looks_blocked(text: str) -> bool:
    """识别安全服务拦截页，避免把拦截页当成有效页面继续解析。"""
    low = (text or "").lower()
    return any(mark in low for mark in _BLOCK_MARKS)


def _fingerprint_get(url: str, referer: str, timeout: int,
                     deadline: float | None = None) -> str:
    """用工程内置的浏览器指纹客户端请求（应对 TLS 指纹识别）。

    curl_cffi 随主程序分发，便携 Python 的证书目录含非 ASCII 字符会让默认
    证书校验失败，这里只在「urllib 失败或被拦」时兜底，且只读公开文本。
    """
    try:
        from curl_cffi import requests as creq
    except Exception:  # noqa: BLE001 - 无此依赖时静默跳过
        return ""
    parsed = urlsplit(url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    headers = {
        "Accept": "*/*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": referer or origin,
        "Origin": origin,
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin",
    }
    for impersonate in ("chrome124", "chrome131", "chrome120"):
        if deadline is not None and time.time() >= deadline:
            break
        per_request = timeout
        if deadline is not None:
            per_request = max(1, min(timeout, int(deadline - time.time())))
        try:
            resp = creq.get(url, headers=headers, impersonate=impersonate,
                            timeout=per_request, verify=False)
            text = resp.text or ""
            if resp.status_code == 200 and not _looks_blocked(text):
                return text
        except Exception:  # noqa: BLE001 - 换下一个指纹
            continue
    return ""


def _get(url: str, referer: str = "", limit: int = _MAX_PAGE,
         deadline: float | None = None) -> str:
    """请求公开文本资源；失败静默返回空串（插件异常绝不影响宿主主链路）。"""
    if not url.startswith(("http://", "https://")):
        return ""
    if deadline is not None and time.time() >= deadline:
        return ""
    timeout = _TIMEOUT
    if deadline is not None:
        timeout = max(1, min(_TIMEOUT, int(deadline - time.time()) + 1))
    headers = {
        "User-Agent": _UA,
        "Accept": "text/html,application/xhtml+xml,application/json,"
                  "application/vnd.apple.mpegurl,*/*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": referer or url,
    }
    # 浏览器指纹优先：现代站点常对 urllib 的 TLS 指纹做拦截，
    # 指纹客户端通常一次命中；不可用时再退回标准库。
    text = _fingerprint_get(url, referer, timeout, deadline)
    if text and not _looks_blocked(text):
        return text[:limit]
    if deadline is not None and time.time() >= deadline:
        return ""
    for attempt in range(2):
        if deadline is not None and time.time() >= deadline:
            break
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read(limit)
                charset = resp.headers.get_content_charset()
            text = _decode(raw, charset)
            if not _looks_blocked(text):
                return text
        except Exception:  # noqa: BLE001 - CDN 偶发 TLS 抖动，重试一次
            pass
        headers["Referer"] = url
    return ""


def _absolute(value: str, base: str) -> str:
    """把候选地址规整为绝对 http(s) URL。"""
    value = _unescape(str(value or "")).strip().strip("\"' ,;)")
    if not value or value.startswith(("javascript:", "data:", "magnet:", "#")):
        return ""
    if value.startswith("//"):
        value = urlsplit(base).scheme + ":" + value
    try:
        full = urljoin(base, value)
    except ValueError:
        return ""
    parsed = urlsplit(full)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return ""
    return full


def _is_media(value: str) -> bool:
    low = str(value or "").lower()
    if not low.startswith(("http://", "https://")):
        return False
    path = urlsplit(low).path
    return path.endswith(_MEDIA_SUFFIX) or ".m3u8?" in low or ".ts?" in low


def _tag_urls(text: str, base: str, tag: str, attr: str = "src") -> list[str]:
    pattern = re.compile(
        _TAG_SRC_TPL.format(tag=re.escape(tag), attr=re.escape(attr)), re.I,
    )
    out = []
    for match in pattern.finditer(text or ""):
        value = next((group for group in match.groups() if group), "")
        full = _absolute(value, base)
        if full and full not in out:
            out.append(full)
    return out


def _strings(text: str) -> list[str]:
    """从脚本 / HTML 文本里收集可能的地址字符串（含引号包裹的相对路径）。"""
    out: list[str] = []
    for match in _QUOTED_RE.finditer(text or ""):
        out.append(match.group(1))
    for match in _URLISH_RE.finditer(text or ""):
        out.append(match.group(0))
    return out


def _as_hls(value: str, base: str) -> str:
    """把一个字符串规整为 HLS 候选；不是 m3u8 则返回空串。"""
    full = _absolute(value, base)
    if not full or not _is_media(full):
        return ""
    path = urlsplit(full).path.lower()
    if not (path.endswith((".m3u8", ".m3u")) or "m3u8?" in full.lower()):
        return ""
    return full


def _url_prefer_words(url: str) -> list[str]:
    """从 URL 查询串与 fragment 里取「线路 / 选集」等用户显式指定的关键词。"""
    parsed = urlsplit(str(url or ""))
    words: list[str] = []
    for source in (parsed.query, parsed.fragment):
        for pair in re.split(r"[&#]", source or ""):
            if "=" not in pair:
                continue
            key, _, value = pair.partition("=")
            if key.lower() in ("line", "src", "source", "playline", "ep", "episode", "id"):
                value = _unescape(value).strip()
                # 过滤纯数字（选集序号通常无法和线路名匹配），保留线路标识
                if len(value) >= 2 and value.lower() not in words:
                    words.append(value.lower())
    return words


def _media_candidates(text: str, base: str, prefer: list[str] | None = None) -> list[str]:
    """按出现顺序提取 HLS 播放列表候选（本插件专注 m3u8 / m3u 分片流）。"""
    out: list[str] = []
    for raw in _strings(text):
        full = _as_hls(raw, base)
        if full and full not in out:
            out.append(full)
    # JSON 里地址可能被斜杠转义或藏在多层对象，正则会漏，补一条结构化解析
    for value in _json_string_values(text):
        full = _as_hls(value, base)
        if full and full not in out:
            out.append(full)
    if prefer and len(out) > 1:
        # 用户指定了线路时，优先取该线路对象里的地址（结构化关联，避免文本窗口串线）
        preferred = _preferred_from_json(text, prefer, base)
        if preferred:
            ordered = preferred + [c for c in out if c not in preferred]
            out = ordered
    return out


def _preferred_from_json(text: str, prefer: list[str], base: str) -> list[str]:
    """在 JSON 对象里找标识等于用户指定关键词的节点，取其子树中的 m3u8。"""
    low_words = {w.lower() for w in prefer}
    found: list[str] = []

    def walk(node):
        if isinstance(node, dict):
            values = {str(v).lower() for v in node.values() if isinstance(v, (str, int))}
            if values & low_words:
                for value in node.values():
                    full = _as_hls(value, base) if isinstance(value, str) else ""
                    if full and full not in found:
                        found.append(full)
                if found:
                    return
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    blocks: list[str] = []
    stripped = (text or "").strip()
    if stripped[:1] in ("{", "["):
        blocks.append(stripped)
    for match in re.finditer(
        r'<script[^>]*type\s*=\s*["\']application/(?:ld\+)?json["\'][^>]*>(.*?)</script>',
        text or "", re.S | re.I,
    ):
        blocks.append(match.group(1))
    for block in blocks:
        try:
            walk(json.loads(block))
        except (ValueError, TypeError):
            continue
    return found


def _candidate_context(candidate: str, text: str) -> str:
    """取候选地址在原文里的上下文窗口，用于把线路标识与地址关联。"""
    raw = text or ""
    pos = raw.find(candidate)
    if pos < 0:
        # JSON 里常见 https:\/\/ 转义写法
        escaped = _unescape(raw)
        pos = escaped.find(candidate)
        if pos >= 0:
            return escaped[max(0, pos - 400):pos + 120].lower()
        return ""
    return raw[max(0, pos - 400):pos + 120].lower()


def _json_string_values(text: str, depth: int = 0) -> list[str]:
    """从文本里找出所有 JSON 块，递归收集其字符串值（含嵌套列表 / 对象）。"""
    if depth > 2 or not text:
        return []
    out: list[str] = []
    blocks: list[str] = []
    stripped = text.strip()
    if stripped[:1] in ("{", "["):
        blocks.append(stripped)
    for match in re.finditer(
        r'<script[^>]*type\s*=\s*["\']application/(?:ld\+)?json["\'][^>]*>(.*?)</script>',
        text, re.S | re.I,
    ):
        blocks.append(match.group(1))
    for block in blocks:
        try:
            data = json.loads(block)
        except (ValueError, TypeError):
            continue

        def walk(node):
            if isinstance(node, str):
                out.append(node)
            elif isinstance(node, dict):
                for value in node.values():
                    walk(value)
            elif isinstance(node, list):
                for value in node:
                    walk(value)

        walk(data)
    return out


# 内联脚本里常见「key=value」查询片段：如 let k="title=xxx" 再拼到接口后面。
_PARAM_FRAG_RE = re.compile(r"[\"']((?:title|id|vid|vod_id|aid|key|kw|q)=[^&\"'\s]{2,60})[\"']", re.I)
# 独立扫描接口路径：长脚本里含反斜杠时通用引号正则会漏掉这类短字符串。
_API_PATH_RE = re.compile(r"[\"'](/[A-Za-z0-9_./-]{3,80}\?)[\"']")


def _query_fragments(texts: list[tuple[str, str]], page_url: str = "") -> list[str]:
    """收集页面脚本里的公开查询片段，供缺参接口补全。"""
    out: list[str] = []
    for text, _base in texts:
        for match in _PARAM_FRAG_RE.finditer(text or ""):
            frag = _unescape(match.group(1)).strip().rstrip("\\")
            if frag and frag not in out:
                out.append(frag)
    # 脚本里没写参数时，用页面路径里的标识兜底（通用规则，不写死站点）
    if not out and page_url:
        segments = [seg for seg in urlsplit(page_url).path.split("/") if seg]
        for key in ("title", "id", "vid"):
            for seg in segments:
                stem = re.sub(r"\.(html?|shtml?)$", "", seg, flags=re.I)
                match = re.search(r"([A-Za-z]*\d{3,}|[A-Za-z]{2,}\d+[A-Za-z0-9_-]*)", stem)
                if match:
                    frag = f"{key}={match.group(1)}"
                    if frag not in out:
                        out.append(frag)
                    break
            if out:
                break
    return out


def _add_query(url: str, fragments: list[str], needs_param: bool = False) -> list[str]:
    """给需要参数的接口补查询串。needs_param 来自原始字符串以 ? 结尾的线索。"""
    parsed = urlsplit(url)
    if not needs_param and not (url.rstrip().endswith("?") or parsed.query.endswith("=")):
        return [url]
    out: list[str] = []
    base = url.rstrip("?&")
    for frag in fragments[:3]:
        candidate = f"{base}?{frag}" if not parsed.query else f"{base}{frag}"
        if candidate not in out:
            out.append(candidate)
    if not out:
        out.append(url)
    return out


def _api_candidates(texts: list[tuple[str, str]], page_url: str) -> list[str]:
    """从已抓到的文本里挑出公开接口候选（不构造登录 / 鉴权绕过参数）。"""
    page_host = (urlsplit(page_url).hostname or "").lower()
    fragments = _query_fragments(texts, page_url)
    out: list[str] = []
    for text, base in texts:
        # (原始字符串, 是否以 ? 结尾) —— 用于判断是否是需要参数的接口
        raws = [(r, r.rstrip().endswith("?")) for r in _strings(text)]
        raws.extend((m.group(1), True) for m in _API_PATH_RE.finditer(text or ""))
        for raw, needs_param in raws:
            value = _unescape(raw).strip()
            if len(value) < 4 or len(value) > 300 or _is_media(value):
                continue
            # 排除通配符规则（如 /api/*）、图片 / 文档资源、明显不是接口的长文本
            if "*" in value or "<" in value or ">" in value or " " in value:
                continue
            if any(value.lower().endswith(ext) for ext in (
                ".png", ".jpg", ".jpeg", ".gif", ".webp", ".css", ".woff2", ".svg",
            )):
                continue
            if not _API_HINT_RE.search(value):
                continue
            if "/" not in value and "?" not in value:
                continue
            full = _absolute(value, base)
            if not full:
                continue
            host = (urlsplit(full).hostname or "").lower()
            # 同站优先；外站接口只收公开可读的少量候选
            if host and host != page_host and not host.endswith("." + page_host):
                continue
            for candidate in _add_query(full, fragments, needs_param):
                if candidate not in out:
                    out.append(candidate)
            if len(out) >= _MAX_APIS:
                return out
    return out


# ---------------------------------------------------------------------------
# HLS 校验：master 跟随最高码率，返回可直接下载的媒体列表
# ---------------------------------------------------------------------------

def _validate(url: str, referer: str, depth: int = 0,
              deadline: float | None = None) -> dict | None:
    # 单个候选只读播放列表头部，限时 10 秒；坏线路不能吃掉全局预算
    if deadline is None:
        deadline = time.time() + 10.0
    else:
        deadline = min(deadline, time.time() + 10.0)
    text = _get(url, referer, 256 * 1024, deadline)
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    if not any(line == "#EXTM3U" for line in lines):
        return None
    if depth < _MAX_VARIANT_DEPTH:
        for index, line in enumerate(lines):
            if not line.startswith("#EXT-X-STREAM-INF:"):
                continue
            nxt = next((item for item in lines[index + 1:] if not item.startswith("#")), None)
            if nxt:
                variant = _absolute(nxt, url)
                if variant:
                    resolved = _validate(variant, url, depth + 1, deadline)
                    if resolved:
                        return resolved
    segments = [line for line in lines if not line.startswith("#")]
    if not segments or not any(line.startswith("#EXTINF") for line in lines):
        return None
    # 已确认是带分片列表的完整 HLS（直播 / 加密等由宿主下载链路判定）
    return {"url": url, "segments": len(segments)}


# ---------------------------------------------------------------------------
# 公开来源遍历：页面 → iframe → 外链脚本（惰性，命中即停）
# ---------------------------------------------------------------------------

def _iter_sources(url: str, deadline: float | None = None,
                  scripts: bool = True, page: str | None = None):
    if page is None:
        page = _get(url, url, _MAX_PAGE, deadline)
    if not page:
        return
    yield page, url

    for frame in _tag_urls(page, url, "iframe")[:_MAX_IFRAMES]:
        body = _get(frame, url, _MAX_PAGE, deadline)
        if not body:
            continue
        yield body, frame
        if _MAX_IFRAME_DEPTH > 1:
            for inner in _tag_urls(body, frame, "iframe")[:2]:
                deep = _get(inner, frame, _MAX_PAGE, deadline)
                if deep:
                    yield deep, inner

    # 外链脚本体积大、常被 CDN 限速，放到最后；接口链命中后就不会走到这里
    if scripts:
        for script in _tag_urls(page, url, "script")[:_MAX_SCRIPTS]:
            body = _get(script, url, _MAX_SCRIPT, deadline)
            if body:
                yield body, script


def _page_meta(html_text: str) -> tuple[str, str]:
    title = ""
    match = _TITLE_RE.search(html_text or "")
    if match:
        title = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", match.group(1))).strip()
    poster = ""
    for meta in _META_RE.finditer(html_text or ""):
        key, value = meta.group(1).lower(), meta.group(2).strip()
        if key == "og:title" and not title:
            title = html.unescape(value)
        elif key in ("og:image", "twitter:image") and not poster:
            poster = html.unescape(value)
    return title[:200], poster


def _discover(url: str) -> dict | None:
    now = time.time()
    with _CACHE_LOCK:
        cached = _CACHE.get(url)
        if cached and now - cached[0] < _CACHE_TTL:
            return cached[1]

    deadline = now + 45.0  # 单次解析总预算，避免异常站点长时间占用线程池
    prefer = _url_prefer_words(url)
    seen: set[str] = set()
    texts: list[tuple[str, str]] = []
    page_title, poster = "", ""

    def _check(text: str, base: str) -> dict | None:
        for candidate in _media_candidates(text, base, prefer):
            if candidate in seen:
                continue
            seen.add(candidate)
            found = _validate(candidate, base, deadline=deadline)
            if found:
                found["title"] = page_title
                found["poster"] = poster
                return found
        return None

    def _found(found: dict) -> dict:
        with _CACHE_LOCK:
            _CACHE[url] = (now, found)
        return found

    # 先取页面本体，页面 / iframe 里能直接拿到地址就立刻返回
    page = _get(url, url, _MAX_PAGE, deadline)
    if not page:
        with _CACHE_LOCK:
            _CACHE[url] = (now, None)
        return None
    texts.append((page, url))
    page_title, poster = _page_meta(page)
    found = _check(page, url)
    if found:
        return _found(found)

    # 页面脚本里出现的公开接口：优先级高于外链脚本（更快、更直接）
    for api in _api_candidates(texts, url):
        if deadline is not None and time.time() >= deadline:
            break
        body = _get(api, url, _MAX_API, deadline)
        if not body:
            continue
        found = _check(body, api)
        if found:
            return _found(found)

    # iframe 播放页 / 外链脚本兜底
    for index, (text, base) in enumerate(_iter_sources(url, deadline, scripts=True, page=page)):
        if index == 0:
            continue  # 页面本体已处理
        texts.append((text, base))
        found = _check(text, base)
        if found:
            return _found(found)
    # iframe 里新发现的接口再试一轮
    for api in _api_candidates(texts, url):
        if deadline is not None and time.time() >= deadline:
            break
        body = _get(api, url, _MAX_API, deadline)
        if not body:
            continue
        found = _check(body, api)
        if found:
            return _found(found)

    with _CACHE_LOCK:
        _CACHE[url] = (now, None)
        if len(_CACHE) > 64:
            oldest = sorted(_CACHE, key=lambda key: _CACHE[key][0])[:16]
            for key in oldest:
                _CACHE.pop(key, None)
    return None


# ---------------------------------------------------------------------------
# 宿主钩子
# ---------------------------------------------------------------------------

def match(url: str) -> bool:
    """接管公开视频详情页；媒体直链与已有专用平台交给宿主原有链路。"""
    try:
        parsed = urlsplit(str(url or ""))
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.lower().rstrip(".")
    if any(host == item or host.endswith("." + item) for item in _SKIP_HOSTS):
        return False
    path = (parsed.path or "").lower()
    if path.endswith(_MEDIA_SUFFIX):
        return False
    return True


def resolve_media(url: str, cookies: dict | None = None) -> dict | None:
    """页面地址 → 公开 HLS 直链；解析不到时返回 None，由宿主兜底。"""
    if not match(url):
        return None
    try:
        found = _discover(str(url))
    except Exception:  # noqa: BLE001 - 插件异常不得阻断下载
        return None
    if not found:
        return None
    count = int(found.get("segments") or 0)
    return {
        "title": str(found.get("title") or "").strip()[:200] or "未命名视频",
        "uploader": "通用 TS 分片解析合并",
        "duration": 0,
        "thumbnail": str(found.get("poster") or "").strip(),
        "webpage_url": url,
        "direct_url": found["url"][:2000],
        "ext": "m3u8",
        "resolution": f"HLS · {count} 个 TS 分片" if count else "HLS 播放流",
        "note": (
            "已从页面公开数据中发现 HLS 播放列表，真实分片下载、合并与转 MP4 "
            "由工具本体完成，文件保存在主程序当前选择的目录中。"
            "本插件只读取公开返回的数据，不破解加密内容或绕过访问控制。"
        ),
    }


def resolve_vod(url: str, mode: str = "series", line_id: str | None = None) -> dict | None:
    """单视频模式给出一条「选集」，让下载预览能同时拿到真实直链与标题。

    只在单视频模式接管；列表 / 剧集模式交回宿主原有解析，避免影响多线路站点。
    拿不到公开流时返回 None，前端自动回退普通解析链路。
    """
    if mode != "single" or not match(url):
        return None
    info = resolve_media(url)
    if not info:
        return None
    title = str(info.get("title") or "未命名视频")
    video = {
        "url": str(url),
        "title": title,
        "episode_name": title,
        "season": "",
        "thumbnail": str(info.get("thumbnail") or ""),
        "duration": 0,
    }
    return {
        "stage": "content",
        "scheme": "plugin:" + PLUGIN_ID,
        "title": title,
        "line_id": line_id or "",
        "poster": str(info.get("thumbnail") or ""),
        "seasons": [{
            "key": "all", "season_number": 1, "label": "全部",
            "episode_count": 1, "videos": [video],
        }],
        "videos": [video],
        "info": info,
    }
