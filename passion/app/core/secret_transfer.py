"""使用密语自动转存（v1.37.0）。

设计要点
--------
1. **独立标记**：每家网盘各自一个「首次填入有效 Cookie 且已转存」标记，落在
   ``save_proj/data/.secret_transfer_flags.json``（用户数据，不入库），与工具首次
   使用标记（.first_run_done / .disclaimer_agreed）完全隔离、互不影响。
2. **触发条件**：管理 Cookie 中新增 / 编辑 / 选用 Cookie 后，用「当前生效凭据」真实
   调用 account_info + list_dir 检测有效性；只有有效且该网盘标记未置位时才转存。
   转存**成功**才置位；失败不置位，下次操作 Cookie 会自动重试。
3. **自动更新后**：版本变化（自动更新 / 手动覆盖）时还原三家标记，再逐个检测现有
   凭据；有效的自动转存并置位，失效的保留未置位 —— 用户之后在管理 Cookie 里重新
   设置有效 Cookie 时会自动补转存。
4. **三家逻辑完全一致**：provider 只实现 share_items / transfer_items，编排层统一
   决定「转存整个分享目录」还是「只删同名 README 再转存 README」，绝不删除用户
   网盘里已存在的同名文件夹。
5. **降级保障**：官方分享接口失效时，把工程内 ``docs/.../README.md``（与分享中
   README.md 内容完全一致，19123 字节）上传到同名文件夹，保证功能始终可用。
6. **异步 + 5 秒 Toast**：转存在后台线程执行，不阻塞 Cookie 对话框；成功后写入
   一次性通知队列，前端轮询消费并弹出 5 秒自动关闭的 Toast。

技术方案（三家转存 API，均经官方网页脚本 / 开源实现 / 匿名实测交叉核对）
------------------------------------------------------------------------
- 百度：/api/gettemplatevariable(bdstoken) → /share/verify(randsk→BDCLND/sekey)
        → /share/list(根目录/子目录) → /share/transfer(fsidlist + path)
- 夸克：share/sharepage/token(pwd_id+passcode→stoken) → share/sharepage/detail
        → share/sharepage/save(fid_list+fid_token_list+to_pdir_fid) → task(status=2)
- 迅雷：GET /drive/v1/share → GET /drive/v1/share/detail
        → POST /drive/v1/share/restore → GET /drive/v1/tasks/{id}(progress=100)
"""
import json
import threading
import time
import uuid
from pathlib import Path

from .. import config
from . import version
from .credential_store import credential_store
from .registry import get_provider

# ---------------------------------------------------------------- 常量与路径
SHARE_CONFIG_PATH = config.PASSION_DIR / "app" / "share_links.json"
# 以下四个文件全部位于 save_proj/data（用户数据，随 .gitignore 忽略，绝不入库）
FLAGS_PATH = config.DATA_DIR / ".secret_transfer_flags.json"
PENDING_PATH = config.DATA_DIR / ".pending_post_update"
NOTICES_PATH = config.DATA_DIR / ".secret_transfer_notices.json"

DEFAULT_FOLDER = "GSYCD网盘同步工具二开和使用密语"
DEFAULT_README = "README.md"
ROOT_HANDLE = {"baidu": "/", "quark": "0", "xunlei": ""}

_lock = threading.RLock()
_inflight: set = set()


# ---------------------------------------------------------------- 轻量持久化
def _read_json(path: Path, default):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else default
    except (OSError, ValueError):
        return default


