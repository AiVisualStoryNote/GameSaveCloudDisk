"""项目 CRUD 与配置更新 API（含跨网盘目录同步、一致性检查）。"""
import subprocess
from pathlib import Path

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from .. import config
from ..core import project_store
from ..core import version as version_store
from ..core.project_store import ProjectError
from ..core.registry import get_provider
from ..core.scheduler import scheduler
from ..providers.base import ProviderError

router = APIRouter(tags=["projects"])


class ProjectCreate(BaseModel):
    name: str  # 备份方式固定为覆盖上传，不再提供模式选择


class CloudPatch(BaseModel):
    enabled: bool | None = None
    credential_alias: str | None = None
    target_dir: str | None = None
    target_dir_label: str | None = None  # Pydantic 未声明的字段会被静默丢弃，必须显式声明
    mode: str | None = None
    interval: str | None = None
    skip_existing: bool | None = None  # v1.39.0：跳过已有同名文件（Pydantic 未声明字段会被静默丢弃）
    backup_mode: str | None = None  # v1.41.0：备份模式 mirror=强制一致 / fill=填补（Pydantic 未声明字段会被静默丢弃）


class ConfigPatch(BaseModel):
    sync_path: str | None = None
    is_file: bool | None = None
    rename_conflict: bool = False  # 时间戳文件夹同名冲突时，用户确认改名后重试
    cloud: str | None = None
    cloud_patch: CloudPatch | None = None


class CloudSyncTarget(BaseModel):
    cloud: str  # 源页签（把该页签的备份目标目录同步到另一个网盘）
    target_cloud: str | None = None  # 目标网盘；不传时取第一个非源网盘


class StarPatch(BaseModel):
    starred: bool  # True 收藏置顶 / False 取消收藏


class OrderPatch(BaseModel):
    starred: list[str] = []   # 收藏组项目名顺序（前端全量传回）
    normal: list[str] = []    # 普通组项目名顺序（前端全量传回）


def http_err(e: Exception):
    raise HTTPException(
        status_code=getattr(e, "status", 400),
        detail={"code": getattr(e, "code", "PROJECT_ERROR"), "message": getattr(e, "message", str(e))},
    )


def _provider_err(e: ProviderError):
    raise HTTPException(
        status_code=502,
        detail={"code": getattr(e, "code", "API_ERROR"), "message": getattr(e, "message", str(e))},
    )


@router.get("/version")
def get_version():
    """当前工程版本（.versions 下最新版本配置文件的内容）。"""
    return version_store.current()


@router.get("/projects")
def list_projects():
    return {"projects": project_store.list_projects()}


@router.post("/projects")
def create_project(body: ProjectCreate):
    try:
        return {"project": project_store.create(body.name)}
    except ProjectError as e:
        http_err(e)


@router.patch("/projects/{name}/star")
def set_project_star(name: str, body: StarPatch):
    """收藏/取消收藏项目：收藏时排到收藏组末尾，取消时排到普通组末尾。"""
    try:
        return {"project": project_store.set_starred(name, body.starred)}
    except ProjectError as e:
        http_err(e)


@router.post("/projects/order")
def reorder_projects(body: OrderPatch):
    """持久化两组（收藏组/普通组）的拖拽排序结果，各组内 1..n 重编号。"""
    try:
        project_store.reorder(body.starred, body.normal)
        return {"projects": project_store.list_projects()}
    except ProjectError as e:
        http_err(e)


@router.delete("/projects/{name}")
def delete_project(name: str):
    try:
        scheduler.stop_for_project(name)
        project_store.delete(name)
        return {"ok": True}
    except ProjectError as e:
        http_err(e)


@router.get("/projects/{name}")
def get_project(name: str):
    try:
        data = project_store.load(name)
        # 仅响应附加（不落盘）：本地备份快照汇总，供备份历史区提示条展示
        data["snapshot_summary"] = project_store.snapshots_summary(name)
        return {"project": data}
    except ProjectError as e:
        http_err(e)


@router.patch("/projects/{name}/config")
def patch_config(name: str, body: ConfigPatch):
    try:
        if body.sync_path is not None:
            # 冲突检测：同步目录下 .GameSaveCloudDisk 被文件占用 → 409，待前端确认改名后重试
            project_store.set_sync_path(name, body.sync_path, bool(body.is_file), body.rename_conflict)
            result = {"project": project_store.load(name)}
        else:
            data = project_store.load(name)
            if body.is_file is not None:
                data["is_file"] = body.is_file
            project_store.save(name, data)
            result = {"project": project_store.load(name)}
        if body.cloud and body.cloud_patch:
            patch = {k: v for k, v in body.cloud_patch.model_dump().items() if v is not None}
            cfg = project_store.update_cloud_cfg(name, body.cloud, patch)
            # 关闭定时开关 → 联动停止调度任务
            if patch.get("enabled") is False:
                scheduler.on_enabled_changed(name, body.cloud, False)
            result["cloud_cfg"] = cfg
        return result
    except ProjectError as e:
        http_err(e)


@router.post("/projects/{name}/file-states/refresh")
def refresh_file_states(name: str):
    """手动刷新文件状态：扫描同步目录并与基线比对，有变化则刷新一致性时间戳。

    （备份流程第一步也会自动执行同一扫描，独立自动刷新线程已移除。）
    """
    try:
        return project_store.scan_file_states(name)
    except ProjectError as e:
        http_err(e)


