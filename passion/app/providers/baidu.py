"""百度网盘适配器：网页版 Cookie(BDUSS) + pan.baidu.com API + PCS 分片上传。

接口流程参考：BaiduPCS-Go（2026-08）与 bdpan（2026-02），app_id=250528（本机客户端实测）。
"""
import hashlib
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Optional

import requests

from .base import CloudProvider, ProviderError

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0.0.0 Safari/537.36"
)
REFERER = "https://pan.baidu.com/disk/main"
APP_ID = "250528"
PAN = "https://pan.baidu.com"
PCS = "https://d.pcs.baidu.com"
SLICE_SIZE = 4 * 1024 * 1024  # 普通账号分片硬限制 4MB
MIN_INTERVAL = 1.0  # API 最小间隔（秒），风控节流

_ERRNO_MAP = {
    -6: "CREDENTIAL_EXPIRED",
    111111: "CREDENTIAL_EXPIRED",
    -9: "NOT_FOUND",
    -8: "CONFLICT",
    -70: "API_ERROR",
    31064: "API_ERROR",
    412: "CREDENTIAL_EXPIRED",
}


class BaiduProvider(CloudProvider):
    cloud = "baidu"
    cloud_name = "百度网盘"
    capabilities = {"search": "client", "download": True, "capacity": True}

    def __init__(self, record: dict, on_cookie_refresh: Optional[Callable] = None):
        super().__init__(record, on_cookie_refresh)
        raw = record.get("raw", "")
        if "BDUSS=" not in raw:
            raise ProviderError("百度网盘 Cookie 缺少 BDUSS 字段，无法调用接口", "NEED_CREDENTIAL")
        self.s = requests.Session()
        self.s.headers.update(
            {"User-Agent": UA, "Referer": REFERER, "Cookie": raw}
        )
        self._bdstoken: Optional[str] = None
        self._throttle_lock = threading.Lock()
        self._last_ts = 0.0

    # ---------- 基础请求 ----------
    def _throttle(self):
        with self._throttle_lock:
            wait = MIN_INTERVAL - (time.time() - self._last_ts)
            if wait > 0:
                time.sleep(wait)
            self._last_ts = time.time()

    def _errno_error(self, errno: int, msg: str) -> ProviderError:
        code = _ERRNO_MAP.get(errno, "API_ERROR")
        detail = f"百度网盘接口错误 errno={errno}"
        if msg:
            detail = f"{detail}：{msg}"
        return ProviderError(detail, code)

    def _get(self, path: str, params: dict) -> dict:
        self._throttle()
        r = self.s.get(PAN + path, params=params, timeout=30)
        try:
            j = r.json()
        except Exception:
            raise ProviderError(f"百度网盘返回非 JSON（HTTP {r.status_code}）", "API_ERROR")
        errno = j.get("errno")
        if errno is not None and errno != 0:
            raise self._errno_error(errno, j.get("err_msg", ""))
        return j

    def _post(self, path: str, params: dict, data: dict) -> dict:
        self._throttle()
        r = self.s.post(PAN + path, params=params, data=data, timeout=60)
        try:
            j = r.json()
        except Exception:
            raise ProviderError(f"百度网盘返回非 JSON（HTTP {r.status_code}）", "API_ERROR")
        errno = j.get("errno")
        if errno is not None and errno != 0:
            raise self._errno_error(errno, j.get("err_msg", ""))
        return j

    def bdstoken(self) -> Optional[str]:
        if self._bdstoken:
            return self._bdstoken
        try:
            self._throttle()
            r = self.s.get(PAN + "/disk/main", timeout=30)
            m = re.search(r"bdstoken['\":\s]+([0-9a-f]{32})", r.text)
            if m:
                self._bdstoken = m.group(1)
        except Exception:
            pass
        return self._bdstoken

    def _base_params(self, extra: Optional[dict] = None) -> dict:
        p = {"clienttype": 0, "app_id": APP_ID, "web": 1}
        if extra:
            p.update(extra)
        return p

    # ---------- 能力实现 ----------
    def test(self) -> dict:
        self.list_dir("/")
        return {"ok": True, "cloud": self.cloud}

    def account_info(self) -> dict:
        j = self._get("/api/quota", self._base_params({"checkexpire": 1, "checkfree": 1}))
        return {
            "name": None,
            "total": j.get("total", 0),
            "used": j.get("used", 0),
            "cloud": self.cloud,
        }

    @staticmethod
    def _norm_dir(path: str) -> str:
        path = path or "/"
        if not path.startswith("/"):
            path = "/" + path
        path = path.rstrip("/")
        return path or "/"

    def list_dir(self, handle: str) -> list[dict]:
        d = self._norm_dir(handle)
        nodes = []
        page = 1
        while True:
            j = self._get(
                "/api/list",
                self._base_params(
                    {"dir": d, "num": 1000, "page": page, "order": "name", "desc": 0}
                ),
            )
            items = j.get("list") or []
            for it in items:
                nodes.append(
                    {
                        "id": it.get("path"),
                        "name": it.get("server_filename"),
                        "is_dir": it.get("isdir") == 1,
                        "size": it.get("size", 0),
                        "mtime": it.get("server_mtime", 0),
                        "fs_id": it.get("fs_id"),  # 直链下载签名所需
                    }
                )
            if len(items) < 1000:
                break
            page += 1
        return nodes

    def mkdir(self, parent_handle: str, name: str) -> str:
        token = self.bdstoken()
        path = self._norm_dir(parent_handle)
        new_path = (path.rstrip("/") + "/" + name) if path != "/" else "/" + name
        data = {"path": new_path, "isdir": 1, "block_list": "[]"}
        params = self._base_params({"commit": "true"})
        if token:
            params["bdstoken"] = token
        try:
            self._post("/api/create", params, data)
        except ProviderError as e:
            if e.code != "CONFLICT":  # -8 = 已存在
                raise
        return new_path

    def delete_same_names(self, target_handle: str, names: list[str]) -> list[str]:
        """三重约束：仅目标目录内 + 仅同名项 + 先列表确认。"""
        target = self._norm_dir(target_handle)
        if not names:
            return []
        nodes = self.list_dir(target)
        to_delete = []
        deleted = []
        for n in nodes:
            if n["name"] in names:
                to_delete.append(n["id"])
                deleted.append(n["name"])
        if not to_delete:
            return []
        token = self.bdstoken()
        params = self._base_params({"opera": "delete", "async": 1})
        if token:
            params["bdstoken"] = token
        self._post("/api/filemanager", params, {"filelist": json.dumps(to_delete, ensure_ascii=False)})
        return deleted

    def delete_dir(self, handle: str) -> None:
        """删除网盘文件夹（含其全部内容）；拒绝删除网盘根目录。"""
        path = self._norm_dir(handle)
        if path == "/":
            raise ProviderError("不能删除网盘根目录", "API_ERROR")
        token = self.bdstoken()
        params = self._base_params({"opera": "delete", "async": 1})
        if token:
            params["bdstoken"] = token
        self._post("/api/filemanager", params, {"filelist": json.dumps([path], ensure_ascii=False)})

    def upload_file(
        self,
        local_path: Path,
        target_handle: str,
        remote_name: str,
        progress: Optional[Callable[[int, int], None]] = None,
    ) -> None:
        token = self.bdstoken()
        target = self._norm_dir(target_handle)
        remote_path = (target.rstrip("/") + "/" + remote_name) if target != "/" else "/" + remote_name
        size = local_path.stat().st_size
        local_mtime = int(local_path.stat().st_mtime)

        # 1. 计算分片 MD5（4MB/片）
        block_list = []
        with open(local_path, "rb") as f:
            while True:
                chunk = f.read(SLICE_SIZE)
                if not chunk:
                    break
                block_list.append(hashlib.md5(chunk).hexdigest())
        if not block_list:
            block_list = [""]  # 0 字节文件

        # 2. precreate（预创建 + 秒传校验），rtype=3 覆盖同名
        params = self._base_params({"channel": "chunlei"})
        if token:
            params["bdstoken"] = token
        pre = self._post(
            "/api/precreate",
            params,
            {
                "path": remote_path,
                "size": size,
                "isdir": 0,
                "autoinit": 1,
                "block_list": json.dumps(block_list),
                "local_mtime": local_mtime,
                "rtype": 3,
            },
        )
        if pre.get("return_type") == 2:
            if progress:
                progress(size, size)
            return
        uploadid = pre.get("uploadid")
        if not uploadid:
            raise ProviderError("precreate 未返回 uploadid", "API_ERROR")

        # 3. 取上传服务器
        servers = ["d.pcs.baidu.com"]
        try:
            loc = self.s.get(
                PCS + "/rest/2.0/pcs/file",
                params={"method": "locateupload", "app_id": APP_ID, "cdn": 1},
                timeout=30,
            )
            sv = loc.json().get("server") or []
            if sv:
                servers = sv
        except Exception:
            pass

        # 4. 分片上传（≤4 并发，重试 3 次）
        total_blocks = len(block_list)
        done_bytes = [0]
        lock = threading.Lock()

        def upload_slice(seq: int) -> None:
            with open(local_path, "rb") as f:
                f.seek(seq * SLICE_SIZE)
                data = f.read(SLICE_SIZE)
            last_err: Exception | None = None
            for attempt in range(3):
                try:
                    host = servers[attempt % len(servers)]
                    url = f"https://{host}/rest/2.0/pcs/superfile2"
                    params = {
                        "method": "upload",
                        "app_id": APP_ID,
                        "channel": "chunlei",
                        "web": 1,
                        "clienttype": 0,
                        "path": remote_path,
                        "uploadid": uploadid,
                        "uploadsign": 0,
                        "partseq": seq,
                    }
                    files = {"file": ("blob", data)}
                    r = self.s.post(url, params=params, files=files, timeout=300)
                    j = r.json()
                    if j.get("md5") is None and j.get("errno") not in (0, None):
                        raise RuntimeError(f"分片 {seq} 上传失败 errno={j.get('errno')}")
                    with lock:
                        done_bytes[0] += len(data)
                        if progress:
                            progress(min(done_bytes[0], size), size)
                    return
                except Exception as e:
                    last_err = e
                    time.sleep(1.5 * (attempt + 1))
            raise ProviderError(f"分片 {seq} 上传失败：{last_err}", "API_ERROR")

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(upload_slice, range(total_blocks)))

        # 5. create 合并
        params = self._base_params({"channel": "chunlei", "isdir": 0})
        if token:
            params["bdstoken"] = token
        self._post(
            "/api/create",
            params,
            {
                "path": remote_path,
                "size": size,
                "uploadid": uploadid,
                "block_list": json.dumps(block_list),
                "local_mtime": local_mtime,
            },
        )

    def search(self, dir_handle: str, keyword: str) -> list[dict]:
        """百度网页版无公开目录内搜索 API：返回目录内容由前端过滤。"""
        try:
            return self.list_dir(dir_handle)
        except ProviderError:
            return []

    def download_file(
        self,
        remote_handle: str,
        local_path: Path,
        progress: Optional[Callable[[int, int], None]] = None,
    ) -> None:
        """流式下载单个远端文件（PCS + BDUSS Cookie 免签名直连方案）。"""
        full = str(remote_handle).replace("\\", "/")
        self._throttle()
        with self.s.get(
            PCS + "/rest/2.0/pcs/file",
            params={"method": "download", "path": full, "app_id": APP_ID},
            headers={"User-Agent": "netdisk;9.0.0.0", "Referer": PAN + "/"},
            stream=True,
            timeout=(10, 300),
        ) as resp:
            if resp.status_code != 200:
                raise ProviderError(f"下载失败 HTTP {resp.status_code}", "API_ERROR")
            ct = resp.headers.get("Content-Type", "")
            if "json" in ct:
                try:
                    je = resp.json()
                    raise self._errno_error(je.get("errno"), je.get("err_msg", ""))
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
