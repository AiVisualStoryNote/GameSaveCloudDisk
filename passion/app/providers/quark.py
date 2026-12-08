"""夸克网盘适配器：网页版 Cookie + drive-pc REST + 阿里云 OSS 分片直传。

上传流程逐字符对照 OpenList drivers/quark_uc（meta.go/util.go/driver.go）移植，
签名算法按夸克 Windows 客户端 7.5.4 createUploadHeader 逆向修正。

v1.14.0 上传加速与可靠性改造（详见 .versions/1.14.0.json）：
  ① x-oss-hash-ctx 的 SHA1 中间状态改由便携运行时自带 libcrypto（C 级）计算，
     替换原先 O(n²) 的纯 Python 实现（实测 4MB 38.9s → 0.0016s，状态逐值一致）；
  ② 单片文件完全跳过 SHA1 状态计算（原本算了一个永远用不到的状态）；
  ③ 一次顺序读同时产出秒传指纹与全部分片 hash 上下文，少读一遍全文件；
  ④ 上传链路内部接口使用独立短节流，不再与普通 API 共用 1s 全局节流；
  ⑤ 授权预取流水线（领先 1~2 片签名）与 OSS PUT 重叠，分片仍严格保序；
  ⑥ OSS 专用会话（不带 Cookie、连接池扩大）、分级超时、每片重签授权重试。

注意：多分片文件**必须顺序上传**——x-oss-hash-ctx 由服务端按分片序校验，
社区实测并行上传分片会导致失败（Kuake CLI v1.3.8 修复记录），故不做分片并发。
"""
import base64
import ctypes
import hashlib
import html
import json
import mimetypes
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from email.utils import formatdate
from pathlib import Path
from typing import Callable, Optional

import requests
from requests.adapters import HTTPAdapter

from .base import CloudProvider, ProviderError

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "quark-cloud-drive/2.5.20 Chrome/100.0.4896.160 Electron/18.3.5.4-b478491100 "
    "Safari/537.36 Channel/pckk_other_ch"
)
REFERER = "https://pan.quark.cn"
API = "https://drive-pc.quark.cn/1/clouddrive"
ROOT_FID = "0"
MIN_INTERVAL = 1.0          # 普通 API（列目录/建目录/删除/容量/搜索）风控节流：保持 1s
UPLOAD_INTERVAL = 0.05      # 上传链路内部接口（pre/hash/auth/finish/task）短节流
OSS_CONNECT_TIMEOUT = 10    # OSS 连接超时（秒）
OSS_READ_TIMEOUT = 180      # OSS 单分片读超时（秒），避免卡死 10 分钟
MAX_PART_RETRIES = 4        # 单分片最大尝试次数
AUTH_PREFETCH = 2           # 授权预取领先片数（分片仍严格按序 PUT）

_EXPIRE_CODES = {32003, 31001, 41003, 40003}
_MASK32 = 0xFFFFFFFF


# ---------------------------------------------------------------------------
# SHA1 中间状态（x-oss-hash-ctx）
# ---------------------------------------------------------------------------
def _hash_ctx_b64(h: list[int], byte_offset: int) -> str:
    """把 SHA1 的 5 个 uint32 中间状态序列化为夸克客户端的 x-oss-hash-ctx。

    字段顺序/命名/分隔符与旧实现逐字符一致，签名 auth_meta 依赖此值，不可变动。
    """
    bits = byte_offset * 8
    payload = json.dumps(
        {
            "hash_type": "sha1",
            "h0": str(h[0]),
            "h1": str(h[1]),
            "h2": str(h[2]),
            "h3": str(h[3]),
            "h4": str(h[4]),
            "Nl": str(bits & _MASK32),
            "Nh": str((bits >> 32) & _MASK32),
            "data": "",
            "num": "0",
        },
        separators=(",", ":"),
    )
    return base64.b64encode(payload.encode()).decode()


class _PySha1Stream:
    """纯 Python SHA1 增量状态（降级用）。

    对照原实现修复了 O(n²) 瓶颈：原 update 每压缩一块就做一次
    self._buffer = self._buffer[64:]，16MB 分片会累计复制约 2TB 内存。
    本实现用 memoryview 按块推进，只在末尾切一次，总复制量 O(n)。
    """

    _MASK = 0xFFFFFFFF

    def __init__(self):
        self._h = [0x67452301, 0xEFCDAB89, 0x98BADCFE, 0x10325476, 0xC3D2E1F0]
        self._count = 0
        self._buffer = b""

    def update(self, data: bytes):
        if not data:
            return
        buf = self._buffer + data
        self._count += len(data)
        n = len(buf) & ~63
        mv = memoryview(buf)
        for i in range(0, n, 64):
            self._compress(mv[i : i + 64].tobytes())
        self._buffer = mv[n:].tobytes()

    @staticmethod
    def _left_rotate(n, b):
        return ((n << b) | (n >> (32 - b))) & _PySha1Stream._MASK

    def _compress(self, chunk: bytes):
        w = [int.from_bytes(chunk[i : i + 4], "big") for i in range(0, 64, 4)]
        for i in range(16, 80):
            w.append(self._left_rotate(w[i - 3] ^ w[i - 8] ^ w[i - 14] ^ w[i - 16], 1))
        a, b, c, d, e = self._h
        for i in range(80):
            if i < 20:
                f = (b & c) | (~b & d)
                k = 0x5A827999
            elif i < 40:
                f = b ^ c ^ d
                k = 0x6ED9EBA1
            elif i < 60:
                f = (b & c) | (b & d) | (c & d)
                k = 0x8F1BBCDC
            else:
                f = b ^ c ^ d
                k = 0xCA62C1D6
            tmp = (self._left_rotate(a, 5) + f + e + k + w[i]) & self._MASK
            e, d, c, b, a = d, c, self._left_rotate(b, 30), a, tmp
        self._h = [(v + n) & self._MASK for v, n in zip(self._h, (a, b, c, d, e))]

    def state(self) -> list[int]:
        return list(self._h)

    def ctx_b64(self, byte_offset: int) -> str:
        return _hash_ctx_b64(self._h, byte_offset)


