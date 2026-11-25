"""网盘浏览 API：目录列表 / 建目录 / 搜索。"""
from fastapi import APIRouter, HTTPException

from ..core.registry import get_provider
from ..providers.base import ProviderError

router = APIRouter(prefix="/cloud/{cloud}", tags=["cloud"])


def http_err(e: Exception):
    code = getattr(e, "code", "API_ERROR")
    status = 401 if code in ("NEED_CREDENTIAL", "CREDENTIAL_EXPIRED") else (404 if code == "NOT_FOUND" else 502)
    raise HTTPException(
        status_code=status,
        detail={"code": code, "message": getattr(e, "message", str(e))},
    )


@router.get("/nodes")
def nodes(cloud: str, dir: str = ""):
    try:
        return {"dir": dir, "nodes": get_provider(cloud).list_dir(dir)}
    except ProviderError as e:
        http_err(e)


@router.post("/mkdir")
def mkdir(cloud: str, body: dict):
    try:
        fid = get_provider(cloud).mkdir(body.get("parent", ""), body.get("name", ""))
        return {"id": fid}
    except ProviderError as e:
        http_err(e)


@router.get("/search")
def search(cloud: str, dir: str = "", keyword: str = ""):
    try:
        return {"nodes": get_provider(cloud).search(dir, keyword)}
    except ProviderError as e:
        http_err(e)


@router.get("/capabilities")
def capabilities(cloud: str):
    try:
        p = get_provider(cloud)
        return {"cloud": cloud, "capabilities": p.capabilities, "cloud_name": p.cloud_name}
    except ProviderError as e:
        http_err(e)
