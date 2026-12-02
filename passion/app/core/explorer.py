"""本地资源管理器服务：盘符/用户目录枚举、目录列表、建目录、删除、搜索。"""
import ctypes
import os
import shutil
import stat
import time
import winreg
from pathlib import Path
from typing import Optional

k32 = ctypes.windll.kernel32

FILE_ATTRIBUTE_HIDDEN = 0x2
FILE_ATTRIBUTE_SYSTEM = 0x4

DRIVE_TYPE_NAMES = {3: "固定磁盘", 4: "可移动磁盘", 5: "光驱", 2: "可移动磁盘", 6: "RAM 磁盘"}

# Shell Folders 注册表键 -> 显示名
_SHELL_FOLDERS = [
    ("Desktop", "桌面"),
    ("{374DE290-123F-4565-9164-39C4925E467B}", "下载"),
    ("My Pictures", "图片"),
    ("My Video", "视频"),
    ("Personal", "文档"),
    ("My Music", "音乐"),
]


class ExplorerError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def path_exists(path: str) -> dict:
    """检查本地路径是否存在（目录或文件均可），供同步目录有效性校验使用。"""
    try:
        p = Path(path)
        exists = p.exists()
        return {"exists": exists, "is_dir": bool(exists and p.is_dir())}
    except (OSError, ValueError):
        return {"exists": False, "is_dir": False}


def list_drives() -> list[dict]:
    """枚举所有盘符（位掩码 + 类型 + 卷标）。"""
    k32.GetLogicalDrives.restype = ctypes.c_uint32
    bitmask = k32.GetLogicalDrives()
    drives = []
    for i in range(26):
        if bitmask & (1 << i):
            letter = chr(ord("A") + i)
            root = f"{letter}:\\"
            dtype = k32.GetDriveTypeW(ctypes.c_wchar_p(root))
            if dtype == 0 or dtype == 1:  # UNKNOWN / NO_ROOT_DIR
                continue
            label = ctypes.c_wchar_p()
            _ = ctypes.c_wchar_p()
            ok = k32.GetVolumeInformationW(
                ctypes.c_wchar_p(root), ctypes.byref(label), 0, None, None, None, None, 0
            )
            drives.append(
                {
                    "letter": f"{letter}:",
                    "path": root,
                    "label": label.value if ok and label.value else "",
                    "type": DRIVE_TYPE_NAMES.get(dtype, "其他"),
                    "removable": dtype in (2, 4, 5),
                }
            )
    return drives


def user_dirs() -> list[dict]:
    """读取资源管理器已知文件夹（桌面/下载/图片/视频/文档/音乐）。"""
    result = []
    try:
        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders",
        )
        for value_name, display in _SHELL_FOLDERS:
            try:
                path, _ = winreg.QueryValueEx(key, value_name)
                if path and Path(path).exists():
                    result.append({"name": display, "path": path})
            except OSError:
                continue
        winreg.CloseKey(key)
    except OSError:
        pass
    return result


def _entry_info(entry: os.DirEntry) -> dict:
    st = entry.stat(follow_symlinks=False)
    is_dir = entry.is_dir(follow_symlinks=False)
    hidden = False
    try:
        attrs = st.st_file_attributes
        hidden = bool(attrs & FILE_ATTRIBUTE_HIDDEN) or bool(attrs & FILE_ATTRIBUTE_SYSTEM)
    except AttributeError:
        hidden = bool(st.st_file_attributes) if hasattr(st, "st_file_attributes") else False
    return {
        "name": entry.name,
        "path": entry.path,
        "is_dir": is_dir,
        "size": 0 if is_dir else st.st_size,
        "mtime": int(st.st_mtime),
        "hidden": hidden,
    }


def list_dir(path: str, show_hidden: bool = True) -> list[dict]:
    """列出目录内容（目录在前，名称排序）。"""
    p = Path(path)
    if not p.exists():
        raise ExplorerError(f"路径不存在：{path}", status=404)
    if not p.is_dir():
        raise ExplorerError(f"不是目录：{path}")
    entries = []
    try:
        with os.scandir(str(p)) as it:  # type: ignore
            for e in it:
                try:
                    info = _entry_info(e)
                    if not show_hidden and info["hidden"]:
                        continue
                    entries.append(info)
                except OSError:
                    continue
    except PermissionError:
        raise ExplorerError(f"没有权限访问：{path}", status=403)
    entries.sort(key=lambda x: (not x["is_dir"], x["name"].lower()))
    return entries


def mkdir(parent: str, name: str) -> str:
    name = (name or "").strip()
    if not name:
        raise ExplorerError("文件夹名称不能为空")
    if '\\/:*?"<>|' in name or any(c in name for c in '\\/:*?"<>|'):
        raise ExplorerError('文件夹名称不能包含 \\ / : * ? " < > | 字符')
    target = Path(parent) / name
    if target.exists():
        raise ExplorerError(f"{name} 已存在")
    try:
        target.mkdir(parents=True)
    except PermissionError:
        raise ExplorerError(f"没有权限在 {parent} 下创建文件夹", status=403)
    return str(target)


def delete_entry(path: str) -> None:
    """删除文件或文件夹（递归）。根目录与不存在的路径拒绝；删除后校验，部分失败如实报错。"""
    p = Path(path)
    if not p.exists():
        raise ExplorerError(f"路径不存在：{path}", status=404)
    if p.parent == p:  # 盘符根目录
        raise ExplorerError("不能删除磁盘根目录")
    if p.is_dir():
        try:
            shutil.rmtree(str(p), onexc=_force_remove)
        except Exception as e:
            raise ExplorerError(f"删除失败：{e}", status=500)
    else:
        try:
            os.chmod(str(p), stat.S_IWRITE)  # 清除只读属性
            p.unlink()
        except Exception as e:
            raise ExplorerError(f"删除失败：{e}", status=500)
    # 兜底校验：子项被占用等场景 rmtree 借助回调"尽力而为"后目录可能仍在，必须如实报错而非假成功
    if p.exists():
        raise ExplorerError("删除失败：文件或文件夹可能正被其他程序占用，请关闭占用程序后重试", status=409)


def _force_remove(func, path, exc):
    """rmtree onexc 回调：清除只读属性后重试删除；仍失败则静默跳过（由 delete_entry 的 exists 校验兜底报错）。"""
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except Exception:
        pass


def search(root: str, keyword: str, max_results: int = 300) -> list[dict]:
    """按名称子串（忽略大小写）递归搜索。"""
    keyword = (keyword or "").strip().lower()
    if not keyword:
        return []
    results = []
    base = Path(root)
    if not base.is_dir():
        raise ExplorerError(f"路径不存在：{root}", status=404)
    for dirpath, dirnames, filenames in os.walk(str(base)):
        for name in dirnames + filenames:
            if keyword in name.lower():
                full = os.path.join(dirpath, name)
                try:
                    st = os.stat(full)
                    results.append(
                        {
                            "name": name,
                            "path": full,
                            "is_dir": os.path.isdir(full),
                            "size": 0 if os.path.isdir(full) else st.st_size,
                            "mtime": int(st.st_mtime),
                        }
                    )
                except OSError:
                    continue
                if len(results) >= max_results:
                    return results
    return results
