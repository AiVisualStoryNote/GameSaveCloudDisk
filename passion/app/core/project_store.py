"""项目存储：save_proj 目录的读写、唯一名校验、原子持久化。"""
import json
import os
import re
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Optional

from .. import config

_LOCK = threading.RLock()

# Windows 文件名非法字符
_ILLEGAL = re.compile(r'[\\/:*?"<>|\r\n\t]')


class ProjectError(Exception):
    """项目操作业务错误（message 面向用户）。"""

    def __init__(self, message: str, status: int = 400, code: str = "PROJECT_ERROR"):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code


# 一致性时间戳机制：同步目录下的隐藏文件夹与时间戳文件命名约定
STAMP_DIR_NAME = ".GameSaveCloudDisk"
STAMP_FILE_PREFIX = "TST_"


def _cloud_default() -> dict:
    return {
        "enabled": False,
        "credential_alias": None,
        "target_dir": None,
        "target_dir_label": None,
        "mode": "overwrite",  # 仅覆盖模式（历史遗留字段，旧项目可能为 append，执行时一律按覆盖处理）
        "skip_existing": False,  # v1.39.0：跳过已有同名文件（默认关闭，用户手动开启）
        "backup_mode": "mirror",  # v1.41.0：备份模式 mirror=强制一致（默认）/ fill=填补（保留云端已有）
        "interval": "05:00",
        "run_state": "stopped",
        "run_started_at": None,
        "last_backup_at": None,
        "last_backup_status": None,
        "history": [],
    }


def _default_project(name: str) -> dict:
    return {
        "name": name,
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "sync_path": None,
        "is_file": False,
        "starred": False,   # 收藏置顶：True 时项目固定在列表顶部收藏组
        "sort_no": 0,       # 组内排序号：同组内 1..n，与 starred 共同决定列表顺序
        "clouds": {cid: _cloud_default() for cid in config.CLOUD_IDS},
    }


def validate_name(name: str) -> str:
    """校验项目名合法性，返回 trim 后名称。"""
    name = (name or "").strip()
    if not name:
        raise ProjectError("项目名称不能为空")
    if len(name) > 64:
        raise ProjectError("项目名称长度不能超过 64 个字符")
    if _ILLEGAL.search(name):
        raise ProjectError("项目名称不能包含 \\ / : * ? \" < > | 等字符")
    if name in (".", ".."):
        raise ProjectError("项目名称不合法")
    return name


def save_proj_dir() -> Path:
    config.ensure_dirs()
    return config.SAVE_PROJ_DIR


def _proj_file(name: str) -> Path:
    return save_proj_dir() / name / "project.json"


def project_path(name: str) -> Path:
    """项目文件夹路径（校验必须存在）。"""
    p = save_proj_dir() / name
    if not (p / "project.json").exists():
        raise ProjectError(f"项目 {name} 不存在", status=404)
    return p


# 项目注册表：save_proj/registry.json 登记合法项目名，项目列表只列出登记在册的文件夹，
# 用户在 save_proj 下放置的其他数据（如 Cookie 备份）不会被误认为项目
REGISTRY_NAME = "registry.json"


def _registry_file() -> Path:
    return save_proj_dir() / REGISTRY_NAME


def _load_registry() -> Optional[list]:
    """读注册表项目名列表；文件缺失返回 None（未初始化），损坏返回 []。"""
    f = _registry_file()
    if not f.exists():
        return None
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
        names = data.get("projects")
        return names if isinstance(names, list) else []
    except Exception:
        return []


def _save_registry(names: list) -> None:
    _write(_registry_file(), {
        "comment": "项目注册表：项目列表只列出登记在此的文件夹；本文件与各项目数据均属用户数据，随 save_proj 整体被 .gitignore 忽略",
        "projects": names,
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    })


def ensure_registry() -> list:
    """确保注册表就绪；缺失（首次使用/旧版本升级）时扫描 save_proj 一级子目录自愈收编。"""
    with _LOCK:
        names = _load_registry()
        if names is not None:
            return names
        found = []
        config.ensure_dirs()
        for d in sorted(config.SAVE_PROJ_DIR.iterdir()):
            if d.is_dir() and (d / "project.json").exists():
                found.append(d.name)
        _save_registry(found)
        return found


def _registry_add(name: str) -> None:
    with _LOCK:
        names = ensure_registry()
        if name not in names:
            names.append(name)
            _save_registry(names)


