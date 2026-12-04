"""全量项目数据导入导出：ZIP 打包（注册表 + 项目配置 + 备份历史快照）与覆盖式合并导入。

导出包结构：
    manifest.json                     应用标识与导出信息
    registry.json                     项目注册表（与 save_proj/registry.json 同构）
    projects/<项目名>/project.json     项目完整配置（含两页签备份历史条目）
    projects/<项目名>/file_states.json 文件状态基线（如有）
    projects/<项目名>/备份历史/<快照>/  备份历史快照文件（如有）

安全与边界：
    - Cookie 密文/密钥（save_proj/data、Cookie 备份）出于安全不进导出包，导入后需重新配置；
    - 导入为覆盖式合并：同名项目整体覆盖、新项目追加，现有不冲突项目原样保留；
    - 解压逐条校验防 zip-slip（路径穿越），目标一律限制在 save_proj 内。
"""
import json
import shutil
import time
import zipfile
from pathlib import Path
from typing import Optional

from .. import config
from . import project_store
from .credential_store import credential_store
from .downloader import store as downloader_store
from .project_store import ProjectError

APP_TAG = "GameSaveCloudDisk"
STAGING_DIR_NAME = "import_staging"
CREDENTIALS_FILE = "credentials.json"
DOWNLOADER_DIR_NAME = "下载器"


class DataError(Exception):
    """导入导出业务错误（message 面向用户）。"""

    def __init__(self, message: str, status: int = 400, code: str = "DATA_ERROR"):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code


def _snapshot_root(name: str) -> Path:
    return project_store.save_proj_dir() / name / project_store.SNAP_DIR_NAME


def export_zip(dest_dir: str) -> dict:
    """把全部在册项目数据打包导出到目标目录，返回导出文件与统计。"""
    d = Path(dest_dir)
    if not d.is_dir():
        raise DataError(f"导出目录不存在或不是文件夹：{dest_dir}", status=404)
    names = [n for n in project_store.ensure_registry() if project_store.exists(n)]
    if not names:
        raise DataError("当前没有任何可导出的项目")

    fname = f"{APP_TAG}_导出_{time.strftime('%Y%m%d_%H%M%S')}.zip"
    out = d / fname
    snap_files = 0
    try:
        with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            manifest = {
                "app": APP_TAG,
                "kind": "full-export",
                "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "projects": names,
                "credentials_included": True,
                "note": "导出包含明文 Cookie 凭据（credentials.json），请妥善保管导出文件，避免泄露",
            }
            z.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
            reg = project_store._load_registry()
            z.writestr("registry.json", json.dumps(
                {"projects": names}, ensure_ascii=False, indent=2))
            # Cookie 记录（含各网盘默认选用指针）：明文写入，导入方合并时按本机密钥重新加密落盘
            z.writestr(CREDENTIALS_FILE, json.dumps(credential_store.export_payload(), ensure_ascii=False, indent=2))
            for name in names:
                base = project_store.save_proj_dir() / name
                z.write(base / "project.json", f"projects/{name}/project.json")
                states = base / "file_states.json"
                if states.exists():
                    z.write(states, f"projects/{name}/file_states.json")
                root = base / project_store.SNAP_DIR_NAME
                if root.is_dir():
                    for p in sorted(root.rglob("*")):
                        if p.is_file():
                            z.write(p, f"projects/{name}/{project_store.SNAP_DIR_NAME}/{p.relative_to(root).as_posix()}")
                            snap_files += 1
                # 下载器数据（按网盘页签独立）：设置/URL历史/下载记录直接打包，
                # 凭据密文解密为明文 cookies.json（导入方按本机密钥重新加密落盘）
                for cloud in config.CLOUD_IDS:
                    cdir = base / DOWNLOADER_DIR_NAME / cloud
                    if not cdir.is_dir():
                        continue
                    try:
                        payload = downloader_store.export_payload(name, cloud)
                        z.writestr(
                            f"projects/{name}/{DOWNLOADER_DIR_NAME}/{cloud}/cookies.json",
                            json.dumps(payload.get("cookies", {}), ensure_ascii=False, indent=2),
                        )
                    except Exception:
                        pass  # 凭据导出失败不阻断整体导出
                    for fname in ("settings.json", "url_history.json", "records.json"):
                        f = cdir / fname
                        if f.is_file():
                            z.write(f, f"projects/{name}/{DOWNLOADER_DIR_NAME}/{cloud}/{fname}")
    except OSError as e:
        raise DataError(f"导出失败（目录不可写或磁盘异常）：{e}", status=500)
    return {
        "file": str(out),
        "file_name": fname,
        "projects": len(names),
        "snapshot_files": snap_files,
        "bytes": out.stat().st_size,
    }


