# -*- coding: utf-8 -*-
"""下载器标签（书签）与已下载记录元数据。

- 标签库全局共享（``save_proj/data/downloader_tags.json``，明文，非敏感信息）；
  标签名称**唯一不可重复**，可为任意名称。
- 标签与视频记录的绑定按「项目 | 网盘 | 子目录/文件名」记录，跨项目 × 页签独立。
- ``decorate_records()`` 为已下载记录动态附加三个字段（不落盘、兼容旧数据）：
    ``exists``   本地文件当前是否仍存在（实时 stat，文件被移走/删除即显示「已丢失」）
    ``tag_id``   绑定的标签 id
    ``tag_name`` 绑定的标签名称
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path

from ... import config
from .. import project_store

_LOCK = threading.RLock()
_TAGS_FILE = config.DATA_DIR / "downloader_tags.json"
_MAX_NAME = 24


class TagError(RuntimeError):
    """标签业务错误（message 面向用户）。"""


def _default_db() -> dict:
    return {"version": 1, "tags": [], "assignments": {}}


def _load() -> dict:
    data = None
    if _TAGS_FILE.is_file():
        try:
            data = json.loads(_TAGS_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
    if not isinstance(data, dict):
        data = _default_db()
    data.setdefault("version", 1)
    if not isinstance(data.get("tags"), list):
        data["tags"] = []
    if not isinstance(data.get("assignments"), dict):
        data["assignments"] = {}
    return data


def _save(db: dict) -> None:
    _TAGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = _TAGS_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(db, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(_TAGS_FILE)


def list_tags() -> list[dict]:
    """标签清单（按创建时间正序）。"""
    with _LOCK:
        return [
            {"id": str(t.get("id") or ""), "name": str(t.get("name") or ""),
             "created_at": str(t.get("created_at") or "")}
            for t in _load()["tags"]
            if isinstance(t, dict) and t.get("id") and t.get("name")
        ]


def add_tag(name: str) -> dict:
    """新增标签；名称去除首尾空白后必须唯一（大小写不敏感）。"""
    clean = str(name or "").strip()
    if not clean:
        raise TagError("请输入标签名称")
    if len(clean) > _MAX_NAME:
        raise TagError(f"标签名称不能超过 {_MAX_NAME} 个字符")
    with _LOCK:
        db = _load()
        folded = clean.casefold()
        for t in db["tags"]:
            if isinstance(t, dict) and str(t.get("name") or "").strip().casefold() == folded:
                raise TagError("标签名称已存在，不可重复添加")
        rec = {
            "id": "tg_" + uuid.uuid4().hex[:12],
            "name": clean,
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        db["tags"].append(rec)
        _save(db)
        return dict(rec)


def delete_tag(tag_id: str) -> dict:
    """删除标签，并级联清理所有引用该标签的视频绑定。

    标签库是全局共享的，删除后所有项目 / 网盘 / 视频上对该标签的引用都会失效，
    因此必须同步清理 ``assignments``，避免残留孤儿绑定在下次装饰记录时变成脏数据。
    返回 ``{id, name, cleared}``，前端据此同步刷新播放列表里的标签展示。
    """
    tid = str(tag_id or "").strip()
    if not tid:
        raise TagError("缺少要删除的标签")
    with _LOCK:
        db = _load()
        tag = next(
            (t for t in db["tags"]
             if isinstance(t, dict) and str(t.get("id") or "") == tid),
            None,
        )
        if not tag:
            raise TagError("标签不存在或已被删除，请刷新后重试")
        name = str(tag.get("name") or "")
        db["tags"] = [
            t for t in db["tags"]
            if not (isinstance(t, dict) and str(t.get("id") or "") == tid)
        ]
        cleared = 0
        for key, val in list(db["assignments"].items()):
            if str(val) == tid:
                db["assignments"].pop(key, None)
                cleared += 1
        _save(db)
        return {"id": tid, "name": name, "cleared": cleared}


def _assignment_key(project: str, cloud: str, sub_dir: str, file: str) -> str:
    return f"{project}|{cloud}|{str(sub_dir or '')}/{str(file or '')}"


def set_assignment(project: str, cloud: str, sub_dir: str, file: str,
                   tag_id: str | None) -> dict:
    """为一条视频记录绑定 / 清除标签；返回该记录当前的标签信息。"""
    with _LOCK:
        db = _load()
        key = _assignment_key(project, cloud, sub_dir, file)
        if not tag_id:
            db["assignments"].pop(key, None)
            _save(db)
            return {"tag_id": "", "tag_name": ""}
        tag = next((t for t in db["tags"]
                    if isinstance(t, dict) and str(t.get("id") or "") == str(tag_id)), None)
        if not tag:
            raise TagError("所选标签不存在，请重新选择")
        db["assignments"][key] = str(tag["id"])
        _save(db)
        return {"tag_id": str(tag["id"]), "tag_name": str(tag.get("name") or "")}


def remove_assignments(project: str, cloud: str, keys: list) -> int:
    """下载记录被删除时同步清理其标签绑定（标签库本身保留）。

    避免记录已清掉、assignments 里仍残留孤儿绑定导致下次导出/装饰出现脏数据。
    """
    with _LOCK:
        db = _load()
        n = 0
        for k in keys or []:
            if not isinstance(k, dict):
                continue
            key = _assignment_key(
                project, cloud,
                str(k.get("sub_dir") or ""), str(k.get("file") or ""),
            )
            if key in db["assignments"]:
                db["assignments"].pop(key, None)
                n += 1
        if n:
            _save(db)
        return n


def _sync_root(project: str) -> Path | None:
    try:
        data = project_store.load(project)
    except Exception:  # noqa: BLE001
        return None
    sync = data.get("sync_path")
    if not sync:
        return None
    return Path(str(sync)).resolve()


def decorate_records(project: str, cloud: str, records: list) -> list[dict]:
    """给已下载记录附加 exists / tag_id / tag_name（不修改原始记录对象）。"""
    with _LOCK:
        db = _load()
        tag_by_id = {
            str(t.get("id") or ""): str(t.get("name") or "")
            for t in db["tags"] if isinstance(t, dict)
        }
        assignments = db["assignments"]
        root = _sync_root(project)
        out = []
        for r in records or []:
            if not isinstance(r, dict):
                continue
            item = dict(r)
            sub_dir = str(r.get("sub_dir") or "")
            file = str(r.get("file") or "")
            exists = False
            if root and file:
                try:
                    target = (root / sub_dir / file).resolve()
                    if str(target).startswith(str(root)) and target.is_file():
                        exists = True
                except (OSError, ValueError):
                    exists = False
            tid = str(assignments.get(_assignment_key(project, cloud, sub_dir, file)) or "")
            item["exists"] = exists
            item["tag_id"] = tid if tid in tag_by_id else ""
            item["tag_name"] = tag_by_id.get(item["tag_id"], "")
            out.append(item)
        return out
