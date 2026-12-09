# -*- coding: utf-8 -*-
"""通用 VOD 剧集站解析：线路（线路）/ 季（季）/ 选集（选集）。

逆向结论（以 https://101movies.pages.dev/player/tv/45790 为样本）
------------------------------------------------------------------
这类影视站是单页应用，地址栏里只有 ``/player/(movie|tv)/<TMDB id>``，
**线路、季、选集都不体现在 URL 中**——切换线路是纯前端行为，不产生新 URL，
因此按页面 HTML 或 URL 参数去解析列表必然失败（这正是旧列表解析器解析不出的原因）。

页面 HTML 里的 ``__EARLY_FETCH__`` 预取脚本暴露了真正的数据接口::

    GET /api/vod/resolve?type=tv&id=45790&v=15

响应（同源 JSON，实测 Accept: application/json 即可，无需登录态）::

    {
      "tmdbId": "45790", "mediaType": "tv", "searchQuery": "JOJO的奇妙冒险",
      "tmdbSeasons": [{"seasonNumber":1,"name":"幻影之血和战斗潮流篇",
                       "airDate":"2012-10-06","episodeCount":26}, ...],
      "sources": [{
          "sourceId":"server1", "sourceName":"Server 1",
          "quality":"1080P", "latencyMs":204, "vodName":"...", "vodPic":"...",
          "playGroups": [],
          "episodes": [{"name":"第01集","url":"https://.../index.m3u8"}, ...],
          "seasons":  [{"seasonNumber":1,"name":"Season 1",
                        "episodes":[{...}]}, ...]
      }, ...]
    }

``sources`` 即「线路」，``seasons`` 即「第几季」，每季的 ``episodes`` 即右下角的
「选集」；集地址多为 m3u8 直链，可直接交给 yt-dlp。

**重要（v1.59.x 站点改版）**：基础接口现在只返回第 1 季的选集。站点前端在用户
点击第 2~6 季时另外调用 ``resolveVodSeason``::

    GET /api/vod/resolve?type=tv&id=45790&season=2&v=15

即季数据是**按需加载**的，不请求 ``season`` 参数就永远拿不到后续季。本模块
``fetch()`` 会先取基础数据，再按 ``tmdbSeasons`` 列出的季号并发补齐各季，
然后按站点前端的合并规则（``sourceId`` 精确匹配；无音轨线路再按去掉
``_guo`` / ``_yue`` 后缀的 ID 匹配）把季分组并入对应线路。若某季该线路没有
同语言版本（例如 server6_guo 第 5/6 季站点只有 server6），则回退到同一编号的
无音轨线路并在季标签中注明，保证选中的线路仍能一次拿到全部季。

通用化
------
同类建站程序（101Movies 及其克隆/镜像）路径规则一致，故按
``/player/(movie|tv)/<数字 id>`` 识别**任意 host**，再请求该 host 同源的
``/api/vod/resolve``；``v`` 参数依次尝试 15 / 7 / 不带，最大化兼容不同部署版本。
基础接口没有 ``tmdbSeasons`` 时，会按顺序探测第 2 季起的季号（最多 15 季，
连续两季无数据即停止）。探测失败（网络异常、非 JSON、无 sources）一律返回
fallback，由调用方无缝回退到原有 yt-dlp / 平台专用解析链路，不影响既有功能。

对外入口
--------
``resolve(url, mode, line_id)`` 两阶段：
1. ``line_id`` 为空 → 返回 ``stage="lines"`` + 线路清单（优先展示线路让用户选）；
   非此类站点或探测失败 → ``stage="fallback"``。
2. ``line_id`` 有值 → 返回 ``stage="content"`` + 季分组 / 扁平列表 / 单视频信息。
"""
from __future__ import annotations

