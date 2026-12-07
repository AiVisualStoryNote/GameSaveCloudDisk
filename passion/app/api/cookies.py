"""Cookie 记录库 API：CRUD / 选用 / 有效性检测。"""
from fastapi import APIRouter, HTTPException

from ..core.scheduler import scheduler
from ..core.credential_store import CredentialError, credential_store
from ..core.registry import get_provider
from ..security import mask_value
from .. import config

router = APIRouter(prefix="/cloud/{cloud}", tags=["cookies"])


def http_err(e: Exception):
    raise HTTPException(
        status_code=getattr(e, "status", 400),
        detail={"code": "CREDENTIAL_ERROR", "message": getattr(e, "message", str(e))},
    )


def _require_cloud(cloud: str):
    if cloud not in config.CLOUD_IDS:
        raise HTTPException(status_code=400, detail={"code": "BAD_REQUEST", "message": f"未知网盘 {cloud}"})


def _maybe_schedule_secret(cloud: str) -> None:
    """v1.37.0：新增/编辑/选用 Cookie 后尝试一次「首次有效 Cookie 自动转存」。

    完全异步、异常隔离：绝不影响 Cookie 保存本身；只有该网盘的独立标记未置位、
    且当前生效凭据真实有效时才会真正执行（详见 core/secret_transfer.py）。
    """
    try:
        from ..core import secret_transfer

        secret_transfer.schedule(cloud, "cookie")
    except Exception:
        pass


@router.get("/cookies")
def list_cookies(cloud: str):
    _require_cloud(cloud)
    cookies = credential_store.list_cookies(cloud)
    # 输出字段值统一掩码（raw 保留原文供编辑对话框使用）
    for c in cookies:
        fields = c.pop("fields")
        c["fields_masked"] = {k: mask_value(v) for k, v in fields.items()}
        c["key_fields"] = {k: mask_value(v) for k, v in c.get("key_fields", {}).items()}
        if cloud == "xunlei":
            # 迅雷：直观展示「是否已固化长期 refresh_token」，让用户一眼看出
            # 该凭据是 12 小时临时令牌还是可自动续期的长期凭据。
            try:
                exp = float(fields.get("exp") or 0)
            except (TypeError, ValueError):
                exp = 0.0
            c["xunlei_status"] = {
                "has_access_token": bool(fields.get("access_token")),
                "has_refresh_token": bool(fields.get("refresh_token")),
                "access_exp": exp,
                "auto_renew": bool(fields.get("refresh_token")),
            }
    return {"cookies": cookies, "current": credential_store.current_alias(cloud)}


@router.post("/cookies")
def add_cookie(cloud: str, body: dict):
    _require_cloud(cloud)
    try:
        credential_store.add(cloud, body.get("alias", ""), body.get("raw", ""))
        _maybe_schedule_secret(cloud)
        return {"ok": True, "current": credential_store.current_alias(cloud)}
    except CredentialError as e:
        http_err(e)


@router.put("/cookies/{alias}")
def update_cookie(cloud: str, alias: str, body: dict):
    _require_cloud(cloud)
    try:
        credential_store.update(
            cloud, alias, new_alias=body.get("alias"), raw=body.get("raw")
        )
        _maybe_schedule_secret(cloud)
        return {"ok": True}
    except CredentialError as e:
        http_err(e)


@router.delete("/cookies/{alias}")
def delete_cookie(cloud: str, alias: str):
    _require_cloud(cloud)
    try:
        credential_store.delete(cloud, alias)
    except CredentialError as e:
        http_err(e)
    # 清除各项目中引用该 Cookie 的页签配置，并联动停止调度任务
    for p in _projects_using(cloud, alias):
        try:
            scheduler.stop(p, cloud)
        except Exception:
            pass
        project_store_clear_alias(p, cloud, alias)
    return {"ok": True}


def _projects_using(cloud: str, alias: str):
    from ..core import project_store

    out = []
    for p in project_store.list_projects():
        if p.get("clouds", {}).get(cloud, {}).get("credential_alias") == alias:
            out.append(p["name"])
    return out


def project_store_clear_alias(project: str, cloud: str, alias: str):
    from ..core import project_store

    try:
        data = project_store.load(project)
        if data["clouds"].get(cloud, {}).get("credential_alias") == alias:
            data["clouds"][cloud]["credential_alias"] = None
            project_store.save(project, data)
    except Exception:
        pass


@router.post("/cookies/{alias}/select")
def select_cookie(cloud: str, alias: str):
    _require_cloud(cloud)
    try:
        credential_store.set_current(cloud, alias)
        _maybe_schedule_secret(cloud)
        return {"ok": True, "current": alias}
    except CredentialError as e:
        http_err(e)


@router.post("/cookies/{alias}/check")
def check_cookie(cloud: str, alias: str):
    """用该 Cookie 实际调用低风险接口检测有效性。"""
    _require_cloud(cloud)
    rec = credential_store.get(cloud, alias)
    if not rec:
        raise HTTPException(status_code=404, detail={"code": "NOT_FOUND", "message": "Cookie 不存在"})
    try:
        provider = get_provider(cloud, alias)
        info = provider.account_info()
        return {"ok": True, "account": info}
    except Exception as e:
        code = getattr(e, "code", "API_ERROR")
        msg = getattr(e, "message", str(e))
        if code == "NEED_CREDENTIAL":
            code = "INVALID"
        return {"ok": False, "code": code, "message": msg}


@router.get("/account")
def account(cloud: str):
    _require_cloud(cloud)
    try:
        return {"account": get_provider(cloud).account_info()}
    except Exception as e:
        code = getattr(e, "code", "API_ERROR")
        raise HTTPException(
            status_code=401 if code in ("NEED_CREDENTIAL", "CREDENTIAL_EXPIRED") else 502,
            detail={"code": code, "message": getattr(e, "message", str(e))},
        )
