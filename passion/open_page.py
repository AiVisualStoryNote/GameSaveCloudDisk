"""打开/聚焦管理页面：浏览器已有本应用页面窗口时聚焦它，否则才新开页签。

服务启动链路（一键启动.bat 与 run.py）统一调用本模块，避免每次启动都重复开
一个完全相同的新页签。

识别策略（必须精确，杜绝把别的服务当成自己）：
- 服务识别：不只测端口连通——端口上可能跑着其他程序（例如 8765 也被别的
  工具的服务占用）。必须请求 /api/app/identify 校验 app_id 与 instance_id，
  只有本应用才认为"服务已在运行"；端口被其他程序占用时明确区分并报错。
- 页签识别：前端把 instance_id 写进页面标题（"DLVPlayer · <id>"），兼容旧版标题（"游戏存档云备份管理器 · <id>"），
  枚举顶层窗口按"完整标题标记"匹配，只会聚焦本应用本实例的页签，
  不会认错其他服务的窗口。窗口类名过滤进一步排除终端、资源管理器等。

限制：浏览器里非活动页签的标题不出现在窗口标题上，检测不到时仍会新开页签
（此时用户界面上确实没有可见的页面窗口），属 Windows 机制边界，可接受。
"""
import ctypes
import ctypes.wintypes as wt
import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
import webbrowser

from app.core import platform_compat  # noqa: E402  (passion/ 已在 sys.path)

PAGE_TITLE = "DLVPlayer"   # v1.57.0 品牌化改名
# 兼容升级前仍开着旧标题页面 / 尚未刷新的窗口，避免重复开页签
LEGACY_PAGE_TITLES = ("游戏存档云备份管理器",)
# Chromium 系主窗口类名（Chrome 与 Edge 主窗口同名，_2 是弹层不算）+ Firefox 主窗口类名
BROWSER_CLASSES = {"Chrome_WidgetWin_1", "MozillaWindowClass"}
SW_SHOW = 5
SW_RESTORE = 9
VK_MENU = 0xA4        # ALT 键（绕过前台锁定策略的惯用手段）
KEYEVENTF_KEYUP = 0x0002

# probe 状态码（bat 按 errorlevel 分支）
PROBE_OURS = 0      # 端口上是本应用 → 聚焦页签即可
PROBE_FOREIGN = 2   # 端口被其他程序占用 → 明确报错，不能启动也不能聚焦
PROBE_DOWN = 3      # 端口无人监听 → 正常启动服务
PROBE_ERROR = 4     # 本地环境异常（如无法确定自身路径）
PROBE_STALE = 6     # v1.70.1：端口上是「本应用的陈旧实例」（旧安装残留）→ 结束它并重启新版本

# 陈旧实例探测开关：默认开启。设 GSCD_DISABLE_STALE_CLEANUP=1 可关闭自动清理，
# 便于排障 / 需要同时运行多份副本的场景（端口仍只能有一份监听）。
_STALE_CLEANUP_ENABLED = os.environ.get("GSCD_DISABLE_STALE_CLEANUP", "").strip() not in ("1", "true", "TRUE")


def _user32():
    # macOS / Linux 没有 user32；调用方按「聚焦失败就新开页签」降级
    return ctypes.windll.user32


def _window_title(hwnd) -> str:
    buf = ctypes.create_unicode_buffer(512)
    _user32().GetWindowTextW(hwnd, buf, 512)
    return buf.value


def _window_class(hwnd) -> str:
    buf = ctypes.create_unicode_buffer(256)
    _user32().GetClassNameW(hwnd, buf, 256)
    return buf.value


def _app_identity():
    """读取本应用的唯一标识（与运行中的服务无依赖，纯本地路径计算）。"""
    try:
        from app import config  # passion 目录在 sys.path（bat 与 run.py 两种入口都满足）

        return config.APP_ID, config.instance_id(), config.PORT
    except Exception:
        return None, None, 8765


def _request_identify(port: float, timeout: float = 1.0):
    """请求端口上的 identify；返回 (app_id, instance_id) 或 None（不是可识别的 HTTP 应用）。"""
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/app/identify")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if isinstance(data, dict) and data.get("app_id"):
            return str(data["app_id"]), str(data.get("instance_id") or "")
    except Exception:
        pass
    return None


