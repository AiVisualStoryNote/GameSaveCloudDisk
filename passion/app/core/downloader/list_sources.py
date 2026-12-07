# -*- coding: utf-8 -*-
"""视频列表统一解析（列表下载）：预览（首页）+ 翻页（加载更多）。

移植自参考工程 download_spider_tool 的 list_sources.py，按本工程适配：
- YouTube（播放列表 / 频道 / 搜索）：yt-dlp extract_flat + playliststart 分页
- 哔哩哔哩空间投稿列表：wbi 签名 arc/search 分页（游客 buvid 指纹，风控自动轮换）
- 抖音博主主页 / 搜索：douyin_sign 双签名客户端（ABogus + WebSign）
- 小红书用户主页：SSR __INITIAL_STATE__ 兜底（首页约 30 条，不支持翻页——
  参考工程的 xhs_sign JS 签名引擎依赖 node 与浏览器指纹文件，本工程不移植）
- 其他列表地址（B 站收藏夹 / 合集 / 系列等）：yt-dlp extract_flat 通用兜底

preview() 返回 {'kind', 'title', 'videos', 'has_more', 'context'}；
more() 消费 context 返回下一批。videos 元素：{url, title, thumbnail, duration}。
"""
from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from urllib.parse import parse_qs, quote, unquote, unquote_plus, urlencode, urlsplit

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

YOUTUBE_PAGE_SIZE = 20
DOUYIN_PAGE_SIZE = 18
DOUYIN_SEARCH_PAGE_SIZE = 15
XHS_PAGE_SIZE = 30
FLAT_PAGE_SIZE = 50


class ListSourceError(RuntimeError):
    """列表解析业务错误（message 面向用户）。"""


# ---------------------------------------------------------------------------
# URL 识别
# ---------------------------------------------------------------------------

def detect_list_kind(url: str) -> dict | None:
    """识别列表地址；返回 kind 描述 dict，未识别出专用列表时返回 None（走通用兜底）。

    v1.36.0：优先让插件接管（插件返回的 kind 必须带 ``plugin`` 字段）；
    空插件目录时 dispatch 返回 None，以下内置规则原样执行。
    """
    from .. import plugins as plugin_hub

    plugin_kind = plugin_hub.dispatch("detect_list_kind", url)
    if plugin_kind:
        return plugin_kind
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    path = parsed.path.rstrip("/")
    query = parse_qs(parsed.query)

    if host == "youtube.com" or host.endswith(".youtube.com"):
        playlist_id = (query.get("list") or [""])[0].strip()
        if playlist_id:
            return {"kind": "youtube", "url": url, "playlist_id": playlist_id}
        if re.match(r"^/(channel|c|user)/[^/]+", path) or path.startswith("/@"):
            return {"kind": "youtube", "url": url, "playlist_id": ""}
        if path == "/results":
            keyword = (query.get("search_query") or [""])[0].strip()
            if keyword:
                return {
                    "kind": "youtube",
                    "url": url,
                    "playlist_id": "",
                    "search": unquote_plus(keyword),
                }
        return None

    if host == "douyin.com" or host.endswith(".douyin.com"):
        user_match = re.match(r"^/user/(MS4wLjABAAAA[\w-]+)", path)
        if user_match:
            return {"kind": "douyin_user", "sec_user_id": user_match.group(1), "url": url}
        search_match = re.match(r"^/(?:jingxuan/)?search/([^/?]+)", path)
        if search_match:
            return {"kind": "douyin_search", "keyword": unquote(search_match.group(1)), "url": url}
        return None

    if host == "xiaohongshu.com" or host.endswith(".xiaohongshu.com"):
        user_match = re.match(r"^/user/profile/([0-9a-f]{16,})", path)
        if user_match:
            return {
                "kind": "xhs_user",
                "user_id": user_match.group(1),
                "xsec_token": (query.get("xsec_token") or [""])[0],
                "xsec_source": (query.get("xsec_source") or ["pc_user"])[0],
                "url": url,
            }
        if re.match(r"^/search_result", path):
            keyword = unquote((query.get("keyword") or [""])[0])
            if keyword:
                return {"kind": "xhs_search", "keyword": keyword, "url": url}
        return None

    if host == "space.bilibili.com":
        # 空间投稿列表：/{uid}/upload/video（新版）、/{uid}/video（旧版）、/{uid}（默认投稿页）
        mid_match = re.match(r"^/(\d+)(?:/(?:uploads?/video|video|uploads?/article))?$", path)
        if mid_match:
            return {"kind": "bilibili_space", "mid": mid_match.group(1), "url": url}
        return None

    return None


