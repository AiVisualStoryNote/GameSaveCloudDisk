"""百度网盘适配器：网页版 Cookie(BDUSS) + pan.baidu.com API + PCS 分片上传 / Range 下载。

接口流程参考：BaiduPCS-Go（2026-08）与 bdpan（2026-02），app_id=250528（本机客户端实测）。

v1.20.0 极速传输（本轮优化重点）：
上传：
  - precreate 返回的 block_list 是「服务端真正需要上传的分片序号」→ 只传缺失分片
    （分片秒传 / 断点续传），覆盖式备份中未变化的存档分片不再重复上传；
  - 上传链路（precreate / create / locateupload）使用独立 0.05s 短节流，
    不与普通 API 的 1s 风控节流互相拖慢；
  - 分片并发 8、按分片轮转 locateupload 下发的 CDN 上传域名、传输专用长连接会话；
  - <=32MB 文件一次读入内存，分片 MD5 与分片上传共用同一份数据，消除二次读盘；
  - 每片校验服务端回传 MD5，create 失败时自动重新 precreate 全量重传兜底，绝不产生坏文件。
下载：
  - 去掉下载前 1s 节流；PCS 直连 Range 探测 → 分段并发 + 段内断点续取 +
    换 UA 重试 + 大小校验；filemetas dlink 作为备用通道。
  - 说明：免费账号下载为服务端「账号级聚合限速」，实测并发 1→41KB/s、
    8→53KB/s、16→53KB/s，并发只产生抖动不产生带宽，客户端无法突破。
    本实现的目标是消除一切本地等待 / 重传浪费，把速度稳定压在账号策略上限；
    SVIP 账号使用同一 Cookie 即可自动满速，无需改代码。
"""
import hashlib
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter

from .base import CloudProvider, ProviderError

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/126.0.0.0 Safari/537.36"
)
REFERER = "https://pan.baidu.com/disk/main"
DOWNLOAD_UA = "netdisk;9.0.0.0"  # 工程原有、已实测可用
DOWNLOAD_UA_ALT = "pan.baidu.com"  # 2026 逆向实测的稳定通道，原生支持 206 Range
APP_ID = "250528"
PAN = "https://pan.baidu.com"
PCS = "https://d.pcs.baidu.com"

