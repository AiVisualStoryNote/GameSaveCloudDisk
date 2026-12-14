"""杂项 API：捐赠二维码展示、首次运行标记、免责声明同意状态、服务实例标识。"""
import os
import signal
import threading
import time
import uuid
import webbrowser

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse

from .. import config
from ..core import platform_compat

router = APIRouter(tags=["misc"])

# 捐赠二维码：help/ 目录下的微信收款码
DONATE_QR_PATH = config.ROOT_DIR / "help" / "wxzf.jpg"
# 首次运行标记：本机状态文件（点开头隐藏文件，随 save_proj/data 被 .gitignore 忽略，不进 Git）
FIRST_RUN_FLAG_PATH = config.DATA_DIR / ".first_run_done"
# 免责声明状态（v1.36.0）：同意 / 拒绝标记均落在 save_proj/data，属用户数据，不进 Git
DISCLAIMER_AGREED_PATH = config.DATA_DIR / ".disclaimer_agreed"
DISCLAIMER_REJECTED_PATH = config.DATA_DIR / ".disclaimer_rejected"
# v1.57.0 仅精简了展示文案；不升 DISCLAIMER_VERSION，避免强制已同意用户重新确认（纯界面改动）
DISCLAIMER_VERSION = "1.36.0"
# 服务实例标识：进程启动（模块加载）时生成，每次重启必然变化；
# 前端定时比对，发现变化即服务重启过 → 自动刷新页面（自动更新重启后免手动刷新）
BOOT_ID = uuid.uuid4().hex[:12]

# 运行期「已拒绝」状态：拒绝后所有业务 API 立即锁定，即使服务进程尚未退出
_REJECTED = DISCLAIMER_REJECTED_PATH.exists()

# v1.59.0 外链白名单：只允许打开这些已审查的 URL，避免本地接口被用作任意 URL 启动器。
# 内置 Chrome 应用窗口里的 target="_blank" 由浏览器自行决定在哪个窗口打开，无法保证
# 调用用户系统默认浏览器；由本地后端调用 webbrowser.open 才能可靠走 ShellExecute。
EXTERNAL_LINKS = {
    # v1.59.2：支持开发者对话框「工具使用教学视频」入口，语义独立于凭证获取教程，
    # 两者当前指向同一课程，将来任一侧换课都不会互相牵连。
    "tool_tutorial": "https://www.bilibili.com/cheese/play/ss513353063",
    "cookie_tutorial": "https://www.bilibili.com/cheese/play/ss513353063",
    "authorization_tutorial": "https://www.bilibili.com/cheese/play/ep3499038",
    "baidu_web": "https://pan.baidu.com/disk/main#/index?category=all",
    "quark_web": "https://pan.quark.cn/list#/list/all",
    "xunlei_web": "https://pan.xunlei.com/",
    "official_site": "https://www.winvpet.top/",
    "magpie_source": "https://github.com/Blinue/Magpie",
    "manual_download": "https://www.winvpet.top/shop/tools?category=%E5%B8%B8%E7%94%A8%E5%B7%A5%E5%85%B7",
}

DISCLAIMER_TEXT = (
    "1. DLVPlayer（大力画质播放器）完全免费，仅供个人学习与技术研究使用，"
    "不提供任何商业担保，不对适用性、稳定性或使用结果作承诺。\n"
    "2. 欢迎基于本工具学习与二次开发；您自行修改或新增的功能由您独立负责，与原作者无关。\n"
    "3. 使用时请遵守所在国家/地区的法律法规、目标平台服务条款及知识产权规定，"
    "不得用于侵犯他人合法权益或未经授权访问、传播受保护内容。\n"
    "4. 因使用、改造或分发本工具引起的纠纷、处罚或损失由您自行承担。"
    "点击「同意并使用」即表示已阅读并接受本声明；不同意则本地服务停止。"
)


def is_rejected() -> bool:
    """供 main.py 的请求中间件调用：拒绝状态是否生效（运行期标记优先，兼容重启）。"""
    return _REJECTED or DISCLAIMER_REJECTED_PATH.exists()


def is_disclaimer_path(path: str) -> bool:
    """免责声明相关接口必须始终可用，否则用户无法重新同意以解锁。"""
    return path.startswith("/api/app/disclaimer")


@router.get("/donate/qr")
def donate_qr():
    """微信捐赠二维码图片（来自工程 help/ 目录）。"""
    if not DONATE_QR_PATH.exists():
        raise HTTPException(
            status_code=404,
            detail={"code": "QR_NOT_FOUND", "message": "未找到捐赠二维码图片（help/wxzf.jpg）"},
        )
    return FileResponse(str(DONATE_QR_PATH), media_type="image/jpeg")


