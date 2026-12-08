# -*- coding: utf-8 -*-
"""项目级下载器数据存取：设置 / 平台凭证（全局加密落盘）/ URL 历史 / 下载记录。

目录布局（随 save_proj/ 整体被 .gitignore 忽略，属用户数据）::

    save_proj/data/
        downloader_cookies.bin   # 全局下载器凭证库（Fernet 加密）：{<platform>: {cookies: [记录…]}}
    save_proj/<项目名>/下载器/<cloud>/
        settings.json      # {sub_dir, skip_existing, cloud_upload, last_platform,
                           #  credential_ids: {平台: 选用凭证id}, player: 播放器状态}
        url_history.json   # [{id, url, created_at}]，上限 500
        records.json       # {version, records: [...]}，上限 500
        thumbnails/        # FFmpeg 抽帧封面（可选存在）
        media_cache/       # 播放器音频/视频转码代理缓存（可选存在）

v1.23 起下载器凭证改为**全局通用**：所有项目 × 所有网盘页签共用一份凭证库；
每个「项目 × 页签」通过 settings.credential_ids 记录各平台的选用指针，
未显式选用时默认使用该平台列表中的第一条凭证。
"""
from __future__ import annotations

import json
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Optional

from ... import config
from ...security import decrypt_from_file, encrypt_to_file, mask_value
from .platforms import COOKIE_DOMAINS, PLATFORMS, parse_cookie_text

_LOCK_GUARD = threading.Lock()
_LOCKS: dict[tuple, threading.RLock] = {}

_ILLEGAL = re.compile(r'[\\/:*?"<>|\r\n\t]')
_RESERVED_NAMES = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}
URL_HISTORY_CAP = 500
RECORDS_CAP = 500


class DownloaderError(Exception):
    """下载器业务错误（message 面向用户）。"""

    def __init__(self, message: str, status: int = 400, code: str = "DOWNLOADER_ERROR"):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code


def _lock(project: str, cloud: str) -> threading.RLock:
    key = (project, cloud)
    with _LOCK_GUARD:
        if key not in _LOCKS:
            _LOCKS[key] = threading.RLock()
        return _LOCKS[key]


def root_dir(project: str, cloud: str) -> Path:
    """某项目某页签的下载器数据根目录（不存在则创建）。"""
    d = config.SAVE_PROJ_DIR / project / "下载器" / cloud
    d.mkdir(parents=True, exist_ok=True)
    return d


def _settings_file(project: str, cloud: str) -> Path:
    return root_dir(project, cloud) / "settings.json"


def _history_file(project: str, cloud: str) -> Path:
    return root_dir(project, cloud) / "url_history.json"


def _records_file(project: str, cloud: str) -> Path:
    return root_dir(project, cloud) / "records.json"


def thumbnails_root(project: str, cloud: str) -> Path:
    d = root_dir(project, cloud) / "thumbnails"
    d.mkdir(parents=True, exist_ok=True)
    return d


def media_cache_root(project: str, cloud: str) -> Path:
    """播放器音/视频转码代理缓存目录。"""
    d = root_dir(project, cloud) / "media_cache"
    d.mkdir(parents=True, exist_ok=True)
    return d


# 视频文件扩展名（已下载记录「观看」入口与播放列表过滤用）
VIDEO_EXTS = (
    ".mp4", ".mkv", ".webm", ".flv", ".avi", ".mov", ".m4v",
    ".ts", ".m2ts", ".mts", ".3gp", ".wmv", ".mpg", ".mpeg", ".m2v",
    ".vob", ".f4v", ".asf", ".ogv", ".ogm", ".rmvb", ".rm", ".divx", ".qt",
)


def is_video_file(name: str) -> bool:
    return Path(name or "").suffix.lower() in VIDEO_EXTS


