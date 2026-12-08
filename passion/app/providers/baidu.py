"""百度网盘适配器：网页版 Cookie(BDUSS) + pan.baidu.com API + PCS 分片上传 / Range 下载。

接口流程参考：BaiduPCS-Go（2026-08）与 bdpan（2026-02），app_id=250528（本机客户端实测）。

v1.30.0 大文件稳定高速上传（本轮优化重点）：
上传：
  - precreate 返回的 block_list 是「服务端真正需要上传的分片序号」→ 只传缺失分片
    （分片秒传 / 断点续传），覆盖式备份中未变化的存档分片不再重复上传；
  - precreate 附带整文件 MD5 / 前 256KB MD5 / CRC32，给服务端秒传判定机会；
  - 自适应分片与并发：<=64MB 用 8MB 分片 / 8 并发（58MB 实测 24.5s，优于 4MB 25.8s、
    16MB 31.6s）；更大文件自动降为 4MB 分片 / 4 并发，控制在途字节 <=16MB——
    150MB 实测 8MB×8 并发会因代理写超时失败，4MB×4 并发 53.5s 稳定成功；
    超大文件再按分片数上限放大分片并相应降低并发，内存占用恒定；
  - 上传链路（precreate / create / locateupload）使用独立 0.05s 短节流，
    不与普通 API 的 1s 风控节流互相拖慢；
  - 分片并发 8、按分片 + 重试轮转 locateupload 下发的 CDN / bak / quic 域名；
    locateupload expire=60，域名缓存 45s 自动刷新；
  - 单片失败指数退避 6 次重试（旧实现仅 3 次、0.3s 固定间隔），任何瞬时
    write timeout 只重传该片，不重传整个文件；
  - 每片校验服务端回传 MD5，create 回包校验文件大小；失败时自动重新
    precreate 全量重传兜底，绝不产生坏文件。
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
import math
import random
import re
import threading
import time
import zlib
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

# 分片策略（v1.30.0 实测重做）：
#   - 官方「普通账号最低分片」为 4MB，实测本机 8/16/32MB 分片均被 precreate/superfile2/create
#     完整接受并返回正确 MD5；<=64MB 默认 8MB（58MB 实测最快），>64MB 降为 4MB×4 并发，
#     控制在途字节 <=16MB——150MB 在 8MB×8 并发下会写超时，4MB×4 并发稳定成功；
#   - 分片数上限 900（BaiduPCS-Go 的 999 上限留余量），超大文件自动放大分片，最高 32MB，
#     单文件可覆盖网盘侧上限（普通 4GB / SVIP 20GB）而不会撞到分片数限制；
#   - 切片失败时按分片重试，不重传整个文件，配合 CDN 域名轮换消除瞬时写超时。
MIN_SLICE_SIZE = 4 * 1024 * 1024
SLICE_SIZE = 8 * 1024 * 1024   # 实测 58MB：8MB/24.5s < 4MB/25.8s < 16MB/31.6s
MAX_SLICE_SIZE = 32 * 1024 * 1024
MAX_BLOCKS = 900
INLINE_LIMIT = 8 * 1024 * 1024  # 仅小文件一次读入内存，大文件按分片流式读取
MIN_INTERVAL = 1.0  # 普通 API 最小间隔（秒），风控节流
UPLOAD_INTERVAL = 0.05  # 上传链路独立短节流：客户端同款高频调用，不与风控节流共用
UPLOAD_WORKERS = 8  # 单文件分片并发（实测 8 为吞吐拐点，再高只增加抖动）
UPLOAD_RETRIES = 6  # 单片失败重试：指数退避 + 轮换 CDN，消除偶发 write timeout
UPLOAD_SERVER_TTL = 45.0  # locateupload 返回 expire=60，缓存须短于该值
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
    # 引擎层文件级并发：v1.30.0 实测改为 1 —— 单文件内部已有 4~8 分片并发，
    # 多文件再并发会把在途字节堆到 100MB+，既触发代理写超时又因争抢带宽变慢
    # （99MB 两文件并发 124s，拆开串行约 40s）。小文件走单分片，串行开销可忽略。
    parallel_upload_files = 1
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
        self._servers_ts = 0.0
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
        """删除网盘节点（文件或文件夹，文件夹含其全部内容）；拒绝删除网盘根目录。

        百度 filemanager delete 的 filelist 接受文件与目录的完整路径（可混删），
        因此同一实现天然支持删除文件。
        """
        path = self._norm_dir(handle)
        if path == "/":
            raise ProviderError("不能删除网盘根目录", "API_ERROR")
        token = self.bdstoken()
        params = self._base_params({"opera": "delete", "async": 1})
        if token:
            params["bdstoken"] = token
        self._post("/api/filemanager", params, {"filelist": json.dumps([path], ensure_ascii=False)})

    # ---------- 分享转存（v1.37.0）----------
    # 依据 BaiduPCS-Go / urldb 实现与 2026-12 匿名实测：
    #   /api/gettemplatevariable(bdstoken) → /share/verify(randsk→BDCLND/sekey)
    #   → /share/list(根目录 / 子目录) → /share/transfer(fsidlist + path)
    # BDCLND 必须用 randsk 原始 percent-encoded 值（实测 URL 解码后 errno=-9）。
    def _share_request(self, method: str, path: str, params: dict,
                       data: Optional[dict] = None) -> dict:
        """分享链路专用请求：独立会话携带 BDCLND 会话 Cookie，不污染主 API 会话。"""
        s = getattr(self, "_share_s", None)
        if s is None:
            raise ProviderError("百度分享会话尚未初始化", "API_ERROR")
        self._throttle()
        with self._api_lock:
            if method == "GET":
                r = s.get(PAN + path, params=params, timeout=30)
            else:
                r = s.post(PAN + path, params=params, data=data, timeout=60)
        try:
            j = r.json()
        except Exception:
            raise ProviderError(f"百度分享接口返回非 JSON（HTTP {r.status_code}）", "API_ERROR")
        if j.get("errno") not in (None, 0):
            raise self._errno_error(j["errno"], j.get("err_msg") or j.get("errmsg") or "")
        return j

    def share_items(self, share_url: str, pwd: str):
        from urllib.parse import parse_qs, unquote, urlparse

        from .base import ShareItem, ShareSnapshot

        m = re.search(r"/s/([0-9A-Za-z_-]+)", share_url or "")
        if not m:
            raise ProviderError("百度分享链接格式不正确", "API_ERROR")
        feature = m.group(1)
        surl = feature[1:] if feature.startswith("1") else feature
        link_pwd = (pwd or "").strip()
        if not link_pwd:
            link_pwd = (parse_qs(urlparse(share_url).query).get("pwd") or [""])[0]
        token = self.bdstoken() or ""

        # 独立会话：分享页 / 提取码 / 列表 / 转存全程复用同一份 BDCLND
        s = requests.Session()
        s.headers.update({
            "User-Agent": UA,
            "Referer": f"https://pan.baidu.com/s/{feature}",
            "Cookie": self._cookie,
        })
        self._share_s = s
        ctx = {"surl": surl, "feature": feature, "bdstoken": token,
               "shareid": "", "uk": "", "sekey": ""}

        # 1) 提取码验证：拿 randsk 写 BDCLND，同时解出 sekey 供转存接口使用
        if link_pwd:
            j = self._share_request("POST", "/share/verify", {
                "surl": surl, "bdstoken": token, "t": int(time.time() * 1000),
                "channel": "chunlei", "web": "1", "clienttype": "0",
            }, {"pwd": link_pwd, "vcode": "", "vcode_str": ""})
            randsk = str(j.get("randsk") or "")
            if not randsk:
                raise ProviderError("百度分享提取码验证未返回 randsk", "API_ERROR")
            s.headers["Cookie"] = self._cookie + "; BDCLND=" + randsk
            ctx["sekey"] = unquote(randsk)

        # 2) 分享页解析 shareid / share_uk（转存接口必需）
        try:
            self._throttle()
            with self._api_lock:
                page = s.get(f"{PAN}/s/{feature}", timeout=30).text
        except Exception:
            page = ""

        def grab(key: str) -> str:
            mm = re.search(key + r"['\"]?\s*[:=]\s*['\"]?(\d+)", page or "")
            return mm.group(1) if mm else ""

        ctx["shareid"] = grab("shareid")
        ctx["uk"] = grab("share_uk") or grab("uk")

        # 3) 分享根目录列表：取唯一的顶层文件夹及其 fs_id / 分享内路径
        base = {"app_id": APP_ID, "channel": "chunlei", "clienttype": "0", "web": "5",
                "shorturl": surl, "shareid": ctx["shareid"], "uk": ctx["uk"],
                "bdstoken": ctx["bdstoken"], "sekey": ctx["sekey"],
                "page": "1", "num": "100"}
        j = self._share_request("GET", "/share/list", {**base, "root": "1"})
        folder = None
        for it in (j.get("list") or []):
            if str(it.get("isdir")) == "1":
                folder = ShareItem(
                    id=str(it.get("fs_id") or ""),
                    name=it.get("server_filename") or "",
                    is_dir=True,
                    parent=it.get("path") or ("/" + (it.get("server_filename") or "")),
                )
                break
        if not folder or not folder.id:
            raise ProviderError("百度分享链接中没有找到顶层文件夹", "API_ERROR")

        # 4) 分享子目录列表：只读 README 类文件（用于「已存在同名目录」的更新场景）
        readmes: list = []
        try:
            j2 = self._share_request("GET", "/share/list", {**base, "dir": folder.parent})
            for it in (j2.get("list") or []):
                name = it.get("server_filename") or ""
                if name.lower().startswith("readme"):
                    readmes.append(ShareItem(id=str(it.get("fs_id") or ""), name=name,
                                             parent=folder.parent))
        except ProviderError as e:
            # 子目录列表受限时仍返回快照：上层按「无 README 条目」降级为本地 README 上传
            ctx["subdir_error"] = e.message
        return ShareSnapshot(folder_name=folder.name, folder=folder,
                             readmes=readmes, context=ctx)

    def share_children(self, snapshot, item) -> list:
        """列出分享内某目录的完整子项（v1.49.0 自动更新定位版本 ZIP 用）。

        百度分享内路径以 path 字段为准；子项 parent 即其分享内完整路径，
        因此对返回的子目录可继续调用本方法向下遍历。
        """
        from .base import ShareItem

        ctx = snapshot.context
        base = {
            "app_id": APP_ID, "channel": "chunlei", "clienttype": "0", "web": "5",
            "shorturl": ctx.get("surl", ""), "shareid": ctx.get("shareid", ""),
            "uk": ctx.get("uk", ""), "bdstoken": ctx.get("bdstoken", ""),
            "sekey": ctx.get("sekey", ""), "page": "1", "num": "1000",
        }
        j = self._share_request("GET", "/share/list", {**base, "dir": item.parent})
        out = []
        for it in j.get("list") or []:
            out.append(ShareItem(
                id=str(it.get("fs_id") or ""),
                name=it.get("server_filename") or "",
                is_dir=str(it.get("isdir")) == "1",
                parent=it.get("path") or "",
            ))
        return out

    def transfer_items(self, items: list, target_handle: str, snapshot) -> None:
        ctx = snapshot.context
        if not items:
            raise ProviderError("百度分享转存清单为空", "API_ERROR")
        # fs_id 是十几位整数：全程按字符串拼接，绝不经过 float / JS Number 丢精度
        fsidlist = "[" + ",".join(str(it.id) for it in items) + "]"
        params = {"app_id": APP_ID, "channel": "chunlei", "clienttype": "0", "web": "1",
                  "shareid": ctx.get("shareid", ""), "from": ctx.get("uk", ""),
                  "bdstoken": ctx.get("bdstoken", ""), "sekey": ctx.get("sekey", ""),
                  "ondup": "newcopy", "async": "1"}
        j = self._share_request("POST", "/share/transfer", params,
                                {"fsidlist": fsidlist, "path": self._norm_dir(target_handle)})
        # errno=12 批次包裹：逐项核对，绝不把「外层 errno=0」当成全部成功
        for x in (j.get("info") or []):
            if x.get("errno") not in (None, 0):
                raise ProviderError(
                    f"百度转存条目失败（errno={x.get('errno')}）", "API_ERROR"
                )

    # ---------- 开发者同账号直取（v1.54.0）----------
    def share_owner_is_self(self, snapshot) -> bool:
        """百度：当前账号 uk 与分享页 share_uk 一致，即当前 Cookie 就是分享者本人。

        当前账号 uk 取自 ``GET /api/gettemplatevariable`` 的 ``result.uk``，
        分享者 uk 取自 ``share_items()`` 解析出的 ``context["uk"]``（share_uk）。
        任一取不到都保守返回 False，保持普通用户的转存链路。
        """
        owner = str((snapshot.context or {}).get("uk") or "")
        if not owner:
            return False
        try:
            j = self._get("/api/gettemplatevariable", self._base_params(
                {"fields": json.dumps(["uk", "bdstoken", "username"])}
            ))
            mine = str((j.get("result") or {}).get("uk") or "")
        except ProviderError:
            return False
        return bool(mine) and mine == owner

    def resolve_dir_path(self, path: str) -> str:
        """百度网盘 handle 就是绝对路径，无需逐级列目录请求。"""
        return self._norm_dir(path)

    # ---------- 上传：分片秒传 + 高并发 ----------
    @staticmethod
    def _slice_size_for(size: int) -> int:
        """按文件大小选分片：<=64MB 用 8MB；更大文件用 4MB 低并发（实测稳定）。

        超大文件按 MAX_BLOCKS 放大分片，始终保持分片数在服务端可接受范围内。
        """
        if size <= 64 * 1024 * 1024:
            return SLICE_SIZE
        target = math.ceil(size / MAX_BLOCKS)
        if target <= MIN_SLICE_SIZE:
            return MIN_SLICE_SIZE
        return min(MAX_SLICE_SIZE, math.ceil(target / MIN_SLICE_SIZE) * MIN_SLICE_SIZE)

    @staticmethod
    def _workers_for(size: int, slice_size: int) -> int:
        """控制在途字节数：小文件 8 并发；大文件最多 32MB 在途，避免代理写超时。"""
        if size <= 64 * 1024 * 1024:
            return UPLOAD_WORKERS
        return max(1, min(4, (32 * 1024 * 1024) // slice_size))

    @staticmethod
    def _prepare_blocks(local_path: Path, size: int, slice_size: int):
        """一次读盘产出：全部分片 MD5 + 整文件 MD5/CRC32 + 前 256KB MD5（秒传校验）。

        返回 ``(blocks, payload, content_md5, slice_md5, crc32)``；
        payload 仅小文件（<=INLINE_LIMIT）驻留内存，大文件按 offset 回读，避免占用数 GB 内存。
        """
        inline = 0 < size <= INLINE_LIMIT
        payload = local_path.read_bytes() if inline else None
        head_md5 = hashlib.md5()
        content_md5 = hashlib.md5()
        crc = 0
        blocks: list[str] = []
        with open(local_path, "rb") as f:
            head = f.read(256 * 1024)
            head_md5.update(head)
            f.seek(0)
            while True:
                chunk = f.read(slice_size)
                if not chunk:
                    break
                blocks.append(hashlib.md5(chunk).hexdigest())
                content_md5.update(chunk)
                crc = zlib.crc32(chunk, crc)
        return (
            blocks or [""],
            payload,
            content_md5.hexdigest(),
            head_md5.hexdigest(),
            str(crc),
        )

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

    def _locate_servers(self, remote_path: str, uploadid: str, force: bool = False) -> list[str]:
        """取上传 CDN 域名（返回 expire=60，短 TTL 缓存；坏节点可由调用方强制刷新）。

        除 server 外合并 bak_server / quic_server / host，并始终保留 d.pcs / pcs 两个
        兜底域名。多个域名按分片 + 重试次数轮转，单节点抖动不会影响整次上传。
        """
        with self._servers_lock:
            if not force and self._upload_servers and time.time() - self._servers_ts < UPLOAD_SERVER_TTL:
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
            raw: list = []
            for key in ("server", "servers", "bak_server", "quic_server", "host"):
                v = j.get(key)
                if isinstance(v, list):
                    raw.extend(v)
                elif isinstance(v, str) and v:
                    raw.append(v)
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
        for fallback in ("d.pcs.baidu.com", "pcs.baidu.com"):
            if fallback not in servers:
                servers.append(fallback)
        with self._servers_lock:
            self._upload_servers = list(servers)
            self._servers_ts = time.time()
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
        slice_size: int,
        workers: int,
        payload: Optional[bytes],
        progress: Optional[Callable[[int, int], None]],
        done_base: int,
    ) -> None:
        """并发上传指定分片；单片失败指数退避 + 轮换 CDN 重试，逐片校验服务端 MD5。

        任何单片只在成功后计入进度；重试不会重复计数，失败也不会把已传分片重传一遍。
        """
        if not seqs:
            return
        lock = threading.Lock()
        done = [done_base]

        def read_slice(seq: int) -> bytes:
            start = seq * slice_size
            if payload is not None:
                return payload[start : start + slice_size]
            with open(local_path, "rb") as f:
                f.seek(start)
                return f.read(slice_size)

        def upload_slice(seq: int) -> None:
            data = read_slice(seq)
            last_err: Exception | None = None
            for attempt in range(UPLOAD_RETRIES):
                try:
                    host = servers[(seq + attempt) % len(servers)]
                    url = f"https://{host}/rest/2.0/pcs/superfile2"
                    params = {
                        "method": "upload",
                        "app_id": APP_ID,
                        "type": "tmpfile",
                        "channel": "chunlei",
                        "web": 1,
                        "clienttype": 0,
                        "vip": 1,
                        "path": remote_path,
                        "uploadid": uploadid,
                        "uploadsign": 0,
                        "partseq": seq,
                        "partoffset": seq * slice_size,
                    }
                    r = self._up_s.post(
                        url, params=params, files={"file": ("blob", data)}, timeout=(15, 180)
                    )
                    if r.status_code != 200:
                        raise RuntimeError(f"HTTP {r.status_code}")
                    j = r.json()
                    errno = j.get("errno") or j.get("error_code") or 0
                    if errno not in (0, None):
                        raise RuntimeError(f"errno={errno} {j.get('err_msg') or j.get('error_msg') or ''}")
                    md5 = (j.get("md5") or "").lower()
                    if md5 and md5 != blocks[seq].lower():
                        raise RuntimeError(f"分片 {seq} 服务端 MD5 与本地不一致")
                    with lock:
                        done[0] += len(data)
                        if progress:
                            progress(min(done[0], size), size)
                    return
                except Exception as e:  # noqa: BLE001 - 网络抖动必须换域名重试
                    last_err = e
                    if attempt < UPLOAD_RETRIES - 1:
                        time.sleep(min(10.0, 0.8 * (2 ** attempt)) + random.uniform(0, 0.4))
            with self._servers_lock:
                self._upload_servers = []  # 连续失败：下次重新 locateupload 换一批节点
            raise ProviderError(
                f"分片 {seq}/{len(blocks)} 上传失败（已重试 {UPLOAD_RETRIES} 次）：{last_err}",
                "API_ERROR",
            )

        with ThreadPoolExecutor(max_workers=min(workers, len(seqs))) as pool:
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
        st = local_path.stat()
        size, local_mtime = st.st_size, int(st.st_mtime)
        slice_size = self._slice_size_for(size)
        workers = self._workers_for(size, slice_size)

        blocks, payload, content_md5, slice_md5, crc32 = self._prepare_blocks(local_path, size, slice_size)
        total_blocks = len(blocks)

        # 1. precreate：附带整文件/前 256KB MD5 与 CRC32，给服务端秒传判定机会；
        #    rtype=3 覆盖同名，autoinit=1 允许断点续传（只返回缺失分片序号）。
        params = self._base_params({"channel": "chunlei"})
        if token:
            params["bdstoken"] = token
        pre_data = {
            "path": remote_path,
            "size": size,
            "isdir": 0,
            "autoinit": 1,
            "block_list": json.dumps(blocks),
            "content-md5": content_md5,
            "slice-md5": slice_md5,
            "contentCrc32": crc32,
            "local_mtime": local_mtime,
            "rtype": 3,
        }

        def _precreate() -> dict:
            return self._post("/api/precreate", params, pre_data, fast=True)

        pre = _precreate()
        if pre.get("return_type") == 2:
            if progress:
                progress(size, size)
            return
        uploadid = pre.get("uploadid")
        if not uploadid:
            raise ProviderError("precreate 未返回 uploadid", "API_ERROR")

        # 2. 只上传服务端缺失的分片（分片秒传 / 断点续传），大文件不再全量重传
        seqs = self._missing_seqs(pre.get("block_list"), total_blocks)
        skipped = total_blocks - len(seqs)
        servers = self._locate_servers(remote_path, uploadid)

        def slice_bytes(seq: int) -> int:
            return min(slice_size, max(0, size - seq * slice_size))

        seq_set = set(seqs)
        done_base = sum(slice_bytes(i) for i in range(total_blocks) if i not in seq_set)
        if progress and done_base:
            progress(min(done_base, size), size)
        self._upload_slices(
            local_path, remote_path, uploadid, blocks, seqs, servers,
            size, slice_size, workers, payload, progress, done_base,
        )

        # 3. create 合并：block_list 必须是全部分片 MD5；回包 size 做完整性校验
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

        def _create(uid: str) -> None:
            created = self._post("/api/create", create_params, dict(create_data, uploadid=uid), fast=True)
            if created.get("size") is not None and int(created["size"]) != size:
                raise ProviderError(
                    f"云端文件校验失败：期望 {size} 字节，实际 {created['size']} 字节", "API_ERROR"
                )

        try:
            _create(uploadid)
        except ProviderError:
            if skipped == 0:
                raise
            # 分片秒传未被服务端认可（或空 block_list 语义差异）：
            # 强制重新 locateupload，重新 precreate 并全量上传后再 create，保证文件完整。
            with self._servers_lock:
                self._upload_servers = []
            pre2 = _precreate()
            if pre2.get("return_type") == 2:
                if progress:
                    progress(size, size)
                return
            uploadid2 = pre2.get("uploadid")
            if not uploadid2:
                raise ProviderError("兜底重传时 precreate 未返回 uploadid", "API_ERROR")
            servers2 = self._locate_servers(remote_path, uploadid2, force=True)
            self._upload_slices(
                local_path, remote_path, uploadid2, blocks,
                list(range(total_blocks)), servers2, size, slice_size, workers, payload, progress, 0,
            )
            _create(uploadid2)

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