# ---------------------------------------------------------------------------
# yt-dlp 通用（YouTube 专用列表 + 其他列表地址兜底）
# ---------------------------------------------------------------------------

def _yt_dlp_js_runtime_options() -> dict:
    """探测可用的 JavaScript 运行时（deno/node/bun），供新版 yt-dlp 解析使用。"""
    import shutil

    runtimes: dict = {}
    for name in ("deno", "node", "bun"):
        path = shutil.which(name)
        if path:
            runtimes[name] = {"path": path}
    return {"js_runtimes": runtimes} if runtimes else {}


class _CollectLogger:
    """收集 yt-dlp 的警告/错误文本，供失败时给出可读原因。"""

    def __init__(self) -> None:
        self.messages: list[str] = []

    def debug(self, message: object) -> None:
        pass

    def info(self, message: object) -> None:
        pass

    def warning(self, message: object) -> None:
        text = str(message).strip()
        if text:
            self.messages.append(text[:200])

    error = warning


def _yt_options(cookiefile: str | None) -> dict:
    import yt_dlp  # noqa: F401

    options: dict = {
        "extract_flat": "in_playlist",
        "skip_download": True,
        "ignoreerrors": True,
        "quiet": True,
        "no_warnings": False,
        "socket_timeout": 15,
        "retries": 3,
        "extractor_retries": 3,
    }
    if cookiefile:
        options["cookiefile"] = cookiefile
    options.update(_yt_dlp_js_runtime_options())
    return options


def _yt_fetch_page(url: str, start: int, end: int, cookiefile: str | None,
                   source_label: str = "YouTube") -> tuple[list[dict], bool]:
    import yt_dlp

    options = _yt_options(cookiefile)
    options["playliststart"] = start
    options["playlistend"] = end
    logger = _CollectLogger()
    options["logger"] = logger
    try:
        with yt_dlp.YoutubeDL(options) as downloader:
            info = downloader.extract_info(url, download=False)
    except Exception as exc:  # noqa: BLE001
        raise ListSourceError(f"{source_label}列表解析失败：{exc}") from exc
    entries = list(info.get("entries") or []) if info else []
    if not entries:
        text = " ".join(logger.messages)
        lowered = text.lower()
        if "sign in to confirm" in lowered or "not a bot" in lowered:
            raise ListSourceError(
                f"{source_label}要求登录验证：请在下载器凭证中配置有效的登录 Cookie 后重试")
        if "cookie" in lowered and any(
            word in lowered for word in ("invalid", "expired", "rotated", "no longer")
        ):
            raise ListSourceError(f"{source_label}Cookie 已失效：请更新该平台的下载器凭证后重试")
        if "403" in text or "forbidden" in lowered:
            raise ListSourceError(
                f"{source_label}拒绝了本次请求（403）：网络出口被限制或 Cookie 失效")
        if "unsupported url" in lowered:
            raise ListSourceError(f"未能识别该链接的视频列表（{source_label}不支持此地址）")
        if logger.messages:
            raise ListSourceError(f"{source_label}列表解析失败：{logger.messages[-1]}")
        raise ListSourceError(f"{source_label}列表解析失败：未能读取到任何视频，请稍后重试")
    videos = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        entry_url = entry.get("webpage_url") or entry.get("url") or ""
        video_id = entry.get("id") or ""
        if not entry_url and video_id:
            entry_url = f"https://www.youtube.com/watch?v={video_id}"
        if not str(entry_url).startswith(("http://", "https://")):
            continue
        thumb = entry.get("thumbnail") or ""
        if not thumb:
            for cand in (entry.get("thumbnails") or []):
                if isinstance(cand, dict) and cand.get("url"):
                    thumb = str(cand["url"])
            if not thumb and source_label == "YouTube" and video_id:
                thumb = f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
        videos.append({
            "url": entry_url,
            "title": str(entry.get("title") or video_id or "未命名视频")[:120],
            "thumbnail": thumb,
            "duration": int(entry.get("duration") or 0),
        })
    return videos, len(videos) >= (end - start + 1)


