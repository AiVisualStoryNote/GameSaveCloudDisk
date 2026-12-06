"""Cookie 记录库：按网盘分类的命名凭据（别名唯一、解析字段、加密落盘、选用）。"""
import base64
import json
import re
import threading
import time
from typing import Optional

from .. import config
from ..security import decrypt_from_file, encrypt_to_file, mask_value

_LOCK = threading.RLock()

# 各网盘关键字段（必需 / 建议）
KEY_FIELDS = {
    "baidu": {"required": ["BDUSS"], "optional": ["STOKEN", "PTOKEN"]},
    "quark": {
        "required": ["__pus", "__puus", "__kp"],
        "optional": ["kps", "sign", "vcode"],
    },
    "xunlei": {
        "required": ["access_token"],
        "optional": ["refresh_token", "user_id", "device_id", "exp"],
    },
}


def _parse_xunlei_fields(raw: str) -> dict:
    """解析迅雷凭据：支持 JSON / Bearer JWT / authorization 请求头 / key=value 串。

    迅雷用的不是 Cookie 串，而是网页版 access_token（JWT）；从 payload 里补出
    user_id 与 exp，便于 Provider 做 captcha 签名与凭据续期判断。
    """
    text = (raw or "").strip()
    fields: dict = {}
    # 1) JSON（凭据续期回写后统一落为此格式）
    if text.startswith("{"):
        try:
            obj = json.loads(text)
            if isinstance(obj, dict):
                for k, v in obj.items():
                    if isinstance(v, (str, int, float)) and str(v).strip():
                        fields[str(k).strip()] = str(v).strip()
        except Exception:
            pass
    # 2) name=value; ...（兼容手工拼接的凭据串）
    for part in text.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, _, value = part.partition("=")
        name = name.strip()
        if name and name.lower() != "authorization":
            fields[name] = value.strip()
    # 3) Bearer / 裸 JWT / authorization: Bearer ...
    #    只作兜底：不覆盖 JSON / key=value 里已显式给出的 access_token。
    #    否则续期回写 refresh_token（同样可能是 eyJ 开头的 JWT）后重建 raw，
    #    正则会取到第一个 eyJ 把 access_token 误替换成 refresh_token。
    m = re.search(r"(?:Bearer\s+)?(eyJ[A-Za-z0-9_\-\.]+)", text)
    if m:
        tok = m.group(1)
        fields.setdefault("access_token", tok)
        try:
            p = tok.split(".")[1]
            p += "=" * (-len(p) % 4)
            claims = json.loads(base64.urlsafe_b64decode(p))
            if claims.get("sub") and not fields.get("user_id"):
                fields["user_id"] = str(claims["sub"])
            if claims.get("exp") and not fields.get("exp"):
                fields["exp"] = str(claims["exp"])
        except Exception:
            pass
    # 4) 浏览器 DevTools 复制的请求头（「键: 值」或「键\n值」）与手工拼接串：
    #    支持直接粘贴整段抓包内容，自动识别长期 refresh_token 与设备指纹。
    for key, canon in (
        ("refresh_token", "refresh_token"),
        ("x-device-id", "device_id"),
        ("access_token", "access_token"),
        ("authorization", "access_token"),
    ):
        pat = r"(?im)^\s*" + re.escape(key) + r"\s*(?:[:=]\s*|\r?\n\s*)([^\r\n;]+)"
        mm = re.search(pat, text)
        if not mm:
            continue
        val = mm.group(1).strip().strip('"').strip("'")
        if canon == "access_token":
            tm = re.search(r"(eyJ[A-Za-z0-9_\-\.]+)", val)
            val = tm.group(1) if tm else ""
        if val:
            fields.setdefault(canon, val)
    return fields


def parse_fields(raw: str, cloud: Optional[str] = None) -> dict:
    """将完整 Cookie 字符串解析为 {name: value} 字典；迅雷走专用解析。"""
    if cloud == "xunlei":
        return _parse_xunlei_fields(raw)
    fields = {}
    for part in (raw or "").split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, _, value = part.partition("=")
        name = name.strip()
        if name:
            fields[name] = value.strip()
    return fields


def fields_report(cloud: str, fields: dict) -> dict:
    """生成字段检查报告：必需缺失列表 + 已识别关键字段。"""
    spec = KEY_FIELDS.get(cloud, {"required": [], "optional": []})
    missing = [k for k in spec["required"] if k not in fields]
    known = {
        k: v for k, v in fields.items() if k in spec["required"] or k in spec["optional"]
    }
    return {"missing_required": missing, "key_fields": known}


