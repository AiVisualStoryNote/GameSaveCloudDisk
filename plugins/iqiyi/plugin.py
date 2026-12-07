# -*- coding: utf-8 -*-
"""爱奇艺公开流解析插件（GameSaveCloudDisk v1.36.0 插件示例）。

技术路线（仅使用平台公开返回，合规边界见 docs/plugins/04-合规与免责说明.md）
---------------------------------------------------------------------------
1. PC 新版播放页 ``www.iqiyi.com/v_xxx.html`` 是 SPA 壳，页面内没有可直接用的视频信息；
   移动版 ``m.iqiyi.com/v_xxx.html`` 会在 HTML 里内联 ``window.__INITIAL_STATE__``，
   匿名即可拿到 ``play.videoInfo`` / ``play.albumInfo`` / ``play.videoList.videos``，
   包含剧名、第几季、第几集、每条选集的 ``qipuId``(=tvid) 与 ``vid``、封面。
2. 需要真实流时调用平台公开的播放流信息接口
   ``https://cache.m.iqiyi.com/jp/tmts/{tvid}/{vid}/?...``（返回 JSONP ``var tvInfoJs={...}``），
   签名 ``sc = md5(str(tm) + KEY + tvid)`` 取自公开的 yt-dlp 提取器实现。
   实测匿名请求返回 ``code=A00000`` 与多档清晰度；其中 ``m3utx`` 为正片文本流，
   分片全部 ``qd_index=vod``、无 ``DISCONTINUITY`` —— 广告由播放器前端单独加载，
   并不在这条正片流里。插件仍对 ``qd_index!=vod`` / 广告分片做过滤兜底。
3. 本插件不伪造会员身份、不破解 DRM / 加密播放、不绕过任何付费或验证机制。
   若平台只授权试看，则只返回平台公开授权可播放的那一段流。

插件只依赖 Python 标准库，不写入工程用户数据目录；解析缓存仅存于进程内存。
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from urllib.parse import urlsplit, urlunsplit

PLUGIN_ID = "iqiyi"

_UA_MOBILE = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/16.6 Mobile/15E148 Safari/604.1"
)
_UA_PC = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
_TIMEOUT = 12

# 公开播放流信息接口的签名常量（来自 yt-dlp 的 IqiyiIE 实现）
_TMTS_KEY = "d5fb4bd9d50c4be6948c97edd7254b0e"
_TMTS_SRC = "76f90cbd92f94a2e925d83e8ccd22cb7"
_TMTS_BASE = "https://cache.m.iqiyi.com/jp/tmts"

_CACHE_LOCK = threading.Lock()
_M3U_CACHE: dict[tuple[str, str], tuple[str, float]] = {}   # (tvid, vid) -> (url, 过期时间)
_CACHE_TTL = 1800.0


class IqiyiPluginError(RuntimeError):
    """插件内部解析错误（由宿主转成面向用户的提示）。"""


# ---------------------------------------------------------------------------
# HTTP / 解析基础
# ---------------------------------------------------------------------------

def _http(url: str, *, referer: str = "https://m.iqiyi.com/", mobile: bool = True,
          cookies: dict | None = None) -> str:
    headers = {
        "User-Agent": _UA_MOBILE if mobile else _UA_PC,
        "Accept": "text/html,application/xhtml+xml,application/json,*/*",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Referer": referer,
    }
    if cookies:
        headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items() if k and v)
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
        return resp.read().decode("utf-8", errors="ignore")


def _to_page_url(url: str) -> str:
    """把 PC 播放页归一到移动版（SSR 数据源）；已是移动版则原样返回。"""
    p = urlsplit(url)
    host = (p.hostname or "").lower()
    if host in ("www.iqiyi.com", "iqiyi.com", "www.iqiyi.cn", "iqiyi.cn"):
        host = "m.iqiyi.com"
    return urlunsplit((p.scheme or "https", host, p.path, p.query, p.fragment))


def _abs_url(u: str) -> str:
    u = str(u or "").strip()
    if u.startswith("//"):
        return "https:" + u
    if u.startswith(("http://", "https://")):
        return u
    return ""


def _ssr(page_url: str, cookies: dict | None = None) -> dict:
    html = _http(page_url, referer=page_url, cookies=cookies)
    marker = re.search(r"window\.__INITIAL_STATE__\s*=\s*", html)
    if not marker:
        # 兼容部分页面直接赋值 __INITIAL_STATE__（无 window. 前缀）
        marker = re.search(r"__INITIAL_STATE__\s*=\s*", html)
    if not marker:
        raise IqiyiPluginError("未找到页面公开初始状态（页面结构可能已变化或需要登录）")
    try:
        state, _ = json.JSONDecoder().raw_decode(html[marker.end():].lstrip())
    except (ValueError, json.JSONDecodeError) as exc:
        raise IqiyiPluginError(f"页面公开初始状态解析失败：{exc}") from exc
    if not isinstance(state, dict) or not (state.get("play") or {}):
        raise IqiyiPluginError("页面未返回可解析的视频信息")
    return state


def _play(state: dict) -> dict:
    return state.get("play") or {}


def _season_num(text: str, default: int) -> int:
    m = re.search(r"第\s*([0-9]+|[一二三四五六七八九十]+)\s*季", str(text or ""))
    if not m:
        return default
    raw = m.group(1)
    cn = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
          "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
    if raw.isdigit():
        return max(1, int(raw))
    if raw in cn:
        return cn[raw]
    # 「十二」等组合，简单取末位
    return cn.get(raw[-1], default)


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
    if m:
        return max(1, int(m.group(1)))
    return idx


def _norm_video(v: dict, idx: int, default_season: int, album_name: str) -> dict | None:
    page = _abs_url(v.get("pageUrl") or v.get("videoUrl") or "")
    if not page:
        return None
    # 季号优先取选集标题里的「第N季」，否则用当前专辑的季号
    season = _season_num(" ".join(str(v.get(k) or "") for k in ("shortTitle", "albumName")), default_season)
    ep = _episode_num(v, idx)
    season_label = f"第{season}季"
    sub = str(v.get("subTitle") or v.get("vt") or "").strip()
    ep_name = f"第{ep:03d}集" + (f" · {sub}" if sub and sub not in str(v.get("shortTitle") or "") else "")
    thumb = _abs_url(v.get("qualityImageUrl") or v.get("imageUrl") or "")
    return {
        "url": page,
        "title": f"{season_label} 第{ep:03d}集"[:180],
        "episode_name": ep_name[:120],
        "season": season_label,
        "season_number": season,
        "thumbnail": thumb,
        "duration": 0,
        "_album": album_name,
    }


def _build(state: dict, page_url: str) -> tuple[str, list[dict], list[dict]]:
    """从 SSR 状态构造 (标题, 季分组, 扁平选集)。"""
    play = _play(state)
    info = play.get("videoInfo") or {}
    album = play.get("albumInfo") or {}
    vl = play.get("videoList") or {}
    raw = [x for x in (vl.get("videos") or []) if isinstance(x, dict)]
    if not raw:
        raise IqiyiPluginError("该页面未返回任何公开选集")
    try:
        default_season = max(1, int(info.get("season") or 0) or
                             _season_num(str(album.get("albumName") or ""), 1))
    except (TypeError, ValueError):
        default_season = 1
    album_name = str(album.get("albumName") or info.get("videoName") or "爱奇艺剧集").strip()
    videos: list[dict] = []
    for i, v in enumerate(raw, 1):
        item = _norm_video(v, i, default_season, album_name)
        if item:
            videos.append(item)
    # 按「第N季」分组：有分季信息时前端自动出现对应 tab
    buckets: dict[int, list[dict]] = {}
    for item in videos:
        buckets.setdefault(int(item.get("season_number") or default_season), []).append(item)
    seasons = []
    for num in sorted(buckets):
        label = f"第{num}季"
        seasons.append({
            "key": f"s{num}",
            "season_number": num,
            "label": label,
            "episode_count": len(buckets[num]),
            "videos": buckets[num],
        })
    title = album_name or str(info.get("videoName") or "爱奇艺剧集")
    return title[:120], seasons, videos


# ---------------------------------------------------------------------------
# 公开播放流
# ---------------------------------------------------------------------------

def _tmts(tvid: str, vid: str, cookies: dict | None = None) -> dict:
    tm = int(time.time() * 1000)
    sc = hashlib.md5((str(tm) + _TMTS_KEY + tvid).encode()).hexdigest()
    query = urllib.parse.urlencode({"tvid": tvid, "vid": vid, "src": _TMTS_SRC, "sc": sc, "t": tm})
    url = f"{_TMTS_BASE}/{tvid}/{vid}/?{query}"
    body = _http(url, referer="https://www.iqiyi.com/", mobile=False, cookies=cookies).strip()
    if body.startswith("var tvInfoJs="):
        body = body[len("var tvInfoJs="):]
    body = body.strip().rstrip(";")
    try:
        data = json.loads(body)
    except (ValueError, json.JSONDecodeError) as exc:
        raise IqiyiPluginError(f"公开播放流接口返回异常：{exc}") from exc
    if data.get("code") != "A00000":
        raise IqiyiPluginError(f"平台未返回可播放的公开流（code={data.get('code')}）")
    return data.get("data") or {}


def _pick_m3u8(d: dict) -> str:
    """优先取正片文本流 m3utx；否则从 vidl 中挑非广告分片的正片流。

    广告段由播放器前端单独加载，不在正片 M3U8 中；这里再对 URL 特征做一次兜底，
    排除 ``qd_index=ad`` / 明显的广告分片地址。
    """
    candidates: list[str] = []
    m3utx = str(d.get("m3utx") or "").strip()
    if m3utx:
        candidates.append(m3utx)
    for stream in reversed(list(d.get("vidl") or [])):
        if isinstance(stream, dict) and stream.get("m3u"):
            candidates.append(str(stream["m3u"]))
    for u in candidates:
        low = u.lower()
        if "qd_index=ad" in low or "/ad/" in low or "advert" in low:
            continue
        if not u.startswith(("http://", "https://")):
            continue
        return u
    raise IqiyiPluginError("平台公开流中未找到正片 M3U8（可能仅授权试看或需要登录）")


def _stream_for(tvid: str, vid: str, cookies: dict | None = None) -> str:
    key = (str(tvid), str(vid))
    now = time.time()
    with _CACHE_LOCK:
        hit = _M3U_CACHE.get(key)
        if hit and hit[1] > now:
            return hit[0]
    url = _pick_m3u8(_tmts(key[0], key[1], cookies))
    with _CACHE_LOCK:
        _M3U_CACHE[key] = (url, now + _CACHE_TTL)
    return url


def _media_info(state: dict, page_url: str, cookies: dict | None = None) -> dict:
    play = _play(state)
    load = play.get("loadInfo") or {}
    info = play.get("videoInfo") or {}
    album = play.get("albumInfo") or {}
    tvid = str(load.get("qipuId") or info.get("qipuId") or info.get("videoId") or "").strip()
    vid = str(load.get("vid") or "").strip()
    if not tvid or not vid:
        raise IqiyiPluginError("页面未返回视频标识，无法取得公开播放流")
    direct = _stream_for(tvid, vid, cookies)
    title = str(load.get("videoName") or info.get("videoName") or
                album.get("albumName") or "爱奇艺视频").strip()
    poster = _abs_url(load.get("imageUrl") or info.get("imageUrl") or album.get("imageUrl") or "")
    return {
        "title": title[:200],
        "uploader": "爱奇艺",
        "duration": int(load.get("duration") or info.get("duration") or 0),
        "thumbnail": poster,
        "webpage_url": page_url,
        "direct_url": direct[:2000],
        "ext": "m3u8",
        "resolution": "",
        "note": "使用平台公开返回的正片流；广告由播放器前端单独加载，不在该流中。",
    }


# ---------------------------------------------------------------------------
# 插件钩子（函数名由宿主 plugins.dispatch 约定）
# ---------------------------------------------------------------------------

def match(url: str) -> bool:
    try:
        host = (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    return host == "iqiyi.com" or host.endswith(".iqiyi.com") or host.endswith(".iqiyi.cn")


def detect_list_kind(url: str) -> dict | None:
    if not match(url) or ".m3u8" in url.lower():
        return None
    return {
        "kind": "iqiyi_list",
        "plugin": PLUGIN_ID,
        "url": _to_page_url(url),
        "page_url": url,
    }


def preview(kind: dict, cookies: dict | None = None, cookiefile: str | None = None) -> dict | None:
    page_url = str(kind.get("page_url") or kind.get("url") or "")
    if not page_url:
        return None
    state = _ssr(_to_page_url(page_url), cookies)
    title, _seasons, videos = _build(state, page_url)
    # 移动版 SSR 只公开首页选集（通常 50 条）；分页接口需平台签名，不在公开返回范围内，
    # 因此这里如实给出首页全部选集，不伪造 has_more。
    return {
        "kind": "iqiyi_list",
        "title": title,
        "videos": videos,
        "context": {
            "plugin": PLUGIN_ID,
            "kind": "iqiyi_list",
            "page_url": page_url,
            "page": 1,
        },
        "has_more": False,
    }


def more(context: dict, cookies: dict | None = None, cookiefile: str | None = None) -> dict | None:
    """分页兜底：公开 SSR 只提供首页，优雅结束（不再触发加载更多）。"""
    return {
        "kind": "iqiyi_list",
        "title": "",
        "videos": [],
        "context": context,
        "has_more": False,
    }


def resolve_vod(url: str, mode: str = "series", line_id: str | None = None) -> dict | None:
    """线路优先入口：爱奇艺无「线路」概念，直接返回 stage=content 的季 / 选集清单。"""
    if not match(url) or ".m3u8" in url.lower():
        return None
    page_url = _to_page_url(url)
    state = _ssr(page_url)
    title, seasons, videos = _build(state, url)
    info = None
    if mode == "single":
        try:
            info = _media_info(state, url)
        except IqiyiPluginError as exc:
            info = {"title": title, "direct_url": "", "note": str(exc)}
    album = _play(state).get("albumInfo") or {}
    return {
        "stage": "content",          # 无线路 → 直接展示视频列表（不进入选线路阶段）
        "scheme": "plugin:iqiyi",
        "title": title,
        "line_id": line_id or "",
        "poster": _abs_url(album.get("imageUrl") or ""),
        "seasons": seasons,
        "videos": videos,
        "info": info,
    }


def resolve_media(url: str, cookies: dict | None = None) -> dict | None:
    """把播放页地址解析成可下载的正片 M3U8 直链。

    已是媒体直链时返回 None —— 宿主会原样保留，避免对带签名的临时直链二次解析。
    """
    if not match(url) or ".m3u8" in url.lower():
        return None
    state = _ssr(_to_page_url(url), cookies)
    return _media_info(state, url, cookies)
