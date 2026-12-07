# -*- coding: utf-8 -*-
"""插件 API：向前端提供插件声明的界面扩展信息，并支持运行时重载。

空插件目录时 ``GET /api/plugins/meta`` 返回全空结构，前端保持内置默认值，
不显示任何「插件 / 扩展」说明（v1.36.0 约定）。
"""
from fastapi import APIRouter

from ..core import plugins as plugin_hub

router = APIRouter(prefix="/plugins", tags=["plugins"])


@router.get("/meta")
def plugins_meta():
    """插件清单 / 平台下拉扩展 / 网盘页签扩展 / 诊断错误。"""
    return plugin_hub.frontend_meta()


@router.post("/reload")
def plugins_reload():
    """重新扫描 plugins/ 并把声明式能力合并进主程序（开发调试用，可重复调用）。"""
    summary = plugin_hub.install()
    return {"ok": True, "installed": summary, "meta": plugin_hub.frontend_meta()}
