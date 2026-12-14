"""运行时自愈守卫（v1.32.1 引入，v1.64.0 加固）——纯标准库，零第三方依赖。

背景（必须保留这段说明，避免以后再踩坑）：
    旧版「一键启动.bat」在 yt_dlp 缺失时会执行 `pip install -r requirements.txt`，
    而 requirements 用的是 `>=` 无上限，pip 会把 requests / charset_normalizer /
    pydantic / urllib3 等整套依赖树升级到最新版；叠加在线更新用 `robocopy /E`
    只覆盖不清理，用户 site-packages 里会同时残留新旧两套 dist-info 与编译扩展
    (.pyd)。典型后果是
        AttributeError: module 'charset_normalizer.md' has no attribute 'CharInfo'
    `import requests` 直接失败 → uvicorn 起不来 → Web 页面打不开 → 连「点击升级」
    都点不了。因此修复入口必须落在启动链路最前端，不能依赖 Web UI。

v1.64.0 加固（重要，针对 Win10 用户「core dependencies cannot be imported」）：
    1) 依赖分层：核心依赖（服务 / 备份 / 播放器必需）与可选增强依赖（curl_cffi、
       yt_dlp，仅用于抖音 / 小红书等站点下载指纹）分开探测。可选依赖缺失只警告，
       绝不触发整目录回滚，更不会阻断核心功能。curl_cffi 只服务于下载器，缺它
       不该让存档备份打不开。
    2) 探测隔离：子进程加 `-s -E`，禁用 user site-packages 与 PYTHON* 环境变量。
       历史 bug 的根因就是发布包漏打 curl_cffi，而开发机 AppData\\Roaming\\Python
       \\Python313\\site-packages 里恰好装过一份，普通 `python -c "import"` 探测
       被它蒙混过关，直到干净用户机才暴露。隔离后探测的是随包运行时真实内容。
    3) 逐模块诊断：核心 / 可选依赖分别报告具体缺失模块名，便于定位。

职责：
    由 一键启动.bat 在 uvicorn 启动「之前」调用；也由在线更新部署脚本在覆盖完成后
    主动调用一次。探测到核心依赖不可导入、或存在同包多版本（混装痕迹）时，从随包
    携带的干净快照 passion/runtime_baseline.zip 恢复 python/Lib/site-packages。
    全程离线、不调用 pip、不联网、不触碰 save_proj/ 里的任何用户数据。

为什么整目录重命名而不是逐文件删除：
    Windows 上已加载的 .pyd 会被进程锁住，逐文件删除容易半途失败；把整个
    site-packages 目录 rename 成备份只需改目录项，不受文件锁影响，且失败可原样回滚。

退出码：0 = 正常 / 可选依赖降级 / 修复成功；1 = 核心依赖修复失败（启动脚本给出指引）。
输出统一使用 ASCII，避免在 GBK 编码的部署脚本控制台里出现乱码。
"""
from __future__ import annotations

import re
import subprocess
import sys
import time
import zipfile
from pathlib import Path

IS_MAC = sys.platform == "darwin"

# passion/runtime_guard.py -> parents[1] = 工程根目录
ROOT = Path(__file__).resolve().parents[1]
SITE = ROOT / "python" / "Lib" / "site-packages"
LIB = SITE.parent
BASELINE = ROOT / "passion" / "runtime_baseline.zip"

# 核心依赖：服务框架、网盘接口、凭据加密所需，缺失则服务无法启动。
# charset_normalizer 用 requests.compat 的 chardet 探针连带校验，暴露 3.5.x 混装崩溃。
CORE_MODULES = (
    "requests", "charset_normalizer", "urllib3", "certifi", "idna",
    "fastapi", "uvicorn", "pydantic", "cryptography",
)
CORE_EXTRA_PROBE = "from requests.compat import chardet"

# 可选增强依赖：只服务于下载器的抖音 / 小红书指纹抓取，缺失仅降级对应站点下载，
# 不影响备份 / 网盘管理 / 播放器等核心功能。绝不能因为它们阻断启动或回滚运行时。
OPTIONAL_MODULES = ("curl_cffi", "yt_dlp")

# -s 禁用 user site-packages，-E 忽略 PYTHON* 环境变量：确保探测反映随包运行时的
# 真实内容，不被开发机 / 用户机器 AppData 里额外安装的同名包掩盖（见 v1.64.0 说明）。
PY_FLAGS = ("-s", "-E")


def _log(msg: str) -> None:
    print(f"[runtime-guard] {msg}", flush=True)


def _run_probe(code: str) -> bool:
    """用隔离的独立子进程探测：真实反映「接下来新启动的服务」能否导入依赖。"""
    try:
        r = subprocess.run(
            [sys.executable, *PY_FLAGS, "-c", code],
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=90,
        )
        return r.returncode == 0
    except Exception:
        return False


def _core_healthy() -> bool:
    """核心依赖是否齐全（修复成功与否只以此为准）。"""
    code = "import " + ", ".join(CORE_MODULES) + "; " + CORE_EXTRA_PROBE
    return _run_probe(code)


def _missing(mods) -> list[str]:
    """逐个探测，返回无法导入的模块名（用于精确诊断，不用于健康判定）。"""
    return [m for m in mods if not _run_probe("import " + m)]