import copy
import json
import re
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import quote, urlencode, urlsplit, urlunsplit

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_PLAYER_PATH = re.compile(r"^/player/(movie|tv)/(\d+)/?$", re.I)
_TIMEOUT = 15
_API_VERSIONS = ("15", "7", "")   # 依次降级尝试
_MAX_SEASONS = 15                 # 与站点前端的剧集季数上限一致
_SEASON_ID_SUFFIX = re.compile(r"_(guo|yue)$", re.I)
_FETCH_CACHE: dict[str, tuple[float, dict]] = {}   # url -> (时间戳, 解析结果)
_FETCH_CACHE_TTL = 120.0
_FETCH_CACHE_MAX = 8


class VodSeriesError(RuntimeError):
    """剧集站解析业务错误（message 面向用户）。"""


# ---------------------------------------------------------------------------
# URL 识别 / HTTP
# ---------------------------------------------------------------------------

def _encode_url(u: str) -> str:
    """把 URL 的 path / query 中非 ASCII 字符百分号编码（中文剧集名路径很常见）。"""
    try:
        p = urlsplit(u)
        if p.scheme not in ("http", "https") or not p.netloc:
            return u
        path = quote(p.path, safe="/%:@&=+$,;~-._!*'()")
        query = quote(p.query, safe="=&%:@/,;~-._!*'()?")
        return urlunsplit((p.scheme, p.netloc, path, query, p.fragment))
    except Exception:  # noqa: BLE001
        return u


def is_vod_candidate(url: str) -> dict | None:
    """识别「线路 + 剧集」型播放页；返回 {media_type, tmdb_id, base, host} 或 None。"""
    try:
        p = urlsplit(url)
    except ValueError:
        return None
    if p.scheme not in ("http", "https") or not p.hostname:
        return None
    m = _PLAYER_PATH.match((p.path or "").rstrip("/") or "/")
    if not m:
        return None
    return {
        "media_type": m.group(1).lower(),
        "tmdb_id": m.group(2),
        "base": f"{p.scheme}://{p.netloc}",
        "host": (p.hostname or "").lower().rstrip("."),
        "page_url": url,
    }


def _http_json(url: str, referer: str) -> dict | None:
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Referer": referer,
    })
    with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
        raw = resp.read()
    if not raw:
        return None
    data = json.loads(raw.decode("utf-8", errors="replace"))
    return data if isinstance(data, dict) else None


def _version_order(preferred: str | None) -> tuple[str, ...]:
    """把本次已验证可用的 v 放首位；None 表示按原始 15 / 7 / 无 顺序尝试。"""
    if preferred is None:
        return tuple(_API_VERSIONS)
    versions = list(_API_VERSIONS)
    if preferred in versions:
        versions.remove(preferred)
    versions.insert(0, preferred)
    return tuple(versions)


def _api_url(meta: dict, version: str, season: int | None = None) -> str:
    q = {"type": meta["media_type"], "id": meta["tmdb_id"]}
    if season and season > 0:
        q["season"] = str(season)
    if version:
        q["v"] = version
    return meta["base"] + "/api/vod/resolve?" + urlencode(q)


def _fetch_payload(meta: dict, preferred: str | None, season: int | None = None) -> tuple[dict | None, str, str]:
    """请求基础/单季 JSON；返回 (数据, 成功的 v, 最后错误)。无有效 sources 视为失败。"""
    referer = meta.get("page_url") or meta["base"]
    last = ""
    for v in _version_order(preferred):
        try:
            data = _http_json(_api_url(meta, v, season), referer)
        except Exception as e:  # noqa: BLE001 - 依次降级
            last = str(e)[:120]
            continue
        if data and isinstance(data.get("sources"), list) and data["sources"]:
            return data, v, ""
    return None, "", last


