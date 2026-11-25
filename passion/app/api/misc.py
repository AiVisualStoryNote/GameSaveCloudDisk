"""杂项 API：捐赠二维码展示、首次运行标记。"""
import time

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from .. import config

router = APIRouter(tags=["misc"])

# 捐赠二维码：help/ 目录下的微信收款码
DONATE_QR_PATH = config.ROOT_DIR / "help" / "wxzf.jpg"
# 首次运行标记：本机状态文件（点开头隐藏文件，随 save_proj/data 被 .gitignore 忽略，不进 Git）
FIRST_RUN_FLAG_PATH = config.DATA_DIR / ".first_run_done"


@router.get("/donate/qr")
def donate_qr():
    """微信捐赠二维码图片（来自工程 help/ 目录）。"""
    if not DONATE_QR_PATH.exists():
        raise HTTPException(
            status_code=404,
            detail={"code": "QR_NOT_FOUND", "message": "未找到捐赠二维码图片（help/wxzf.jpg）"},
        )
    return FileResponse(str(DONATE_QR_PATH), media_type="image/jpeg")


@router.get("/app/first-run")
def get_first_run():
    """是否首次运行（尚无使用标记）。"""
    return {"first_run": not FIRST_RUN_FLAG_PATH.exists()}


@router.post("/app/first-run")
def mark_first_run():
    """写入使用标记：关闭首次运行弹窗后调用，此后启动不再自动弹出捐赠对话框。"""
    FIRST_RUN_FLAG_PATH.parent.mkdir(parents=True, exist_ok=True)
    if not FIRST_RUN_FLAG_PATH.exists():
        FIRST_RUN_FLAG_PATH.write_text(time.strftime("%Y-%m-%d %H:%M:%S"), encoding="utf-8")
    return {"ok": True}
