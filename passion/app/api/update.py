"""自动更新 API：版本检查、下载、进度轮询、部署重启。"""
from fastapi import APIRouter, HTTPException

from ..core import update as update_core

router = APIRouter(tags=["update"])


def _err(e: update_core.UpdateError, status_code: int = 400) -> None:
    raise HTTPException(status_code=status_code, detail={"code": "UPDATE_ERROR", "message": str(e)})


@router.get("/update/check")
def update_check():
    """检查最新 Release 并与本地版本比较。

    v1.29.0：优先经 www.winvpet.top 更新代理查询，代理不可用按配置回退 GitHub 直连。
    网络失败不报错：返回 offline=true，前端静默处理不打扰用户。
    """
    return update_core.check_latest()


@router.post("/update/download")
def update_download():
    """开始下载最新 Release ZIP（后台线程，进度经 /update/download/status 轮询）。"""
    try:
        return update_core.start_download()
    except update_core.UpdateError as e:
        _err(e, 409 if "进行中" in str(e) else 400)


@router.get("/update/download/status")
def update_status():
    """当前下载/部署进度（前端约 0.7 秒轮询一次）。"""
    return update_core.status()


@router.post("/update/apply")
def update_apply():
    """部署更新：启动部署脚本后服务自动退出；脚本覆盖安装目录并重启服务。"""
    try:
        update_core.trigger_restart()
        return {"exiting": True}
    except update_core.UpdateError as e:
        _err(e, 409)
