# -*- coding: utf-8 -*-
"""DLSS 5 播放器增强插件 —— 设备与运行库能力探测。

宿主通过 ``GET /api/plugins/dlss5/capabilities`` 调用 ``capabilities()``，
面板据此决定「总开关」默认状态、「渲染后端」可选项与显卡信息展示。

探测三源合并（对应方案书 8.1）
------------------------------
1. ``Win32_VideoController``（CIM）：全部适配器、厂商 ID、Windows 驱动版本
2. ``nvidia-smi``：精确的 compute capability 与 NVIDIA 驱动版本
3. 运行库文件：``bridge/runtime/`` 下用户自备的 DLL，以及系统目录里的官方副本

设计约束
--------
- 只读硬件信息，不访问网络，不写 ``save_proj/``，不修改任何文件
- 探测结果缓存 10 分钟，避免每次开面板都拉起 PowerShell
- 任一步骤失败都退化为「不可用」，绝不影响播放器本身
"""
from __future__ import annotations

import atexit
import json
import importlib.util
import mmap
import os
import re
import struct
import subprocess
import threading
import time
from pathlib import Path

PLUGIN_VERSION = "0.3.0"

# Magpie 真 NGX 引擎（同目录模块）。插件宿主用 importlib 按文件加载
# plugin.py，没有包上下文，因此显式按路径加载，保证两种加载方式都能用。
try:
    _spec = importlib.util.spec_from_file_location(
        "_gscd_magpie_engine", str(Path(__file__).with_name("magpie_engine.py")))
    _magpie = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_magpie)  # type: ignore[union-attr]
except Exception as _exc:  # 引擎缺失时只是该模式不可用，不影响原有内置滤镜
    _magpie = None
    print("[dlss5] Magpie 引擎加载失败：%s" % _exc, flush=True)

# 面板精简后不再有「渲染引擎」下拉：引擎固定为插件内嵌的 Magpie 真 NGX
# DLSSNR。保留变量只为 filter_status 的兼容字段，永远不再切回 builtin。
_ENGINE = "magpie"

# 官方 DLSS 5（NR）在 RTX 50 系 + 驱动 >= 616.56 才可用
_MIN_DRIVER_RTX50 = 616.56

_CACHE_TTL = 600.0
_CACHE: dict = {"at": 0.0, "data": None}
_LOCK = threading.RLock()
_NO_WINDOW = 0x08000000 if os.name == "nt" else 0

_BACKEND_LABELS = {
    "ngx_official": "NVIDIA 官方 DLSS NR",
    "ngx_community": "NVIDIA 社区 DLSS NR",
    "fsr": "AMD FSR 超分",
    "xess": "Intel XeSS 超分",
    "webgpu": "兼容模式（WebGPU）",
}


# ---------------------------------------------------------------------------
# 外部命令
# ---------------------------------------------------------------------------

def _run(cmd: list[str], timeout: float) -> str:
    """执行只读命令并返回 stdout；任何异常都返回空串（探测失败即降级）。"""
    try:
        proc = subprocess.run(
            cmd, capture_output=True, timeout=timeout,
            creationflags=_NO_WINDOW, text=True, encoding="utf-8", errors="replace",
        )
        return proc.stdout or ""
    except Exception:  # noqa: BLE001 - 探测失败不能抛给上层
        return ""


def _cim_adapters() -> list[dict]:
    """读取显卡适配器列表（名称 / Windows 驱动版本 / 显存 / PNP ID）。"""
    ps = (
        "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8;"
        "Get-CimInstance Win32_VideoController | "
        "Select-Object Name,DriverVersion,AdapterRAM,PNPDeviceID,Status | "
        "ConvertTo-Json -Compress"
    )
    out = _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], 8.0)
    out = out.strip()
    if not out:
        return []
    try:
        data = json.loads(out)
    except ValueError:
        return []
    if isinstance(data, dict):
        data = [data]
    return [d for d in data if isinstance(d, dict)]


