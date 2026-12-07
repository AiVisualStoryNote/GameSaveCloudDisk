# -*- coding: utf-8 -*-
"""视频平台工具：URL 平台识别、平台 Cookie 字段定义、整段解析、登录态校验、Netscape cookiefile 生成。

移植自参考工程 download_spider_tool 的 platform_cookies.py 与 server.py 的平台识别部分：
- 每个平台定义建议录入的字段与必填项（用于表单展示与保存校验提示）；
- parse_cookie_text 保留整段 Cookie 中的所有键值对（下载引擎需要完整 Cookie，
  例如 B 站的 buvid3、抖音的 ttwid 等），而不仅仅提取已知字段；
- validate_cookies 对支持的平台调用官方接口验证登录态，
  不支持自动验证的平台返回 ok=None（前端展示中性提示）。
"""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

# 支持凭证的平台（通用平台无凭证，识别不出以下平台时归为通用）
# v1.36.0：改为 list —— 插件安装时会原地 append 新平台，已 import 本对象的模块共享同一引用。
PLATFORMS = ["bilibili", "douyin", "xiaohongshu", "youtube"]

PLATFORM_LABELS = {
    "bilibili": "哔哩哔哩",
    "douyin": "抖音",
    "xiaohongshu": "小红书",
    "youtube": "YouTube",
}

# 平台域名 → 平台 ID（host 精确或子域后缀匹配，含短链域名）
PLATFORM_HOSTS = {
    "bilibili.com": "bilibili",
    "b23.tv": "bilibili",
    "douyin.com": "douyin",
    "iesdouyin.com": "douyin",
    "xiaohongshu.com": "xiaohongshu",
    "xhslink.com": "xiaohongshu",
    "youtube.com": "youtube",
    "youtu.be": "youtube",
}

# 各平台建议录入的 Cookie 字段（required=True 表示强烈建议填写）
FIELD_DEFINITIONS: dict[str, list[dict]] = {
    "bilibili": [
        {"key": "SESSDATA", "required": True, "desc": "登录会话凭证（最重要）"},
        {"key": "bili_jct", "required": True, "desc": "CSRF Token，登录态校验"},
        {"key": "DedeUserID", "required": True, "desc": "用户 UID"},
        {"key": "DedeUserID__ckMd5", "required": False, "desc": "UID 校验值（建议填写）"},
        {"key": "buvid3", "required": False, "desc": "设备指纹，可降低风控概率"},
        {"key": "buvid4", "required": False, "desc": "设备指纹（可选）"},
        {"key": "sid", "required": False, "desc": "会话标识（可选）"},
    ],
    "douyin": [
        {"key": "sessionid", "required": True, "desc": "登录会话核心凭证（最重要）"},
        {"key": "sessionid_ss", "required": False, "desc": "会话凭证（SSL），建议填写"},
        {"key": "sid_guard", "required": False, "desc": "会话守护信息，建议填写"},
        {"key": "ttwid", "required": False, "desc": "设备/访问标识，可降低风控概率"},
        {"key": "msToken", "required": False, "desc": "风控令牌（可选）"},
        {"key": "odin_tt", "required": False, "desc": "设备指纹（可选）"},
        {"key": "sid_tt", "required": False, "desc": "会话标识（可选）"},
        {"key": "uid_tt", "required": False, "desc": "用户 UID 标识（可选）"},
    ],
    "xiaohongshu": [
        {"key": "web_session", "required": True, "desc": "登录会话凭证（最重要）"},
        {"key": "a1", "required": False, "desc": "设备/风控标识，建议填写"},
        {"key": "webId", "required": False, "desc": "Web 设备标识（可选）"},
        {"key": "websectiga", "required": False, "desc": "安全标识（可选）"},
    ],
    "youtube": [],
}

REQUIRED_KEYS = {
    platform: {f["key"] for f in fields if f["required"]}
    for platform, fields in FIELD_DEFINITIONS.items()
}

# 下载时 Cookie 应归属的域（Netscape cookiefile 的 domain 列）
COOKIE_DOMAINS = {
    "bilibili": ".bilibili.com",
    "douyin": ".douyin.com",
    "xiaohongshu": ".xiaohongshu.com",
    "youtube": ".youtube.com",
}

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)