def _registry_remove(name: str) -> None:
    with _LOCK:
        names = ensure_registry()
        if name in names:
            names.remove(name)
            _save_registry(names)


def list_projects() -> list[dict]:
    with _LOCK:
        result = []
        for name in ensure_registry():
            f = _proj_file(name)
            if not f.exists():
                continue  # 已登记但数据目录丢失：跳过，不影响其余项目
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
            except Exception:
                continue
            # 旧版本数据无收藏字段：仅内存补默认值（不落盘），首次 star/order 操作时自然持久化
            data.setdefault("starred", False)
            data.setdefault("sort_no", 0)
            result.append(data)
        return result


# ============ 项目收藏置顶与分组排序 ============
# 数据存于各项目 project.json（starred/sort_no 字段），随导入导出整体打包，天然不遗漏


def _group_max_sort_no(starred: bool, exclude: str = "") -> int:
    """目标组内（排除指定项目）的最大 sort_no，组内无项目则为 0。"""
    return max(
        (
            int(p.get("sort_no") or 0)
            for p in list_projects()
            if p["name"] != exclude and bool(p.get("starred")) == starred
        ),
        default=0,
    )


def set_starred(name: str, starred: bool) -> dict:
    """收藏/取消收藏项目：排到目标组末尾（组内最大 sort_no + 1）。"""
    with _LOCK:
        data = load(name)
        data["starred"] = bool(starred)
        data["sort_no"] = _group_max_sort_no(bool(starred), exclude=name) + 1
        save(name, data)
        return data


def reorder(starred_names: list, normal_names: list) -> None:
    """按前端传回的两组名称顺序持久化排序，各组内 1..n 重编号。

    请求未覆盖到的项目（如导入并发新增）：保持原组，追加到组尾兜底。
    """
    with _LOCK:
        known = {p["name"] for p in list_projects()}
        seen: set = set()
        for is_starred, names in ((True, starred_names), (False, normal_names)):
            no = 0
            for n in names:
                if n in known and n not in seen:
                    seen.add(n)
                    no += 1
                    data = load(n)
                    data["starred"] = is_starred
                    data["sort_no"] = no
                    save(n, data)
        for n in known - seen:
            data = load(n)
            is_starred = bool(data.get("starred"))
            data["sort_no"] = _group_max_sort_no(is_starred, exclude=n) + 1
            save(n, data)


def exists(name: str) -> bool:
    return (save_proj_dir() / name / "project.json").exists()


def create(name: str) -> dict:
    """创建项目：唯一名校验 + 建目录 + 写默认元数据（备份方式固定为覆盖上传）。"""
    name = validate_name(name)
    with _LOCK:
        if exists(name):
            raise ProjectError(f"项目名称 {name} 已存在，请更换名称")
        pdir = save_proj_dir() / name
        try:
            pdir.mkdir(parents=True)
        except FileExistsError:
            # 并发竞态防御：校验与创建之间目录被外部/并发操作创建
            raise ProjectError(f"项目名称 {name} 已存在，请更换名称")
        data = _default_project(name)
        _write(pdir / "project.json", data)
        _registry_add(name)
        return data


def set_sync_path(name: str, path: str, is_file: bool, rename_conflict: bool = False) -> dict:
    """设置同步目录；目录项目同时确保一致性时间戳隐藏文件夹就绪。

    隐藏文件夹被同名文件夹占用时：rename_conflict=False 抛 409 STAMP_CONFLICT
    （由前端确认后携 rename_conflict=True 重试，将现有文件夹改名）。
    """
    # 冲突检测在保存之前进行：用户取消改名时不留下半更新状态
    stamp_dir = None if is_file else Path(path) / STAMP_DIR_NAME
    if stamp_dir is not None and stamp_dir.exists() and not stamp_dir.is_dir():
        if not rename_conflict:
            raise ProjectError(
                f"同步目录下已存在与一致性文件夹同名的文件：{stamp_dir}",
                status=409, code="STAMP_CONFLICT",
            )
        stamp_dir.rename(stamp_dir.with_name(f"{STAMP_DIR_NAME}_replaced_{_ts()}"))

    data = load(name)
    data["sync_path"] = path
    data["is_file"] = is_file
    save(name, data)

    if stamp_dir is not None and Path(path).is_dir() and not stamp_dir.is_dir():
        stamp_dir.mkdir(parents=True)
        _hide_windows(stamp_dir)
    return load(name)


