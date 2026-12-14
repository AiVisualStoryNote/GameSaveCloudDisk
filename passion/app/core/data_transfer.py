"""全量项目数据导入导出：ZIP 打包（注册表 + 项目配置 + 备份历史快照）与覆盖式合并导入。

导出包结构：
    manifest.json                     应用标识与导出信息
    registry.json                     项目注册表（与 save_proj/registry.json 同构）
    plugins_state.json                v1.52.0：源机器插件安装状态（仅描述，不含插件文件）
    projects/<项目名>/project.json     项目完整配置（含两页签备份历史条目）
    projects/<项目名>/file_states.json 文件状态基线（如有）
    projects/<项目名>/备份历史/<快照>/  备份历史快照文件（如有）

安全与边界：
    - Cookie 密文/密钥（save_proj/data、Cookie 备份）出于安全不进导出包，导入后需重新配置；
    - v1.51.0 起插件独立成包并经网盘分发，导出包不含 `plugins/` 目录；
      plugins_state.json 只记录装过哪些插件供换机提示，导入时绝不据此伪写已安装状态；
    - 导入为覆盖式合并：同名项目整体覆盖、新项目追加，现有不冲突项目原样保留；
    - 解压逐条校验防 zip-slip（路径穿越），目标一律限制在 save_proj 内。
"""
import json
import shutil
import threading
import time
import traceback
import zipfile
from pathlib import Path, PurePosixPath
from typing import Callable, Optional

from .. import config
from . import project_store
from .credential_store import credential_store
from .downloader import favorites as downloader_favorites
from .downloader import store as downloader_store
from .downloader import tags as downloader_tags
from .project_store import ProjectError

APP_TAG = "GameSaveCloudDisk"
STAGING_DIR_NAME = "import_staging"
CREDENTIALS_FILE = "credentials.json"
DOWNLOADER_DIR_NAME = "下载器"
TAGS_FILE = "downloader_tags.json"
FAVORITES_FILE = "downloader_favorites.json"
MODE_DATA = "data"
MODE_FULL = "full"
MODE_LABELS = {MODE_DATA: "仅数据", MODE_FULL: "完整版"}
PLUGINS_STATE_FILE = "plugins_state.json"
PLUGINS_NOTE = (
    "插件（DLSS 5 / FFmpeg / 站点解析）自 v1.51.0 起独立打包并经网盘分享分发，"
    "文件不在导出包内；换机后请在左栏「插件安装 / 更新插件」重新安装。"
    "本文件仅记录源机器装过哪些插件供参考，导入时不会据此伪写已安装状态。"
)


class DataError(Exception):
    """导入导出业务错误（message 面向用户）。"""

    def __init__(self, message: str, status: int = 400, code: str = "DATA_ERROR"):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code


def _snapshot_root(name: str) -> Path:
    return project_store.save_proj_dir() / name / project_store.SNAP_DIR_NAME


def _plugin_state_payload() -> dict:
    """生成导出包里的插件状态描述（只有元数据，绝不含插件文件）。

    v1.50/v1.51 之后插件独立成包、走百度 / 夸克网盘分享，工具包只带清单；
    因此导出包不可能携带 plugins/ 目录（体积也不可接受）。若不记录，用户
    「整机归档迁移」后会发现 DLSS 5 / FFmpeg 等功能没跟过来却毫无线索。
    这里只做信息备份，导入端仅用于提示，不写回 plugins_installed.json。
    """
    state = {
        "kind": "plugins-state",
        "note": PLUGINS_NOTE,
        "source_app_version": "",
        "manifest_app_version": "",
        "manifest_generated": "",
        "installed": {},   # 由插件安装流程记录（可能含本地手工安装之外的插件）
        "local": {},       # 实际存在于 plugins/<id>/ 的插件
    }
    try:
        from . import version as version_core
        state["source_app_version"] = str(version_core.current().get("version") or "")
    except Exception:
        pass
    try:
        from . import plugin_install
        mf = plugin_install.expected_manifest()
        state["manifest_app_version"] = str(mf.get("app_version") or "")
        state["manifest_generated"] = str(mf.get("generated") or "")
        rec = plugin_install.installed_info()
        inst = rec.get("plugins") if isinstance(rec, dict) else {}
        if isinstance(inst, dict):
            for pid, val in inst.items():
                ver = val.get("version") if isinstance(val, dict) else val
                state["installed"][str(pid)] = str(ver or "")
        for pid, info in (plugin_install.local_plugins() or {}).items():
            info = info or {}
            state["local"][str(pid)] = {
                "name": str(info.get("name") or pid),
                "version": str(info.get("version") or ""),
            }
    except Exception:
        pass  # 插件模块异常不影响导出主流程
    return state


