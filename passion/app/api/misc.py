"""杂项 API：捐赠二维码展示、首次运行标记、服务实例标识。"""
import time
import uuid

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from .. import config

router = APIRouter(tags=["misc"])

# 捐赠二维码：help/ 目录下的微信收款码
DONATE_QR_PATH = config.ROOT_DIR / "help" / "wxzf.jpg"
# 首次运行标记：本机状态文件（点开头隐藏文件，随 save_proj/data 被 .gitignore 忽略，不进 Git）
FIRST_RUN_FLAG_PATH = config.DATA_DIR / ".first_run_done"
# 服务实例标识：进程启动（模块加载）时生成，每次重启必然变化；
# 前端定时比对，发现变化即服务重启过 → 自动刷新页面（自动更新重启后免手动刷新）
BOOT_ID = uuid.uuid4().hex[:12]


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


@router.get("/app/boot-id")
def app_boot_id():
    """服务实例标识（前端心跳比对：与页面记录值不一致即服务重启过，前端自动刷新）。"""
    return {"boot_id": BOOT_ID}