def _write_json(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


# ============ 下载子目录名与文件名安全校验 ============


def sanitize_name(name: str, label: str = "名称") -> str:
    """把名称转成可用于 Windows 文件名的安全片段。"""
    text = (name or "").strip()
    text = _ILLEGAL.sub("_", text)
    text = re.sub(r"\s+", " ", text).strip(" .")
    if not text:
        raise DownloaderError(f"{label}不能为空")
    if text.lower() in _RESERVED_NAMES:
        text = "_" + text
    return text[:80]


def validate_sub_dir(sub_dir: str) -> str:
    """校验下载子目录名：非空、无非法字符、防路径穿越，返回净化后的名称。"""
    text = (sub_dir or "").strip().strip("\\/")
    if not text:
        raise DownloaderError("请先选择下载子目录")
    if "/" in text or "\\" in text or ".." in text:
        raise DownloaderError("下载子目录只能是同步目录下的一级目录名，不能包含路径分隔符")
    if _ILLEGAL.search(text):
        raise DownloaderError('下载子目录名不能包含 \\ / : * ? " < > | 等字符')
    if text in (".", "..") or text.lower() in _RESERVED_NAMES:
        raise DownloaderError("下载子目录名不合法")
    if len(text) > 80:
        raise DownloaderError("下载子目录名长度不能超过 80 个字符")
    return text


# ============ 设置 ============


def _normalize_player_last(raw) -> dict | None:
    """规范化「上次播放记录」；非法或不完整输入返回 None（不落盘脏数据）。

    记录随 ``settings`` 按「项目 × 网盘」独立存储，天然实现不同项目互不影响。
    """
    if not isinstance(raw, dict):
        return None
    key = str(raw.get("key") or "").strip()
    if not key:
        return None
    source = str(raw.get("source") or "local").strip()
    if source not in ("local", "baidu", "quark", "xunlei"):
        source = "local"

    def _num(value, cap):
        try:
            v = float(value or 0)
        except (TypeError, ValueError):
            return 0.0
        if v < 0 or v != v:  # 负数 / NaN
            return 0.0
        return min(v, float(cap))

    return {
        "source": source,
        "dir": str(raw.get("dir") or "")[:500],
        "key": key[:500],
        "file": str(raw.get("file") or "")[:300],
        "title": str(raw.get("title") or "")[:300],
        "cur_time": _num(raw.get("cur_time"), 86400 * 30),
        "duration": _num(raw.get("duration"), 86400 * 30),
        "updated_at": str(raw.get("updated_at") or "")[:40],
    }


def _default_settings() -> dict:
    return {
        "sub_dir": None,          # 下载子目录名（相对同步目录一级；None = 未选择）
        "skip_existing": False,   # 跳过已有同名文件
        "cloud_upload": False,    # 下载到网盘（每文件下载完成后自动上传）
        "last_platform": "auto",  # 上次平台选项（auto = 自动识别）
        "credential_ids": {},     # {平台: 选用凭证id}；缺失/失效 = 默认用该平台第一条
        "player": None,           # 播放器状态 {sort, order, play_mode, last}；None = 未自定义
    }


def load_settings(project: str, cloud: str) -> dict:
    with _lock(project, cloud):
        data = _read_json(_settings_file(project, cloud), None)
        if not isinstance(data, dict):
            data = {}
        out = _default_settings()
        out.update({k: v for k, v in data.items() if k in out})
        return out


def save_settings(project: str, cloud: str, patch: dict) -> dict:
    """合并保存设置；sub_dir 传 None 表示清空，传字符串则校验合法性。"""
    with _lock(project, cloud):
        cur = load_settings(project, cloud)
        for k in ("sub_dir", "skip_existing", "cloud_upload", "last_platform",
                  "credential_ids", "player"):
            if k not in patch:
                continue
            v = patch[k]
            if k == "sub_dir":
                cur[k] = validate_sub_dir(v) if v else None
            elif k in ("skip_existing", "cloud_upload"):
                cur[k] = bool(v)
            elif k == "credential_ids":
                cur[k] = {
                    str(p): str(cid) for p, cid in (v or {}).items()
                    if p in PLATFORMS and cid
                }
            elif k == "player":
                if isinstance(v, dict):
                    sort = str(v.get("sort") or "name")
                    if sort not in ("name", "time", "custom"):
                        sort = "name"
                    play_mode = str(v.get("play_mode") or "list")
                    if play_mode not in ("list", "loop_list", "loop_one"):
                        play_mode = "list"
                    # v1.54.0：时间排序方向 asc=最早在前 / desc=最晚在前（默认 desc 兼容旧数据）
                    time_dir = str(v.get("time_dir") or "desc").lower()
                    if time_dir not in ("asc", "desc"):
                        time_dir = "desc"
                    order = [str(x) for x in (v.get("order") or []) if x][:500]
                    # 排序/播放模式的保存不带上 last 时，必须沿用已有记录，
                    # 否则 playerPersist() 会把「上次播放记录」抹掉。
                    prev = cur.get(k) if isinstance(cur.get(k), dict) else {}
                    last_raw = v.get("last", prev.get("last"))
                    cur[k] = {
                        "sort": sort, "order": order, "play_mode": play_mode,
                        "time_dir": time_dir,
                        "last": _normalize_player_last(last_raw),
                    }
                else:
                    cur[k] = None
            else:
                cur[k] = str(v or "auto")
        _write_json(_settings_file(project, cloud), cur)
        return dict(cur)


# ============ 平台凭证（全局共享库，Fernet 加密落盘） ============

_GLOCK = threading.RLock()          # 全局凭证库锁（跨项目/页签共用）
_GLOBAL_MIGRATED = False            # 旧分片合并只执行一次


def global_cookies_file() -> Path:
    return config.DATA_DIR / "downloader_cookies.bin"


def _load_global_db_raw() -> dict:
    data = decrypt_from_file(global_cookies_file(), default=None)
    if not isinstance(data, dict):
        data = {}
    for p in PLATFORMS:
        item = data.setdefault(p, {"cookies": []})
        if not isinstance(item.get("cookies"), list):
            item["cookies"] = []
    return data


def _save_global_db(db: dict) -> None:
    encrypt_to_file(global_cookies_file(), db)


def _ensure_global_migrated() -> None:
    """首次访问全局库时，把旧的「项目 × 页签」分片凭证合并进来。

    按 id 去重（同 id 保留 updated_at 较新的一条）；旧分片文件保留不删，便于回退。
    """
    global _GLOBAL_MIGRATED
    if _GLOBAL_MIGRATED or global_cookies_file().is_file():
        _GLOBAL_MIGRATED = True
        return
    _GLOBAL_MIGRATED = True
    db = _load_global_db_raw()
    merged = False
    # 旧分片位置：save_proj/<项目>/下载器/<cloud>/cookies.bin（三层通配）
    for shard in sorted(config.SAVE_PROJ_DIR.glob(f"*/*/*/cookies.bin")):
        if shard.parent.name not in ("baidu", "quark", "xunlei"):
            continue
        old = decrypt_from_file(shard, default=None)
        if not isinstance(old, dict):
            continue
        for p in PLATFORMS:
            item = old.get(p)
            if not isinstance(item, dict):
                continue
            existing = {c.get("id"): i for i, c in enumerate(db[p]["cookies"]) if c.get("id")}
            for rec in item.get("cookies") or []:
                if not isinstance(rec, dict) or not rec.get("id"):
                    continue
                idx = existing.get(rec["id"])
                if idx is None:
                    db[p]["cookies"].append(rec)
                    existing[rec["id"]] = len(db[p]["cookies"]) - 1
                    merged = True
                else:
                    cur = db[p]["cookies"][idx]
                    if str(rec.get("updated_at", "")) > str(cur.get("updated_at", "")):
                        db[p]["cookies"][idx] = rec
                        merged = True
    if merged:
        _save_global_db(db)


def _load_cookie_db() -> dict:
    _ensure_global_migrated()
    return _load_global_db_raw()


def _cookie_view(rec: dict, mask: bool = True) -> dict:
    out = {
        "id": rec.get("id", ""),
        "platform": rec.get("platform", ""),
        "name": rec.get("name", ""),
        "cookie_text": rec.get("cookie_text", "") or "",
        "uname": rec.get("uname", ""),
        "last_validate": rec.get("last_validate", ""),
        "created_at": rec.get("created_at", ""),
        "updated_at": rec.get("updated_at", ""),
        "missing_required": rec.get("missing_required", []),
    }
    fields = rec.get("fields", {}) or {}
    out["fields_masked"] = {k: mask_value(v) for k, v in fields.items()} if mask else dict(fields)
    return out


def _effective_selection(db: dict, platform: str, selected: dict) -> Optional[str]:
    """当前上下文实际生效的凭证 id：显式选用优先，否则默认第一条。"""
    cid = str(selected.get(platform) or "")
    cookies = db.get(platform, {}).get("cookies") or []
    if cid and any(c.get("id") == cid for c in cookies):
        return cid
    return cookies[0].get("id") if cookies else None


def list_cookies(project: str, cloud: str) -> dict:
    """全部四平台凭证（全局列表，掩码）+ 当前项目页签各平台的选用指针。

    返回 {"cookies": {平台: {"cookies": [视图…]}}, "selected": {平台: 生效id}}。
    """
    selected = (load_settings(project, cloud).get("credential_ids") or {})
    with _GLOCK:
        db = _load_cookie_db()
        out, sel_out = {}, {}
        for p in PLATFORMS:
            eff = _effective_selection(db, p, selected)
            cookies = []
            for rec in db[p]["cookies"]:
                view = _cookie_view(rec)
                view["is_current"] = rec.get("id") == eff
                cookies.append(view)
            out[p] = {"cookies": cookies}
            sel_out[p] = eff
        return {"cookies": out, "selected": sel_out}


def get_active_cookie(project: str, cloud: str, platform: str) -> Optional[dict]:
    """当前上下文实际生效的凭证完整记录（含明文字段，仅供下载引擎生成 cookiefile）；无则 None。"""
    if platform not in PLATFORMS:
        return None
    selected = (load_settings(project, cloud).get("credential_ids") or {})
    with _GLOCK:
        db = _load_cookie_db()
        eff = _effective_selection(db, platform, selected)
        if eff:
            for rec in db[platform]["cookies"]:
                if rec.get("id") == eff:
                    return rec
    return None


def get_cookie_full(cookie_id: str) -> Optional[dict]:
    """按 id 取全局凭证完整记录（含明文原文与解析字段，编辑回填/登录态校验用）；无则 None。"""
    with _GLOCK:
        db = _load_cookie_db()
        for p in PLATFORMS:
            for rec in db[p]["cookies"]:
                if rec.get("id") == cookie_id:
                    return rec
    return None


def add_cookie(project: str, cloud: str, platform: str, name: str, cookie_text: str) -> dict:
    if platform not in PLATFORMS:
        raise DownloaderError(f"不支持的平台：{platform}")
    name = sanitize_name(name, "凭证名称")
    text = (cookie_text or "").strip()
    if not text:
        raise DownloaderError("请粘贴完整的 Cookie 字符串")
    with _GLOCK:
        db = _load_cookie_db()
        if any(c.get("name") == name for c in db[platform]["cookies"]):
            raise DownloaderError(f"已存在同名凭证：{name}")
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        rec = {
            "id": "dc_" + uuid.uuid4().hex[:16],
            "platform": platform,
            "name": name,
            "cookie_text": text,
            "fields": parse_cookie_text(text),
            "uname": "",
            "last_validate": "",
            "created_at": now,
            "updated_at": now,
        }
        from .platforms import missing_required

        rec["missing_required"] = missing_required(platform, rec["fields"])
        db[platform]["cookies"].append(rec)
        _save_global_db(db)
        return _cookie_view(rec)


def update_cookie(cookie_id: str, name=None, cookie_text=None) -> dict:
    with _GLOCK:
        db = _load_cookie_db()
        rec = next((c for p in PLATFORMS for c in db[p]["cookies"] if c.get("id") == cookie_id), None)
        if rec is None:
            raise DownloaderError("凭证不存在", status=404, code="NOT_FOUND")
        platform = rec["platform"]
        if isinstance(name, str) and name.strip() and name.strip() != rec.get("name"):
            new_name = sanitize_name(name, "凭证名称")
            if any(c.get("name") == new_name and c.get("id") != cookie_id for c in db[platform]["cookies"]):
                raise DownloaderError(f"已存在同名凭证：{new_name}")
            rec["name"] = new_name
        if isinstance(cookie_text, str) and cookie_text.strip():
            rec["cookie_text"] = cookie_text.strip()
            rec["fields"] = parse_cookie_text(rec["cookie_text"])
            from .platforms import missing_required

            rec["missing_required"] = missing_required(platform, rec["fields"])
            rec["uname"] = ""
            rec["last_validate"] = ""
        rec["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _save_global_db(db)
        return _cookie_view(rec)


def delete_cookie(cookie_id: str) -> None:
    with _GLOCK:
        db = _load_cookie_db()
        for p in PLATFORMS:
            before = len(db[p]["cookies"])
            db[p]["cookies"] = [c for c in db[p]["cookies"] if c.get("id") != cookie_id]
            if len(db[p]["cookies"]) != before:
                _save_global_db(db)
                return
        raise DownloaderError("凭证不存在", status=404, code="NOT_FOUND")


def select_cookie(project: str, cloud: str, cookie_id: str) -> str:
    """为当前「项目 × 页签」选用某平台凭证，返回所属平台。"""
    with _GLOCK:
        db = _load_cookie_db()
        for p in PLATFORMS:
            if any(c.get("id") == cookie_id for c in db[p]["cookies"]):
                save_settings(project, cloud, {"credential_ids": {
                    **(load_settings(project, cloud).get("credential_ids") or {}),
                    p: cookie_id,
                }})
                return p
        raise DownloaderError("凭证不存在", status=404, code="NOT_FOUND")


def set_cookie_validate_result(cookie_id: str, ok: bool, uname: str) -> None:
    """回写登录态检测结果（uname / 检测时间；失败时清空 uname）。"""
    with _GLOCK:
        db = _load_cookie_db()
        for p in PLATFORMS:
            for c in db[p]["cookies"]:
                if c.get("id") == cookie_id:
                    c["uname"] = uname if ok else ""
                    c["last_validate"] = time.strftime("%Y-%m-%d %H:%M:%S") + (
                        "（通过）" if ok else "（未通过）"
                    )
                    _save_global_db(db)
                    return


def cookie_domains() -> dict:
    return dict(COOKIE_DOMAINS)


# ============ URL 历史（仅记录 URL 与时间） ============


def list_history(project: str, cloud: str) -> list:
    with _lock(project, cloud):
        data = _read_json(_history_file(project, cloud), [])
        return data if isinstance(data, list) else []


def append_history(project: str, cloud: str, url: str) -> dict:
    with _lock(project, cloud):
        records = list_history(project, cloud)
        rec = {
            "id": "uh_" + uuid.uuid4().hex[:12],
            "url": url,
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        records.insert(0, rec)
        _write_json(_history_file(project, cloud), records[:URL_HISTORY_CAP])
        return rec


def delete_history(project: str, cloud: str, ids: list) -> int:
    idset = {str(i) for i in (ids or [])}
    with _lock(project, cloud):
        records = list_history(project, cloud)
        kept = [r for r in records if r.get("id") not in idset]
        removed = len(records) - len(kept)
        if removed:
            _write_json(_history_file(project, cloud), kept)
        return removed


def restore_history(project: str, cloud: str, rec: dict) -> bool:
    """收藏夹「移除」时把记录还原到原项目 / 原网盘的下载历史（v1.34.0）。

    按原记录 id 去重，避免重复还原同一条；返回是否真的插入了新记录。
    """
    if not isinstance(rec, dict) or not rec.get("url"):
        return False
    with _lock(project, cloud):
        records = list_history(project, cloud)
        rid = str(rec.get("id") or "")
        if rid and any(str(r.get("id") or "") == rid for r in records):
            return False
        item = {
            "id": rid or ("uh_" + uuid.uuid4().hex[:12]),
            "url": str(rec["url"]),
            "created_at": str(rec.get("created_at") or time.strftime("%Y-%m-%d %H:%M:%S")),
        }
        records.insert(0, item)
        _write_json(_history_file(project, cloud), records[:URL_HISTORY_CAP])
        return True


# ============ 下载记录（文件元数据 + 封面） ============


def load_records(project: str, cloud: str) -> dict:
    with _lock(project, cloud):
        data = _read_json(_records_file(project, cloud), None)
        if not isinstance(data, dict):
            data = {"version": 1, "records": []}
        data.setdefault("version", 1)
        data.setdefault("records", [])
        return data


def save_record(project: str, cloud: str, record: dict) -> None:
    """增量插入/更新一条下载记录（按 file+sub_dir 去重），并截断上限。"""
    with _lock(project, cloud):
        data = load_records(project, cloud)
        records = data["records"]
        key = (record.get("sub_dir", ""), record.get("file", ""))
        records = [r for r in records if (r.get("sub_dir", ""), r.get("file", "")) != key]
        records.insert(0, record)
        data["records"] = records[:RECORDS_CAP]
        _write_json(_records_file(project, cloud), data)


def delete_records(project: str, cloud: str, keys: list) -> list[dict]:
    """按 (sub_dir, file) 批量删除下载记录，返回实际命中的记录键。

    只修改 records.json 元数据，**绝不删除本地视频文件 / 封面文件**；
    加锁 + 临时文件原子替换，保留 version 等其它字段以兼容旧数据。
    """
    wanted = set()
    for k in keys or []:
        if not isinstance(k, dict):
            continue
        f = str(k.get("file") or "").strip()
        if not f:
            continue
        wanted.add((str(k.get("sub_dir") or ""), f))
    if not wanted:
        return []
    with _lock(project, cloud):
        data = load_records(project, cloud)
        records = data.get("records") or []
        kept, removed = [], []
        for r in records:
            if not isinstance(r, dict):
                kept.append(r)
                continue
            key = (str(r.get("sub_dir") or ""), str(r.get("file") or ""))
            if key in wanted:
                removed.append({"sub_dir": key[0], "file": key[1]})
            else:
                kept.append(r)
        if removed:
            data["records"] = kept
            _write_json(_records_file(project, cloud), data)
        return removed


def export_payload(project: str, cloud: str) -> dict:
    """导出明文载荷（导入导出用）：全局凭证解密后与 settings/历史/记录一并输出。"""
    with _lock(project, cloud):
        db = _load_cookie_db()
        return {
            "cookies": db,
            "settings": load_settings(project, cloud),
            "history": list_history(project, cloud),
            "records": load_records(project, cloud),
        }


def import_payload(project: str, cloud: str, payload: dict) -> None:
    """导入（合并规则）：凭证按 id 去重 / 同名覆盖合并进全局库、现有选用指针不动；
    settings 覆盖；URL 历史与下载记录按 URL / 文件名去重合并。"""
    if not isinstance(payload, dict):
        return
    with _lock(project, cloud):
        incoming = payload.get("cookies")
        if isinstance(incoming, dict):
            with _GLOCK:
                db = _load_cookie_db()
                for p in PLATFORMS:
                    src = incoming.get(p) or {}
                    existing_by_name = {
                        c.get("name"): i for i, c in enumerate(db[p]["cookies"]) if c.get("name")
                    }
                    existing_by_id = {c.get("id"): i for i, c in enumerate(db[p]["cookies"]) if c.get("id")}
                    for rec in src.get("cookies") or []:
                        if not isinstance(rec, dict) or not rec.get("name"):
                            continue
                        idx = existing_by_id.get(rec.get("id"))
                        if idx is not None:
                            rec["id"] = db[p]["cookies"][idx]["id"]  # 同 id 覆盖
                            db[p]["cookies"][idx] = rec
                            continue
                        old = existing_by_name.get(rec["name"])
                        if old is not None:
                            rec["id"] = db[p]["cookies"][old]["id"]  # 同名覆盖：保留现有 id，选用指针不受影响
                            db[p]["cookies"][old] = rec
                        else:
                            rec.setdefault("id", "dc_" + uuid.uuid4().hex[:16])
                            db[p]["cookies"].append(rec)
                            existing_by_name[rec["name"]] = len(db[p]["cookies"]) - 1
                _save_global_db(db)
        if isinstance(payload.get("settings"), dict):
            save_settings(project, cloud, payload["settings"])
        hist = payload.get("history")
        if isinstance(hist, list):
            merged = list_history(project, cloud)
            seen = {r.get("url") for r in merged}
            for r in hist:
                if isinstance(r, dict) and r.get("url") and r.get("url") not in seen:
                    r.setdefault("id", "uh_" + uuid.uuid4().hex[:12])
                    merged.append(r)
            _write_json(_history_file(project, cloud), merged[:URL_HISTORY_CAP])
        recs = payload.get("records")
        if isinstance(recs, dict) and isinstance(recs.get("records"), list):
            cur = load_records(project, cloud)
            seen = {(r.get("sub_dir", ""), r.get("file", "")) for r in cur["records"]}
            for r in recs["records"]:
                if isinstance(r, dict) and (r.get("sub_dir", ""), r.get("file", "")) not in seen:
                    cur["records"].append(r)
            cur["records"] = cur["records"][:RECORDS_CAP]
            _write_json(_records_file(project, cloud), cur)