def _plugin_summary(state: dict) -> list:
    """把插件状态描述整理成前端预览用的列表 [{id,name,version}]。"""
    if not isinstance(state, dict):
        return []
    local = state.get("local") if isinstance(state.get("local"), dict) else {}
    installed = state.get("installed") if isinstance(state.get("installed"), dict) else {}
    ids = list(dict.fromkeys([*local.keys(), *installed.keys()]))
    out = []
    for pid in ids:
        li = local.get(pid) if isinstance(local.get(pid), dict) else {}
        iv = installed.get(pid)
        ver = li.get("version") or (iv.get("version") if isinstance(iv, dict) else iv) or ""
        out.append({
            "id": str(pid),
            "name": str(li.get("name") or pid),
            "version": str(ver or ""),
        })
    return out


def export_zip(dest_dir: str, mode: str = MODE_FULL,
               on_progress: Optional[Callable[[int, str], None]] = None) -> dict:
    """导出项目数据到目标目录。

    ``data``（仅数据）：排除备份历史与所有实际文件，只含项目配置、本地/网盘目录设置、
    网盘 Cookie、下载地址记录、下载平台凭证、标签与文件状态；
    ``full``（完整版）：在上述基础上额外包含备份历史快照、封面缓存等全部文件。
    """
    d = Path(dest_dir)
    if not d.is_dir():
        raise DataError(f"导出目录不存在或不是文件夹：{dest_dir}", status=404)
    mode = MODE_DATA if mode == MODE_DATA else MODE_FULL
    names = [n for n in project_store.ensure_registry() if project_store.exists(n)]
    if not names:
        raise DataError("当前没有任何可导出的项目")

    def report(pct: int, msg: str) -> None:
        if on_progress:
            on_progress(max(0, min(100, pct)), msg)

    # 先收集待打包条目，便于给出真实进度与日志（大文件也不再"卡住无反馈"）
    items: list[tuple[str, Optional[Path], Optional[str]]] = []
    seen: set[str] = set()

    def add(arc: str, src: Optional[Path] = None, payload: Optional[str] = None) -> None:
        if arc in seen:
            return
        seen.add(arc)
        items.append((arc, src, payload))

    manifest = {
        "app": APP_TAG,
        "kind": "data-export" if mode == MODE_DATA else "full-export",
        "mode": mode,
        "mode_label": MODE_LABELS[mode],
        "exported_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "projects": names,
        "credentials_included": True,
        "snapshots_included": mode == MODE_FULL,
        "plugins_included": False,
        "plugins_note": PLUGINS_NOTE,
        "note": (
            "仅数据导出：不含备份历史快照与任何实际文件，仅包含项目设置、Cookie、下载地址记录与下载凭证；"
            "请妥善保管导出文件，避免泄露"
            if mode == MODE_DATA else
            "完整导出：包含全部项目数据、备份历史快照与文件；请妥善保管导出文件，避免泄露"
        ),
    }
    add("manifest.json", payload=json.dumps(manifest, ensure_ascii=False, indent=2))
    add("registry.json", payload=json.dumps({"projects": names}, ensure_ascii=False, indent=2))
    add(CREDENTIALS_FILE, payload=json.dumps(credential_store.export_payload(), ensure_ascii=False, indent=2))
    tags_path = config.DATA_DIR / TAGS_FILE
    if tags_path.is_file():
        add(TAGS_FILE, src=tags_path)
    fav_path = downloader_favorites.favorite_file()
    if fav_path.is_file():
        add(FAVORITES_FILE, src=fav_path)
    # v1.52.0：插件独立分发后，导出包记录源机器装过哪些插件（仅描述，不含文件），
    # 便于换机导入时提示用户用「插件安装」重新装；两种导出模式都带。
    add(PLUGINS_STATE_FILE, payload=json.dumps(_plugin_state_payload(), ensure_ascii=False, indent=2))

    for name in names:
        base = project_store.save_proj_dir() / name
        if mode == MODE_FULL:
            # 完整版：整棵项目目录逐文件纳入（备份历史、封面缓存、其它附属文件一律不漏）
            for p in sorted(base.rglob("*")):
                if p.is_file():
                    add(f"projects/{name}/{p.relative_to(base).as_posix()}", src=p)
        else:
            add(f"projects/{name}/project.json", src=base / "project.json")
            states = base / "file_states.json"
            if states.is_file():
                add(f"projects/{name}/file_states.json", src=states)
        # 两种模式都要有：下载器设置 / URL 历史 / 下载记录 / 平台凭证（明文，导入时重新加密）
        for cloud in config.CLOUD_IDS:
            cdir = base / DOWNLOADER_DIR_NAME / cloud
            if not cdir.is_dir():
                continue
            try:
                payload = downloader_store.export_payload(name, cloud)
                add(
                    f"projects/{name}/{DOWNLOADER_DIR_NAME}/{cloud}/cookies.json",
                    payload=json.dumps(payload.get("cookies", {}), ensure_ascii=False, indent=2),
                )
            except Exception:
                pass  # 凭证导出失败不阻断整体导出
            for fn in ("settings.json", "url_history.json", "records.json"):
                f = cdir / fn
                if f.is_file():
                    add(f"projects/{name}/{DOWNLOADER_DIR_NAME}/{cloud}/{fn}", src=f)

    snap_files = sum(1 for arc, _s, _p in items if f"/{project_store.SNAP_DIR_NAME}/" in arc)
    suffix = "__仅数据" if mode == MODE_DATA else "__完整版"
    fname = f"{APP_TAG}_导出_{time.strftime('%Y%m%d_%H%M%S')}{suffix}.zip"
    out = d / fname
    total = max(1, len(items))
    report(0, f"准备导出 {len(names)} 个项目、{len(items)} 个条目…")
    try:
        with zipfile.ZipFile(
            out, "w", compression=zipfile.ZIP_DEFLATED,
            compresslevel=6 if mode == MODE_DATA else 3,
        ) as z:
            for idx, (arc, src, payload) in enumerate(items, 1):
                if payload is not None:
                    z.writestr(arc, payload)
                elif src is not None and src.is_file():
                    z.write(src, arc)
                if idx % 5 == 0 or idx == total:
                    report(int(idx / total * 96), f"正在打包（{idx}/{total}）：{arc}")
    except OSError as e:
        raise DataError(f"导出失败（目录不可写或磁盘异常）：{e}", status=500)
    report(100, "导出完成")
    return {
        "file": str(out),
        "file_name": fname,
        "mode": mode,
        "mode_label": MODE_LABELS[mode],
        "projects": len(names),
        "snapshot_files": snap_files,
        "bytes": out.stat().st_size,
    }