SLICE_SIZE = 4 * 1024 * 1024  # 普通账号分片硬限制 4MB
INLINE_LIMIT = 32 * 1024 * 1024  # 小文件一次读入内存，避免二次读盘
MIN_INTERVAL = 1.0  # 普通 API 最小间隔（秒），风控节流
UPLOAD_INTERVAL = 0.05  # 上传链路独立短节流：客户端同款高频调用，不与风控节流共用
UPLOAD_WORKERS = 8  # 单文件分片并发（百度上传不限速，并发直接换吞吐）
UPLOAD_RETRIES = 3
DOWNLOAD_WORKERS = 8  # 分段并发（账号级聚合限速下有限收益，8 为实测拐点）
DOWNLOAD_SEG_MIN = 1 * 1024 * 1024
DOWNLOAD_SEG_MAX = 8 * 1024 * 1024
DOWNLOAD_PARALLEL_MIN = 8 * 1024 * 1024  # 小于此值走单连接，避免握手开销
DOWNLOAD_TRIES = 4  # 每个 UA 通道的重试轮数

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
    # 引擎层文件级并发：仅百度启用（其普通 API 已加锁串行、传输用独立会话）。
    # 夸克/迅雷沿用各自已验证的串行链路，默认 1 不做改动。
    parallel_upload_files = 4
    parallel_download_files = 3

    def __init__(self, record: dict, on_cookie_refresh: Optional[Callable] = None):
        super().__init__(record, on_cookie_refresh)
        raw = record.get("raw", "")
        if "BDUSS=" not in raw:
            raise ProviderError("百度网盘 Cookie 缺少 BDUSS 字段，无法调用接口", "NEED_CREDENTIAL")
        self._cookie = raw
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": UA, "Referer": REFERER, "Cookie": raw})
        self._bdstoken: Optional[str] = None
        self._throttle_lock = threading.Lock()
        self._last_ts = 0.0
        # 上传链路独立节流器：不与普通 API 的 1s 风控节流互相拖慢
        self._fast_lock = threading.Lock()
        self._fast_ts = 0.0
        # requests.Session 非线程安全：普通 API 会话跨线程串行化
        self._api_lock = threading.Lock()
        # 传输专用长连接会话：连接池线程安全，API 与上传/下载互不争抢连接
        self._up_s = self._transfer_session(UPLOAD_WORKERS + 2)
        self._dl_s = self._transfer_session(DOWNLOAD_WORKERS + 2)
        # locateupload 下发的 CDN 上传域名缓存（坏节点会在失败时清空重取）
        self._upload_servers: list[str] = []
        self._servers_lock = threading.Lock()

    def _transfer_session(self, pool: int) -> requests.Session:
        s = requests.Session()
        s.headers.update({"User-Agent": UA, "Referer": REFERER, "Cookie": self._cookie})
        adapter = HTTPAdapter(pool_connections=pool, pool_maxsize=pool, max_retries=0)
        s.mount("https://", adapter)
        s.mount("http://", adapter)
        return s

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

    def _errno_error(self, errno: int, msg: str) -> ProviderError:
        code = _ERRNO_MAP.get(errno, "API_ERROR")
        detail = f"百度网盘接口错误 errno={errno}"
        if msg:
            detail = f"{detail}：{msg}"
        return ProviderError(detail, code)

    @staticmethod
    def _parse(r: requests.Response) -> dict:
        try:
            j = r.json()
        except Exception:
            raise ProviderError(f"百度网盘返回非 JSON（HTTP {r.status_code}）", "API_ERROR")
        return j

    def _get(self, path: str, params: dict, fast: bool = False) -> dict:
        (self._fast_throttle if fast else self._throttle)()
        with self._api_lock:
            r = self.s.get(PAN + path, params=params, timeout=30)
        j = self._parse(r)
        if j.get("errno") not in (None, 0):
            raise self._errno_error(j["errno"], j.get("err_msg", ""))
        return j

    def _post(self, path: str, params: dict, data: dict, fast: bool = False) -> dict:
        (self._fast_throttle if fast else self._throttle)()
        with self._api_lock:
            r = self.s.post(PAN + path, params=params, data=data, timeout=60)
        j = self._parse(r)
        if j.get("errno") not in (None, 0):
            raise self._errno_error(j["errno"], j.get("err_msg", ""))
        return j

    def bdstoken(self) -> Optional[str]:
        if self._bdstoken:
            return self._bdstoken
        try:
            self._throttle()
            with self._api_lock:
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
                self._base_params({"dir": d, "num": 1000, "page": page, "order": "name", "desc": 0}),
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

    # ---------- 上传：分片秒传 + 高并发 ----------
    @staticmethod
    def _prepare_blocks(local_path: Path, size: int) -> tuple[list[str], Optional[bytes]]:
        """产出全部分片 MD5；小文件一次读入内存并随函数返回，供上传直接切片。"""
        if 0 < size <= INLINE_LIMIT:
            payload = local_path.read_bytes()
            blocks = [
                hashlib.md5(payload[i : i + SLICE_SIZE]).hexdigest()
                for i in range(0, len(payload), SLICE_SIZE)
            ]
            return (blocks or [""]), payload
        blocks = []
        with open(local_path, "rb") as f:
            while True:
                chunk = f.read(SLICE_SIZE)
                if not chunk:
                    break
                blocks.append(hashlib.md5(chunk).hexdigest())
        return (blocks or [""]), None  # 0 字节文件沿用既有约定

    @staticmethod
    def _missing_seqs(raw, total: int) -> list[int]:
        """解析 precreate 返回的 block_list：需要上传的分片序号（int 数组）。

        语义不确定时一律回退「全量上传」；空数组按「可零分片合并」处理，
        若服务端其实不认可，create 会失败并自动触发全量兜底，安全性由兜底保证。
        """
        if not isinstance(raw, list):
            return list(range(total))
        if not raw:
            return []
        seqs = []
        for x in raw:
            if isinstance(x, bool):
                return list(range(total))
            if isinstance(x, int):
                seqs.append(x)
            elif isinstance(x, str) and x.isdigit():
                seqs.append(int(x))
            else:
                return list(range(total))  # md5 字符串等非序号类型：不猜测
        seqs = sorted({s for s in seqs if 0 <= s < total})
        return seqs

    def _locate_servers(self, remote_path: str, uploadid: str) -> list[str]:
        """取上传 CDN 域名（缓存复用，坏节点由调用方清空后重取）。"""
        with self._servers_lock:
            if self._upload_servers:
                return list(self._upload_servers)
        servers: list[str] = []
        try:
            r = self._up_s.get(
                PCS + "/rest/2.0/pcs/file",
                params={
                    "method": "locateupload",
                    "app_id": APP_ID,
                    "cdn": 1,
                    "path": remote_path,
                    "uploadid": uploadid,
                },
                timeout=(10, 30),
            )
            j = r.json()
            raw = j.get("server") or j.get("servers") or []
            for item in raw:
                if isinstance(item, str):
                    host = item
                elif isinstance(item, dict):
                    host = item.get("server") or item.get("host") or ""
                else:
                    continue
                host = str(host).strip()
                for prefix in ("https://", "http://"):
                    if host.startswith(prefix):
                        host = host[len(prefix) :]
                host = host.strip("/")
                if host and host not in servers:
                    servers.append(host)
        except Exception:
            pass
        if not servers:
            servers = ["d.pcs.baidu.com"]
        with self._servers_lock:
            self._upload_servers = list(servers)
        return servers

    def _upload_slices(
        self,
        local_path: Path,
        remote_path: str,
        uploadid: str,
        blocks: list[str],
        seqs: list[int],
        servers: list[str],
        size: int,
        payload: Optional[bytes],
        progress: Optional[Callable[[int, int], None]],
        done_base: int,
    ) -> None:
        """并发上传指定分片；按分片轮转 CDN 域名，逐片校验服务端回传 MD5。"""
        if not seqs:
            return
        lock = threading.Lock()
        done = [done_base]

        def upload_slice(seq: int) -> None:
            if payload is not None:
                data = payload[seq * SLICE_SIZE : (seq + 1) * SLICE_SIZE]
            else:
                with open(local_path, "rb") as f:
                    f.seek(seq * SLICE_SIZE)
                    data = f.read(SLICE_SIZE)
            last_err: Exception | None = None
            for attempt in range(UPLOAD_RETRIES):
                try:
                    host = servers[(seq + attempt) % len(servers)]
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
                    r = self._up_s.post(
                        url, params=params, files={"file": ("blob", data)}, timeout=(10, 180)
                    )
                    j = r.json()
                    md5 = (j.get("md5") or "").lower()
                    if md5 and md5 != blocks[seq].lower():
                        raise RuntimeError(f"分片 {seq} 服务端 MD5 与本地不一致")
                    if not md5 and j.get("errno") not in (0, None):
                        raise RuntimeError(f"分片 {seq} 上传失败 errno={j.get('errno')}")
                    with lock:
                        done[0] += len(data)
                        if progress:
                            progress(min(done[0], size), size)
                    return
                except Exception as e:
                    last_err = e
                    time.sleep(0.3 * (attempt + 1))
            raise ProviderError(f"分片 {seq} 上传失败：{last_err}", "API_ERROR")

        with ThreadPoolExecutor(max_workers=min(UPLOAD_WORKERS, len(seqs))) as pool:
            list(pool.map(upload_slice, seqs))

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

        blocks, payload = self._prepare_blocks(local_path, size)
        total_blocks = len(blocks)

        # 1. precreate（预创建 + 整文件秒传校验），rtype=3 覆盖同名；上传链路短节流
        params = self._base_params({"channel": "chunlei"})
        if token:
            params["bdstoken"] = token
        pre_data = {
            "path": remote_path,
            "size": size,
            "isdir": 0,
            "autoinit": 1,
            "block_list": json.dumps(blocks),
            "local_mtime": local_mtime,
            "rtype": 3,
        }
        pre = self._post("/api/precreate", params, pre_data, fast=True)
        if pre.get("return_type") == 2:
            if progress:
                progress(size, size)
            return
        uploadid = pre.get("uploadid")
        if not uploadid:
            raise ProviderError("precreate 未返回 uploadid", "API_ERROR")

        # 2. 只上传服务端缺失的分片（分片秒传 / 断点续传）
        seqs = self._missing_seqs(pre.get("block_list"), total_blocks)
        skipped = total_blocks - len(seqs)
        servers = self._locate_servers(remote_path, uploadid)

        def slice_bytes(seq: int) -> int:
            return min(SLICE_SIZE, max(0, size - seq * SLICE_SIZE))

        seq_set = set(seqs)
        done_base = sum(slice_bytes(i) for i in range(total_blocks) if i not in seq_set)
        if progress and done_base:
            progress(min(done_base, size), size)
        self._upload_slices(
            local_path, remote_path, uploadid, blocks, seqs, servers, size, payload, progress, done_base
        )

        # 3. create 合并；create 的 block_list 必须是「全部分片 MD5」
        create_params = self._base_params({"channel": "chunlei", "isdir": 0})
        if token:
            create_params["bdstoken"] = token
        create_data = {
            "path": remote_path,
            "size": size,
            "uploadid": uploadid,
            "block_list": json.dumps(blocks),
            "local_mtime": local_mtime,
        }
        try:
            self._post("/api/create", create_params, create_data, fast=True)
        except ProviderError:
            if skipped == 0:
                raise
            # 分片秒传未被服务端认可（或空 block_list 语义差异）：
            # 清空 CDN 缓存，重新 precreate 并全量上传所有分片后再 create，保证文件完整。
            with self._servers_lock:
                self._upload_servers = []
            pre2 = self._post("/api/precreate", params, pre_data, fast=True)
            if pre2.get("return_type") == 2:
                if progress:
                    progress(size, size)
                return
            uploadid2 = pre2.get("uploadid")
            if not uploadid2:
                raise ProviderError("兜底重传时 precreate 未返回 uploadid", "API_ERROR")
            servers2 = self._locate_servers(remote_path, uploadid2)
            self._upload_slices(
                local_path,
                remote_path,
                uploadid2,
                blocks,
                list(range(total_blocks)),
                servers2,
                size,
                payload,
                progress,
                0,
            )
            create_data2 = dict(create_data, uploadid=uploadid2)
            self._post("/api/create", create_params, create_data2, fast=True)

    # ---------- 下载：Range 分段并发 + 断点续取 + 多通道 ----------
    def _dl_headers(self, ua: str, rng: Optional[str] = None) -> dict:
        h = {"User-Agent": ua, "Referer": PAN + "/"}
        if rng:
            h["Range"] = rng
        return h

    def _dl_request(self, full: str, headers: dict, timeout=(10, 120)):
        return self._dl_s.get(
            PCS + "/rest/2.0/pcs/file",
            params={"method": "download", "path": full, "app_id": APP_ID},
            headers=headers,
            stream=True,
            timeout=timeout,
        )

    def _check_dl_json_error(self, resp: requests.Response) -> None:
        if "json" in resp.headers.get("Content-Type", ""):
            try:
                j = resp.json()
                raise self._errno_error(j.get("errno"), j.get("err_msg", ""))
            except ProviderError:
                raise
            except Exception:
                pass

    def _probe(self, full: str) -> tuple[int, bool]:
        """Range 探测：返回 (文件大小, 是否支持 206 分段)。去掉了原实现的 1s 节流。"""
        for ua in (DOWNLOAD_UA, DOWNLOAD_UA_ALT):
            try:
                r = self._dl_request(full, self._dl_headers(ua, "bytes=0-0"), timeout=(10, 60))
                with r:
                    self._check_dl_json_error(r)
                    if r.status_code not in (200, 206):
                        continue
                    cr = r.headers.get("Content-Range", "")
                    m = re.search(r"/(\d+)\s*$", cr)
                    if r.status_code == 206 and m:
                        return int(m.group(1)), True
                    cl = int(r.headers.get("Content-Length") or 0)
                    if cl:
                        return cl, False
            except ProviderError:
                raise
            except requests.RequestException:
                continue
        return 0, False

    def _download_plain(
        self, full: str, path: Path, size: int, progress: Optional[Callable[[int, int], None]]
    ) -> bool:
        """单连接流式下载；换 UA 重试，完成后按期望大小校验。"""
        for ua in (DOWNLOAD_UA, DOWNLOAD_UA_ALT, DOWNLOAD_UA):
            try:
                r = self._dl_request(full, self._dl_headers(ua))
                with r:
                    self._check_dl_json_error(r)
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
                    if done == 0:
                        continue
                    if size and path.stat().st_size != size:
                        continue
                    return True
            except ProviderError:
                raise
            except (requests.RequestException, OSError):
                continue
        return False

    def _download_parallel(
        self, full: str, path: Path, size: int, progress: Optional[Callable[[int, int], None]]
    ) -> bool:
        """分段并发 + 段内断点续取：连接被限速掐断后从已写位置续取，不重传整个文件。"""
        chunk = (size + DOWNLOAD_WORKERS - 1) // DOWNLOAD_WORKERS
        chunk = max(DOWNLOAD_SEG_MIN, (chunk + 65535) // 65536 * 65536)
        chunk = min(DOWNLOAD_SEG_MAX, chunk)
        segs = []
        for i in range((size + chunk - 1) // chunk):
            a = i * chunk
            segs.append((a, min(size - 1, a + chunk - 1)))
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "wb") as f:
                f.truncate(size)  # 稀疏文件预分配，各段按偏移独立写入
        except OSError:
            return False

        lock = threading.Lock()
        done = [0]
        max_tries = DOWNLOAD_TRIES * 2  # 双 UA 通道轮转

        def run_segment(seg: tuple[int, int]) -> bool:
            a, b = seg
            pos = a
            tries = 0
            while pos <= b:
                if tries >= max_tries:
                    return False
                ua = (DOWNLOAD_UA, DOWNLOAD_UA_ALT)[tries % 2]
                try:
                    r = self._dl_request(full, self._dl_headers(ua, f"bytes={pos}-{b}"))
                except requests.RequestException:
                    tries += 1
                    time.sleep(0.2 * (tries % 3 + 1))
                    continue
                with r:
                    if r.status_code != 206:
                        tries += 1
                        continue
                    # 防静默写坏：确认服务端确实从请求的偏移开始返回
                    cr = re.match(r"bytes\s+(\d+)-", r.headers.get("Content-Range", ""))
                    if cr and int(cr.group(1)) != pos:
                        tries += 1
                        continue
                    wrote = 0
                    try:
                        with open(path, "r+b") as f:
                            f.seek(pos)
                            for piece in r.iter_content(256 * 1024):
                                if not piece:
                                    continue
                                remain = b - pos + 1
                                if remain <= 0:
                                    break
                                if len(piece) > remain:
                                    piece = piece[:remain]
                                f.write(piece)
                                n = len(piece)
                                wrote += n
                                pos += n
                                with lock:
                                    done[0] += n
                                    if progress:
                                        progress(done[0], size)
                    except (requests.RequestException, OSError):
                        pass  # 连接被掐断：保留已写字节，换 UA 从断点续取
                if wrote == 0:
                    tries += 1
                    time.sleep(0.2)
            return True

        with ThreadPoolExecutor(max_workers=min(DOWNLOAD_WORKERS, len(segs))) as pool:
            ok = all(pool.map(run_segment, segs))
        if not ok:
            return False
        try:
            return path.stat().st_size == size
        except OSError:
            return False

    def _dlink(self, full: str) -> str:
        """备用通道：filemetas 取 dlink（SVIP / 部分 CDN 节点可能给出更快直链）。失败静默。"""
        try:
            token = self.bdstoken()
            params = self._base_params({"dlink": 1})
            if token:
                params["bdstoken"] = token
            j = self._post(
                "/api/filemetas", params, {"target": json.dumps([full], ensure_ascii=False)}
            )
            info = j.get("info") or []
            if info and isinstance(info, list):
                return (info[0] or {}).get("dlink") or ""
        except Exception:
            pass
        return ""

    def _download_via_dlink(
        self, full: str, path: Path, size: int, progress: Optional[Callable[[int, int], None]]
    ) -> bool:
        url = self._dlink(full)
        if not url:
            return False
        try:
            r = self._dl_s.get(
                url,
                headers={"User-Agent": DOWNLOAD_UA_ALT, "Cookie": self._cookie},
                stream=True,
                timeout=(10, 120),
            )
            with r:
                if r.status_code not in (200, 206):
                    return False
                done = 0
                path.parent.mkdir(parents=True, exist_ok=True)
                with open(path, "wb") as f:
                    for chunk in r.iter_content(512 * 1024):
                        if chunk:
                            f.write(chunk)
                            done += len(chunk)
                            if progress:
                                progress(done, size or done)
                return done > 0 and (not size or path.stat().st_size == size)
        except (requests.RequestException, OSError):
            return False

    def download_file(
        self,
        remote_handle: str,
        local_path: Path,
        progress: Optional[Callable[[int, int], None]] = None,
    ) -> None:
        """极速下载：Range 探测 → 分段并发 → 单连接兜底 → dlink 备用通道。"""
        full = str(remote_handle).replace("\\", "/")
        path = Path(local_path)
        size, ranged = self._probe(full)
        if size == 0:
            # 空文件或探测失败：仍尝试单连接（不预置大小）
            if self._download_plain(full, path, 0, progress):
                return
            raise ProviderError("下载失败：无法获取文件大小或直连被拒", "API_ERROR")
        if ranged and size >= DOWNLOAD_PARALLEL_MIN and self._download_parallel(full, path, size, progress):
            return
        if self._download_plain(full, path, size, progress):
            return
        if self._download_via_dlink(full, path, size, progress):
            return
        raise ProviderError("百度网盘下载失败：直连与备用通道均未成功", "API_ERROR")

    def download_links(self, remote_handle: str) -> list[dict]:
        """播放器云盘流代理用：PCS 直连双 UA 通道 + filemetas dlink 备用通道。

        返回按优先级排列的候选直链，全部自带 BDUSS Cookie 与对应 UA/Referer；
        浏览器永远不接触凭据，由后端 /player/stream 代理转发 Range 请求。
        """
        full = str(remote_handle).replace("\\", "/")
        pcs = (
            PCS + "/rest/2.0/pcs/file?method=download&path="
            + quote(full, safe="") + "&app_id=" + APP_ID
        )
        base = {"Cookie": self._cookie, "Referer": PAN + "/"}
        links = [
            {"url": pcs, "headers": dict(base, **{"User-Agent": DOWNLOAD_UA_ALT})},
            {"url": pcs, "headers": dict(base, **{"User-Agent": DOWNLOAD_UA})},
        ]
        try:
            dlink = self._dlink(full)
        except Exception:  # noqa: BLE001 - 备用通道失败不影响主通道
            dlink = ""
        if dlink:
            links.append({"url": dlink, "headers": dict(base, **{"User-Agent": DOWNLOAD_UA_ALT})})
        return links

    def search(self, dir_handle: str, keyword: str) -> list[dict]:
        """百度网页版无公开目录内搜索 API：返回目录内容由前端过滤。"""
        try:
            return self.list_dir(dir_handle)
        except ProviderError:
            return []