def _nvidia_smi() -> dict:
    """取 NVIDIA 驱动版本与 compute capability；无 N 卡或无驱动时返回空。"""
    out = _run([
        "nvidia-smi",
        "--query-gpu=name,driver_version,compute_cap,memory.total",
        "--format=csv,noheader,nounits",
    ], 5.0).strip()
    if not out:
        return {}
    first = out.splitlines()[0]
    parts = [p.strip() for p in first.split(",")]
    if len(parts) < 4:
        return {}
    try:
        vram = int(float(parts[3]))
    except ValueError:
        vram = 0
    return {"name": parts[0], "driver": parts[1], "cc": parts[2], "vram_mb": vram}


# ---------------------------------------------------------------------------
# 归一化
# ---------------------------------------------------------------------------

def _vendor_of(pnp: str, name: str) -> str:
    pnp = (pnp or "").upper()
    if "VEN_10DE" in pnp:
        return "nvidia"
    if "VEN_1002" in pnp:
        return "amd"
    if "VEN_8086" in pnp:
        return "intel"
    low = (name or "").lower()
    if "nvidia" in low or "geforce" in low or "rtx" in low:
        return "nvidia"
    if "amd" in low or "radeon" in low:
        return "amd"
    if "intel" in low or "arc" in low:
        return "intel"
    return "unknown"


