"""迅雷云盘适配器。

凭据与鉴权
----------
用户提供网页版 ``Bearer <JWT>``（access_token）。本适配器会：
  1. 用该 token 经 ``/v1/user/authorize`` + PKCE → ``/v1/auth/token`` 自助换发长期
     ``refresh_token`` 并回写凭据库（只需粘贴一次，之后无人值守自动续期）；
  2. access_token 临期时用 refresh_token 换发，服务端轮换 refresh_token 时同步回写；
  3. 用逆向得到的 14 层 MD5 盐链本地生成 ``captcha_sign``，调
     ``/v1/shield/captcha/init`` 取含 client info 的 765 字符 captcha_token，
     缓存并在过期前续期；业务接口返回验证码/凭据错误码时自动重签重试。

上传
----
``POST /drive/v1/files`` 创建可恢复上传任务 → 拿到阿里云 OSS 的 STS 临时凭据。
运行时不含 boto3，因此自行实现 AWS SigV4 签名：小文件单次 PUT，大文件分片上传。
2026-12-07 实测：迅雷上传网关按账号串行调度——并发连接（无论分片大小）会被
饿死直至 TCP 写超时，≥8MB 单请求体即使串行也被掐断；因此固定「串行 + 4MB 分片 +
指数退避重试」，未变化的文件靠 GCID 秒传秒级完成（非会员单连接限速约 350KB/s，
属服务端账号级限制，客户端无法突破）。

下载
----
``GET /drive/v1/files/{id}`` 取 ``web_content_link`` 直链。迅雷免费账号直链被
CDN 按单连接限速（实测约 20KB/s），且节点抖动明显（约半数连接握手失败），
因此：每次取链都会在多个 CDN 节点间轮换 → 连续取多条直链 → 1~8MB 分段 +
8 连接并发 + 段内断点续取 + 直链/代理路径轮换重连，实测聚合速度约 80KB/s
（单连接的 4 倍以上）；小文件走单连接流式，整链失败换链重试。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter

from .base import CloudProvider, ProviderError

# ---------------------------------------------------------------- 固定标识
# 迅雷云盘网页版（pan.xunlei.com）客户端标识，2026-08 浏览器实测确认。
CLIENT_ID = "Xqp0kJBXWhwaTpB6"
CLIENT_VERSION = "1.92.80"
HOST = "pan.xunlei.com"
# 工程自有稳定设备指纹；captcha_sign、init、业务请求头三处必须一致。
DEVICE_ID = hashlib.md5(b"GameSaveCloudDisk").hexdigest()

# captcha_sign 盐链（webpack 模块 857 getPubKeySignUtil，client 特定，已逆向验证）。
# 注意：这是 Xqp0k 网页版专用盐链，与 i.xunlei.com 账号中心 / Android 客户端不通用。
_SALTS = (
    "6rD7",
    "Mz2t5AGjgtLIx",
    "TZzn05nwcFz",
    "oxBSe3XKUAsLII0UXV5Q193a7",
    "",
    "GuJXCiMjeJD5c",
    "cjGTA6KSD2p3WmOF1z59HiYnmBl3+y7uSJGOr",
    "zN61",
    "Q+YIIF4xhxfW8kac1BxW32+Bulr/9FBuXUos0",
    "YTErxZcQu5hxG6/xT0CzCQ0IsnfZmizWX",
    "TK/BPB4YhRXyaPkyb1YM",
    "+",
    "4WgGImLAtlEd1Puth1eTkeqc/jwDllMiVg",
    "D15c3uVVOaRgOLAGH",
)

API_BASE = "https://api-pan.xunlei.com/drive/v1"
XLUSER = "https://xluser-ssl.xunlei.com/v1"
CAPTCHA_INIT_URL = XLUSER + "/shield/captcha/init"
TOKEN_URL = XLUSER + "/auth/token"
AUTHORIZE_URL = XLUSER + "/user/authorize"
USER_ME_URL = XLUSER + "/user/me"
REDIRECT_URI = "https://pan.xunlei.com/login/?sso_sign_in_in_iframe="
BUSINESS_SCOPE = "profile offline pan sso user"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/139.0.0.0 Safari/537.36")
DOWNLOAD_UA = UA

ROOT_HANDLE = ""  # 迅雷根目录 parent_id 为空字符串
FOLDER_KIND = "drive#folder"
FILE_KIND = "drive#file"
LIST_FILTERS = json.dumps(
    {"phase": {"eq": "PHASE_TYPE_COMPLETE"}, "trashed": {"eq": False}},
    separators=(",", ":"),
)

# 上传：S3 分片 4MB；并发度 1（串行逐片）。
# 2026-12-07 实测（非会员账号，网关 vip-lixian-*.up.xdrive.xunlei.com）：
#   - 串行 PUT 1~5MB 全部成功（单连接 ~350KB/s，非会员账号限速）；
#   - 多连接并发分片会被网关「饿死」（停止 ACK → 客户端 ~10s 写超时），与分片
#     大小无关（2MB 并发 2 路同样死掉）；唯一成功例是其他连接死后独跑的那条；
#   - ≥8MB 的单个请求体即使串行也会被掐断（5MB 稳定成功、8MB 必死，阈值在
#     5~8MB 之间）；持续大量上传后网关还会进入更严格的限流窗（速度骤降）。
# 因此「串行 + ≤5MB 分片」是唯一稳定组合；未变化的文件靠 GCID 秒传秒级完成。
PART_SIZE = 4 * 1024 * 1024
MAX_UPLOAD_WORKERS = 1
MAX_PART_RETRIES = 5
# 下载：多直链 + 并发分段。迅雷免费账号 CDN 单连接限速约 20KB/s 且节点抖动，
# 多直链轮换 + 多连接并发 + 段内断点续取是稳定拿到聚合速度的关键。
DOWNLOAD_SPLIT_THRESHOLD = 512 * 1024   # 小于该值走单连接流式下载
DOWNLOAD_CHUNK_SIZE = 64 * 1024         # 分段最小粒度（按并发数自适应放大）
DOWNLOAD_MAX_CHUNK = 8 * 1024 * 1024    # 分段上限 8MB
DOWNLOAD_WORKERS = 8                         # 并发连接数
DOWNLOAD_ATTEMPTS = 6                        # 每条直链的分段重试次数
MAX_DOWNLOAD_ROUNDS = 3                      # 整体重试轮数（每轮重新取直链）

# 业务接口错误码（AList 逆向契约）
_CAPTCHA_CODES = {9}
_TOKEN_CODES = {4122, 4121, 10, 16}

# 自助换发长期 refresh_token 的进程内去重：避免多个并发请求同时构造 Provider
# 时对同一个 access_token 重复调用 authorize（实测服务端会轮换 refresh_token）。
_BOOTSTRAP_LOCK = threading.Lock()
_BOOTSTRAPPED: set[str] = set()


def _new_session(pool: int = 16) -> requests.Session:
    s = requests.Session()
    adapter = HTTPAdapter(pool_connections=pool, pool_maxsize=pool, max_retries=0)
    s.mount("https://", adapter)
    s.mount("http://", adapter)
    return s


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def _sigv4(method: str, base_url: str, sts: dict, payload: bytes,
           query: Optional[dict] = None) -> tuple[str, dict]:
    """为 S3 兼容端点生成 AWS Signature V4 签名，返回 (完整 URL, 请求头)。

    只签 host / x-amz-content-sha256 / x-amz-date / x-amz-security-token，
    与 aws-sdk-go s3manager 的行为一致；region 取上传任务返回的 region。
    """
    from urllib.parse import urlparse

    u = urlparse(base_url)
    host = u.netloc
    can_uri = quote(u.path or "/", safe="/-_.~")
    q: dict[str, str] = {}
    if u.query:
        for kv in u.query.split("&"):
            if "=" in kv:
                k, v = kv.split("=", 1)
                q[k] = v
            elif kv:
                q[kv] = ""
    for k, v in (query or {}).items():
        q[k] = str(v)
    can_q = "&".join(
        "%s=%s" % (quote(k, safe="-_.~"), quote(v, safe="-_.~"))
        for k, v in sorted(q.items())
    )

    now = datetime.now(timezone.utc)
    amzdate = now.strftime("%Y%m%dT%H%M%SZ")
    datestamp = now.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(payload).hexdigest()
    headers_to_sign = {
        "host": host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amzdate,
        "x-amz-security-token": sts.get("security_token") or "",
    }
    names = sorted(headers_to_sign)
    can_headers = "".join("%s:%s\n" % (n, headers_to_sign[n].strip()) for n in names)
    signed_headers = ";".join(names)
    canonical_request = "\n".join(
        [method, can_uri, can_q, can_headers, signed_headers, payload_hash]
    )
    region = sts.get("region") or "xunlei"
    scope = "%s/%s/s3/aws4_request" % (datestamp, region)
    string_to_sign = "AWS4-HMAC-SHA256\n%s\n%s\n%s" % (
        amzdate, scope, hashlib.sha256(canonical_request.encode()).hexdigest()
    )
    key = _hmac_sha256(("AWS4" + (sts.get("access_key_secret") or "")).encode(), datestamp)
    key = _hmac_sha256(key, region)
    key = _hmac_sha256(key, "s3")
    key = _hmac_sha256(key, "aws4_request")
    signature = hmac.new(key, string_to_sign.encode(), hashlib.sha256).hexdigest()
    authorization = (
        "AWS4-HMAC-SHA256 Credential=%s/%s, SignedHeaders=%s, Signature=%s"
        % (sts.get("access_key_id") or "", scope, signed_headers, signature)
    )
    full_url = base_url + (("?" + can_q) if can_q else "")
    req_headers = {
        "X-Amz-Date": amzdate,
        "X-Amz-Content-Sha256": payload_hash,
        "X-Amz-Security-Token": sts.get("security_token") or "",
        "Authorization": authorization,
    }
    return full_url, req_headers


def _jwt_claims(token: str) -> dict:
    """解 JWT payload（不校验签名，仅用于取 sub/exp 便于展示与续期判断）。"""
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        return json.loads(base64.urlsafe_b64decode(part))
    except Exception:
        return {}


class XunleiProvider(CloudProvider):
    """迅雷云盘；handle 为文件/目录 ID，根目录为空字符串。"""

    cloud = "xunlei"
    cloud_name = "迅雷云盘"
    root_handle = ROOT_HANDLE
    capabilities = {
        "search": "client",   # 与百度一致：目录内客户端过滤（官方未暴露服务端搜索）
        "download": True,
        "capacity": False,    # 官方未暴露容量接口，账号名照常显示
    }
    # 引擎层文件级并发必须为 1：迅雷上传网关按账号串行调度，多文件并发连接
    # 与多分片并发一样会被饿死（见 PART_SIZE 注释的实测结论）
    parallel_upload_files = 1

    def __init__(self, record: dict, on_cookie_refresh: Optional[Callable[[str, str], None]] = None):
        super().__init__(record, on_cookie_refresh=on_cookie_refresh)
        fields = dict(record.get("fields") or {})
        raw = (record.get("raw") or "").strip()
        # 兼容凭据库尚未解析出字段的情况：从 raw 里兜底提取 Bearer/JWT
        self._access_token = (fields.get("access_token") or "").strip()
        if not self._access_token:
            m = re.search(r"(?:Bearer\s+)?(eyJ[A-Za-z0-9_\-\.]+)", raw)
            if m:
                self._access_token = m.group(1)
        self._refresh_token = (fields.get("refresh_token") or "").strip()
        self._user_id = (fields.get("user_id") or "").strip()
        self._device_id = (fields.get("device_id") or DEVICE_ID).strip() or DEVICE_ID
        claims = _jwt_claims(self._access_token)
        if not self._user_id:
            self._user_id = str(claims.get("sub") or "").strip()
        try:
            self._access_exp = float(claims.get("exp") or 0)
        except (TypeError, ValueError):
            self._access_exp = 0.0

        if not self._access_token and not self._refresh_token:
            raise ProviderError(
                "迅雷凭据为空，请粘贴网页版 Authorization: Bearer <token>", "NEED_CREDENTIAL"
            )

        self._captcha_token = ""
        self._captcha_exp = 0.0
        self._lock = threading.RLock()
        # 业务 API / OSS 直传 / 下载各自独立长连接池，避免互相抢占与 Cookie 泄漏
        self._api = _new_session()
        self._oss = _new_session(pool=MAX_UPLOAD_WORKERS + 4)
        self._dl = _new_session(pool=DOWNLOAD_WORKERS + 4)
        self._dl_noproxy = _new_session(pool=DOWNLOAD_WORKERS + 4)
        self._dl_noproxy.trust_env = False  # 代理异常时的直连兜底
        # 网页版 access_token 仅 12 小时有效。旧实现只在「临期 60 秒」才尝试
        # 续期，而用户首次粘贴 Bearer 后 refresh_token 往往从未生成；一旦程序
        # 在过期期间没运行，下次启动就只能重新粘贴 —— 这就是「凭证很容易失效」
        # 的根因。构造实例时若 token 仍有效且尚无 refresh_token，立即经
        # authorize + PKCE 自助换发长期 refresh_token 并写回凭据库（实测
        # authorize / authorization_code / refresh_token 全链路 200 可用），
        # 之后任意时刻启动都能靠 refresh_token 无人值守自动续期。
        self._ensure_refresh_token()

    # ------------------------------------------------------------ 凭据与令牌
    def _persist(self, name: str, value: str) -> None:
        """回写滚动续期的凭据字段（refresh_token 轮换必须落盘，否则重启后失效）。"""
        if not self.on_cookie_refresh:
            return
        try:
            self.on_cookie_refresh(name, value)
        except Exception:
            pass

    def _ensure_refresh_token(self) -> None:
        """access_token 仍有效但尚无长期 refresh_token 时，自助换发并落盘。

        幂等（同一 token 进程内只试一次）、失败静默降级（不影响当前请求）。
        用户在凭证库里粘贴一次 Bearer 后即固化长期凭证，不必等临期窗口。
        """
        if not self._access_token or self._refresh_token or self._access_exp <= time.time():
            return
        key = self._access_token[-32:]
        with _BOOTSTRAP_LOCK:
            if key in _BOOTSTRAPPED:
                return
            _BOOTSTRAPPED.add(key)
        try:
            self._bootstrap_refresh()
        except Exception:
            with _BOOTSTRAP_LOCK:
                _BOOTSTRAPPED.discard(key)  # 失败允许后续实例重试

    @staticmethod
    def _captcha_sign(timestamp_ms: str, device_id: str) -> str:
        s = CLIENT_ID + CLIENT_VERSION + HOST + device_id + timestamp_ms
        for salt in _SALTS:
            s = hashlib.md5((s + salt).encode()).hexdigest()
        return "1." + s

    def _ensure_captcha_token(self, force: bool = False) -> str:
        with self._lock:
            if not force and self._captcha_token and time.time() < self._captcha_exp:
                return self._captcha_token
            ts = str(int(time.time() * 1000))
            body = {
                "client_id": CLIENT_ID,
                "action": "get:/drive/v1/share",
                "device_id": self._device_id,
                "meta": {
                    "username": "", "phone_number": "", "email": "",
                    "package_name": HOST,
                    "client_version": CLIENT_VERSION,
                    "captcha_sign": self._captcha_sign(ts, self._device_id),
                    "timestamp": ts,
                    "user_id": self._user_id,
                },
            }
            if self._captcha_token:
                body["captcha_token"] = self._captcha_token  # 续期模式
            try:
                r = self._api.post(
                    CAPTCHA_INIT_URL,
                    headers={"Content-Type": "application/json", "User-Agent": UA,
                             "Accept": "application/json;charset=UTF-8"},
                    json=body, timeout=(10, 30),
                )
                j = r.json() if r.content else {}
            except (requests.RequestException, ValueError) as e:
                raise ProviderError(f"迅雷验证码令牌获取失败：{e}", "API_ERROR")
            ct = j.get("captcha_token") or ((j.get("data") or {}).get("captcha_token") or "")
            if r.status_code >= 400 or not ct:
                raise ProviderError(
                    f"迅雷验证码令牌获取失败：HTTP {r.status_code} "
                    f"{j.get('error_description') or j.get('error') or ''}",
                    "API_ERROR",
                )
            expires = int(j.get("expires_in") or 300)
            self._captcha_token = ct
            self._captcha_exp = time.time() + max(30, expires - 20)
            return ct

    def _refresh_access(self) -> str:
        """用 refresh_token 换发 access_token；服务端轮换时回写新 refresh_token。"""
        try:
            r = self._api.post(
                TOKEN_URL,
                headers={"Content-Type": "application/json", "User-Agent": UA},
                json={"client_id": CLIENT_ID, "grant_type": "refresh_token",
                      "refresh_token": self._refresh_token},
                timeout=(10, 30),
            )
            j = r.json() if r.content else {}
        except (requests.RequestException, ValueError) as e:
            raise ProviderError(f"迅雷凭据续期失败：{e}", "CREDENTIAL_EXPIRED")
        at = (j.get("access_token") or "").strip()
        if r.status_code >= 400 or not at:
            raise ProviderError(
                f"迅雷凭据续期失败：HTTP {r.status_code} "
                f"{j.get('error_description') or j.get('error') or ''}",
                "CREDENTIAL_EXPIRED",
            )
        self._access_token = at
        self._access_exp = time.time() + int(j.get("expires_in") or 43200)
        # 续期得到的新 access_token / 过期时间一并落盘：下次构造 Provider 直接
        # 用最新 token，凭据库里也不会长期停留在一个已过期的 JWT。
        self._persist("access_token", at)
        self._persist("exp", str(int(self._access_exp)))
        new_rt = (j.get("refresh_token") or "").strip()
        if new_rt and new_rt != self._refresh_token:
            self._refresh_token = new_rt
            self._persist("refresh_token", new_rt)
        return at

    def _bootstrap_refresh(self) -> str:
        """首次使用：用当前有效 access_token 经授权码 + PKCE 换发长期 refresh_token。

        这样用户只需粘贴一次 Bearer，之后定时备份可长期无人值守自动续期。
        """
        if not self._access_token:
            raise ProviderError("迅雷凭据已过期，请重新粘贴 Bearer Token", "CREDENTIAL_EXPIRED")
        verifier = base64.urlsafe_b64encode(os.urandom(32)).rstrip(b"=").decode()
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode()).digest()
        ).rstrip(b"=").decode()
        state = os.urandom(8).hex()
        headers = {"Content-Type": "application/json", "User-Agent": UA,
                   "Authorization": "Bearer " + self._access_token}
        try:
            r = self._api.post(
                AUTHORIZE_URL, headers=headers,
                json={"client_id": CLIENT_ID, "response_type": "code",
                      "redirect_uri": REDIRECT_URI, "state": state,
                      "scope": BUSINESS_SCOPE, "code_challenge": challenge,
                      "code_challenge_method": "S256"},
                timeout=(6, 12),   # 自助换发在 Provider 构造时同步执行，短超时避免拖慢启动
            )
            j = r.json() if r.content else {}
            code = j.get("code") or ((j.get("data") or {}).get("code") or "")
            if r.status_code >= 400 or not code:
                raise ProviderError("迅雷凭据自助续期失败：未取得授权码", "CREDENTIAL_EXPIRED")
            r2 = self._api.post(
                TOKEN_URL,
                headers={"Content-Type": "application/json", "User-Agent": UA},
                json={"client_id": CLIENT_ID, "grant_type": "authorization_code",
                      "code": code, "redirect_uri": REDIRECT_URI,
                      "code_verifier": verifier},
                timeout=(6, 12),
            )
            j2 = r2.json() if r2.content else {}
        except (requests.RequestException, ValueError) as e:
            raise ProviderError(f"迅雷凭据自助续期失败：{e}", "CREDENTIAL_EXPIRED")
        rt = (j2.get("refresh_token") or "").strip()
        if r2.status_code >= 400 or not rt:
            raise ProviderError("迅雷凭据自助续期失败：未取得 refresh_token", "CREDENTIAL_EXPIRED")
        self._refresh_token = rt
        self._persist("refresh_token", rt)
        at = (j2.get("access_token") or "").strip() or self._access_token
        self._access_token = at
        self._access_exp = time.time() + int(j2.get("expires_in") or 43200)
        # 授权码换发同时返回新的 access_token：一并回写，保持库内凭据最新
        self._persist("access_token", at)
        self._persist("exp", str(int(self._access_exp)))
        return at

    def _ensure_access_token(self, force: bool = False) -> str:
        with self._lock:
            now = time.time()
            valid = bool(self._access_token) and (not self._access_exp or now < self._access_exp - 60)
            if not force and valid:
                # 每次业务请求也做一次幂等检查：即使用户在凭据库里编辑过 raw
                # 把 refresh_token 弄丢，只要 token 还有效就能再次自动固化。
                self._ensure_refresh_token()
                return self._access_token
            # 1) 优先用长期 refresh_token 续期
            if self._refresh_token:
                try:
                    return self._refresh_access()
                except ProviderError:
                    pass
            # 2) 首次/refresh_token 失效：用仍有效的 access_token 自助换发
            if self._access_token and now < (self._access_exp or now):
                try:
                    return self._bootstrap_refresh()
                except ProviderError:
                    pass
            # 3) access_token 尚未真正过期（只是临近过期）时继续用，避免误判
            if self._access_token and (not self._access_exp or now < self._access_exp):
                return self._access_token
            raise ProviderError(
                "迅雷凭据已过期，请在 Cookie 管理中重新粘贴网页版 Bearer Token",
                "CREDENTIAL_EXPIRED",
            )

    # ------------------------------------------------------------ 业务请求
    def _request(self, method: str, path: str, params: Optional[dict] = None,
                 body: Optional[dict] = None, _retry: bool = True) -> dict:
        at = self._ensure_access_token()
        ct = self._ensure_captcha_token()
        headers = {
            "Authorization": "Bearer " + at,
            "x-captcha-token": ct,
            "x-client-id": CLIENT_ID,
            "x-device-id": self._device_id,
            "x-client-version": CLIENT_VERSION,
            "Origin": "https://pan.xunlei.com",
            "Referer": "https://pan.xunlei.com/",
            "User-Agent": UA,
            "Accept": "application/json;charset=UTF-8",
            "Content-Type": "application/json",
        }
        url = path if path.startswith("http") else API_BASE + path
        try:
            r = self._api.request(method, url, headers=headers, params=params,
                                  json=body, timeout=(10, 60))
            j = r.json() if r.content else {}
        except (requests.RequestException, ValueError) as e:
            raise ProviderError(f"迅雷网盘请求失败：{e}", "API_ERROR")

        code = j.get("error_code")
        try:
            code_i = int(code)
        except (TypeError, ValueError):
            code_i = 0
        desc = (j.get("error_description") or j.get("message") or j.get("error")
                or f"HTTP {r.status_code}")
        bad = r.status_code >= 400 or (code_i and (j.get("error") or j.get("error_description")))
        if bad:
            if _retry and (code_i in _CAPTCHA_CODES or "captcha" in str(desc).lower()):
                self._ensure_captcha_token(force=True)
                return self._request(method, path, params, body, _retry=False)
            if _retry and (code_i in _TOKEN_CODES or r.status_code == 401):
                self._ensure_access_token(force=True)
                return self._request(method, path, params, body, _retry=False)
            if r.status_code == 404 or code_i == 5 and "not_found" in str(j.get("error") or ""):
                raise ProviderError(str(desc) or "网盘目录不存在", "NOT_FOUND")
            if r.status_code == 401 or code_i in _TOKEN_CODES:
                raise ProviderError(str(desc), "CREDENTIAL_EXPIRED")
            raise ProviderError(f"迅雷网盘接口错误：{desc}", "API_ERROR")
        return j

    # ------------------------------------------------------------ 能力实现
    def test(self) -> dict:
        self.account_info()
        return {"ok": True, "cloud": self.cloud}

    def account_info(self) -> dict:
        j = self._request("GET", USER_ME_URL)
        # 迅雷官方未暴露容量查询接口，total/used 返回 0（前端按 capacity 能力隐藏容量条）
        return {
            "name": j.get("name") or j.get("nickname") or "迅雷云盘",
            "total": 0,
            "used": 0,
            "cloud": self.cloud,
        }

    @staticmethod
    def _mtime(value) -> int:
        s = str(value or "")
        if not s:
            return 0
        try:
            # 2026-12-03T15:44:05.564+08:00
            return int(datetime.fromisoformat(s).timestamp())
        except Exception:
            return 0

    def list_dir(self, handle: str) -> list[dict]:
        fid = handle or ROOT_HANDLE
        nodes: list[dict] = []
        page = ""
        while True:
            j = self._request("GET", "/files", params={
                "space": "", "__type": "drive", "refresh": "true", "__sync": "true",
                "parent_id": fid, "page_token": page, "with_audit": "true",
                "limit": "100", "filters": LIST_FILTERS,
            })
            for it in (j.get("files") or []):
                try:
                    size = int(it.get("size") or 0)
                except (TypeError, ValueError):
                    size = 0
                nodes.append({
                    "id": it.get("id") or "",
                    "name": it.get("name") or "",
                    "is_dir": it.get("kind") == FOLDER_KIND,
                    "size": size,
                    "mtime": self._mtime(it.get("modified_time")),
                })
            page = j.get("next_page_token") or ""
            if not page:
                break
        return nodes

    def mkdir(self, parent_handle: str, name: str) -> str:
        try:
            j = self._request("POST", "/files", body={
                "kind": FOLDER_KIND, "name": name,
                "parent_id": parent_handle or ROOT_HANDLE,
            })
        except ProviderError as e:
            # 同名冲突视为已存在（与百度/夸克幂等语义一致）：回查现有目录 ID
            if "重复" in (e.message or "") or "exist" in (e.message or "").lower():
                for n in self.list_dir(parent_handle or ROOT_HANDLE):
                    if n["name"] == name and n["is_dir"]:
                        return n["id"]
            raise
        f = j.get("file") or {}
        fid = f.get("id") or j.get("id") or ((j.get("data") or {}).get("id") or "")
        if not fid:
            # 创建已成功但响应未带 ID：回查同名目录（服务端索引延迟/并发创建）
            for _ in range(3):
                for n in self.list_dir(parent_handle or ROOT_HANDLE):
                    if n["name"] == name and n["is_dir"]:
                        return n["id"]
                time.sleep(0.2)
            raise ProviderError("迅雷创建文件夹未返回目录 ID", "API_ERROR")
        return fid

    def _batch_delete(self, ids: list[str]) -> None:
        if not ids:
            return
        # 实测 batchDelete 立即生效，无需轮询任务
        self._request("POST", "/files:batchDelete", body={"ids": ids, "space": ""})

    def delete_same_names(self, target_handle: str, names: list[str]) -> list[str]:
        wanted = set(names or [])
        matched = [n for n in self.list_dir(target_handle) if n["name"] in wanted]
        self._batch_delete([n["id"] for n in matched if n["id"]])
        return [n["name"] for n in matched]

    def delete_dir(self, handle: str) -> None:
        """删除网盘节点（文件或文件夹，文件夹含其全部内容）；拒绝删除网盘根目录。

        /files:batchDelete 的 ids 接受文件 id 与文件夹 id（可混删），
        因此同一实现天然支持删除文件。
        """
        fid = handle or ROOT_HANDLE
        if fid == ROOT_HANDLE:
            raise ProviderError("不能删除网盘根目录", "API_ERROR")
        self._batch_delete([fid])

    def search(self, dir_handle: str, keyword: str) -> list[dict]:
        kw = (keyword or "").strip().lower()
        if not kw:
            return []
        return [n for n in self.list_dir(dir_handle) if kw in n["name"].lower()]

    # ---------- 分享转存（v1.37.0）----------
    # 依据 pan.xunlei.com 官方 utils-initial.js（getShare/getDetail/postRestore/checkRestoreStatus）、
    # OpenList thunder_browser / urldb 实现与 fn-seekbox 接入核对文档：
    #   GET /drive/v1/share(share_id+pass_code→pass_code_token+files)
    #   → GET /drive/v1/share/detail(parent_id)
    #   → POST /drive/v1/share/restore(file_ids+parent_id+ancestor_ids)
    #   → GET /drive/v1/tasks/{id}(progress=100)
    def share_items(self, share_url: str, pwd: str):
        import re
        from urllib.parse import parse_qs, urlparse

        from .base import ShareItem, ShareSnapshot

        m = re.search(r"/s/([0-9A-Za-z_-]+)", share_url or "")
        if not m:
            raise ProviderError("迅雷分享链接格式不正确", "API_ERROR")
        share_id = m.group(1)
        pass_code = (pwd or "").strip()
        if not pass_code:
            pass_code = (parse_qs(urlparse(share_url).query).get("pwd") or [""])[0]

        origin = "https://pan.xunlei.com"
        # 1) 读取分享详情：pass_code_token 与根文件列表
        j = self._request("GET", "/share", params={
            "share_id": share_id, "pass_code": pass_code, "limit": "100",
            "pass_code_token": "", "page_token": "", "thumbnail_size": "SIZE_SMALL",
            "params": json.dumps({"origin": origin}),
        })
        token = str(j.get("pass_code_token") or "")
        files = j.get("files") or []
        top = next((f for f in files if f.get("kind") == FOLDER_KIND and f.get("id")), None)
        if not top:
            raise ProviderError("迅雷分享链接中没有找到顶层文件夹（链接或提取码可能已失效）", "API_ERROR")
        folder = ShareItem(id=str(top["id"]), name=str(top.get("name") or ""),
                           is_dir=True, parent="", ancestors=[])

        # 2) 分享子目录（官方网页脚本为 GET；部分旧客户端用 POST，失败时兼容回退）
        def detail(parent_id: str) -> list:
            params = {
                "share_id": share_id, "pass_code_token": token, "parent_id": parent_id,
                "limit": "100", "thumbnail_size": "SIZE_MEDIUM", "space": "",
                "params": json.dumps({"origin": origin}),
            }
            try:
                return self._request("GET", "/share/detail", params=params).get("files") or []
            except ProviderError:
                return self._request("POST", "/share/detail", body=params).get("files") or []

        readmes: list = []
        for f in detail(folder.id):
            name = str(f.get("name") or "")
            if f.get("kind") != FOLDER_KIND and name.lower().startswith("readme") and f.get("id"):
                readmes.append(ShareItem(id=str(f["id"]), name=name, parent=folder.id,
                                         ancestors=[folder.id]))
        return ShareSnapshot(folder_name=folder.name, folder=folder, readmes=readmes,
                             context={"share_id": share_id, "pass_code_token": token})

    def transfer_items(self, items: list, target_handle: str, snapshot) -> None:
        ctx = snapshot.context
        if not items:
            raise ProviderError("迅雷分享转存清单为空", "API_ERROR")
        body = {
            "share_id": ctx.get("share_id", ""),
            "pass_code_token": ctx.get("pass_code_token", ""),
            "file_ids": [it.id for it in items],
            "parent_id": target_handle or ROOT_HANDLE,
            "ancestor_ids": list(items[0].ancestors or []),
            "specify_parent_id": True,
            "folder_type": "NORMAL",
            "params": {"origin": "https://pan.xunlei.com"},
        }
        j = self._request("POST", "/share/restore", body=body)
        task_id = (j.get("restore_task_id") or j.get("task_id")
                   or (j.get("data") or {}).get("task_id") or "")
        if not task_id:
            return  # 部分场景同步完成、不返回任务号
        # 只有任务真正完成且没有 partial_failed 才算成功
        for i in range(30):
            time.sleep(0.6)
            t = self._request("GET", f"/tasks/{task_id}", params={"retry_index": i})
            if t.get("partial_failed") or t.get("error"):
                raise ProviderError("迅雷网盘转存任务部分失败", "API_ERROR")
            state = str(t.get("state") or t.get("status") or "").lower()
            if t.get("progress") == 100 and state not in ("failed", "error"):
                return
            if state in ("done", "success", "completed", "finished"):
                return
            if state in ("failed", "error"):
                raise ProviderError("迅雷网盘转存任务失败", "API_ERROR")
        raise ProviderError("迅雷网盘转存任务确认超时", "API_ERROR")

    # ------------------------------------------------------------ 上传
    @staticmethod
    def _gcid(path: Path, size: int) -> str:
        """迅雷 GCID：自适应块大小（0x40000 起，块数 >512 时翻倍，上限 0x200000），
        每块 SHA1 摘要写入外层 SHA1，取 hex。流式读取，不整文件入内存。"""
        block = 0x40000
        while size / block > 0x200 and block < 0x200000:
            block <<= 1
        outer = hashlib.sha1()
        with open(path, "rb") as f:
            while True:
                chunk = f.read(block)
                if not chunk:
                    break
                outer.update(hashlib.sha1(chunk).digest())
        return outer.hexdigest()

    def _create_upload(self, parent_id: str, name: str, size: int, file_hash: str) -> Optional[dict]:
        j = self._request("POST", "/files", body={
            "kind": FILE_KIND, "parent_id": parent_id, "name": name,
            "size": str(size), "hash": file_hash,
            "upload_type": "UPLOAD_TYPE_RESUMABLE",
        })
        if j.get("upload_type") != "UPLOAD_TYPE_RESUMABLE":
            return None  # 秒传命中，服务端已完成，无需上传
        res = j.get("resumable") or {}
        params = res.get("params") or {}
        for key in ("access_key_id", "access_key_secret", "security_token",
                    "bucket", "endpoint", "key"):
            if not params.get(key):
                raise ProviderError("迅雷上传任务未返回完整的对象存储凭据", "API_ERROR")
        return params

    @staticmethod
    def _s3_base(params: dict) -> str:
        key = quote(str(params["key"]), safe="/-_.~")
        return "https://%s.%s/%s" % (params["bucket"], params["endpoint"], key)

    def _put_single(self, base: str, sts: dict, data: bytes,
                    progress: Optional[Callable[[int, int], None]]) -> None:
        url, headers = _sigv4("PUT", base, sts, data)
        try:
            r = self._oss.put(url, headers=headers, data=data, timeout=(10, 180))
        except requests.RequestException as e:
            raise ProviderError(f"迅雷上传到对象存储失败：{e}", "API_ERROR")
        if r.status_code not in (200, 201, 204):
            raise ProviderError(
                f"迅雷上传失败：HTTP {r.status_code} {r.text[:160]}", "API_ERROR"
            )
        if progress:
            progress(len(data), len(data))

    def _put_multipart(self, base: str, sts: dict, path: Path, size: int,
                       progress: Optional[Callable[[int, int], None]]) -> None:
        url, headers = _sigv4("POST", base, sts, b"", {"uploads": ""})
        try:
            r = self._oss.post(url, headers=headers, data=b"", timeout=(10, 60))
        except requests.RequestException as e:
            raise ProviderError(f"迅雷初始化分片上传失败：{e}", "API_ERROR")
        m = re.search(r"<UploadId>(.*?)</UploadId>", r.text or "")
        if r.status_code >= 400 or not m:
            raise ProviderError(
                f"迅雷初始化分片上传失败：HTTP {r.status_code} {(r.text or '')[:160]}",
                "API_ERROR",
            )
        upload_id = m.group(1)
        total_parts = (size + PART_SIZE - 1) // PART_SIZE
        workers = min(MAX_UPLOAD_WORKERS, total_parts)
        done_bytes = 0
        done_lock = threading.Lock()

        def put_part(pn: int):
            offset = (pn - 1) * PART_SIZE
            length = min(PART_SIZE, size - offset)
            with open(path, "rb") as f:
                f.seek(offset)
                data = f.read(length)
            for attempt in range(MAX_PART_RETRIES):
                # 每片独立签名（时间戳/STS 有效期），失败重试重新签名
                u, hd = _sigv4("PUT", base, sts, data,
                               {"partNumber": str(pn), "uploadId": upload_id})
                try:
                    rr = self._oss.put(u, headers=hd, data=data, timeout=(10, 180))
                    etag = (rr.headers.get("ETag") or "").strip('"')
                    if rr.status_code in (200, 201, 204) and etag:
                        if progress:
                            with done_lock:
                                nonlocal done_bytes
                                done_bytes += len(data)
                                progress(done_bytes, size)
                        return pn, etag
                except requests.RequestException:
                    pass
                if attempt < MAX_PART_RETRIES - 1:
                    # 写超时多为网关限流（连接被饿死），指数退避给窗口恢复时间
                    time.sleep(min(20.0, 1.5 * (2 ** attempt)))
            return pn, None

        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = dict(pool.map(put_part, range(1, total_parts + 1)))
        if any(not v for v in results.values()):
            raise ProviderError("迅雷分片上传有分片失败，已重试仍不成功", "API_ERROR")

        xml = "<CompleteMultipartUpload>" + "".join(
            "<Part><PartNumber>%d</PartNumber><ETag>%s</ETag></Part>" % (n, results[n])
            for n in sorted(results)
        ) + "</CompleteMultipartUpload>"
        payload = xml.encode()
        u, hd = _sigv4("POST", base, sts, payload, {"uploadId": upload_id})
        try:
            rr = self._oss.post(u, headers=hd, data=payload, timeout=(10, 180))
        except requests.RequestException as e:
            raise ProviderError(f"迅雷合并分片失败：{e}", "API_ERROR")
        if rr.status_code not in (200, 201, 204):
            raise ProviderError(
                f"迅雷合并分片失败：HTTP {rr.status_code} {(rr.text or '')[:160]}",
                "API_ERROR",
            )

    def upload_file(self, local_path: Path, target_handle: str, remote_name: str,
                    progress: Optional[Callable[[int, int], None]] = None) -> None:
        path = Path(local_path)
        if not path.is_file():
            raise ProviderError(f"本地文件不存在：{path}", "API_ERROR")
        size = path.stat().st_size
        sts = self._create_upload(target_handle or ROOT_HANDLE, remote_name,
                                  size, self._gcid(path, size))
        if sts is None:
            if progress:
                progress(size, size)
            return
        base = self._s3_base(sts)
        if size <= PART_SIZE:
            with open(path, "rb") as f:
                data = f.read()
            self._put_single(base, sts, data, progress)
        else:
            self._put_multipart(base, sts, path, size, progress)

    # ------------------------------------------------------------ 下载
    def _file_detail(self, remote_handle: str) -> dict:
        """GET /files/{id} 取文件详情（含 web_content_link 与 medias 播放链接）。"""
        return self._request("GET", "/files/" + quote(str(remote_handle), safe=""),
                             params={"space": ""})

    def _link(self, remote_handle: str) -> tuple[str, int]:
        j = self._file_detail(remote_handle)
        url = j.get("web_content_link") or ""
        if not url:
            raise ProviderError("迅雷网盘未返回下载直链", "API_ERROR")
        try:
            size = int(j.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        return url, size

    def _multi_links(self, remote_handle: str, want: int = 4,
                     budget: int = 8) -> tuple[list, int]:
        """连续取多条直链。迅雷每次取链都会在多个 CDN 节点间轮换，且单节点
        抖动严重（约半数连接握手即失败），多链路 + 分段轮询分发是稳定拿到
        聚合速度的关键。返回 (去重直链列表, 文件大小)。"""
        urls = []
        size = 0
        for _ in range(budget):
            try:
                url, sz = self._link(remote_handle)
            except ProviderError:
                break
            size = size or sz
            if url not in urls:
                urls.append(url)
            if len(urls) >= want:
                break
        return urls, size

    def _download_plain(self, urls: list, path: Path, size: int,
                        progress: Optional[Callable[[int, int], None]]) -> bool:
        """小文件单连接流式下载（直链与代理/直连会话轮换重试）。"""
        for url in urls:
            for sess in (self._dl, self._dl_noproxy):
                try:
                    with sess.get(url, headers={"User-Agent": DOWNLOAD_UA,
                                                "Referer": "https://pan.xunlei.com/"},
                                  stream=True, timeout=(6, 60)) as r:
                        if r.status_code not in (200, 206):
                            continue
                        total = int(r.headers.get("Content-Length") or 0) or size
                        done = 0
                        path.parent.mkdir(parents=True, exist_ok=True)
                        with open(path, "wb") as f:
                            for chunk in r.iter_content(512 * 1024):
                                if chunk:
                                    f.write(chunk)
                                    done += len(chunk)
                                    if progress:
                                        progress(done, total or done)
                        if done == size if size else done > 0:
                            return True
                except (requests.RequestException, OSError):
                    continue
        return False

    def _download_parallel(self, urls: list, path: Path, size: int,
                           progress: Optional[Callable[[int, int], None]]) -> bool:
        """多直链并发分段下载：文件切成 1~8MB 段、8 连接并发；每段独立断点
        续取，连接被掐断后换直链/换代理路径重连。所有段完成即成功。
        返回 False 表示需要退化（如服务端忽略 Range）或整轮重试。"""
        if size <= 0:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"")
                return True
            except OSError:
                return False
        # 段大小按并发数自适应：目标切成约 DOWNLOAD_WORKERS 段，粒度对齐 64KB，
        # 上限 8MB（大文件分段重连的代价可控，小文件也能吃满并发）
        chunk = (size + DOWNLOAD_WORKERS - 1) // DOWNLOAD_WORKERS
        chunk = max(DOWNLOAD_CHUNK_SIZE, (chunk + 65535) // 65536 * 65536)
        chunk = min(DOWNLOAD_MAX_CHUNK, chunk)
        segs = []
        for i in range((size + chunk - 1) // chunk):
            a = i * chunk
            segs.append((a, min(size - 1, a + chunk - 1)))
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "wb") as f:
                f.truncate(size)
        except OSError:
            return False
        done = 0
        done_lock = threading.Lock()
        max_tries = DOWNLOAD_ATTEMPTS * max(1, len(urls))

        def run_segment(seg):
            nonlocal done
            a, b = seg
            pos = a
            tries = 0
            while pos <= b:
                if tries >= max_tries:
                    return False
                url = urls[tries % len(urls)]
                sess = self._dl if tries % 2 == 0 else self._dl_noproxy
                try:
                    r = sess.get(url, headers={
                        "User-Agent": DOWNLOAD_UA,
                        "Referer": "https://pan.xunlei.com/",
                        "Range": "bytes=%d-%d" % (pos, b),
                    }, stream=True, timeout=(6, 60))
                except requests.RequestException:
                    tries += 1
                    time.sleep(0.2 * (tries % 3 + 1))
                    continue
                with r:
                    if r.status_code != 206:
                        r.close()
                        tries += 1
                        continue
                    wrote = 0
                    try:
                        with open(path, "r+b") as f:
                            f.seek(pos)
                            for piece in r.iter_content(256 * 1024):
                                f.write(piece)
                                wrote += len(piece)
                                with done_lock:
                                    done += len(piece)
                                if progress:
                                    with done_lock:
                                        progress(done, size)
                    except (requests.RequestException, OSError):
                        pass  # 连接被掐断：保留已写部分，换链从断点续取
                    pos += wrote
                    if wrote == 0:
                        tries += 1
                        time.sleep(0.2)
            return True

        workers = min(DOWNLOAD_WORKERS, len(segs))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            ok = all(pool.map(run_segment, segs))
        if not ok:
            return False
        try:
            return path.stat().st_size == size
        except OSError:
            return False

    def download_file(self, remote_handle: str, local_path,
                      progress: Optional[Callable[[int, int], None]] = None) -> None:
        path = Path(local_path)
        last_err = ""
        for _round in range(MAX_DOWNLOAD_ROUNDS):
            # 直链带时效且每次取链轮换 CDN 节点：每轮都重新取一组直链，
            # 用好节点替换抖动节点
            try:
                urls, size = self._multi_links(remote_handle, want=4)
            except ProviderError as e:
                last_err = e.message
                break
            if not urls:
                last_err = "未取到下载直链"
                continue
            if size >= DOWNLOAD_SPLIT_THRESHOLD and \
                    self._download_parallel(urls, path, size, progress):
                return
            if self._download_plain(urls, path, size, progress):
                return
            last_err = "下载直链请求失败"
            time.sleep(0.5)
        raise ProviderError(f"迅雷网盘下载失败：{last_err or '未知错误'}", "API_ERROR")

    def download_links(self, remote_handle: str) -> list[dict]:
        """播放器云盘流代理用：优先 medias[].link.url 官方「视频播放」直链。

        实测 /files/{id} 返回 medias 数组，其 link.url 是迅雷官方在线播放通道
        （OpenList Thunder 驱动 UseVideoUrl 即取该字段）：官方对非会员的
        web_content_link 下载直链按单连接限速（约 20KB/s），而播放通道不限速，
        把下载直链直接喂给 <video> 会因首段迟迟不到而表现为「无法播放」。
        因此播放优先取 medias 链接，web_content_link 仅作兜底候选。
        """
        try:
            j = self._file_detail(remote_handle)
        except ProviderError:
            j = {}
        urls: list[str] = []
        for m in (j.get("medias") or []):
            if not isinstance(m, dict):
                continue
            lk = m.get("link") or {}
            u = lk.get("url") if isinstance(lk, dict) else None
            if u and u not in urls:
                urls.append(u)
        # links 字典里也可能含播放直链，做防御式解析（字段结构随服务端版本变化）
        lks = j.get("links")
        if isinstance(lks, dict):
            for v in lks.values():
                u = (v or {}).get("url") if isinstance(v, dict) else (v if isinstance(v, str) else None)
                if u and str(u).startswith("http") and u not in urls:
                    urls.append(u)
        wcl = j.get("web_content_link") or ""
        if wcl and wcl not in urls:
            urls.append(wcl)
        if not urls:
            # 详情接口异常时退回多 CDN 取链，保证至少有一条可用线路
            urls, _ = self._multi_links(remote_handle, want=3, budget=6)
        if not urls:
            raise ProviderError("迅雷网盘未返回播放直链", "API_ERROR")
        headers = {"User-Agent": DOWNLOAD_UA, "Referer": "https://pan.xunlei.com/"}
        return [{"url": u, "headers": dict(headers)} for u in urls[:6]]
