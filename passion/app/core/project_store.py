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
MODES = ("overwrite", "append")


def _cloud_default(mode: str = "overwrite") -> dict:
    return {
        "enabled": False,
        "credential_alias": None,
        "target_dir": None,
        "target_dir_label": None,
        "mode": mode if mode in MODES else "overwrite",
        "interval": "05:00",
        "run_state": "stopped",
        "run_started_at": None,
        "last_backup_at": None,
        "last_backup_status": None,
        "history": [],
    }


def _default_project(name: str, mode: str = "overwrite") -> dict:
    return {
        "name": name,
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "sync_path": None,
        "is_file": False,
        "clouds": {cid: _cloud_default(mode) for cid in config.CLOUD_IDS},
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
                result.append(json.loads(f.read_text(encoding="utf-8")))
            except Exception:
                continue
        return result


def exists(name: str) -> bool:
    return (save_proj_dir() / name / "project.json").exists()


def create(name: str, mode: str = "overwrite") -> dict:
    """创建项目：唯一名校验 + 建目录 + 写默认元数据（备份模式创建时选定，之后不可修改）。"""
    name = validate_name(name)
    if mode not in MODES:
        raise ProjectError(f"备份模式不合法（仅支持 overwrite/append）：{mode}")
    with _LOCK:
        if exists(name):
            raise ProjectError(f"项目名称 {name} 已存在，请更换名称")
        pdir = save_proj_dir() / name
        pdir.mkdir(parents=True)
        data = _default_project(name, mode)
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
        return json.loads(f.read_text(encoding="utf-8"))


def save(name: str, data: dict) -> None:
    """原子写 project.json。"""
    with _LOCK:
        pdir = save_proj_dir() / name
        _write(pdir / "project.json", data)


def _write(f: Path, data: dict) -> None:
    tmp = f.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(f)


def cloud_cfg(name: str, cloud: str) -> dict:
    data = load(name)
    if cloud not in data.get("clouds", {}):
        raise ProjectError(f"未知网盘 {cloud}")
    return data["clouds"][cloud]


def update_cloud_cfg(name: str, cloud: str, patch: dict) -> dict:
    """合并更新某网盘配置，返回更新后的配置。"""
    allowed = {"enabled", "credential_alias", "target_dir", "target_dir_label", "mode", "interval"}
    with _LOCK:
        data = load(name)
        cfg = data["clouds"].get(cloud)
        if cfg is None:
            raise ProjectError(f"未知网盘 {cloud}")
        for k, v in patch.items():
            if k in allowed:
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
    """追加一条备份历史（保留最近 20 条）并更新 last_backup_*。"""
    with _LOCK:
        data = load(name)
        cfg = data["clouds"][cloud]
        hist: list = cfg.setdefault("history", [])
        hist.insert(0, entry)
        del hist[20:]
        cfg["last_backup_at"] = entry.get("time")
        cfg["last_backup_status"] = entry.get("result")
        save(name, data)
