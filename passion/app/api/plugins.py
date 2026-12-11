# -*- coding: utf-8 -*-
"""插件 API：向前端提供插件声明的界面扩展信息，并支持运行时重载。

空插件目录时 ``GET /api/plugins/meta`` 返回全空结构，前端保持内置默认值，
不显示任何「插件 / 扩展」说明（v1.36.0 约定）。

播放器增强资源（``/{pid}/ui.css``、``/{pid}/ui.js``）与能力探测
（``/{pid}/capabilities``）由宿主统一转发，插件因此不需要注册自己的路由，
主程序也无须认识任何具体插件。

v1.50.0：新增「插件安装」三个端点，从百度 / 夸克网盘转存下载插件包
（``GameSaveCloudDisk_Plugins_v*.zip``）并热安装，详见 core/plugin_install.py。
"""
import urllib.parse
from typing import Optional

from fastapi import APIRouter, Body, HTTPException, Request
from fastapi.responses import PlainTextResponse

from ..core import plugin_install
from ..core import plugins as plugin_hub

router = APIRouter(prefix="/plugins", tags=["plugins"])


@router.get("/meta")
def plugins_meta():
    """插件清单 / 平台下拉扩展 / 网盘页签扩展 / 播放器增强 / 诊断错误。"""
    return plugin_hub.frontend_meta()


@router.post("/reload")
def plugins_reload():
    """重新扫描 plugins/ 并把声明式能力合并进主程序（开发调试用，可重复调用）。"""
    summary = plugin_hub.install()
    return {"ok": True, "installed": summary, "meta": plugin_hub.frontend_meta()}


# ---------------------------------------------------------------- 插件安装（网盘来源）
@router.get("/install/sources")
def plugin_install_sources():
    """插件安装渠道 + 插件清单状态 + 按钮态（只读本地，不发网络请求）。

    返回 items 里每个插件的 action：install / upgrade / none（已最新，可重装）/
    external（本地自装、不在清单里）。
    """
    return plugin_install.sources()


@router.post("/install")
def plugin_install_start(body: Optional[dict] = Body(default=None)):
    """开始安装 / 升级插件（后台线程），body.source = baidu / quark，body.plugins = [id…]。"""
    data = body or {}
    source = str(data.get("source") or "baidu")
    only = data.get("plugins")
    if only is not None and not isinstance(only, list):
        raise HTTPException(
            status_code=400,
            detail={"code": "PLUGIN_INSTALL_ERROR", "message": "plugins 必须是插件 id 数组"},
        )
    try:
        return plugin_install.start(source, [str(x) for x in only] if only else None)
    except plugin_install.PluginInstallError as e:
        raise HTTPException(
            status_code=409 if "进行中" in str(e) else 400,
            detail={"code": "PLUGIN_INSTALL_ERROR", "message": str(e)},
        ) from e


@router.get("/install/status")
def plugin_install_status():
    """插件安装进度与阶段日志（前端约 0.7 秒轮询一次）。"""
    return plugin_install.status()


# ---------------------------------------------------------------- 手动更新：本地 ZIP（v1.55.0）
@router.post("/manual/upload")
async def plugin_manual_upload(request: Request):
    "流式接收一个 ZIP（raw body）。插件包可达数百 MB，绝不走 JSON/base64。"
    filename = urllib.parse.unquote(request.headers.get("x-gscd-filename") or "plugin.zip")
    token, dest = plugin_install.manual_new_token()
    size = 0
    try:
        with open(dest, "wb") as f:
            async for chunk in request.stream():
                if chunk:
                    f.write(chunk)
                    size += len(chunk)
    except Exception as e:
        dest.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail={
            "code": "PLUGIN_INSTALL_ERROR", "message": "接收压缩包失败：" + str(e),
        })
    return plugin_install.manual_analyze_saved(token, dest, filename, size)


@router.post("/manual/install")
def plugin_manual_install(body: Optional[dict] = Body(default=None)):
    "确定安装：按 token 安装已上传并解析通过的插件包（后台线程）。"
    tokens = (body or {}).get("tokens") or []
    if not isinstance(tokens, list):
        raise HTTPException(status_code=400, detail={
            "code": "PLUGIN_INSTALL_ERROR", "message": "tokens 必须是数组",
        })
    try:
        return plugin_install.manual_start([str(x) for x in tokens])
    except plugin_install.PluginInstallError as e:
        raise HTTPException(
            status_code=409 if "进行中" in str(e) else 400,
            detail={"code": "PLUGIN_INSTALL_ERROR", "message": str(e)},
        ) from e


def _enhance_spec(pid: str) -> dict:
    """取某插件声明的播放器增强；未声明时 404（前端据此不加载资源）。"""
    spec = next((e for e in plugin_hub.player_enhance_items() if e["plugin"] == pid), None)
    if spec is None:
        raise HTTPException(status_code=404, detail="该插件未声明播放器增强")
    return spec