def probe_port(port: int, app_id: str, instance_id: str = "") -> str:
    """精确判断端口状态：ours / stale / foreign / down。

    v1.70.1 修复「陈旧实例」误判：
    - 旧版只比对 app_id（全局常量），任何安装副本都返回 ours。用户把旧包删除 /
      移到废纸篓但进程仍在跑时，新版本启动器误以为「服务已启动」，只重开页面，
      而旧进程的 StaticFiles 目录已随文件夹消失 → 页面显示 ``{"detail":"Not Found"}``。
    - 现在同时比对 instance_id（安装路径哈希）：
        * app_id 一致 + instance_id 一致 → ours（确确实实是本实例）
        * app_id 一致 + instance_id 不同 → stale（本应用的另一份陈旧安装残留）
        * 对方未上报 instance_id（老版本服务）→ 保守按 ours 处理，保持旧行为
        * app_id 不同 / 无法识别 → foreign（别的程序）
    instance_id 传空（如调用方未计算）时退化为旧逻辑，只比 app_id → ours。
    """
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            connected = True
    except OSError:
        return "down"
    if not connected:  # pragma: no cover - 防御
        return "down"
    ident = _request_identify(port)
    if ident is None:
        # 连上了但不是本应用的 HTTP 接口：仍可能是别的程序占用（HTTP 或非 HTTP）
        return "foreign"
    if ident[0] != app_id:
        return "foreign"
    remote_instance = ident[1]
    # 对方上报了不同的 instance_id → 本应用的另一份（陈旧）安装占用端口。
    if instance_id and remote_instance and remote_instance != instance_id:
        return "stale"
    return "ours"


def _pids_listening_on(port: int) -> set[int]:
    """尽力找出监听本机 port 的进程 PID；取不到返回空集合（不阻断主流程）。"""
    pids: set[int] = set()
    try:
        if platform_compat.IS_WINDOWS:
            out = subprocess.run(
                ["netstat", "-ano", "-p", "TCP"],
                capture_output=True, text=True, timeout=8,
                creationflags=platform_compat.no_window_flags(),
            ).stdout or ""
            for line in out.splitlines():
                parts = line.split()
                if len(parts) >= 5 and parts[-1].isdigit() and parts[1].endswith(f":{port}"):
                    if "LISTENING" in line.upper():
                        pids.add(int(parts[-1]))
        else:
            out = subprocess.run(
                ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
                capture_output=True, text=True, timeout=8,
            ).stdout or ""
            for line in out.splitlines():
                if line.strip().isdigit():
                    pids.add(int(line.strip()))
    except Exception:
        pass
    return pids


def stop_stale_instance(port: int, app_id: str, expected_instance: str = "") -> bool:
    """结束占用 port 的「本应用陈旧实例」，让新版本能够监听。

    仅结束能确认为本应用（identify.app_id 命中）且 instance_id 不同的进程，
    绝不误杀其它程序。返回是否成功清场（端口已释放）。

    v1.70.1 场景：用户删除 / 移动旧包目录时旧进程仍在后台运行，其 StaticFiles
    目录被抽走但进程存活，identify 仍能应答 → 旧逻辑判为 ours，页面 404。
    """
    if not _STALE_CLEANUP_ENABLED:
        return False
    ident = _request_identify(port)
    if ident is None or ident[0] != app_id:
        return False  # 不是本应用，绝不结束
    remote_instance = ident[1]
    if expected_instance and remote_instance == expected_instance:
        return False  # 是本实例自己，不该杀
    pids = _pids_listening_on(port)
    if not pids:
        return False
    self_pid = os.getpid()
    for pid in pids:
        if pid == self_pid:
            continue
        print(f"[提示] 正在结束占用端口 {port} 的旧版本残留服务（PID {pid}）...", file=sys.stderr)
        try:
            platform_compat.terminate(pid)
        except Exception:
            pass
    # 等待端口释放（SIGTERM 后 uvicorn 有短暂优雅退出）
    deadline = time.time() + 8.0
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                pass
        except OSError:
            return True
        time.sleep(0.2)
    # 超时仍未退出：对仍存活的 PID 升级为 SIGKILL（仅本应用进程）
    if not platform_compat.IS_WINDOWS:
        for pid in pids:
            if pid == self_pid:
                continue
            try:
                os.kill(pid, signal.SIGKILL)
            except (OSError, ValueError):
                pass
        time.sleep(0.5)
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                pass
        except OSError:
            return True
    return False