def _hide_windows(p: Path) -> None:
    """Windows 下为文件夹设置系统隐藏属性（尽力而为）。"""
    try:
        import subprocess

        subprocess.run(
            ["attrib", "+h", str(p)], capture_output=True, timeout=5, check=False
        )
    except Exception:
        pass


def _ts() -> str:
    import datetime

    now = datetime.datetime.now()
    return f"{now.strftime('%Y%m%d_%H%M%S')}_{now.microsecond // 1000:03d}"


def local_stamp(sync_path: str) -> Optional[str]:
    """本地最新时间戳文件名（TST_* 字典序最大），无则 None。"""
    try:
        stamp_dir = Path(sync_path) / STAMP_DIR_NAME
        names = [f.name for f in stamp_dir.iterdir() if f.is_file() and f.name.startswith(STAMP_FILE_PREFIX)]
        return max(names) if names else None
    except Exception:
        return None


# ============ 备份历史快照（本地存档，还原旧存档用） ============

# 每次备份成功后，把同步目录实际文件按备份时间戳复制存档到：
# save_proj/<项目名>/备份历史/<YYYYMMDD_HHMMSS>/（与备份历史条目一一对应，支持还原）
SNAP_DIR_NAME = "备份历史"
_SNAP_LABEL_RE = re.compile(r"^\d{8}_\d{6}$")


def snap_label(started_at: str) -> str:
    """由备份开始时间（YYYY-MM-DD HH:MM:SS）生成快照子目录名 YYYYMMDD_HHMMSS。"""
    return (started_at or "").replace("-", "").replace(":", "").replace(" ", "_")[:15]


def validate_snapshot_label(label: str) -> str:
    """校验快照时间戳标签（纯数字+下划线，防路径穿越）。"""
    label = (label or "").strip()
    if not _SNAP_LABEL_RE.match(label):
        raise ProjectError(f"备份快照时间戳不合法：{label}")
    return label


def snapshot_dir(name: str, label: str) -> Path:
    """某一次备份快照的存档目录。"""
    return project_path(name) / SNAP_DIR_NAME / validate_snapshot_label(label)


def snapshot_exists(name: str, label: str) -> bool:
    return snapshot_dir(name, label).is_dir()


def snapshot_labels(name: str) -> list:
    """现有快照标签列表（时间倒序，仅保留合法命名）。"""
    try:
        root = project_path(name) / SNAP_DIR_NAME
        return sorted(
            (d.name for d in root.iterdir() if d.is_dir() and _SNAP_LABEL_RE.match(d.name)),
            reverse=True,
        )
    except Exception:
        return []


def snapshot_info(name: str, label: str) -> dict:
    """快照内容统计：是否存在、文件数、总字节（还原对话框预览用）。"""
    d = snapshot_dir(name, label)
    if not d.is_dir():
        return {"exists": False, "files": 0, "bytes": 0}
    files = total = 0
    for p in d.rglob("*"):
        if p.is_file():
            try:
                files += 1
                total += p.stat().st_size
            except OSError:
                continue
    return {"exists": True, "files": files, "bytes": total}


def make_snapshot(name: str, label: str, sync_path: str) -> dict:
    """把同步目录实际文件复制存档到快照目录（排除一致性时间戳文件夹）。

    目录项目复制整个目录树；单文件项目存档文件本身。
    个别文件被占用/不可读时跳过不中断，返回 {files, bytes, skipped}。
    """
    src = Path(sync_path)
    dst = snapshot_dir(name, label)
    # 同秒重跑兜底：清掉旧内容再存档，避免残留上一次的文件
    if dst.exists():
        shutil.rmtree(dst, ignore_errors=True)
    dst.mkdir(parents=True)
    files = total = skipped = 0
    if src.is_file():
        try:
            shutil.copy2(src, dst / src.name)
            files, total = 1, src.stat().st_size
        except OSError:
            skipped = 1
        return {"files": files, "bytes": total, "skipped": skipped}
    for p in src.rglob("*"):
        if not p.is_file():
            continue
        rel_parts = p.relative_to(src).parts
        if rel_parts[0] == STAMP_DIR_NAME:
            continue
        target = dst.joinpath(*rel_parts)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, target)
            files += 1
            total += p.stat().st_size
        except OSError:
            skipped += 1
    return {"files": files, "bytes": total, "skipped": skipped}


