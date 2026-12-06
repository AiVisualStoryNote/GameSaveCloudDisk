# -*- coding: utf-8 -*-
"""下载器「收藏夹」（全局）：把下载历史里的 URL 收藏起来集中管理。

设计要点
--------
- 数据文件 ``save_proj/data/downloader_favorites.json`` **全局唯一**，
  所有项目 × 所有网盘页签共用一份，与项目级的 ``url_history.json`` 完全解耦。
- 收藏时该条下载历史会从原项目 / 原网盘的下载历史里**删除**，记录整体搬进收藏夹；
  因此每条收藏必须携带 ``project`` / ``cloud`` / ``source_id`` / ``created_at``，
  移除（取消收藏）时才能精确还原到「原来的那一个下载历史列表」。
- ``alias``（别名）全局唯一（大小写不敏感）、非空、最长 40 字；
  修改别名时同样做唯一性校验并排除自身。
- 纯标准库 + ``_LOCK`` 可重入锁；写入走 tmp + replace，避免半截文件。
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path

from ... import config

_LOCK = threading.RLock()
_FAV_FILE: Path = config.DATA_DIR / "downloader_favorites.json"
_MAX_ALIAS = 40
_CLOUDS = ("baidu", "quark", "xunlei")


class FavoriteError(RuntimeError):
    """收藏夹业务错误（message 面向用户）。"""


def _default_db() -> dict:
    return {"version": 1, "favorites": []}


def favorite_file() -> Path:
    """收藏夹数据文件（供导入导出复用）。"""
    return _FAV_FILE


def _load() -> dict:
    data = None
    if _FAV_FILE.is_file():
        try:
            data = json.loads(_FAV_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
    if not isinstance(data, dict):
        data = _default_db()
    data.setdefault("version", 1)
    if not isinstance(data.get("favorites"), list):
        data["favorites"] = []
    return data


def _save(db: dict) -> None:
    _FAV_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = _FAV_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(db, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(_FAV_FILE)


def _check_alias(db: dict, alias, exclude_id: str = "") -> str:
    clean = str(alias or "").strip()
    if not clean:
        raise FavoriteError("别名不能为空")
    if len(clean) > _MAX_ALIAS:
        raise FavoriteError(f"别名不能超过 {_MAX_ALIAS} 个字符")
    folded = clean.casefold()
    for f in db["favorites"]:
        if not isinstance(f, dict):
            continue
        if exclude_id and str(f.get("id") or "") == str(exclude_id):
            continue
        if str(f.get("alias") or "").strip().casefold() == folded:
            raise FavoriteError("别名已存在，不可重复")
    return clean


def _find(db: dict, fav_id) -> dict | None:
    return next(
        (f for f in db["favorites"]
         if isinstance(f, dict) and str(f.get("id") or "") == str(fav_id)),
        None,
    )


def list_favorites() -> list[dict]:
    """收藏夹全量列表（按加入时间正序，前端负责搜索 / 排序 / 分页）。"""
    with _LOCK:
        out = [
            dict(f) for f in _load()["favorites"]
            if isinstance(f, dict) and f.get("id") and f.get("url")
        ]
        out.sort(key=lambda f: str(f.get("favorited_at") or ""))
        return out


def add_favorite(alias, url, created_at, project, cloud, source_id="") -> dict:
    """新增一条收藏；返回收藏记录。"""
    with _LOCK:
        db = _load()
        clean = _check_alias(db, alias)
        u = str(url or "").strip()
        if not u:
            raise FavoriteError("下载地址为空，无法加入收藏夹")
        if str(cloud) not in _CLOUDS:
            raise FavoriteError("网盘来源不合法，无法加入收藏夹")
        rec = {
            "id": "fv_" + uuid.uuid4().hex[:12],
            "alias": clean,
            "url": u,
            "created_at": str(created_at or "").strip()[:40]
            or time.strftime("%Y-%m-%d %H:%M:%S"),
            "favorited_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "project": str(project or ""),
            "cloud": str(cloud),
            "source_id": str(source_id or ""),
        }
        db["favorites"].append(rec)
        _save(db)
        return dict(rec)


def remove_favorite(fav_id) -> dict:
    """删除一条收藏并返回它（含来源 project / cloud，供调用方还原下载历史）。"""
    with _LOCK:
        db = _load()
        hit = _find(db, fav_id)
        if not hit:
            raise FavoriteError("该收藏不存在或已被移除，请刷新后重试")
        db["favorites"] = [
            f for f in db["favorites"]
            if not (isinstance(f, dict) and str(f.get("id") or "") == str(fav_id))
        ]
        _save(db)
        return dict(hit)


def rename_favorite(fav_id, alias) -> dict:
    """修改别名（非空、全局唯一、排除自身）。"""
    with _LOCK:
        db = _load()
        hit = _find(db, fav_id)
        if not hit:
            raise FavoriteError("该收藏不存在或已被移除，请刷新后重试")
        clean = _check_alias(db, alias, exclude_id=str(fav_id))
        hit["alias"] = clean
        _save(db)
        return dict(hit)


def import_merge(payload: dict) -> dict:
    """导入导出用：按 id 覆盖合并，别名冲突的跳过；返回新增 / 覆盖数量。"""
    if not isinstance(payload, dict) or not payload:
        return {"added": 0, "overwritten": 0}
    added = overwritten = 0
    with _LOCK:
        db = _load()
        by_id = {
            str(f.get("id") or ""): f for f in db["favorites"]
            if isinstance(f, dict) and f.get("id")
        }
        aliases = {
            str(f.get("alias") or "").strip().casefold() for f in db["favorites"]
            if isinstance(f, dict)
        }
        for f in payload.get("favorites") or []:
            if not isinstance(f, dict) or not f.get("id") or not f.get("url"):
                continue
            fid = str(f["id"])
            if fid in by_id:
                by_id[fid].update(f)
                overwritten += 1
                continue
            folded = str(f.get("alias") or "").strip().casefold()
            if not folded or folded in aliases:
                continue
            db["favorites"].append(dict(f))
            aliases.add(folded)
            added += 1
        _save(db)
    return {"added": added, "overwritten": overwritten}
