"""数据导入导出 API：导出 ZIP 到指定目录 / 上传导出包预览 / 确认应用导入。"""
from fastapi import APIRouter, Request

from ..core import data_transfer, project_store
from ..core.data_transfer import DataError
from ..core.project_store import ProjectError

router = APIRouter(prefix="/data", tags=["data"])


def http_err(e: Exception):
    if isinstance(e, (DataError, ProjectError)):
        from fastapi import HTTPException
        raise HTTPException(status_code=e.status, detail={"code": e.code, "message": e.message})
    from fastapi import HTTPException
    raise HTTPException(status_code=500, detail={"code": "DATA_ERROR", "message": str(e)})


@router.post("/export")
def export(body: dict):
    """启动后台导出任务。body: {dir: 目标目录绝对路径, mode: data|full}"""
    try:
        job_id = data_transfer.start_export(
            str(body.get("dir") or ""), str(body.get("mode") or data_transfer.MODE_FULL)
        )
        return {"job_id": job_id}
    except Exception as e:
        http_err(e)


@router.get("/export/status")
def export_status(job_id: str):
    """导出任务进度与日志（前端轮询，完成后返回文件路径与统计）。"""
    try:
        return data_transfer.export_status(job_id)
    except Exception as e:
        http_err(e)


@router.post("/import/preview")
async def import_preview(request: Request):
    """上传导出包（原始 ZIP 字节流，octet-stream）：校验并返回预览信息与导入凭证。"""
    try:
        data = await request.body()
        from urllib.parse import unquote
        fname = unquote(request.headers.get("X-Filename", "") or "") or "导出包.zip"
        return data_transfer.stage_import(data, fname)
    except Exception as e:
        http_err(e)


@router.post("/import/apply")
def import_apply(body: dict):
    """按预览返回的 token 执行覆盖式合并导入。body: {token}

    保留同步语义供兼容调用；前端 v1.32.0 起改用 /import/start + /import/status，
    以便大包导入期间展示进度条与实时日志。
    """
    try:
        result = data_transfer.apply_import(body.get("token", ""))
        project_store.ensure_registry()
        return result
    except Exception as e:
        http_err(e)


@router.post("/import/start")
def import_start(body: dict):
    """启动后台导入任务，立即返回 job_id。body: {token}"""
    try:
        return {"job_id": data_transfer.start_import(body.get("token", ""))}
    except Exception as e:
        http_err(e)


@router.get("/import/status")
def import_status(job_id: str):
    """导入任务进度与实时日志（前端轮询，完成后返回统计结果）。"""
    try:
        return data_transfer.import_status(job_id)
    except Exception as e:
        http_err(e)