def _youtube_preview(kind: dict, cookiefile: str | None = None) -> dict:
    videos, has_more = _yt_fetch_page(kind["url"], 1, YOUTUBE_PAGE_SIZE, cookiefile)
    return {
        "kind": "youtube",
        "title": f"YouTube 搜索：{kind['search']}" if kind.get("search") else "YouTube 列表",
        "videos": videos,
        "has_more": has_more,
        "context": {"url": kind["url"], "start": YOUTUBE_PAGE_SIZE + 1},
    }


def _youtube_more(context: dict, cookiefile: str | None = None) -> dict:
    start = int(context.get("start") or 1)
    end = start + YOUTUBE_PAGE_SIZE - 1
    videos, has_more = _yt_fetch_page(context["url"], start, end, cookiefile)
    return {
        "videos": videos,
        "has_more": has_more,
        "context": {**context, "start": end + 1},
    }


def _flat_preview(kind: dict, cookiefile: str | None = None) -> dict:
    """通用列表兜底：B 站收藏夹 / 合集 / 系列等其他列表地址。"""
    videos, has_more = _yt_fetch_page(kind["url"], 1, FLAT_PAGE_SIZE, cookiefile, "该链接")
    return {
        "kind": "flat",
        "title": "视频列表",
        "videos": videos,
        "has_more": has_more,
        "context": {"url": kind["url"], "start": FLAT_PAGE_SIZE + 1, "flat": True},
    }


def _flat_more(context: dict, cookiefile: str | None = None) -> dict:
    start = int(context.get("start") or 1)
    end = start + FLAT_PAGE_SIZE - 1
    videos, has_more = _yt_fetch_page(context["url"], start, end, cookiefile, "该链接")
    return {
        "videos": videos,
        "has_more": has_more,
        "context": {**context, "start": end + 1},
    }


# ---------------------------------------------------------------------------
# 抖音（douyin_sign 双签名客户端）
# ---------------------------------------------------------------------------

def _douyin_user_preview(kind: dict, cookies: dict | None) -> dict:
    from .douyin_sign import api as douyin

    if not cookies or not (cookies.get("sessionid") or "").strip():
        raise ListSourceError(
            "抖音博主列表需要有效登录 Cookie（含 sessionid / UIFID）："
            "请先在「下载器凭证」中配置抖音凭证并选用")
    status, data = douyin.user_post_list(cookies, kind["sec_user_id"])
    if status != 200 or not isinstance(data, dict):
        raise ListSourceError(f"抖音列表请求失败（HTTP {status}）")
    aweme_list = data.get("aweme_list") or []
    if not aweme_list and data.get("status_code") not in (0, None):
        raise ListSourceError(
            f"抖音列表解析失败：{data.get('status_msg') or data.get('status_code')}（Cookie 可能已失效或缺少 UIFID）")
    videos = [v for v in (douyin.parse_aweme(item) for item in aweme_list) if v]
    return {
        "kind": "douyin_user",
        "title": "抖音博主视频",
        "videos": videos,
        "has_more": bool(data.get("has_more")),
        "context": {"sec_user_id": kind["sec_user_id"], "max_cursor": str(data.get("max_cursor") or 0)},
    }


def _douyin_user_more(context: dict, cookies: dict | None) -> dict:
    from .douyin_sign import api as douyin

    if not cookies:
        raise ListSourceError("抖音博主列表需要有效的抖音 Cookie")
    status, data = douyin.user_post_list(
        cookies, context["sec_user_id"], max_cursor=str(context.get("max_cursor") or "0"))
    if status != 200 or not isinstance(data, dict):
        raise ListSourceError(f"抖音列表翻页请求失败（HTTP {status}）")
    items = data.get("aweme_list") or []
    videos = [v for v in (douyin.parse_aweme(item) for item in items) if v]
    return {
        "videos": videos,
        "has_more": bool(data.get("has_more")),
        "context": {**context, "max_cursor": str(data.get("max_cursor") or 0)},
    }