def _season_numbers(base: dict) -> list[int]:
    """基础数据里声明的季号（第 1 季已随基础接口返回，只需补 2 起）。"""
    nums: set[int] = set()
    for item in base.get("tmdbSeasons") or []:
        if not isinstance(item, dict):
            continue
        try:
            n = int(item.get("seasonNumber") or 0)
        except (TypeError, ValueError):
            continue
        if 1 < n <= _MAX_SEASONS:
            nums.add(n)
    for source in base.get("sources") or []:
        if not isinstance(source, dict):
            continue
        for group in source.get("seasons") or []:
            if not isinstance(group, dict):
                continue
            try:
                n = int(group.get("seasonNumber") or 0)
            except (TypeError, ValueError):
                continue
            if 1 < n <= _MAX_SEASONS:
                nums.add(n)
    return sorted(nums)


def _probe_seasons(meta: dict, version: str) -> list[int]:
    """基础数据没给 tmdbSeasons 时顺序探测（连续两季无数据即停止）。"""
    found: list[int] = []
    misses = 0
    for n in range(2, _MAX_SEASONS + 1):
        payload, _, _ = _fetch_payload(meta, version, n)
        if payload:
            found.append(n)
            misses = 0
        else:
            misses += 1
            if misses >= 2:
                break
    return found


def _fetch_seasons(meta: dict, version: str, nums: list[int]) -> dict[int, dict]:
    """并发拉取各季（站点前端也是逐季请求，串行会明显拖慢解析）。"""
    out: dict[int, dict] = {}

    def one(n: int) -> tuple[int, dict | None]:
        try:
            payload, _, _ = _fetch_payload(meta, version, n)
            return n, payload
        except Exception:  # noqa: BLE001 - 单季失败不影响其他季
            return n, None

    with ThreadPoolExecutor(max_workers=min(5, max(1, len(nums)))) as pool:
        futures = {pool.submit(one, n): n for n in nums}
        for future in as_completed(futures):
            n, payload = future.result()
            if payload:
                out[n] = payload
    return out


def _norm_source_id(source_id: str) -> str:
    """站点 JS：切季合并线路时去掉 _guo / _yue 后缀再比。"""
    return _SEASON_ID_SUFFIX.sub("", str(source_id or ""))


def _group_num(group: dict) -> int:
    try:
        return int(group.get("seasonNumber") or 0)
    except (TypeError, ValueError):
        return 0


def _find_merge_target(sources: list[dict], incoming: dict) -> dict | None:
    """按站点前端规则找要并入的线路：先精确 ID，再「双方都无音轨」的归一化 ID。"""
    sid = str(incoming.get("sourceId") or "")
    in_audio = str(incoming.get("audioLang") or "").strip()
    for source in sources:
        if str(source.get("sourceId") or "") == sid:
            return source
    if in_audio:
        return None
    for source in sources:
        if str(source.get("audioLang") or "").strip():
            continue
        if _norm_source_id(source.get("sourceId")) == _norm_source_id(sid):
            return source
    return None


def _find_audio_fallback_target(sources: list[dict], incoming: dict) -> dict | None:
    """带语言标记的线路（如 server6_guo）缺该季时，回退到同编号无音轨线路。"""
    if str(incoming.get("audioLang") or "").strip():
        return None
    base_id = _norm_source_id(incoming.get("sourceId"))
    if not base_id:
        return None
    for source in sources:
        if not str(source.get("audioLang") or "").strip():
            continue
        if _norm_source_id(source.get("sourceId")) == base_id:
            return source
    return None


def _incoming_groups(incoming: dict, season_num: int) -> list[dict]:
    """单季响应 → 该季的季分组；无 seasons 时按站点逻辑用扁平 episodes 造一组。"""
    groups = []
    for group in incoming.get("seasons") or []:
        if not isinstance(group, dict):
            continue
        try:
            n = int(group.get("seasonNumber") or season_num)
        except (TypeError, ValueError):
            n = season_num
        if n == season_num:
            groups.append(copy.deepcopy(group))
    if groups:
        return groups
    return [{
        "seasonNumber": season_num,
        "name": f"Season {season_num}",
        "vodId": incoming.get("vodId"),
        "vodName": incoming.get("vodName"),
        "episodes": copy.deepcopy(incoming.get("episodes") or []),
    }]