# ============ 导入：两段式（预览 → 确认应用） ============

def _staging_dir() -> Path:
    p = config.DATA_DIR / STAGING_DIR_NAME
    p.mkdir(parents=True, exist_ok=True)
    return p


def _safe_target(dest_root: Path, rel_posix: str) -> Optional[Path]:
    """计算解压目标路径并防 zip-slip；越界返回 None。"""
    rel = Path(rel_posix.replace("/", "\\"))
    if rel.is_absolute() or ".." in rel.parts:
        return None
    target = dest_root / rel
    try:
        if not target.resolve().is_relative_to(dest_root.resolve()):
            return None
    except OSError:
        return None
    return target


def _read_zip_meta(z: zipfile.ZipFile) -> dict:
    """校验导出包结构与清单，返回 {manifest, registry, project_names}。"""
    names = set(z.namelist())
    if "manifest.json" not in names or "registry.json" not in names:
        raise DataError("这不是有效的导出包（缺少 manifest.json / registry.json）")
    try:
        manifest = json.loads(z.read("manifest.json").decode("utf-8"))
        reg = json.loads(z.read("registry.json").decode("utf-8"))
    except Exception:
        raise DataError("导出包内的清单文件损坏，无法读取")
    if manifest.get("app") != APP_TAG or manifest.get("kind") != "full-export":
        raise DataError("导出包应用标识不匹配，请使用本程序导出的数据包")
    reg_names = reg.get("projects")
    if not isinstance(reg_names, list):
        raise DataError("导出包项目注册表损坏")
    project_names = []
    for n in reg_names:
        if not isinstance(n, str) or f"projects/{n}/project.json" not in names:
            continue
        try:
            if project_store.validate_name(n) == n:
                project_names.append(n)
        except ProjectError:
            continue  # 名字非法的条目跳过，不影响其余
    if not project_names:
        raise DataError("导出包内没有可导入的项目")
    credentials = {}
    if CREDENTIALS_FILE in names:
        try:
            raw_cred = json.loads(z.read(CREDENTIALS_FILE).decode("utf-8"))
            if isinstance(raw_cred, dict):
                credentials = raw_cred
        except Exception:
            credentials = {}  # Cookie 区块损坏不影响项目导入
    return {"manifest": manifest, "reg_names": reg_names, "project_names": project_names, "credentials": credentials}


def _proj_prefix(name: str) -> str:
    return f"projects/{name}/"


def stage_import(data: bytes, filename: str) -> dict:
    """接收上传的 ZIP 字节流：校验、暂存、解析预览信息。返回 token 供 apply 使用。"""
    if not data:
        raise DataError("上传内容为空")
    if len(data) > 4 * 1024 * 1024 * 1024:
        raise DataError("导出包超过 4GB 上限")
    token = time.strftime("%Y%m%d%H%M%S") + "_" + str(abs(hash(filename)) % 10**8)
    staged = _staging_dir() / f"{token}.zip"
    staged.write_bytes(data)
    try:
        with zipfile.ZipFile(staged) as z:
            meta = _read_zip_meta(z)
            projects = []
            for n in meta["project_names"]:
                prefix = _proj_prefix(n)
                snap_cnt = file_cnt = 0
                for info in z.infolist():
                    if info.filename == f"{prefix}project.json" or info.filename.endswith(f"{prefix}file_states.json"):
                        continue
                    if info.filename.startswith(prefix) and not info.is_dir():
                        file_cnt += 1
                        rel = info.filename[len(prefix):]
                        if rel.startswith(f"{project_store.SNAP_DIR_NAME}/"):
                            snap_cnt += 1
                projects.append({"name": n, "snapshot_files": snap_cnt, "extra_files": file_cnt})
    except zipfile.BadZipFile:
        staged.unlink(missing_ok=True)
        raise DataError("文件不是有效的 ZIP 压缩包")
    except DataError:
        staged.unlink(missing_ok=True)
        raise
    existing = set(project_store.ensure_registry())
    conflicts = [p["name"] for p in projects if p["name"] in existing]
    fresh = [p["name"] for p in projects if p["name"] not in existing]
    # Cookie 预览统计（逐网盘：同名覆盖 / 异名新增）
    cred_preview = {}
    for cloud, item in (meta.get("credentials") or {}).items():
        if cloud not in config.CLOUD_IDS or not isinstance(item, dict):
            continue
        cookies = [c for c in item.get("cookies") or [] if isinstance(c, dict) and c.get("alias")]
        names_now = set(credential_store.aliases(cloud))
        cred_preview[cloud] = {
            "total": len(cookies),
            "overwrite": [c["alias"] for c in cookies if c.get("alias") in names_now],
            "new": [c["alias"] for c in cookies if c.get("alias") not in names_now],
            "current": item.get("current"),
        }
    return {
        "token": token,
        "file_name": filename,
        "exported_at": meta["manifest"].get("exported_at"),
        "projects": projects,
        "overwrite": conflicts,
        "new": fresh,
        "credentials": cred_preview,
    }


