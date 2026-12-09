"""自动更新 API：版本检查、渠道状态、下载、进度轮询、部署重启。"""
import urllib.parse
from typing import Optional

from fastapi import APIRouter, Body, HTTPException, Request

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


@router.get("/update/sources")
def update_sources():
    """v1.49.0：三个更新渠道（GitHub / 百度网盘 / 夸克网盘）的可用性。

    网盘渠道返回 has_cookie / alias / reason，前端据此在卡片下方提示
    「需先准备 Cookie」并禁用确定按钮；不发网络请求。
    """
    return update_core.sources()


@router.post("/update/download")
def update_download(body: Optional[dict] = Body(default=None)):
    """开始更新（后台线程），body.source = github / baidu / quark（缺省 github）。"""
    source = str((body or {}).get("source") or "github")
    try:
        return update_core.start_download(source)
    except update_core.UpdateError as e:
        _err(e, 409 if "进行中" in str(e) else 400)


@router.get("/update/download/status")
def update_status():
    """当前下载/部署进度与阶段日志（前端约 0.7 秒轮询一次）。"""
    return update_core.status()


@router.post("/update/apply")
def update_apply():
    """部署更新：启动部署脚本后服务自动退出；脚本覆盖安装目录并重启服务。"""
    try:
        update_core.trigger_restart()
        return {"exiting": True}
    except update_core.UpdateError as e:
        _err(e, 409)


# ---------------------------------------------------------------- 手动更新：本地工具包 ZIP（v1.55.0）
@router.post("/update/manual/upload")
async def update_manual_upload(request: Request):
    "流式接收一个工具包 ZIP（raw body），只校验结构并展示，不立即安装。"
    filename = urllib.parse.unquote(request.headers.get("x-gscd-filename") or "update.zip")
    token, dest = update_core.manual_new_token()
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
            "code": "UPDATE_ERROR", "message": "接收压缩包失败：" + str(e),
        })
    return update_core.manual_analyze_saved(token, dest, filename, size)


@router.post("/update/manual/apply")
def update_manual_apply(body: Optional[dict] = Body(default=None)):
    "确定更新升级：按 token 载入已上传 ZIP，后台解压校验 → ready → 前端自动 apply。"
    token = str((body or {}).get("token") or "")
    if not token:
        raise HTTPException(status_code=400, detail={
            "code": "UPDATE_ERROR", "message": "缺少 token 参数",
        })
    try:
        return update_core.start_manual(token)
    except update_core.UpdateError as e:
        _err(e, 409 if "进行中" in str(e) else 400)