class _SHA_CTX(ctypes.Structure):
    """OpenSSL 低级 SHA_CTX（SHA_LONG 在 Windows x64 为 4 字节 uint32）。

    typedef struct SHA1state_st {
        SHA_LONG h0,h1,h2,h3,h4;
        SHA_LONG Nl,Nh;
        SHA_LONG data[SHA_LBLOCK];   // 16
        unsigned int num;
    } SHA_CTX;
    """

    _fields_ = (
        [(f"h{i}", ctypes.c_uint32) for i in range(5)]
        + [("Nl", ctypes.c_uint32), ("Nh", ctypes.c_uint32)]
        + [("data", ctypes.c_uint32 * 16), ("num", ctypes.c_uint32)]
    )


def _load_libcrypto():
    """从便携 Python 目录加载自带的 libcrypto（不依赖系统环境）。"""
    dirs = []
    for base in (Path(sys.prefix), Path(sys.executable).parent):
        dirs.extend([base, base / "DLLs"])
    names = (
        "libcrypto-3.dll",
        "libcrypto-3-x64.dll",
        "libcrypto-1_1.dll",
        "libcrypto-1_1-x64.dll",
        "libeay32.dll",
    )
    seen = set()
    for d in dirs:
        for name in names:
            p = d / name
            key = str(p).lower()
            if key in seen or not p.is_file():
                continue
            seen.add(key)
            try:
                return ctypes.CDLL(str(p))
            except OSError:
                continue
    for d in dirs:
        try:
            for p in sorted(d.glob("libcrypto*.dll")):
                key = str(p).lower()
                if key in seen:
                    continue
                seen.add(key)
                try:
                    return ctypes.CDLL(str(p))
                except OSError:
                    continue
        except OSError:
            continue
    return None


class _FastSha1Stream:
    """C 级 SHA1 增量状态：直接读取 OpenSSL SHA_CTX 的 h0..h4。

    hashlib 只暴露最终 digest（含 padding），拿不到中途状态；而 x-oss-hash-ctx
    需要「已处理若干完整 64 字节块后」的压缩状态。OpenSSL 低级 SHA1_* 接口
    允许一次 Update 整个分片后直接读该状态，实测约 2500 MB/s。
    """

    _checked = False
    _ok = False
    _lib = None

    @classmethod
    def available(cls) -> bool:
        if cls._checked:
            return cls._ok
        cls._checked = True
        cls._ok = False
        try:
            lib = _load_libcrypto()
            if lib is None:
                return False
            init = lib.SHA1_Init
            upd = lib.SHA1_Update
            init.argtypes = [ctypes.POINTER(_SHA_CTX)]
            init.restype = ctypes.c_int
            upd.argtypes = [ctypes.POINTER(_SHA_CTX), ctypes.c_char_p, ctypes.c_size_t]
            upd.restype = ctypes.c_int

            # 自检：结构体布局/字节序必须与纯 Python 实现逐值一致，
            # 否则签名会全错。覆盖非 64 倍数长度与多次跨块 update。
            ref = b"GameSaveCloudDisk-Sha1Ctx-SelfCheck-2026" * 40 + b"tail"
            c = _SHA_CTX()
            if init(ctypes.byref(c)) != 1:
                return False
            if upd(ctypes.byref(c), ref, len(ref)) != 1:
                return False
            py = _PySha1Stream()
            py.update(ref)
            if [getattr(c, f"h{i}") for i in range(5)] != py.state():
                return False
            c2 = _SHA_CTX()
            init(ctypes.byref(c2))
            py2 = _PySha1Stream()
            for piece in (b"a" * 100, b"b" * 63, b"c" * 1024, b"d" * 7):
                if upd(ctypes.byref(c2), piece, len(piece)) != 1:
                    return False
                py2.update(piece)
            if [getattr(c2, f"h{i}") for i in range(5)] != py2.state():
                return False
            cls._lib = lib
            cls._ok = True
        except Exception:
            cls._ok = False
        return cls._ok

    def __init__(self):
        if not _FastSha1Stream.available():
            raise RuntimeError("libcrypto SHA1 状态引擎不可用")
        self._lib = _FastSha1Stream._lib
        self._ctx = _SHA_CTX()
        if self._lib.SHA1_Init(ctypes.byref(self._ctx)) != 1:
            raise RuntimeError("SHA1_Init 失败")
        self._count = 0

    def update(self, data: bytes):
        if not data:
            return
        if self._lib.SHA1_Update(ctypes.byref(self._ctx), data, len(data)) != 1:
            raise RuntimeError("SHA1_Update 失败")
        self._count += len(data)

    def state(self) -> list[int]:
        return [getattr(self._ctx, f"h{i}") for i in range(5)]

    def ctx_b64(self, byte_offset: int) -> str:
        return _hash_ctx_b64(self.state(), byte_offset)


