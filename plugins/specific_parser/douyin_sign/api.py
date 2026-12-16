# encoding: utf-8
"""抖音 Web API 双签名客户端（a_bogus + x-secsdk-web-signature）。

签名链逆向自 secsdk-crypto（ABogus）与 TikTokDownloader 适配的 WebSign：
1. 受保护端点（/aweme/post/、/aweme/detail/ 等）先做 WebSign 规范化 query；
2. 对 query 生成 ABogus 签名并追加 a_bogus 参数；
3. 受保护端点再追加 timestamp + x-secsdk-web-signature（MD5(uifid_ts_SALT_hashed)）。
"""
from __future__ import annotations

import json
import time
import urllib.parse
from hashlib import md5
from pathlib import Path

from curl_cffi import requests as creq

from .abogus import ABogus

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
SALT = "A96D855A08C0A9707F8BEF0D9A527E4E"
UIFID_PARAM = "uifid"
TIMESTAMP_PARAM = "timestamp"
SIGNATURE_PARAM = "x-secsdk-web-signature"

# 需要双签名的受保护路径（缺 uifid → "Uifid Not Found"；缺签名 → "Signature Not Found"）
SIGNED_PATHS = frozenset({
    "/aweme/v1/web/aweme/post/",
    "/aweme/v1/web/aweme/detail/",
    "/aweme/v1/web/aweme/favorite/",
    "/aweme/v1/web/aweme/listcollection/",
    "/aweme/v1/web/aweme/listuserlike/",
    "/aweme/v1/web/mix/aweme/",
    "/aweme/v1/web/aweme/user/",
    "/aweme/v1/web/user/profile/other/",
    "/aweme/v1/web/user/profile/self/",
    "/aweme/v1/web/aweme/search/",
})

_BASE_URL = "https://www.douyin.com"


# ---- WebSign（移植自 TikTokDownloader src/encrypt/websign.py）----

def _query_pairs(query: str) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for part in query.split("&"):
        if not part:
            continue
        name, _, value = part.partition("=")
        pairs.append((urllib.parse.unquote(name), urllib.parse.unquote(value)))
    return pairs


def _encode_pairs(pairs: list[tuple[str, str]]) -> str:
    return "&".join(
        f"{urllib.parse.quote(n, safe='*-._')}={urllib.parse.quote(v, safe='*-._')}"
        for n, v in pairs
    )


def websign_normalize(query: str) -> str:
    return _encode_pairs(_query_pairs(query))


def web_sign(query: str, uifid: str, timestamp: int | None = None) -> str:
    stamp = str(int(time.time() if timestamp is None else timestamp))
    pairs = _query_pairs(query)
    if not any(name == UIFID_PARAM for name, _ in pairs):
        pairs.append((UIFID_PARAM, uifid))
    pairs.append((TIMESTAMP_PARAM, stamp))
    hashed = _encode_pairs(pairs)
    signature = md5(f"{uifid}_{stamp}_{SALT}_{hashed}".encode()).hexdigest()
    return f"{hashed}&{SIGNATURE_PARAM}={signature}"


# ---- 请求封装 ----

def _common_params(cookies: dict) -> dict:
    return {
        "device_platform": "webapp", "aid": "6383", "channel": "channel_pc_web",
        "version_code": "290100", "version_name": "29.1.0",
        "cookie_enabled": "true", "screen_width": "1920", "screen_height": "1080",
        "browser_language": "zh-CN", "browser_platform": "Win32",
        "browser_name": "Chrome", "browser_version": "131.0.0.0",
        "browser_online": "true", "engine_name": "Blink", "engine_version": "131.0.0.0",
        "os_name": "Windows", "os_version": "10", "cpu_core_num": "20",
        "device_memory": "8", "platform": "PC", "downlink": "10",
        "effective_type": "4g", "round_trip_time": "0",
        "update_version_code": "170400", "pc_client_type": "2",
        "pc_libra_divert": "Windows", "support_h265": "0", "support_dash": "0",
        "cut_version": "1", "publish_video_strategy_type": "2",
    }


def _uifid(cookies: dict) -> str:
    return str(cookies.get("UIFID") or cookies.get("UIFID_TEMP") or "")


def sign_url(path: str, params: dict, cookies: dict) -> str:
    """normalize（受保护路径）→ ABogus → websign（受保护路径）。"""
    protected = path in SIGNED_PATHS
    query = urllib.parse.urlencode(params)
    if protected:
        query = websign_normalize(query)
    a_bogus = ABogus(user_agent=UA).get_value(query)
    signed_query = f"{query}&a_bogus={urllib.parse.quote(a_bogus, safe='')}"
    if protected:
        signed_query = web_sign(signed_query, _uifid(cookies))
    return f"{_BASE_URL}{path}?{signed_query}"


