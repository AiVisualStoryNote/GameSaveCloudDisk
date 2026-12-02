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
    """导出全部项目数据（ZIP）到指定目录。body: {dir: 目标目录绝对路径}"""
    try:
        return data_transfer.export_zip(body.get("dir", ""))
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
    """按预览返回的 token 执行覆盖式合并导入。body: {token}"""
    try:
        result = data_transfer.apply_import(body.get("token", ""))
        project_store.ensure_registry()
        return result
    except Exception as e:
        http_err(e)
