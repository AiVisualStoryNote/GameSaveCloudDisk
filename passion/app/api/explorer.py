"""本地资源管理器 API：盘符/用户目录、目录列表、建目录、删除、搜索。"""
from fastapi import APIRouter, HTTPException

from ..core import explorer
from ..core.explorer import ExplorerError

router = APIRouter(prefix="/local", tags=["explorer"])


def http_err(e: Exception):
    raise HTTPException(
        status_code=getattr(e, "status", 400),
        detail={"code": "EXPLORER_ERROR", "message": getattr(e, "message", str(e))},
    )


@router.get("/drives")
def drives():
    return {"drives": explorer.list_drives(), "user_dirs": explorer.user_dirs()}


@router.get("/exists")
def exists(path: str):
    """路径存在性检查（同步目录校验用）：{"exists": bool, "is_dir": bool}。"""
    if not path:
        return {"exists": False, "is_dir": False}
    return explorer.path_exists(path)


@router.get("/list")
def list_dir(path: str):
    try:
        return {"path": path, "entries": explorer.list_dir(path)}
    except ExplorerError as e:
        http_err(e)


@router.post("/mkdir")
def mkdir(body: dict):
    try:
        path = explorer.mkdir(body.get("parent", ""), body.get("name", ""))
        return {"path": path}
    except ExplorerError as e:
        http_err(e)


@router.post("/delete")
def delete(body: dict):
    try:
        explorer.delete_entry(body.get("path", ""))
        return {"ok": True}
    except ExplorerError as e:
        http_err(e)


@router.get("/search")
def search(root: str, keyword: str):
    try:
        return {"entries": explorer.search(root, keyword)}
    except ExplorerError as e:
        http_err(e)
