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
    """所有插件贡献的「下载平台下拉」项；空插件返回空列表。"""
    out: list[dict] = []
    for rec in healthy():
        p = rec["meta"].get("platform")
        if not isinstance(p, dict) or not str(p.get("id") or "").strip():
            continue
        item = {
            "id": str(p["id"]).strip(),
            "label": str(p.get("label") or rec["meta"].get("name") or p["id"]),
            "hosts": _hosts(rec["meta"]),
            "required": list(p.get("required") or []),
            "optional": list(p.get("optional") or []),
            "cookie_domain": str(p.get("cookie_domain") or ""),
            "requires_cookie": bool(rec["meta"].get("requires_cookie")),
            "cookie_hint": str(rec["meta"].get("cookie_hint") or ""),
            "_plugin": rec["id"],
        }
        out.append(item)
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