class CredentialError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


class CredentialStore:
    """内存态 Cookie 库，写入时加密落盘。"""

    def __init__(self):
        self._data: dict = {}
        self._load()

    # ---------- 持久化 ----------
    def _load(self):
        data = decrypt_from_file(config.CREDENTIALS_PATH, default=None)
        if not isinstance(data, dict):
            data = {}
        for cloud in config.CLOUD_IDS:
            item = data.setdefault(cloud, {"current": None, "cookies": []})
            item.setdefault("current", None)
            item.setdefault("cookies", [])
        self._data = data

    def _save(self):
        encrypt_to_file(config.CREDENTIALS_PATH, self._data)

    # ---------- 查询 ----------
    @staticmethod
    def _check_cloud(cloud: str):
        if cloud not in config.CLOUD_IDS:
            raise CredentialError(f"未知网盘 {cloud}")

    def list_cookies(self, cloud: str) -> list[dict]:
        """返回记录列表（含解析报告，raw 原样返回供编辑查看）。"""
        self._check_cloud(cloud)
        with _LOCK:
            out = []
            for c in self._data[cloud]["cookies"]:
                rep = fields_report(cloud, c.get("fields", {}))
                out.append(
                    {
                        "alias": c["alias"],
                        "raw": c.get("raw", ""),
                        "fields": c.get("fields", {}),
                        "is_current": c["alias"] == self._data[cloud]["current"],
                        "missing_required": rep["missing_required"],
                        "key_fields": rep["key_fields"],
                        "created_at": c.get("created_at"),
                        "updated_at": c.get("updated_at"),
                    }
                )
            return out

    def current_alias(self, cloud: str) -> Optional[str]:
        self._check_cloud(cloud)
        return self._data[cloud]["current"]

    def get(self, cloud: str, alias: str) -> Optional[dict]:
        self._check_cloud(cloud)
        with _LOCK:
            for c in self._data[cloud]["cookies"]:
                if c["alias"] == alias:
                    return dict(c)
        return None

    def get_effective(self, cloud: str, alias: Optional[str] = None) -> Optional[dict]:
        """项目级 alias 优先，回退网盘默认选用项。"""
        self._check_cloud(cloud)
        with _LOCK:
            if alias and self.get(cloud, alias):
                return self.get(cloud, alias)
            cur = self._data[cloud]["current"]
            return self.get(cloud, cur) if cur else None

    def aliases(self, cloud: str) -> list[str]:
        self._check_cloud(cloud)
        with _LOCK:
            return [c["alias"] for c in self._data[cloud]["cookies"]]

    # ---------- 写操作 ----------
    def _find(self, cloud: str, alias: str):
        for c in self._data[cloud]["cookies"]:
            if c["alias"] == alias:
                return c
        return None

    @staticmethod
    def _validate_alias(alias: str) -> str:
        alias = (alias or "").strip()
        if not alias:
            raise CredentialError("Cookie 别名不能为空")
        if len(alias) > 50:
            raise CredentialError("Cookie 别名长度不能超过 50 个字符")
        return alias

    @staticmethod
    def _parse_hint(cloud: str) -> str:
        if cloud == "xunlei":
            return ("请粘贴网页版 Authorization: Bearer <token>、含 access_token/refresh_token 的 JSON，"
                    "或整段 F12 请求头；保存后会自动换发长期 refresh_token 并自动续期")
        return "请粘贴完整形如 name=value; name2=value2 的字符串"

    def add(self, cloud: str, alias: str, raw: str) -> dict:
        self._check_cloud(cloud)
        alias = self._validate_alias(alias)
        raw = (raw or "").strip()
        if not raw:
            raise CredentialError("Cookie 字符串不能为空")
        fields = parse_fields(raw, cloud)
        if not fields:
            raise CredentialError("无法解析 Cookie：" + self._parse_hint(cloud))
        with _LOCK:
            if self._find(cloud, alias):
                raise CredentialError(f"Cookie 别名 {alias} 已存在，请更换名称")
            rec = {
                "alias": alias,
                "raw": raw,
                "fields": fields,
                "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            self._data[cloud]["cookies"].append(rec)
            if not self._data[cloud]["current"]:
                self._data[cloud]["current"] = alias
            self._save()
            return dict(rec)

    def update(self, cloud: str, alias: str, new_alias: Optional[str] = None, raw: Optional[str] = None) -> dict:
        self._check_cloud(cloud)
        with _LOCK:
            rec = self._find(cloud, alias)
            if not rec:
                raise CredentialError(f"Cookie {alias} 不存在", status=404)
            if new_alias is not None and new_alias.strip() and new_alias.strip() != alias:
                na = self._validate_alias(new_alias)
                if self._find(cloud, na):
                    raise CredentialError(f"Cookie 别名 {na} 已存在，请更换名称")
                rec["alias"] = na
                if self._data[cloud]["current"] == alias:
                    self._data[cloud]["current"] = na
            if raw is not None:
                raw = raw.strip()
                if not raw:
                    raise CredentialError("Cookie 字符串不能为空")
                fields = parse_fields(raw, cloud)
                if not fields:
                    raise CredentialError("无法解析 Cookie：" + self._parse_hint(cloud))
                rec["raw"] = raw
                rec["fields"] = fields
            rec["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            self._save()
            return dict(rec)

    def delete(self, cloud: str, alias: str) -> None:
        self._check_cloud(cloud)
        with _LOCK:
            rec = self._find(cloud, alias)
            if not rec:
                raise CredentialError(f"Cookie {alias} 不存在", status=404)
            self._data[cloud]["cookies"].remove(rec)
            if self._data[cloud]["current"] == alias:
                self._data[cloud]["current"] = None
            self._save()

    def set_current(self, cloud: str, alias: str) -> None:
        self._check_cloud(cloud)
        with _LOCK:
            if not self._find(cloud, alias):
                raise CredentialError(f"Cookie {alias} 不存在", status=404)
            self._data[cloud]["current"] = alias
            self._save()

    def update_cookie_field(self, cloud: str, alias: str, name: str, value: str) -> None:
        """滚动续期回写（如夸克 __puus、迅雷 refresh_token）：更新 fields 与 raw。

        迅雷凭据统一以 JSON 形式回写，避免把 Bearer/JWT 拆成畸形 Cookie 串；
        百度/夸克保持原有的 ``name=value; ...`` 重建逻辑不变。
        """
        self._check_cloud(cloud)
        with _LOCK:
            rec = self._find(cloud, alias)
            if not rec:
                return
            rec["fields"][name] = value
            if cloud == "xunlei":
                obj = _parse_xunlei_fields(rec.get("raw", ""))
                obj[name] = value
                rec["raw"] = json.dumps(obj, ensure_ascii=False)
                rec["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                self._save()
                return
            # 重建 raw：替换同名键，不存在则追加
            parts = [p.strip() for p in rec["raw"].split(";") if p.strip()]
            replaced = False
            for i, p in enumerate(parts):
                k, _, _ = p.partition("=")
                if k.strip() == name:
                    parts[i] = f"{name}={value}"
                    replaced = True
                    break
            if not replaced:
                parts.append(f"{name}={value}")
            rec["raw"] = "; ".join(parts)
            self._save()

    # ---------- 导入导出（明文 payload，落盘前统一走本机密钥加密） ----------
    def export_payload(self) -> dict:
        """导出全部 Cookie 记录与默认选用指针（深拷贝，含明文 raw，仅用于打包）。"""
        import copy

        with _LOCK:
            return copy.deepcopy(self._data)

    def merge_payload(self, payload: dict) -> dict:
        """合并式导入：同名覆盖、异名追加、现有记录不删除；默认选用指针恢复为包内状态（该别名须存在）。"""
        added = overwritten = 0
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        with _LOCK:
            for cloud, item in (payload or {}).items():
                if cloud not in self._data or not isinstance(item, dict):
                    continue
                for c in item.get("cookies") or []:
                    if not isinstance(c, dict):
                        continue
                    alias = (c.get("alias") or "").strip()
                    raw = (c.get("raw") or "").strip()
                    if not alias or not raw:
                        continue
                    fields = c.get("fields") if isinstance(c.get("fields"), dict) else parse_fields(raw, cloud)
                    existing = self._find(cloud, alias)
                    if existing:
                        existing["raw"] = raw
                        existing["fields"] = fields
                        existing["updated_at"] = now  # 保留原 created_at
                        overwritten += 1
                    else:
                        self._data[cloud]["cookies"].append({
                            "alias": alias,
                            "raw": raw,
                            "fields": fields,
                            "created_at": c.get("created_at") or now,
                            "updated_at": now,
                        })
                        added += 1
                cur = item.get("current")
                if cur and self._find(cloud, cur):
                    self._data[cloud]["current"] = cur
                elif cur is None and not self._data[cloud]["cookies"]:
                    self._data[cloud]["current"] = None
            self._save()
        return {"added": added, "overwritten": overwritten}


credential_store = CredentialStore()