def snapshot_restore_stamp(name: str, label: str) -> Optional[str]:
    """从两页签备份历史中查找该快照对应条目的一致性时间戳（还原时写回本地）。"""
    try:
        data = load(name)
        for cfg in data.get("clouds", {}).values():
            for h in cfg.get("history", []):
                if h.get("snapshot") == label and h.get("stamp"):
                    return h["stamp"]
    except Exception:
        pass
    return None


def snapshots_summary(name: str) -> dict:
    """本地快照汇总：份数、总字节、快照根目录绝对路径（详情页提示用）。"""
    try:
        root = project_path(name) / SNAP_DIR_NAME
        count = 0
        total = 0
        if root.is_dir():
            for d in root.iterdir():
                if d.is_dir() and _SNAP_LABEL_RE.match(d.name):
                    count += 1
            for p in root.rglob("*"):
                if p.is_file():
                    try:
                        total += p.stat().st_size
                    except OSError:
                        continue
        return {"count": count, "bytes": total, "dir": str(root)}
    except Exception:
        return {"count": 0, "bytes": 0, "dir": ""}


# ============ 文件状态基线（本地文件变化检测） ============

def _states_file(name: str) -> Path:
    return save_proj_dir() / name / "file_states.json"


def _scan_current(sync_path: Path) -> dict:
    """扫描同步目录全部文件（排除时间戳文件夹）：rel → {size, mtime}。"""
    out = {}
    for p in sync_path.rglob("*"):
        rel_parts = p.relative_to(sync_path).parts
        if p.is_file() and rel_parts[0] != STAMP_DIR_NAME:
            try:
                st = p.stat()
                out[p.relative_to(sync_path).as_posix()] = {"size": st.st_size, "mtime": st.st_mtime}
            except OSError:
                continue
    return out


def refresh_tstamp(project: str, reason: str = "local_changed") -> Optional[str]:
    """重写本地一致性时间戳：删旧 TST_*、写新 TST_<now>（文件名即凭证）。

    v1.42.1：整体加锁，避免两个网盘并发备份时「A 删旧 → B 删旧 → A 写 → B 写」
    交错导致某一任务的凭证文件被对方删除 / 本地出现多个 TST。
    """
    with _LOCK:
        data = load(project)
        sp = data.get("sync_path")
        if not sp or data.get("is_file"):
            return None
        sd = Path(sp) / STAMP_DIR_NAME
        sd.mkdir(exist_ok=True)
        for old in sd.glob(f"{STAMP_FILE_PREFIX}*"):
            try:
                old.unlink()
            except OSError:
                pass
        stamp = STAMP_FILE_PREFIX + _ts()
        (sd / stamp).write_text(
            json.dumps({"project": project, "refreshed_at": time.strftime("%Y-%m-%d %H:%M:%S"), "reason": reason}, ensure_ascii=False),
            encoding="utf-8",
        )
        return stamp


def scan_file_states(project: str) -> dict:
    """扫描同步目录并与基线比对；有变化则刷新一致性时间戳并更新基线。

    首次扫描建立基线（不判变化、不动时间戳）。
    """
    data = load(project)
    sp = data.get("sync_path")
    if not sp or data.get("is_file") or not Path(sp).is_dir():
        raise ProjectError("同步目录不存在或为单个文件，无法扫描文件状态")
    cur = _scan_current(Path(sp))
    f = _states_file(project)
    old: dict = {}
    baseline = not f.exists()
    if not baseline:
        try:
            old = json.loads(f.read_text(encoding="utf-8")).get("files", {}) or {}
        except Exception:
            baseline = True
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    if baseline:
        _write(f, {"updated_at": now, "root": sp, "files": cur})
        _note_scan(project, {"at": now, "changed": 0, "removed": 0, "total": len(cur), "baseline": True})
        return {"baseline": True, "changed": [], "removed": [], "total": len(cur), "stamp_refreshed": False}
    changed = sorted(
        k for k in cur
        if k not in old
        or (old[k] or {}).get("size") != cur[k]["size"]
        or (old[k] or {}).get("mtime") != cur[k]["mtime"]
    )
    removed = sorted(k for k in old if k not in cur)
    stamp_refreshed = False
    if changed or removed:
        stamp_refreshed = bool(refresh_tstamp(project, "local_changed"))
    _write(f, {"updated_at": now, "root": sp, "files": cur})
    _note_scan(project, {"at": now, "changed": len(changed), "removed": len(removed), "total": len(cur), "baseline": False})
    return {"baseline": False, "changed": changed, "removed": removed, "total": len(cur), "stamp_refreshed": stamp_refreshed}