def _douyin_search_preview(kind: dict, cookies: dict | None) -> dict:
    from .douyin_sign import api as douyin

    if not cookies:
        raise ListSourceError("抖音搜索列表需要在下载器凭证中配置有效的抖音 Cookie")
    status, data = douyin.search_videos(
        cookies, kind["keyword"], offset=0, count=DOUYIN_SEARCH_PAGE_SIZE)
    if status != 200 or not isinstance(data, dict):
        raise ListSourceError(f"抖音搜索请求失败（HTTP {status}）")
    videos = []
    for entry in data.get("data") or []:
        if isinstance(entry, dict) and entry.get("aweme_info"):
            video = douyin.parse_aweme(entry["aweme_info"])
            if video:
                videos.append(video)
    if not videos:
        raise ListSourceError(f"抖音搜索「{kind['keyword']}」没有解析到视频")
    last_group_id = videos[-1].get("aweme_id") or ""
    for video in videos:
        video.pop("aweme_id", None)
    return {
        "kind": "douyin_search",
        "title": f"抖音搜索「{kind['keyword']}」",
        "videos": videos,
        "has_more": bool(data.get("has_more")),
        "context": {
            "keyword": kind["keyword"],
            "offset": DOUYIN_SEARCH_PAGE_SIZE,
            "from_group_id": last_group_id,
        },
    }


def _douyin_search_more(context: dict, cookies: dict | None) -> dict:
    from .douyin_sign import api as douyin

    if not cookies:
        raise ListSourceError("抖音搜索列表需要有效的抖音 Cookie")
    status, data = douyin.search_videos(
        cookies, context["keyword"],
        offset=int(context.get("offset") or 0),
        count=DOUYIN_SEARCH_PAGE_SIZE,
        from_group_id=str(context.get("from_group_id") or ""),
    )
    if status != 200 or not isinstance(data, dict):
        raise ListSourceError(f"抖音搜索翻页请求失败（HTTP {status}）")
    videos = []
    for entry in data.get("data") or []:
        if isinstance(entry, dict) and entry.get("aweme_info"):
            video = douyin.parse_aweme(entry["aweme_info"])
            if video:
                videos.append(video)
    if not videos:
        # 抖音搜索有频控：请求过密时返回 200 但数据为空；按"没有更多"优雅收尾
        return {"videos": [], "has_more": False, "context": context}
    last_group_id = videos[-1].get("aweme_id") or context.get("from_group_id") or ""
    for video in videos:
        video.pop("aweme_id", None)
    return {
        "videos": videos,
        "has_more": bool(data.get("has_more")),
        "context": {
            **context,
            "offset": int(context.get("offset") or 0) + DOUYIN_SEARCH_PAGE_SIZE,
            "from_group_id": last_group_id,
        },
    }


# ---------------------------------------------------------------------------
# 小红书（SSR 兜底；xhs_sign JS 签名引擎不移植，仅支持用户主页首页约 30 条）
# ---------------------------------------------------------------------------

def _xhs_note_url(note_id: str, token: str) -> str:
    return (
        f"https://www.xiaohongshu.com/explore/{note_id}"
        f"?xsec_token={quote(token, safe='')}&xsec_source=pc_user"
    )


def _xhs_walk_notes(obj, found: list) -> None:
    if isinstance(obj, dict):
        if "noteCard" in obj and ("id" in obj or "noteId" in obj):
            found.append(obj)
        else:
            for value in obj.values():
                _xhs_walk_notes(value, found)
    elif isinstance(obj, list):
        for value in obj:
            _xhs_walk_notes(value, found)


def _xhs_ssr_state(html: str) -> dict | None:
    match = re.search(
        r"window\.__INITIAL_STATE__\s*=\s*(\{.*?\})\s*</script>", html, re.S)
    if not match:
        match = re.search(r"__INITIAL_STATE__\s*=\s*(\{.*?\})</script>", html, re.S)
    if not match:
        return None
    raw = re.sub(r"\bundefined\b", "null", match.group(1))
    try:
        return json.loads(raw)
    except Exception:  # noqa: BLE001
        return None