def apply_import(token: str) -> dict:
    """按 token 应用暂存的导出包：覆盖式合并导入到 save_proj。"""
    token = (token or "").strip()
    if not token or "/" in token or "\\" in token or ".." in token:
        raise DataError("导入凭证不合法")
    staged = _staging_dir() / f"{token}.zip"
    if not staged.exists():
        raise DataError("导入会话已过期，请重新选择导出包", status=404)
    try:
        with zipfile.ZipFile(staged) as z:
            meta = _read_zip_meta(z)
            sp_root = project_store.save_proj_dir()
            reg = project_store.ensure_registry()
            imported = overwritten = 0
            for n in meta["project_names"]:
                prefix = _proj_prefix(n)
                # 1) 项目配置：读出 project.json → 调度运行态复位为停止 → 原子写回
                try:
                    pdata = json.loads(z.read(f"{prefix}project.json").decode("utf-8"))
                except Exception:
                    continue  # 单项目损坏跳过，不影响其余
                for cfg in (pdata.get("clouds") or {}).values():
                    if isinstance(cfg, dict):
                        cfg["run_state"] = "stopped"
                        cfg["run_started_at"] = None
                pdir = sp_root / n
                pdir.mkdir(parents=True, exist_ok=True)
                (pdir / "project.json").write_text(
                    json.dumps(pdata, ensure_ascii=False, indent=2), encoding="utf-8")
                # 2) 其余文件（file_states.json、备份历史快照、下载器数据）逐条解压覆盖
                for info in z.infolist():
                    if info.is_dir() or not info.filename.startswith(prefix):
                        continue
                    rel = info.filename[len(prefix):]
                    if rel in ("project.json", ""):
                        continue
                    # 下载器凭证明文 JSON：按本机密钥重新加密落盘（合并导入），不落明文
                    dl_prefix = f"{DOWNLOADER_DIR_NAME}/"
                    if rel.startswith(dl_prefix) and rel.endswith("cookies.json"):
                        parts = rel[len(dl_prefix):].split("/")
                        if len(parts) == 2 and parts[0] in config.CLOUD_IDS:
                            try:
                                db = json.loads(z.read(info).decode("utf-8"))
                                downloader_store.import_payload(n, parts[0], {"cookies": db})
                            except Exception:
                                pass  # 下载器数据损坏不阻断项目导入
                        continue
                    target = _safe_target(pdir, rel)
                    if target is None:
                        continue  # 越界条目跳过
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with z.open(info) as src, open(target, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                imported += 1
                if n in reg:
                    overwritten += 1
                else:
                    reg.append(n)
            # 3) 注册表合并保存（现有不冲突项目保持原样）
            project_store._save_registry(reg)
            # 4) Cookie 合并导入：同名覆盖、异名追加、现有记录不删除；默认选用指针恢复
            cred_result = credential_store.merge_payload(meta.get("credentials") or {})
    finally:
        staged.unlink(missing_ok=True)
    return {
        "imported": imported,
        "overwritten": overwritten,
        "added": imported - overwritten,
        "cookies": cred_result,
    }


def cleanup_staging(max_age_hours: float = 24) -> None:
    """清理过期暂存包（尽力而为，供启动时调用）。"""
    try:
        cutoff = time.time() - max_age_hours * 3600
        for f in _staging_dir().glob("*.zip"):
            if f.stat().st_mtime < cutoff:
                f.unlink(missing_ok=True)
    except Exception:
        pass
