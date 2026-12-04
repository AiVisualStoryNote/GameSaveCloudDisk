"""FastAPI 应用装配：路由注册、静态页面、启动初始化。"""
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from . import config
from .api import backup, cloud, cookies, data, downloader, explorer, misc, projects, update
from .core.data_transfer import DataError, cleanup_staging as data_transfer_cleanup
from .core.project_store import ProjectError
from .core.scheduler import scheduler
from .providers.base import ProviderError

app = FastAPI(
    title="GameSaveCloudDisk 游戏存档云备份管理器",
    version="1.1.0",
    description="项目化管理本地存档目录，备份到百度网盘 / 夸克网盘。Swagger 可直接调试全部接口。",
)

app.include_router(projects.router, prefix="/api")
app.include_router(explorer.router, prefix="/api")
app.include_router(cookies.router, prefix="/api")
app.include_router(cloud.router, prefix="/api")
app.include_router(backup.router, prefix="/api")
app.include_router(downloader.router, prefix="/api")
app.include_router(data.router, prefix="/api")
app.include_router(misc.router, prefix="/api")
app.include_router(update.router, prefix="/api")


@app.middleware("http")
async def no_cache_middleware(request: Request, call_next):
    """静态资源强制协商缓存：无此头时浏览器按启发式缓存旧 JS，前端修复不生效。"""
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
    data_transfer_cleanup()
    # 凭据库已随模块导入加载；恢复运行中的调度任务
    result = scheduler.boot_restore()
    if result["restored"]:
        print(f"[启动] 已恢复调度任务：{', '.join(result['restored'])}")
    if result["skipped"]:
        print(f"[启动] 调度任务恢复失败（已置为停止）：{'; '.join(result['skipped'])}")
    # 文件状态刷新已并入备份流程（备份第一步自动扫描），独立自动监控已移除


# 前端静态资源（放在最后，避免覆盖 /api）
app.mount("/", StaticFiles(directory=str(config.WEB_DIR), html=True), name="web")