# ============ 异步导出任务（进度 / 日志轮询） ============

_export_jobs: dict[str, dict] = {}
_export_jobs_lock = threading.Lock()
_import_jobs: dict[str, dict] = {}
_import_jobs_lock = threading.Lock()


def start_export(dest_dir: str, mode: str) -> str:
    """启动后台导出任务，返回 job_id；前端轮询 export_status 获取进度与日志。"""
    with _export_jobs_lock:
        job_id = f"export_{int(time.time())}_{len(_export_jobs) + 1}"
        job = {
            "job_id": job_id, "status": "running", "progress": 0,
            "logs": [], "mode": MODE_DATA if mode == MODE_DATA else MODE_FULL,
            "file": "", "file_name": "", "projects": 0,
            "snapshot_files": 0, "bytes": 0, "error": "",
        }
        _export_jobs[job_id] = job

    def on_progress(pct: int, msg: str) -> None:
        with _export_jobs_lock:
            job["progress"] = pct
            job["logs"].append(f"[{time.strftime('%H:%M:%S')}] {msg}")
            del job["logs"][:-300]

    def worker() -> None:
        try:
            result = export_zip(dest_dir, job["mode"], on_progress)
            with _export_jobs_lock:
                job.update(result)
                job["status"] = "success"
                job["progress"] = 100
                job["logs"].append(
                    f"[{time.strftime('%H:%M:%S')}] 已生成 {result['file_name']}"
                    f"（{result['bytes']} 字节，{result['projects']} 个项目）"
                )
        except Exception as e:  # noqa: BLE001 - 任务线程必须落终态
            with _export_jobs_lock:
                job["status"] = "failed"
                job["error"] = getattr(e, "message", str(e))
                job["logs"].append(f"[{time.strftime('%H:%M:%S')}] 导出失败：{job['error']}")
                job["logs"].append(traceback.format_exc()[-400:])

    threading.Thread(target=worker, daemon=True, name="gscd-export").start()
    return job_id