def wait_app_ready(port: int, app_id: str, timeout: float = 10.0) -> str:
    """等服务就绪并确认是本应用：ours / foreign / timeout。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        status = probe_port(port, app_id)
        if status == "ours":
            return "ours"
        if status == "foreign":
            return "foreign"
        time.sleep(0.25)
    return "timeout"


def title_markers(instance: str) -> list:
    """本应用本实例的精确标题标记：新品牌名 + 历史名称，均带实例 ID。"""
    names = (PAGE_TITLE,) + LEGACY_PAGE_TITLES
    return [f"{name} · {instance}" if instance else name for name in names]


def browser_page_windows(title_marker) -> list:
    """枚举可见顶层窗口，返回标题含指定标记的浏览器窗口句柄（Z 序从前到后）。

    title_marker 可为单个字符串或一组标记；标记是「应用名 + 本实例 ID」的完整片段，
    不会匹配到其他应用或其他实例的同名窗口。
    """
    markers = (title_marker,) if isinstance(title_marker, str) else tuple(title_marker)
    if not platform_compat.IS_WINDOWS:
        return []
    user32 = _user32()
    hits = []

    @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    def _on_window(hwnd, _lparam):
        title = _window_title(hwnd)
        if user32.IsWindowVisible(hwnd) and _window_class(hwnd) in BROWSER_CLASSES \
                and any(marker in title for marker in markers):
            hits.append(hwnd)
        return True

    user32.EnumWindows(_on_window, 0)
    return hits


def focus_page(title_marker: str) -> bool:
    """把已打开的页面浏览器窗口带到前台（最小化则先还原）；命中返回 True。

    非 Windows 平台没有等价的窗口枚举 / 前台 API，返回 False，由调用方新开页签。
    """
    if not platform_compat.IS_WINDOWS:
        return False
    user32 = _user32()
    for hwnd in browser_page_windows(title_marker):
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, SW_RESTORE)   # 最小化：还原并激活
        else:
            user32.ShowWindow(hwnd, SW_SHOW)      # 被遮挡：提升显示
        if user32.SetForegroundWindow(hwnd):
            return True
        # 后台进程直接抢前台会被系统策略拒绝：按下并释放 ALT 后重试（前台限制豁免）
        user32.keybd_event(VK_MENU, 0, 0, 0)
        user32.SetForegroundWindow(hwnd)
        user32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
        return True
    return False


def wait_page_window(instance: str, timeout: float = 15.0) -> bool:
    """等本应用本实例的页面窗口出现（标题由前端写入「应用名 · 实例 ID」）。

    页面真正渲染完成后前端才会调用 applyTitleInstanceId() 改写标题，
    所以命中该标记 = 用户眼前确实已经出现工具画面，而不是空白窗口。
    """
    markers = title_markers(instance)
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if browser_page_windows(markers):
                return True
        except Exception:
            pass
        time.sleep(0.4)
    return False


def _kill_browser_tree(pid) -> None:
    """只结束本次刚启动的 Chromium 进程树（独立配置目录，不碰用户其它浏览器）。"""
    platform_compat.terminate(pid)


def _open_default_browser(url: str, reason: str, error="", category="", record: bool = True) -> None:
    """回退到用户系统默认浏览器，并按错误类型决定是否写持久降级标记。"""
    if record:
        try:
            from app.core import embedded_browser
            embedded_browser.record_browser_failure(reason, error, category)
        except Exception as exc:  # noqa: BLE001 - 标记失败不能阻断打开页面
            print("[浏览器] 记录降级状态失败：" + str(exc), file=sys.stderr)
    print("[浏览器] 已回退到系统默认浏览器：" + url, file=sys.stderr)
    try:
        webbrowser.open(url)
    except Exception as exc:  # noqa: BLE001
        print("[浏览器] 系统默认浏览器打开失败：" + str(exc), file=sys.stderr)


def open_page(url: str, port: int) -> None:
    """统一入口：确认服务就绪 → 聚焦已有页面 → 内置 Chromium 或默认浏览器打开。"""
    app_id, instance, _port = _app_identity()
    app_id = app_id or "GameSaveCloudDisk"
    # 精确标题标记：页面标题由前端写入（应用名 + 本实例 ID）；前端未就绪的旧页面
    # 匹配不到时会新开页签，新页签加载后标题即带标记。
    markers = title_markers(instance)
    status = wait_app_ready(port, app_id)
    if status == "ours":
        try:
            if focus_page(markers):
                return
        except Exception:
            pass
    elif status == "foreign":
        # 端口被其他程序占用：绝不打开别人的页面，打印提示（正常启动流程里
        # run.py 会在启动前就拦截；此分支是兜底）。
        print(f"[提示] 端口 {port} 已被其他程序占用，未打开任何页面。", file=sys.stderr)
        return
    # macOS：内置 Chromium 的完整链路（Win32 窗口检测 / 无头预热 / taskkill
    # 兜底）不适用，直接使用系统默认浏览器打开同一本地页面，功能等价。
    # 这条分支在 Windows 上完全不执行，内置浏览器行为保持不变。
    if platform_compat.IS_MAC:
        print("[浏览器] macOS 使用系统默认浏览器打开管理页面", file=sys.stderr)
        try:
            webbrowser.open(url)
        except Exception as exc:  # noqa: BLE001
            print("[浏览器] 系统默认浏览器打开失败：" + str(exc), file=sys.stderr)
        return
    # v1.61.0：内置 Chromium 在此环境已被标记为不可用 → 直接走系统默认浏览器，
    # 不再下载、不再预热、不再启动任何 Chromium 进程。
    try:
        from app.core import embedded_browser
        mode_state = embedded_browser.load_browser_mode()
        if mode_state.get("mode") == embedded_browser.MODE_SYSTEM_DEFAULT:
            print("[浏览器] 已启用系统默认浏览器模式，跳过内置 Chromium", file=sys.stderr)
            webbrowser.open(url)
            return
        st = embedded_browser.status()
        if not st.get("bundled"):
            # 兼容旧版本升级用户：没有内置 Chromium，且从未选择过浏览器模式。
            # 在终端询问一次；选择会持久保存，以后不再重复询问。
            if embedded_browser.should_prompt_browser_choice(mode_state):
                choice = embedded_browser.prompt_browser_choice()
                if choice == embedded_browser.USER_CHOICE_SYSTEM_DEFAULT:
                    webbrowser.open(url)
                    return
                if not choice:
                    print("[浏览器] 当前环境无法交互选择，本次使用系统默认浏览器", file=sys.stderr)
                    _open_default_browser(url, "non_interactive_default",
                                          "无控制台交互，未做持久选择", record=False)
                    return
            dl = embedded_browser.ensure_downloaded(
                progress=lambda m: print("[浏览器] " + m, file=sys.stderr))
            if not dl.get("ok"):
                err = str(dl.get("error") or "内置浏览器下载失败")
                print("[浏览器] " + err, file=sys.stderr)
                _open_default_browser(
                    url, "download_failed", err,
                    embedded_browser.classify_browser_error(err, "network"))
                return
            # v1.59.1：下载可能耗时数分钟，开窗口前再确认一次服务仍是本应用且已就绪，
            # 不能用「下载之前」的探测结果代表「打开那一刻」的状态
            status = wait_app_ready(port, app_id, timeout=20.0)
            if status == "foreign":
                print(f"[提示] 端口 {port} 已被其他程序占用，未打开页面。", file=sys.stderr)
                return
            if status != "ours":
                print("[浏览器] 服务尚未就绪，未打开页面；服务启动后请访问 " + url, file=sys.stderr)
                return
        # v1.61.0：下载成功不等于能在当前机器运行，先用临时 profile 做一次无头渲染检测。
        exe, _src = embedded_browser.resolve()
        if not exe:
            _open_default_browser(url, "missing_after_download",
                                  "解压后未找到可执行的 Chromium", "missing_after_download")
            return
        cap = embedded_browser.check_capability(exe)
        if not cap.get("ok"):
            print("[浏览器] " + str(cap.get("error") or "Chromium 能力检测失败"), file=sys.stderr)
            _open_default_browser(url, "capability_check_failed",
                                  cap.get("error", ""), cap.get("category", "capability"))
            return
        r = embedded_browser.launch(url, port)
        if not r.get("ok"):
            print("[浏览器] " + str(r.get("error")), file=sys.stderr)
            _open_default_browser(url, "launch_failed", r.get("error", ""),
                                  r.get("category", "launch"))
            return
        # v1.59.1 兜底：极端情况下 Chrome 仍可能停在空白页（预热失败、系统
        # Chrome 行为差异等）。以页面标题判断用户是否真的看到了工具画面，
        # 超时只重启本次启动的这个 Chromium 进程树一次，正常路径零影响。
        if not wait_page_window(instance, timeout=15.0):
            print("[浏览器] 未检测到工具画面，自动重新打开一次…", file=sys.stderr)
            _kill_browser_tree(r.get("pid"))
            time.sleep(0.5)
            r2 = embedded_browser.launch(url, port)
            if not r2.get("ok"):
                print("[浏览器] 重新打开失败：" + str(r2.get("error")), file=sys.stderr)
                _open_default_browser(url, "relaunch_failed", r2.get("error", ""),
                                      r2.get("category", "launch"))
                return
            if not wait_page_window(instance, timeout=15.0):
                _kill_browser_tree(r2.get("pid"))
                _open_default_browser(url, "blank_window",
                                      "内置 Chromium 已启动但未检测到工具画面", "blank")
                return
        embedded_browser.note_browser_success()
    except Exception as exc:  # noqa: BLE001 - 打开失败不能拖垮服务
        print("[浏览器] 启动异常：" + str(exc), file=sys.stderr)
        _open_default_browser(url, "open_page_exception", str(exc), record=False)


def _cli() -> int:
    """命令行入口：
    - 无参数：完整流程（等本应用服务就绪 → 聚焦/新开页签）
    - --probe：只探测端口状态并按状态码退出（一键启动.bat 用）
    - --focus：服务已确认在运行时仅尝试聚焦（probe 返回 ours 后由 bat 调用）
    """
    argv = sys.argv[1:]
    app_id, instance, port = _app_identity()
    if not app_id:
        print("[错误] 无法确定应用标识（请从工程目录运行）。", file=sys.stderr)
        return PROBE_ERROR
    if "--probe" in argv:
        status = probe_port(port, app_id, instance)
        if status == "ours":
            return PROBE_OURS
        if status == "stale":
            # v1.70.1：旧安装残留服务（页面已 404）占用端口 → 结束它并让启动脚本拉起当前版本
            print(f"[提示] 检测到本应用的旧版本残留服务占用端口 {port}。", file=sys.stderr)
            if stop_stale_instance(port, app_id, instance):
                print("[提示] 旧服务已结束，将启动当前版本。", file=sys.stderr)
                return PROBE_DOWN
            print("[警告] 无法自动结束旧服务，请手动关闭占用端口的进程后重试。", file=sys.stderr)
            print("[提示] 如需保留多份副本，可设 GSCD_DISABLE_STALE_CLEANUP=1 关闭自动清理。", file=sys.stderr)
            return PROBE_STALE
        if status == "foreign":
            print(f"[错误] 端口 {port} 已被其他程序占用（不是本应用）。", file=sys.stderr)
            print("[解决] 请关闭占用该端口的程序后重试，或修改应用端口配置。", file=sys.stderr)
            return PROBE_FOREIGN
        return PROBE_DOWN
    if "--focus" in argv:
        try:
            focus_page(title_markers(instance))
        except Exception:
            pass
        return PROBE_OURS
    open_page(f"http://127.0.0.1:{port}/", port)
    return PROBE_OURS


if __name__ == "__main__":
    sys.exit(_cli())
