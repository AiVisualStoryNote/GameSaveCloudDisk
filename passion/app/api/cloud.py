"""网盘浏览 API：目录列表 / 建目录 / 搜索 / 删除文件夹。"""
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


@router.get("/resolve")
def resolve_path(cloud: str, path: str):
    """按显示路径（/段1/段2）只读解析目录链，供网盘浏览对话框自动定位备份目标。

    逐级 list_dir 查找同名子目录（与跨网盘目录同步的 _ensure_remote_path 同模式，只读不建）；
    中途某层缺失时截断到最后存在的层并标记 found=False，前端定位到最近一级可达父目录。
    """
    try:
        provider = get_provider(cloud)
        parts = [p for p in (path or "").split("/") if p]
        root = getattr(provider, "root_handle", None)
        cur = root if root is not None else ("/" if provider.cloud == "baidu" else "0")
        chain = []
        for part in parts:
            found = None
            for n in provider.list_dir(cur):
                if n["name"] == part and n["is_dir"]:
                    found = n["id"]
                    break
            if found is None:
                return {"cloud": cloud, "chain": chain, "found": False}
            chain.append({"name": part, "id": found})
            cur = found
        return {"cloud": cloud, "chain": chain, "found": True}
    except ProviderError as e:
        http_err(e)


@router.post("/mkdir")
def mkdir(cloud: str, body: dict):
    try:
        provider = get_provider(cloud)
        parent = body.get("parent", "")
        name = body.get("name", "")
        fid = provider.mkdir(parent, name)
        # 夸克网盘「写-索引分离」：POST /file 已返回 fid，但 /file/sort 列表要等
        # 后台索引落盘才可见。等待可见后再响应，前端紧接着的那次自动刷新即可
        # 显示新文件夹，无需用户再手动点一次刷新（仅夸克实现了该钩子）。
        waiter = getattr(provider, "wait_dir_visible", None)
        if callable(waiter):
            fid = waiter(parent, name, fid) or fid
        return {"id": fid}
    except ProviderError as e:
        http_err(e)


@router.post("/delete")
def delete_node(cloud: str, body: dict):
    """删除网盘节点（文件或文件夹，文件夹含其全部内容）。

    handle 为节点自身标识（百度=网盘绝对路径 / 夸克、迅雷=节点 id）；根目录由 Provider 拒绝。
    三个网盘的删除接口均支持文件与文件夹 id（路径）混删，前端按选中类型直接透传。
    """
    try:
        handle = (body.get("handle") or "").strip()
        if not handle:
            raise ProviderError("缺少 handle 参数", "API_ERROR")
        get_provider(cloud).delete_dir(handle)
        return {"ok": True}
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
