# -*- coding: utf-8 -*-
"""项目级下载器数据存取：设置 / 平台凭证（加密落盘）/ URL 历史 / 下载记录。

目录布局（随 save_proj/ 整体被 .gitignore 忽略，属用户数据）::

    save_proj/<项目名>/下载器/<cloud>/
        settings.json      # {sub_dir, skip_existing, cloud_upload, last_platform}
        cookies.bin        # Fernet 加密：{<platform>: {current: <id>, cookies: [记录…]}}
        url_history.json   # [{id, url, created_at}]，上限 500
        records.json       # {version, records: [...]}，上限 500
        thumbnails/        # FFmpeg 抽帧封面（可选存在）

三个网盘页签的下载器数据按 <cloud> 分片，相互完全独立。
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


def _cookies_file(project: str, cloud: str) -> Path:
    return root_dir(project, cloud) / "cookies.bin"


def _history_file(project: str, cloud: str) -> Path:
    return root_dir(project, cloud) / "url_history.json"


def _records_file(project: str, cloud: str) -> Path:
    return root_dir(project, cloud) / "records.json"


def thumbnails_root(project: str, cloud: str) -> Path:
    d = root_dir(project, cloud) / "thumbnails"
    d.mkdir(parents=True, exist_ok=True)
    return d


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


def _default_settings() -> dict:
    return {
        "sub_dir": None,          # 下载子目录名（相对同步目录一级；None = 未选择）
        "skip_existing": False,   # 跳过已有同名文件
        "cloud_upload": False,    # 下载到网盘（每文件下载完成后自动上传）
        "last_platform": "auto",  # 上次平台选项（auto = 自动识别）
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
        for k in ("sub_dir", "skip_existing", "cloud_upload", "last_platform"):
            if k not in patch:
                continue
            v = patch[k]
            if k == "sub_dir":
                cur[k] = validate_sub_dir(v) if v else None
            elif k in ("skip_existing", "cloud_upload"):
                cur[k] = bool(v)
            else:
                cur[k] = str(v or "auto")
        _write_json(_settings_file(project, cloud), cur)
        return dict(cur)


# ============ 平台凭证（Fernet 加密落盘） ============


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


def _load_cookie_db(project: str, cloud: str) -> dict:
    data = decrypt_from_file(_cookies_file(project, cloud), default=None)
    if not isinstance(data, dict):
        data = {}
    for p in PLATFORMS:
        item = data.setdefault(p, {"current": None, "cookies": []})
        item.setdefault("current", None)
        item.setdefault("cookies", [])
    return data


def _save_cookie_db(project: str, cloud: str, data: dict) -> None:
    encrypt_to_file(_cookies_file(project, cloud), data)


def list_cookies(project: str, cloud: str) -> dict:
    """全部四平台凭证列表（掩码）+ 各平台选用指针。"""
    with _lock(project, cloud):
        db = _load_cookie_db(project, cloud)
        out = {}
        for p in PLATFORMS:
            item = db[p]
            cookies = []
            for rec in item["cookies"]:
                view = _cookie_view(rec)
                view["is_current"] = rec.get("id") == item.get("current")
                cookies.append(view)
            out[p] = {"current": item.get("current"), "cookies": cookies}
        return out


def get_active_cookie(project: str, cloud: str, platform: str) -> Optional[dict]:
    """某平台选用中的凭证完整记录（含明文字段，仅供下载引擎生成 cookiefile）；无则 None。"""
    if platform not in PLATFORMS:
        return None
    with _lock(project, cloud):
        db = _load_cookie_db(project, cloud)
        item = db[platform]
        for rec in item["cookies"]:
            if rec.get("id") and rec.get("id") == item.get("current"):
                return rec
        return None


def get_cookie_full(project: str, cloud: str, cookie_id: str) -> Optional[dict]:
    """按 id 取凭证完整记录（含明文字段，仅供登录态校验）；无则 None。"""
    with _lock(project, cloud):
        db = _load_cookie_db(project, cloud)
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
    with _lock(project, cloud):
        db = _load_cookie_db(project, cloud)
        item = db[platform]
        if any(c.get("name") == name for c in item["cookies"]):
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
        item["cookies"].append(rec)
        if not item.get("current"):
            item["current"] = rec["id"]  # 首份凭证自动选用
        _save_cookie_db(project, cloud, db)
        return _cookie_view(rec)


def update_cookie(project: str, cloud: str, cookie_id: str, name=None, cookie_text=None) -> dict:
    with _lock(project, cloud):
        db = _load_cookie_db(project, cloud)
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
        _save_cookie_db(project, cloud, db)
        return _cookie_view(rec)


def delete_cookie(project: str, cloud: str, cookie_id: str) -> None:
    with _lock(project, cloud):
        db = _load_cookie_db(project, cloud)
        for p in PLATFORMS:
            before = len(db[p]["cookies"])
            db[p]["cookies"] = [c for c in db[p]["cookies"] if c.get("id") != cookie_id]
            if len(db[p]["cookies"]) != before:
                if db[p].get("current") == cookie_id:
                    db[p]["current"] = None
                _save_cookie_db(project, cloud, db)
                return
        raise DownloaderError("凭证不存在", status=404, code="NOT_FOUND")


def select_cookie(project: str, cloud: str, cookie_id: str) -> str:
    """平台内选用凭证，返回所属平台。"""
    with _lock(project, cloud):
        db = _load_cookie_db(project, cloud)
        for p in PLATFORMS:
            if any(c.get("id") == cookie_id for c in db[p]["cookies"]):
                db[p]["current"] = cookie_id
                _save_cookie_db(project, cloud, db)
                return p
        raise DownloaderError("凭证不存在", status=404, code="NOT_FOUND")


def set_cookie_validate_result(project: str, cloud: str, cookie_id: str, ok: bool, uname: str) -> None:
    """回写登录态检测结果（uname / 检测时间；失败时清空 uname）。"""
    with _lock(project, cloud):
        db = _load_cookie_db(project, cloud)
        for p in PLATFORMS:
            for c in db[p]["cookies"]:
                if c.get("id") == cookie_id:
                    c["uname"] = uname if ok else ""
                    c["last_validate"] = time.strftime("%Y-%m-%d %H:%M:%S") + (
                        "（通过）" if ok else "（未通过）"
                    )
                    _save_cookie_db(project, cloud, db)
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


def export_payload(project: str, cloud: str) -> dict:
    """导出明文载荷（导入导出用）：凭证解密后与 settings/历史/记录一并输出。"""
    with _lock(project, cloud):
        db = _load_cookie_db(project, cloud)
        return {
            "cookies": db,
            "settings": load_settings(project, cloud),
            "history": list_history(project, cloud),
            "records": load_records(project, cloud),
        }


def import_payload(project: str, cloud: str, payload: dict) -> None:
    """导入（合并规则）：凭证同名覆盖 / 异名追加、现有记录与选用指针不动；
    settings 覆盖；URL 历史与下载记录按 URL / 文件名去重合并。"""
    if not isinstance(payload, dict):
        return
    with _lock(project, cloud):
        db = _load_cookie_db(project, cloud)
        incoming = payload.get("cookies")
        if isinstance(incoming, dict):
            for p in PLATFORMS:
                src = incoming.get(p) or {}
                cur = db.setdefault(p, {"current": None, "cookies": []})
                existing_by_name = {c.get("name"): c for c in cur["cookies"] if c.get("name")}
                for rec in src.get("cookies") or []:
                    if not isinstance(rec, dict) or not rec.get("name"):
                        continue
                    rec.setdefault("id", "dc_" + uuid.uuid4().hex[:16])
                    old = existing_by_name.get(rec["name"])
                    if old is not None:
                        rec["id"] = old["id"]  # 同名覆盖：保留现有 id，选用指针不受影响
                        cur["cookies"][cur["cookies"].index(old)] = rec
                    else:
                        cur["cookies"].append(rec)
                        existing_by_name[rec["name"]] = rec
                if src.get("current") and not cur.get("current"):
                    cur["current"] = next(
                        (c["id"] for c in cur["cookies"] if c.get("id") == src.get("current")),
                        None,
                    )
        _save_cookie_db(project, cloud, db)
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