def _append_groups(target: dict, groups: list[dict], audio_fallback: bool) -> None:
    """把季分组并入线路（去重、按季号排序；站点切季是累加而非覆盖）。"""
    existing = target.get("seasons")
    if not isinstance(existing, list):
        existing = []
        target["seasons"] = existing
    if not existing:
        # 基础线路只有扁平 episodes 时，先补出第 1 季再累加，避免第 1 季丢失
        eps = target.get("episodes")
        if not eps:
            flat = []
            for group in target.get("playGroups") or []:
                if isinstance(group, dict):
                    flat.extend(group.get("episodes") or group.get("urls") or [])
            eps = flat
        if eps:
            existing.append({
                "seasonNumber": 1,
                "name": "Season 1",
                "vodId": target.get("vodId"),
                "vodName": target.get("vodName"),
                "episodes": copy.deepcopy(eps),
            })
    have = set()
    for group in existing:
        if isinstance(group, dict):
            have.add(_group_num(group))
    for group in groups:
        n = _group_num(group)
        if n in have:
            continue
        group = dict(group)
        if audio_fallback:
            group["_audio_fallback"] = True
        existing.append(group)
        have.add(n)
    existing.sort(key=lambda g: _group_num(g) if isinstance(g, dict) else 0)


def _merge_season_payload(data: dict, payload: dict, season_num: int) -> None:
    """把单季接口返回的线路数据合并进基础 JSON。"""
    sources = data.setdefault("sources", [])
    if not isinstance(sources, list):
        return
    for incoming in payload.get("sources") or []:
        if not isinstance(incoming, dict):
            continue
        if not str(incoming.get("sourceId") or ""):
            continue
        groups = _incoming_groups(incoming, season_num)
        if not groups:
            continue
        target = _find_merge_target(sources, incoming)
        if target is not None:
            _append_groups(target, groups, audio_fallback=False)
            continue
        fallback = _find_audio_fallback_target(sources, incoming)
        if fallback is not None:
            _append_groups(fallback, groups, audio_fallback=True)
            continue
        # 站点前端遇到新线路也是直接 push（保留它自己的季分组）
        cloned = {k: copy.deepcopy(v) for k, v in incoming.items() if k != "seasons"}
        cloned["seasons"] = groups
        sources.append(cloned)

    # 语言变体补齐：站点切季时只并入精确匹配的线路（server6），带语言标记的
    # server6_guo 会停在第 4 季。这里从同编号的无音轨线路补上缺失季并标注，
    # 让「Server 6 国语」这条线路也能一次列出全部 6 季。
    for target in list(sources):
        if not isinstance(target, dict) or not str(target.get("audioLang") or "").strip():
            continue
        base_id = _norm_source_id(target.get("sourceId"))
        if not base_id:
            continue
        target_groups = [g for g in (target.get("seasons") or []) if isinstance(g, dict)]
        if any(_group_num(g) == season_num for g in target_groups):
            continue
        for donor in sources:
            if donor is target or not isinstance(donor, dict):
                continue
            if str(donor.get("audioLang") or "").strip():
                continue
            if _norm_source_id(donor.get("sourceId")) != base_id:
                continue
            donor_groups = [
                g for g in (donor.get("seasons") or [])
                if isinstance(g, dict) and _group_num(g) == season_num
            ]
            if donor_groups:
                _append_groups(target, donor_groups, audio_fallback=True)
                break


def _cache_get(url: str) -> dict | None:
    hit = _FETCH_CACHE.get(url)
    if not hit:
        return None
    ts, data = hit
    if time.time() - ts > _FETCH_CACHE_TTL:
        _FETCH_CACHE.pop(url, None)
        return None
    return copy.deepcopy(data)


