"""FastAPI 应用装配：路由注册、静态页面、启动初始化。"""
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from . import config
from .api import backup, cloud, cookies, data, downloader, explorer, misc, plugins, projects, update
from .core.data_transfer import DataError, cleanup_staging as data_transfer_cleanup
from .core.project_store import ProjectError
from .core.scheduler import scheduler
from .providers.base import ProviderError

app = FastAPI(
    title="DLVPlayer 管理接口",
    version="1.1.0",
    description="DLVPlayer（大力画质播放器）管理接口：项目化本地存档目录同步到百度 / 夸克 / 迅雷网盘。Swagger 可直接调试全部接口。",
)

app.include_router(projects.router, prefix="/api")
app.include_router(explorer.router, prefix="/api")
app.include_router(cookies.router, prefix="/api")
app.include_router(cloud.router, prefix="/api")
app.include_router(backup.router, prefix="/api")
app.include_router(downloader.router, prefix="/api")
app.include_router(data.router, prefix="/api")
app.include_router(misc.router, prefix="/api")
app.include_router(plugins.router, prefix="/api")
app.include_router(update.router, prefix="/api")


@app.middleware("http")
async def no_cache_middleware(request: Request, call_next):
    """静态资源强制协商缓存：无此头时浏览器按启发式缓存旧 JS，前端修复不生效。

    v1.36.0：免责声明被拒绝时锁定全部业务 API（保留 /api/app/disclaimer 以便重新同意），
    确保「必须同意才能使用」，即便服务进程尚未退出也无法继续操作。
    """
    path = request.url.path
    if misc.is_rejected() and path.startswith("/api/") and not misc.is_disclaimer_path(path):
        return JSONResponse(
            status_code=403,
            content={
                "code": "DISCLAIMER_REJECTED",
                "message": "您未同意《免责声明》，本地服务已停止。必须同意《免责声明》才能使用本工具。",
            },
        )
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-cache"
    return response


@app.exception_handler(ProviderError)
async def provider_error_handler(request: Request, exc: ProviderError):
    status = 401 if exc.code in ("NEED_CREDENTIAL", "CREDENTIAL_EXPIRED") else 502
    return JSONResponse(status_code=status, content={"code": exc.code, "message": exc.message})


@app.exception_handler(ProjectError)
async def project_error_handler(request: Request, exc: ProjectError):
    return JSONResponse(status_code=exc.status, content={"code": "PROJECT_ERROR", "message": exc.message})


@app.exception_handler(DataError)
async def data_error_handler(request: Request, exc: DataError):
    return JSONResponse(status_code=exc.status, content={"code": "DATA_ERROR", "message": exc.message})


@app.on_event("startup")
def on_startup():
    config.ensure_dirs()
    # v1.36.0：加载 plugins/ 下的站点插件，把声明式能力合并进平台 / 网盘槽位。
    # 目录为空或插件损坏时 install() 返回空摘要，主程序行为与旧版完全一致。
    try:
        from .core import plugins as plugin_hub
        summary = plugin_hub.install()
        if summary.get("platforms") or summary.get("clouds"):
            print(f"[启动] 已加载插件平台：{', '.join(summary['platforms'])}")
    except Exception as exc:  # noqa: BLE001 - 插件体系故障绝不能阻断服务启动
        print(f"[启动] 插件加载跳过：{exc}")
    data_transfer_cleanup()
    # v1.37.0：自动更新 / 版本变化后还原三家「首次有效 Cookie」标记，并对当前
    # 有效 Cookie 重新自动转存使用密语（后台线程执行，不拖慢启动）。
    try:
        from .core import secret_transfer

        secret_transfer.startup_check()
    except Exception as exc:  # noqa: BLE001 - 该功能故障绝不能阻断服务启动
        print(f"[启动] 使用密语转存初始化跳过：{exc}")
    # 凭据库已随模块导入加载；恢复运行中的调度任务
    result = scheduler.boot_restore()
    if result["restored"]:
        print(f"[启动] 已恢复调度任务：{', '.join(result['restored'])}")
    if result["skipped"]:
        print(f"[启动] 调度任务恢复失败（已置为停止）：{'; '.join(result['skipped'])}")
    # 文件状态刷新已并入备份流程（备份第一步自动扫描），独立自动监控已移除


# 前端静态资源（放在最后，避免覆盖 /api）
app.mount("/", StaticFiles(directory=str(config.WEB_DIR), html=True), name="web")
