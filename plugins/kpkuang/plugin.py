# -*- coding: utf-8 -*-
"""看片狂人线路 / 剧集解析插件（GameSaveCloudDisk v1.36.0 插件示例）。

站点公开的播放页结构
--------------------
``https://www.kpkuang.de/vodplay/<id>-<sid>-<nid>.html`` 页面里：

* 每条「线路」是一个 ``<div class="al-episode-line" id="al-line-N"
  data-provider="..." data-label="...">`` 面板，对应的 tab 按钮上有集数；
  面板内是 ``<a class="al-episode" href="/vodplay/..."><span>S1_EP1_中文字幕</span></a>``
  形式的选集链接。插件只读取这些节点，页面导航、播放器、下载按钮、广告位链接一律排除。
* 当前集配置在 ``<script id="al-playback-config" type="application/json">``，
  含 ``vodName`` / ``title`` / ``poster`` / ``episodeName`` / ``frameUrl`` 等。
* 选中集后播放页的 ``frameUrl`` 指向站内 ``?embed=1`` 嵌入页，嵌入页再给出第三方
  iframe 播放源地址。第三方源公开元数据接口 ``/api/videos/<code>/`` 匿名可读，
  但 ``playback`` 字段是 AES-256-GCM 加密且伴随 PoW / 指纹验证。

合规边界（详见 docs/plugins/04-合规与免责说明.md）
------------------------------------------------
本插件不解密第三方加密播放负载、不伪造工作量证明、不绕过验证码或会员机制。
能拿到站点公开返回的媒体直链时直接返回；拿不到时如实给出说明，
把原始播放页地址交回主程序通用下载链路兜底。线路 / 季 / 集解析不受此限制，
因为这些数据本身就在站点公开 HTML 中。
"""
from __future__ import annotations

import json
import re
import threading
import urllib.parse
import urllib.request
from urllib.parse import urljoin, urlsplit

PLUGIN_ID = "kpkuang"

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
_TIMEOUT = 15
_CACHE_LOCK = threading.Lock()
_PAGE_CACHE: dict[str, str] = {}


class KpkuangPluginError(RuntimeError):
    """插件内部解析错误。"""


# ---------------------------------------------------------------------------
# HTTP / 页面解析
# ---------------------------------------------------------------------------

def _fetch(url: str) -> str:
    """带完整浏览器头请求公开页面（站点对无 UA 的请求返回 Cloudflare 403）。"""
    with _CACHE_LOCK:
        cached = _PAGE_CACHE.get(url)
    if cached:
        return cached
    headers = {
        "User-Agent": _UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": "https://www.kpkuang.de/",
        "Upgrade-Insecure-Requests": "1",
    }
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
        html = resp.read().decode("utf-8", errors="ignore")
    with _CACHE_LOCK:
        _PAGE_CACHE[url] = html
    return html


def _config(html: str) -> dict:
    m = re.search(r'<script\s+id="al-playback-config"[^>]*>(.*?)</script>', html, re.S)
    if not m:
        return {}
    try:
        data = json.loads(m.group(1).strip())
        return data if isinstance(data, dict) else {}
    except (ValueError, json.JSONDecodeError):
        return {}


def _title(config: dict, html: str) -> str:
    name = str(config.get("vodName") or "").strip()
    if name:
        return name[:120]
    m = re.search(r"<title>(.*?)</title>", html, re.S | re.I)
    if m:
        return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", m.group(1))).strip()[:120]
    return "看片狂人剧集"


def _poster(config: dict, base_url: str) -> str:
    p = str(config.get("poster") or "").strip()
    if not p:
        return ""
    if p.startswith("//"):
        return "https:" + p
    if p.startswith(("http://", "https://")):
        return p
    return urljoin(base_url, p)


def _season_episode(text: str, idx: int, fallback_season: int = 1) -> tuple[int, int, str]:
    """从选集标题解析 (季号, 集号, 展示名)；兼容 S1_EP1_中文字幕 / 第01集。"""
    raw = str(text or "").strip()
    season, episode = fallback_season, idx
    m = re.search(r"[Ss](\d+)[_\-\s]*[Ee][Pp]?(\d+)", raw)
    if m:
        season, episode = int(m.group(1)), int(m.group(2))
    else:
        sm = re.search(r"第\s*(\d+)\s*季", raw)
        em = re.search(r"第\s*(\d+)\s*集", raw)
        if sm:
            season = int(sm.group(1))
        if em:
            episode = int(em.group(1))
    if season < 1:
        season = fallback_season
    if episode < 1:
        episode = idx
    return season, episode, raw or f"第{episode:02d}集"


def _is_media(u: str) -> bool:
    low = str(u or "").strip().lower()
    return low.startswith(("http://", "https://")) and any(
        k in low for k in (".m3u8", ".mp4", ".mkv", ".m3u", ".ts?", "m3u8?")
    )