def _cache_put(url: str, data: dict) -> None:
    if len(_FETCH_CACHE) >= _FETCH_CACHE_MAX:
        oldest = min(_FETCH_CACHE, key=lambda key: _FETCH_CACHE[key][0])
        _FETCH_CACHE.pop(oldest, None)
    _FETCH_CACHE[url] = (time.time(), copy.deepcopy(data))


def fetch(url: str) -> dict:
    """拉取 VOD 解析 JSON（只读，不下载视频）；失败抛 VodSeriesError。

    基础接口只含第 1 季时，按 ``tmdbSeasons`` / 顺序探测补齐第 2 季起的数据，
    并按站点前端的线路合并规则累加到对应线路，保证选一条线路能看到所有季。
    """
    meta = is_vod_candidate(url)
    if not meta:
        raise VodSeriesError("该链接不是可识别的剧集站播放页")
    cached = _cache_get(url)
    if cached:
        return cached
    base, version, last = _fetch_payload(meta, None)
    if base is None:
        raise VodSeriesError("未能从剧集站接口解析出线路数据" + (f"（{last}）" if last else ""))
    data = dict(base)
    data["_meta"] = meta
    if meta["media_type"] == "tv":
        nums = _season_numbers(base)
        if not nums:
            nums = _probe_seasons(meta, version)
        if nums:
            payloads = _fetch_seasons(meta, version, nums)
            for n in nums:
                payload = payloads.get(n)
                if payload:
                    _merge_season_payload(data, payload, n)
    _cache_put(url, data)
    return data


# ---------------------------------------------------------------------------
# 线路
# ---------------------------------------------------------------------------

def _source_eps(s: dict) -> list:
    """线路下所有可下载集（优先季分组，回退扁平 / playGroups）。"""
    out = []
    for season in (s.get("seasons") or []):
        if isinstance(season, dict):
            out.extend([e for e in (season.get("episodes") or []) if isinstance(e, dict)])
    if not out:
        for group in (s.get("playGroups") or []):
            if isinstance(group, dict):
                eps = group.get("episodes") or group.get("urls") or []
                out.extend([e for e in eps if isinstance(e, dict)])
    if not out:
        out = [e for e in (s.get("episodes") or []) if isinstance(e, dict)]
    return out


def lines(data: dict) -> list[dict]:
    """线路清单（保留站点原始顺序，附带画质 / 延迟 / 季数 / 集数）。"""
    out = []
    for s in data.get("sources") or []:
        if not isinstance(s, dict):
            continue
        seasons = [x for x in (s.get("seasons") or []) if isinstance(x, dict)]
        eps = _source_eps(s)
        out.append({
            "id": str(s.get("sourceId") or ""),
            "name": str(s.get("sourceName") or s.get("sourceId") or "未知线路"),
            "quality": str(s.get("quality") or ""),
            "latency_ms": int(s.get("latencyMs") or 0) if str(s.get("latencyMs") or "").isdigit() else 0,
            "vod_name": str(s.get("vodName") or ""),
            "poster": _encode_url(str(s.get("vodPic") or "")),
            "season_count": len(seasons),
            "episode_count": len(eps),
            "audio_lang": str(s.get("audioLang") or ""),
        })
    return [x for x in out if x["id"]]


def _pick_source(data: dict, line_id: str | None) -> dict:
    srcs = [s for s in (data.get("sources") or []) if isinstance(s, dict)]
    if not srcs:
        raise VodSeriesError("该页面没有可用的线路数据")
    if line_id:
        for s in srcs:
            if str(s.get("sourceId") or "") == str(line_id):
                return s
        raise VodSeriesError("所选线路已失效，请重新选择线路")
    return srcs[0]


# ---------------------------------------------------------------------------
# 季 / 选集
# ---------------------------------------------------------------------------

