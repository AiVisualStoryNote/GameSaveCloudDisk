"""Fernet 对称加密工具：密钥/凭据的加密落盘与读取。"""
import json
import threading
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet

from . import config

_lock = threading.Lock()
_fernet: Fernet | None = None


def _get_fernet() -> Fernet:
    global _fernet
    with _lock:
        if _fernet is None:
            key_path: Path = config.SECRET_KEY_PATH
            if key_path.exists():
                key = key_path.read_bytes().strip()
            else:
                key = Fernet.generate_key()
                key_path.write_bytes(key)
            _fernet = Fernet(key)
        return _fernet


def encrypt_to_file(path: Path, obj: Any) -> None:
    """对象序列化后加密写入文件（原子写）。"""
    token = _get_fernet().encrypt(json.dumps(obj, ensure_ascii=False).encode("utf-8"))
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(token)
    tmp.replace(path)


def decrypt_from_file(path: Path, default: Any = None) -> Any:
    """从加密文件读取对象；文件不存在返回 default。"""
    if not path.exists():
        return default
    try:
        raw = _get_fernet().decrypt(path.read_bytes())
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return default


def mask_value(v: str) -> str:
    """字段值掩码：前 4 后 4 字符，中间 ***。"""
    if not v:
        return "(空)"
    if len(v) <= 10:
        return v[:2] + "***"
    return v[:4] + "***" + v[-4:]
