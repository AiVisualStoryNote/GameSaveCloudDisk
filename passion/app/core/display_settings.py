# -*- coding: utf-8 -*-
"""显示器枚举与 UI 窗口定位（v1.56.0）。

职责：
1. ``list_monitors()`` 用 Win32 ``EnumDisplayMonitors`` 枚举当前系统的全部
   显示器，返回稳定的设备名（``\\\\.\\DISPLAY1`` 等，比序号更能扛住插拔）、
   主/副标记、分辨率与虚拟桌面坐标。
2. 用户选择的显示器持久化到 ``save_proj/data/display_settings.json``（用户
   数据区，随 save_proj 被 .gitignore 忽略，不进 Git）。默认选主显示器，
   没有主显示器标记时退回枚举第一个。
3. ``move_app_windows()`` 在用户切换后立即把已打开的本应用 UI 窗口移动到
   目标显示器（MoveWindow），无需重启服务或重新打开窗口。
4. ``geometry_of()`` 供 ``embedded_browser.launch()`` 在新窗口启动时按设备名
   定位，保证「切换后立刻生效」与「下次启动仍开在所选屏」两条路径一致。

非 Windows 平台全部返回空 / 0，界面会提示当前系统不支持多屏选择，不影响
其余功能。
"""
from __future__ import annotations

import json
import os
import time

from .. import config

# 用户数据：显示器的选择属个人偏好，落在 save_proj/data，绝不进 Git
SETTINGS_PATH = config.DATA_DIR / "display_settings.json"

# v1.57.0 品牌化：同时匹配新标题与升级前遗留的旧标题窗口，避免设置显示器时移动失败
_TITLE_MARKS = ("DLVPlayer", "游戏存档云备份管理器")
_BROWSER_CLASS = "Chrome_WidgetWin_1"  # Chromium 系主窗口类名


def _win_structs():
    """延迟构造 Win32 结构体，避免在非 Windows 平台 import 阶段报错。"""
    import ctypes
    from ctypes import wintypes

    class RECT(ctypes.Structure):
        _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                    ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

    class MONITORINFOEXW(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", RECT),
                    ("rcWork", RECT), ("dwFlags", wintypes.DWORD),
                    ("szDevice", wintypes.WCHAR * 32)]

    return ctypes, wintypes, RECT, MONITORINFOEXW


def list_monitors() -> list:
    """枚举全部显示器，返回按「主屏优先、再按坐标」排序的字典列表。

    每项字段：id（设备名，稳定标识）/ name（主显示器 / 副显示器 N）/
    label（名称 + 分辨率，直接给下拉框用）/ width / height / x / y /
    primary（是否主显示器）。
    """
    if os.name != "nt":
        return []
    try:
        ctypes, _wt, RECT, MONITORINFOEXW = _win_structs()
        u = ctypes.windll.user32
        CB = ctypes.WINFUNCTYPE(
            ctypes.c_int, ctypes.c_ulonglong, ctypes.c_ulonglong,
            ctypes.POINTER(RECT), ctypes.c_ulonglong,
        )
        found = []

        def cb(hmon, _hdc, _lprc, _data):
            mi = MONITORINFOEXW()
            mi.cbSize = ctypes.sizeof(MONITORINFOEXW)
            if not u.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                return 1
            r = mi.rcMonitor
            found.append({
                "id": str(mi.szDevice),
                "name": "",
                "label": "",
                "width": int(r.right - r.left),
                "height": int(r.bottom - r.top),
                "x": int(r.left),
                "y": int(r.top),
                "primary": bool(mi.dwFlags & 1),  # MONITORINFOF_PRIMARY
            })
            return 1

        u.EnumDisplayMonitors(0, 0, CB(cb), 0)
        # 主屏排最前（默认选中它），副屏按虚拟桌面坐标排列
        found.sort(key=lambda m: (not m["primary"], m["y"], m["x"]))
        secondary_no = 0
        for m in found:
            if m["primary"]:
                m["name"] = "主显示器"
            else:
                secondary_no += 1
                m["name"] = "副显示器" if secondary_no == 1 else "副显示器 %d" % secondary_no
            m["label"] = "%s · %d × %d" % (m["name"], m["width"], m["height"])
        return found
    except Exception:  # noqa: BLE001 - 枚举失败时界面降级为空列表
        return []


def default_monitor_id(monitors: list | None = None) -> str:
    """默认显示器 id：优先主显示器，没有主标记时取枚举第一个。"""
    monitors = monitors if monitors is not None else list_monitors()
    if not monitors:
        return ""
    for m in monitors:
        if m["primary"]:
            return m["id"]
    return monitors[0]["id"]


def load_target_id() -> str:
    """读取持久化的显示器选择；未设置 / id 已失效时回退默认主显示器。"""
    monitors = list_monitors()
    fallback = default_monitor_id(monitors)
    try:
        raw = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        mid = str(raw.get("monitor_id") or "")
    except Exception:  # noqa: BLE001 - 文件不存在或损坏都按未设置处理
        mid = ""
    if mid and any(m["id"] == mid for m in monitors):
        return mid
    return fallback


def save_target_id(monitor_id: str) -> dict:
    """保存显示器选择。id 必须是当前系统真实存在的显示器，否则报错。"""
    mid = str(monitor_id or "").strip()
    monitors = list_monitors()
    hit = next((m for m in monitors if m["id"] == mid), None)
    if hit is None:
        raise ValueError("显示器不存在或已断开连接（%s）" % (mid or "未选择"))
    try:
        SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        SETTINGS_PATH.write_text(
            json.dumps(
                {"monitor_id": mid, "saved_at": time.strftime("%Y-%m-%d %H:%M:%S")},
                ensure_ascii=False, indent=2,
            ),
            encoding="utf-8",
        )
    except OSError as exc:
        raise ValueError("保存设置失败：%s" % exc)
    return {"ok": True, "monitor_id": mid, "monitor": hit}


def geometry_of(monitor_id: str):
    """按设备名返回该显示器几何 ``(x, y, width, height)``，找不到返回 None。"""
    for m in list_monitors():
        if m["id"] == monitor_id:
            return (m["x"], m["y"], m["width"], m["height"])
    return None


def move_app_windows(monitor_id: str) -> int:
    """把已打开的本应用 UI 窗口立即移动到目标显示器，返回移动成功的窗口数。

    用「窗口类名 + 标题标记」精确定位本应用窗口，不碰其他程序。找不到窗口
    （服务刚起、页面尚未打开）返回 0 属正常——下次 launch() 会直接把新窗口
    开到所选显示器。
    """
    geo = geometry_of(monitor_id)
    if not geo or os.name != "nt":
        return 0
    x, y, w, h = geo
    try:
        import ctypes
        from ctypes import wintypes

        u = ctypes.windll.user32
        hits = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def cb(hwnd, _lparam):
            if not u.IsWindowVisible(hwnd):
                return True
            cls = ctypes.create_unicode_buffer(256)
            u.GetClassNameW(hwnd, cls, 256)
            if cls.value != _BROWSER_CLASS:
                return True
            buf = ctypes.create_unicode_buffer(512)
            u.GetWindowTextW(hwnd, buf, 512)
            if any(mark in buf.value for mark in _TITLE_MARKS):
                hits.append(hwnd)
            return True

        u.EnumWindows(cb, 0)
        moved = 0
        for hwnd in hits:
            if u.MoveWindow(hwnd, x, y, w, h, True):
                moved += 1
        return moved
    except Exception:  # noqa: BLE001 - 立即移动是增强，失败不影响设置保存
        return 0