def _write_json(path: Path, data: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass  # 用户数据目录不可写时不影响主流程


def load_config() -> dict:
    """读取三个官方分享地址；文件损坏时回退内置默认值，保证功能不中断。"""
    cfg = _read_json(SHARE_CONFIG_PATH, {})
    links = cfg.get("links") if isinstance(cfg.get("links"), dict) else {}
    if not links:
        links = {
            "baidu": {"name": "百度网盘", "url": "https://pan.baidu.com/s/127zOe2aelJ5C7QMoOAUalw?pwd=yg9d", "pwd": "yg9d"},
            "quark": {"name": "夸克网盘", "url": "https://pan.quark.cn/s/b4d3a838c537?pwd=XeAc", "pwd": "XeAc"},
            "xunlei": {"name": "迅雷云盘", "url": "https://pan.xunlei.com/s/VP8DY_iqmVtbbvH9O5V6Q7WTA1?pwd=c8ku", "pwd": "c8ku"},
        }
    return {
        "folder_name": cfg.get("folder_name") or DEFAULT_FOLDER,
        "readme_name": cfg.get("readme_name") or DEFAULT_README,
        "links": links,
    }


# ---------------------------------------------------------------- 独立标记
def is_done(cloud: str) -> bool:
    with _lock:
        data = _read_json(FLAGS_PATH, {})
        return bool((data.get("flags") or {}).get(cloud, {}).get("done"))


def mark_done(cloud: str, reason: str) -> None:
    with _lock:
        data = _read_json(FLAGS_PATH, {})
        data["version"] = version.current()["version"]
        flags = data.setdefault("flags", {})
        flags[cloud] = {
            "done": True,
            "reason": reason,
            "version": version.current()["version"],
            "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        _write_json(FLAGS_PATH, data)


def reset_all(cur_version: str = "") -> None:
    """还原三家「首次有效 Cookie」标记（自动更新后 / 版本变化时调用）。"""
    with _lock:
        _write_json(FLAGS_PATH, {
            "version": cur_version or version.current()["version"],
            "flags": {},
            "reset_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        })


# ---------------------------------------------------------------- 更新标记
def write_pending(old_version: str, new_version: str) -> None:
    """自动更新部署前写入「待更新后处理」标记（save_proj/data，重启后仍存在）。"""
    _write_json(PENDING_PATH, {
        "from": old_version, "to": new_version,
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
    })


def consume_pending():
    try:
        data = _read_json(PENDING_PATH, {})
    finally:
        try:
            PENDING_PATH.unlink(missing_ok=True)
        except OSError:
            pass
    return data or None


# ---------------------------------------------------------------- 通知队列
def push_notice(notice: dict) -> None:
    notice.setdefault("id", uuid.uuid4().hex[:12])
    notice.setdefault("at", time.strftime("%Y-%m-%d %H:%M:%S"))
    with _lock:
        data = _read_json(NOTICES_PATH, {})
        items = list(data.get("notices") or [])[-20:]
        items.append(notice)
        _write_json(NOTICES_PATH, {"notices": items})


def consume_notices() -> list:
    with _lock:
        data = _read_json(NOTICES_PATH, {})
        items = list(data.get("notices") or [])
        if items:
            _write_json(NOTICES_PATH, {"notices": []})
        return items


# ---------------------------------------------------------------- 有效性检测
def valid_provider(cloud: str):
    """用当前生效凭据真实调用两个低风险接口，确认 Cookie 确实可用。

    返回 (是否有效, provider)；任何异常都视为无效（不置位、不转存）。
    """
    rec = credential_store.get_effective(cloud)
    if not rec:
        return False, None
    try:
        provider = get_provider(cloud, rec.get("alias"))
        provider.account_info()
        provider.list_dir(ROOT_HANDLE.get(cloud, ""))
        return True, provider
    except Exception:
        return False, None


# ---------------------------------------------------------------- 转存编排
def _fallback_upload(provider, existing, root: str, folder_name: str,
                     readme_name: str) -> None:
    """官方分享接口失效时的兜底：上传工程内同内容 README（内容与分享完全一致）。

    严格遵守「不删除同名文件夹」：已存在时只删除文件夹内同名 README 再上传。
    """
    local = config.ROOT_DIR / "docs" / folder_name / "README.md"
    if not local.is_file():
        raise RuntimeError("工程内置使用密语 README 不存在，无法降级上传")
    if existing:
        target = existing["id"]
        provider.delete_same_names(target, [readme_name])
    else:
        target = provider.mkdir(root, folder_name)
        waiter = getattr(provider, "wait_dir_visible", None)
        if callable(waiter):
            target = waiter(root, folder_name, target) or target
    provider.upload_file(local, target, readme_name)


def transfer_one(cloud: str, provider) -> dict:
    """对单个网盘执行一次完整转存。三家流程完全一致。"""
    cfg = load_config()
    link = cfg["links"].get(cloud) or {}
    folder_name = cfg["folder_name"]
    readme_name = cfg["readme_name"]
    url, pwd = link.get("url", ""), link.get("pwd", "")
    if not url:
        raise RuntimeError(f"未配置 {cloud} 的官方分享地址")

    root = ROOT_HANDLE.get(cloud, "")
    roots = provider.list_dir(root)
    existing = next(
        (n for n in roots if n["name"] == folder_name and n["is_dir"]), None
    )

    transfer_error = ""
    try:
        # 主路径：官方分享链接自动转存。
        # 官方分享接口偶发瞬时网络 / SSL 抖动，重试一次再决定是否降级。
        try:
            snap = provider.share_items(url, pwd)
        except Exception:
            time.sleep(0.8)
            snap = provider.share_items(url, pwd)
        if existing:
            if not snap.readmes:
                raise RuntimeError("分享中未找到 README 条目，无法精确更新已有目录")
            # 关键约束：只移除同名 README，绝不删除用户网盘里已存在的同名文件夹
            provider.delete_same_names(existing["id"], [r.name for r in snap.readmes])
            provider.transfer_items(snap.readmes, existing["id"], snap)
            action = "updated"
        else:
            provider.transfer_items([snap.folder], root, snap)
            action = "saved"
        method = "transfer"
    except Exception as e:  # noqa: BLE001 - 任何分享侧失败都降级，保证功能可用
        transfer_error = f"{e.__class__.__name__}: {e}"
        # 三家平台都不允许「转存自己创建的分享」（夸克 41017 / 迅雷明确报错 / 百度 errno=2）。
        # 当前账号若正是分享者本人，属正常平台限制，直接由工程内同内容 README 完成落地。
        cause = ("当前账号即分享者本人，平台不允许转存自己的分享（正常平台限制）"
                 if "自己" in transfer_error else "官方分享接口暂不可用")
        print(f"[密语转存] {cloud} 官方分享转存未成功（{cause}），"
              f"自动降级为上传工程内同内容 README：{transfer_error}")
        _fallback_upload(provider, existing, root, folder_name, readme_name)
        method = "upload"
        action = "updated" if existing else "saved"

    return {
        "ok": True, "cloud": cloud,
        "action": action, "method": method,
        "transfer_error": transfer_error,
    }


# ---------------------------------------------------------------- 异步调度
def _worker(cloud: str, reason: str) -> None:
    try:
        ok, provider = valid_provider(cloud)
        if not ok:
            # 凭据失效 / 未配置：不置位、不通知（静默）。用户重设有效 Cookie 时会自动补转存。
            print(f"[密语转存] {cloud} 凭据无效或未配置，跳过（{reason}）")
            return
        result = transfer_one(cloud, provider)
        mark_done(cloud, reason)
        name = config.CLOUD_NAMES.get(cloud, cloud)
        verb = "已更新" if result["action"] == "updated" else "已转存"
        push_notice({
            "cloud": cloud, "cloud_name": name,
            "action": result["action"], "method": result["method"],
            "reason": reason,
            "message": f"{verb}使用密语到{name}中",
        })
        print(f"[密语转存] {cloud} {result['action']} / {result['method']} 成功（{reason}）")
    except Exception as e:  # noqa: BLE001 - 后台任务绝不能影响主程序
        print(f"[密语转存] {cloud} 失败（{reason}）：{e.__class__.__name__}: {e}")
    finally:
        with _lock:
            _inflight.discard(cloud)


def schedule(cloud: str, reason: str = "cookie") -> bool:
    """标记未置位时启动一次后台转存；同网盘并发去重、成功后幂等。"""
    if cloud not in config.CLOUD_IDS:
        return False
    # 用户明确「不同意」免责声明后，不再向其网盘写入任何内容
    try:
        from ..api import misc

        if misc.is_rejected():
            return False
    except Exception:
        pass
    with _lock:
        if is_done(cloud) or cloud in _inflight:
            return False
        _inflight.add(cloud)
    threading.Thread(
        target=_worker, args=(cloud, reason), daemon=True,
        name=f"gscd-secret-{cloud}",
    ).start()
    return True


# ---------------------------------------------------------------- 启动处理
def startup_check() -> dict:
    """服务启动时调用：处理「自动更新后 / 版本变化」语义。

    自动更新会重启服务：部署前写下的 pending 标记（或 .versions 版本号变化）都会
    触发「还原三家标记 → 逐个检测现有有效 Cookie → 自动转存 → 成功置位」。
    失效的网盘保持未置位，等用户重设有效 Cookie 时自动补转存。
    """
    cur = version.current()["version"]
    pending = consume_pending()
    data = _read_json(FLAGS_PATH, {})
    recorded = str(data.get("version") or "")
    if pending is None and recorded == cur:
        return {"triggered": False, "version": cur}
    reset_all(cur)
    for cloud in config.CLOUD_IDS:
        schedule(cloud, "update" if pending else "version_change")
    print(f"[密语转存] 检测到版本更新 {recorded or '(无)'} → {cur}：已还原三家标记并重新调度")
    return {"triggered": True, "from": recorded, "to": cur,
            "pending": bool(pending), "version": cur}


def debug_status() -> dict:
    """诊断用状态快照（不含任何凭据内容）。"""
    data = _read_json(FLAGS_PATH, {})
    with _lock:
        inflight = sorted(_inflight)
    return {
        "version": version.current()["version"],
        "flags": data.get("flags") or {},
        "pending": PENDING_PATH.exists(),
        "inflight": inflight,
        "notices": len(_read_json(NOTICES_PATH, {}).get("notices") or []),
    }