def update_baseline(project: str) -> None:
    """备份/恢复完成后静默重建基线（此刻云端已与本地一致）。"""
    data = load(project)
    sp = data.get("sync_path")
    if not sp or data.get("is_file") or not Path(sp).is_dir():
        return
    _write(_states_file(project), {"updated_at": time.strftime("%Y-%m-%d %H:%M:%S"), "root": sp, "files": _scan_current(Path(sp))})


def load_baseline(project: str, sync_path: str) -> Optional[dict]:
    """读取文件状态基线（须与当前同步目录匹配且非空），不匹配/缺失返回 None。"""
    try:
        raw = json.loads(_states_file(project).read_text(encoding="utf-8"))
        if raw.get("root") != sync_path:
            return None
        files = raw.get("files")
        return files if isinstance(files, dict) and files else None
    except Exception:
        return None


def current_file_states(sync_path: str) -> dict:
    """扫描同步目录当前文件状态（rel → {size, mtime}，排除时间戳文件夹）。"""
    return _scan_current(Path(sync_path))


def _note_scan(project: str, info: dict) -> None:
    with _LOCK:
        try:
            data = load(project)
            data["last_file_scan"] = info
            save(project, data)
        except Exception:
            pass


def delete(name: str) -> None:
    with _LOCK:
        pdir = save_proj_dir() / name
        if not pdir.exists():
            raise ProjectError(f"项目 {name} 不存在", status=404)
        # 安全兜底：只允许删除 save_proj 下的一级子目录
        if pdir.parent.resolve() != config.SAVE_PROJ_DIR.resolve():
            raise ProjectError("非法的删除目标")
        shutil.rmtree(pdir, ignore_errors=False)
        _registry_remove(name)


def load(name: str) -> dict:
    with _LOCK:
        f = _proj_file(name)
        if not f.exists():
            raise ProjectError(f"项目 {name} 不存在", status=404)
        data = json.loads(f.read_text(encoding="utf-8"))
        # 兼容旧项目：工程新增网盘页签后补齐默认配置（只在内存中补齐，不改动已有数据）
        clouds = data.get("clouds")
        if isinstance(clouds, dict):
            for cid in config.CLOUD_IDS:
                clouds.setdefault(cid, _cloud_default())
                # v1.39.0：老项目没有「跳过已有同名文件」字段，内存中补默认关闭，
                # 不改动已有数据；前端与引擎都能稳定拿到布尔值。
                if isinstance(clouds[cid], dict):
                    clouds[cid].setdefault("skip_existing", False)
                    # v1.41.0：老项目没有「备份模式」字段，内存中补默认强制一致（与覆盖式历史行为一致）
                    clouds[cid].setdefault("backup_mode", "mirror")
        else:
            data["clouds"] = {cid: _cloud_default() for cid in config.CLOUD_IDS}
        return data


def save(name: str, data: dict) -> None:
    """原子写 project.json。"""
    with _LOCK:
        pdir = save_proj_dir() / name
        _write(pdir / "project.json", data)


def _write(f: Path, data: dict) -> None:
    """原子写 JSON；v1.42.1 加锁串行化，避免两个任务并发写同一临时文件互相覆盖。"""
    with _LOCK:
        tmp = f.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(f)


def cloud_cfg(name: str, cloud: str) -> dict:
    data = load(name)
    if cloud not in data.get("clouds", {}):
        raise ProjectError(f"未知网盘 {cloud}")
    return data["clouds"][cloud]


def update_cloud_cfg(name: str, cloud: str, patch: dict) -> dict:
    """合并更新某网盘配置，返回更新后的配置（mode 为历史遗留字段，不再允许修改）。"""
    allowed = {"enabled", "credential_alias", "target_dir", "target_dir_label", "interval", "skip_existing", "backup_mode"}
    with _LOCK:
        data = load(name)
        cfg = data["clouds"].get(cloud)
        if cfg is None:
            raise ProjectError(f"未知网盘 {cloud}")
        for k, v in patch.items():
            if k in allowed:
                # backup_mode 仅接受合法值，非法值一律回落强制一致
                if k == "backup_mode" and str(v) not in ("mirror", "fill"):
                    continue
                cfg[k] = v
        save(name, data)
        return dict(cfg)