def _new_sha1_stream():
    """优先 C 引擎；任何异常自动降级到修复过 O(n²) 的纯 Python 实现。"""
    try:
        if _FastSha1Stream.available():
            return _FastSha1Stream()
    except Exception:
        pass
    return _PySha1Stream()


class QuarkProvider(CloudProvider):
    cloud = "quark"
    cloud_name = "夸克网盘"
    capabilities = {"search": "server", "download": True, "capacity": True}

    def __init__(self, record: dict, on_cookie_refresh: Optional[Callable] = None):
        super().__init__(record, on_cookie_refresh)
        raw = record.get("raw", "")
        if "__puus" not in raw and "__pus" not in raw:
            raise ProviderError(
                "夸克网盘 Cookie 缺少 __pus/__puus 关键字段，无法调用接口", "NEED_CREDENTIAL"
            )
        self._cookie = raw
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": UA, "Referer": REFERER, "Accept": "application/json, text/plain, */*"})
        self._throttle_lock = threading.Lock()
        self._last_ts = 0.0
        # 上传链路独立节流器：不与普通 API 的 1s 风控节流互相拖慢
        self._fast_lock = threading.Lock()
        self._fast_ts = 0.0
        # 本机时钟与夸克服务器的偏移（秒）：OSS 签名时间必须与服务器一致，
        # 否则 /file/upload/auth 报"返回时间不一致异常"（系统时钟不准的机器必需）
        self._srv_offset = 0.0
        # OSS 直传专用会话：不带夸克 Cookie、不共享 API 连接池，长连接复用
        self._oss_s = requests.Session()
        self._oss_s.headers.update({"User-Agent": UA})
        _adapter = HTTPAdapter(pool_connections=4, pool_maxsize=8, max_retries=0)
        self._oss_s.mount("https://", _adapter)
        self._oss_s.mount("http://", _adapter)

    # ---------- 基础请求 ----------
    def _throttle(self):
        with self._throttle_lock:
            wait = MIN_INTERVAL - (time.time() - self._last_ts)
            if wait > 0:
                time.sleep(wait)
            self._last_ts = time.time()

    def _fast_throttle(self):
        with self._fast_lock:
            wait = UPLOAD_INTERVAL - (time.time() - self._fast_ts)
            if wait > 0:
                time.sleep(wait)
            self._fast_ts = time.time()

    def _request(
        self,
        method: str,
        path: str,
        params: Optional[dict] = None,
        body: Optional[dict] = None,
        fast: bool = False,
    ) -> dict:
        """fast=True 用于上传链路内部接口：客户端本身连续高频调用这些接口，
        沿用 1s 全局节流会让每个文件白白多等 6+N 秒，且与风控无关。"""
        if fast:
            self._fast_throttle()
        else:
            self._throttle()
        p = {"pr": "ucpro", "fr": "pc"}
        if params:
            p.update(params)
        r = self.s.request(
            method,
            API + path,
            params=p,
            json=body,
            headers={"Cookie": self._cookie},
            timeout=60,
        )
        # 从响应 Date 头采样服务器时钟，校正本机偏移（仅偏差 > 60s 时生效）
        try:
            from email.utils import parsedate_to_datetime

            date_hdr = r.headers.get("Date")
            if date_hdr:
                import datetime as _dt

                srv = parsedate_to_datetime(date_hdr)
                offset = (srv - _dt.datetime.now(_dt.timezone.utc)).total_seconds()
                if abs(offset) > 60:
                    self._srv_offset = offset
        except Exception:
            pass
        # __puus 滚动续期：从 Set-Cookie 捕获并回写
        puus = r.cookies.get("__puus")
        if puus and self.on_cookie_refresh:
            try:
                self.on_cookie_refresh("__puus", puus)
                self._cookie = self._replace_cookie("__puus", puus)
            except Exception:
                pass
        try:
            j = r.json()
        except Exception:
            raise ProviderError(f"夸克网盘返回非 JSON（HTTP {r.status_code}）", "API_ERROR")
        code = j.get("code")
        status = j.get("status", r.status_code)
        if code != 0 or status >= 400:
            msg = j.get("message") or f"HTTP {r.status_code}"
            if code in _EXPIRE_CODES or "login" in str(msg).lower() or status in (401, 403):
                raise ProviderError(f"夸克网盘凭据失效（code={code}）：{msg}", "CREDENTIAL_EXPIRED")
            raise ProviderError(f"夸克网盘接口错误（code={code}）：{msg}", "API_ERROR")
        return j

    def _replace_cookie(self, name: str, value: str) -> str:
        parts = [p.strip() for p in self._cookie.split(";") if p.strip()]
        out = []
        replaced = False
        for p in parts:
            k, _, _ = p.partition("=")
            if k.strip() == name:
                out.append(f"{name}={value}")
                replaced = True
            else:
                out.append(p)
        if not replaced:
            out.append(f"{name}={value}")
        return "; ".join(out)

    # ---------- 能力实现 ----------
    def test(self) -> dict:
        self.account_info()
        return {"ok": True, "cloud": self.cloud}

    def account_info(self) -> dict:
        j = self._request("GET", "/member", {"fetch_subscribe": "false", "_ch": "home", "fetch_identity": "false"})
        d = j.get("data") or {}
        return {
            "name": d.get("nickname"),
            "total": d.get("total_capacity", 0),
            "used": d.get("use_capacity", 0),
            "cloud": self.cloud,
        }

    def list_dir(self, handle: str, fast: bool = False) -> list[dict]:
        """列目录；fast=True 走上传链路短节流，用于「新建后等索引可见」的轮询。"""
        fid = handle or ROOT_FID
        nodes = []
        page = 1
        size = 100
        while True:
            j = self._request(
                "GET",
                "/file/sort",
                {
                    "pdir_fid": fid,
                    "_page": page,
                    "_size": size,
                    "_fetch_total": 1,
                    "fetch_all_file": 1,
                    "fetch_risk_file_name": 1,
                    "_sort": "file_type:asc,file_name:asc",
                },
                fast=fast,
            )
            d = j.get("data") or {}
            items = d.get("list") or []
            for it in items:
                nodes.append(
                    {
                        "id": it.get("fid"),
                        "name": html.unescape(it.get("file_name", "")),
                        "is_dir": bool(it.get("dir")) or it.get("file_type") == "folder",
                        "size": it.get("size", 0),
                        "mtime": it.get("updated_at", 0),
                    }
                )
            meta = j.get("metadata") or {}
            total = meta.get("_total") or meta.get("total") or 0
            if page * size >= total or not items:
                break
            page += 1
        return nodes

    def mkdir(self, parent_handle: str, name: str) -> str:
        fid = parent_handle or ROOT_FID
        try:
            j = self._request("POST", "/file", body={"pdir_fid": fid, "file_name": name, "dir_path": "", "dir_init_lock": False})
            return (j.get("data") or {}).get("fid") or ""
        except ProviderError as e:
            # 同名冲突：视为已存在，返回现有目录 fid
            if "file is doloading" in e.message or "同名冲突" in e.message:
                for n in self.list_dir(fid):
                    if n["name"] == name and n["is_dir"]:
                        return n["id"]
                raise
            raise

    def wait_dir_visible(self, parent_handle: str, name: str, fallback_fid: str = "") -> str:
        """等待新建文件夹出现在 /file/sort 列表里（夸克「写-索引分离」）。

        夸克 POST /file 创建文件夹会立刻返回 fid，但后台索引异步落盘，紧接着
        调用 /file/sort 往往还查不到该目录——这正是「新建后自动刷新列表看不到、
        必须再手动点一次刷新」的原因。由「新建文件夹」接口在返回前轮询确认索引
        可见，前端随后的一次刷新即可显示新文件夹。用短节流避免每次轮询空等 1 秒。
        """
        fid = parent_handle or ROOT_FID
        for i in range(12):
            try:
                for n in self.list_dir(fid, fast=True):
                    if n["name"] == name and n["is_dir"]:
                        return str(n["id"])
            except ProviderError:
                pass
            if i < 11:
                time.sleep(0.35)
        return fallback_fid

    def delete_same_names(self, target_handle: str, names: list[str]) -> list[str]:
        """三重约束 + 异步任务确认。"""
        fid = target_handle or ROOT_FID
        if not names:
            return []
        nodes = self.list_dir(fid)
        fids = [n["id"] for n in nodes if n["name"] in names]
        deleted = [n["name"] for n in nodes if n["name"] in names]
        if not fids:
            return []
        j = self._request("POST", "/file/delete", body={"action_type": 1, "exclude_fids": [], "filelist": fids})
        task_id = (j.get("data") or {}).get("task_id")
        if not task_id:
            raise ProviderError("夸克删除任务未返回 task_id", "API_ERROR")
        # 轮询任务确认（失败即中止以保证覆盖安全）；任务查询属上传链路内部调用，
        # 用短节流 + 0.4s 间隔，避免旧的「sleep 1s + 全局节流 1s」每轮空等 2 秒
        for i in range(10):
            time.sleep(0.4)
            t = self._request("GET", "/task", {"task_id": task_id, "retry_index": i}, fast=True)
            status = (t.get("data") or {}).get("status")
            if status == 2:
                return deleted
            if status == 3:
                raise ProviderError("夸克网盘删除任务失败", "API_ERROR")
        raise ProviderError("夸克网盘删除任务确认超时，已中止上传", "API_ERROR")

    def delete_dir(self, handle: str) -> None:
        """删除网盘节点（文件或文件夹，文件夹含其全部内容，移入回收站）；拒绝删除网盘根目录。

        /file/delete 的 filelist 接受文件 fid 与文件夹 fid（可混删），
        因此同一实现天然支持删除文件。
        """
        fid = handle or ROOT_FID
        if fid == ROOT_FID:
            raise ProviderError("不能删除网盘根目录", "API_ERROR")
        j = self._request("POST", "/file/delete", body={"action_type": 1, "exclude_fids": [], "filelist": [fid]})
        task_id = (j.get("data") or {}).get("task_id")
        if not task_id:
            raise ProviderError("夸克删除任务未返回 task_id", "API_ERROR")
        # 轮询任务确认（最多 10 秒），确保删除真正落盘后再返回
        for i in range(10):
            time.sleep(0.4)
            t = self._request("GET", "/task", {"task_id": task_id, "retry_index": i}, fast=True)
            status = (t.get("data") or {}).get("status")
            if status == 2:
                return
            if status == 3:
                raise ProviderError("夸克网盘删除任务失败", "API_ERROR")
        raise ProviderError("夸克网盘删除任务确认超时", "API_ERROR")

    # ---------- 分享转存（v1.37.0）----------
    # 依据 quark_auto_save / OpenList / 官方分享页协议与 2026-12 匿名实测：
    #   share/sharepage/token(pwd_id+passcode→stoken) → share/sharepage/detail
    #   → share/sharepage/save(fid_list + fid_token_list + to_pdir_fid) → task(status=2)
    def share_items(self, share_url: str, pwd: str):
        import re
        from urllib.parse import parse_qs, urlparse

        from .base import ShareItem, ShareSnapshot

        m = re.search(r"/s/([0-9A-Za-z]+)", share_url or "")
        if not m:
            raise ProviderError("夸克分享链接格式不正确", "API_ERROR")
        pwd_id = m.group(1)
        passcode = (pwd or "").strip()
        if not passcode:
            passcode = (parse_qs(urlparse(share_url).query).get("pwd") or [""])[0]

        # 1) 校验提取码并取 stoken（同时验证分享是否仍有效）
        j = self._request("POST", "/share/sharepage/token",
                          {"pr": "ucpro", "fr": "pc"},
                          {"pwd_id": pwd_id, "passcode": passcode})
        stoken = (j.get("data") or {}).get("stoken") or ""
        if not stoken:
            raise ProviderError("夸克分享未返回 stoken（链接或提取码可能已失效）", "API_ERROR")

        owner_flags = {"is_owner": 0}

        def detail(pdir_fid: str) -> list:
            r = self._request("GET", "/share/sharepage/detail", {
                "pwd_id": pwd_id, "stoken": stoken, "pdir_fid": pdir_fid,
                "force": "0", "_page": 1, "_size": 50,
                "_fetch_banner": "0", "_fetch_share": "1", "_fetch_total": "1",
                "_sort": "file_type:asc,updated_at:desc", "ver": "2",
            })
            d = r.get("data") or {}
            # v1.54.0：当前登录账号就是分享者本人时，夸克在 data / data.share
            # 返回 is_owner=1（文件本来就是自己的，无需也不能转存）。
            if pdir_fid == ROOT_FID:
                v = d.get("is_owner")
                if v in (None, ""):
                    v = (d.get("share") or {}).get("is_owner")
                owner_flags["is_owner"] = v or 0
            return d.get("list") or []

        # 2) 分享根目录：唯一的顶层文件夹
        lst = detail(ROOT_FID)
        top = next((x for x in lst if x.get("dir")), None)
        if not top or not top.get("fid"):
            raise ProviderError("夸克分享链接中没有找到顶层文件夹", "API_ERROR")
        folder = ShareItem(
            id=str(top["fid"]), name=html.unescape(top.get("file_name") or ""),
            is_dir=True, token=str(top.get("share_fid_token") or ""), parent=ROOT_FID,
        )

        # 3) 分享子目录：只读 README 类文件（用于「已存在同名目录」的更新场景）
        readmes: list = []
        for x in detail(folder.id):
            name = html.unescape(x.get("file_name") or "")
            if not x.get("dir") and name.lower().startswith("readme"):
                readmes.append(ShareItem(
                    id=str(x.get("fid") or ""), name=name,
                    token=str(x.get("share_fid_token") or ""),
                    parent=folder.id, ancestors=[folder.id],
                ))
        return ShareSnapshot(folder_name=folder.name, folder=folder, readmes=readmes,
                             context={"pwd_id": pwd_id, "stoken": stoken,
                                      "is_owner": owner_flags["is_owner"]})

    # ---------- 开发者同账号直取（v1.54.0）----------
    def share_owner_is_self(self, snapshot) -> bool:
        """夸克：/share/sharepage/detail 的 data.is_owner == 1 即当前账号是分享者本人。"""
        try:
            return int((snapshot.context or {}).get("is_owner") or 0) == 1
        except (TypeError, ValueError):
            return False

    def resolve_dir_path(self, path: str) -> str:
        """夸克 handle 是 fid：从根目录逐级按名称解析开发者目录。"""
        cur = ROOT_FID
        for part in [p for p in str(path or "").split("/") if p]:
            hit = next((n for n in self.list_dir(cur) if n["name"] == part and n["is_dir"]), None)
            if not hit:
                raise ProviderError(f"夸克网盘目录不存在：{path}", "NOT_FOUND")
            cur = hit["id"]
        return cur

    def share_children(self, snapshot, item) -> list:
        """列出分享内某目录的完整子项（v1.49.0 自动更新定位版本 ZIP 用）。"""
        from .base import ShareItem

        ctx = snapshot.context
        r = self._request("GET", "/share/sharepage/detail", {
            "pwd_id": ctx.get("pwd_id", ""), "stoken": ctx.get("stoken", ""),
            "pdir_fid": item.id, "force": "0", "_page": 1, "_size": 100,
            "_fetch_banner": "0", "_fetch_share": "1", "_fetch_total": "1",
            "_sort": "file_type:asc,updated_at:desc", "ver": "2",
        })
        out = []
        for x in (r.get("data") or {}).get("list") or []:
            out.append(ShareItem(
                id=str(x.get("fid") or ""),
                name=html.unescape(x.get("file_name") or ""),
                is_dir=bool(x.get("dir")),
                token=str(x.get("share_fid_token") or ""),
                parent=item.id, ancestors=[item.id],
            ))
        return out

    def transfer_items(self, items: list, target_handle: str, snapshot) -> None:
        ctx = snapshot.context
        if not items:
            raise ProviderError("夸克分享转存清单为空", "API_ERROR")
        pdir_fid = items[0].parent or ROOT_FID
        j = self._request("POST", "/share/sharepage/save", {
            "pr": "ucpro", "fr": "pc", "uc_param_str": "", "app": "clouddrive",
            "__dt": int(time.time() * 1000), "__t": time.time(),
        }, {
            "fid_list": [it.id for it in items],
            "fid_token_list": [it.token for it in items],
            "to_pdir_fid": target_handle or ROOT_FID,
            "pwd_id": ctx.get("pwd_id", ""), "stoken": ctx.get("stoken", ""),
            "pdir_fid": pdir_fid, "scene": "link",
        })
        task_id = (j.get("data") or {}).get("task_id")
        if not task_id:
            raise ProviderError("夸克转存任务未返回 task_id", "API_ERROR")
        # 必须确认异步任务真正完成（status=2）后才算成功
        for i in range(24):
            time.sleep(0.5)
            t = self._request("GET", "/task", {"task_id": task_id, "retry_index": i}, fast=True)
            status = (t.get("data") or {}).get("status")
            if status == 2:
                return
            if status == 3:
                raise ProviderError("夸克网盘转存任务失败", "API_ERROR")
        raise ProviderError("夸克网盘转存任务确认超时", "API_ERROR")

    def _oss_time(self) -> str:
        return formatdate(time.time() + self._srv_offset, usegmt=True)

    def _sign(
        self,
        method: str,
        query: str,
        extra_xoss: dict,
        *,
        task_id: str,
        auth_info,
        bucket: str,
        obj_key: str,
        content_md5: str = "",
        content_type: str = "",
    ):
        """构造 auth_meta 并请求 /file/upload/auth，返回 (auth_key, t, xoss_headers)。

        对齐夸克客户端 7.5.4 createUploadHeader：
        行1=METHOD大写、行2=content-md5、行3=content-type、行4=GMT时间值、
        之后=x-oss-* 头按 key 排序 "k:v"、末行=/{bucket}/{obj_key}?{query}
        """
        t = self._oss_time()
        xoss = {"x-oss-date": t, "x-oss-user-agent": UA}
        xoss.update(extra_xoss)
        lines = [method.upper(), content_md5, content_type, t]
        lines.extend(f"{k}:{v}" for k, v in sorted(xoss.items()))
        lines.append(f"/{bucket}/{obj_key}{query}")
        auth_meta = "\n".join(lines)
        auth = self._request(
            "POST",
            "/file/upload/auth",
            body={"auth_info": auth_info, "auth_meta": auth_meta, "task_id": task_id},
            fast=True,
        )
        auth_key = (auth.get("data") or {}).get("auth_key") or (auth.get("data") or {}).get("authKey")
        if not auth_key:
            raise ProviderError("分片授权未返回 auth_key", "API_ERROR")
        return auth_key, t, xoss

    def _put_part(
        self,
        oss_url: str,
        chunk: bytes,
        auth_key: str,
        xoss: dict,
        mime: str,
        part_number: int,
        resign: Callable[[int], tuple],
    ) -> str:
        """上传单个分片并返回 ETag；每次重试都重新签授权（避免复用失效 auth_key）。"""
        last_err: Exception | None = None
        for attempt in range(MAX_PART_RETRIES):
            headers = {"Authorization": auth_key, **xoss}
            if part_number > 1:
                headers["Content-Type"] = mime
            try:
                r = self._oss_s.put(
                    oss_url,
                    data=chunk,
                    headers=headers,
                    timeout=(OSS_CONNECT_TIMEOUT, OSS_READ_TIMEOUT),
                )
                if r.status_code == 200:
                    etag = r.headers.get("Etag") or r.headers.get("ETag") or ""
                    if not etag:
                        raise RuntimeError(f"OSS 分片 {part_number} 未返回 ETag")
                    return etag
                raise RuntimeError(
                    f"OSS 分片 {part_number} 返回 HTTP {r.status_code}：{r.text[:200]}"
                )
            except Exception as e:
                last_err = e
                if attempt >= MAX_PART_RETRIES - 1:
                    break
                time.sleep(min(8.0, 1.0 * (2**attempt)))  # 1s / 2s / 4s 指数退避
                try:
                    auth_key, _t, xoss = resign(part_number)
                except Exception:
                    pass  # 重签失败仍用原授权再试一次
        raise ProviderError(
            f"OSS 分片 {part_number} 上传失败（重试 {MAX_PART_RETRIES} 次）：{last_err}", "API_ERROR"
        )

    def upload_file(
        self,
        local_path: Path,
        target_handle: str,
        remote_name: str,
        progress: Optional[Callable[[int, int], None]] = None,
    ) -> None:
        target = target_handle or ROOT_FID
        size = local_path.stat().st_size
        mime = mimetypes.guess_type(local_path.name)[0] or "application/octet-stream"
        now_ms = int(time.time() * 1000)

        # 1. 预上传
        pre = self._request(
            "POST",
            "/file/upload/pre",
            body={
                "ccp_hash_update": True,
                "dir_name": "",
                "file_name": remote_name,
                "format_type": mime,
                "l_created_at": int(os.path.getctime(local_path) * 1000) or now_ms,
                "l_updated_at": int(os.path.getmtime(local_path) * 1000) or now_ms,
                "pdir_fid": target,
                "size": size,
            },
            fast=True,
        )
        data = pre.get("data") or {}
        task_id = data.get("task_id")
        bucket = data.get("bucket")
        obj_key = data.get("obj_key")
        upload_id = data.get("upload_id")
        upload_url = data.get("upload_url", "")
        auth_info = data.get("auth_info")
        callback = data.get("callback")
        if data.get("finish"):
            if progress:
                progress(size, size)
            return

        part_size = int(((pre.get("metadata") or {}).get("part_size")) or 16 * 1024 * 1024)
        n_parts = max(1, (size + part_size - 1) // part_size)

        # 2. 一次顺序读，同时产出：秒传指纹（MD5+SHA1）+ 全部分片 hash 上下文。
        #    单片文件（n_parts==1）永远用不到 x-oss-hash-ctx，直接跳过状态计算，
        #    这是旧实现对小文件「上传前先空转几分钟」的根因。
        md5_h, sha1_h = hashlib.md5(), hashlib.sha1()
        stream = _new_sha1_stream() if n_parts > 1 else None
        hash_ctxs: list[Optional[str]] = [None] * (n_parts + 1)
        done = 0
        with open(local_path, "rb") as f:
            for part_number in range(1, n_parts + 1):
                chunk = f.read(part_size)
                md5_h.update(chunk)
                sha1_h.update(chunk)
                if stream is not None:
                    # 与旧实现完全相同的状态推进语义：先并入当前片，
                    # 再以上一片末尾偏移生成 ctx（签名 auth_meta 依赖该值）
                    stream.update(chunk)
                    if part_number > 1:
                        hash_ctxs[part_number] = stream.ctx_b64(done)
                done += len(chunk)

        # 3. 秒传（MD5+SHA1）
        try:
            h = self._request(
                "POST",
                "/file/update/hash",
                body={"md5": md5_h.hexdigest(), "sha1": sha1_h.hexdigest(), "task_id": task_id},
                fast=True,
            )
            if (h.get("data") or {}).get("finish"):
                if progress:
                    progress(size, size)
                return
        except ProviderError:
            pass  # 秒传失败继续走分片

        oss_host = f"{bucket}.{upload_url.replace('http://', '').replace('https://', '')}"
        oss_base = f"https://{oss_host}/{obj_key}"

        def sign_part(part_number: int):
            extra_xoss: dict = {}
            ctx = hash_ctxs[part_number] if part_number > 1 else None
            if ctx:
                extra_xoss["x-oss-hash-ctx"] = ctx
            return self._sign(
                "PUT",
                f"?partNumber={part_number}&uploadId={upload_id}",
                extra_xoss,
                task_id=task_id,
                auth_info=auth_info,
                bucket=bucket,
                obj_key=obj_key,
                content_type=mime if part_number > 1 else "",
            )

        # 4. 分片直传：严格按 partNumber 顺序 PUT（x-oss-hash-ctx 由服务端按序校验，
        #    不能并发），但把「下一片授权签名」放到单线程预取，与当前片 OSS 传输重叠。
        #    所有 /file/upload/auth 请求都在预取线程内串行发出，避免 __puus 回写竞态。
        etags: list[str] = [""] * n_parts
        sent = 0
        with open(local_path, "rb") as f, ThreadPoolExecutor(max_workers=1) as sign_pool:
            pending: dict[int, object] = {}
            for i in range(1, min(AUTH_PREFETCH, n_parts) + 1):
                pending[i] = sign_pool.submit(sign_part, i)

            def resign(pn: int):
                return sign_pool.submit(sign_part, pn).result()

            for part_number in range(1, n_parts + 1):
                chunk = f.read(part_size)
                auth_key, _t, xoss = pending.pop(part_number).result()
                nxt = part_number + AUTH_PREFETCH
                if nxt <= n_parts:
                    pending[nxt] = sign_pool.submit(sign_part, nxt)
                oss_url = f"{oss_base}?partNumber={part_number}&uploadId={upload_id}"
                etags[part_number - 1] = self._put_part(
                    oss_url, chunk, auth_key, xoss, mime, part_number, resign
                )
                sent += len(chunk)
                if progress:
                    progress(min(sent, size), size)

        # 5. 合并 + 回传 + finish
        body_builder = '<?xml version="1.0" encoding="UTF-8"?>\n<CompleteMultipartUpload>\n'
        for i, etag in enumerate(etags):
            body_builder += f"<Part>\n<PartNumber>{i + 1}</PartNumber>\n<ETag>{etag}</ETag>\n</Part>\n"
        body_builder += "</CompleteMultipartUpload>"
        content_md5 = base64.b64encode(hashlib.md5(body_builder.encode()).digest()).decode()
        callback_b64 = base64.b64encode(json.dumps(callback, separators=(",", ":")).encode()).decode()
        auth_key, t, xoss = self._sign(
            "POST",
            f"?uploadId={upload_id}",
            {"x-oss-callback": callback_b64},
            task_id=task_id,
            auth_info=auth_info,
            bucket=bucket,
            obj_key=obj_key,
            content_md5=content_md5,
            content_type="application/xml",
        )
        r = self._oss_s.post(
            f"{oss_base}?uploadId={upload_id}",
            data=body_builder.encode(),
            headers={
                "Authorization": auth_key,
                "Content-MD5": content_md5,
                "Content-Type": "application/xml",
                "Referer": REFERER + "/",
                **xoss,
            },
            timeout=(OSS_CONNECT_TIMEOUT, 120),
        )
        if r.status_code != 200:
            raise ProviderError(f"OSS 合并请求失败：HTTP {r.status_code} {r.text[:200]}", "API_ERROR")
        self._request("POST", "/file/upload/finish", body={"obj_key": obj_key, "task_id": task_id}, fast=True)
        # 旧实现此处固定 sleep(1)：finish 已同步返回，纯属每个文件白等一秒，已移除

    def search(self, dir_handle: str, keyword: str) -> list[dict]:
        kw = (keyword or "").strip()
        if not kw:
            return []
        j = self._request("GET", "/file/search", {"pdir_fid": dir_handle or ROOT_FID, "query": kw})
        nodes = []
        for it in (j.get("data") or {}).get("list") or []:
            nodes.append(
                {
                    "id": it.get("fid"),
                    "name": html.unescape(it.get("file_name", "")),
                    "is_dir": bool(it.get("dir")) or it.get("file_type") == "folder",
                    "size": it.get("size", 0),
                    "mtime": it.get("updated_at", 0),
                }
            )
        return nodes

    def download_file(
        self,
        remote_handle: str,
        local_path,
        progress=None,
    ) -> None:
        """流式下载单个远端文件：POST /file/download 获取直链后 GET 写盘。"""
        j = self._request("POST", "/file/download", body={"fids": [remote_handle]})
        items = j.get("data") or []
        url = ((items[0] or {}).get("download_url") if items else None)
        if not url:
            raise ProviderError("夸克网盘未返回下载直链", "API_ERROR")
        with self.s.get(
            url,
            headers={"Referer": REFERER, "Cookie": self._cookie, "User-Agent": UA},
            stream=True,
            timeout=(10, 300),
        ) as resp:
            if resp.status_code != 200:
                raise ProviderError(f"下载失败 HTTP {resp.status_code}", "API_ERROR")
            ct = resp.headers.get("Content-Type", "")
            if "json" in ct:
                try:
                    je = resp.json()
                    raise ProviderError(f"下载失败：{je.get('message') or '接口返回异常'}", "API_ERROR")
                except ProviderError:
                    raise
                except Exception:
                    pass
            total = int(resp.headers.get("Content-Length") or 0)
            done = 0
            local_path.parent.mkdir(parents=True, exist_ok=True)
            with open(local_path, "wb") as f:
                for chunk in resp.iter_content(512 * 1024):
                    if chunk:
                        f.write(chunk)
                        done += len(chunk)
                        if progress:
                            progress(done, total or done)

    def download_links(self, remote_handle: str) -> list[dict]:
        """播放器云盘流代理用：POST /file/download 取带签名的 download_url。

        直链需要 Referer / Cookie / 客户端 UA 才会返回视频字节，全部由后端代理注入；
        额外提供网页版 Chrome UA 候选，规避个别 CDN 节点对云盘客户端 UA 的拦截。
        """
        try:
            j = self._request("POST", "/file/download",
                              body={"fids": [remote_handle], "speedup_session": ""})
        except ProviderError:
            # 兼容旧服务端：忽略 speedup_session 参数再取一次
            j = self._request("POST", "/file/download", body={"fids": [remote_handle]})
        items = j.get("data") or []
        url = ((items[0] or {}).get("download_url") if items else None)
        if not url:
            raise ProviderError("夸克网盘未返回播放直链", "API_ERROR")
        chrome_ua = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        )
        return [
            {"url": url, "headers": {"Referer": REFERER, "Cookie": self._cookie, "User-Agent": UA}},
            {"url": url, "headers": {"Referer": REFERER + "/", "Cookie": self._cookie,
                                     "User-Agent": chrome_ua}},
        ]