def _ui_asset(pid: str, ext: str) -> PlainTextResponse:
    """返回插件目录内的 ui.css / ui.js 文本。

    资源路径由 ``plugin.json`` 的 ``player_enhance.ui`` 指定，读取时再次做目录
    越界校验（见 ``plugin_hub.read_asset``），不使用静态目录挂载，避免插件目录
    里的其它文件被直接暴露。
    """
    spec = _enhance_spec(pid)
    rel = (spec.get("ui") or {}).get(ext) or ""
    text = plugin_hub.read_asset(pid, rel)
    if text is None:
        raise HTTPException(status_code=404, detail=f"插件未提供 {ext} 资源")
    media = "text/css" if ext == "css" else "application/javascript"
    resp = PlainTextResponse(text, media_type=f"{media}; charset=utf-8")
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@router.get("/{pid}/ui.css", response_class=PlainTextResponse)
def plugin_ui_css(pid: str):
    """插件贡献的样式文本（宿主以 <link> 引入，样式失效不影响主界面）。"""
    return _ui_asset(pid, "css")


@router.get("/{pid}/ui.js", response_class=PlainTextResponse)
def plugin_ui_js(pid: str):
    """插件贡献的脚本文本（宿主以 <script> 引入，异常被 try/catch 隔离）。"""
    return _ui_asset(pid, "js")


@router.post("/{pid}/action/{action}")
def plugin_action(pid: str, action: str, body: dict | None = None):
    """通用插件动作转发（v1.63.0）。

    宿主只按插件清单 ``actions`` 白名单转发到 ``action_<name>`` 钩子，
    完全不认识具体业务（例如投屏）。白名单外动作一律 404，避免任意钩子被调用。
    """
    import re as _re

    rec = next((r for r in plugin_hub.load() if r["id"] == pid and not r.get("error")), None)
    if rec is None:
        raise HTTPException(status_code=404, detail=f"插件不存在或未正常加载：{pid}")
    allowed = [str(x) for x in ((rec.get("meta") or {}).get("actions") or [])]
    if not _re.fullmatch(r"[a-z][a-z0-9_]{0,31}", action) or action not in allowed:
        raise HTTPException(status_code=404, detail=f"插件 {pid} 未声明动作：{action}")
    data = plugin_hub.call(pid, "action_" + action, body or {})
    if not isinstance(data, dict):
        return {"ok": False, "error": f"动作 {action} 未返回对象，或插件执行异常"}
    return data


@router.get("/{pid}/capabilities")
def plugin_capabilities(pid: str):
    """插件能力探测（如显卡 / 运行库 / 默认开关）；钩子缺失时返回 ok=false。"""
    data = plugin_hub.call(pid, "capabilities")
    if data is None:
        return {"ok": False, "data": {}, "error": "插件未提供 capabilities 钩子，或执行异常"}
    if not isinstance(data, dict):
        return {"ok": False, "data": {}, "error": "capabilities 返回值必须是对象"}
    return {"ok": True, "data": data}


@router.post("/{pid}/filter/{op}")
def plugin_filter_op(pid: str, op: str, body: dict | None = None):
    """Windows 窗口滤镜控制通道（通用转发，宿主不认识任何具体实现）。

    op ∈ start / stop / update / remount / status；插件未实现钩子时返回 ok=false。
    """
    if plugin_hub.plugin_dir(pid) is None:
        raise HTTPException(status_code=404, detail="插件不存在")
    if op not in ("start", "stop", "update", "remount", "status"):
        raise HTTPException(status_code=400, detail="未知的滤镜操作")
    data = plugin_hub.call(pid, "filter_" + op, body or {})
    if not isinstance(data, dict):
        return {"ok": False, "error": "插件未提供 filter_%s 钩子，或执行异常" % op}
    return data


@router.get("/{pid}/config")
def plugin_config_get(pid: str):
    """读取插件私有配置（存 %LOCALAPPDATA%\\GameSaveCloudDisk\\plugins\\<id>\\config.json）。"""
    if plugin_hub.config_path(pid) is None:
        raise HTTPException(status_code=400, detail="插件 id 非法")
    return {"ok": True, "data": plugin_hub.read_config(pid)}


@router.put("/{pid}/config")
def plugin_config_put(pid: str, body: dict):
    """整体覆盖插件配置；非对象、超 256 KB 或写入失败时返回 400。"""
    if plugin_hub.config_path(pid) is None:
        raise HTTPException(status_code=400, detail="插件 id 非法")
    if not plugin_hub.write_config(pid, body):
        raise HTTPException(status_code=400, detail="插件配置无效或写入失败（需为对象且不超过 256 KB）")
    return {"ok": True}