# ---------------------------------------------------------------------------
# 免责声明（v1.36.0）
# ---------------------------------------------------------------------------


def _write_flag(path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _remove_flag(path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


@router.get("/app/disclaimer")
def get_disclaimer():
    """查询免责声明同意状态与文案；前端据此决定是否弹出强制同意对话框。"""
    agreed = DISCLAIMER_AGREED_PATH.exists()
    return {
        "agreed": agreed,
        "rejected": is_rejected(),
        "required": not agreed,
        "version": DISCLAIMER_VERSION,
        "text": DISCLAIMER_TEXT,
    }


@router.post("/app/disclaimer/agree")
def agree_disclaimer():
    """点击「同意并使用」：持久化同意状态，解除拒绝锁定。"""
    global _REJECTED
    _write_flag(DISCLAIMER_AGREED_PATH, f"{DISCLAIMER_VERSION} {time.strftime('%Y-%m-%d %H:%M:%S')}")
    _remove_flag(DISCLAIMER_REJECTED_PATH)
    _REJECTED = False
    # 兼容旧版首次运行标记：避免同意后又被旧的「支持开发者」自动弹窗打扰
    if not FIRST_RUN_FLAG_PATH.exists():
        _write_flag(FIRST_RUN_FLAG_PATH, time.strftime("%Y-%m-%d %H:%M:%S"))
    return {"ok": True, "agreed": True}


def _shutdown_worker() -> None:
    """延迟关闭本地服务；期间用户若重新同意则取消关闭。"""
    time.sleep(2.0)
    if not DISCLAIMER_REJECTED_PATH.exists():
        return  # 用户已重新同意，取消关闭
    try:
        os.kill(os.getpid(), signal.SIGTERM)
    except Exception:  # noqa: BLE001 - 关闭失败时业务 API 仍已被中间件锁死
        pass


@router.post("/app/disclaimer/reject")
def reject_disclaimer():
    """点击「不同意」：立即锁定全部业务 API，并在短暂延迟后关闭本地服务。

    写清楚「必须同意才能使用」：即便服务进程未成功退出，重启后拒绝标记仍在，
    启动即再次要求同意，未同意前无法调用任何业务接口。
    """
    global _REJECTED
    _remove_flag(DISCLAIMER_AGREED_PATH)
    _write_flag(DISCLAIMER_REJECTED_PATH, time.strftime("%Y-%m-%d %H:%M:%S"))
    _REJECTED = True
    threading.Thread(target=_shutdown_worker, daemon=True, name="gscd-disclaimer-shutdown").start()
    return {
        "ok": True,
        "shutdown": True,
        "message": "您未同意《免责声明》，本地服务即将停止。必须同意《免责声明》才能使用本工具。",
    }


# ---------------------------------------------------------------------------
# 原有接口（保留兼容）
# ---------------------------------------------------------------------------


@router.get("/app/first-run")
def get_first_run():
    """是否首次运行（尚无使用标记）。v1.36.0 起由前端优先走 /app/disclaimer。"""
    return {"first_run": not FIRST_RUN_FLAG_PATH.exists()}


@router.post("/app/first-run")
def mark_first_run():
    """写入使用标记：关闭首次运行弹窗后调用，此后启动不再自动弹出捐赠对话框。"""
    FIRST_RUN_FLAG_PATH.parent.mkdir(parents=True, exist_ok=True)
    if not FIRST_RUN_FLAG_PATH.exists():
        FIRST_RUN_FLAG_PATH.write_text(time.strftime("%Y-%m-%d %H:%M:%S"), encoding="utf-8")
    return {"ok": True}


@router.get("/app/boot-id")
def app_boot_id():
    """服务实例标识（前端心跳比对：与页面记录值不一致即服务重启过，前端自动刷新）。"""
    return {"boot_id": BOOT_ID}


@router.post("/app/open-external")
def app_open_external(body: dict, request: Request):
    """用用户系统默认浏览器打开白名单外链（v1.59.0）。

    内置 Chrome 应用窗口的 target="_blank" 无法保证调用系统默认浏览器，
    这里由本地后端调用 webbrowser.open（Windows 下走 ShellExecute）打开。
    仅接受白名单 key；带 Origin 头时校验来源必须是本机页面，防止被外部站点利用。
    """
    origin = request.headers.get("origin") or ""
    if origin:
        ok_origin = any(origin.startswith(prefix) for prefix in
                        ("http://127.0.0.1:", "http://localhost:", "http://[::1]:"))
        if not ok_origin:
            raise HTTPException(status_code=403, detail={"code": "BAD_ORIGIN", "message": "仅允许本应用页面调用"})

    key = str(body.get("key") or "")
    url = EXTERNAL_LINKS.get(key)
    if not url:
        raise HTTPException(status_code=400, detail={"code": "INVALID_LINK", "message": "未知的外链标识"})

    try:
        # new=2：尽量新页签；Windows 实现走 WindowsDefault → os.startfile/ShellExecute
        opened = webbrowser.open(url, new=2, autoraise=True)
        if not opened and os.name == "nt" and hasattr(os, "startfile"):
            os.startfile(url)  # 兜底：ShellExecute 直接交给系统协议处理器
            opened = True
    except Exception as exc:  # noqa: BLE001 - 打不开时给前端明确提示，便于复制地址
        raise HTTPException(status_code=500, detail={
            "code": "OPEN_BROWSER_FAILED",
            "message": "调用默认浏览器失败：{}".format(exc),
        })
    return {"ok": bool(opened), "url": url, "key": key}


@router.get("/app/identify")
def app_identify():
    """应用唯一标识：启动器（bat / open_page）据此精确判断"端口上跑的是不是本应用"。

    app_id 区分应用种类（别的服务占用端口时 app_id 不匹配 → 明确报端口冲突，
    而不是误认为服务已启动）；instance_id 区分安装副本（同一份安装恒定），
    前端把它写进页面标题，使浏览器页签可精确匹配本实例。
    """
    return {"app_id": config.APP_ID, "instance_id": config.instance_id(), "port": config.PORT}


@router.get("/app/platform")
def app_platform():
    """当前运行平台 / 架构：前端据此切换路径示例、文件管理器名称与快捷键文案。

    Windows 返回 os=windows；macOS 返回 os=macos + arch=arm64/x86_64。
    """
    info = platform_compat.platform_info()
    info["ok"] = True
    return info


# ---------------------------------------------------------------------------
# UI 窗口显示器选择（v1.56.0）
# ---------------------------------------------------------------------------


@router.get("/app/monitors")
def app_monitors():
    """枚举系统显示器 + 当前选择的显示器 id（默认主显示器）。

    前端设置对话框据此渲染下拉框：有几个显示器就显示几个选项，每项含
    名称（主 / 副）、分辨率与虚拟桌面坐标；current_id 为默认选中项。
    """
    from ..core import display_settings

    monitors = display_settings.list_monitors()
    return {
        "ok": True,
        "monitors": monitors,
        "current_id": display_settings.load_target_id(),
        "count": len(monitors),
        "platform": platform_compat.PLATFORM_KEY,
    }


@router.post("/app/display-settings")
def app_display_settings(body: dict):
    """保存 UI 窗口所在显示器的选择，并立即把已打开的窗口移动过去。

    body: {"monitor_id": "\\\\.\\DISPLAY1"}。id 必须是当前系统真实存在的
    显示器；保存后同步 MoveWindow 现有窗口，无需重启即可看到效果。
    """
    from ..core import display_settings

    mid = str(body.get("monitor_id") or "")
    try:
        result = display_settings.save_target_id(mid)
    except ValueError as e:
        raise HTTPException(status_code=400, detail={"code": "INVALID_MONITOR", "message": str(e)})
    moved = display_settings.move_app_windows(mid)
    result["moved"] = moved
    return result


# ---------------------------------------------------------------------------
# 使用密语自动转存通知（v1.37.0）
# ---------------------------------------------------------------------------


@router.get("/app/secret-transfer/notice")
def secret_transfer_notice():
    """一次性消费「转存成功」通知（前端轮询后弹 5 秒自动关闭的 Toast）。

    通知由后台转存线程写入，自动更新重启后同样走这条通道；取走即清空，
    前端另按 id 去重，保证刷新页面不会重复弹出。
    """
    from ..core import secret_transfer

    return {"notices": secret_transfer.consume_notices()}


@router.get("/app/secret-transfer/status")
def secret_transfer_status():
    """诊断用状态快照：三家标记、版本、进行中的任务（不含任何凭据内容）。"""
    from ..core import secret_transfer

    return secret_transfer.debug_status()


# ---------------------------------------------------------------------------
# 播放器跳过区域全局配置（v1.38.0）
# ---------------------------------------------------------------------------


@router.get("/app/skip-configs")
def skip_configs_list():
    """全局跳过区域配置清单 + 当前「使用中」配置 id。"""
    from ..core import player_skip

    return player_skip.list_state()


@router.post("/app/skip-configs")
def skip_configs_create(body: dict):
    """新建配置（名称唯一）；默认同时设为「使用中」。"""
    from ..core import player_skip

    try:
        return player_skip.create_config(
            str(body.get("name") or ""),
            body.get("regions") or [],
            activate=bool(body.get("activate", True)),
        )
    except player_skip.SkipConfigError as e:
        raise HTTPException(status_code=400, detail={"code": "SKIP_CONFIG_ERROR", "message": str(e)})


@router.put("/app/skip-configs/{config_id}")
def skip_configs_update(config_id: str, body: dict):
    """更新既有配置的区域（可选改名，改名同样做名称唯一校验）。"""
    from ..core import player_skip

    try:
        name = body.get("name")
        return player_skip.update_config(
            config_id, body.get("regions") or [],
            name=str(name) if name is not None else None,
        )
    except player_skip.SkipConfigError as e:
        raise HTTPException(status_code=400, detail={"code": "SKIP_CONFIG_ERROR", "message": str(e)})


@router.delete("/app/skip-configs/{config_id}")
def skip_configs_delete(config_id: str):
    """删除配置（若正使用中则同步清空使用中状态）。"""
    from ..core import player_skip

    try:
        return player_skip.delete_config(config_id)
    except player_skip.SkipConfigError as e:
        raise HTTPException(status_code=400, detail={"code": "SKIP_CONFIG_ERROR", "message": str(e)})


@router.post("/app/skip-configs/active")
def skip_configs_set_active(body: dict):
    """设置「使用中」配置；传空 id 表示取消自动套用。"""
    from ..core import player_skip

    try:
        return player_skip.set_active(str(body.get("id") or ""))
    except player_skip.SkipConfigError as e:
        raise HTTPException(status_code=400, detail={"code": "SKIP_CONFIG_ERROR", "message": str(e)})


# ---------------------------------------------------------------------------
# 前端运行时错误日志（v1.43.0）
#
# 页面出现意外报错时前端弹窗展示并一键复制，同时把条目追加到本文件，
# 便于事后排查（重启不丢、可在服务端直接查看）。日志属运行产物，
# 落在 save_proj/data/logs 下，不进 Git。
# ---------------------------------------------------------------------------

CLIENT_LOG_PATH = config.DATA_DIR / "logs" / "client-errors.log"
CLIENT_LOG_MAX_BYTES = 2 * 1024 * 1024
_CLIENT_LOG_LOCK = threading.Lock()


def _rotate_client_log() -> None:
    """超过 2 MB 时滚动为 .1（只保留一份历史），避免日志无限增长。"""
    try:
        if CLIENT_LOG_PATH.is_file() and CLIENT_LOG_PATH.stat().st_size > CLIENT_LOG_MAX_BYTES:
            backup = CLIENT_LOG_PATH.with_suffix(".log.1")
            if backup.exists():
                backup.unlink()
            CLIENT_LOG_PATH.replace(backup)
    except OSError:
        pass


@router.post("/app/client-log")
def client_log_append(body: dict):
    """接收前端上报的运行时错误（只记错误文本与堆栈，不含任何凭据）。"""
    items = body.get("items")
    if not isinstance(items, list):
        items = [body]
    lines = []
    for it in items[:50]:
        if not isinstance(it, dict):
            continue
        ts = str(it.get("ts") or time.strftime("%Y-%m-%d %H:%M:%S"))[:32]
        level = str(it.get("level") or "error")[:16]
        source = str(it.get("source") or "-")[:64]
        message = str(it.get("message") or "").replace("\n", "\\n")[:8000]
        stack = str(it.get("stack") or "").replace("\n", "\\n")[:8000]
        loc = str(it.get("url") or "")
        if loc and it.get("line"):
            loc += ":%s" % it.get("line")
        line = "[%s] [%s] [%s] %s" % (ts, level, source, message)
        if loc:
            line += " @ " + loc
        if stack:
            line += " | stack: " + stack
        lines.append(line)
    if not lines:
        return {"ok": False, "saved": 0, "error": "没有可记录的条目"}
    try:
        with _CLIENT_LOG_LOCK:
            CLIENT_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
            _rotate_client_log()
            with CLIENT_LOG_PATH.open("a", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")
    except OSError as exc:
        raise HTTPException(status_code=500, detail={"code": "LOG_WRITE_FAILED", "message": str(exc)})
    return {"ok": True, "saved": len(lines)}


@router.get("/app/client-log")
def client_log_read(tail: int = 200):
    """读取最近的客户端错误日志（默认 200 行，最多 1000 行）。"""
    try:
        n = max(1, min(int(tail), 1000))
    except (TypeError, ValueError):
        n = 200
    if not CLIENT_LOG_PATH.is_file():
        return {"ok": True, "lines": [], "path": str(CLIENT_LOG_PATH)}
    try:
        with CLIENT_LOG_PATH.open("r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except OSError as exc:
        raise HTTPException(status_code=500, detail={"code": "LOG_READ_FAILED", "message": str(exc)})
    return {"ok": True, "lines": [ln.rstrip("\n") for ln in lines[-n:]], "path": str(CLIENT_LOG_PATH)}