def detect_platform(url: str) -> str | None:
    """按 host 识别视频平台；未命中四个平台时返回 None（归为通用，无需凭证）。"""
    try:
        host = (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return None
    for domain, platform in PLATFORM_HOSTS.items():
        if host == domain or host.endswith("." + domain):
            return platform
    return None


def parse_cookie_text(text: str) -> dict[str, str]:
    """解析整段 Cookie 串，保留所有键值对。

    支持 ``name=value; name2=value2``、换行分隔等常见形态；
    逗号也按分隔符处理（浏览器复制出的 Cookie 常含逗号包裹的属性段）。
    """
    result: dict[str, str] = {}
    if not text:
        return result
    text = str(text).strip()
    # 兼容直接从请求头复制的 "Cookie: name=value; ..." 形态
    if text[:7].lower() == "cookie:":
        text = text[7:]
    chunks: list[str] = []
    for line in text.replace(",", ";\n").splitlines():
        chunks.extend(part.strip() for part in line.split(";") if part.strip())
    for chunk in chunks:
        if "=" not in chunk:
            continue
        key, value = chunk.split("=", 1)
        key = key.strip().lstrip(":").strip()
        value = value.strip()
        if key and value:
            result[key] = value
    return result


def cookies_to_header(cookies: dict[str, str]) -> str:
    return "; ".join(f"{key}={value}" for key, value in cookies.items() if value)


def missing_required(platform: str, cookies: dict[str, str]) -> list[str]:
    required = REQUIRED_KEYS.get(platform, set())
    return [key for key in sorted(required) if not (cookies.get(key) or "").strip()]


def write_netscape_cookiefile(path: Path, cookies: dict[str, str], domain: str) -> None:
    """把 Cookie 字典写成 Netscape 格式 cookiefile，供 yt-dlp 的 cookiefile 选项使用。"""
    lines = [
        "# Netscape HTTP Cookie File",
        "# This is a generated file! Do not edit.",
        "",
    ]
    for key, value in cookies.items():
        if not key or not value:
            continue
        lines.append(f"{domain}\tTRUE\t/\tTRUE\t2147483647\t{key}\t{value}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _validate_bilibili(cookies: dict[str, str], timeout: float) -> dict:
    req = urllib.request.Request(
        "https://api.bilibili.com/x/web-interface/nav",
        headers={
            "User-Agent": _UA,
            "Cookie": cookies_to_header(cookies),
            "Referer": "https://www.bilibili.com/",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="ignore"))
    except urllib.error.URLError as exc:
        return {"ok": False, "uname": "", "message": f"网络请求失败：{exc.reason}"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "uname": "", "message": f"响应解析失败：{exc}"}
    if data.get("code") == 0 and (data.get("data") or {}).get("isLogin"):
        info = data["data"]
        return {"ok": True, "uname": str(info.get("uname", "")), "message": "登录有效"}
    return {"ok": False, "uname": "", "message": "Cookie 已失效或未登录，请重新获取"}


def _validate_douyin(cookies: dict[str, str], timeout: float) -> dict:
    header = cookies_to_header(cookies)
    candidates = [
        "https://creator.douyin.com/aweme/v1/creator/data/user/info/",
        "https://creator.douyin.com/web/api/media/user/info/",
    ]
    for url in candidates:
        try:
            req = urllib.request.Request(
                url,
                headers={
                    "User-Agent": _UA,
                    "Cookie": header,
                    "Referer": "https://creator.douyin.com/",
                    "Accept": "application/json, text/plain, */*",
                },
            )
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="ignore"))
            if str(data.get("status_code", -1)) == "0":
                user = data.get("user") or data.get("data") or {}
                uname = user.get("nickname") or user.get("name") or ""
                return {"ok": True, "uname": str(uname), "message": "登录有效"}
        except Exception:  # noqa: BLE001
            continue
    return {"ok": False, "uname": "", "message": "Cookie 未通过创作者中心校验，请重新获取"}


def validate_cookies(platform: str, cookies: dict[str, str], timeout: float = 10.0) -> dict:
    """校验平台 Cookie 登录态。ok=True 有效 / False 无效 / None 平台不支持自动校验。"""
    if platform == "bilibili":
        return _validate_bilibili(cookies, timeout)
    if platform == "douyin":
        return _validate_douyin(cookies, timeout)
    return {
        "ok": None,
        "uname": "",
        "message": "该平台暂不支持自动验证，保存后可直接用于下载",
    }
