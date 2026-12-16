# -*- coding: utf-8 -*-
"""插件体系：扫描并加载工程根目录 ``plugins/`` 下的站点插件，向主程序提供扩展槽位。

设计原则（v1.36.0）
------------------
1. **空目录零影响**：``plugins/`` 为空、或插件清单/代码缺失时，所有槽位函数返回空值，
   主程序行为与未引入插件体系时完全一致；界面、解析方案抽屉、平台下拉、网盘页签
   都不会出现任何「插件 / 扩展」相关的说明或空状态提示。
2. **故障隔离**：单个插件的清单损坏、代码语法错误、运行时异常一律被捕获并记录，
   只跳过该插件，绝不影响主程序启动与其它插件。
3. **声明式槽位**：插件通过 ``plugin.json`` 声明能力（解析方案、平台下拉、网盘 provider、
   是否需要 Cookie），通过可选 Python 钩子实现具体解析逻辑；主程序只认槽位，不认站点。
4. **用户数据隔离**：插件只读工程内代码，不写入 ``save_proj/``；插件自行产生的缓存
   应放在系统临时目录，禁止提交任何 Cookie / 令牌等用户数据到本目录。
5. **播放器增强槽位**：插件可在 ``plugin.json`` 顶层用 ``player_enhance`` 声明
   工具栏按钮 / 控制面板 / 热键 / 播放列表顶部操作，宿主按 schema 通用渲染，
   不认识任何具体插件；未声明时界面与旧版完全一致。

插件目录约定::

    plugins/
      <plugin_id>/
        plugin.json      # 必需：元数据 + 能力声明
        plugin.py        # 可选：Python 钩子实现

``plugin.json`` 关键字段见 ``docs/plugins/02-解析方案插件开发规范.md``。
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import threading
from pathlib import Path
from urllib.parse import urlsplit

from ... import config  # app.config（本包位于 app.core.plugins，需回退三级）

PLUGINS_DIR: Path = config.ROOT_DIR / "plugins"
MANIFEST_NAME = "plugin.json"
MODULE_NAME = "plugin.py"

_LOCK = threading.RLock()
_REGISTRY: list[dict] = []       # [{id, dir, meta, module, error}]
_LOADED = False

# 插件可实现的钩子名（dispatch 只会调用这些名字，避免误触发插件内部同名工具函数）
HOOKS = (
    "match",
    "detect_list_kind",
    "preview",
    "more",
    "resolve_vod",
    "resolve_media",
    # v1.70.0：平台凭证登录态校验钩子。一个插件可声明多个平台并统一校验，
    # 由 validate_cookie_for() 按平台 id 精确路由，未接管时返回 None 交回宿主。
    "validate_cookie",
)


# ---------------------------------------------------------------------------
# 清单校验与模块加载
# ---------------------------------------------------------------------------

def _valid_manifest(meta) -> tuple[bool, str]:
    if not isinstance(meta, dict):
        return False, "plugin.json 顶层必须是对象"
    for key in ("id", "name", "version"):
        if not str(meta.get(key) or "").strip():
            return False, f"plugin.json 缺少必需字段 {key}"
    pid = str(meta["id"]).strip()
    if not all(ch.isalnum() or ch in "-_" for ch in pid):
        return False, "id 只能包含字母、数字、-、_"
    return True, ""


def _load_module(plugin_dir: Path, pid: str):
    """按文件路径加载插件模块；插件目录临时加入 sys.path 以支持同目录辅助模块。"""
    py = plugin_dir / MODULE_NAME
    if not py.is_file():
        return None
    mod_name = f"gscd_plugin_{pid}"
    spec = importlib.util.spec_from_file_location(mod_name, str(py))
    if spec is None or spec.loader is None:
        raise RuntimeError("无法创建模块 spec")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    added = str(plugin_dir) not in sys.path
    if added:
        sys.path.insert(0, str(plugin_dir))
    try:
        spec.loader.exec_module(module)
    finally:
        if added:
            try:
                sys.path.remove(str(plugin_dir))
            except ValueError:
                pass
    return module


def load(force: bool = False) -> list[dict]:
    """扫描并加载全部插件（幂等；force=True 强制重新扫描）。"""
    global _LOADED, _REGISTRY
    with _LOCK:
        if _LOADED and not force:
            return list(_REGISTRY)
        found: list[dict] = []
        if PLUGINS_DIR.is_dir():
            for entry in sorted(PLUGINS_DIR.iterdir(), key=lambda p: p.name):
                if not entry.is_dir() or entry.name.startswith((".", "_")):
                    continue
                # Mac 跳过 Windows 专属插件（当前仅 dlss5）；Windows 行为不变
                # 注意：本模块是 app.core.plugins 包，platform_compat 位于上级 app.core
                from .. import platform_compat

                if not platform_compat.plugin_supported(entry.name):
                    continue
                manifest = entry / MANIFEST_NAME
                if not manifest.is_file():
                    continue  # 没有清单的目录不是插件，静默跳过
                try:
                    meta = json.loads(manifest.read_text(encoding="utf-8"))
                except Exception as exc:  # noqa: BLE001
                    found.append({"id": entry.name, "dir": entry, "meta": {}, "module": None,
                                  "error": f"plugin.json 读取失败：{exc}"})
                    continue
                ok, reason = _valid_manifest(meta)
                if not ok:
                    found.append({"id": entry.name, "dir": entry, "meta": {}, "module": None,
                                  "error": reason})
                    continue
                if meta.get("enabled") is False:
                    continue  # 显式禁用：完全不加载
                pid = str(meta["id"]).strip()
                try:
                    module = _load_module(entry, pid)
                except Exception as exc:  # noqa: BLE001 - 插件故障必须隔离
                    found.append({"id": pid, "dir": entry, "meta": meta, "module": None,
                                  "error": f"plugin.py 加载失败：{exc}"})
                    continue
                found.append({"id": pid, "dir": entry, "meta": meta, "module": module, "error": ""})
        _REGISTRY = found
        _LOADED = True
        return list(_REGISTRY)


def records() -> list[dict]:
    """返回已加载插件记录（含加载失败的，供诊断接口展示）。"""
    return load()


def healthy() -> list[dict]:
    """返回成功加载且未被禁用的插件记录。

    注意：只有 ``plugin.json``、没有 ``plugin.py`` 的「纯声明式插件」同样有效
    （可贡献平台下拉、解析方案条目与新网盘 provider），因此这里不要求 module 非空；
    钩子调用处会自行检查 module 是否为 None。
    """
    return [r for r in load() if not r.get("error")]


# ---------------------------------------------------------------------------
# 槽位：元数据 / 声明
# ---------------------------------------------------------------------------

def _host_of(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return ""


def _hosts(meta: dict) -> list[str]:
    out = []
    platform = meta.get("platform") or {}
    for h in (platform.get("hosts") or []) + (meta.get("hosts") or []):
        h = str(h or "").strip().lower().rstrip(".")
        if h and h not in out:
            out.append(h)
    return out


def matches(rec: dict, url: str) -> bool:
    """判断某插件是否接管该 URL：优先调用插件 match 钩子，否则用清单 hosts 匹配。"""
    module = rec.get("module")
    if module is not None and callable(getattr(module, "match", None)):
        try:
            return bool(module.match(url))
        except Exception:  # noqa: BLE001
            return False
    host = _host_of(url)
    if not host:
        return False
    return any(host == h or host.endswith("." + h) for h in _hosts(rec.get("meta") or {}))


def dispatch(hook: str, url: str, *args, **kwargs):
    """按 URL 匹配插件并调用指定钩子，返回第一个非 None 结果；异常插件自动跳过。"""
    if hook not in HOOKS:
        return None
    for rec in load():
        module = rec.get("module")
        if module is None or not matches(rec, url):
            continue
        fn = getattr(module, hook, None)
        if not callable(fn):
            continue
        try:
            result = fn(url, *args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - 单个插件异常不影响主链路
            rec["error"] = f"{hook} 执行异常：{exc}"
            continue
        if result is not None:
            return result
    return None


def dispatch_by_kind(hook: str, kind: dict, *args, **kwargs):
    """列表预览 / 翻页：按 kind.plugin 精确路由到插件（避免误调用其它插件）。"""
    if hook not in HOOKS:
        return None
    pid = str((kind or {}).get("plugin") or "").strip()
    if not pid:
        return None
    for rec in load():
        if rec.get("id") != pid or rec.get("module") is None:
            continue
        fn = getattr(rec["module"], hook, None)
        if not callable(fn):
            continue
        try:
            result = fn(kind, *args, **kwargs)
        except Exception as exc:  # noqa: BLE001
            rec["error"] = f"{hook} 执行异常：{exc}"
            continue
        if result is not None:
            return result
    return None


def scheme_items() -> list[dict]:
    """所有插件贡献的「查看解析方案」条目；空插件返回空列表。"""
    out: list[dict] = []
    for rec in healthy():
        for item in ((rec["meta"].get("schemes") or [])):
            if not isinstance(item, dict):
                continue
            scheme = dict(item)
            scheme.setdefault("group", "plugin")
            scheme.setdefault("scopes", [])
            scheme.setdefault("is_new", True)
            scheme["id"] = f"plugin:{rec['id']}:{scheme.get('id', 'scheme')}"
            scheme["_plugin"] = rec["id"]
            out.append(scheme)
    return out


def platform_items() -> list[dict]:
    """所有插件贡献的「下载平台下拉」项；空插件返回空列表。

    v1.70.0：一个插件可能服务多个平台（如「特定解析」同时贡献多个站点凭证），
    因此除原有单个 ``platform`` 声明外，还支持顶层 ``platforms`` 数组。
    两种写法可共存，最终按 id 去重（先声明者优先，避免别名重复出现在下拉里）。
    """
    out: list[dict] = []
    seen: set[str] = set()

    def _add(p, rec) -> None:
        if not isinstance(p, dict) or not str(p.get("id") or "").strip():
            return
        pid = str(p["id"]).strip()
        if pid in seen:
            return
        seen.add(pid)
        # 每个平台可用自己的 hosts；未声明时回退插件级 hosts（兼容旧单平台写法）。
        own_hosts = p.get("hosts")
        hosts = ([str(h).strip().lower().rstrip(".") for h in own_hosts if str(h).strip()]
                 if isinstance(own_hosts, list) and own_hosts else _hosts(rec["meta"]))
        single = rec["meta"].get("platform")
        fallback_domain = str(single.get("cookie_domain") or "") if isinstance(single, dict) else ""
        item = {
            "id": pid,
            "label": str(p.get("label") or rec["meta"].get("name") or pid),
            "hosts": hosts,
            "required": list(p.get("required") or []),
            "optional": list(p.get("optional") or []),
            "cookie_domain": str(p.get("cookie_domain") or fallback_domain),
            "requires_cookie": bool(p.get("requires_cookie", rec["meta"].get("requires_cookie"))),
            "cookie_hint": str(p.get("cookie_hint") or rec["meta"].get("cookie_hint") or ""),
            "_plugin": rec["id"],
        }
        out.append(item)

    for rec in healthy():
        meta = rec["meta"]
        multi = meta.get("platforms")
        if isinstance(multi, list):
            for p in multi:
                _add(p, rec)
        _add(meta.get("platform"), rec)
    return out


def provider_items() -> list[dict]:
    """预留槽位：插件声明的新网盘 provider；空插件返回空列表。"""
    out: list[dict] = []
    for rec in healthy():
        for p in (rec["meta"].get("providers") or []):
            if not isinstance(p, dict) or not str(p.get("id") or "").strip():
                continue
            out.append({
                "id": str(p["id"]).strip(),
                "name": str(p.get("name") or p["id"]),
                "provider_class": str(p.get("provider_class") or ""),
                "web_url": str(p.get("web_url") or ""),
                "_plugin": rec["id"],
                "_dir": str(rec["dir"]),
            })
    return out


def _load_provider_class(rec: dict, item: dict):
    """按插件目录内的文件路径加载 provider 类。

    ``provider_class`` 格式为 ``"模块文件名:类名"``（如 ``"provider:MyCloudProvider"``），
    省略模块名时默认 ``provider.py``；模块文件名不含 .py，且必须位于该插件目录内，
    避免插件把任意路径写进清单造成越权 import。
    """
    spec_text = str(item.get("provider_class") or "").strip()
    if ":" in spec_text:
        mod_file, _, cls_name = spec_text.partition(":")
    else:
        mod_file, cls_name = "provider", spec_text
    mod_file = mod_file.strip()
    cls_name = cls_name.strip()
    if not mod_file or not cls_name or "/" in mod_file or "\\" in mod_file:
        return None
    py = rec["dir"] / f"{mod_file}.py"
    if not py.is_file():
        return None
    mod_name = f"gscd_plugin_{rec['id']}_{mod_file}"
    spec = importlib.util.spec_from_file_location(mod_name, str(py))
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    added = str(rec["dir"]) not in sys.path
    if added:
        sys.path.insert(0, str(rec["dir"]))
    try:
        spec.loader.exec_module(module)
    finally:
        if added:
            try:
                sys.path.remove(str(rec["dir"]))
            except ValueError:
                pass
    return getattr(module, cls_name, None)


def host_map() -> dict[str, str]:
    """插件平台 host → platform id（供 URL 自动识别合并使用）。"""
    out: dict[str, str] = {}
    for item in platform_items():
        for host in item["hosts"]:
            out.setdefault(host, item["id"])
    return out


def validate_cookie_for(platform: str, cookies: dict, timeout: float = 10.0):
    """把平台凭证登录态校验路由到声明该平台的插件钩子。

    v1.70.0：宿主 platforms.py 不再硬编码任何具体平台的校验逻辑，改由插件
    ``validate_cookie(platform, cookies, timeout=...)`` 提供。返回 None 表示
    没有插件接管（宿主回退中性提示）；返回 dict 含 ok/uname/message。
    """
    pid = str(platform or "").strip()
    if not pid:
        return None
    owner = next((p["_plugin"] for p in platform_items() if p["id"] == pid), None)
    if not owner:
        return None
    for rec in healthy():
        if rec["id"] != owner:
            continue
        fn = getattr(rec.get("module"), "validate_cookie", None)
        if not callable(fn):
            return None
        try:
            result = fn(pid, cookies, timeout=timeout)
        except Exception as exc:  # noqa: BLE001 - 插件校验异常不得外溢
            rec["error"] = f"validate_cookie 执行异常：{exc}"
            return None
        return result if isinstance(result, dict) else None
    return None


def plugin_dir(pid: str) -> Path | None:
    """按插件 id 取插件目录（供资源读取使用）。"""
    for rec in load():
        if rec["id"] == pid:
            return rec["dir"]
    return None


def read_asset(pid: str, rel: str) -> str | None:
    """读取插件目录内的文本资源（ui.css / ui.js 等）。

    安全约束：相对路径解析后必须仍位于该插件目录内，且扩展名在白名单中，
    避免插件清单把任意路径写进来造成越权读取。
    """
    base = plugin_dir(pid)
    if base is None or not str(rel or "").strip():
        return None
    try:
        path = (base / str(rel).strip()).resolve()
        path.relative_to(base.resolve())
    except (ValueError, OSError):
        return None
    if not path.is_file() or path.suffix.lower() not in (".css", ".js", ".json", ".txt", ".md"):
        return None
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def call(plugin_id: str, hook: str, *args, **kwargs):
    """按插件 id 直接调用钩子（不走 URL 匹配）。

    站点类钩子（HOOKS）需要按 URL 路由，而播放器增强这类能力与 URL 无关，
    用本函数直调；异常同样被隔离，只记录到该插件记录上。
    """
    for rec in healthy():
        if rec["id"] != plugin_id:
            continue
        module = rec.get("module")
        if module is None:
            return None
        fn = getattr(module, hook, None)
        if not callable(fn):
            return None
        try:
            return fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - 插件异常不得影响主链路
            rec["error"] = f"{hook} 执行异常：{exc}"
            return None
    return None


# 播放器增强面板允许的字段类型（白名单，坏插件的异构字段直接丢弃而不是渲染崩溃）
_ENHANCE_FIELD_TYPES = (
    "switch", "select", "slider", "checkbox", "readonly", "action", "text", "hotkey", "divider",
)


def _enhance_field(raw) -> dict | None:
    """规整单个面板字段；缺 key 或类型不在白名单时返回 None（丢弃该字段）。"""
    if not isinstance(raw, dict):
        return None
    key = str(raw.get("key") or "").strip()
    ftype = str(raw.get("type") or "").strip()
    if not key or ftype not in _ENHANCE_FIELD_TYPES:
        return None
    out = {"key": key, "type": ftype, "label": str(raw.get("label") or key)}
    for name in ("action", "css_class", "tip", "placeholder", "group", "unit"):
        val = raw.get(name)
        if val is not None and str(val) != "":
            out[name] = str(val)
    for name in ("min", "max", "step"):
        if raw.get(name) is not None:
            try:
                out[name] = float(raw[name])
            except (TypeError, ValueError):
                pass
    if raw.get("default") is not None:
        out["default"] = raw["default"]
    options = raw.get("options")
    if isinstance(options, list):
        cleaned = []
        for opt in options:
            if isinstance(opt, dict) and "value" in opt:
                cleaned.append({"value": opt["value"], "label": str(opt.get("label") or opt["value"])})
            elif isinstance(opt, (int, float, str)):
                cleaned.append({"value": opt, "label": str(opt)})
        if cleaned:
            out["options"] = cleaned
    if raw.get("options_key"):
        out["options_key"] = str(raw["options_key"])
    out["disabled_when"] = str(raw.get("disabled_when") or "")
    return out


def player_enhance_items() -> list[dict]:
    """所有插件贡献的「播放器增强」声明；空插件返回空列表。

    声明来源：``plugin.json`` 的顶层 ``player_enhance`` 对象。宿主只按此处的
    通用字段渲染按钮 / 面板 / 热键 / 列表操作，不认识任何具体插件（如 dlss5），
    因此删掉插件目录后界面自动回到原样。
    """
    out: list[dict] = []
    for rec in healthy():
        spec = rec["meta"].get("player_enhance")
        if not isinstance(spec, dict):
            continue
        eid = str(spec.get("id") or rec["id"]).strip()
        if not eid:
            continue
        ui = spec.get("ui") if isinstance(spec.get("ui"), dict) else {}
        panel = spec.get("panel") if isinstance(spec.get("panel"), dict) else {}

        item = {
            "id": eid,
            "plugin": rec["id"],
            "name": str(rec["meta"].get("name") or eid),
            "version": str(rec["meta"].get("version") or ""),
            "api_base": str(spec.get("api_base") or f"/api/plugins/{rec['id']}"),
            "ui": {"css": str(ui.get("css") or ""), "js": str(ui.get("js") or "")},
            "button": None,
            "hotkeys": [],
            "list_actions": [],
            "control_actions": [],
            "panel": {"title": str(panel.get("title") or eid), "placement": str(panel.get("placement") or "after_ptrack_body"), "fields": []},
        }

        # 播放器控制条动作（v1.63.0 新增，通用槽位）：
        # 插件可在 player_enhance.control_actions 声明挂在控制条上的按钮，
        # 宿主只按声明渲染按钮与向上弹出的菜单，不认识任何具体业务（如投屏）。
        for ca in (spec.get("control_actions") or []):
            if not isinstance(ca, dict) or not str(ca.get("id") or "").strip():
                continue
            menu = []
            for m in (ca.get("menu") or []):
                if not isinstance(m, dict) or not str(m.get("id") or "").strip():
                    continue
                menu.append({
                    "id": str(m["id"]).strip(),
                    "label": str(m.get("label") or m["id"]),
                    "action": str(m.get("action") or m["id"]),
                })
            if not menu:
                continue
            item["control_actions"].append({
                "id": str(ca["id"]).strip(),
                "label": str(ca.get("label") or ca["id"]),
                "title": str(ca.get("title") or ""),
                "css_class": str(ca.get("css_class") or ""),
                "placement": str(ca.get("placement") or "before_fullscreen"),
                "menu": menu,
            })

        button = spec.get("button")
        if isinstance(button, dict) and str(button.get("label") or "").strip():
            try:
                gap = int(button.get("gap_before_px") or 0)
            except (TypeError, ValueError):
                gap = 0
            item["button"] = {
                "label": str(button["label"]).strip(),
                "title": str(button.get("title") or ""),
                "css_class": str(button.get("css_class") or ""),
                "gap_before_px": max(0, min(gap, 60)),
                "show_props_panel_on_open": bool(button.get("show_props_panel_on_open")),
            }

        for hk in (spec.get("hotkeys") or []):
            if not isinstance(hk, dict):
                continue
            code = str(hk.get("code") or "").strip()
            if not code:
                continue
            item["hotkeys"].append({
                "code": code,
                "action": str(hk.get("action") or "toggle-panel"),
                "prevent_default": hk.get("prevent_default") is not False,
            })

        for la in (spec.get("list_actions") or []):
            if not isinstance(la, dict):
                continue
            lid = str(la.get("id") or "").strip()
            if not lid:
                continue
            item["list_actions"].append({
                "id": lid,
                "label": str(la.get("label") or lid),
                "title": str(la.get("title") or ""),
                "css_class": str(la.get("css_class") or ""),
                "placement": str(la.get("placement") or "playlist_top"),
                "action": str(la.get("action") or lid),
            })

        for f in (panel.get("fields") or []):
            field = _enhance_field(f)
            if field is not None:
                item["panel"]["fields"].append(field)

        if item["button"] or item["panel"]["fields"] or item["list_actions"] or item["control_actions"]:
            out.append(item)
    return out


# ---------------------------------------------------------------------------
# 插件私有配置（落在用户本机应用数据目录，绝不写 save_proj/）
# ---------------------------------------------------------------------------

def _valid_pid(pid: str) -> bool:
    pid = str(pid or "").strip()
    return bool(pid) and all(ch.isalnum() or ch in "-_" for ch in pid)


def state_root() -> Path:
    """插件配置根目录。

    Windows：``%LOCALAPPDATA%\\GameSaveCloudDisk\\plugins``（行为不变）。
    macOS：``~/Library/Application Support/GameSaveCloudDisk/plugins``。

    不放工程目录（避免污染代码库），也不放 ``save_proj/``（用户数据红线）。
    """
    from .. import platform_compat

    return platform_compat.plugin_state_root()


def config_path(pid: str) -> Path | None:
    """插件配置文件的绝对路径；id 非法时返回 None。"""
    if not _valid_pid(pid):
        return None
    return state_root() / str(pid).strip() / "config.json"


def read_config(pid: str) -> dict:
    """读取插件配置；不存在或损坏时返回空对象（前端用声明默认值）。"""
    path = config_path(pid)
    if path is None or not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_config(pid: str, data: dict) -> bool:
    """原子写入插件配置（先写 .tmp 再 os.replace）；超限或非对象时拒绝。"""
    path = config_path(pid)
    if path is None or not isinstance(data, dict):
        return False
    try:
        text = json.dumps(data, ensure_ascii=False, indent=2)
    except (TypeError, ValueError):
        return False
    if len(text.encode("utf-8")) > 262144:  # 单插件配置上限 256 KB
        return False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        return False
    return True


def frontend_meta() -> dict:
    """``GET /api/plugins/meta`` 的响应：界面据此动态扩展下拉与网盘页签。

    空插件时 ``platforms`` / ``clouds`` / ``plugins`` 全为空，前端保持原有硬编码，
    不显示任何扩展说明。
    """
    errors = [{"id": r["id"], "error": r["error"]} for r in load() if r.get("error")]
    plugins = []
    for rec in load():
        meta = rec.get("meta") or {}
        plugins.append({
            "id": rec["id"],
            "name": str(meta.get("name") or rec["id"]),
            "version": str(meta.get("version") or ""),
            "description": str(meta.get("description") or ""),
            "requires_cookie": bool(meta.get("requires_cookie")),
            "cookie_hint": str(meta.get("cookie_hint") or ""),
            "capabilities": dict(meta.get("capabilities") or {}),
            "status": "error" if rec.get("error") else "ok",
            "error": rec.get("error") or "",
        })
    return {
        "plugins": plugins,
        "platforms": [{k: v for k, v in p.items() if not k.startswith("_")} for p in platform_items()],
        "clouds": [{k: v for k, v in p.items() if not k.startswith("_")} for p in provider_items()],
        "playerEnhancements": player_enhance_items(),
        "schemes_count": len(scheme_items()),
        "errors": errors,
        "total": len(load()),
    }


# ---------------------------------------------------------------------------
# 槽位安装：把声明式能力合并进主程序现有常量
# ---------------------------------------------------------------------------

def install() -> dict:
    """服务启动时调用：把插件平台 / 新网盘声明合并进主程序模块级常量。

    - ``platforms.PLATFORMS`` / ``PLATFORM_LABELS`` / ``PLATFORM_HOSTS`` /
      ``FIELD_DEFINITIONS`` / ``REQUIRED_KEYS`` / ``COOKIE_DOMAINS``：原地更新，
      已 import 这些对象的模块会共享同一引用，自动生效。
    - ``config.CLOUD_IDS`` / ``CLOUD_NAMES`` / ``registry.PROVIDERS``：预留新网盘槽位，
      仅在插件同时提供合法 provider 类时接入。

    返回安装摘要，便于启动日志与诊断。
    """
    from ... import config as cfg
    from ..downloader import platforms as pf
    from .. import registry as reg

    load(force=True)
    pitems = platform_items()
    citems = provider_items()
    summary = {"platforms": [], "clouds": [], "errors": [e["id"] for e in frontend_meta()["errors"]]}

    for item in pitems:
        pid = item["id"]
        if pid in pf.PLATFORMS:
            continue
        pf.PLATFORMS.append(pid)                       # PLATFORMS 在 v1.36.0 起为 list
        pf.PLATFORM_LABELS[pid] = item["label"]
        # v1.70.0：每个平台用自己的 hosts（platform_items 已按声明解析），
        # detect_platform 与前端 pluginHosts 由此保持同一份识别表。
        for host in item["hosts"]:
            pf.PLATFORM_HOSTS.setdefault(host, pid)
        fields = [{"key": k, "required": True, "desc": "插件声明的必需凭证字段"}
                  for k in item["required"]]
        fields += [{"key": k, "required": False, "desc": "插件声明的可选凭证字段"}
                   for k in item["optional"]]
        pf.FIELD_DEFINITIONS[pid] = fields
        pf.REQUIRED_KEYS[pid] = {k for k in item["required"]}
        # 只有明确需要 Cookie 的平台才登记 cookie 域；无需 Cookie 的插件不生成 cookiefile
        if item["requires_cookie"] and item["cookie_domain"]:
            pf.COOKIE_DOMAINS[pid] = item["cookie_domain"]
        summary["platforms"].append(pid)

    for item in citems:
        cid = item["id"]
        if cid in cfg.CLOUD_IDS:
            continue
        rec = next((r for r in healthy() if r["id"] == item.get("_plugin")), None)
        if rec is None:
            continue
        try:
            cls = _load_provider_class(rec, item)
        except Exception:  # noqa: BLE001 - provider 加载失败必须隔离
            cls = None
        if cls is None:
            continue  # 只声明不提供可用实现：不接入工厂，避免运行时报「未知网盘」
        reg.PROVIDERS[cid] = cls
        cfg.CLOUD_IDS.append(cid)                     # CLOUD_IDS 在 v1.36.0 起为 list
        cfg.CLOUD_NAMES[cid] = item["name"]
        summary["clouds"].append(cid)

    return summary
