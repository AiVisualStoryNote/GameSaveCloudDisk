"""工程版本管理：.versions 隐藏目录下每个版本一个 JSON（文件名=版本号）。

版本文件结构 {version, date, title, summary, changes[], files[]}，
随 Git 提交保留完整更新历史；页面顶部与项目栏底部显示最新版本号。
"""
import json

from .. import config


def _semver_key(v: str) -> tuple:
    """'v1.2.10' -> (1, 2, 10)，用于比较版本大小。"""
    parts = []
    for p in str(v).strip().lstrip("vV").split("."):
        num = "".join(ch for ch in p if ch.isdigit())
        parts.append(int(num) if num else 0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts[:3])


def list_all() -> list[dict]:
    """全部版本信息，按版本号从新到旧排序；损坏文件跳过。"""
    out = []
    try:
        for f in config.VERSIONS_DIR.glob("*.json"):
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                data.setdefault("version", f.stem)
                out.append(data)
            except Exception:
                continue
    except Exception:
        pass
    return sorted(out, key=lambda d: _semver_key(d.get("version", "0")), reverse=True)


def current() -> dict:
    """最新版本信息；尚无版本文件时返回占位。"""
    all_v = list_all()
    if not all_v:
        return {"version": "0.0.0", "date": "", "title": "未版本化", "summary": "", "changes": [], "files": []}
    return all_v[0]