def _clean_ad_url(u: str) -> str:
    """排除明显的广告 / 跳转链接（站点选集节点里不会混入，这里做兜底）。"""
    low = str(u or "").lower()
    if any(k in low for k in ("/ad/", "advert", "adserver", "pop.php", "jump?")):
        return ""
    return str(u or "")


def _parse_lines(html: str, base_url: str) -> list[dict]:
    """解析全部线路及该线路下的选集；只取 al-episode 节点，排除广告与导航。"""
    marks = list(re.finditer(r'<div\s+class="al-episode-line"[^>]*>', html))
    lines: list[dict] = []
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(html)
        block = html[m.end():end]
        attrs = m.group(0)
        label = (re.search(r'data-label="([^"]*)"', attrs) or [None, ""])[1]
        provider = (re.search(r'data-provider="([^"]*)"', attrs) or [None, ""])[1]
        num = (re.search(r'id="al-line-(\d+)"', attrs) or [None, str(i)])[1]
        # 只匹配 class 含 al-episode 的选集 <a>，避免把导航/分享/下载按钮当剧集
        pairs = re.findall(
            r'<a[^>]*class="[^"]*al-episode[^"]*"[^>]*href="(/vodplay/[^"]+)"[^>]*>\s*<span>([^<]*)</span>',
            block,
        )
        seen: set[str] = set()
        eps: list[dict] = []
        for href, text in pairs:
            if href in seen:
                continue
            seen.add(href)
            season, episode, name = _season_episode(text, len(eps) + 1)
            full = urljoin(base_url, href)
            eps.append({
                "url": _clean_ad_url(full) or full,
                "name": name,
                "season": season,
                "episode": episode,
            })
        if not eps:
            continue
        lines.append({
            "id": f"L{num}",
            "name": str(label or f"线路 {i + 1}"),
            "provider": str(provider or ""),
            "count": len(eps),
            "episodes": eps,
        })
    return lines


def _group(eps: list[dict]) -> tuple[list[dict], list[dict]]:
    """把选集按季分组，构造前端需要的 seasons / videos 结构。"""
    buckets: dict[int, list[dict]] = {}
    for e in eps:
        buckets.setdefault(int(e["season"]), []).append(e)
    seasons, videos = [], []
    for num in sorted(buckets):
        label = f"第{num}季"
        group_videos = []
        for e in sorted(buckets[num], key=lambda x: x["episode"]):
            v = {
                "url": e["url"],
                "title": f"{label} 第{e['episode']:02d}集"[:180],
                "episode_name": f"第{e['episode']:02d}集",
                "season": label,
                "season_number": num,
                "thumbnail": "",
                "duration": 0,
            }
            group_videos.append(v)
            videos.append(v)
        seasons.append({
            "key": f"s{num}",
            "season_number": num,
            "label": label,
            "episode_count": len(group_videos),
            "videos": group_videos,
        })
    return seasons, videos


# ---------------------------------------------------------------------------
# 播放源（只处理公开返回，不解密 / 不绕过）
# ---------------------------------------------------------------------------

