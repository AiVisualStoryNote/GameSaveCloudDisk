# -*- coding: utf-8 -*-
"""特定解析插件：整合多个公开视频来源的列表 / 剧集 / 媒体解析能力（v1.70.0）。

设计原则
--------
本插件只读取目标页面 / 接口**公开返回**的数据，不伪造会员身份、不破解 DRM /
加密播放负载、不绕过验证码或工作量证明；拿不到公开流就如实返回 None 交回宿主。
所有解析能力此前散落在工具本体的 list_sources.py / platforms.py 与独立的
爱奇艺插件中，现统一收拢到本插件，宿主只保留通用 yt-dlp 引擎与插件槽位。

平台 / 方案通过 plugin.json 声明；本文件实现宿主约定的钩子：
- match / detect_list_kind / preview / more —— 列表识别与预览 / 翻页
- resolve_vod / resolve_media —— 剧集（线路 / 季 / 集）与单视频直链
- validate_cookie —— 平台凭证登录态校验
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import sys
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, unquote_plus, urlencode, urlsplit, urlunsplit

PLUGIN_ID = "specific_parser"

_HERE = Path(__file__).resolve().parent
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_UA_MOBILE = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1"
)
_TIMEOUT = 15


class ParseError(RuntimeError):
    """解析业务错误（message 面向用户）。"""


# ---------------------------------------------------------------------------
# 子包加载：douyin_sign 用相对导入，插件由 spec_from_file_location 单文件加载，
# 需手工构造父包并注入 sys.modules，才能让 from .abogus 等相对导入生效。
# ---------------------------------------------------------------------------
_douyin_api = None
_douyin_lock = threading.Lock()


def _load_douyin():
    global _douyin_api
    if _douyin_api is not None:
        return _douyin_api
    with _douyin_lock:
        if _douyin_api is not None:
            return _douyin_api
        pkg_dir = _HERE / "douyin_sign"
        pkg_name = "gscd_specific_douyin_sign"
        if pkg_name not in sys.modules:
            pkg_spec = importlib.util.spec_from_file_location(
                pkg_name, pkg_dir / "__init__.py", submodule_search_locations=[str(pkg_dir)])
            pkg = importlib.util.module_from_spec(pkg_spec)
            sys.modules[pkg_name] = pkg
            pkg_spec.loader.exec_module(pkg)
        mod = sys.modules[pkg_name]
        _douyin_api = importlib.import_module(pkg_name + ".api")
        return _douyin_api


# ===========================================================================
# 一、抖音（douyin_sign 双签名客户端）
# ===========================================================================

def _douyin_user_preview(kind: dict, cookies: dict | None) -> dict:
    douyin = _load_douyin()
    if not cookies or not (cookies.get("sessionid") or "").strip():
        raise ParseError("该平台博主列表需要有效登录 Cookie（含 sessionid / UIFID）：请先配置并选用凭证")
    status, data = douyin.user_post_list(cookies, kind["sec_user_id"])
    if status != 200 or not isinstance(data, dict):
        raise ParseError(f"列表请求失败（HTTP {status}）")
    aweme_list = data.get("aweme_list") or []
    if not aweme_list and data.get("status_code") not in (0, None):
        raise ParseError(f"列表解析失败：{data.get('status_msg') or data.get('status_code')}（Cookie 可能已失效）")
    videos = [v for v in (douyin.parse_aweme(item) for item in aweme_list) if v]
    return {
        "kind": "specific_douyin_user",
        "title": "博主视频列表",
        "videos": videos,
        "has_more": bool(data.get("has_more")),
        "context": {"plugin": PLUGIN_ID, "kind": "specific_douyin_user",
                    "sec_user_id": kind["sec_user_id"], "max_cursor": str(data.get("max_cursor") or 0)},
    }


def _douyin_user_more(context: dict, cookies: dict | None) -> dict:
    douyin = _load_douyin()
    if not cookies:
        raise ParseError("博主列表需要有效的登录 Cookie")
    status, data = douyin.user_post_list(
        cookies, context["sec_user_id"], max_cursor=str(context.get("max_cursor") or "0"))
    if status != 200 or not isinstance(data, dict):
        raise ParseError(f"列表翻页请求失败（HTTP {status}）")
    items = data.get("aweme_list") or []
    videos = [v for v in (douyin.parse_aweme(item) for item in items) if v]
    return {
        "videos": videos,
        "has_more": bool(data.get("has_more")),
        "context": {**context, "max_cursor": str(data.get("max_cursor") or 0)},
    }


def _douyin_search_preview(kind: dict, cookies: dict | None) -> dict:
    douyin = _load_douyin()
    if not cookies:
        raise ParseError("搜索列表需要在下载器凭证中配置有效的登录 Cookie")
    status, data = douyin.search_videos(cookies, kind["keyword"], offset=0, count=15)
    if status != 200 or not isinstance(data, dict):
        raise ParseError(f"搜索请求失败（HTTP {status}）")
    videos = []
    for entry in data.get("data") or []:
        if isinstance(entry, dict) and entry.get("aweme_info"):
            video = douyin.parse_aweme(entry["aweme_info"])
            if video:
                videos.append(video)
    if not videos:
        raise ParseError(f"搜索「{kind['keyword']}」没有解析到视频")
    last_group_id = videos[-1].get("aweme_id") or ""
    for video in videos:
        video.pop("aweme_id", None)
    return {
        "kind": "specific_douyin_search",
        "title": f"搜索「{kind['keyword']}」",
        "videos": videos,
        "has_more": bool(data.get("has_more")),
        "context": {"plugin": PLUGIN_ID, "kind": "specific_douyin_search",
                    "keyword": kind["keyword"], "offset": 15, "from_group_id": last_group_id},
    }


def _douyin_search_more(context: dict, cookies: dict | None) -> dict:
    douyin = _load_douyin()
    if not cookies:
        raise ParseError("搜索列表需要有效的登录 Cookie")
    status, data = douyin.search_videos(
        cookies, context["keyword"], offset=int(context.get("offset") or 0),
        count=15, from_group_id=str(context.get("from_group_id") or ""))
    if status != 200 or not isinstance(data, dict):
        raise ParseError(f"搜索翻页请求失败（HTTP {status}）")
    videos = []
    for entry in data.get("data") or []:
        if isinstance(entry, dict) and entry.get("aweme_info"):
            video = douyin.parse_aweme(entry["aweme_info"])
            if video:
                videos.append(video)
    if not videos:
        return {"videos": [], "has_more": False, "context": context}
    last_group_id = videos[-1].get("aweme_id") or context.get("from_group_id") or ""
    for video in videos:
        video.pop("aweme_id", None)
    return {
        "videos": videos,
        "has_more": bool(data.get("has_more")),
        "context": {**context, "offset": int(context.get("offset") or 0) + 15,
                    "from_group_id": last_group_id},
    }


# ===========================================================================
# 二、小红书（SSR 兜底；签名翻页引擎不移植）
# ===========================================================================

_XHS_PROFILES = (
    ("chrome131", _UA),
    ("safari17_0", (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
        "(KHTML, like Gecko) Version/17.0 Safari/605.1.15")),
    ("firefox133", (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:133.0) Gecko/133.0 Firefox/133.0")),
)


def _xhs_note_url(note_id: str, token: str) -> str:
    return (f"https://www.xiaohongshu.com/explore/{note_id}"
            f"?xsec_token={quote(token, safe='')}&xsec_source=pc_user")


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
    match = re.search(r"window\.__INITIAL_STATE__\s*=\s*(\{.*?\})\s*</script>", html, re.S)
    if not match:
        match = re.search(r"__INITIAL_STATE__\s*=\s*(\{.*?\})</script>", html, re.S)
    if not match:
        return None
    try:
        return json.loads(re.sub(r"\bundefined\b", "null", match.group(1)))
    except Exception:  # noqa: BLE001
        return None


def _xhs_videos_and_meta(state: dict) -> tuple[list[dict], str, str]:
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
            for item in (cover.get("infoList") or cover.get("url_list") or []):
                url = item.get("url") if isinstance(item, dict) else item
                if url:
                    thumb = url
                    break
        author = author or str((card.get("user") or {}).get("nickname") or "")
        videos.append({
            "url": _xhs_note_url(note_id, token),
            "title": str(card.get("displayTitle") or card.get("title") or "未命名笔记")[:120],
            "thumbnail": thumb, "duration": 0,
        })
    queries = ((state.get("user") or {}).get("noteQueries") or [])
    cursor = str((queries[0].get("cursor") or "")) if queries and isinstance(queries[0], dict) else ""
    return videos, cursor, author


def _xhs_fetch_html(url: str, cookies: dict | None) -> str:
    from curl_cffi import requests as creq

    attempts = (cookies, None) if cookies else (None,)
    challenged = False
    for round_index in range(2):
        if round_index:
            time.sleep(1.2)
        for impersonate, profile_ua in _XHS_PROFILES:
            headers = {"User-Agent": profile_ua,
                       "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                       "Accept-Language": "zh-CN,zh;q=0.9", "Referer": "https://www.xiaohongshu.com/"}
            for attempt_cookies in attempts:
                try:
                    resp = creq.get(url, headers=headers, cookies=attempt_cookies,
                                    impersonate=impersonate, timeout=25)
                except Exception:  # noqa: BLE001
                    continue
                if resp.status_code == 200 and "__INITIAL_STATE__" in resp.text:
                    return resp.text
                if resp.status_code == 200:
                    challenged = True
    if challenged:
        raise ParseError("触发了安全验证拦截（风控窗口，间歇出现）。请稍等十几秒后重试，或更换网络环境")
    raise ParseError("页面请求失败或触发安全验证，请稍后重试")


def _xhs_user_preview(kind: dict, cookies: dict | None) -> dict:
    html = _xhs_fetch_html(kind["url"], cookies)
    state = _xhs_ssr_state(html)
    if not state:
        raise ParseError("未能从用户主页读取到笔记数据")
    videos, cursor, author = _xhs_videos_and_meta(state)
    if not videos:
        raise ParseError("用户主页未解析到笔记（可能触发安全验证，或 Cookie 未生效）")
    return {
        "kind": "specific_xhs_user",
        "title": f"{author} 的笔记" if author else "用户笔记列表",
        "videos": videos, "has_more": False,
        "context": {"plugin": PLUGIN_ID, "kind": "specific_xhs_user", "cursor": cursor},
    }


# ===========================================================================
# 三、哔哩哔哩（空间投稿列表，wbi 签名接口）
# ===========================================================================

_MIXIN_ENC_TAB = (
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
    33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40,
    61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 56, 59, 6, 63, 57, 62, 11,
    36, 20, 34, 44, 52,
)
_bili_cache: dict = {"keys": None, "ts": 0.0}
_GUEST_BUVID: list[tuple[str, str]] = []


def _bili_cookies(cookies: dict | None) -> dict:
    if cookies:
        return dict(cookies)
    if not _GUEST_BUVID:
        try:
            from curl_cffi import requests as creq
            resp = creq.get("https://api.bilibili.com/x/frontend/finger/spi",
                            headers={"User-Agent": _UA, "Referer": "https://www.bilibili.com/"},
                            impersonate="chrome131", timeout=15)
            data = (resp.json() or {}).get("data") or {}
            pair = (str(data.get("b_3") or ""), str(data.get("b_4") or ""))
        except Exception:  # noqa: BLE001
            pair = ("", "")
        if not pair[0]:
            pair = (f"{uuid.uuid4()}{int(time.time()*1000)%100000}infoc",
                    f"{uuid.uuid4()}{int(time.time()*1000)%100000}XClB")
        _GUEST_BUVID.append(pair)
    buvid3, buvid4 = _GUEST_BUVID[0]
    return {"buvid3": buvid3, "buvid4": buvid4, "b_nut": str(int(time.time()))}


def _bili_wbi_keys() -> tuple[str, str]:
    from curl_cffi import requests as creq

    now = time.time()
    if _bili_cache["keys"] and now - float(_bili_cache["ts"]) < 1800:
        return _bili_cache["keys"]
    resp = creq.get("https://api.bilibili.com/x/web-interface/nav",
                    headers={"User-Agent": _UA, "Referer": "https://www.bilibili.com/"},
                    cookies=_bili_cookies(None), impersonate="chrome131", timeout=15)
    wbi = ((resp.json() or {}).get("data") or {}).get("wbi_img") or {}
    img_key = str(wbi.get("img_url") or "").rsplit("/", 1)[-1].split(".")[0]
    sub_key = str(wbi.get("sub_url") or "").rsplit("/", 1)[-1].split(".")[0]
    if not img_key or not sub_key:
        raise ParseError("接口异常：未能获取签名密钥，请稍后重试")
    _bili_cache["keys"] = (img_key, sub_key)
    _bili_cache["ts"] = now
    return img_key, sub_key


def _bili_wbi_sign(params: dict) -> dict:
    img_key, sub_key = _bili_wbi_keys()
    mixin = "".join((img_key + sub_key)[i] for i in _MIXIN_ENC_TAB)[:32]
    signed = {k: "".join(ch for ch in str(v) if ch not in "!'()*") for k, v in params.items()}
    signed["wts"] = str(int(time.time()))
    query = urlencode(sorted(signed.items()))
    signed["w_rid"] = hashlib.md5((query + mixin).encode()).hexdigest()
    return signed


def _bili_length(text: str) -> int:
    parts = [p for p in str(text or "").strip().split(":") if p]
    if not parts or not all(p.isdigit() for p in parts):
        return 0
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + int(part)
    return seconds


def _bili_fetch_page(mid: str, page: int, cookies: dict | None) -> tuple[list[dict], int]:
    from curl_cffi import requests as creq

    payload: dict = {}
    attempts = 3 if not cookies else 1
    for attempt in range(attempts):
        params = _bili_wbi_sign({"mid": mid, "pn": page, "ps": 30, "order": "pubdate"})
        try:
            resp = creq.get(
                "https://api.bilibili.com/x/space/wbi/arc/search?" + urlencode(params),
                headers={"User-Agent": _UA, "Referer": f"https://space.bilibili.com/{mid}/",
                         "Accept": "application/json, text/plain, */*"},
                cookies=_bili_cookies(cookies), impersonate="chrome131", timeout=20)
            payload = resp.json()
        except Exception as exc:  # noqa: BLE001
            raise ParseError(f"列表请求失败：{exc}") from exc
        code = payload.get("code")
        if code == 0:
            break
        if code in (-352, -412) and attempt < attempts - 1:
            _GUEST_BUVID.clear()
            time.sleep(1.2)
            continue
        hints = {-412: "触发风控拦截：请稍后重试，或配置该平台凭证后再试",
                 -352: "触发风控校验：请稍后重试，或配置该平台凭证后再试",
                 -404: "用户不存在或已被封禁", -403: "拒绝访问（权限不足）"}
        raise ParseError(hints.get(code, f"列表接口返回错误：{code} {payload.get('message') or ''}"))
    data = payload.get("data") or {}
    total = int((data.get("page") or {}).get("count") or 0)
    videos = []
    for item in (data.get("list") or {}).get("vlist") or []:
        bvid = str(item.get("bvid") or "")
        if not bvid:
            continue
        pic = str(item.get("pic") or "")
        if pic.startswith("http://"):
            pic = "https://" + pic[7:]
        elif pic and not pic.startswith("http"):
            pic = "https:" + pic
        videos.append({"url": f"https://www.bilibili.com/video/{bvid}",
                       "title": str(item.get("title") or bvid)[:120],
                       "thumbnail": pic, "duration": _bili_length(item.get("length"))})
    return videos, total


def _bili_space_preview(kind: dict, cookies: dict | None) -> dict:
    videos, total = _bili_fetch_page(kind["mid"], 1, cookies)
    if not videos:
        raise ParseError("空间没有解析到投稿视频（该用户可能没有投稿或已被隐藏）")
    return {
        "kind": "specific_bili_space", "title": f"空间投稿（{total or len(videos)} 个）",
        "videos": videos, "has_more": total > len(videos),
        "context": {"plugin": PLUGIN_ID, "kind": "specific_bili_space",
                    "mid": kind["mid"], "next_page": 2, "total": total},
    }


def _bili_space_more(context: dict, cookies: dict | None) -> dict:
    page = int(context.get("next_page") or 2)
    videos, total = _bili_fetch_page(str(context["mid"]), page, cookies)
    loaded = (page - 1) * 30 + len(videos)
    return {"videos": videos,
            "has_more": (total > loaded) if total else len(videos) >= 30,
            "context": {**context, "next_page": page + 1, "total": total}}


# ===========================================================================
# 四、YouTube 列表（yt-dlp flat，需 JS 运行时）
# ===========================================================================

def _yt_options(cookiefile: str | None) -> dict:
    opts = {"extract_flat": "in_playlist", "skip_download": True, "ignoreerrors": True,
            "quiet": True, "no_warnings": False, "socket_timeout": 15,
            "retries": 3, "extractor_retries": 3}
    if cookiefile:
        opts["cookiefile"] = cookiefile
    import shutil
    runtimes = {n: {"path": shutil.which(n)} for n in ("deno", "node", "bun") if shutil.which(n)}
    if runtimes:
        opts["js_runtimes"] = runtimes
    return opts


class _Log:
    def __init__(self): self.messages = []
    def debug(self, m): pass
    def info(self, m): pass
    def warning(self, m):
        t = str(m).strip()
        if t: self.messages.append(t[:200])
    error = warning


def _yt_fetch(url: str, start: int, end: int, cookiefile: str | None) -> tuple[list[dict], bool]:
    import yt_dlp
    opts = _yt_options(cookiefile)
    opts["playliststart"], opts["playlistend"] = start, end
    logger = _Log()
    opts["logger"] = logger
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as exc:  # noqa: BLE001
        raise ParseError(f"列表解析失败：{exc}") from exc
    entries = list(info.get("entries") or []) if info else []
    if not entries:
        text = " ".join(logger.messages).lower()
        if "sign in to confirm" in text or "not a bot" in text:
            raise ParseError("要求登录验证：请在下载器凭证中配置有效的登录 Cookie 后重试")
        raise ParseError(logger.messages[-1] if logger.messages else "列表解析失败：未读取到任何视频")
    videos = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        eurl = entry.get("webpage_url") or entry.get("url") or ""
        vid = entry.get("id") or ""
        if not eurl and vid:
            eurl = f"https://www.youtube.com/watch?v={vid}"
        if not str(eurl).startswith(("http://", "https://")):
            continue
        thumb = entry.get("thumbnail") or ""
        if not thumb:
            for cand in (entry.get("thumbnails") or []):
                if isinstance(cand, dict) and cand.get("url"):
                    thumb = str(cand["url"])
                    break
            if not thumb and vid:
                thumb = f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
        videos.append({"url": eurl, "title": str(entry.get("title") or vid or "未命名视频")[:120],
                       "thumbnail": thumb, "duration": int(entry.get("duration") or 0)})
    return videos, len(videos) >= (end - start + 1)


def _yt_preview(kind: dict, cookiefile: str | None) -> dict:
    videos, more = _yt_fetch(kind["url"], 1, 20, cookiefile)
    title = f"搜索：{kind['search']}" if kind.get("search") else "视频列表"
    return {"kind": "specific_yt", "title": title, "videos": videos, "has_more": more,
            "context": {"plugin": PLUGIN_ID, "kind": "specific_yt",
                        "url": kind["url"], "start": 21}}


def _yt_more(context: dict, cookiefile: str | None) -> dict:
    start = int(context.get("start") or 1)
    end = start + 19
    videos, more = _yt_fetch(context["url"], start, end, cookiefile)
    return {"videos": videos, "has_more": more, "context": {**context, "start": end + 1}}


# ===========================================================================
# 五、爱奇艺公开流解析（原独立插件整体迁入）
# ===========================================================================

_TMTS_KEY = "d5fb4bd9d50c4be6948c97edd7254b0e"
_TMTS_SRC = "76f90cbd92f94a2e925d83e8ccd22cb7"
_TMTS_BASE = "https://cache.m.iqiyi.com/jp/tmts"
_M3U_CACHE: dict[tuple[str, str], tuple[str, float]] = {}
_CACHE_LOCK = threading.Lock()
_CACHE_TTL = 1800.0


def _iq_match(url: str) -> bool:
    try:
        host = (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    return host in ("iqiyi.com", "www.iqiyi.com", "m.iqiyi.com", "iqiyi.cn", "www.iqiyi.cn")


def _iq_page(url: str) -> str:
    p = urlsplit(url)
    host = (p.hostname or "").lower()
    if host in ("www.iqiyi.com", "iqiyi.com", "www.iqiyi.cn", "iqiyi.cn"):
        host = "m.iqiyi.com"
    return urlunsplit((p.scheme or "https", host, p.path, p.query, p.fragment))


def _http(url: str, *, referer: str, mobile: bool = True, cookies: dict | None = None) -> str:
    headers = {"User-Agent": _UA_MOBILE if mobile else _UA,
               "Accept": "text/html,application/xhtml+xml,application/json,*/*",
               "Accept-Language": "zh-CN,zh;q=0.9", "Referer": referer}
    if cookies:
        headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items() if k and v)
    import urllib.request
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
        return resp.read().decode("utf-8", errors="ignore")


def _abs(u: str) -> str:
    u = str(u or "").strip()
    if u.startswith("//"):
        return "https:" + u
    return u if u.startswith(("http://", "https://")) else ""


def _iq_ssr(page_url: str, cookies: dict | None = None) -> dict:
    html = _http(page_url, referer=page_url, cookies=cookies)
    m = re.search(r"window\.__INITIAL_STATE__\s*=\s*", html) or re.search(r"__INITIAL_STATE__\s*=\s*", html)
    if not m:
        raise ParseError("未找到页面公开初始状态（页面结构可能已变化或需要登录）")
    try:
        state, _ = json.JSONDecoder().raw_decode(html[m.end():].lstrip())
    except ValueError as exc:
        raise ParseError(f"页面公开初始状态解析失败：{exc}") from exc
    if not isinstance(state, dict) or not state.get("play"):
        raise ParseError("页面未返回可解析的视频信息")
    return state


def _season_num(text: str, default: int) -> int:
    m = re.search(r"第\s*([0-9]+|[一二三四五六七八九十]+)\s*季", str(text or ""))
    if not m:
        return default
    raw = m.group(1)
    cn = {"一":1,"二":2,"三":3,"四":4,"五":5,"六":6,"七":7,"八":8,"九":9,"十":10}
    if raw.isdigit():
        return max(1, int(raw))
    return cn.get(raw, cn.get(raw[-1], default)) if len(raw) == 1 else cn.get(raw[-1], default)


def _episode_num(v: dict, idx: int) -> int:
    for key in ("pd", "order", "episode", "setNumber"):
        try:
            n = int(v.get(key) or 0)
            if 0 < n < 10000:
                return n
        except (TypeError, ValueError):
            pass
    text = " ".join(str(v.get(k) or "") for k in ("shortTitle", "subTitle", "vt", "videoName", "title"))
    m = re.search(r"第\s*([0-9]+)\s*集", text)
    return max(1, int(m.group(1))) if m else idx


def _iq_build(state: dict, page_url: str) -> tuple[str, list[dict], list[dict]]:
    play = state.get("play") or {}
    info = play.get("videoInfo") or {}
    album = play.get("albumInfo") or {}
    vl = play.get("videoList") or {}
    raw = [x for x in (vl.get("videos") or []) if isinstance(x, dict)]
    if not raw:
        raise ParseError("该页面未返回任何公开选集")
    try:
        default_season = max(1, int(info.get("season") or 0) or _season_num(str(album.get("albumName") or ""), 1))
    except (TypeError, ValueError):
        default_season = 1
    album_name = str(album.get("albumName") or info.get("videoName") or "剧集").strip()
    videos = []
    for i, v in enumerate(raw, 1):
        page = _abs(v.get("pageUrl") or v.get("videoUrl") or "")
        if not page:
            continue
        season = _season_num(" ".join(str(v.get(k) or "") for k in ("shortTitle", "albumName")), default_season)
        ep = _episode_num(v, i)
        sub = str(v.get("subTitle") or v.get("vt") or "").strip()
        videos.append({"url": page, "title": f"第{season}季 第{ep:03d}集"[:180],
                       "episode_name": (f"第{ep:03d}集" + (f" · {sub}" if sub else ""))[:120],
                       "season": f"第{season}季", "season_number": season,
                       "thumbnail": _abs(v.get("qualityImageUrl") or v.get("imageUrl") or ""),
                       "duration": 0})
    buckets: dict[int, list[dict]] = {}
    for item in videos:
        buckets.setdefault(int(item.get("season_number") or default_season), []).append(item)
    seasons = [{"key": f"s{num}", "season_number": num, "label": f"第{num}季",
                "episode_count": len(buckets[num]), "videos": buckets[num]} for num in sorted(buckets)]
    return (album_name or str(info.get("videoName") or "剧集"))[:120], seasons, videos


def _iq_stream(tvid: str, vid: str, cookies: dict | None = None) -> str:
    key = (str(tvid), str(vid))
    now = time.time()
    with _CACHE_LOCK:
        hit = _M3U_CACHE.get(key)
        if hit and hit[1] > now:
            return hit[0]
    tm = int(now * 1000)
    sc = hashlib.md5((str(tm) + _TMTS_KEY + key[0]).encode()).hexdigest()
    query = urlencode({"tvid": key[0], "vid": key[1], "src": _TMTS_SRC, "sc": sc, "t": tm})
    body = _http(f"{_TMTS_BASE}/{key[0]}/{key[1]}/?{query}",
                 referer="https://www.iqiyi.com/", mobile=False, cookies=cookies).strip()
    if body.startswith("var tvInfoJs="):
        body = body[len("var tvInfoJs="):]
    try:
        data = json.loads(body.strip().rstrip(";"))
    except ValueError as exc:
        raise ParseError(f"公开播放流接口返回异常：{exc}") from exc
    if data.get("code") != "A00000":
        raise ParseError(f"平台未返回可播放的公开流（code={data.get('code')}）")
    d = data.get("data") or {}
    candidates = []
    if str(d.get("m3utx") or "").strip():
        candidates.append(str(d["m3utx"]))
    for stream in reversed(list(d.get("vidl") or [])):
        if isinstance(stream, dict) and stream.get("m3u"):
            candidates.append(str(stream["m3u"]))
    url = ""
    for u in candidates:
        low = u.lower()
        if "qd_index=ad" in low or "/ad/" in low or "advert" in low:
            continue
        if u.startswith(("http://", "https://")):
            url = u
            break
    if not url:
        raise ParseError("公开流中未找到正片 M3U8（可能仅授权试看或需要登录）")
    with _CACHE_LOCK:
        _M3U_CACHE[key] = (url, now + _CACHE_TTL)
    return url


def _iq_media_info(state: dict, page_url: str, cookies: dict | None = None) -> dict:
    play = state.get("play") or {}
    load = play.get("loadInfo") or {}
    info = play.get("videoInfo") or {}
    album = play.get("albumInfo") or {}
    tvid = str(load.get("qipuId") or info.get("qipuId") or info.get("videoId") or "").strip()
    vid = str(load.get("vid") or "").strip()
    if not tvid or not vid:
        raise ParseError("页面未返回视频标识，无法取得公开播放流")
    direct = _iq_stream(tvid, vid, cookies)
    return {
        "title": str(load.get("videoName") or info.get("videoName") or album.get("albumName") or "视频")[:200],
        "uploader": "公开视频", "duration": int(load.get("duration") or info.get("duration") or 0),
        "thumbnail": _abs(load.get("imageUrl") or info.get("imageUrl") or album.get("imageUrl") or ""),
        "webpage_url": page_url, "direct_url": direct[:2000], "ext": "m3u8", "resolution": "",
        "note": "使用平台公开返回的正片流；广告由播放器前端单独加载，不在该流中。",
    }


def _iq_vod(url: str, mode: str = "series", cookies: dict | None = None) -> dict | None:
    if not _iq_match(url) or ".m3u8" in url.lower():
        return None
    state = _iq_ssr(_iq_page(url), cookies)
    title, seasons, videos = _iq_build(state, url)
    info = None
    if mode == "single":
        try:
            info = _iq_media_info(state, url, cookies)
        except ParseError as exc:
            info = {"title": title, "direct_url": "", "note": str(exc)}
    album = (state.get("play") or {}).get("albumInfo") or {}
    return {"stage": "content", "scheme": "plugin:specific_parser", "title": title,
            "line_id": "", "poster": _abs(album.get("imageUrl") or ""),
            "seasons": seasons, "videos": videos, "info": info}


# ===========================================================================
# 钩子：统一入口
# ===========================================================================

def match(url: str) -> bool:
    """本插件接管的 URL：四个列表平台 + 爱奇艺。"""
    try:
        host = (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    return (
        host in ("iqiyi.com", "www.iqiyi.com", "m.iqiyi.com", "iqiyi.cn", "www.iqiyi.cn")
        or host in ("douyin.com", "www.douyin.com", "iesdouyin.com")
        or host in ("xiaohongshu.com", "www.xiaohongshu.com", "xhslink.com")
        or host == "space.bilibili.com"
        or host in ("youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be")
    )


def detect_list_kind(url: str) -> dict | None:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower().rstrip(".")
    path = parsed.path.rstrip("/")
    query = parse_qs(parsed.query)

    if host == "youtube.com" or host.endswith(".youtube.com"):
        playlist_id = (query.get("list") or [""])[0].strip()
        if playlist_id:
            return {"kind": "specific_yt", "plugin": PLUGIN_ID, "url": url, "playlist_id": playlist_id}
        if re.match(r"^/(channel|c|user)/[^/]+", path) or path.startswith("/@"):
            return {"kind": "specific_yt", "plugin": PLUGIN_ID, "url": url, "playlist_id": ""}
        if path == "/results":
            keyword = (query.get("search_query") or [""])[0].strip()
            if keyword:
                return {"kind": "specific_yt", "plugin": PLUGIN_ID, "url": url,
                        "playlist_id": "", "search": unquote_plus(keyword)}
        return None

    if host == "douyin.com" or host.endswith(".douyin.com"):
        user_match = re.match(r"^/user/(MS4wLjABAAAA[\w-]+)", path)
        if user_match:
            return {"kind": "specific_douyin_user", "plugin": PLUGIN_ID,
                    "sec_user_id": user_match.group(1), "url": url}
        search_match = re.match(r"^/(?:jingxuan/)?search/([^/?]+)", path)
        if search_match:
            return {"kind": "specific_douyin_search", "plugin": PLUGIN_ID,
                    "keyword": unquote(search_match.group(1)), "url": url}
        return None

    if host == "xiaohongshu.com" or host.endswith(".xiaohongshu.com"):
        if re.match(r"^/user/profile/([0-9a-f]{16,})", path):
            return {"kind": "specific_xhs_user", "plugin": PLUGIN_ID,
                    "user_id": re.match(r"^/user/profile/([0-9a-f]{16,})", path).group(1),
                    "url": url}
        return None

    if host == "space.bilibili.com":
        mid_match = re.match(r"^/(\d+)(?:/(?:uploads?/video|video|uploads?/article))?$", path)
        if mid_match:
            return {"kind": "specific_bili_space", "plugin": PLUGIN_ID,
                    "mid": mid_match.group(1), "url": url}
        return None

    if _iq_match(url) and ".m3u8" not in url.lower():
        return {"kind": "specific_iqiyi_list", "plugin": PLUGIN_ID,
                "url": _iq_page(url), "page_url": url}
    return None


def preview(kind: dict, cookies: dict | None = None, cookiefile: str | None = None) -> dict | None:
    k = str((kind or {}).get("kind") or "")
    if k == "specific_douyin_user":
        return _douyin_user_preview(kind, cookies)
    if k == "specific_douyin_search":
        return _douyin_search_preview(kind, cookies)
    if k == "specific_xhs_user":
        return _xhs_user_preview(kind, cookies)
    if k == "specific_bili_space":
        return _bili_space_preview(kind, cookies)
    if k == "specific_yt":
        return _yt_preview(kind, cookiefile)
    if k == "specific_iqiyi_list":
        page_url = str(kind.get("page_url") or kind.get("url") or "")
        state = _iq_ssr(_iq_page(page_url), cookies)
        title, _seasons, videos = _iq_build(state, page_url)
        return {"kind": "specific_iqiyi_list", "title": title, "videos": videos,
                "context": {"plugin": PLUGIN_ID, "kind": "specific_iqiyi_list",
                            "page_url": page_url}, "has_more": False}
    return None


def more(context: dict, cookies: dict | None = None, cookiefile: str | None = None) -> dict | None:
    k = str((context or {}).get("kind") or "")
    if k == "specific_douyin_user":
        return _douyin_user_more(context, cookies)
    if k == "specific_douyin_search":
        return _douyin_search_more(context, cookies)
    if k == "specific_bili_space":
        return _bili_space_more(context, cookies)
    if k == "specific_yt":
        return _yt_more(context, cookiefile)
    if k == "specific_iqiyi_list":
        return {"kind": "specific_iqiyi_list", "title": "", "videos": [],
                "context": context, "has_more": False}
    return None


def resolve_vod(url: str, mode: str = "series", line_id: str | None = None,
                cookies: dict | None = None) -> dict | None:
    """剧集解析：爱奇艺返回季 / 集清单；其它来源本插件不接管剧集线路。"""
    if _iq_match(url):
        return _iq_vod(url, mode, cookies)
    return None


def resolve_media(url: str, cookies: dict | None = None) -> dict | None:
    """单视频 → 可下载直链：仅爱奇艺公开流；其它来源交回 yt-dlp 通用引擎。"""
    if _iq_match(url) and ".m3u8" not in url.lower():
        try:
            state = _iq_ssr(_iq_page(url), cookies)
            return _iq_media_info(state, url, cookies)
        except ParseError:
            return None
    return None


def validate_cookie(platform: str, cookies: dict, timeout: float = 10.0) -> dict | None:
    """平台凭证登录态校验（原 platforms.py 的 B站 / 抖音校验迁入）。"""
    header = "; ".join(f"{k}={v}" for k, v in (cookies or {}).items() if k and v)
    import urllib.error
    import urllib.request

    if platform == "bilibili":
        req = urllib.request.Request(
            "https://api.bilibili.com/x/web-interface/nav",
            headers={"User-Agent": _UA, "Cookie": header, "Referer": "https://www.bilibili.com/"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "uname": "", "message": f"网络或响应异常：{exc}"}
        if data.get("code") == 0 and (data.get("data") or {}).get("isLogin"):
            return {"ok": True, "uname": str(data["data"].get("uname", "")), "message": "登录有效"}
        return {"ok": False, "uname": "", "message": "Cookie 已失效或未登录，请重新获取"}

    if platform == "douyin":
        for url in ("https://creator.douyin.com/aweme/v1/creator/data/user/info/",
                    "https://creator.douyin.com/web/api/media/user/info/"):
            try:
                req = urllib.request.Request(
                    url, headers={"User-Agent": _UA, "Cookie": header,
                                  "Referer": "https://creator.douyin.com/",
                                  "Accept": "application/json, text/plain, */*"})
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    data = json.loads(resp.read().decode("utf-8", errors="ignore"))
                if str(data.get("status_code", -1)) == "0":
                    user = data.get("user") or data.get("data") or {}
                    return {"ok": True, "uname": str(user.get("nickname") or user.get("name") or ""),
                            "message": "登录有效"}
            except Exception:  # noqa: BLE001
                continue
        return {"ok": False, "uname": "", "message": "Cookie 未通过校验，请重新获取"}

    return None