def export_status(job_id: str) -> dict:
    with _export_jobs_lock:
        job = _export_jobs.get((job_id or "").strip())
        if not job:
            raise DataError("导出任务不存在或已结束", status=404)
        out = dict(job)
        out["logs"] = list(job["logs"])
        return out


# ============ 导入：两段式（预览 → 确认应用） ============

def _staging_dir() -> Path:
    p = config.DATA_DIR / STAGING_DIR_NAME
    p.mkdir(parents=True, exist_ok=True)
    return p


def _safe_target(dest_root: Path, rel_posix: str) -> Optional[Path]:
    """计算解压目标路径并防 zip-slip；越界返回 None。

    ZIP 条目名按 POSIX 约定用 ``/`` 分隔（导出端 arcname 即如此）。旧实现把
    ``/`` 强行换成 ``\\``，在 Windows 正确，但在 macOS / Linux 会把整条相对
    路径当成一个含反斜杠的文件名，导致导入后目录层级全乱。这里改为按
    PurePosixPath 拆段后逐段 join，Windows 上生成的仍是 ``a\\b``，行为不变。
    同时拒绝 ``\\`` 与绝对路径，避免不同平台对同一条目 interpret 不一致。
    """
    name = str(rel_posix or "")
    if not name or name.startswith(("/", "\\")) or "\\" in name:
        return None
    parts = PurePosixPath(name).parts
    if ".." in parts:
        return None
    target = dest_root.joinpath(*parts)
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
    if manifest.get("app") != APP_TAG or manifest.get("kind") not in ("data-export", "full-export"):
        raise DataError("导出包应用标识不匹配，请使用本程序导出的数据包")
    export_mode = MODE_DATA if manifest.get("kind") == "data-export" else MODE_FULL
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
    tags_payload = {}
    if TAGS_FILE in names:
        try:
            raw_tags = json.loads(z.read(TAGS_FILE).decode("utf-8"))
            if isinstance(raw_tags, dict):
                tags_payload = raw_tags
        except Exception:
            tags_payload = {}
    favorites_payload = {}
    if FAVORITES_FILE in names:
        try:
            raw_fav = json.loads(z.read(FAVORITES_FILE).decode("utf-8"))
            if isinstance(raw_fav, dict):
                favorites_payload = raw_fav
        except Exception:
            favorites_payload = {}
    # v1.52.0：旧导出包没有这个文件，缺失时返回空列表，保持向后兼容
    plugins_state = {}
    if PLUGINS_STATE_FILE in names:
        try:
            raw_plugins = json.loads(z.read(PLUGINS_STATE_FILE).decode("utf-8"))
            if isinstance(raw_plugins, dict):
                plugins_state = raw_plugins
        except Exception:
            plugins_state = {}  # 描述文件损坏不影响项目导入
    return {
        "manifest": manifest, "reg_names": reg_names, "project_names": project_names,
        "credentials": credentials, "export_mode": export_mode, "tags": tags_payload,
        "favorites": favorites_payload, "plugins": _plugin_summary(plugins_state),
        "plugins_note": str(plugins_state.get("note") or PLUGINS_NOTE),
    }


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
    tag_count = len((meta.get("tags") or {}).get("tags") or [])
    fav_count = len((meta.get("favorites") or {}).get("favorites") or [])
    return {
        "token": token,
        "file_name": filename,
        "exported_at": meta["manifest"].get("exported_at"),
        "mode": meta.get("export_mode", MODE_FULL),
        "mode_label": MODE_LABELS.get(meta.get("export_mode", MODE_FULL), "完整版"),
        "snapshots_included": bool(meta["manifest"].get("snapshots_included", True)),
        "projects": projects,
        "overwrite": conflicts,
        "new": fresh,
        "credentials": cred_preview,
        "tags": tag_count,
        "favorites": fav_count,
        "plugins": meta.get("plugins") or [],
        "plugins_note": meta.get("plugins_note") or PLUGINS_NOTE,
    }


def _merge_favorites(payload: dict) -> dict:
    """全局收藏夹合并导入（按 id 覆盖；别名冲突或数据损坏的条目跳过）。"""
    try:
        return downloader_favorites.import_merge(payload)
    except Exception:
        return {"added": 0, "overwritten": 0}