def _public_meta(iframe_url: str) -> dict:
    """读取第三方播放源公开的元数据（不含加密 playback 负载），失败静默。"""
    try:
        p = urlsplit(iframe_url)
        m = re.search(r"/e/([A-Za-z0-9_-]+)", p.path)
        if not m:
            return {}
        api = f"{p.scheme}://{p.netloc}/api/videos/{m.group(1)}/"
        req = urllib.request.Request(api, headers={"User-Agent": _UA, "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _resolve_source(url: str) -> tuple[str, dict, str]:
    """返回 (可用媒体直链或空, 附加元数据, 面向用户的说明)。"""
    html = _fetch(url)
    cfg = _config(html)
    # 1) 配置里直接给了公开媒体直链：最理想，直接使用（已排除广告链接）
    direct = _clean_ad_url(str(cfg.get("url") or ""))
    if _is_media(direct):
        return direct, {}, "使用站点公开返回的媒体直链。"
    # 2) 站内嵌入页：再取一层配置，可能直接给出直链或第三方 iframe
    frame = str(cfg.get("frameUrl") or "").strip()
    embed_url = urljoin(url, frame) if frame else ""
    if embed_url:
        try:
            ecfg = _config(_fetch(embed_url))
            inner = _clean_ad_url(str(ecfg.get("url") or ""))
            if _is_media(inner):
                return inner, {}, "使用嵌入页公开返回的媒体直链。"
            src = _clean_ad_url(str(ecfg.get("frameUrl") or ""))
            if src.startswith(("http://", "https://")):
                meta = _public_meta(src)
                note = (
                    "该线路播放源使用加密播放（AES-256-GCM 负载 + 工作量证明验证）。"
                    "本插件不解密、不绕过技术保护措施；已把原始播放页交回通用下载链路。"
                    "若自动下载失败，请在浏览器打开该播放页观看，或改用其它线路。"
                )
                return "", meta, note
        except Exception:  # noqa: BLE001 - 嵌入页不可读不影响主流程
            pass
    return "", {}, "未能取得站点公开媒体直链，已把原始播放页交回通用下载链路兜底。"


# ---------------------------------------------------------------------------
# 插件钩子
# ---------------------------------------------------------------------------

def match(url: str) -> bool:
    try:
        host = (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    return host == "kpkuang.de" or host.endswith(".kpkuang.de")


def detect_list_kind(url: str) -> dict | None:
    if not match(url):
        return None
    return {"kind": "kpkuang_list", "plugin": PLUGIN_ID, "url": url, "page_url": url}


def _preview_videos(url: str) -> tuple[str, list[dict]]:
    html = _fetch(url)
    cfg = _config(html)
    title = _title(cfg, html)
    lines = _parse_lines(html, url)
    if lines:
        # 普通列表模式默认用第一条线路的选集（线路选择请在剧集列表模式中进行）
        _seasons, videos = _group(lines[0]["episodes"])
    else:
        ep_name = str(cfg.get("episodeName") or "第01集")
        season, episode, name = _season_episode(ep_name, 1)
        _seasons, videos = _group([{
            "url": url, "name": name, "season": season, "episode": episode,
        }])
    return title, videos


def preview(kind: dict, cookies: dict | None = None, cookiefile: str | None = None) -> dict | None:
    url = str(kind.get("page_url") or kind.get("url") or "")
    if not url:
        return None
    title, videos = _preview_videos(url)
    return {
        "kind": "kpkuang_list",
        "title": title,
        "videos": videos,
        "context": {"plugin": PLUGIN_ID, "kind": "kpkuang_list", "page_url": url},
        "has_more": False,
    }


def more(context: dict, cookies: dict | None = None, cookiefile: str | None = None) -> dict | None:
    return {"kind": "kpkuang_list", "title": "", "videos": [],
            "context": context, "has_more": False}


def resolve_vod(url: str, mode: str = "series", line_id: str | None = None) -> dict | None:
    """有线路先展示线路；选定线路（或无线路）后直接给出季 / 集选集列表。"""
    if not match(url):
        return None
    html = _fetch(url)
    cfg = _config(html)
    title = _title(cfg, html)
    poster = _poster(cfg, url)
    lines = _parse_lines(html, url)

    if lines and not line_id:
        return {
            "stage": "lines",
            "scheme": "plugin:kpkuang",
            "title": title,
            "media_type": "",
            "lines": [{k: v for k, v in l.items() if k != "episodes"} | {"poster": poster}
                      for l in lines],
            "poster": poster,
        }

    if lines:
        chosen = next((l for l in lines if l["id"] == line_id), lines[0])
        eps = chosen["episodes"]
    else:
        ep_name = str(cfg.get("episodeName") or "第01集")
        season, episode, name = _season_episode(ep_name, 1)
        eps = [{"url": url, "name": name, "season": season, "episode": episode}]
    seasons, videos = _group(eps)
    info = None
    if mode == "single":
        direct, meta, note = _resolve_source(url)
        info = {
            "title": str(cfg.get("title") or title)[:200],
            "uploader": "看片狂人",
            "duration": int(meta.get("duration_seconds") or 0),
            "thumbnail": poster or str(meta.get("poster_url") or ""),
            "webpage_url": url,
            "direct_url": direct[:2000],
            "ext": "m3u8" if ".m3u8" in direct else "",
            "resolution": "",
            "note": note,
        }
    return {
        "stage": "content",
        "scheme": "plugin:kpkuang",
        "title": title,
        "line_id": line_id or "",
        "poster": poster,
        "seasons": seasons,
        "videos": videos,
        "info": info,
    }


def resolve_media(url: str, cookies: dict | None = None) -> dict | None:
    """单条选集 → 可下载直链；无公开直链时返回带说明的 info，交回通用链路兜底。"""
    if not match(url) or _is_media(url):
        return None
    try:
        direct, meta, note = _resolve_source(url)
    except Exception as exc:  # noqa: BLE001 - 插件异常不应阻断下载
        return None
    html = _fetch(url)
    cfg = _config(html)
    title = str(cfg.get("title") or _title(cfg, html))
    return {
        "title": title[:200],
        "uploader": "看片狂人",
        "duration": int(meta.get("duration_seconds") or 0),
        "thumbnail": _poster(cfg, url) or str(meta.get("poster_url") or ""),
        "webpage_url": url,
        # 无真实直链时保留原播放页地址，让主程序 yt-dlp 通用提取器兜底
        "direct_url": direct or url,
        "ext": "m3u8" if ".m3u8" in direct else "",
        "resolution": "",
        "note": note,
    }