def _season_label(num: int, tms: list[dict]) -> str:
    """季标签：优先用 TMDB 的中文篇名（如「幻影之血和战斗潮流篇」）。"""
    label = f"第{num}季"
    for t in tms:
        if not isinstance(t, dict):
            continue
        try:
            n = int(t.get("seasonNumber") or 0)
        except (TypeError, ValueError):
            continue
        if n == num:
            cn = str(t.get("name") or "").strip()
            if cn and cn.lower() not in (f"season {num}", f"第{num}季"):
                label += " · " + cn
            break
    return label


def _norm_episode(e: dict, season_label: str, short_label: str, seq: int) -> dict | None:
    u = str(e.get("url") or "").strip()
    if not u.startswith(("http://", "https://")):
        return None
    name = str(e.get("name") or f"第{seq:02d}集").strip()
    # 文件名标题只带「第N季」短前缀：跨季「第01集」不混淆，又不把篇名塞进长文件名；
    # season 字段保留完整标签（含 TMDB 篇名）供界面展示。
    title = f"{short_label} {name}" if short_label else name
    return {
        "url": _encode_url(u),
        "title": title[:180],
        "episode_name": name,
        "season": season_label,
        "thumbnail": _encode_url(str(e.get("pic") or e.get("thumbnail") or "")),
        "duration": 0,
    }


def _split_by_tmdb(episodes: list[dict], tms: list[dict]) -> list[tuple[int, str, list]] | None:
    """单季集数异常多时，按 TMDB 各季集数把扁平选集切分成多季。

    站点 JS 里也有同类逻辑（一季 >=100 集时按 TMDB 季切分），这里做等价推断，
    以便「没有显式季分组、但数据里能推出来」的站点也能正确分季。
    """
    if len(episodes) < 60:
        return None
    counts = []
    for t in tms:
        if not isinstance(t, dict):
            continue
        try:
            n = int(t.get("seasonNumber") or 0)
            c = int(t.get("episodeCount") or 0)
        except (TypeError, ValueError):
            continue
        if n > 0 and c > 0:
            counts.append((n, c))
    if not (2 <= len(counts) <= 15):
        return None
    counts.sort(key=lambda x: x[0])
    if sum(c for _, c in counts) < len(episodes) * 0.6:
        return None
    out, cursor = [], 0
    for n, c in counts:
        if cursor >= len(episodes):
            break
        chunk = episodes[cursor:cursor + c]
        out.append((n, _season_label(n, tms), chunk))
        cursor += c
    if cursor < len(episodes):
        out.append((len(out) + 1, _season_label(len(out) + 1, tms), episodes[cursor:]))
    return out or None


def seasons(data: dict, line_id: str | None = None) -> list[dict]:
    """按线路解析季分组；返回 [{key, season_number, label, videos:[...]}]。"""
    s = _pick_source(data, line_id)
    tms = [t for t in (data.get("tmdbSeasons") or []) if isinstance(t, dict)]
    raw = [x for x in (s.get("seasons") or []) if isinstance(x, dict)]
    groups: list[tuple[int, str, list]] = []

    if raw:
        for idx, season in enumerate(raw, 1):
            try:
                num = int(season.get("seasonNumber") or idx)
            except (TypeError, ValueError):
                num = idx
            eps = [e for e in (season.get("episodes") or []) if isinstance(e, dict)]
            label = _season_label(num, tms)
            if season.get("_audio_fallback"):
                label += "（该季无国语线路，已回退同编号线路）"
            groups.append((num, label, eps))
    else:
        eps = _source_eps(s)
        split = _split_by_tmdb(eps, tms)
        if split:
            groups = split
        else:
            # 无季信息：playGroups 每个组当作一个「季」，否则单 tab「全部剧集」
            pg = [g for g in (s.get("playGroups") or []) if isinstance(g, dict)]
            if pg and any(g.get("episodes") or g.get("urls") for g in pg):
                for idx, g in enumerate(pg, 1):
                    label = str(g.get("name") or f"分组 {idx}")
                    groups.append((idx, label, [e for e in (g.get("episodes") or g.get("urls") or []) if isinstance(e, dict)]))
            else:
                groups.append((1, "全部剧集", eps))

    # 单一「季」但集数异常多：再尝试按 TMDB 切分
    if len(groups) == 1 and len(groups[0][2]) >= 60:
        split = _split_by_tmdb(groups[0][2], tms)
        if split and len(split) > 1:
            groups = split

    out = []
    used_keys = set()
    for num, label, eps in groups:
        vids = []
        short_label = f"第{num}季" if label.startswith("第") else label
        for i, e in enumerate(eps, 1):
            v = _norm_episode(e, label, short_label, i)
            if v:
                vids.append(v)
        if not vids:
            continue
        key = f"s{num}"
        while key in used_keys:
            key += "_"
        used_keys.add(key)
        out.append({
            "key": key,
            "season_number": num,
            "label": label,
            "episode_count": len(vids),
            "videos": vids,
        })
    return out