def set_run_state(name: str, cloud: str, state: str, started_at: Optional[str]) -> None:
    """调度状态写入（仅调度器调用）。"""
    with _LOCK:
        data = load(name)
        cfg = data["clouds"][cloud]
        cfg["run_state"] = state
        cfg["run_started_at"] = started_at
        save(name, data)


def append_history(name: str, cloud: str, entry: dict) -> None:
    """追加一条备份历史并更新 last_backup_*。

    裁剪规则：有效备份（成功/部分成功/失败等）保留最近 100 条；
    「无变化」不占有效名额，另保留最近 20 条供回溯调度检查记录；
    **被收藏（favorite=True）的条目不参与裁剪，永久保留**（收藏不占用上述名额）。
    """
    with _LOCK:
        data = load(name)
        cfg = data["clouds"][cloud]
        hist: list = cfg.setdefault("history", [])
        entry.setdefault("favorite", False)   # 收藏开关：默认关闭
        entry.setdefault("alias", "")         # 别名：默认为空
        hist.insert(0, entry)
        fav_idx = [i for i, h in enumerate(hist) if h.get("favorite")]
        valid_idx = [i for i, h in enumerate(hist) if h.get("result") != "无变化" and not h.get("favorite")]
        skip_idx = [i for i, h in enumerate(hist) if h.get("result") == "无变化" and not h.get("favorite")]
        keep = sorted(set(fav_idx) | set(valid_idx[:100]) | set(skip_idx[:20]))
        cfg["history"] = [hist[i] for i in keep]
        cfg["last_backup_at"] = entry.get("time")
        cfg["last_backup_status"] = entry.get("result")
        save(name, data)


def update_history_entry(
    name: str, cloud: str, time_key: str, snapshot: Optional[str],
    favorite: Optional[bool] = None, alias: Optional[str] = None,
) -> dict:
    """更新某条备份历史的收藏开关 / 别名（收藏条目永久保留，不受裁剪上限约束）。

    以 time + snapshot 组合定位条目（snapshot 可能不存在，传 None 匹配旧记录）；
    定位失败说明列表已发生变化，由调用方刷新后重试。
    """
    with _LOCK:
        data = load(name)
        cfg = data["clouds"][cloud]
        for h in cfg.setdefault("history", []):
            if h.get("time") == time_key and h.get("snapshot") == snapshot:
                if favorite is not None:
                    h["favorite"] = bool(favorite)
                if alias is not None:
                    h["alias"] = str(alias).strip()
                save(name, data)
                return dict(h)
        raise ProjectError("未找到该条历史记录（列表可能已刷新变化），请稍后重试", status=404, code="NOT_FOUND")


def snapshot_ref_count(name: str, label: str) -> int:
    """统计项目中引用该快照的历史记录条数（跨全部网盘）。

    删除本地快照文件夹前的安全检查：只有引用数为 1（即待删的这条）时才允许
    删除文件夹，避免两个网盘页签在极短时间内生成相同时间戳标签时误删仍被
    另一条记录引用的存档。
    """
    count = 0
    data = load(name)
    for cfg in data.get("clouds", {}).values():
        for h in cfg.get("history", []) or []:
            if h.get("snapshot") == label:
                count += 1
    return count


def remove_history_entry(
    name: str, cloud: str, time_key: str, snapshot: Optional[str] = None
) -> bool:
    """删除某条备份历史记录（time + snapshot 组合定位，与更新接口一致）。

    返回是否真的删除了记录；未找到返回 False（列表已刷新/并发删除），由调用方
    记录日志并继续处理其余条目，不中断批量任务。
    """
    with _LOCK:
        data = load(name)
        cfg = data["clouds"].get(cloud)
        if cfg is None:
            raise ProjectError(f"未知网盘 {cloud}")
        hist = cfg.get("history", []) or []
        for i, h in enumerate(hist):
            if h.get("time") == time_key and h.get("snapshot") == snapshot:
                hist.pop(i)
                cfg["history"] = hist
                # 同步修正「最近备份」摘要，避免指向已删除的记录
                cfg["last_backup_at"] = hist[0].get("time") if hist else None
                cfg["last_backup_status"] = hist[0].get("result") if hist else None
                save(name, data)
                return True
        return False
