# -*- coding: utf-8 -*-
"""视频下载引擎：yt-dlp 集成、任务线程模型、取消、上传网盘衔接、封面抽帧。

移植自参考工程 download_spider_tool 的 server.py（_download_one / _run_download），
改造要点：
- 任务按 (project, cloud) 隔离，每页签同时仅一个任务，与备份引擎共用页签锁互斥；
- 下载目录 = 同步目录/<下载子目录>；上传阶段逐文件调 Provider.upload_file；
- 下载记录写入项目数据目录 records.json（增量），开关开启时上传"下载记录.json"到网盘；
- 一期不做浏览器兼容转码，保留原始文件；封面抽帧依赖 FFmpeg（可选）。
"""
from __future__ import annotations

import copy
import re
import shutil
import subprocess
import threading
import time
import traceback
from concurrent.futures import CancelledError, ThreadPoolExecutor, wait, FIRST_COMPLETED
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from ... import config
from ...providers.base import CloudProvider, ProviderError
from .. import project_store
from ..registry import get_provider
from . import store
from .platforms import COOKIE_DOMAINS, PLATFORMS, detect_platform, write_netscape_cookiefile

MAX_CONCURRENCY = 3          # 并发下载量上限（列表下载「并发下载量」输入框 1-3，默认 1）
DOWNLOAD_CANCELLED_HINT = "下载已由用户停止"


def _yt_windows_filenames() -> bool:
    """yt-dlp 文件名清洗：Windows 保持 True，macOS 关闭以免误删合法字符。"""
    from ..platform_compat import yt_windows_filenames

    return yt_windows_filenames()

# v1.35.0：下载子目录允许为空（空 = 本地同步目录根 / 网盘备份目标目录根）；
# 列表下载解析出多个页签时，按页签名字再建一层子文件夹分类存放。
# 相对目录统一为 "sub_dir/group"，两者都为空时是 ""（根目录）。