def flat_videos(data: dict, line_id: str | None = None) -> list[dict]:
    """普通列表模式：把该线路所有季的选集摊平（去重）。"""
    out, seen = [], set()
    for g in seasons(data, line_id):
        for v in g["videos"]:
            if v["url"] not in seen:
                seen.add(v["url"])
                out.append(v)
    return out


def single_info(data: dict, line_id: str | None, page_url: str) -> dict:
    """单视频模式：选线路后直接给出该线路第一条选集的媒体直链与信息。"""
    s = _pick_source(data, line_id)
    vids = flat_videos(data, line_id)
    first = vids[0] if vids else None
    meta = data.get("_meta") or {}
    title = str(data.get("searchQuery") or s.get("vodName") or "未命名视频")
    if first:
        title = f"{title} {first['episode_name']}"
    return {
        "title": title[:200],
        "uploader": str(s.get("sourceName") or ""),
        "duration": 0,
        "thumbnail": _encode_url(str(s.get("vodPic") or "")),
        "webpage_url": page_url,
        "direct_url": first["url"] if first else "",
        "ext": "m3u8" if first and ".m3u8" in first["url"] else "",
        "resolution": str(s.get("quality") or ""),
    }


def resolve(url: str, mode: str = "series", line_id: str | None = None) -> dict:
    """两阶段统一入口（见模块文档）。失败返回 stage=fallback，由调用方回退。

    v1.36.0：插件优先。插件返回 stage=content / lines 时直接采用（可自带线路、季、
    选集与真实直链）；插件返回 fallback 或空插件目录时，内置剧集站解析原样执行。
    """
    from .. import plugins as plugin_hub

    plugin_result = plugin_hub.dispatch("resolve_vod", url, mode, line_id)
    if plugin_result and plugin_result.get("stage") != "fallback":
        return plugin_result
    if not is_vod_candidate(url):
        return {"stage": "fallback", "scheme": "", "reason": "非剧集站播放页"}
    try:
        data = fetch(url)
    except VodSeriesError:
        return {"stage": "fallback", "scheme": "", "reason": "剧集站接口不可用"}
    meta = data.get("_meta") or {}
    title = str(data.get("searchQuery") or meta.get("tmdb_id") or "剧集")
    ls = lines(data)
    if not ls:
        return {"stage": "fallback", "scheme": "", "reason": "未解析出线路"}
    if not line_id:
        return {
            "stage": "lines",
            "scheme": "vod_series",
            "title": title,
            "media_type": meta.get("media_type") or "",
            "lines": ls,
            "poster": ls[0].get("poster") or "",
        }
    groups = seasons(data, line_id)
    vids = flat_videos(data, line_id)
    return {
        "stage": "content",
        "scheme": "vod_series",
        "title": title,
        "line_id": line_id,
        "poster": _encode_url(str(_pick_source(data, line_id).get("vodPic") or "")),
        "seasons": groups,
        "videos": vids,
        "info": single_info(data, line_id, url),
    }