def call(path: str, params: dict, cookies: dict, *, referer: str = "https://www.douyin.com/"):
    url = sign_url(path, params, cookies)
    resp = creq.get(url, headers={
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "Referer": referer,
        "Origin": _BASE_URL,
    }, cookies=cookies, impersonate="chrome131", timeout=20)
    try:
        return resp.status_code, json.loads(resp.text)
    except Exception:  # noqa: BLE001
        return resp.status_code, resp.text[:200]


def _base_params(cookies: dict) -> dict:
    params = _common_params(cookies)
    params["uifid"] = _uifid(cookies)
    fp = str(cookies.get("s_v_web_id") or "")
    params["webid"] = str(cookies.get("webid") or "7701601160851883571")
    if fp:
        params["verifyFp"] = fp
        params["fp"] = fp
    return params


def user_post_list(cookies: dict, sec_user_id: str, max_cursor: str = "0", count: int = 18):
    """博主主页视频列表（双签名受保护端点）。"""
    params = _base_params(cookies)
    params.update({
        "sec_user_id": sec_user_id,
        "max_cursor": str(max_cursor),
        "locate_query": "false",
        "need_time_list": "1",
        "time_list_query": "0",
        "whale_cut_token": "",
        "count": str(count),
        "from_user_page": "1",
    })
    return call("/aweme/v1/web/aweme/post/", params, cookies)


def search_videos(cookies: dict, keyword: str, offset: int = 0, count: int = 15,
                  from_group_id: str = ""):
    """综合搜索视频（ABogus 单签名端点）；翻页需带上一页最后一条的 aweme_id。"""
    params = _base_params(cookies)
    params.update({
        "search_channel": "aweme_general",
        "sort_type": "0",
        "publish_time": "0",
        "keyword": keyword,
        "search_source": "normal_search",
        "query_correct_type": "1",
        "is_filter_search": "0",
        "from_group_id": str(from_group_id or ""),
        "offset": str(offset),
        "count": str(count),
        "pc_client_type": "1",
    })
    return call("/aweme/v1/web/general/search/single/", params, cookies)


def aweme_detail(cookies: dict, aweme_id: str):
    """单视频详情（双签名受保护端点）。"""
    params = _base_params(cookies)
    params.update({
        "aweme_id": str(aweme_id),
        "version_code": "170400",
        "version_name": "17.4.0",
    })
    return call("/aweme/v1/web/aweme/detail/", params, cookies)


def video_page_url(aweme_id) -> str:
    return f"https://www.douyin.com/video/{aweme_id}"


def parse_aweme(item: dict) -> dict | None:
    """aweme dict → {url,title,thumbnail,duration,aweme_id}。"""
    if not isinstance(item, dict) or not item.get("aweme_id"):
        return None
    video = item.get("video") or {}
    cover = video.get("cover") or {}
    urls = [u for u in (cover.get("url_list") or []) if isinstance(u, str) and u]
    duration = item.get("duration") or 0
    author = (item.get("author") or {}).get("nickname") or ""
    desc = str(item.get("desc") or "").strip()
    title = f"{author}：{desc}" if author and desc else (desc or author or "未命名视频")
    return {
        "url": video_page_url(item.get("aweme_id")),
        "title": title[:120],
        "thumbnail": urls[0] if urls else "",
        "duration": round(duration / 1000) if duration else 0,
        "aweme_id": str(item.get("aweme_id")),
    }


def extract_direct_video_url(cookies: dict, aweme_id: str) -> tuple[str, str] | None:
    """detail API 解析可直接下载的媒体直链。

    返回 (直链 URL, 标题)；解析失败返回 None。优先 play_addr，
    其次 download_addr / bit_rate，最后用 uri 拼 aweme 播放接口。
    """
    status, data = aweme_detail(cookies, aweme_id)
    item = data.get("aweme_detail") if isinstance(data, dict) else None
    if not isinstance(item, dict):
        return None
    video = item.get("video") or {}
    candidates = [video.get("play_addr"), video.get("download_addr")]
    for rate in (video.get("bit_rate") or []):
        if isinstance(rate, dict):
            candidates.append(rate.get("play_addr"))
    direct = ""
    for addr in candidates:
        if not isinstance(addr, dict):
            continue
        for url in (addr.get("url_list") or []):
            if isinstance(url, str) and url.startswith("http"):
                direct = url
                break
        if direct:
            break
    if not direct:
        uri = str((video.get("play_addr") or {}).get("uri") or "")
        if uri:
            direct = (
                "https://aweme.snssdk.com/aweme/v1/play/?video_id="
                + urllib.parse.quote(uri, safe="")
                + "&ratio=720p&line=0"
            )
    if not direct:
        return None
    parsed = parse_aweme(item) or {}
    return direct, str(parsed.get("title") or "未命名视频")