def _optional_status() -> tuple[bool, list[str]]:
    """返回 (可选依赖是否全部可用, 缺失模块列表)。先整体探测，失败再逐个定位。"""
    if _run_probe("import " + ", ".join(OPTIONAL_MODULES)):
        return True, []
    return False, _missing(OPTIONAL_MODULES)


def _warn_optional(missing: list[str], prefix: str = "WARN") -> None:
    if missing:
        _log(f"{prefix}: optional download features degraded, missing: " + ", ".join(missing))
        _log("      backup / player / cloud functions are unaffected")


def _polluted() -> list[str]:
    """同包多版本 dist-info = pip 升级 / 覆盖解压留下的混装痕迹。

    即使此刻还能启动，也主动修复一次，避免残留的 .pyd 在后续某次导入时突然崩溃。
    """
    if not SITE.is_dir():
        return []
    groups: dict[str, list[str]] = {}
    for d in SITE.glob("*.dist-info"):
        m = re.match(r"^(.+?)-\d[^/]*\.dist-info$", d.name)
        if m:
            groups.setdefault(m.group(1).lower().replace("-", "_"), []).append(d.name)
    return [f"{k}: {', '.join(sorted(v))}" for k, v in groups.items() if len(v) > 1]


def _park(path: Path, tag: str) -> None:
    """把目录原地改名停放，绝不递归删除。

    Windows 上已加载的 .pyd 可能被进程锁住，逐文件删除容易半途失败；目录 rename
    只改目录项、不受文件锁影响，也不会触发批量删除限制。停放目录留在 python/Lib 下，
    作为可回滚的安全网，用户确认新版运行正常后可自行删除。
    """
    if not path.exists():
        return
    dest = path.parent / f"{tag}_{time.strftime('%Y%m%d_%H%M%S')}"
    try:
        path.rename(dest)
        _log("parked as " + dest.name)
    except OSError:
        pass


def _restore() -> bool:
    if not BASELINE.is_file():
        _log("ERROR: clean runtime baseline missing: passion/runtime_baseline.zip")
        _log("HINT : re-download the FULL release zip and extract into a NEW empty folder")
        return False
    if not SITE.is_dir():
        _log("ERROR: site-packages not found: " + str(SITE))
        return False

    backup = LIB / f"site-packages.broken_{time.strftime('%Y%m%d_%H%M%S')}"
    _log("repairing: renaming polluted site-packages -> " + backup.name)
    try:
        SITE.rename(backup)
    except OSError as e:
        _log("ERROR: cannot backup site-packages: " + str(e))
        return False

    try:
        SITE.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(BASELINE, "r") as zf:
            zf.extractall(SITE)
    except Exception as e:
        _log("ERROR: cannot extract baseline: " + str(e))
        _park(SITE, "site-packages.failed")
        try:
            backup.rename(SITE)
        except OSError:
            pass
        return False

    # 复检只看核心依赖：可选增强依赖缺失不构成「修复失败」，绝不因此回滚健康运行时。
    if not _core_healthy():
        _log("ERROR: core runtime still unhealthy after restore; rolling back")
        _log("       missing core modules: " + (", ".join(_missing(CORE_MODULES)) or "unknown"))
        _park(SITE, "site-packages.failed")
        try:
            backup.rename(SITE)
        except OSError:
            pass
        return False

    _log("repair done: python/Lib/site-packages restored from clean baseline")
    _log("NOTE: old runtime kept as " + backup.name + " (safe to delete once verified)")
    return True


def _mac_main() -> int:
    """macOS：只做依赖探测，绝不用 Windows 基线包回滚（里面是 Windows .pyd）。

    依赖缺失时给出明确指引：运行 一键启动_mac.command 会自动创建 .venv
    并按 passion/requirements.txt 安装对应架构的依赖。
    """
    core_ok = _core_healthy()
    opt_ok, opt_missing = _optional_status()
    if not opt_ok:
        _warn_optional(opt_missing)
    if core_ok:
        _log("OK (macOS)")
        return 0
    _log("ERROR: core dependencies cannot be imported by " + sys.executable)
    _log("       missing core modules: " + (", ".join(_missing(CORE_MODULES)) or "unknown"))
    _log("HINT : run 一键启动_mac.command; it bootstraps .venv from passion/requirements.txt")
    return 1


def main() -> int:
    if IS_MAC:
        return _mac_main()
    if not SITE.is_dir():
        _log("ERROR: site-packages not found: " + str(SITE))
        return 1

    dup = _polluted()
    core_ok = _core_healthy()
    opt_ok, opt_missing = _optional_status()

    if not opt_ok:
        _warn_optional(opt_missing)

    # 核心依赖健康且无混装痕迹：直接放行（可选依赖缺失已在上文警告，不阻断）。
    if not dup and core_ok:
        _log("OK")
        return 0

    if dup:
        _log("detected duplicate dist-info (mixed dependency versions):")
        for line in dup[:12]:
            _log("  " + line)
    if not core_ok:
        _log("core dependencies cannot be imported: " +
             (", ".join(_missing(CORE_MODULES)) or "unknown"))
    _log("repairing from clean runtime baseline ...")
    ok = _restore()
    if ok:
        # 修复后再次播报可选依赖状态：多数情况下 baseline 恢复会一并补齐。
        _, still_missing = _optional_status()
        _warn_optional(still_missing, prefix="WARN(after restore)")
    return 0 if ok else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:  # 守卫自身绝不能抛未处理异常，导致启动脚本误判
        _log("FATAL: " + repr(e))
        sys.exit(1)
