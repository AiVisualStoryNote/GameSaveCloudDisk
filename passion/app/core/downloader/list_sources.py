# -*- coding: utf-8 -*-
"""视频列表统一解析（列表下载）：预览（首页）+ 翻页（加载更多）。

v1.70.0 起本模块只保留与平台无关的两层结构：
1. **插件接管**：具体平台（特定解析插件声明的站点）的列表识别 / 预览 / 翻页
   全部由插件的 ``detect_list_kind`` / ``preview`` / ``more`` 钩子实现；
2. **通用兜底**：未命中任何插件时，用 yt-dlp 扁平提取解析页面内的视频合集（flat）。

空插件目录时具体平台列表不再可解析（但 yt-dlp 单视频下载不受影响），
这与「解析方案插件化」的设计一致。

返回结构：preview() -> {'kind', 'title', 'videos', 'has_more', 'context'}；
more() 消费 context 返回下一批。videos 元素：{url, title, thumbnail, duration}。
"""
from __future__ import annotations

from urllib.parse import urlsplit

FLAT_PAGE_SIZE = 50


class ListSourceError(RuntimeError):
    """列表解析业务错误（message 面向用户）。"""


# ---------------------------------------------------------------------------
# yt-dlp 通用（flat 兜底列表）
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
                   source_label: str = "该链接") -> tuple[list[dict], bool]:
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
            host = (urlsplit(url).hostname or "").lower()
            if "youtube" in host:
                entry_url = f"https://www.youtube.com/watch?v={video_id}"
        if not str(entry_url).startswith(("http://", "https://")):
            continue
        thumb = entry.get("thumbnail") or ""
        if not thumb:
            for cand in (entry.get("thumbnails") or []):
                if isinstance(cand, dict) and cand.get("url"):
                    thumb = str(cand["url"])
                    break
        videos.append({
            "url": entry_url,
            "title": str(entry.get("title") or video_id or "未命名视频")[:120],
            "thumbnail": thumb,
            "duration": int(entry.get("duration") or 0),
        })
    return videos, len(videos) >= (end - start + 1)


def _flat_preview(kind: dict, cookiefile: str | None = None) -> dict:
    """通用列表兜底：yt-dlp 扁平提取页面内的视频合集。"""
    videos, has_more = _yt_fetch_page(kind["url"], 1, FLAT_PAGE_SIZE, cookiefile)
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
    videos, has_more = _yt_fetch_page(context["url"], start, end, cookiefile)
    return {
        "videos": videos,
        "has_more": has_more,
        "context": {**context, "start": end + 1},
    }


# ---------------------------------------------------------------------------
# URL 识别
# ---------------------------------------------------------------------------

def detect_list_kind(url: str) -> dict | None:
    """识别列表地址：先让插件接管，未命中时回退通用 flat 兜底。

    v1.36.0：插件返回的 kind 必须带 ``plugin`` 字段；空插件目录时 dispatch
    返回 None，此时返回 None 由 downloader.parse_list 走 flat 兜底。
    """
    from .. import plugins as plugin_hub

    return plugin_hub.dispatch("detect_list_kind", url)


# ---------------------------------------------------------------------------
# 统一入口
# ---------------------------------------------------------------------------

def preview(kind: dict, cookies: dict | None = None, cookiefile: str | None = None) -> dict:
    """列表首页预览。kind 带 ``plugin`` 字段时精确路由到插件的 preview 钩子。"""
    if str((kind or {}).get("plugin") or "").strip():
        from .. import plugins as plugin_hub

        result = plugin_hub.dispatch_by_kind("preview", kind, cookies=cookies, cookiefile=cookiefile)
        if result is None:
            raise ListSourceError("插件未能解析该列表地址，请确认插件已正确安装且站点可访问")
        return result
    kind_name = kind.get("kind")
    if kind_name == "flat":
        return _flat_preview(kind, cookiefile)
    raise ListSourceError(f"不支持的列表类型：{kind_name}")


def more(context_kind: str, context: dict, cookies: dict | None = None,
         cookiefile: str | None = None) -> dict:
    """下一页。context 带 ``plugin`` 字段时路由到插件的 more 钩子。"""
    if str((context or {}).get("plugin") or "").strip():
        from .. import plugins as plugin_hub

        result = plugin_hub.dispatch_by_kind("more", context, cookies=cookies, cookiefile=cookiefile)
        if result is None:
            raise ListSourceError("插件加载更多失败，请重新解析该列表")
        return result
    if context_kind == "flat":
        return _flat_more(context, cookiefile)
    raise ListSourceError(f"不支持的列表类型：{context_kind}")
