"""运行时自愈守卫（v1.32.1）——纯标准库，零第三方依赖。

背景（必须保留这段说明，避免以后再踩坑）：
    旧版「一键启动.bat」在 yt_dlp 缺失时会执行 `pip install -r requirements.txt`，
    而 requirements 用的是 `>=` 无上限，pip 会把 requests / charset_normalizer /
    pydantic / urllib3 等整套依赖树升级到最新版；叠加在线更新用 `robocopy /E`
    只覆盖不清理，用户 site-packages 里会同时残留新旧两套 dist-info 与编译扩展
    (.pyd)。典型后果是
        AttributeError: module 'charset_normalizer.md' has no attribute 'CharInfo'
    `import requests` 直接失败 → uvicorn 起不来 → Web 页面打不开 → 连「点击升级」
    都点不了。因此修复入口必须落在启动链路最前端，不能依赖 Web UI。

职责：
    由 一键启动.bat 在 uvicorn 启动「之前」调用；也由在线更新部署脚本在覆盖完成后
    主动调用一次。探测到核心依赖不可导入、或存在同包多版本（混装痕迹）时，从随包
    携带的干净快照 passion/runtime_baseline.zip 恢复 python/Lib/site-packages。
    全程离线、不调用 pip、不联网、不触碰 save_proj/ 里的任何用户数据。

为什么整目录重命名而不是逐文件删除：
    Windows 上已加载的 .pyd 会被进程锁住，逐文件删除容易半途失败；把整个
    site-packages 目录 rename 成备份只需改目录项，不受文件锁影响，且失败可原样回滚。

退出码：0 = 正常或修复成功；1 = 修复失败（启动脚本会给出明确指引）。
输出统一使用 ASCII，避免在 GBK 编码的部署脚本控制台里出现乱码。
"""
from __future__ import annotations

import re
import subprocess
import sys
import time
import zipfile
from pathlib import Path

# passion/runtime_guard.py -> parents[1] = 工程根目录
ROOT = Path(__file__).resolve().parents[1]
SITE = ROOT / "python" / "Lib" / "site-packages"
LIB = SITE.parent
BASELINE = ROOT / "passion" / "runtime_baseline.zip"

# 只做 import：charset_normalizer 3.5.x 混装时，光 import 就会触发 cd.pyx 的
# CharInfo 错误，足以暴露问题；不要在这里做耗时或可能返回 None 的业务调用。
PROBE = (
    "import requests, charset_normalizer, urllib3, certifi, idna, "
    "fastapi, uvicorn, pydantic, cryptography, curl_cffi; "
    "from requests.compat import chardet"
)


def _log(msg: str) -> None:
    print(f"[runtime-guard] {msg}", flush=True)


def _healthy() -> bool:
    """用独立子进程探测：真实反映「接下来新启动的服务」能否导入依赖。"""
    try:
        r = subprocess.run(
            [sys.executable, "-c", PROBE],
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=60,
        )
        return r.returncode == 0
    except Exception:
        return False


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

    if not _healthy():
        _log("ERROR: runtime still unhealthy after restore; rolling back")
        _park(SITE, "site-packages.failed")
        try:
            backup.rename(SITE)
        except OSError:
            pass
        return False

    _log("repair done: python/Lib/site-packages restored from clean baseline")
    _log("NOTE: old runtime kept as " + backup.name + " (safe to delete once verified)")
    return True


def main() -> int:
    if not SITE.is_dir():
        _log("ERROR: site-packages not found: " + str(SITE))
        return 1

    dup = _polluted()
    healthy = _healthy()
    if not dup and healthy:
        _log("OK")
        return 0

    if dup:
        _log("detected duplicate dist-info (mixed dependency versions):")
        for line in dup[:12]:
            _log("  " + line)
    if not healthy:
        _log("core dependencies cannot be imported")
    _log("repairing from clean runtime baseline ...")
    return 0 if _restore() else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:  # 守卫自身绝不能抛未处理异常，导致启动脚本误判
        _log("FATAL: " + repr(e))
        sys.exit(1)