def _merge_tags(payload: dict) -> dict:
    """标签库合并导入（按 id 覆盖 + 标签绑定合并），两种导出模式均支持。"""
    if not isinstance(payload, dict) or not payload:
        return {"added": 0, "overwritten": 0}
    added = overwritten = 0
    try:
        with downloader_tags._LOCK:
            db = downloader_tags._load()
            by_id = {str(t.get("id") or ""): t for t in db.get("tags") or [] if isinstance(t, dict)}
            names = {str(t.get("name") or "").casefold() for t in db.get("tags") or [] if isinstance(t, dict)}
            for t in payload.get("tags") or []:
                if not isinstance(t, dict) or not t.get("id") or not t.get("name"):
                    continue
                tid, tname = str(t["id"]), str(t["name"])
                if tid in by_id:
                    by_id[tid].update(t)
                    overwritten += 1
                elif tname.casefold() not in names:
                    db.setdefault("tags", []).append(dict(t))
                    names.add(tname.casefold())
                    added += 1
            assignments = db.setdefault("assignments", {})
            for k, v in (payload.get("assignments") or {}).items():
                if isinstance(k, str):
                    assignments[k] = v
            downloader_tags._save(db)
    except Exception:
        return {"added": added, "overwritten": overwritten}
    return {"added": added, "overwritten": overwritten}


def apply_import(token: str,
                 on_progress: Optional[Callable[[int, str], None]] = None) -> dict:
    """按 token 应用暂存的导出包：覆盖式合并导入到 save_proj。

    ``on_progress(pct, msg)`` 供后台任务上报进度与日志（大包不再长时间无反馈）；
    不传时行为与旧版完全一致，``POST /data/import/apply`` 仍可直接同步调用。
    """
    def report(pct: int, msg: str) -> None:
        if on_progress:
            on_progress(max(0, min(100, pct)), msg)

    token = (token or "").strip()
    if not token or "/" in token or "\\" in token or ".." in token:
        raise DataError("导入凭证不合法")
    staged = _staging_dir() / f"{token}.zip"
    if not staged.exists():
        raise DataError("导入会话已过期，请重新选择导出包", status=404)
    try:
        size_mb = staged.stat().st_size / (1024 * 1024)
        report(2, f"开始导入导出包（{size_mb:.1f} MB），正在读取清单…")
        with zipfile.ZipFile(staged) as z:
            infos = z.infolist()
            meta = _read_zip_meta(z)
            names = meta["project_names"]
            report(8, f"清单读取完成：共 {len(names)} 个项目、{len(infos)} 个条目")
            sp_root = project_store.save_proj_dir()
            reg = project_store.ensure_registry()
            imported = overwritten = 0
            total = max(1, len(names))
            dl_prefix = f"{DOWNLOADER_DIR_NAME}/"
            for pi, n in enumerate(names):
                base = 8 + int(80 * pi / total)
                span = max(1, int(80 * (pi + 1) / total) - int(80 * pi / total))
                report(base, f"[{pi + 1}/{len(names)}] 导入项目「{n}」…")
                prefix = _proj_prefix(n)
                # 1) 项目配置：读出 project.json → 调度运行态复位为停止 → 原子写回
                try:
                    pdata = json.loads(z.read(f"{prefix}project.json").decode("utf-8"))
                except Exception:
                    report(base + span, f"[{pi + 1}/{len(names)}] 项目「{n}」配置损坏，已跳过")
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
                #    先收集条目，便于按文件数细分进度，大包也能持续看到日志。
                entries = [
                    info for info in infos
                    if not info.is_dir() and info.filename.startswith(prefix)
                    and info.filename[len(prefix):] not in ("project.json", "")
                ]
                for k, info in enumerate(entries):
                    rel = info.filename[len(prefix):]
                    # 下载器凭证明文 JSON：按本机密钥重新加密落盘（合并导入），不落明文
                    if rel.startswith(dl_prefix) and rel.endswith("cookies.json"):
                        parts = rel[len(dl_prefix):].split("/")
                        if len(parts) == 2 and parts[0] in config.CLOUD_IDS:
                            try:
                                db = json.loads(z.read(info).decode("utf-8"))
                                downloader_store.import_payload(n, parts[0], {"cookies": db})
                            except Exception:
                                pass  # 下载器数据损坏不阻断项目导入
                    else:
                        target = _safe_target(pdir, rel)
                        if target is None:
                            continue  # 越界条目跳过
                        target.parent.mkdir(parents=True, exist_ok=True)
                        with z.open(info) as src, open(target, "wb") as dst:
                            shutil.copyfileobj(src, dst)
                    if len(entries) >= 20 and (k + 1) % 20 == 0:
                        report(base + int(span * (k + 1) / len(entries)),
                               f"  「{n}」已处理 {k + 1}/{len(entries)} 个文件…")
                imported += 1
                if n in reg:
                    overwritten += 1
                else:
                    reg.append(n)
                report(base + span,
                       f"[{pi + 1}/{len(names)}] 项目「{n}」完成（{len(entries)} 个文件）")
            # 3) 注册表合并保存（现有不冲突项目保持原样）
            report(89, "保存项目注册表、合并网盘 Cookie 与平台凭证…")
            project_store._save_registry(reg)
            cred_result = credential_store.merge_payload(meta.get("credentials") or {})
            # 4) 标签库（含记录绑定）与全局收藏夹合并导入
            report(95, "合并标签库、播放列表绑定与全局收藏夹…")
            tags_result = _merge_tags(meta.get("tags") or {})
            favorites_result = _merge_favorites(meta.get("favorites") or {})
            report(99, "导入已写入完成，正在收尾…")
    finally:
        staged.unlink(missing_ok=True)
    return {
        "imported": imported,
        "overwritten": overwritten,
        "added": imported - overwritten,
        "mode": meta.get("export_mode", MODE_FULL),
        "cookies": cred_result,
        "tags": tags_result,
        "favorites": favorites_result,
        "plugins": meta.get("plugins") or [],
    }