def _xhs_ssr_videos_and_meta(state: dict) -> tuple[list[dict], str, bool, str]:
    """SSR state → (videos, cursor, has_more, author)。"""
    found: list = []
    _xhs_walk_notes(state, found)
    videos: list[dict] = []
    seen: set[str] = set()
    author = ""
    for entry in found:
        card = entry.get("noteCard") or {}
        note_id = str(entry.get("id") or card.get("noteId") or "")
        token = str(entry.get("xsecToken") or entry.get("xsec_token") or "")
        if not note_id or note_id in seen:
            continue
        seen.add(note_id)
        cover = card.get("cover") or {}
        thumb = cover.get("urlDefault") or cover.get("urlPre") or ""
        if not thumb:
            info_list = cover.get("infoList") or cover.get("url_list") or []
            for item in info_list:
                url = item.get("url") if isinstance(item, dict) else item
                if url:
                    thumb = url
                    break
        author = author or str((card.get("user") or {}).get("nickname") or "")
        videos.append({
            "url": _xhs_note_url(note_id, token),
            "title": str(card.get("displayTitle") or card.get("title") or "未命名笔记")[:120],
            "thumbnail": thumb,
            "duration": 0,
        })
    queries = ((state.get("user") or {}).get("noteQueries") or [])
    cursor, has_more = "", False
    if queries and isinstance(queries[0], dict):
        cursor = str(queries[0].get("cursor") or "")
        has_more = bool(queries[0].get("hasMore"))
    return videos, cursor, has_more, author