@router.post("/projects/{name}/open-dir")
def open_sync_dir(name: str):
    """用 Windows 资源管理器打开/定位当前项目的同步目录。

    目录项目：直接打开该目录；单文件项目：/select 定位到文件所在目录并选中文件。
    explorer 返回码恒为 1，不作为成败依据；Popen 非阻塞，不拖慢接口响应。
    """
    try:
        data = project_store.load(name)
        path = data.get("sync_path")
        if not path:
            raise ProjectError("尚未设置同步目录，请先选择同步目录")
        p = Path(path)
        if not p.exists():
            raise ProjectError("同步目录不存在（可能已被移动、重命名或删除）")
        if p.is_file():
            subprocess.Popen(f'explorer /select,"{p}"')
        else:
            subprocess.Popen(["explorer", str(p)])
        return {"ok": True}
    except ProjectError as e:
        http_err(e)


@router.post("/projects/{name}/cloud-sync-target")
def cloud_sync_target(name: str, body: CloudSyncTarget):
    """把当前页签的备份目标目录结构同步到另一个网盘：

    按显示路径逐级检查，已存在同名文件夹则复用（不做任何改动），缺失则自动新建；
    完成后自动把目标网盘页签的备份目标设置为该目录。三网盘下可由前端指定 target_cloud。
    """
    try:
        data = project_store.load(name)
        src = data["clouds"].get(body.cloud)
        if not src:
            raise ProjectError(f"未知网盘 {body.cloud}")
        target = (body.target_cloud or "").strip()
        if target and target != body.cloud and target in config.CLOUD_IDS:
            other = target
        else:
            other = next((c for c in config.CLOUD_IDS if c != body.cloud), None)
        if not other:
            raise ProjectError("没有可同步的其他网盘")
        other_name = config.CLOUD_NAMES.get(other, other)
        src_label = (src.get("target_dir_label") or "").strip()
        if not src_label and body.cloud == "baidu" and src.get("target_dir"):
            src_label = src["target_dir"]  # 百度路径可直接作为显示路径回退
        if not src_label:
            raise ProjectError("当前页签备份目标缺少显示名称，请先重新浏览选择一次备份目标目录")
        if src_label == "网盘根目录":
            raise ProjectError("备份目标为网盘根目录，无法同步目录结构")

        other_cfg = data["clouds"][other]
        if other_cfg.get("target_dir_label") == src_label and other_cfg.get("target_dir"):
            return {
                "cloud": other,
                "other_name": other_name,
                "target_dir": other_cfg["target_dir"],
                "target_dir_label": src_label,
                "created": [],
                "already": True,
            }
        try:
            provider = get_provider(other, other_cfg.get("credential_alias"))
            handle, created = _ensure_remote_path(provider, src_label)
        except ProviderError as e:
            _provider_err(e)
        cfg = project_store.update_cloud_cfg(
            name, other, {"target_dir": handle, "target_dir_label": src_label}
        )
        return {
            "cloud": other,
            "other_name": other_name,
            "target_dir": handle,
            "target_dir_label": src_label,
            "created": created,
            "already": False,
            "cloud_cfg": cfg,
        }
    except ProjectError as e:
        http_err(e)


def _ensure_remote_path(provider, path: str):
    """在网盘上按路径逐级确保目录存在（同名复用、缺失新建）。返回 (handle, created 段列表)。"""
    parts = [p for p in path.split("/") if p]
    root = getattr(provider, "root_handle", None)
    cur = root if root is not None else ("/" if provider.cloud == "baidu" else "0")
    created = []
    for part in parts:
        found = None
        for n in provider.list_dir(cur):
            if n["name"] == part and n["is_dir"]:
                found = n["id"]
                break
        if found is None:
            created.append(part)
            cur = provider.mkdir(cur, part)
        else:
            cur = found
    return cur, created


@router.get("/projects/{name}/consistency")
def consistency(name: str, cloud: str):
    """校验本地与云端一致性时间戳（TST_ 文件名相同即一致）。"""
    try:
        data = project_store.load(name)
        cfg = data["clouds"].get(cloud)
        if not cfg:
            raise ProjectError(f"未知网盘 {cloud}")
        out = {
            "cloud": cloud,
            "local_stamp": None,
            "cloud_stamp": None,
            "consistent": None,
            "reason": "",
        }
        sp = data.get("sync_path")
        if not sp or data.get("is_file") or not Path(sp).is_dir():
            out["reason"] = "同步目录不存在或为单个文件，无法校验时间戳"
            return out
        out["local_stamp"] = project_store.local_stamp(sp)
        td = cfg.get("target_dir")
        if td is None:
            out["reason"] = "尚未设置该网盘的备份目标目录"
            return out
        try:
            provider = get_provider(cloud, cfg.get("credential_alias"))
            stamp_handle = None
            for n in provider.list_dir(td):
                if n["name"] == project_store.STAMP_DIR_NAME and n["is_dir"]:
                    stamp_handle = n["id"]
                    break
            if stamp_handle is None:
                out["reason"] = "云端备份目标内无时间戳记录（尚未用当前版本备份过）"
                return out
            names = [
                n["name"]
                for n in provider.list_dir(stamp_handle)
                if n["name"].startswith(project_store.STAMP_FILE_PREFIX)
            ]
            out["cloud_stamp"] = max(names) if names else None
            if not out["cloud_stamp"]:
                out["reason"] = "云端时间戳文件夹为空"
            elif out["local_stamp"] is None:
                out["reason"] = "本地无时间戳记录"
            else:
                out["consistent"] = out["local_stamp"] == out["cloud_stamp"]
                if not out["consistent"]:
                    out["reason"] = "本地与云端时间戳不一致"
        except ProviderError as e:
            _provider_err(e)
        return out
    except ProjectError as e:
        http_err(e)