def start_import(token: str) -> str:
    """启动后台导入任务，返回 job_id；前端轮询 import_status 获取进度与日志。

    与导出任务对称：确认导入后立刻返回，前端打开进度对话框轮询，避免大包
    在同步请求期间界面长时间无任何反馈。
    """
    token = (token or "").strip()
    if not token or "/" in token or "\\" in token or ".." in token:
        raise DataError("导入凭证不合法")
    staged = _staging_dir() / f"{token}.zip"
    if not staged.exists():
        raise DataError("导入会话已过期，请重新选择导出包", status=404)
    with _import_jobs_lock:
        job_id = f"import_{int(time.time())}_{len(_import_jobs) + 1}"
        job = {
            "job_id": job_id, "status": "running", "progress": 0,
            "logs": [], "error": "", "result": {},
            "file_name": staged.name, "mode": "",
        }
        _import_jobs[job_id] = job

    def on_progress(pct: int, msg: str) -> None:
        with _import_jobs_lock:
            job["progress"] = pct
            job["logs"].append(f"[{time.strftime('%H:%M:%S')}] {msg}")
            del job["logs"][:-300]

    def worker() -> None:
        try:
            result = apply_import(token, on_progress)
            with _import_jobs_lock:
                job["result"] = result
                job["mode"] = result.get("mode", "")
                job["status"] = "success"
                job["progress"] = 100
                job["logs"].append(
                    f"[{time.strftime('%H:%M:%S')}] 导入完成：新增 {result['added']} 个、"
                    f"覆盖 {result['overwritten']} 个项目"
                )
        except Exception as e:  # noqa: BLE001 - 任务线程必须落终态
            with _import_jobs_lock:
                job["status"] = "failed"
                job["error"] = getattr(e, "message", str(e))
                job["logs"].append(f"[{time.strftime('%H:%M:%S')}] 导入失败：{job['error']}")
                job["logs"].append(traceback.format_exc()[-400:])

    threading.Thread(target=worker, daemon=True, name="gscd-import").start()
    return job_id


def import_status(job_id: str) -> dict:
    with _import_jobs_lock:
        job = _import_jobs.get((job_id or "").strip())
        if not job:
            raise DataError("导入任务不存在或已结束", status=404)
        out = dict(job)
        out["logs"] = list(job["logs"])
        return out


def cleanup_staging(max_age_hours: float = 24) -> None:
    """清理过期暂存包（尽力而为，供启动时调用）。"""
    try:
        cutoff = time.time() - max_age_hours * 3600
        for f in _staging_dir().glob("*.zip"):
            if f.stat().st_mtime < cutoff:
                f.unlink(missing_ok=True)
    except Exception:
        pass
