"""夸克网盘适配器：网页版 Cookie + drive-pc REST + 阿里云 OSS 分片直传。

上传流程逐字符对照 OpenList drivers/quark_uc（meta.go/util.go/driver.go）移植。
"""
import base64
import hashlib
import html
import json
import mimetypes
import os
import threading
import time
from email.utils import formatdate
from pathlib import Path
from typing import Callable, Optional

import requests

from .base import CloudProvider, ProviderError

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "quark-cloud-drive/2.5.20 Chrome/100.0.4896.160 Electron/18.3.5.4-b478491100 "
    "Safari/537.36 Channel/pckk_other_ch"
)
REFERER = "https://pan.quark.cn"
API = "https://drive-pc.quark.cn/1/clouddrive"
ROOT_FID = "0"
MIN_INTERVAL = 1.0

_EXPIRE_CODES = {32003, 31001, 41003, 40003}


class _Sha1Stream:
    """SHA1 增量状态（夸克分片上传 x-oss-hash-ctx 用，对齐客户端 getHashCtx）。

    每片上传结束后记录 h0..h4 与累计字节数；下一片签名时生成上下文 JSON：
    {"hash_type":"sha1","h0":..,"h1":..,"h2":..,"h3":..,"h4":..,"Nl":..,"Nh":..,"data":"","num":"0"}
    """

    _MASK = 0xFFFFFFFF

    def __init__(self):
        self._h = [0x67452301, 0xEFCDAB89, 0x98BADCFE, 0x10325476, 0xC3D2E1F0]
        self._count = 0
        self._buffer = b""

    def update(self, data: bytes):
        self._buffer += data
        self._count += len(data)
        while len(self._buffer) >= 64:
            self._compress(self._buffer[:64])
            self._buffer = self._buffer[64:]

    @staticmethod
    def _left_rotate(n, b):
        return ((n << b) | (n >> (32 - b))) & _Sha1Stream._MASK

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
        self._h = [
            (v + n) & self._MASK
            for v, n in zip(self._h, (a, b, c, d, e))
        ]

    def ctx_b64(self, byte_offset: int) -> str:
        bits = byte_offset * 8
        payload = json.dumps(
            {
                "hash_type": "sha1",
                "h0": str(self._h[0]),
                "h1": str(self._h[1]),
                "h2": str(self._h[2]),
                "h3": str(self._h[3]),
                "h4": str(self._h[4]),
                "Nl": str(bits & self._MASK),
                "Nh": str((bits >> 32) & self._MASK),
                "data": "",
                "num": "0",
            },
            separators=(",", ":"),
        )
        return base64.b64encode(payload.encode()).decode()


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
        # 本机时钟与夸克服务器的偏移（秒）：OSS 签名时间必须与服务器一致，
        # 否则 /file/upload/auth 报"返回时间不一致异常"（系统时钟不准的机器必需）
        self._srv_offset = 0.0

    # ---------- 基础请求 ----------
    def _throttle(self):
        with self._throttle_lock:
            wait = MIN_INTERVAL - (time.time() - self._last_ts)
            if wait > 0:
                time.sleep(wait)
            self._last_ts = time.time()

    def _request(self, method: str, path: str, params: Optional[dict] = None, body: Optional[dict] = None) -> dict:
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
                self._cookie = r.cookies.get("__puus") and self._replace_cookie("__puus", puus)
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

    def list_dir(self, handle: str) -> list[dict]:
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
        # 轮询任务确认（最多 10 秒），失败即中止以保证覆盖安全
        for i in range(10):
            time.sleep(1)
            t = self._request("GET", "/task", {"task_id": task_id, "retry_index": i})
            status = (t.get("data") or {}).get("status")
            if status == 2:
                return deleted
            if status == 3:
                raise ProviderError("夸克网盘删除任务失败", "API_ERROR")
        raise ProviderError("夸克网盘删除任务确认超时，已中止上传", "API_ERROR")

    def delete_dir(self, handle: str) -> None:
        """删除网盘文件夹（含其全部内容，移入回收站）；拒绝删除网盘根目录。"""
        fid = handle or ROOT_FID
        if fid == ROOT_FID:
            raise ProviderError("不能删除网盘根目录", "API_ERROR")
        j = self._request("POST", "/file/delete", body={"action_type": 1, "exclude_fids": [], "filelist": [fid]})
        task_id = (j.get("data") or {}).get("task_id")
        if not task_id:
            raise ProviderError("夸克删除任务未返回 task_id", "API_ERROR")
        # 轮询任务确认（最多 10 秒），确保删除真正落盘后再返回
        for i in range(10):
            time.sleep(1)
            t = self._request("GET", "/task", {"task_id": task_id, "retry_index": i})
            status = (t.get("data") or {}).get("status")
            if status == 2:
                return
            if status == 3:
                raise ProviderError("夸克网盘删除任务失败", "API_ERROR")
        raise ProviderError("夸克网盘删除任务确认超时", "API_ERROR")

    def _oss_time(self) -> str:
        return formatdate(time.time() + self._srv_offset, usegmt=True)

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

        # 2. 秒传（MD5+SHA1）
        md5_h, sha1_h = hashlib.md5(), hashlib.sha1()
        with open(local_path, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                md5_h.update(chunk)
                sha1_h.update(chunk)
        try:
            h = self._request(
                "POST",
                "/file/update/hash",
                body={"md5": md5_h.hexdigest(), "sha1": sha1_h.hexdigest(), "task_id": task_id},
            )
            if (h.get("data") or {}).get("finish"):
                if progress:
                    progress(size, size)
                return
        except ProviderError:
            pass  # 秒传失败继续走分片

        part_size = int(((pre.get("metadata") or {}).get("part_size")) or 16 * 1024 * 1024)
        n_parts = max(1, (size + part_size - 1) // part_size)
        etags: list[str] = []
        oss_host = f"{bucket}.{upload_url.replace('http://', '').replace('https://', '')}"

        def sign(method: str, query: str, extra_xoss: dict, content_md5: str = "", content_type: str = ""):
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
                "POST", "/file/upload/auth", body={"auth_info": auth_info, "auth_meta": auth_meta, "task_id": task_id}
            )
            auth_key = (auth.get("data") or {}).get("auth_key") or (auth.get("data") or {}).get("authKey")
            if not auth_key:
                raise ProviderError("分片授权未返回 auth_key", "API_ERROR")
            return auth_key, t, xoss

        # 3+4. 分片授权 + OSS 直传（partNo>1 需带 x-oss-hash-ctx；partNo=1 不带 Content-Type）
        sha1_stream = _Sha1Stream()
        with open(local_path, "rb") as f:
            done = 0
            for part_number in range(1, n_parts + 1):
                chunk = f.read(part_size)
                sha1_stream.update(chunk)
                extra_xoss: dict = {}
                if part_number > 1:
                    extra_xoss["x-oss-hash-ctx"] = sha1_stream.ctx_b64(done)
                auth_key, t, xoss = sign(
                    "PUT",
                    f"?partNumber={part_number}&uploadId={upload_id}",
                    extra_xoss,
                    content_type=mime if part_number > 1 else "",
                )
                oss_url = f"https://{oss_host}/{obj_key}?partNumber={part_number}&uploadId={upload_id}"
                put_headers = {"Authorization": auth_key, **xoss}
                if part_number > 1:
                    put_headers["Content-Type"] = mime
                last_err: Exception | None = None
                for attempt in range(3):
                    try:
                        r = self.s.put(
                            oss_url,
                            data=chunk,
                            headers=put_headers,
                            timeout=600,
                        )
                        if r.status_code != 200:
                            raise RuntimeError(f"OSS 分片 {part_number} 返回 {r.status_code}：{r.text[:200]}")
                        etags.append(r.headers.get("Etag") or r.headers.get("ETag") or "")
                        break
                    except Exception as e:
                        last_err = e
                        time.sleep(1.5 * (attempt + 1))
                else:
                    raise ProviderError(f"OSS 分片 {part_number} 上传失败：{last_err}", "API_ERROR")
                done += len(chunk)
                if progress:
                    progress(min(done, size), size)

        # 5. 合并 + 回传 + finish
        body_builder = '<?xml version="1.0" encoding="UTF-8"?>\n<CompleteMultipartUpload>\n'
        for i, etag in enumerate(etags):
            body_builder += f"<Part>\n<PartNumber>{i + 1}</PartNumber>\n<ETag>{etag}</ETag>\n</Part>\n"
        body_builder += "</CompleteMultipartUpload>"
        content_md5 = base64.b64encode(hashlib.md5(body_builder.encode()).digest()).decode()
        callback_b64 = base64.b64encode(json.dumps(callback, separators=(",", ":")).encode()).decode()
        auth_key, t, xoss = sign(
            "POST",
            f"?uploadId={upload_id}",
            {"x-oss-callback": callback_b64},
            content_md5=content_md5,
            content_type="application/xml",
        )
        oss_url = f"https://{oss_host}/{obj_key}?uploadId={upload_id}"
        r = self.s.post(
            oss_url,
            data=body_builder.encode(),
            headers={
                "Authorization": auth_key,
                "Content-MD5": content_md5,
                "Content-Type": "application/xml",
                "Referer": REFERER + "/",
                **xoss,
            },
            timeout=300,
        )
        if r.status_code != 200:
            raise ProviderError(f"OSS 合并请求失败：HTTP {r.status_code} {r.text[:200]}", "API_ERROR")
        self._request("POST", "/file/upload/finish", body={"obj_key": obj_key, "task_id": task_id})
        time.sleep(1)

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
