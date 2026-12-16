# -*- coding: utf-8 -*-
"""视频平台通用工具：URL 平台识别、整段 Cookie 解析、Netscape cookiefile 生成。

v1.70.0 起本模块不再硬编码任何具体平台：平台清单、字段定义、域名映射与
登录态校验全部由 ``specific_parser`` 等插件声明，服务启动时由
``plugins.install()`` 原地注入下列容器；本模块只保留与平台无关的工具函数。

- 每个平台建议录入的字段与必填项由插件的 ``platforms`` 声明提供；
- parse_cookie_text 保留整段 Cookie 中的所有键值对（下载引擎需要完整 Cookie，
  例如 buvid3、ttwid 等），而不只提取已知字段；
- 登录态校验由插件的 ``validate_cookie`` 钩子实现，未接管的平台返回 ok=None
  （前端展示中性提示），见 plugins.validate_cookie_for()。
"""
from __future__ import annotations

from pathlib import Path
from urllib.parse import urlsplit

# v1.70.0：平台数据全部由插件声明、服务启动时 plugins.install() 原地注入。
# 这里只保留空容器（保持 import 引用稳定），不再硬编码任何具体平台。
# 注意：这些对象在模块 import 期被 engine.py / downloader.py 以引用方式持有，
# install() 原地 append / 更新后所有持有者立即看到新值，无需重新 import。
PLATFORMS: list[str] = []

PLATFORM_LABELS: dict[str, str] = {}

# 平台域名 → 平台 ID（host 精确或子域后缀匹配，含短链域名），插件 install 注入
PLATFORM_HOSTS: dict[str, str] = {}

# 各平台建议录入的 Cookie 字段（required=True 表示强烈建议填写），插件 install 注入
FIELD_DEFINITIONS: dict[str, list[dict]] = {}

REQUIRED_KEYS: dict[str, set[str]] = {}

# 下载时 Cookie 应归属的域（Netscape cookiefile 的 domain 列），插件 install 注入
COOKIE_DOMAINS: dict[str, str] = {}


def detect_platform(url: str) -> str | None:
    """按 host 识别视频平台（含插件声明的 host）；未命中时返回 None（通用）。"""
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


def validate_cookies(platform: str, cookies: dict[str, str], timeout: float = 10.0) -> dict:
    """宿主兜底的 Cookie 校验（v1.70.0 起不含任何平台专属逻辑）。

    真正的校验由插件的 ``validate_cookie`` 钩子提供，调用方（downloader.check_cookie）
    先走 ``plugins.validate_cookie_for()``，返回 None 才落到这里给出中性提示。
    """
    return {
        "ok": None,
        "uname": "",
        "message": "该平台暂不支持自动验证，保存后可直接用于下载",
    }
