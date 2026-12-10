# -*- coding: utf-8 -*-
"""Magpie DLSSNR 真 NGX 引擎桥接层（v1.47 内部模块，不单独发版）

为什么需要这一层
----------------
本工程原来的 gscd_filter.exe 是 D3D11 算法滤镜：coring 降噪 + 细节重建 +
宽核局部对比 + 肤色保护 + 时域累积。它确实会改变画面，但**不是 AI 推理**，
用户实测「只是颜色加深、电影模式更深、自然模式没变化」是准确的判断。

Magpie Experimental 0.6.10 的 DLSSNR 效果走的是另一条链路（已由日志实锤）：

    effects/DLSSNR/DLSSNR_AI_Filter.hlsl 只是占位（Pass1 直接返回 INPUT），
    注释写明 "The native D3D12 backend replaces this pass"；
    真实现在 Magpie.exe 内部：
      NGX D3D12 Core -> nvngx_dlssnr.dll (Feature 18, signed-snippet)
      -> DLSSNR chain passes=1..3（每层独立 NGX 特征、参数、时序历史）
      -> NVOF/AMDOF 光流 + 残差控制（明度/色度/暗部/亮部/低频/高频）
      -> 残差升采样与原图叠回 -> 输出窗口

本模块不重新实现 NGX（Feature 18 与 signed snippet 是 NVIDIA 未公开接口，
参数键由 Magpie 逆向得出，重做一遍既不可靠也没有必要），而是把 Magpie
作为外部渲染引擎挂进我们的插件体系：

  * 后端读写 Magpie 的 config.json：首次写入已验收的默认 DLSSNR 参数；
    之后保留用户在 Magpie 参数面板调节并保存的值，只补齐缺失项
  * 后端管理 Magpie 进程（启动 / 结束 / 降权）
  * 主窗口一创建就被移到虚拟桌面之外（保持 WS_VISIBLE），由插件私有的
    bin/uia_trigger.exe 通过 UI Automation 的 InvokePattern 点「开始」，
    用户全程看不到 Magpie 的任何界面
  * 状态以「缩放输出窗口是否存在」为唯一准据

一个绕不过去的 Windows 限制：Magpie 默认以管理员（High 完整性）运行，
而宿主服务是普通权限（Medium）。UIPI 会丢弃 Medium 进程发给 High 进程的
UI Automation 调用，因此**自动触发缩放前必须让 Magpie 以 Medium 运行**。
本模块把 alwaysRunAsAdmin 置为 false。用户原有配置会备份到 TEMP，不破坏
其它效果组。
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
from ctypes import wintypes
from pathlib import Path

# ---------------------------------------------------------------------------
# 路径与常量
# ---------------------------------------------------------------------------
_DIR_ENV = "GSCD_MAGPIE_DIR"
# 插件自带引擎目录：plugins/dlss5/engine（与插件同版本分发，硬链接自 Magpie
# 实验版运行时）。优先使用它，这样 DLSSNR 引擎属于插件本身，而不是一个需要
# 用户单独打开的外部程序。
LOCAL_ENGINE_DIR = Path(__file__).with_name("engine")
# 兼容：原共享安装位置只作后备
DEFAULT_DIR = (r"D:\workspaceComfyui\DLSS5视频播放器实验工程\DLSS5工具"
               r"\Magpie\Magpie-Experimental-x64v0.6.10\Magpie-Experimental-x64")
CONFIG_REL = Path("Magpie") / "config" / "v4e" / "config.json"
MODE_NAME = "GSCD · DLSSNR (NGX)"
EFFECT_NAME = r"DLSSNR\DLSSNR_AI_Filter"
# UIA 触发器：见 tools/uia_trigger.cpp。它在屏幕外主窗的 UIA 树上点击
# 「延时启用 → 开始」，全程不需要把 Magpie 界面显示给用户。
BIN_DIR = Path(__file__).with_name("bin")
UIA_TRIGGER = BIN_DIR / "uia_trigger.exe"
# 主窗口停放坐标：位于整个虚拟桌面之外，但窗口保持 WS_VISIBLE。
# 关键：SW_HIDE / WS_EX_LAYERED / SetWindowRgn 都会让 WinUI 的 UIA 树消失或
# 输入桥失效；只有「可见但屏幕外」能同时满足「用户看不见」+「UIA 可 Invoke」。
PARK_X, PARK_Y = -3200, -3200
_SWP_NOSIZE, _SWP_NOZORDER, _SWP_NOACTIVATE = 0x0001, 0x0004, 0x0010
VK_LWIN = 0x5B
VK_CONTROL, VK_MENU = 0x11, 0x12
# 缩放热键：实测本机 Win+F11 被别的进程长期占用（RegisterHotKey 返回 0，
# 而 F11 / Win+F9 / Win+F12 / Ctrl+F11 都空闲），所以引擎统一改用
# Ctrl+Alt+F11 —— 由 ensure_config 写进 shortcuts.scale，帧内自己发。
VK_F11 = 0x7A
MOD_ALT, MOD_CTRL, MOD_SHIFT, MOD_WIN = 0x01, 0x02, 0x04, 0x08
HOTKEY_MODS = MOD_CTRL | MOD_ALT
HOTKEY_CODE = (HOTKEY_MODS << 8) | VK_F11     # 0x037A = 890

_u32 = ctypes.windll.user32
_k32 = ctypes.windll.kernel32
_adv = ctypes.windll.advapi32
_NO_WINDOW = 0x08000000


def _log(msg: str) -> None:
    try:
        print("[magpie-engine] " + msg, flush=True)
    except Exception:
        pass


def magpie_dir() -> Path:
    raw = (os.environ.get(_DIR_ENV) or "").strip().strip('"')
    if raw:
        return Path(raw)
    if (LOCAL_ENGINE_DIR / "Magpie.exe").is_file() and \
            (LOCAL_ENGINE_DIR / "nvngx_dlssnr.dll").is_file():
        return LOCAL_ENGINE_DIR
    return Path(DEFAULT_DIR)


def config_path() -> Path:
    # Magpie 便携配置优先；本模块统一用用户配置（不改动程序目录）
    return Path(os.environ.get("LOCALAPPDATA", "")) / CONFIG_REL


def log_path() -> Path:
    return magpie_dir() / "logs" / "magpie.log"


def installed() -> bool:
    d = magpie_dir()
    return (d / "Magpie.exe").is_file() and (d / "nvngx_dlssnr.dll").is_file() \
        and (d / "effects" / "DLSSNR" / "DLSSNR_AI_Filter.hlsl").is_file()


def backup_config() -> str:
    p = config_path()
    if not p.is_file():
        return ""
    bak = Path(os.environ.get("TEMP", ".")) / "gscd_dlss5_magpie_config_backup.json"
    if not bak.exists():
        shutil.copy2(p, bak)
    return str(bak)


# 首次启动时写入的 DLSSNR 默认参数（「用户用手机拍屏 A/B 实测认可」的那组值，
# 从当时真正生效的 Magpie config.json / scalingModes[6] 逐项导出）。
# 本次修复起这组值只作为缺省值：用户在 Magpie 工具栏参数面板里调节后，
# Magpie 会把新值自动保存回 config.json，下次启动时必须保留，不能再覆盖。
# 改动这里的默认值只影响全新安装 / 用户尚未调过参数的场景。
# 说明：真 NGX 引擎内部 DLSSNR chain 固定 3 个 pass（日志 passes=3），
# multiPass 是额外的残差叠层倍数；NGX Feature 18 在此构建下上限为 3。
_FIXED_PARAMS = {
    "residualSaturation": 1.95,
    # 真 NGX 的残差叠层上限是 3（Feature 18 客观限制）。用户明确要求至少
    # 3 层，这里直接固定为上限；日志会出现 DLSSNR chain: passes=3 与
    # pass 1/2/3 三行，5 层在此构建里无法实现（不是我们偷懒）。
    "multiPass": 3,
    "pass3_skinStructureStrength": 1.2,
    "pass3_useAutoMask": 1,
    "skinStructureStrength": 0.85,
    "style": 2,
    # 合法上限 1.0：写 2.0 会被 Magpie 修回并记 Configuration recovery，
    # 生效值本来就是 1.0，这里直接写正确值，避免每次启动都触发修复日志。
    "pass3_intensity": 1.0,
    "antiFlicker": 3,
    "enableInputResolutionScaling": 0,
    "localToneStrength": 0.5,
    "uiCorrection": 1,
    "localStructureStrength": 0.6,
    "pass2_useAutoMask": 1,
    "pass3_localToneStrength": 0.9,
    "reflectionGlowMultiplier": 1.5,
    "intensity": 0.8,
    "pass2_uiCorrection": 1,
    "residualLightness": 1.0,
    "shadowStructureMultiplier": 1.0,
    "amdOpticalFlowMode": 1,
    "useAutoMask": 1,
    "pass2_skinStructureStrength": 0.55,
    "pass3_uiCorrection": 1,
    "opticalFlowMethod": 2,
    "inputResolutionPercent": 100,
    "residualMultiplier": 1.0,
    "residualShowAdvanced": 0,
    "pass2_localToneStrength": 0.65,
    "pass3_style": 2,
    "nvidiaOpticalFlowQuality": 5,
    "pass2_localStructureStrength": 0.65,
    "pass3_localStructureStrength": 0.8,
    "denoise": 0.45,
    "pass2_intensity": 0.3,
    "pass2_style": 2,
}


def _numeric_params(value) -> dict:
    """只保留 Magpie 参数表可接受的数值项，避免把非法键写回配置。"""
    if not isinstance(value, dict):
        return {}
    out: dict = {}
    for key, val in value.items():
        if isinstance(val, bool):
            out[str(key)] = 1.0 if val else 0.0
        elif isinstance(val, (int, float)):
            out[str(key)] = float(val)
    return out


def _existing_gscd_params(d: dict) -> dict:
    """读取 Magpie 配置里 GSCD 效果组已经保存的 DLSSNR 参数。

    Magpie 工具栏参数面板修改参数后会在 1 秒防抖后自动保存 config.json；
    用户在全屏期间调的参数就落在这里。找不到时返回空字典，由默认值补齐。
    """
    modes = d.get("scalingModes")
    if not isinstance(modes, list):
        return {}
    for mode in modes:
        if not isinstance(mode, dict) or mode.get("name") != MODE_NAME:
            continue
        effects = mode.get("effects")
        if not isinstance(effects, list):
            continue
        for effect in effects:
            if isinstance(effect, dict) and effect.get("name") == EFFECT_NAME:
                return _numeric_params(effect.get("parameters"))
    return {}


def build_params(fields: dict | None = None, existing: dict | None = None) -> dict:
    """返回本次要写入的 DLSSNR 参数：用户已保存的值优先，默认值只补缺。

    ``fields`` 来自宿主前端（目前只有开关/快捷键，不含 DLSS 参数），继续忽略，
    避免前端 300ms 轮询时的无关字段改写配置或触发指纹变化。
    """
    params = dict(_FIXED_PARAMS)
    params.update(_numeric_params(existing))
    return params


def ensure_config(fields: dict | None = None) -> dict:
    """把 GSCD 专用 DLSSNR 效果组写进 Magpie 配置，并把默认 profile 指向它。

    本次修复：参数以 Magpie config.json 里已保存的值为准。用户在工具栏参数
    面板调过并保存的参数会原样保留，只有缺失项才用 _FIXED_PARAMS 补齐。
    因此退出全屏 → 引擎关闭 → 再次全屏时，看到的仍是上次调过的参数。
    """
    p = config_path()
    if not p.is_file():
        return {"ok": False, "error": "未找到 Magpie 配置：%s" % p}
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:
        return {"ok": False, "error": "读取 Magpie 配置失败：%s" % exc}

    # 必须在构造 mode 之前读取旧值：构造出来的 mode 会整段替换旧效果组。
    existing = _existing_gscd_params(d)
    params = build_params(fields or {}, existing)
    params.pop("_gscd_compare", None)

    modes = d.get("scalingModes")
    if not isinstance(modes, list):
        modes = []
    idx = next((i for i, m in enumerate(modes)
                if isinstance(m, dict) and m.get("name") == MODE_NAME), -1)
    mode = {
        "name": MODE_NAME,
        "effects": [{"name": EFFECT_NAME, "scalingType": 0,
                     "scale": {"x": 1.0, "y": 1.0}, "parameters": params}],
    }
    changed = idx < 0 or modes[idx] != mode
    if idx >= 0:
        modes[idx] = mode
    else:
        modes.append(mode)
        idx = len(modes) - 1
    d["scalingModes"] = modes

    # 降权：只有 Medium 权限的 Magpie 才能被宿主自动控制
    desired_window = {"centerX": 590.0, "centerY": 445.0,
                      "width": 980.0, "height": 690.0, "maximized": False}
    changed = changed or d.get("alwaysRunAsAdmin") is not False
    changed = changed or d.get("windowPos") != desired_window
    changed = changed or d.get("countdownSeconds") != 3
    changed = changed or d.get("allowScalingMaximized") is not True

    # 主窗口固定为 980x690；启动后宿主会立刻把它 SetWindowPos 到屏幕外，
    # 所以这里的位置只是「被 Magpie 自己 clamp 之前」的落点，用户看不到。
    d["alwaysRunAsAdmin"] = False
    d["windowPos"] = desired_window
    d["countdownSeconds"] = 3
    d["allowScalingMaximized"] = True

    # 保留热键配置，但缩放不依赖 SendInput（Magpie 的键盘钩子会过滤注入按键）
    shortcuts = d.get("shortcuts")
    if not isinstance(shortcuts, dict):
        shortcuts = {}
    changed = changed or shortcuts.get("scale") != HOTKEY_CODE
    shortcuts["scale"] = HOTKEY_CODE
    d["shortcuts"] = shortcuts

    profiles = d.get("profiles")
    if not isinstance(profiles, list) or not profiles:
        profiles = [{}]
    if not isinstance(profiles[0], dict):
        profiles[0] = {}
    changed = changed or profiles[0].get("scalingMode") != idx
    profiles[0]["scalingMode"] = idx
    # 注意：本构建的 profiles 里根本不存在 autoScale / trigger / launch 字段，
    # 写进去会被 Magpie 当未知键丢弃（这正是早期「自动触发」从未生效的原因）。
    # 触发统一走「屏幕外主窗 + UIA Invoke」，不再往配置里塞无效键。
    d["profiles"] = profiles

    # 配置已经完全符合预期时不再写盘。除了减少无意义 I/O，更重要的是避免
    # 在用户刚调完参数、Magpie 正在异步保存时抢写同一份 config.json。
    if not changed:
        return {"ok": True, "mode_index": idx, "params": params, "unchanged": True}

    # 关键：Magpie 自身启动/退出时也会回写这份配置（含 Configuration recovery），
    # 固定名 config.json.tmp 会与它抢同一路径，实测触发
    # PermissionError: ...\config.json.tmp。早期版本把异常抛给宿主，宿主会把整个
    # 插件标记为 error，导致 capabilities / filter_start / filter_status 全部失效，
    # 前端只剩 CSS 假滤镜。这里改为唯一临时名 + 重试 + 兜底直写，且永不外抛。
    text = json.dumps(d, ensure_ascii=False, indent=1)
    last: Exception | None = None
    for attempt in range(4):
        tmp = p.with_name(p.name + ".%s.%d.tmp" % (os.urandom(4).hex(), attempt))
        try:
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, p)
            return {"ok": True, "mode_index": idx, "params": params}
        except Exception as exc:  # noqa: BLE001 - 配置写失败不能拖垮插件
            last = exc
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass
            time.sleep(0.15 * (attempt + 1))
    try:
        p.write_text(text, encoding="utf-8")   # 兜底：退化为非原子直写
        return {"ok": True, "mode_index": idx, "params": params, "atomic": False}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "写入 Magpie 配置失败：%s（%s）" % (exc, last)}


# ---------------------------------------------------------------------------
# 进程 / 完整性 / 自动接管
# ---------------------------------------------------------------------------
def magpie_pids() -> list[int]:
    try:
        # 注意：tasklist 输出是 OEM/ANSI 编码（中文系统为 GBK），不能按 UTF-8 解码
        r = subprocess.run(["tasklist", "/FI", "IMAGENAME eq Magpie.exe", "/FO", "CSV", "/NH"],
                           capture_output=True, timeout=6, creationflags=_NO_WINDOW)
        out = (r.stdout or b"").decode("mbcs", "replace")
        return [int(m.group(1)) for m in re.finditer(r'"Magpie\.exe","(\d+)"', out)]
    except Exception:
        return []


_k32.OpenProcess.restype = ctypes.c_void_p
_adv.OpenProcessToken.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)]
_adv.OpenProcessToken.restype = ctypes.c_bool
_adv.GetTokenInformation.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p,
                                    wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
_adv.GetTokenInformation.restype = ctypes.c_bool


def integrity(pid: int) -> str:
    """返回 Low / Medium / High / System；Magpie 为 High 时宿主无法注入热键。"""
    h = _k32.OpenProcess(0x1000, False, pid)
    if not h:
        return "Unknown"
    tok = ctypes.c_void_p()
    if not _adv.OpenProcessToken(ctypes.c_void_p(h), 0x8, ctypes.byref(tok)):
        _k32.CloseHandle(ctypes.c_void_p(h))
        return "Unknown"
    buf = ctypes.create_string_buffer(256)
    need = wintypes.DWORD()
    if not _adv.GetTokenInformation(tok, 25, buf, 256, ctypes.byref(need)):
        _k32.CloseHandle(ctypes.c_void_p(h))
        _k32.CloseHandle(tok)
        return "Unknown"
    sid = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]
    rid = ctypes.cast(sid + 8, ctypes.POINTER(wintypes.DWORD))[0] if sid else 0
    _k32.CloseHandle(ctypes.c_void_p(h))
    _k32.CloseHandle(tok)
    return {0x1000: "Low", 0x2000: "Medium", 0x2100: "MediumPlus",
            0x3000: "High", 0x4000: "System"}.get(rid, "Unknown")


_desired = False
_takeover_thread: threading.Thread | None = None


def _park_window(hwnd: int) -> tuple[int, int]:
    """把 Magpie_Main 移到屏幕外，但绝不 SW_HIDE（隐藏会摧毁 UIA 树）。"""
    _u32.SetWindowPos(hwnd, None, PARK_X, PARK_Y, 0, 0,
                      _SWP_NOSIZE | _SWP_NOZORDER | _SWP_NOACTIVATE)
    r = wintypes.RECT()
    _u32.GetWindowRect(hwnd, ctypes.byref(r))
    return r.left, r.top


def _all_main_windows() -> list[int]:
    """枚举 Magpie_Main（含尚不可见的），用于「窗口一创建就 park」。

    高频调用（守护线程 300ms 一次），所以只按窗口类名过滤，不启动 tasklist。
    Magpie_Main 是 Magpie 独有的窗口类，不会误伤其它程序。
    """
    out: list[int] = []
    EP = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

    def cb(h, _l):
        c = ctypes.create_unicode_buffer(128)
        _u32.GetClassNameW(h, c, 128)
        if c.value == "Magpie_Main":
            out.append(h)
        return True

    _u32.EnumWindows(EP(cb), 0)
    return out


def _park_all_main_windows() -> int:
    n = 0
    for h in _all_main_windows():
        _park_window(h)
        n += 1
    return n


def _uia_call(hwnd: int, mode: str, timeout: float = 14.0) -> str:
    """调用插件私有 UIA 触发器；返回 READY / OK / ALREADY_RUNNING / ERROR:xxx。"""
    if not UIA_TRIGGER.is_file():
        return "ERROR:uia_trigger_missing"
    try:
        r = subprocess.run([str(UIA_TRIGGER), hex(hwnd), mode],
                           capture_output=True, timeout=timeout,
                           creationflags=_NO_WINDOW)
        txt = (r.stdout or b"").decode("utf-8", "replace").strip().splitlines()
        return txt[-1] if txt else "ERROR:empty_output"
    except subprocess.TimeoutExpired:
        return "ERROR:timeout"
    except Exception as exc:  # noqa: BLE001
        return "ERROR:%s" % exc


def _launch_magpie() -> bool:
    exe = magpie_dir() / "Magpie.exe"
    if not exe.is_file():
        return False
    try:
        subprocess.Popen([str(exe)], cwd=str(magpie_dir()), creationflags=_NO_WINDOW,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, close_fds=True)
        _log("已拉起插件内嵌 DLSSNR 引擎（%s）" % magpie_dir())
        return True
    except Exception as exc:
        _log("拉起引擎失败：%s" % exc)
        return False


def _park_and_wait_ready(timeout: float = 20.0, live=None) -> dict | None:
    """Popen 之后：20ms 高频轮询，主窗口一出现就 park，直到 UIA 树就绪。

    Magpie 在窗口创建后还会应用 windowPos / 抢一次前台，可能把窗口拉回屏幕，
    所以这里不是「移一次就完」，而是持续 park 直到 UIA probe 返回 READY。
    live() 为 False（被 stop 作废）时立刻返回 None。
    """
    end = time.time() + timeout
    seen: int | None = None
    while time.time() < end:
        if live is not None and not live():
            return None
        for h in _all_main_windows():
            _park_window(h)
            if seen is None:
                seen = h
        if seen:
            r = _uia_call(seen, "probe", timeout=2.5)
            if r == "READY" or r.startswith("ALREADY_RUNNING"):
                _park_window(seen)
                return _main_window() or {"hwnd": seen}
        time.sleep(0.02 if seen is None else 0.25)
    return None


def _takeover_loop() -> None:
    """守护：只要引擎归我们管，就持续把主窗口按在屏幕外。

    Magpie 在倒计时结束、缩放开始、托盘交互时都可能重新激活主窗口并按
    windowPos 拉回屏幕；这里每 300ms 兜一次底，保证用户全程看不到 Magpie UI。
    只做观测 + park，不再主动补拉实例（会和 start() 的 kill+launch 抢锁）。
    """
    tick = 0
    while _desired:
        _park_all_main_windows()
        tick += 1
        if tick % 10 == 0:   # 每 3 秒才做一次较重的权限检查
            pids = magpie_pids()
            if pids and any(integrity(p) == "High" for p in pids):
                _log("检测到管理员权限的引擎实例，自动控制不可用")
        time.sleep(0.3)


def enable_takeover(on: bool) -> None:
    global _desired, _takeover_thread
    _desired = bool(on)
    if _desired and (_takeover_thread is None or not _takeover_thread.is_alive()):
        _takeover_thread = threading.Thread(target=_takeover_loop, daemon=True)
        _takeover_thread.start()


def needs_manual_exit() -> bool:
    """是否存在「管理员权限、宿主无法控制」的 Magpie 实例。"""
    return any(integrity(pid) == "High" for pid in magpie_pids())


# ---------------------------------------------------------------------------
# SendInput：Magpie 默认缩放热键 Win+F11（config: shortcuts.scale = 2170
# = (MOD_WIN 0x08 << 8) | VK_F11 0x7A）。再按一次停止缩放。
# ---------------------------------------------------------------------------
class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_void_p)]


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_void_p)]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]


class _UNION(ctypes.Union):
    _fields_ = [("ki", _KEYBDINPUT), ("mi", _MOUSEINPUT), ("hi", _HARDWAREINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _UNION)]


def _send_key(vk: int, up: bool = False) -> int:
    inp = _INPUT()
    inp.type = 1
    inp.u.ki = _KEYBDINPUT(vk, 0, 0x0002 if up else 0, 0, None)
    return _u32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(_INPUT))


def send_scale_hotkey() -> bool:
    """发送 Ctrl+Alt+F11（engine 的缩放热键，见 HOTKEY_CODE）。"""
    _send_key(VK_CONTROL)
    _send_key(VK_MENU)
    _send_key(VK_F11)
    time.sleep(0.08)
    _send_key(VK_F11, True)
    _send_key(VK_MENU, True)
    _send_key(VK_CONTROL, True)
    return True


_WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)


def focus_target(title: str) -> bool:
    """把播放器窗口强制置前：Magpie 缩放的是「当前前台窗口」，不置前会抓错窗口。

    单靠 SetForegroundWindow 会被 Windows 的前台锁拒绝（引擎启动时会自己抢
    一次前台），所以这里走标准的 AttachThreadInput 提权路径。
    """
    title = (title or "").strip()
    if not title:
        return False
    hits: list[int] = []

    def cb(h, _l):
        if not _u32.IsWindowVisible(h):
            return True
        n = _u32.GetWindowTextLengthW(h)
        if n <= 0:
            return True
        buf = ctypes.create_unicode_buffer(n + 1)
        _u32.GetWindowTextW(h, buf, n + 1)
        if buf.value.startswith(title[:12]):
            hits.append(h)
        return True

    _u32.EnumWindows(_WNDENUMPROC(cb), 0)
    if not hits:
        return False
    h = hits[0]
    _u32.ShowWindow(h, 9)  # SW_RESTORE

    SWP_NOSIZE, SWP_NOMOVE, SWP_SHOWWINDOW = 0x0001, 0x0002, 0x0040
    HWND_TOPMOST, HWND_NOTOPMOST = -1, -2
    cur_tid = _k32.GetCurrentThreadId()

    for _ in range(3):
        if _u32.GetForegroundWindow() == h:
            return True
        fg = _u32.GetForegroundWindow()
        fg_tid = _u32.GetWindowThreadProcessId(fg, None)
        target_tid = _u32.GetWindowThreadProcessId(h, None)
        attached: list[int] = []
        for tid in {fg_tid, target_tid}:
            if tid and tid != cur_tid and _u32.AttachThreadInput(cur_tid, tid, True):
                attached.append(tid)
        try:
            # 置顶再取消置顶是绕开前台锁最稳的一招
            _u32.SetWindowPos(h, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOSIZE | SWP_NOMOVE | SWP_SHOWWINDOW)
            _u32.SetWindowPos(h, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_NOSIZE | SWP_NOMOVE | SWP_SHOWWINDOW)
            _u32.BringWindowToTop(h)
            _u32.SetForegroundWindow(h)
            _u32.SetFocus(h)
            _u32.SwitchToThisWindow(h, True)
        finally:
            for tid in attached:
                _u32.AttachThreadInput(cur_tid, tid, False)
        time.sleep(0.5)
        if _u32.GetForegroundWindow() == h:
            return True
    return _u32.GetForegroundWindow() == h


# ---------------------------------------------------------------------------
# 无界面触发：屏幕外主窗 + UIA Invoke 点击「延时启用 → 开始」
# ---------------------------------------------------------------------------
# 逆向结论（实测，勿改回旧方案）：
#   * Magpie Experimental 0.6.10 无命令行参数；profiles 里不存在 autoScale /
#     trigger / launch 字段，写进去会被当未知键丢弃。
#   * SendInput 缩放热键被 WH_KEYBOARD_LL 的 LLKHF_INJECTED 过滤，无效。
#   * SW_HIDE 主窗后 UIA 树只剩 6 个系统节点，Invoke 失效；
#     WS_EX_LAYERED 透明化 / SetWindowRgn 裁剪 / PostMessage 到 XAML 子窗
#     三种「隐形点击」都会破坏 WinUI 输入桥，实测点击不触发。
#   * 唯一可行：主窗保持 WS_VISIBLE 但 SetWindowPos 到虚拟桌面之外
#     (-3200,-3200)。UIA 树完整保留 117 个节点，InvokePattern::Invoke 有效。
#     Magpie 运行时不会把窗口拉回（只有启动读 windowPos 时会 clamp）。
#   * Invoke 之后 Magpie 主窗会短暂成为前台，倒计时结束抓的是「前台窗口」，
#     所以必须把前台交还全屏播放器（_focus_player_window）。

_MOUSE_LEFTDOWN, _MOUSE_LEFTUP = 0x0002, 0x0004


def _enum_engine_windows() -> list[dict]:
    pids = set(magpie_pids())
    out: list[dict] = []
    if not pids:
        return out
    EP = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

    def cb(h, _l):
        pid = wintypes.DWORD()
        _u32.GetWindowThreadProcessId(h, ctypes.byref(pid))
        if pid.value in pids:
            cls = ctypes.create_unicode_buffer(256)
            _u32.GetClassNameW(h, cls, 256)
            title = ctypes.create_unicode_buffer(512)
            _u32.GetWindowTextW(h, title, 512)
            r = wintypes.RECT()
            _u32.GetWindowRect(h, ctypes.byref(r))
            out.append({"hwnd": h, "pid": pid.value, "class": cls.value,
                        "title": title.value, "visible": bool(_u32.IsWindowVisible(h)),
                        "rect": (r.left, r.top, r.right - r.left, r.bottom - r.top)})
        return True

    _u32.EnumWindows(EP(cb), 0)
    return out


def _main_window() -> dict | None:
    for r in _enum_engine_windows():
        if r["class"] == "Magpie_Main":
            return r
    return None


def _scaling_windows() -> list[dict]:
    """Magpie 缩放输出窗口：类名 Window_Magpie_<GUID>，铺满目标显示器。"""
    return [r for r in _enum_engine_windows()
            if r["class"].startswith("Window_Magpie_") and r["visible"]
            and r["rect"][2] > 600 and r["rect"][3] > 400]


def _mouse_click(x: int, y: int) -> None:
    _u32.SetCursorPos(int(x), int(y))
    time.sleep(0.08)
    _u32.mouse_event(_MOUSE_LEFTDOWN, 0, 0, 0, 0)
    time.sleep(0.06)
    _u32.mouse_event(_MOUSE_LEFTUP, 0, 0, 0, 0)
    time.sleep(0.12)


def _focus_player_window(title: str) -> bool:
    """把播放器窗口置为前台（倒计时结束时 Magpie 抓的是前台窗口）。

    不用 focus_target()：它会对最大化的播放器做 SW_RESTORE 导致退出全屏，
    且 SetWindowPos 传整数 -1/-2 会被 ctypes 当成非法句柄。这里只做
    SetForegroundWindow + 一次真实鼠标点击（真实点击天然获得前台权限）。
    """
    # 独立枚举所有可见顶层窗口（不限引擎进程）
    EP = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    allrows: list[dict] = []

    def cb(h, _l):
        if not _u32.IsWindowVisible(h):
            return True
        cls = ctypes.create_unicode_buffer(256)
        _u32.GetClassNameW(h, cls, 256)
        txt = ctypes.create_unicode_buffer(512)
        _u32.GetWindowTextW(h, txt, 512)
        r = wintypes.RECT()
        _u32.GetWindowRect(h, ctypes.byref(r))
        allrows.append({"hwnd": h, "class": cls.value, "title": txt.value,
                        "rect": (r.left, r.top, r.right - r.left, r.bottom - r.top)})
        return True

    _u32.EnumWindows(EP(cb), 0)
    key = (title or "").strip()[:12]
    cand = [r for r in allrows if r["rect"][2] > 800 and r["rect"][3] > 600
            and r["class"].startswith("Chrome_WidgetWin")
            and (not key or r["title"].startswith(key))]
    if not cand:
        cand = [r for r in allrows if r["rect"][2] > 800 and r["rect"][3] > 600
                and r["class"].startswith("Chrome_WidgetWin")]
    if not cand:
        return False
    t = cand[0]
    _u32.SetForegroundWindow(t["hwnd"])
    rx, ry, rw, rh = t["rect"]
    _mouse_click(rx + int(rw * 0.58), ry + int(rh * 0.90))
    return True


def _ui_trigger_start(title: str, timeout: float = 14.0, live=None) -> dict:
    """用 UIA 在屏幕外主窗上点击「开始」，全程 Magpie 界面不可见。"""
    m = _main_window()
    if not m:
        return {"ok": False, "error": "引擎主窗口 Magpie_Main 未出现"}
    h = m["hwnd"]
    _park_window(h)

    if live is not None and not live():
        return {"ok": False, "cancelled": True, "error": "启动已取消"}
    # 调用前 _park_and_wait_ready 已确认 UIA 树 READY，Invoke 应当一次命中；
    # 给 6 秒足够，也避免 stop() 等待启动线程时被这个子进程拖住太久。
    r = _uia_call(h, "start", timeout=6.0)
    px, py = _park_window(h)
    _log("UIA 触发结果：%s（主窗仍停在 %d,%d）" % (r, px, py))
    if r not in ("OK", "ALREADY_RUNNING"):
        return {"ok": False, "error": "UIA 无界面触发失败：%s" % r}

    # 倒计时 3 秒内把前台交还全屏播放器；这期间持续 park，杜绝主窗闪现
    focused = _focus_player_window(title)
    _log("已把播放窗口置前：%s" % focused)

    end = time.time() + timeout
    while time.time() < end:
        if live is not None and not live():
            return {"ok": False, "cancelled": True, "error": "启动已取消"}
        _park_all_main_windows()
        wins = _scaling_windows()
        if wins:
            _park_all_main_windows()
            return {"ok": True, "scaling_window": hex(wins[0]["hwnd"]),
                    "rect": wins[0]["rect"], "msg": "已无界面触发真 DLSSNR 缩放"}
        time.sleep(0.25)
    return {"ok": False, "error": "UIA 已触发但未见缩放输出窗口（倒计时内前台窗口可能不对）"}


# ---------------------------------------------------------------------------
# 状态：窗口探测 + Magpie 日志
# ---------------------------------------------------------------------------
def _log_events(tail_bytes: int = 200000) -> list[str]:
    p = log_path()
    if not p.is_file():
        return []
    try:
        with p.open("rb") as f:
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - tail_bytes))
            return f.read().decode("utf-8", "replace").splitlines()
    except Exception:
        return []


def status() -> dict:
    lines = _log_events()
    log_scaling = False
    feature18 = False
    passes = 0
    source = ""
    last = ""
    for ln in lines:
        if "缩放开始" in ln:
            log_scaling = True
        elif "缩放结束" in ln:
            log_scaling = False
        if "DLSSNR STATUS" in ln and "created=true" in ln:
            feature18 = True
            m = re.search(r"sourceSize=(\d+)x(\d+)", ln)
            if m:
                source = m.group(0)
        m = re.search(r"DLSSNR chain: passes=(\d+)", ln)
        if m:
            passes = int(m.group(1))
        if ln.startswith("20"):
            last = ln[:120]
    wins = _scaling_windows()
    pids = magpie_pids()
    with _OP_LOCK:
        pending = _BUSY
        last_result = _LAST_RESULT
    return {
        "ok": True,
        "installed": installed(),
        "dir": str(magpie_dir()),
        "pids": pids,
        "integrity": [integrity(x) for x in pids],
        "needs_manual_exit": needs_manual_exit(),
        # 以「缩放输出窗口存在」为唯一准据：日志里的「缩放开始」不会在 kill
        # 后立刻被「缩放结束」抵消，继续沿用会误报仍在缩放。
        "scaling": bool(wins),
        "log_scaling": log_scaling,
        "scaling_windows": [hex(w["hwnd"]) for w in wins],
        # 这两个是「当前真的在渲染」的标记，不是「日志里曾经出现过」：
        # 引擎被 kill 后必须一起归零，否则状态看起来像还在跑。
        "ngx_feature18": bool(wins) and feature18,
        "ngx_passes": passes if wins else 0,
        "source": source,
        "pending": pending,
        "last_result": last_result,
        "last_log": last,
    }


# ---------------------------------------------------------------------------
# 对插件暴露的四个动作
# ---------------------------------------------------------------------------
def capabilities() -> dict:
    return {
        "ok": True,
        "installed": installed(),
        "dir": str(magpie_dir()),
        "engine": "Magpie Experimental 0.6.10 · nvngx_dlssnr.dll Feature 18 (D3D12, 3-pass)",
        "note": ("真 NGX 神经降噪/细节重建，不是色彩滤镜；引擎位于插件私有目录 "
                 "plugins/dlss5/engine。宿主把 Magpie 主窗口移到屏幕外后，通过 "
                 "UI Automation 的 InvokePattern 点击「延时启用 → 开始」触发，"
                 "用户全程看不到 Magpie 界面。缩放输出窗口由引擎全屏呈现，"
                 "关闭时随引擎一并移除。"),
        "ngx_max_passes": 3,
        "trigger": "uia-invoke-offscreen-window",
    }


_engine_fp: str | None = None      # 当前运行中引擎启动时读到的配置指纹
_HOTKEY_ID = 9911
_OP_LOCK = threading.RLock()
_BUSY = False                     # 后台启动线程是否在工作
_CANCEL = False                   # stop() 时中止尚未完成的启动
_LAST_RESULT: dict | None = None
_START_THREAD: threading.Thread | None = None
# 世代计数器：start() / stop() 都会 +1。后台启动线程只认自己那一代，
# 一旦 stop()（或新的 start()）把它作废，就必须立刻收手，绝不能把已经
# 被停掉的引擎又拉起来 —— 这是「退出全屏后渲染必须真的关掉」的关键。
_GEN = 0


def _config_fingerprint(params: dict, mode_index: int) -> str:
    raw = json.dumps({"p": params, "m": mode_index}, ensure_ascii=False, sort_keys=True)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _kill_engine() -> bool:
    pids = magpie_pids()
    if not pids:
        return True
    for pid in pids:
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True,
                           timeout=8, creationflags=_NO_WINDOW)
        except Exception as exc:
            _log("结束引擎 %s 失败：%s" % (pid, exc))
    for _ in range(20):
        if not magpie_pids():
            return True
        time.sleep(0.25)
    return not magpie_pids()


def _hotkey_free() -> bool:
    """Win+F11 是否还没被任何进程占用（False 说明引擎已经注册了它）。"""
    ok = _u32.RegisterHotKey(None, _HOTKEY_ID, HOTKEY_MODS, VK_F11)
    if ok:
        _u32.UnregisterHotKey(None, _HOTKEY_ID)
        return True
    return False


def _wait_engine_ready(timeout: float = 20.0) -> bool:
    """等引擎把 Win+F11 注册下来，这是「WinUI 起来并且配置已加载」的可观测信号。"""
    end = time.time() + timeout
    while time.time() < end:
        if magpie_pids() and not _hotkey_free():
            return True
        time.sleep(0.4)
    return False


def _do_start(payload: dict, gen: int) -> None:
    """后台完成全部慢动作：写配置 → 重启引擎 → UIA 点「开始」→ 等缩放窗口。

    前端 fetch 只有 6 秒超时，而 NGX 初始化 + 3 秒倒计时需要 8 秒以上，
    所以 start() 立即返回 pending，由这里异步落地，status() 可查结果。
    gen 是启动世代：stop() / 新 start() 会把它作废，本线程必须在每个阶段
    检查 live() 并立刻收手，否则会出现「开关已关但引擎又自己起来」。
    """
    global _engine_fp, _BUSY, _LAST_RESULT

    def live() -> bool:
        with _OP_LOCK:
            return gen == _GEN and not _CANCEL

    try:
        if not live():
            return
        if not installed():
            _LAST_RESULT = {"ok": False, "error": "未找到内嵌 DLSSNR 引擎：plugins/dlss5/engine 不完整"}
            return
        fields = (payload or {}).get("fields") or {}
        r = ensure_config(fields)
        if not r.get("ok"):
            _LAST_RESULT = r
            return
        fp = _config_fingerprint(r.get("params") or {}, r.get("mode_index", -1))
        pids = magpie_pids()
        if not live():
            return
        if pids and _engine_fp == fp and status()["scaling"]:
            _LAST_RESULT = {"ok": True, "mode": r["mode_index"], "msg": "缩放已在运行"}
            return
        if pids:
            _log("重启内嵌引擎以应用最新 DLSSNR 参数")
            _kill_engine()
            time.sleep(1.5)
        if not live():
            return
        _launch_magpie()
        # 主窗口一出现就 park 到屏幕外，并持续 park 直到 UIA 树就绪。
        # 这一步是「不显示 Magpie UI」的核心，绝不能换成 SW_HIDE / 最小化。
        if not _park_and_wait_ready(20.0, live):
            if live():
                _LAST_RESULT = {"ok": False, "error": "内嵌 DLSSNR 引擎未能就绪（主窗口或 UIA 树未出现）"}
                _kill_engine()
            return
        if not live():
            return
        _engine_fp = fp
        enable_takeover(True)
        if needs_manual_exit():
            _LAST_RESULT = {"ok": False, "needs_manual_exit": True,
                            "error": "检测到管理员权限的引擎实例，请从托盘完全退出一次"}
            return
        res = _ui_trigger_start((payload or {}).get("title") or "", live=live)
        if not live():
            return
        out = {"ok": bool(res.get("ok")), "mode": r["mode_index"]}
        out.update({k: v for k, v in res.items() if k != "ok"})
        _LAST_RESULT = out
        _log("启动结果：%s" % json.dumps(out, ensure_ascii=False))
    except Exception as exc:  # noqa: BLE001 - 后台线程绝不能把异常抛给宿主
        _LAST_RESULT = {"ok": False, "error": "启动异常：%s" % exc}
        _log("启动异常：%s" % exc)
    finally:
        with _OP_LOCK:
            if gen == _GEN:
                _BUSY = False


def start(payload: dict) -> dict:
    global _BUSY, _CANCEL, _LAST_RESULT, _START_THREAD, _GEN
    with _OP_LOCK:
        if _BUSY:
            return {"ok": True, "pending": True, "msg": "内嵌 DLSSNR 引擎正在启动"}
        _GEN += 1
        gen = _GEN
        _BUSY = True
        _CANCEL = False
        _LAST_RESULT = None
        t = threading.Thread(target=_do_start, args=(payload or {}, gen), daemon=True)
        _START_THREAD = t
        t.start()
    return {"ok": True, "pending": True,
            "msg": "已拉起插件内嵌 DLSSNR 引擎并触发缩放（约 6–10 秒生效）"}


def stop(payload: dict) -> dict:
    global _engine_fp, _CANCEL, _LAST_RESULT, _BUSY, _GEN, _START_THREAD
    enable_takeover(False)
    with _OP_LOCK:
        _GEN += 1          # 立刻作废正在跑的启动线程
        _CANCEL = True
        _LAST_RESULT = None
        t = _START_THREAD
    # 等启动线程看到世代变化后自行收手，再统一 kill：避免「stop 已经执行完，
    # 旧线程却又 _launch_magpie() 把引擎拉起来」的竞态（实测出现过：开关已
    # 关闭但缩放窗口仍在）。线程内每个阶段都会检查 live()，通常 <1s 退出。
    if t is not None and t.is_alive():
        t.join(timeout=20.0)
    _kill_engine()
    with _OP_LOCK:
        _BUSY = False
    _engine_fp = None
    return {"ok": True, "msg": "已结束内嵌 DLSSNR 引擎，缩放输出窗口已移除"}


def update(payload: dict) -> dict:
    global _engine_fp
    with _OP_LOCK:
        if _BUSY:
            return {"ok": True, "deferred": True, "msg": "引擎启动中，参数稍后生效"}
    fields = (payload or {}).get("fields") or {}
    r = ensure_config(fields)
    if not r.get("ok"):
        return r
    fp = _config_fingerprint(r.get("params") or {}, r.get("mode_index", -1))
    if _engine_fp != fp:
        _engine_fp = None
        if status()["scaling"]:
            # Magpie 只在启动时读配置：参数变了就异步重启并重新触发
            return start(payload)
    return {"ok": True, "restarted": False, "mode": r["mode_index"]}


def remount(payload: dict) -> dict:
    global _engine_fp
    _engine_fp = None
    return start(payload)
