# -*- coding: utf-8 -*-
"""播放器「跳过区域」全局配置库（v1.38.0）。

- 配置全局共享：``save_proj/data/player_skip_configs.json``，明文、非敏感信息，
  与项目 × 网盘无关，所有项目 / 三家网盘 / 本地播放器对话框共用同一份数据。
- 配置名称**唯一不可重复**（去首尾空白、大小写不敏感），与标签库保持同一约定。
- 每条配置含若干跳过区域 ``{id, start, end, to_end, tail_offset}``：
    ``start`` / ``end``  绝对秒数（浮点，允许 2 位小数）；
    ``to_end``          末点是否「锚定视频末尾」，换片长不同的视频时自动贴到新视频末尾；
    ``tail_offset``     to_end 区域「距视频末尾多少秒开始」，保证片尾跳过区
                        在不同片长的视频上保持相同的尾部跨度（否则换片就失效）。
- ``active_id`` 为当前「使用中」配置 id（可为空）：打开任意视频时自动套用。

数据落在 save_proj/data，随 save_proj 被 .gitignore 忽略；写入用临时文件原子替换，
全程线程锁保护，避免播放器多标签并发读写导致配置丢失。
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path

from .. import config

_LOCK = threading.RLock()
_FILE = config.DATA_DIR / "player_skip_configs.json"

MAX_CONFIGS = 60          # 配置条数上限（防止无限增长）
MAX_REGIONS = 10          # 单条配置的跳过区域上限（与前端一致）
MAX_NAME = 24             # 配置名称长度上限
MAX_DURATION = 86400.0    # 单个时间点上限（24 小时，防御脏数据）


class SkipConfigError(RuntimeError):
    """跳过区域配置业务错误（message 面向用户）。"""


def _default_db() -> dict:
    return {"version": 1, "active_id": "", "configs": []}


def _load() -> dict:
    data = None
    if _FILE.is_file():
        try:
            data = json.loads(_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
    if not isinstance(data, dict):
        data = _default_db()
    data.setdefault("version", 1)
    if not isinstance(data.get("configs"), list):
        data["configs"] = []
    active = str(data.get("active_id") or "")
    # active_id 必须指向仍存在的配置，否则视为未选用（兼容手动改坏的数据）
    ids = {str(c.get("id") or "") for c in data["configs"] if isinstance(c, dict)}
    data["active_id"] = active if active in ids else ""
    return data


def _save(db: dict) -> None:
    _FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = _FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(db, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(_FILE)


def _clean_time(v, field: str) -> float:
    """把前端传来的时间点规范为 [0, MAX_DURATION] 内的两位小数浮点。"""
    try:
        n = float(v)
    except (TypeError, ValueError):
        raise SkipConfigError(f"跳过区域{field}不是有效时间")
    if n < 0 or n > MAX_DURATION or n != n or n in (float("inf"), float("-inf")):
        raise SkipConfigError(f"跳过区域{field}超出允许范围（0 ~ 24 小时）")
    return round(n, 2)


def _clean_regions(raw) -> list[dict]:
    """校验并规范化区域列表：数量上限、起止顺序、末点锚定标记。"""
    if not isinstance(raw, list):
        raise SkipConfigError("跳过区域列表格式不正确")
    if len(raw) > MAX_REGIONS:
        raise SkipConfigError(f"单条配置最多只能保存 {MAX_REGIONS} 个跳过区域")
    out = []
    for i, r in enumerate(raw):
        if not isinstance(r, dict):
            raise SkipConfigError(f"第 {i + 1} 个跳过区域格式不正确")
        start = _clean_time(r.get("start", 0), "起点")
        end = _clean_time(r.get("end", 0), "末点")
        if end <= start:
            raise SkipConfigError(f"第 {i + 1} 个跳过区域的末点必须大于起点")
        rid = str(r.get("id") or "").strip() or ("sk_" + uuid.uuid4().hex[:10])
        to_end = bool(r.get("to_end"))
        try:
            tail = round(float(r.get("tail_offset") or 0), 2)
        except (TypeError, ValueError):
            tail = 0.0
        if tail < 0 or tail > MAX_DURATION:
            tail = 0.0
        out.append({
            "id": rid,
            "start": start,
            "end": end,
            "to_end": to_end,
            "tail_offset": tail if to_end else 0.0,
        })
    # 按起点排序，便于前端展示与自动跳过判定（重叠区间由前端运行时合并）
    out.sort(key=lambda x: (x["start"], x["end"]))
    return out


def list_state() -> dict:
    """全量状态：配置清单 + 使用中 id（供前端初始化与刷新）。"""
    with _LOCK:
        db = _load()
        return {
            "active_id": db["active_id"],
            "configs": [
                {
                    "id": str(c.get("id") or ""),
                    "name": str(c.get("name") or ""),
                    "regions": c.get("regions") or [],
                    "created_at": str(c.get("created_at") or ""),
                    "updated_at": str(c.get("updated_at") or ""),
                }
                for c in db["configs"]
                if isinstance(c, dict) and c.get("id") and c.get("name")
            ],
        }


def _check_name(db: dict, name: str, exclude_id: str = "") -> str:
    clean = str(name or "").strip()
    if not clean:
        raise SkipConfigError("请输入配置名称")
    if len(clean) > MAX_NAME:
        raise SkipConfigError(f"配置名称不能超过 {MAX_NAME} 个字符")
    folded = clean.casefold()
    for c in db["configs"]:
        if not isinstance(c, dict):
            continue
        if exclude_id and str(c.get("id") or "") == exclude_id:
            continue
        if str(c.get("name") or "").strip().casefold() == folded:
            raise SkipConfigError("配置名称已存在，请换一个不重复的名称")
    return clean


def create_config(name: str, regions, activate: bool = True) -> dict:
    """新建配置；名称唯一。默认同时设为「使用中」（用户保存即期望生效）。"""
    with _LOCK:
        db = _load()
        if len(db["configs"]) >= MAX_CONFIGS:
            raise SkipConfigError(f"最多只能保存 {MAX_CONFIGS} 条配置，请先删除不用的配置")
        clean = _check_name(db, name)
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        rec = {
            "id": "skc_" + uuid.uuid4().hex[:12],
            "name": clean,
            "regions": _clean_regions(regions),
            "created_at": now,
            "updated_at": now,
        }
        db["configs"].append(rec)
        if activate:
            db["active_id"] = rec["id"]
        _save(db)
        return {"config": dict(rec), "active_id": db["active_id"]}


def update_config(config_id: str, regions, name: str | None = None) -> dict:
    """更新既有配置的区域（可选同时改名，改名同样做唯一校验）。"""
    cid = str(config_id or "").strip()
    if not cid:
        raise SkipConfigError("缺少要更新的配置")
    with _LOCK:
        db = _load()
        rec = next((c for c in db["configs"]
                    if isinstance(c, dict) and str(c.get("id") or "") == cid), None)
        if not rec:
            raise SkipConfigError("该配置不存在或已被删除，请重新选择")
        clean = _check_name(db, name, exclude_id=cid) if name is not None else str(rec["name"])
        rec["name"] = clean
        rec["regions"] = _clean_regions(regions)
        rec["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        _save(db)
        return {"config": dict(rec), "active_id": db["active_id"]}


def delete_config(config_id: str) -> dict:
    """删除配置；若删除的是「使用中」配置，同步清空使用中状态。"""
    cid = str(config_id or "").strip()
    if not cid:
        raise SkipConfigError("缺少要删除的配置")
    with _LOCK:
        db = _load()
        before = len(db["configs"])
        db["configs"] = [c for c in db["configs"]
                         if not (isinstance(c, dict) and str(c.get("id") or "") == cid)]
        if len(db["configs"]) == before:
            raise SkipConfigError("该配置不存在或已被删除")
        if db["active_id"] == cid:
            db["active_id"] = ""
        _save(db)
        return {"deleted": cid, "active_id": db["active_id"]}


def set_active(config_id: str) -> dict:
    """设置「使用中」配置；传空 id 表示取消使用（不自动跳过任何区域）。"""
    cid = str(config_id or "").strip()
    with _LOCK:
        db = _load()
        if cid:
            exists = any(isinstance(c, dict) and str(c.get("id") or "") == cid
                         for c in db["configs"])
            if not exists:
                raise SkipConfigError("所选配置不存在，请刷新后重试")
        db["active_id"] = cid
        _save(db)
        return {"active_id": db["active_id"]}