def _safe_group_name(raw) -> str:
    """把列表页签名字转成安全的单层目录名（去非法字符、防 Windows 保留名、限长）。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    try:
        return store.sanitize_name(text, "分组名")
    except Exception:
        return ""


def _rel_dir(job: dict, group: str = "") -> str:
    """某条下载项相对「同步目录 / 网盘备份目标目录」的目录；返回 '' 表示根目录。

    由基础子目录（可为空）与页签分组名（可为空）拼成，不含路径穿越。
    """
    base = str(job.get("sub_dir") or "").strip().strip("\\/")
    leaf = _safe_group_name(group)
    return "/".join(p for p in (base, leaf) if p)


# v1.59.6：停止时清理未完成视频的残留文件 ---------------------------------
# yt-dlp 下载过程中会产生 .part（分片/合并中的半成品）、.ytdl（分片续传状态）、
# -FragN（并发分片临时块）、.f<数字>.<ext>（DASH 合并前的单路流）等文件。
_TEMP_ARTIFACT_RE = re.compile(
    r"(\.part|\.ytdl|\.temp|\.tmp|-Frag\d+|\.f\d+\.[A-Za-z0-9]+)$", re.IGNORECASE
)


def _is_temp_artifact(name: str) -> bool:
    """是否 yt-dlp 下载过程中的半成品/中间文件（不是最终视频产物）。"""
    return bool(_TEMP_ARTIFACT_RE.search(name or ""))


def _safe_unlink(path: Path) -> bool:
    """删除文件；被占用 / 不存在等情形静默失败，不中断下载流程。"""
    try:
        path.unlink(missing_ok=True)
        return True
    except OSError:
        return False

# 内容级元信息（写入 records.json）
_RECORD_META_KEYS = (
    "title", "description", "uploader", "uploader_id", "channel",
    "channel_id", "creator", "artist", "album", "track", "genre",
    "tags", "categories", "duration", "view_count", "like_count",
    "comment_count", "upload_date", "timestamp", "release_date",
    "location", "age_limit", "availability", "live_status",
    "channel_follower_count",
)
_RECORD_MEDIA_KEYS = ("resolution", "width", "height", "fps", "ext")


class DownloadCancelled(Exception):
    """任务被用户停止：progress_hook / 循环检查点抛出。"""


def _find_ffmpeg() -> str | None:
    """按 插件目录 → 工程根目录 → 系统 PATH 顺序查找 ffmpeg（可选依赖，缺失返回 None）。

    v1.51.0：FFmpeg 已从工具包移出，作为可独立安装的插件组件放在
    ``plugins/ffmpeg/``；旧版安装目录里的 ``ffmpeg/`` 仍然保留在候选里，
    老用户升级后不装组件也能继续用。
    macOS 分支复用同一顺序，但二进制不带 .exe，并支持 arm64 / x86_64 命名与 Homebrew。
    """
    from ..platform_compat import ffmpeg_candidates, ffmpeg_system_paths

    for candidate in ffmpeg_candidates(config.ROOT_DIR):
        if candidate.is_file():
            return str(candidate)
    for system_path in ffmpeg_system_paths():
        if Path(system_path).is_file():
            return system_path
    return shutil.which("ffmpeg")


_FFMPEG_CACHE: dict = {"path": None, "checked": False}
_FFMPEG_LOCK = threading.Lock()


def ffmpeg_path() -> str | None:
    with _FFMPEG_LOCK:
        if not _FFMPEG_CACHE["checked"]:
            _FFMPEG_CACHE["path"] = _find_ffmpeg()
            _FFMPEG_CACHE["checked"] = True
        return _FFMPEG_CACHE["path"]


def reset_ffmpeg_cache() -> None:
    with _FFMPEG_LOCK:
        _FFMPEG_CACHE["path"] = None
        _FFMPEG_CACHE["checked"] = False


def _yt_dlp_js_runtime_options() -> dict:
    """探测可用的 JavaScript 运行时（deno/node/bun），供新版 yt-dlp 解析 YouTube 使用。

    格式要求：{runtime: {config}}，config 至少含 {"path": 二进制路径}。
    """
    runtimes: dict = {}
    for name in ("deno", "node", "bun"):
        path = shutil.which(name)
        if path:
            runtimes[name] = {"path": path}
    return {"js_runtimes": runtimes} if runtimes else {}


def _friendly_error(exc: Exception) -> str:
    """把 yt-dlp 异常转成面向用户的短错误文案。"""
    text = str(exc) or exc.__class__.__name__
    text = re.sub(r"\s+", " ", text).strip()
    lowered = text.lower()
    if "sign in to confirm" in lowered or "bot" in lowered and "youtube" in lowered:
        return "YouTube 要求登录验证：请在下载器凭证中配置有效的 YouTube 登录 Cookie"
    if "cookie" in lowered and ("no longer valid" in lowered or "expired" in lowered):
        return "平台 Cookie 已失效：请在下载器凭证中更新该平台的登录 Cookie"
    if "requested format" in lowered and "not available" in lowered:
        return "未找到可下载的视频格式（B 站等 DASH 平台需要安装 FFmpeg 后重试）"
    if "unsupported url" in lowered:
        return "不支持的链接格式：平台可能已调整页面结构，或该链接不属于可识别的视频页"
    return text[:400]


class DownloadEngine:
    """进程内单例：按 (project, cloud) 管理下载任务，每页签同时仅一个。"""

    def __init__(self):
        self.jobs: dict[tuple, dict] = {}   # (project, cloud) -> job

    # ---------- 对外入口 ----------
    def running_for(self, project: str, cloud: str) -> bool:
        job = self.jobs.get((project, cloud))
        return bool(job and job["status"] == "running")

    def any_running_for_project(self, project: str) -> bool:
        return any(
            k[0] == project and j["status"] == "running" for k, j in self.jobs.items()
        )

    def snapshot(self, project: str, cloud: str) -> dict | None:
        job = self.jobs.get((project, cloud))
        return copy.deepcopy(job) if job else None

    def start(
        self,
        project: str,
        cloud: str,
        url: str,
        platform: str,
        skip_existing: bool,
        cloud_upload: bool,
        items: list | None = None,
        concurrency: int = 1,
        upload_clouds: list | None = None,
    ) -> str:
        """启动下载任务；校验通过返回 job_id，业务冲突抛 ProviderError / 409 由 API 层转换。

        items：列表下载勾选模式直接传入待下载项 [{url, title}]（跳过列表解析）；
        concurrency：并发下载量（1-3，默认 1 = 逐个下载）；
        upload_clouds：开启下载到网盘时的多目标网盘 id；为 None 时回退为当前 cloud（旧行为）。
        """
        data = project_store.load(project)
        sync_path = data.get("sync_path")
        if not sync_path:
            raise ProviderError("请先为项目选择同步目录", "API_ERROR")
        if data.get("is_file"):
            raise ProviderError("同步对象为单个文件，下载器需要目录型同步目录", "API_ERROR")
        if not Path(sync_path).is_dir():
            raise ProviderError(f"本地同步目录不存在：{sync_path}", "API_ERROR")
        settings = store.load_settings(project, cloud)
        # v1.35.0：下载子目录允许为空 —— 空表示直接落到本地同步目录根 /
        # 网盘备份目标目录根，不再拦截「开始下载」。
        sub_dir = str(settings.get("sub_dir") or "").strip().strip("\\/")

        # 目标网盘列表：旧请求不带 upload_clouds 时只上传当前 cloud；
        # 新界面允许多选，去重后逐个上传，未知 id 直接忽略。
        targets = []
        for cid in (upload_clouds or [cloud]):
            cid = str(cid)
            if cid in (data.get("clouds") or {}) and cid not in targets:
                targets.append(cid)
        if not targets:
            targets = [cloud]
        if cloud_upload:
            missing = [cid for cid in targets
                       if (data["clouds"].get(cid) or {}).get("target_dir") is None]
            if missing:
                raise ProviderError(
                    "开启「下载到网盘」前，请先为所选网盘在「备份目录」中选择文件夹", "API_ERROR"
                )

        if (project, cloud) in self.jobs and self.jobs[(project, cloud)]["status"] == "running":
            raise ProviderError("当前页签已有下载任务进行中", "API_ERROR")

        # 列表勾选模式：条目必须为合法 URL；group 为列表页签名（多页签时自动分子文件夹）
        list_items = []
        for it in (items or []):
            if not isinstance(it, dict):
                continue
            item_url = str(it.get("url") or "").strip()
            if item_url.startswith(("http://", "https://")):
                list_items.append({
                    "url": item_url,
                    "title": str(it.get("title") or "").strip()[:180],
                    "group": _safe_group_name(it.get("group")),
                })
        if items is not None and not list_items:
            raise ProviderError("列表中没有可下载的勾选项", "API_ERROR")
        try:
            concurrency = max(1, min(3, int(concurrency)))
        except (TypeError, ValueError):
            concurrency = 1

        # 平台解析：general=强制通用（匿名）；四平台=用户显式选择；auto=按 URL 识别
        if platform == "general":
            resolved_platform = ""
        elif platform in PLATFORMS:
            resolved_platform = platform
        else:
            resolved_platform = detect_platform(url) or ""
        # vNext：通用模式（未识别具体平台 / 用户显式选「通用」）在 yt-dlp 失败后
        # 允许用 generic_web（TS 分片列表解析合并方案）兜底解析接口链与 HLS。
        generic_mode = not bool(resolved_platform)
        job_id = f"dl_{int(time.time())}_{threading.get_ident() % 10000}"
        job = {
            "job_id": job_id,
            "project": project,
            "cloud": cloud,
            "url": url,
            "platform": resolved_platform or detect_platform(url),
            "generic_mode": generic_mode,
            "sub_dir": sub_dir,
            "skip_existing": bool(skip_existing),
            "cloud_upload": bool(cloud_upload),
            "upload_clouds": list(targets) if cloud_upload else [],
            "list_items": list_items or None,
            "concurrency": concurrency,
            "status": "running",
            "phase": "preparing",       # preparing / downloading / uploading
            "message": "正在准备下载…",
            "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "finished_at": None,
            "total": 0,
            "done": 0,
            "download_progress": 0.0,
            "upload_progress": None,    # 未开启/未开始上传 = None
            "items": [],
            "logs": [],
            "cancel": False,
        }
        self.jobs[(project, cloud)] = job
        threading.Thread(target=self._worker, args=(job,), daemon=True, name=f"dl-{job_id}").start()
        return job_id

    def cancel(self, project: str, cloud: str) -> bool:
        job = self.jobs.get((project, cloud))
        if not job or job["status"] != "running" or job.get("cancel"):
            return False
        job["cancel"] = True
        self._log(job, "收到停止请求，正在中断当前下载…")
        return True

    # ---------- 任务主流程 ----------
    def _log(self, job: dict, msg: str):
        job["logs"].append(f"[{time.strftime('%H:%M:%S')}] {msg}")
        del job["logs"][:-200]

    def _check_cancel(self, job: dict):
        if job.get("cancel"):
            raise DownloadCancelled()

    def _worker(self, job: dict):
        # 延迟导入备份引擎（备份 engine.py 顶层 import 本模块，避免循环导入）
        from ..engine import engine as backup_engine

        # 下载可能上传到多个网盘：按 id 排序一次性非阻塞占用全部相关页签锁，
        # 避免与另一个多目标任务交叉持锁造成死锁；任一锁被占即直接失败（旧行为等价）。
        cloud_ids = sorted(set([job["cloud"]] + list(job.get("upload_clouds") or [])))
        acquired = []
        for cid in cloud_ids:
            lock = backup_engine.tab_lock(job["project"], cid)
            if not lock.acquire(blocking=False):
                for held in reversed(acquired):
                    held.release()
                job["status"] = "failed"
                job["message"] = "相关网盘已有备份任务进行中，请等待完成后再下载"
                job["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                return
            acquired.append(lock)
        try:
            self._download_phase(job)
            if job["status"] == "running" and job.get("cloud_upload"):
                self._upload_phase(job)
            self._finalize(job)
        except DownloadCancelled:
            job["status"] = "stopped"
            job["message"] = DOWNLOAD_CANCELLED_HINT
            self._log(job, "任务已停止（已完成的文件保留，未完成的文件已清理）")
        except ProviderError as e:
            job["status"] = "failed"
            job["message"] = e.message
            self._log(job, f"失败：{e.message}")
        except Exception as e:
            job["status"] = "failed"
            job["message"] = f"未预期错误：{_friendly_error(e)}"
            self._log(job, traceback.format_exc()[-500:])
        finally:
            for held in reversed(acquired):
                held.release()
            job["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")

    def _finalize(self, job: dict):
        if job["status"] != "running":
            return
        items = job["items"]
        failed = [i for i in items if i["status"] == "failed"]
        upload_failed = [i for i in items if i.get("upload_status") == "failed"]
        if failed or upload_failed:
            job["status"] = "completed_with_errors"
            job["message"] = f"部分失败：下载失败 {len(failed)} 个" + (
                f"，上传失败 {len(upload_failed)} 个" if upload_failed else ""
            )
        else:
            job["status"] = "completed"
            job["message"] = "下载完成" + ("（已全部上传到网盘）" if job.get("cloud_upload") else "")

    def _set_items(self, job: dict, entries: list[tuple[str, str, str]]):
        """entries: [(标题, URL, 页签分组名)]；分组名为空表示该条不分文件夹。"""
        job["items"] = [
            {
                "id": str(i),
                "title": title,
                "url": url,
                "group": group or "",
                "status": "queued",
                "progress": 0.0,
                "downloaded_bytes": 0,
                "total_bytes": 0,
                "speed": None,
                "eta": None,
                "filename": "",
                "error": "",
                "upload_status": None,
            }
            for i, (title, url, group) in enumerate(entries)
        ]
        job["total"] = len(entries)

    def _update_item(self, job: dict, item_id: str, **updates):
        for item in job["items"]:
            if item["id"] == item_id:
                item.update(updates)
                break
        self._recompute(job)

    def _recompute(self, job: dict):
        items = job["items"]
        if items:
            job["download_progress"] = round(
                sum(float(i.get("progress", 0)) for i in items) / len(items), 1
            )
            job["done"] = sum(1 for i in items if i["status"] in ("completed", "skipped"))

    # ---------- 下载阶段 ----------
    def _download_phase(self, job: dict):
        project, cloud = job["project"], job["cloud"]
        data = project_store.load(project)
        sync_root = Path(data["sync_path"])
        # v1.35.0：子目录可为空，页签分组可叠加；相对目录 = sub_dir/group，
        # 两者都空时 rel 为 ''，即直接落在同步目录根。
        base_rel = _rel_dir(job)
        # 分片并发数：默认 16，限制在 1~32，供每个 _download_one 复用
        job["fragment_concurrency"] = max(1, min(32, int(job.get("fragment_concurrency") or 16)))

        item_dirs: dict = {}
        cookiefile, cookie_name = self._make_cookiefile(project, cloud, job.get("platform"))
        try:
            self._log(job, f"下载目录：{base_rel or '同步目录根目录'}")
            if cookie_name:
                self._log(job, f"使用平台凭证：{cookie_name}")
            elif job.get("platform"):
                self._log(job, "该平台未配置凭证，将以匿名方式下载（受限时请在下载器凭证中配置）")

            if job.get("list_items"):
                # 列表勾选模式：前端已解析好标题、链接与所属页签，直接下载
                entries = [
                    (i["title"] or "未命名视频", i["url"], _safe_group_name(i.get("group")))
                    for i in job["list_items"]
                ]
                self._log(job, f"列表勾选模式：共 {len(entries)} 个视频，并发量 {job.get('concurrency', 1)}")
            else:
                entries = [(t, u, "") for t, u in self._resolve_urls(job, cookiefile)]
            groups = sorted({g for _, _, g in entries if g})
            if groups:
                preview = "、".join(groups[:6]) + ("…" if len(groups) > 6 else "")
                self._log(job, f"按页签归类：{len(groups)} 个分组（{preview}），各自新建同名子文件夹")
            job["phase"] = "downloading"
            job["message"] = "正在下载…" if len(entries) > 1 else "正在解析视频信息…"
            self._set_items(job, entries)
            self._log(job, f"高速下载已启用：HLS/DASH 分片并发 {job['fragment_concurrency']}，原生 HLS 下载器")
            if len(job["items"]) == 1 and not job.get("list_items"):
                # 普通单视频模式：解析出真实标题前先占位（progress_hook 回填）；
                # 列表勾选模式（哪怕只勾 1 条）必须保留已解析标题，供下方强制命名
                job["items"][0]["title"] = "正在解析视频…"

            # 预建每条下载项所需目录，避免多个下载线程同时 mkdir 的竞态；
            # rel 为空时复用同步目录根，不再创建空名子目录。
            item_dirs = {}
            for item in job["items"]:
                rel = _rel_dir(job, item.get("group"))
                d = sync_root / rel if rel else sync_root
                d.mkdir(parents=True, exist_ok=True)
                item_dirs[item["id"]] = (d, rel)

            cancel_event = threading.Event()
            executor = ThreadPoolExecutor(
                max_workers=max(1, min(3, int(job.get("concurrency") or 1))),
                thread_name_prefix="gscd-dl",
            )
            futures = {}
            try:
                for item in job["items"]:
                    if job["cancel"] or cancel_event.is_set():
                        break
                    directory, rel_dir = item_dirs[item["id"]]
                    future = executor.submit(
                        self._download_one,
                        job, item["id"], item["url"], directory, rel_dir, cancel_event,
                        cookiefile, bool(job["skip_existing"]),
                        item["title"] if (len(job["items"]) > 1 or job.get("list_items")) else None,
                    )
                    futures[future] = item["id"]
                pending = set(futures)
                while pending:
                    done, pending = wait(pending, timeout=0.5, return_when=FIRST_COMPLETED)
                    if job["cancel"] and not cancel_event.is_set():
                        cancel_event.set()
                        for f in pending:
                            f.cancel()
                    for f in done:
                        # v1.42.1：被 cancel() 的排队 Future 会被 wait() 归入 done，
                        # result() 抛 CancelledError；跳过即可，不记成下载失败。
                        if f.cancelled():
                            continue
                        item_id = futures[f]
                        try:
                            f.result()
                        except CancelledError:
                            continue
                        except DownloadCancelled:
                            self._update_item(job, item_id, status="stopped")
                        except Exception as exc:
                            self._update_item(
                                job, item_id, status="failed",
                                error=_friendly_error(exc)[:500],
                            )
            finally:
                executor.shutdown(wait=False)

            if job["cancel"]:
                raise DownloadCancelled()
        finally:
            # v1.59.6：停止后的任务级兜底清理。即使某个下载线程异常退出、
            # 没能执行 _download_one 自身的 except 清理，这里也会把目录里
            # 残留的 .part/.ytdl/分片临时块扫掉，确保下次不会被误判为完成。
            if job.get("cancel"):
                self._cleanup_cancelled(job, item_dirs)
            if cookiefile is not None:
                try:
                    cookiefile.unlink(missing_ok=True)
                except OSError:
                    pass

    def _resolve_urls(self, job: dict, cookiefile) -> list[tuple[str, str]]:
        """解析出待下载的 [(标题, URL)] 列表；YouTube 播放列表自动展开。"""
        url = job["url"]
        is_playlist = job.get("platform") == "youtube" and bool(
            parse_qs(urlsplit(url).query).get("list", [""])[0].strip()
        )
        if not is_playlist:
            return [(url, url)]
        import yt_dlp

        self._log(job, "检测到 YouTube 播放列表，正在读取列表…")
        options = {
            "extract_flat": "in_playlist",
            "skip_download": True,
            "ignoreerrors": True,
            "quiet": True,
            "socket_timeout": 15,
            "retries": 3,
        }
        options.update(_yt_dlp_js_runtime_options())
        if cookiefile is not None:
            options["cookiefile"] = str(cookiefile)
        with yt_dlp.YoutubeDL(options) as downloader:
            info = downloader.extract_info(url, download=False)
        entries = (info or {}).get("entries") or []
        urls = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            entry_url = entry.get("webpage_url") or entry.get("url") or ""
            if not str(entry_url).startswith(("http://", "https://")):
                vid = entry.get("id")
                entry_url = f"https://www.youtube.com/watch?v={vid}" if vid else ""
            if entry_url:
                urls.append((str(entry.get("title") or entry.get("id") or "未命名视频"), entry_url))
        if not urls:
            raise ProviderError("未能从此链接中读取到视频列表", "API_ERROR")
        self._log(job, f"列表共 {len(urls)} 个视频")
        return urls

    def _make_cookiefile(self, project: str, cloud: str, platform: str | None):
        """生成临时 Netscape cookiefile；无凭证返回 (None, "")。"""
        # 凭证已全局唯一选用：不再按 URL 识别出的平台挑凭证，用户选哪条就用哪条。
        record = store.get_active_cookie(project, cloud, platform)
        if not record or not record.get("fields"):
            return None, ""
        rec_platform = str(record.get("platform") or "")
        domain = COOKIE_DOMAINS.get(rec_platform) or COOKIE_DOMAINS.get(platform or "")
        if not domain:
            return None, ""
        import tempfile

        handle, temp_name = tempfile.mkstemp(prefix="gscd-dl-", suffix=".txt")
        import os

        os.close(handle)
        path = Path(temp_name)
        try:
            write_netscape_cookiefile(path, record["fields"], domain)
        except OSError:
            path.unlink(missing_ok=True)
            raise
        return path, str(record.get("name") or "")

    def _is_confirmed_complete(self, job: dict, rel_dir: str, filename: str, size: int) -> bool:
        """下载记录里存在同名条目且字节数一致 → 本程序确认「已下载完成」的文件。

        记录只在 _write_download_record（下载成功）时写入，因此中断残留的
        坏 MP4 不会有记录，或记录大小与磁盘不一致，据此可与完整文件区分。
        """
        try:
            data = store.load_records(job["project"], job["cloud"])
        except Exception:
            return False
        for r in data.get("records", []):
            if str(r.get("sub_dir") or "") == rel_dir and r.get("file") == filename:
                try:
                    return size > 0 and int(r.get("size") or 0) == size
                except (TypeError, ValueError):
                    return False
        return False

    def _purge_stale_artifacts(self, job: dict, directory: Path, rel_dir: str,
                               url: str, forced_title, skip_existing: bool) -> set:
        """下载前清理「上次停止」遗留的文件（v1.59.6）。

        列表勾选模式的文件名可精确推算（标题 + URL 短哈希），据此：
        - 半成品 / 中间文件（.part、.ytdl、-FragN、.f<id>.<ext>）一律删除；
        - 同名最终视频：只有下载记录确认已完成且大小一致才保留，否则视为
          上次中断留下的损坏文件，删除后重新下载，杜绝「跳过已存在文件」
          把不可播放的坏 MP4 当成已完成而跳过。
        返回「受保护的已确认完成文件」集合，供异常清理时避免误删。

        普通单视频模式的文件名含 %(title)s / %(id)s 无法预算，交给
        .part 过渡与本函数之外的异常清理兜底。
        """
        protected: set = set()
        if not forced_title:
            return protected
        import hashlib

        short_id = hashlib.md5(url.encode("utf-8")).hexdigest()[:10]
        stem = f"{store.sanitize_name(forced_title, '视频标题')} [{short_id}]"
        try:
            entries = list(directory.iterdir())
        except OSError:
            return protected
        removed = 0
        for p in entries:
            if not p.is_file() or not p.name.startswith(stem):
                continue
            suffix = p.name[len(stem):].lower()
            if suffix not in store.VIDEO_EXTS:
                # 只删 yt-dlp 的临时/中间产物；同名封面、字幕等用户文件不动
                if _is_temp_artifact(p.name) and _safe_unlink(p):
                    removed += 1
                continue
            if not skip_existing:
                # 覆盖模式：yt-dlp 会直接重写最终文件，无需先删
                continue
            try:
                size = p.stat().st_size
            except OSError:
                size = 0
            if self._is_confirmed_complete(job, rel_dir, p.name, size):
                protected.add(p)
            elif _safe_unlink(p):
                removed += 1
                self._log(job, f"清理未完成的残留文件（将重新下载）：{p.name}")
        if removed:
            self._log(job, f"已清理上次中断的残留文件 {removed} 个")
        return protected

    def _cleanup_cancelled(self, job: dict, item_dirs: dict) -> int:
        """任务停止后的兜底清理：删掉全部半成品，只保留已完成 / 已跳过的文件。

        即使某个下载线程异常退出、没走到 _download_one 自身的 except 清理，
        这里也会把目录里的 .part/.ytdl/-FragN/.f<id> 等临时文件扫干净。
        非临时后缀的最终视频文件一律不动，避免误删用户已有文件。
        """
        completed = {
            i.get("filename")
            for i in job["items"]
            if i["status"] in ("completed", "skipped") and i.get("filename")
        }
        removed = 0
        seen = set()
        for directory, _rel in item_dirs.values():
            key = str(directory)
            if key in seen:
                continue
            seen.add(key)
            try:
                entries = list(directory.iterdir())
            except OSError:
                continue
            for p in entries:
                if not p.is_file() or p.name in completed:
                    continue
                if _is_temp_artifact(p.name) and _safe_unlink(p):
                    removed += 1
        if removed:
            self._log(job, f"停止后清理未完成视频的临时文件 {removed} 个（已完成文件保留）")
        return removed

    def _download_one(
        self,
        job: dict,
        item_id: str,
        url: str,
        directory: Path,
        rel_dir: str,
        cancel_event: threading.Event,
        cookiefile,
        skip_existing: bool,
        forced_title: str | None,
    ):
        """单视频下载（移植参考工程 _download_one，去除抖音直链/转码）。

        rel_dir：相对同步目录的目录（'' = 根目录），用于下载记录与封面路径。
        """
        import yt_dlp

        if job["cancel"] or cancel_event.is_set():
            raise DownloadCancelled()
        page_url = url
        self._update_item(job, item_id, status="extracting")
        created_paths: set = set()
        completed_paths: set = set()
        artifact_stems: set = set()
        downloaded_any = False
        # v1.59.6：先把上次停止遗留的坏 MP4 / 半成品删掉，否则「跳过已存在文件」
        # 会把不可播放的残留文件当成已完成。返回本程序确认完成的旧文件，异常清理时保护。
        protected_paths = self._purge_stale_artifacts(
            job, directory, rel_dir, url, forced_title, skip_existing
        )

        def progress_hook(data: dict):
            if job["cancel"] or cancel_event.is_set():
                raise DownloadCancelled()
            filename = data.get("filename")
            if isinstance(filename, str):
                path = Path(filename)
                created_paths.add(path)
                created_paths.add(Path(str(path) + ".part"))
                created_paths.add(Path(str(path) + ".ytdl"))
                artifact_stems.add(path.stem)
            info = data.get("info_dict")
            title = info.get("title") if isinstance(info, dict) else None
            if isinstance(title, str) and title and not forced_title:
                self._update_item(job, item_id, title=title)
            status = data.get("status")
            if status == "downloading":
                nonlocal downloaded_any
                downloaded_any = True
                downloaded = int(data.get("downloaded_bytes") or 0)
                total = int(data.get("total_bytes") or data.get("total_bytes_estimate") or 0)
                self._update_item(
                    job, item_id,
                    status="downloading",
                    progress=round(min(99.9, downloaded * 100 / total), 1) if total else 0,
                    downloaded_bytes=downloaded,
                    total_bytes=total,
                    speed=data.get("speed"),
                    eta=data.get("eta"),
                )
                job["message"] = "正在下载…"
            elif status == "finished":
                self._update_item(job, item_id, status="processing", progress=99.0)

        ffmpeg_binary = ffmpeg_path()
        if forced_title:
            import hashlib

            short_id = hashlib.md5(url.encode("utf-8")).hexdigest()[:10]
            outtmpl = str(directory / f"{store.sanitize_name(forced_title, '视频标题')} [{short_id}].%(ext)s")
        else:
            outtmpl = str(directory / "%(title).180B [%(id)s].%(ext)s")
        # ---- 高速下载参数（v1.33.0）----------------------------------
        # 旧版未设置 concurrent_fragment_downloads，yt-dlp 默认 1：HLS/DASH
        # 分片串行拉取，每个分片都要付一次 RTT。以用户实测的 101movies「日漫JoJo」
        # 为例，单集 360 个分片，串行仅 403 KB/s；并发 8 → 1757 KB/s，
        # 并发 16 → 2249 KB/s（约 5.6 倍）。hls_prefer_native 强制走原生
        # HlsFD（支持并发分片），避免 ffmpeg 串行拉整条 m3u8。
        # 大缓冲 + 更高重试 + 长超时，降低抖动与偶发失败造成的停顿；
        # 不设置 ratelimit / throttled_rate / sleep_interval_requests，
        # yt-dlp 不会主动限速；也不设置 retry_sleep_functions（默认不 sleep，
        # 失败后立即重试），把时间全部留给传输。
        frag_workers = max(1, min(32, int(job.get("fragment_concurrency") or 16)))
        options = {
            "format": "bestvideo*+bestaudio/best" if ffmpeg_binary else "best[ext=mp4]/best",
            "outtmpl": outtmpl,
            "noplaylist": True,
            "overwrites": not skip_existing,
            "continuedl": False,
            # v1.59.6：不再用 nopart。旧写法让 yt-dlp 直接把分片写进最终
            # .mp4，中途停止就留下一个「看起来是完整视频」的坏文件，下次
            # 开「跳过已存在文件」会误判为已完成。现在一律先写 <name>.part，
            # 下载/合并成功后才重命名为最终文件。
            "quiet": True,
            "socket_timeout": 20,
            "retries": 10,
            "fragment_retries": 10,
            "extractor_retries": 5,
            "file_access_retries": 3,
            "buffersize": 1024 * 1024,
            "concurrent_fragment_downloads": frag_workers,
            "hls_prefer_native": True,
            "skip_unavailable_fragments": True,
            "keep_fragments": False,
            "progress_hooks": [progress_hook],
            # Windows 需要按 Win32 规则清洗文件名；macOS 上该规则会误删合法字符
            "windowsfilenames": _yt_windows_filenames(),
        }
        options.update(_yt_dlp_js_runtime_options())
        if ffmpeg_binary:
            options["ffmpeg_location"] = ffmpeg_binary
        if cookiefile is not None:
            options["cookiefile"] = str(cookiefile)

        class _Logger:
            """yt-dlp 关键日志透出到任务日志（过滤 debug 与进度噪声）。"""

            _NOISE = ("[debug]", "Destination:", "Deleting", "Attached Cookies")

            def debug(self, message):
                pass

            def info(self, message):
                pass

            def warning(self, message):
                self._put(message)

            def error(self, message):
                self._put(message)

            def _put(self, message):
                text = str(message).strip()
                if text and not any(noise in text for noise in self._NOISE):
                    job["logs"].append(f"[{time.strftime('%H:%M:%S')}] {text[:300]}")
                    del job["logs"][:-200]

        options["logger"] = _Logger()

        try:
            with yt_dlp.YoutubeDL(options) as downloader:
                info = downloader.extract_info(url, download=True)
                if not info:
                    raise RuntimeError("平台未返回可下载的视频信息")
                source_path = Path(downloader.prepare_filename(info))
                created_paths.add(source_path)
                artifact_stems.add(source_path.stem)
                if skip_existing and not downloaded_any and source_path.is_file():
                    try:
                        skipped_size = source_path.stat().st_size
                    except OSError:
                        skipped_size = 0
                    self._update_item(
                        job, item_id, status="skipped", progress=100.0,
                        filename=source_path.name, total_bytes=skipped_size,
                    )
                    self._log(job, f"已存在同名文件，跳过：{source_path.name}")
                    return
                output_path = source_path
                if not output_path.is_file():
                    # DASH 合并等场景 prepare_filename 可能与实际产物不同，按目录内最新视频兜底
                    videos = sorted(
                        (p for p in directory.iterdir() if p.is_file() and not _is_temp_artifact(p.name)),
                        key=lambda p: p.stat().st_mtime,
                    )
                    output_path = videos[-1] if videos else source_path
                completed_paths.add(output_path)
                if ffmpeg_binary:
                    self._generate_thumbnail(output_path, job, rel_dir)
                self._write_download_record(job, output_path, page_url, info, forced_title, rel_dir)
                # 用最终产物大小回填：HLS 分片下载的 total_bytes 常为估算值，
                # 完成后以磁盘实际字节数为准，让任务表格的「文件大小」准确。
                try:
                    final_size = output_path.stat().st_size
                except OSError:
                    final_size = 0
                cur = next((i for i in job["items"] if i["id"] == item_id), {})
                self._update_item(
                    job, item_id, status="completed", progress=100.0,
                    filename=output_path.name,
                    total_bytes=final_size or int(cur.get("total_bytes") or 0),
                )
                self._log(job, f"下载完成：{output_path.name}")
        except Exception:
            # v1.59.6：当前条目未完成 → 删掉它产生的最终文件与所有半成品，
            # 只放行「下载记录确认完成」的旧文件与本次真正完成的产物。
            for path in created_paths:
                if path in completed_paths or path in protected_paths:
                    continue
                _safe_unlink(path)
            # progress_hook 未必记录到全部碎片（分片临时块、DASH 单路流等），
            # 再按文件名前缀扫一遍本条目目录，只删临时/中间文件。
            try:
                for p in directory.iterdir():
                    if (
                        p.is_file()
                        and _is_temp_artifact(p.name)
                        and p not in completed_paths
                        and any(p.name.startswith(s) for s in artifact_stems)
                    ):
                        _safe_unlink(p)
            except OSError:
                pass
            # vNext：通用模式下 yt-dlp「不支持 URL / 解析失败」时，用 download_video.py
            # 方案兜底解析普通网页与完整未加密 HLS；命中即视为成功，不覆盖原异常。
            if job.get("generic_mode") and not job["cancel"] and not cancel_event.is_set():
                if self._try_generic_download(
                    job, item_id, url, directory, rel_dir, cancel_event,
                    skip_existing, forced_title,
                ):
                    return
            raise

    def _generate_thumbnail(self, video_path: Path, job: dict, rel_dir: str = ""):
        """FFmpeg 抽帧生成封面（失败静默，不影响下载）。

        rel_dir 为该视频相对同步目录的目录（含页签分组），封面按相同层级存放。
        """
        try:
            ffmpeg = ffmpeg_path()
            thumb_rel = Path(rel_dir) / (video_path.stem + ".jpg")
            thumb_path = store.thumbnails_root(job["project"], job["cloud"]) / thumb_rel
            thumb_path.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(
                [ffmpeg, "-y", "-ss", "3", "-i", str(video_path), "-vframes", "1",
                 "-vf", "scale=360:-2", str(thumb_path)],
                capture_output=True, timeout=60, check=False,
            )
        except Exception:
            pass

    def _write_download_record(self, job: dict, output_path: Path, page_url: str,
                               info: dict, forced_title, rel_dir: str = ""):
        """下载完成即写入记录（失败不影响下载结果）。

        sub_dir 记录相对目录（sub_dir/group），空串表示文件在同步目录根。
        """
        try:
            record = {
                "file": output_path.name,
                "sub_dir": rel_dir,
                "downloaded_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "size": output_path.stat().st_size,
                "webpage_url": page_url,
                "platform": job.get("platform") or "",
            }
            extractor = str(info.get("extractor_key") or info.get("extractor") or "").strip()
            if extractor:
                record["platform"] = extractor
            for key in _RECORD_META_KEYS + _RECORD_MEDIA_KEYS:
                value = info.get(key)
                if value is None or value == "":
                    continue
                if isinstance(value, (dict, tuple, list)):
                    continue
                record[key] = value
            if isinstance(forced_title, str) and forced_title.strip():
                record["title"] = forced_title.strip()
            thumb_rel = Path(rel_dir) / (output_path.stem + ".jpg")
            if (store.thumbnails_root(job["project"], job["cloud"]) / thumb_rel).is_file():
                record["thumbnail"] = thumb_rel.as_posix()
            if isinstance(info.get("thumbnail"), str) and info["thumbnail"].startswith("http"):
                record["thumbnail_url"] = info["thumbnail"]
            store.save_record(job["project"], job["cloud"], record)
        except Exception:
            pass

    # ---------- TS 分片列表解析合并兜底（generic_web） ----------
    def _try_generic_download(
        self, job: dict, item_id: str, page_url: str, directory: Path,
        rel_dir: str, cancel_event: threading.Event, skip_existing: bool,
        forced_title,
    ) -> bool:
        """yt-dlp 失败后在通用模式下尝试 TS 分片列表解析合并方案。

        先解析页面里的媒体标签与直链；页面不暴露地址时从脚本/接口链发现播放接口，
        提取 m3u8 或 TS 分片列表；支持 AES-128 加密逐片解密，逐分片写入临时 .part，
        下载完整后原子转正，避免留下「看起来完整的坏文件」。

        返回 True 表示已成功下载并回填条目；False 表示此方案不适用（调用方保留
        原异常）。异常在内部吞掉并记录，不覆盖 yt-dlp 的原始错误。
        """
        from . import generic_web

        if job["cancel"] or cancel_event.is_set():
            return False
        try:
            plan = generic_web.resolve(page_url, timeout=30)
            if plan.get("status") != "ok":
                self._log(job, f"TS 分片解析未命中：{str(plan.get('reason') or '')[:120]}")
                return False
            self._log(job, f"TS 分片解析命中（{plan.get('kind')}）：{plan['media_url'][:150]}")

            import hashlib

            short_id = hashlib.md5(page_url.encode("utf-8")).hexdigest()[:10]
            title = (forced_title or plan.get("title") or "").strip()
            base = store.sanitize_name(title, "视频标题") if title else "video"
            ext = str(plan.get("ext") or ".mp4")
            if not ext.startswith("."):
                ext = "." + ext
            output = directory / f"{base} [{short_id}]{ext}"

            def progress(done: int, total: int, seg_index: int, seg_count: int):
                if job["cancel"] or cancel_event.is_set():
                    raise generic_web.GenericWebCancelled()
                pct = round(min(99.9, done * 100 / total), 1) if total else (
                    round(min(99.9, seg_index * 100 / seg_count), 1) if seg_count else 0.0
                )
                self._update_item(
                    job, item_id, status="downloading", progress=pct,
                    downloaded_bytes=done, total_bytes=total or 0,
                    speed=None, eta=None,
                )

            def cancelled() -> bool:
                return bool(job["cancel"] or cancel_event.is_set())

            self._update_item(job, item_id, status="extracting", progress=0.0)
            job["message"] = "TS 分片解析下载中…"
            before = output.stat().st_size if output.is_file() else None
            downloaded = generic_web.download(
                plan, output, progress=progress, cancel=cancelled,
                skip_existing=skip_existing,
            )
            # 合并出的 TS 虽已修复分片填充，但浏览器 <video> 不支持 TS 容器；
            # 有 ffmpeg 时立即无损重封装成 MP4，播放器/网盘都能直接打开。
            if downloaded.suffix.lower() == ".ts":
                ffmpeg = ffmpeg_path()
                if ffmpeg:
                    try:
                        converted = generic_web.remux_ts_to_mp4(downloaded, ffmpeg)
                        if converted != downloaded:
                            self._log(job, "TS 已无损转换为 MP4，可直接播放")
                        downloaded = converted
                        ext = ".mp4"
                    except Exception as conv_exc:  # noqa: BLE001 - 转换失败保留原 TS
                        self._log(job, f"TS 转 MP4 未成功，保留原 TS：{_friendly_error(conv_exc)[:150]}")
            output = downloaded
            final_size = output.stat().st_size if output.is_file() else 0
            if not final_size:
                return False

            info = {
                "title": title or Path(urlsplit(plan["media_url"]).path).name or "未命名视频",
                "extractor_key": "generic_web",
                "ext": ext.lstrip("."),
                "webpage_url": page_url,
            }
            if ffmpeg_path():
                self._generate_thumbnail(output, job, rel_dir)
            self._write_download_record(job, output, page_url, info, forced_title, rel_dir)
            if skip_existing and before is not None and before == final_size:
                self._update_item(
                    job, item_id, status="skipped", progress=100.0,
                    filename=output.name, total_bytes=final_size,
                )
                self._log(job, f"已存在同名文件，跳过：{output.name}")
            else:
                self._update_item(
                    job, item_id, status="completed", progress=100.0,
                    filename=output.name, total_bytes=final_size,
                )
                self._log(job, f"下载完成（TS 分片解析）：{output.name}")
            return True
        except generic_web.GenericWebCancelled:
            raise DownloadCancelled()
        except Exception as exc:  # noqa: BLE001 - 兜底失败不覆盖 yt-dlp 原始错误
            self._log(job, f"TS 分片解析下载失败：{_friendly_error(exc)[:200]}")
            return False

    # ---------- 上传阶段 ----------
    def _ensure_remote_dir(self, provider, target_handle: str, name: str) -> str:
        """目标目录下找/建同名子目录，返回其 handle。"""
        for node in provider.list_dir(target_handle):
            if node.get("name") == name and node.get("is_dir"):
                return node["id"]
        return provider.mkdir(target_handle, name)

    def _ensure_remote_path(self, provider, target_handle: str, rel_dir: str) -> str:
        """按相对目录逐级找/建网盘文件夹；rel_dir 为空时直接返回备份目标目录本身。

        v1.35.0：子目录为空 → 不建任何子目录；多页签分组 → 再建一层同名目录。
        百度 handle 是路径、夸克/迅雷是 fid，逐级调用 _ensure_remote_dir 均适用。
        """
        handle = target_handle
        for part in (p for p in str(rel_dir or "").split("/") if p):
            handle = self._ensure_remote_dir(provider, handle, part)
        return handle

    def _upload_phase(self, job: dict):
        """一次下载可上传到多个网盘；旧任务只有一个目标时行为与改造前一致。"""
        targets = job.get("upload_clouds") or [job["cloud"]]
        data = project_store.load(job["project"])
        sync_root = Path(data["sync_path"])
        base_rel = _rel_dir(job)
        completed = [
            item for item in job["items"]
            if item["status"] == "completed" and item.get("filename")
        ]
        if not completed:
            job["upload_progress"] = 100.0
            self._log(job, "没有需要上传的新文件")
            return
        job["phase"] = "uploading"
        job["message"] = "正在上传到网盘…"
        for target_idx, cloud in enumerate(targets):
            self._upload_phase_to(job, data, sync_root, base_rel, completed, cloud, target_idx, len(targets))
        job["upload_progress"] = 100.0

    def _upload_phase_to(self, job: dict, data: dict, sync_root: Path, base_rel: str,
                         completed: list, cloud: str, target_idx: int, target_count: int):
        cfg = data["clouds"][cloud]
        provider = get_provider(cloud, cfg.get("credential_alias"))
        self._log(job, f"开始上传到{provider.cloud_name}（{target_idx + 1}/{target_count}）：备份目标目录"
                       + (f" / {base_rel}" if base_rel else "（根目录）"))

        remote_cache: dict[str, str] = {}

        def remote_for(rel: str) -> str:
            if rel not in remote_cache:
                try:
                    remote_cache[rel] = self._ensure_remote_path(provider, cfg["target_dir"], rel)
                except ProviderError as e:
                    raise ProviderError(f"创建网盘子目录失败：{e.message}", e.code)
            return remote_cache[rel]

        # 基础目录先解析；下载记录.json 固定放这里，不进各页签子目录
        base_remote = remote_for(base_rel)
        groups = sorted({_safe_group_name(i.get("group")) for i in job["items"] if i.get("group")})
        if groups:
            preview = "、".join(groups[:6]) + ("…" if len(groups) > 6 else "")
            self._log(job, f"按页签归类上传：{len(groups)} 个子文件夹（{preview}）")

        total = len(completed)
        for idx, item in enumerate(completed):
            self._check_cancel(job)
            rel = _rel_dir(job, item.get("group"))
            local_dir = sync_root / rel if rel else sync_root
            local_file = local_dir / item["filename"]
            if not local_file.is_file():
                item["upload_status"] = "failed"
                item["upload_error"] = "本地文件不存在"
                continue
            try:
                remote_dir = remote_for(rel)
            except ProviderError as e:
                item["upload_status"] = "failed"
                item["upload_error"] = e.message
                self._log(job, f"创建网盘目录失败：{item['filename']}（{e.message}）")
                continue
            self._update_item(job, item["id"], status="uploading")
            try:
                provider.upload_file(
                    local_file, remote_dir, item["filename"],
                    progress=lambda done, t, _i=item["id"]: self._upload_progress(
                        job, total, idx, done, t, target_idx, target_count,
                    ),
                )
                # 任一目标失败即整体标记失败，后续成功不得覆盖之前的失败态。
                if item.get("upload_status") != "failed":
                    item["upload_status"] = "completed"
                self._log(job, f"上传完成：{item['filename']}")
            except ProviderError as e:
                item["upload_status"] = "failed"
                item["upload_error"] = e.message
                self._log(job, f"上传失败：{item['filename']}（{e.message}）")
            except DownloadCancelled:
                raise
            except Exception as e:
                item["upload_status"] = "failed"
                item["upload_error"] = str(e)[:300]
                self._log(job, f"上传失败：{item['filename']}（{e}）")
            job["upload_progress"] = round(
                ((target_idx + (idx + 1) / total) / target_count) * 100.0, 1,
            )

        # 每个目标网盘各自记录本项目的下载记录 JSON
        if not job["cancel"]:
            self._upload_records_file(job, provider, base_remote, cloud)

    def _upload_progress(self, job: dict, total: int, idx: int, done: int, total_bytes: int,
                         target_idx: int = 0, target_count: int = 1):
        if total_bytes:
            frac = (idx + done / total_bytes) / total
            job["upload_progress"] = round(min(99.9, ((target_idx + frac) / target_count) * 100), 1)

    def _upload_records_file(self, job: dict, provider, remote_dir: str, cloud: str | None = None):
        try:
            self._check_cancel(job)
            local = store._records_file(job["project"], cloud or job["cloud"])
            if local.is_file():
                provider.upload_file(local, remote_dir, "下载记录.json")
                self._log(job, "下载记录.json 已同步上传到网盘")
        except DownloadCancelled:
            raise
        except Exception as e:
            self._log(job, f"下载记录上传网盘失败（不影响下载结果）：{e}")


downloader = DownloadEngine()