# 小红书 SSR 抓取的浏览器指纹轮换表：(curl_cffi impersonate, 匹配的 UA)
_XHS_BROWSER_PROFILES: tuple[tuple[str, str], ...] = (
    ("chrome131", UA),
    ("safari17_0", (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/17.0 Safari/605.1.15")),
    ("firefox133", (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/133.0 Firefox/133.0")),
    ("chrome120", (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")),
    ("edge101", (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/101.0.1210.53 Safari/537.36 Edg/101.0.1210.53")),
)


def _xhs_fetch_html(url: str, cookies: dict | None) -> str:
    """抓取小红书页面 HTML（要求含 __INITIAL_STATE__ 的 SSR 页）。

    风控挑战按指纹/IP 间歇出现：依次轮换浏览器指纹 × (带 Cookie / 游客)，
    命中任意一个正常 SSR 页即返回。
    """
    from curl_cffi import requests as creq

    attempts = (cookies, None) if cookies else (None,)
    last_error = "页面请求失败"
    challenged = False
    for round_index in range(2):
        if round_index:
            time.sleep(1.2)
        for impersonate, profile_ua in _XHS_BROWSER_PROFILES:
            headers = {
                "User-Agent": profile_ua,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "zh-CN,zh;q=0.9",
                "Referer": "https://www.xiaohongshu.com/",
            }
            for attempt_cookies in attempts:
                try:
                    resp = creq.get(url, headers=headers, cookies=attempt_cookies,
                                    impersonate=impersonate, timeout=25)
                except Exception as exc:  # noqa: BLE001
                    last_error = f"网络错误：{exc}"
                    continue
                if resp.status_code == 200 and "__INITIAL_STATE__" in resp.text:
                    return resp.text
                if resp.status_code == 200:
                    challenged = True
                    last_error = "命中安全验证拦截"
                    continue
                last_error = f"HTTP {resp.status_code}" + (
                    "（可能触发安全验证）" if "安全" in resp.text or "验证" in resp.text else "")
    if challenged:
        raise ListSourceError(
            "小红书触发了安全验证拦截（风控窗口，间歇出现）。请稍等十几秒后重试；"
            "若持续失败，可先在浏览器正常浏览小红书片刻、或更换网络环境后再试")
    raise ListSourceError(f"小红书页面请求失败：{last_error}")


def _xhs_user_preview(kind: dict, cookies: dict | None) -> dict:
    """小红书用户主页：SSR 首页解析（无需登录；带 Cookie 可提高数据完整度）。

    参考工程的 xhs_sign 签名翻页引擎依赖 node + 浏览器指纹文件，本工程不移植，
    因此仅支持首页一批（约 30 条），has_more 恒为 False。
    """
    html = _xhs_fetch_html(kind["url"], cookies)
    state = _xhs_ssr_state(html)
    if not state:
        raise ListSourceError("未能从小红书用户主页读取到笔记数据")
    videos, cursor, has_more, author = _xhs_ssr_videos_and_meta(state)
    if not videos:
        skeleton: list = []
        _xhs_walk_notes(state, skeleton)
        if skeleton:
            raise ListSourceError(
                "小红书返回的列表不含笔记 ID（当前登录 Cookie 未生效，列表数据被服务端裁剪）。"
                "请重新导出有效的小红书登录 Cookie 后重试")
        raise ListSourceError("小红书用户主页未解析到笔记（页面可能触发安全验证）")
    title = f"{author} 的小红书笔记" if author else "小红书用户笔记"
    return {
        "kind": "xhs_user",
        "title": title,
        "videos": videos,
        # 小红书仅支持首页一批（签名翻页引擎未移植）
        "has_more": False,
        "context": {"user_id": kind["user_id"], "cursor": cursor, "via": "ssr"},
    }


def _xhs_search_preview(kind: dict, cookies: dict | None) -> dict:
    raise ListSourceError(
        "小红书搜索列表暂不支持（需要专用签名引擎）。请改用单视频链接下载，或使用博主主页列表")


# ---------------------------------------------------------------------------
# 哔哩哔哩（空间投稿列表，wbi 签名接口）
# ---------------------------------------------------------------------------
#
# 空间投稿列表用 wbi 签名接口 /x/space/wbi/arc/search：
#   1. nav 接口取 wbi_img.img_url / sub_url 的文件名 → img_key/sub_key；
#   2. 按 B 站固定的混淆索引表重排 img_key+sub_key 取前 32 位得 mixin_key；
#   3. 参数加 wts（当前秒）排序拼接，md5(query + mixin_key) 得 w_rid。
# 游客可访问；但完全不带 Cookie 会被风控拦（-352/-412），带一个设备指纹即可通过。
# 用户配置了 B 站凭证时优先用真实 Cookie。

BILIBILI_PAGE_SIZE = 30

# B 站公开的 wbi mixin key 混淆索引表（与官方前端 JS 一致）
_MIXIN_KEY_ENC_TAB = (
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
    33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40,
    61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11,
    36, 20, 34, 44, 52,
)

# wbi key 缓存（img_key/sub_key 每天轮换一次，缓存 30 分钟足够）
_wbi_cache: dict = {"keys": None, "ts": 0.0}


def _bilibili_cookies(cookies: dict | None) -> dict:
    """请求 Cookie：优先用户配置的 B 站凭证，否则用官方 finger/spi 指纹。"""
    if cookies:
        return dict(cookies)
    buvid3, buvid4 = _guest_buvid()
    return {"buvid3": buvid3, "buvid4": buvid4, "b_nut": str(int(time.time()))}


# 进程级游客设备指纹（首次使用时向官方 finger/spi 申请，之后固定复用）
_GUEST_BUVID: list[tuple[str, str]] = []


def _guest_buvid() -> tuple[str, str]:
    if _GUEST_BUVID:
        return _GUEST_BUVID[0]
    try:
        from curl_cffi import requests as creq

        resp = creq.get(
            "https://api.bilibili.com/x/frontend/finger/spi",
            headers={"User-Agent": UA, "Referer": "https://www.bilibili.com/"},
            impersonate="chrome131",
            timeout=15,
        )
        data = (resp.json() or {}).get("data") or {}
        pair = (str(data.get("b_3") or ""), str(data.get("b_4") or ""))
    except Exception:  # noqa: BLE001
        pair = ("", "")
    if not pair[0]:
        # spi 不可用时退回随机指纹（仍可能过部分风控窗口）
        pair = (
            f"{uuid.uuid4()}{int(time.time() * 1000) % 100000}infoc",
            f"{uuid.uuid4()}{int(time.time() * 1000) % 100000}XClB",
        )
    _GUEST_BUVID.append(pair)
    return pair


def _rotate_guest_buvid() -> None:
    _GUEST_BUVID.clear()


def _bilibili_wbi_keys() -> tuple[str, str]:
    from curl_cffi import requests as creq

    now = time.time()
    if _wbi_cache["keys"] and now - float(_wbi_cache["ts"]) < 1800:
        return _wbi_cache["keys"]
    resp = creq.get(
        "https://api.bilibili.com/x/web-interface/nav",
        headers={"User-Agent": UA, "Referer": "https://www.bilibili.com/"},
        cookies=_bilibili_cookies(None),
        impersonate="chrome131",
        timeout=15,
    )
    data = (resp.json() or {}).get("data") or {}
    wbi_img = data.get("wbi_img") or {}
    img_key = str(wbi_img.get("img_url") or "").rsplit("/", 1)[-1].split(".")[0]
    sub_key = str(wbi_img.get("sub_url") or "").rsplit("/", 1)[-1].split(".")[0]
    if not img_key or not sub_key:
        raise ListSourceError("B 站接口异常：未能获取 wbi 签名密钥，请稍后重试")
    _wbi_cache["keys"] = (img_key, sub_key)
    _wbi_cache["ts"] = now
    return img_key, sub_key


def _bilibili_wbi_sign(params: dict) -> dict:
    """按 B 站 wbi 规则为查询参数签名，返回含 wts/w_rid 的新参数。"""
    img_key, sub_key = _bilibili_wbi_keys()
    mixin_key = "".join(
        (img_key + sub_key)[index] for index in _MIXIN_KEY_ENC_TAB
    )[:32]
    signed = {
        # 官方前端会对参数值过滤 !'()* 六个字符后再参与签名
        key: "".join(ch for ch in str(value) if ch not in "!'()*")
        for key, value in params.items()
    }
    signed["wts"] = str(int(time.time()))
    query = urlencode(sorted(signed.items()))
    signed["w_rid"] = hashlib.md5((query + mixin_key).encode()).hexdigest()
    return signed


def _bilibili_length_seconds(text: str) -> int:
    """'4:53' / '1:02:30' → 秒。"""
    parts = [part for part in str(text or "").strip().split(":") if part]
    if not parts or not all(part.isdigit() for part in parts):
        return 0
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + int(part)
    return seconds


def _bilibili_fetch_page(mid: str, page: int, cookies: dict | None) -> tuple[list[dict], int]:
    """请求一页空间投稿列表 → (videos, 总投稿数)。

    游客访问命中风控（-352/-412）时轮换设备指纹重试（最多 3 次）；
    带用户 Cookie 时不重试，直接给出可读错误。
    """
    from curl_cffi import requests as creq

    payload: dict = {}
    attempts = 3 if not cookies else 1
    for attempt in range(attempts):
        params = _bilibili_wbi_sign({
            "mid": mid,
            "pn": page,
            "ps": BILIBILI_PAGE_SIZE,
            "order": "pubdate",
        })
        query = urlencode(params)
        try:
            resp = creq.get(
                f"https://api.bilibili.com/x/space/wbi/arc/search?{query}",
                headers={
                    "User-Agent": UA,
                    "Referer": f"https://space.bilibili.com/{mid}/",
                    "Accept": "application/json, text/plain, */*",
                },
                cookies=_bilibili_cookies(cookies),
                impersonate="chrome131",
                timeout=20,
            )
        except Exception as exc:  # noqa: BLE001
            raise ListSourceError(f"B 站列表请求失败：{exc}") from exc
        try:
            payload = resp.json()
        except Exception as exc:  # noqa: BLE001
            raise ListSourceError(
                f"B 站列表响应异常（HTTP {resp.status_code}）") from exc
        code = payload.get("code")
        if code == 0:
            break
        if code in (-352, -412) and attempt < attempts - 1:
            _rotate_guest_buvid()
            time.sleep(1.2)
            continue
        hints = {
            -412: "B 站触发了风控拦截：请稍后重试；若持续失败，可在下载器凭证中配置 B 站 Cookie 后再试",
            -352: "B 站触发了风控校验：请稍后重试；若持续失败，可在下载器凭证中配置 B 站 Cookie 后再试",
            -404: "B 站用户不存在或已被封禁",
            -403: "B 站拒绝了本次访问（权限不足）",
        }
        raise ListSourceError(hints.get(code, f"B 站列表接口返回错误：{code} {payload.get('message') or ''}"))
    data = payload.get("data") or {}
    total = int(((data.get("page") or {}).get("count")) or 0)
    videos: list[dict] = []
    for item in (data.get("list") or {}).get("vlist") or []:
        bvid = str(item.get("bvid") or "")
        if not bvid:
            continue
        pic = str(item.get("pic") or "")
        if pic.startswith("http://"):
            pic = "https://" + pic[len("http://"):]
        elif pic and not pic.startswith("http"):
            pic = "https:" + pic
        videos.append({
            "url": f"https://www.bilibili.com/video/{bvid}",
            "title": str(item.get("title") or bvid)[:120],
            "thumbnail": pic,
            "duration": _bilibili_length_seconds(item.get("length")),
        })
    return videos, total


def _bilibili_space_preview(kind: dict, cookies: dict | None = None) -> dict:
    videos, total = _bilibili_fetch_page(kind["mid"], 1, cookies)
    if not videos:
        raise ListSourceError("B 站空间没有解析到投稿视频（该用户可能没有投稿或已被隐藏）")
    return {
        "kind": "bilibili_space",
        "title": f"B 站空间投稿（{total or len(videos)} 个）",
        "videos": videos,
        "has_more": total > len(videos),
        "context": {"mid": kind["mid"], "next_page": 2, "total": total},
    }


def _bilibili_space_more(context: dict, cookies: dict | None = None) -> dict:
    page = int(context.get("next_page") or 2)
    videos, total = _bilibili_fetch_page(str(context["mid"]), page, cookies)
    loaded = (page - 1) * BILIBILI_PAGE_SIZE + len(videos)
    return {
        "videos": videos,
        # 总数未知（风控兜底返回 0）时以本页是否取满判断
        "has_more": (total > loaded) if total else len(videos) >= BILIBILI_PAGE_SIZE,
        "context": {**context, "next_page": page + 1, "total": total},
    }


# ---------------------------------------------------------------------------
# 统一入口
# ---------------------------------------------------------------------------

def preview(kind: dict, cookies: dict | None = None, cookiefile: str | None = None) -> dict:
    """列表首页预览。cookies: 平台 Cookie 字段 dict；cookiefile: YouTube 用的 Netscape 文件路径。

    v1.36.0：kind 带 ``plugin`` 字段时精确路由到该插件的 preview 钩子；插件异常不外溢，
    转成面向用户的解析错误（不影响内置解析链路）。
    """
    if str((kind or {}).get("plugin") or "").strip():
        from .. import plugins as plugin_hub

        result = plugin_hub.dispatch_by_kind("preview", kind, cookies=cookies, cookiefile=cookiefile)
        if result is None:
            raise ListSourceError("插件未能解析该列表地址，请确认插件已正确安装且站点可访问")
        return result
    kind_name = kind.get("kind")
    if kind_name == "youtube":
        return _youtube_preview(kind, cookiefile)
    if kind_name == "douyin_user":
        return _douyin_user_preview(kind, cookies)
    if kind_name == "douyin_search":
        return _douyin_search_preview(kind, cookies)
    if kind_name == "xhs_user":
        return _xhs_user_preview(kind, cookies)
    if kind_name == "xhs_search":
        return _xhs_search_preview(kind, cookies)
    if kind_name == "bilibili_space":
        return _bilibili_space_preview(kind, cookies)
    if kind_name == "flat":
        return _flat_preview(kind, cookiefile)
    raise ListSourceError(f"不支持的列表类型：{kind_name}")


def more(context_kind: str, context: dict, cookies: dict | None = None,
         cookiefile: str | None = None) -> dict:
    """下一页。context 为 preview 返回的翻页上下文。

    v1.36.0：context 带 ``plugin`` 字段时路由到该插件的 more 钩子。
    """
    if str((context or {}).get("plugin") or "").strip():
        from .. import plugins as plugin_hub

        result = plugin_hub.dispatch_by_kind("more", context, cookies=cookies, cookiefile=cookiefile)
        if result is None:
            raise ListSourceError("插件加载更多失败，请重新解析该列表")
        return result
    if context_kind == "youtube":
        return _youtube_more(context, cookiefile)
    if context_kind == "douyin_user":
        return _douyin_user_more(context, cookies)
    if context_kind == "douyin_search":
        return _douyin_search_more(context, cookies)
    if context_kind == "bilibili_space":
        return _bilibili_space_more(context, cookies)
    if context_kind == "flat":
        return _flat_more(context, cookiefile)
    raise ListSourceError(f"不支持的列表类型：{context_kind}")