def _driver_from_windows(v: str) -> str:
    """把 Windows 驱动版本 ``32.0.15.6156`` 换算成 NVIDIA 版本 ``561.56``。

    规则：第三段取个位为百位，第四段前两位为十位、后两位为小数。
    例 31.0.15.3699 → 536.99 / 32.0.15.6156 → 561.56。
    """
    try:
        seg = [int(x) for x in str(v).split(".")]
    except ValueError:
        return str(v or "")
    if len(seg) < 4:
        return str(v or "")
    major = seg[2] % 10
    minor = seg[3]
    return "%d.%02d" % (major * 100 + minor // 100, minor % 100)


def _cc_from_name(name: str) -> str:
    """按型号名推断 compute capability（nvidia-smi 未提供时兜底）。"""
    n = (name or "").upper()
    if re.search(r"RTX\s*50\d0|B\d00", n):
        return "12.0"
    if re.search(r"RTX\s*40\d0|L40|RTX\s*6000 ADA", n):
        return "8.9"
    if re.search(r"RTX\s*30\d0|A\d000|RTX\s*A\d000", n):
        return "8.6"
    if re.search(r"RTX\s*20\d0|GTX\s*16\d0|T\d000", n):
        return "7.5"
    return ""


def _arch_of(cc_major: float) -> str:
    if cc_major >= 10.0:
        return "Blackwell"
    if cc_major >= 8.9:
        return "Ada Lovelace"
    if cc_major >= 8.0:
        return "Ampere"
    if cc_major >= 7.5:
        return "Turing"
    return ""


def _series_of(cc_major: float) -> str:
    """给用户看的显卡系列名，用于运行库选择提示。"""
    if cc_major >= 10.0:
        return "RTX 50 系"
    if cc_major >= 8.9:
        return "RTX 40 系"
    if cc_major >= 8.0:
        return "RTX 30 系"
    if cc_major >= 7.5:
        return "RTX 20 系"
    return "该显卡"


def _ver_tuple(text: str) -> tuple:
    nums = re.findall(r"\d+", str(text or ""))
    return tuple(int(x) for x in nums[:4]) if nums else ()


def _ver_ge(a: str, b: float) -> bool:
    """版本比较：a >= b（b 形如 616.56）。"""
    ta = _ver_tuple(a)
    tb = _ver_tuple(str(b))
    if not ta:
        return False
    n = max(len(ta), len(tb))
    ta = ta + (0,) * (n - len(ta))
    tb = tb + (0,) * (n - len(tb))
    return ta >= tb


# ---------------------------------------------------------------------------
# 运行库
# ---------------------------------------------------------------------------

def _runtime_dirs() -> list[Path]:
    here = Path(__file__).resolve().parent
    return [here / "bridge" / "runtime", here / "bridge"]


def _find_local_dll() -> dict:
    """在插件目录内寻找用户自备的 DLSS NR 运行库。"""
    for base in _runtime_dirs():
        if not base.is_dir():
            continue
        for name in ("nvngx_dlssnr.dll", "nvngx_dlssnr_310.dll", "nvngx_dlssnr_sf.dll"):
            p = base / name
            if p.is_file():
                return {"path": str(p), "name": name, "size_mb": round(p.stat().st_size / 1048576, 1)}
        for p in sorted(base.glob("nvngx_dlssnr*.dll")):
            if p.is_file():
                return {"path": str(p), "name": p.name, "size_mb": round(p.stat().st_size / 1048576, 1)}
    return {}


def _find_system_dll() -> dict:
    """系统目录里的官方运行库（新版驱动可能自带）。"""
    root = os.environ.get("SystemRoot", r"C:\Windows")
    for name in ("nvngx_dlssnr.dll", "nvngx.dll"):
        p = Path(root) / "System32" / name
        if p.is_file():
            return {"path": str(p), "name": name, "size_mb": round(p.stat().st_size / 1048576, 1)}
    return {}


# ---------------------------------------------------------------------------
# 主探测
# ---------------------------------------------------------------------------

def _detect() -> dict:
    adapters = _cim_adapters()
    smi = _nvidia_smi()

    # 主适配器：优先 NVIDIA（DISPLAY 类里可能同时存在核显），否则显存最大者
    primary = None
    for a in adapters:
        if _vendor_of(a.get("PNPDeviceID") or "", a.get("Name") or "") == "nvidia":
            primary = a
            break
    if primary is None and adapters:
        primary = max(adapters, key=lambda x: int(x.get("AdapterRAM") or 0))

    name = (primary or {}).get("Name") or ""
    pnp = (primary or {}).get("PNPDeviceID") or ""
    vendor = _vendor_of(pnp, name)
    if smi.get("name"):
        name = smi["name"]
        vendor = "nvidia"

    driver_raw = smi.get("driver") or (primary or {}).get("DriverVersion") or ""
    driver = driver_raw if smi.get("driver") else _driver_from_windows(driver_raw)
    cc = smi.get("cc") or _cc_from_name(name)
    try:
        vram = int(smi.get("vram_mb") or 0) or int(((primary or {}).get("AdapterRAM") or 0) // 1048576)
    except (TypeError, ValueError):
        vram = 0

    cc_major = 0.0
    try:
        cc_major = float(str(cc).split(".")[0]) if cc else 0.0
    except ValueError:
        cc_major = 0.0

    # v1.45.0：浏览器内 WebGL2 注入方案已废弃，改用 Magpie 式 Windows 窗口滤镜。
    # 不再有「渲染后端」下拉（用户反馈长期只能落到 WebGPU 兼容模式、其它都用不了），
    # 硬件探测只用于展示显卡信息，默认开关只取决于滤镜进程是否就绪。
    filter_exe = Path(__file__).resolve().parent / "filter" / "gscd_filter.exe"
    filter_ready = filter_exe.is_file()
    magpie_ok = bool(_magpie and _magpie.installed())
    backends = [
        {
            "id": "windows_filter",
            "label": "Windows 屏幕合成滤镜（D3D11 1–5 pass 算法滤镜）",
            "available": filter_ready,
            "reason": "" if filter_ready else "未找到 gscd_filter.exe：请在 plugins/dlss5/filter 运行 build.bat",
        },
        {
            "id": "magpie_ngx",
            "label": "Magpie 真 DLSSNR（NGX Feature 18 · AI 神经重建，最多 3 层）",
            "available": magpie_ok,
            "reason": "" if magpie_ok else "未找到 Magpie 实验版：请设置 GSCD_MAGPIE_DIR 指向 Magpie-Experimental-x64 目录",
        },
    ]
    default_enabled = bool(filter_ready or magpie_ok)
    note = ("插件内嵌 Magpie Experimental 0.6.10 引擎（plugins/dlss5/engine），"
            "直接调用 nvngx_dlssnr.dll 的 NGX Feature 18 做 D3D12 神经重建："
            "3 pass 残差结构重建 + 光流时域累积，人物面部/发丝/织物为 AI 重建而非调色。"
            "引擎主窗口一启动就被移到屏幕外，由 UI Automation 无界面触发缩放，"
            "用户全程看不到 Magpie 界面；输出窗口铺满主显示器；"
            "关闭滤镜即结束引擎，不会留下黑块。"
            if magpie_ok else "滤镜进程尚未编译：请在 plugins/dlss5/filter 运行 build.bat")

    return {
        "probe": "real",
        "gpu": {
            "name": name,
            "vendor": vendor,
            "arch": _arch_of(cc_major),
            "cc": cc,
            "vram_mb": vram,
            "driver": driver,
            "pnp": pnp,
        },
        "backends": backends,
        "recommended": "magpie_ngx" if magpie_ok else "windows_filter",
        "default_enabled": default_enabled,
        "dll_status": "ngx_ready" if magpie_ok else ("filter_ready" if filter_ready else "filter_missing"),
        "hotkey": "F6",
        "browser_enhance": False,
        "filter_ready": filter_ready,
        "magpie_ready": magpie_ok,
        "magpie_dir": str(_magpie.magpie_dir()) if _magpie else "",
        "capture": "screen",
        "note": note + ("" if (adapters or smi) else "；未读到显卡信息（可能运行在虚拟机或远程桌面）"),
    }


def capabilities(force: bool = False) -> dict:
    """返回能力探测结果（缓存 10 分钟；``force=True`` 强制重探）。"""
    with _LOCK:
        now = time.time()
        if not force and _CACHE["data"] is not None and now - _CACHE["at"] < _CACHE_TTL:
            return _CACHE["data"]
        try:
            data = _detect()
        except Exception as exc:  # noqa: BLE001 - 探测失败也要给出可用结构
            data = {
                "probe": "error",
                "gpu": {"name": "", "vendor": "unknown", "arch": "", "cc": "", "vram_mb": 0, "driver": ""},
                "backends": [],
                "recommended": "windows_filter",
                "default_enabled": False,
                "dll_status": "unknown",
                "hotkey": "F6",
                "filter_ready": False,
                "capture": "screen",
                "note": "探测异常：" + str(exc),
            }
        _CACHE["data"] = data
        _CACHE["at"] = now
        return data


# ==============================================================================
# Windows 屏幕合成滤镜（v1.46）—— 屏幕合成捕获 + D3D11 多层 + 置顶叠加
#
# 输入不再是 WGC 窗口纹理（Chromium 硬件视频层拿不到，实测会得到全黑），
# 而是 DWM 合成后的屏幕矩形，天然包含视频层；叠加窗口自身被
# WDA_EXCLUDEFROMCAPTURE 排除，所以不会递归、不会越滤越黑。
#
# 参数不通过 HTTP 传，而是写进命名共享内存，滤镜进程每帧比对序号读取：
#   struct "<15i15fi128s" = 252 字节（详见 filter/gscd_filter.cpp 的 FilterState）
# Python 写 / C++ 读，零轮询开销，参数变化下一帧即生效。
# ==============================================================================

_SHM_NAME = "Local\\GSCD_DLSS5_FILTER_STATE"
_SHM_SIZE = 256
_STATE_FMT = "<15i15fi128s"
_FILTER_DIR = Path(__file__).resolve().parent / "filter"
_FILTER_EXE = _FILTER_DIR / "gscd_filter.exe"

_TEMPORAL_TABLE = (0.0, 0.28, 0.46, 0.62, 0.78)


def _default_filter_state() -> dict:
    return {
        "active": 0, "exit_flag": 0, "pid": 0,
        "rect": (0, 0, 0, 0), "panel": (0, 0, 0, 0),
        # 与 plugin.json 的面板默认值严格一致：温和、自然、每个滑杆刻度都真实有效。
        # 旧版全是 1.0（着色器 saturate 后等于拉满）且肤色保护为 0，画面会过锐。
        "style": 0, "layers": 2, "resolution_percent": 100,
        "intensity": 0.72, "structure": 0.55, "tone": 0.30, "skin": 0.50,
        "temporal": 0.46, "mask": 1.0, "ui_correct": 1.0, "compare": 0.0,
        "low_latency": 0.0, "denoise": 0.35,
        "layer_val": (1.0, 0.82, 0.64, 0.46, 0.28),
        "frame_target": 0, "title": "",
    }


# ---------------------------------------------------------------------------
# v1.46：进程残留清理 + 心跳退出
#
# 旧版用 DETACHED_PROCESS 拉起滤镜，退出完全依赖共享内存握手。主程序一关，
# 共享内存句柄随之销毁，滤镜进程读到的 active 永远是 1、exit_flag 永远是 0，
# 于是带着不透明黑窗口永久残留（用户实测「关掉程序黑色区域还在」）。
#
# 实测发现 Job Object(KILL_ON_JOB_CLOSE) 会把新派生的滤镜进程立即以 rc=5
# 终止，且后台服务反复派生同一 exe 也常被策略拒绝，因此采用三重设计：
#   ① 心跳：后端每 400ms 推进共享内存 seq，滤镜 1.8s 没看到变化即自行销毁
#      窗口退出 —— 主进程正常关闭 / 崩溃 / 被强杀都能覆盖；
#   ② 进程常驻 + 软开关：F6 / 关闭播放器只切 active，滤镜隐藏叠加窗口并
#      低频等待，不再反复启停进程（开关即时、无启动失败、无误残留）；
#   ③ 首次启动时清理所有遗留的 gscd_filter.exe。
# ---------------------------------------------------------------------------


def _log(msg: str) -> None:
    try:
        print("[dlss5-filter] " + msg, flush=True)
    except Exception:  # noqa: BLE001 - 日志失败绝不影响主流程
        pass


def _kill_orphan_filters() -> None:
    """清理上次会话残留的滤镜进程（服务重启后 Popen 句柄已丢失）。"""
    try:
        r = subprocess.run(["taskkill", "/F", "/IM", "gscd_filter.exe"],
                           capture_output=True, timeout=6, creationflags=_NO_WINDOW)
        _log("清理遗留进程 rc=%s" % r.returncode)
    except Exception as exc:  # noqa: BLE001
        _log("清理遗留进程失败：%s" % exc)


class _FilterBridge:
    def __init__(self) -> None:
        self.mm: mmap.mmap | None = None
        self.seq = 0
        self.state = _default_filter_state()
        self.proc: subprocess.Popen | None = None
        self.lock = threading.Lock()
        self._heartbeat_alive = True
        threading.Thread(target=self._heartbeat, daemon=True).start()

    def _heartbeat(self) -> None:
        """主进程存活期间持续推进共享内存 seq。

        这是 daemon 线程：主进程一旦退出（正常关闭 / 崩溃 / 被强杀），线程随之
        终止，seq 停止变化；滤镜进程 3.5 秒后自行销毁窗口并退出。即使 Job
        Object 因权限等原因没建起来，这一条也足以杜绝黑窗口残留。
        """
        while True:
            time.sleep(0.4)
            try:
                self.apply({})
            except Exception:  # noqa: BLE001 - 心跳不能抛异常终止
                pass

    def _ensure_shm(self) -> bool:
        if self.mm is not None:
            return True
        try:
            self.mm = mmap.mmap(-1, _SHM_SIZE, tagname=_SHM_NAME)
            self._write()
            return True
        except Exception:  # noqa: BLE001 - 共享内存创建失败只降级
            self.mm = None
            return False

    def _write(self) -> None:
        """先写奇数序号（写中）→ 写载荷 → 写偶数序号（写完），避免读到撕裂数据。"""
        if self.mm is None:
            return
        st = self.state
        self.seq += 2
        seq = self.seq
        r = tuple(int(v) for v in st["rect"])
        p = tuple(int(v) for v in st["panel"])
        anti = int(st["anti_flicker"]) if "anti_flicker" in st else 2
        temporal = _TEMPORAL_TABLE[max(0, min(4, anti))]
        payload = struct.pack(
            _STATE_FMT,
            seq, int(st["active"]), int(st["exit_flag"]), int(st["pid"]),
            r[0], r[1], r[2], r[3], p[0], p[1], p[2], p[3],
            int(st["style"]), int(st["layers"]), int(st["resolution_percent"]),
            float(st["intensity"]), float(st["structure"]), float(st["tone"]),
            float(st["skin"]), float(temporal), float(st["mask"]),
            float(st["ui_correct"]), float(st["compare"]), float(st["low_latency"]),
            float(st["denoise"]),
            *[float(v) for v in st["layer_val"][:5]],
            int(st["frame_target"]),
            str(st["title"]).encode("utf-16-le")[:126].ljust(128, b"\x00"),
        )
        assert len(payload) == 252, len(payload)
        self.mm[0:4] = struct.pack("<i", seq | 1)
        self.mm[4:252] = payload[4:]
        self.mm[0:4] = struct.pack("<i", seq)

    def apply(self, patch: dict) -> None:
        with self.lock:
            st = self.state
            for k, v in (patch or {}).items():
                if k in st or k == "anti_flicker":
                    st[k] = v
            if not self._ensure_shm():
                return
            self._write()

    def is_running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self) -> dict:
        with self.lock:
            if not _FILTER_EXE.is_file():
                return {"ok": False, "error": "未找到 gscd_filter.exe，请在 plugins/dlss5/filter 运行 build.bat"}
            if not self._ensure_shm():
                return {"ok": False, "error": "共享内存创建失败"}
            # 已存活就复用，只把 active 置 1
            if self.is_running():
                self.state["active"] = 1
                self.state["exit_flag"] = 0
                self._write()
                return {"ok": True, "pid": self.proc.pid, "reused": True}
            # 清掉上次会话（服务重启前）遗留的孤儿滤镜进程：它们带着黑窗口
            # 却已无人能下达退出指令，是新版本启动前必须处理的历史包袱。
            _kill_orphan_filters()
            self.state["active"] = 1
            self.state["exit_flag"] = 0   # 清掉上次 stop 的退出请求
            self._write()
            flags = 0
            if os.name == "nt":
                # 【实测修正】原来用 DETACHED_PROCESS：子进程会脱离宿主的作业对象与
                # 进程树，安全策略/作业对象回收时直接以 rc=5（ERROR_ACCESS_DENIED）
                # 终止，表现为「接口返回进程启动后被终止、屏幕上什么都没有」。
                # 滤镜本来就不需要独立控制台，也不该脱离宿主——它靠心跳自毁，
                # 宿主一退出 1.8 秒内自己收尾，因此改用 CREATE_NO_WINDOW 隐藏窗口
                # 并保留在宿主进程树里（便于统一清理，不再有孤儿进程）。
                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | \
                    getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            try:
                self.proc = subprocess.Popen(
                    [str(_FILTER_EXE)], cwd=str(_FILTER_DIR), creationflags=flags,
                    close_fds=True, stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
            except Exception as exc:  # noqa: BLE001
                self.state["active"] = 0
                self._write()
                return {"ok": False, "error": "启动滤镜失败：%s" % exc}
            _log("start pid=%d flags=0x%X" % (self.proc.pid, flags))
            threading.Thread(target=self._watch_exit, args=(self.proc,), daemon=True).start()
            # 短暂确认进程确实活下来；若被系统策略立即终止，如实返回失败让前端重试，
            # 避免「接口 200 但屏幕上什么都没有」这种假成功。
            time.sleep(0.35)
            if self.proc.poll() is not None:
                rc = self.proc.returncode
                _log("子进程 pid=%d 启动后立刻退出 rc=%s" % (self.proc.pid, rc))
                self.proc = None
                return {"ok": False, "error": "滤镜进程启动后被系统终止（rc=%s）" % rc}
            return {"ok": True, "pid": self.proc.pid, "reused": False}

    @staticmethod
    def _watch_exit(proc) -> None:
        try:
            rc = proc.wait(timeout=6.0)
        except Exception:  # noqa: BLE001 - 仍在运行
            _log("子进程 pid=%d 存活中" % proc.pid)
            return
        _log("子进程 pid=%d 提前退出 rc=%s (0x%08X)"
             % (proc.pid, rc, (rc if rc is not None and rc >= 0 else 0) & 0xFFFFFFFF))

    def stop(self) -> dict:
        """软停止：只把 active 置 0，滤镜进程常驻并隐藏叠加窗口。

        F6 / 关闭播放器都走这里，不再反复 CreateProcess（实测后台服务派生
        新进程多次会被策略以 rc=5 拒绝，前端会刷出一串启动失败提示）。
        主程序退出时心跳 seq 停滞，滤镜进程 1.8 秒内自行销毁窗口退出。
        """
        with self.lock:
            self.state["active"] = 0
            self.state["exit_flag"] = 0
            if self.mm is not None:
                self._write()
            return {"ok": True, "pid": self.proc.pid if self.proc else 0}

    def remount(self) -> dict:
        """全屏 / DPI / 尺寸变化：几何与交换链由滤镜进程每帧自检重建。

        这里只强制刷新一次状态，不再停/起进程；若进程尚未启动则正常拉起。
        """
        if not self.is_running():
            return self.start()
        with self.lock:
            self.state["active"] = 1
            self.state["exit_flag"] = 0
            if self.mm is not None:
                self._write()
            return {"ok": True, "pid": self.proc.pid, "reused": True}

    def status(self) -> dict:
        log_path = _FILTER_DIR / "filter.log"
        tail = ""
        try:
            if log_path.is_file():
                data = log_path.read_bytes()[-4000:]
                tail = data.decode("utf-8", errors="replace")
        except Exception:
            pass
        return {
            "ok": True, "running": self.is_running(),
            "pid": self.proc.pid if self.proc else 0,
            "filter_ready": _FILTER_EXE.is_file(),
            "shm": self.mm is not None,
            "log": tail,
        }


_BRIDGE = _FilterBridge()

def _engine_of(p: dict) -> str:
    """面板已精简为「开关 + 快捷键」，引擎恒为 magpie 真 NGX，不再读 fields。"""
    return "magpie"


def _require_magpie() -> dict | None:
    if not _magpie:
        return {"ok": False, "error": "Magpie 引擎模块未加载"}
    return None


def filter_update(payload: dict) -> dict:
    """页面上报：参数已固定，只做一次配置同步，绝不因前端轮询重启引擎。"""
    err = _require_magpie()
    if err:
        return err
    _BRIDGE.stop()          # 兜底：清掉旧版自研滤镜的残留状态
    return _magpie.update(payload or {})


def filter_start(payload: dict) -> dict:
    err = _require_magpie()
    if err:
        return err
    _BRIDGE.stop()
    return _magpie.start(payload or {})


def filter_stop(payload: dict) -> dict:
    _BRIDGE.stop()
    if _magpie:
        return _magpie.stop(payload or {})
    return {"ok": True}


def filter_remount(payload: dict) -> dict:
    err = _require_magpie()
    if err:
        return err
    return _magpie.remount(payload or {})


def filter_status(payload: dict) -> dict:
    s = _BRIDGE.status()
    s["engine"] = _ENGINE
    if _magpie:
        s["magpie"] = _magpie.status()
    return s


def _cleanup_on_exit() -> None:
    """宿主服务退出时结束引擎：缩放输出窗口随进程销毁，不留黑块。

    正常退出（Ctrl+C / 控制台关闭 / sys.exit）由 atexit 兜底；浏览器页面
    关闭由前端 pagehide 发 stop；两者都覆盖不到时，下次 start() 也会先
    kill 掉已有 Magpie 实例再重启，不会叠加残留窗口。
    """
    try:
        if _magpie:
            _magpie.stop({})
    except Exception:  # noqa: BLE001 - 退出清理绝不能抛异常
        pass
    try:
        _BRIDGE.stop()
    except Exception:  # noqa: BLE001
        pass


atexit.register(_cleanup_on_exit)
