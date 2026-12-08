"""网盘适配器抽象基类与统一错误。"""
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional


# ---------------------------------------------------------------------------
# 分享转存统一数据结构（v1.37.0）
# 三家网盘的分享协议差异全部封装在 provider 的 share_items / transfer_items 里，
# 上层 core/secret_transfer.py 只认识这两个结构，因此三家编排逻辑完全一致。
# ---------------------------------------------------------------------------
@dataclass
class ShareItem:
    """分享内的一个条目（文件或文件夹）。"""

    id: str                       # 百度 fs_id / 夸克 fid / 迅雷 file id
    name: str
    is_dir: bool = False
    token: str = ""               # 夸克 share_fid_token（转存必需）
    parent: str = ""              # 分享内父目录标识（百度 dir 路径 / 夸克 pdir_fid / 迅雷 parent_id）
    ancestors: list = field(default_factory=list)  # 迅雷分享内祖先链


@dataclass
class ShareSnapshot:
    """一次分享解析的结果快照。

    folder     : 分享根目录下唯一的顶层文件夹（转存整目录时用）
    readmes    : 该文件夹内 README 类文件（更新已有目录时只转存这些）
    context    : provider 私有上下文（stoken / pwd_id / sekey / share_id / pass_code_token…）
    """

    folder_name: str
    folder: ShareItem
    readmes: list = field(default_factory=list)
    context: dict = field(default_factory=dict)


class ProviderError(Exception):
    """网盘适配器统一异常。code: NEED_CREDENTIAL / CREDENTIAL_EXPIRED / NOT_FOUND / CONFLICT / API_ERROR"""

    def __init__(self, message: str, code: str = "API_ERROR"):
        super().__init__(message)
        self.message = message
        self.code = code


class CloudProvider(ABC):
    """目录标识（handle）：百度为网盘绝对路径，夸克为 fid。前端不感知差异。"""

    cloud = ""  # "baidu" | "quark" | "xunlei"
    cloud_name = ""
    root_handle = None  # 各 Provider 的根目录 handle；None 时由调用方沿用旧规则

    def __init__(self, record: dict, on_cookie_refresh: Optional[Callable[[str, str], None]] = None):
        # record: credential_store 的一条记录 {alias, raw, fields, ...}
        self.record = record
        self.alias = record.get("alias", "")
        self.on_cookie_refresh = on_cookie_refresh

    capabilities = {
        "search": "client",  # client=前端过滤 / server=服务端搜索 / none
        "download": False,
        "capacity": False,
    }

    # ---------- 基本能力 ----------
    @abstractmethod
    def test(self) -> dict:
        """凭据有效性检测，失败抛 ProviderError。"""

    @abstractmethod
    def account_info(self) -> dict:
        """账号信息：{name?, total, used}（字节）。"""

    @abstractmethod
    def list_dir(self, handle: str) -> list[dict]:
        """目录列表，节点 {id, name, is_dir, size, mtime}。"""

    @abstractmethod
    def mkdir(self, parent_handle: str, name: str) -> str:
        """创建文件夹，返回新目录 handle。"""

    @abstractmethod
    def delete_same_names(self, target_handle: str, names: list[str]) -> list[str]:
        """删除目标目录内的同名项（覆盖模式专用），返回实际删除的名称。"""

    @abstractmethod
    def delete_dir(self, handle: str) -> None:
        """删除网盘节点（文件或文件夹，文件夹含其全部内容）；根目录必须拒绝删除。"""

    @abstractmethod
    def upload_file(
        self,
        local_path: Path,
        target_handle: str,
        remote_name: str,
        progress: Optional[Callable[[int, int], None]] = None,
    ) -> None:
        """上传单个文件；progress(done_bytes, total_bytes)。"""

    @abstractmethod
    def download_file(
        self,
        remote_handle: str,
        local_path: Path,
        progress: Optional[Callable[[int, int], None]] = None,
    ) -> None:
        """下载单个远端文件到本地（流式覆盖写入）；remote_handle 为文件自身 handle
        （百度=完整路径，夸克=fid）；progress(done_bytes, total_bytes)。"""

    @abstractmethod
    def search(self, dir_handle: str, keyword: str) -> list[dict]:
        """目录内搜索（能力不支持时返回空列表）。"""

    def download_links(self, remote_handle: str) -> list[dict]:
        """返回可直接 GET 的临时下载直链候选（播放器云盘流代理用）。

        每项形如 {"url": str, "headers": dict}；headers 必须自带该网盘所需的
        Cookie / User-Agent / Referer。直链带签名会过期，由调用方缓存与刷新。
        默认不支持的 Provider 抛出 ProviderError，避免静默失败。
        """
        raise ProviderError(f"{self.cloud_name}暂不支持在线播放直链", "API_ERROR")

    # ---------- 分享转存（v1.37.0）----------
    def share_items(self, share_url: str, pwd: str) -> ShareSnapshot:
        """解析官方分享链接，返回顶层文件夹与其中 README 条目。

        只读取公开分享数据，不改动用户网盘；失败抛 ProviderError 由上层降级。
        """
        raise ProviderError(f"{self.cloud_name}暂不支持分享链接转存", "API_ERROR")

    def share_children(self, snapshot: ShareSnapshot, item: ShareItem) -> list:
        """列出分享内某个目录的直接子项（文件 + 文件夹），v1.49.0 自动更新用。

        与 share_items 只挑 README 不同，这里返回完整子项清单，便于在分享里
        定位「版本号目录 / 版本 ZIP」后再转存。只读，不改动用户网盘。
        """
        raise ProviderError(f"{self.cloud_name}暂不支持读取分享目录", "API_ERROR")

    def transfer_items(self, items: list, target_handle: str, snapshot: ShareSnapshot) -> None:
        """把 snapshot 中的指定分享条目转存到用户网盘的 target_handle 目录。

        必须等到服务端任务真正完成才返回（夸克 / 迅雷为异步任务，需轮询确认）。
        """
        raise ProviderError(f"{self.cloud_name}暂不支持分享链接转存", "API_ERROR")

    # ---------- 开发者同账号直取（v1.54.0）----------
    def share_owner_is_self(self, snapshot: ShareSnapshot) -> bool:
        """判断当前 Cookie 登录账号是否就是该分享的创建者本人。

        同账号时网盘不允许「把自己创建的分享转存到自己网盘」，插件安装需改为
        从开发者网盘里的实际存放目录直接读取。默认返回 False：无法判断时一律
        保持普通用户的「解析分享 → 转存 → 下载」链路，绝不误判。
        """
        return False

    def resolve_dir_path(self, path: str) -> str:
        """把人类可读的网盘目录路径解析成该 provider 的目录 handle。

        百度 handle 是绝对路径（由 BaiduProvider 覆盖为直接规范化，省去逐级请求）；
        夸克 handle 是 fid，需从根目录逐级列目录解析（由 QuarkProvider 覆盖）。
        默认实现按逐级列目录解析，任何一级找不到都抛 NOT_FOUND。
        """
        parts = [p for p in str(path or "").split("/") if p]
        cur = self.root_handle or ""
        for part in parts:
            hit = None
            for n in self.list_dir(cur):
                if n["name"] == part and n["is_dir"]:
                    hit = n
                    break
            if not hit:
                raise ProviderError(f"网盘目录不存在：{path}", "NOT_FOUND")
            cur = hit["id"]
        return cur

    # ---------- 工具 ----------
    @staticmethod
    def timestamp() -> str:
        """时间戳：YYYYMMDD_HHMMSS_mmm（毫秒三位）。"""
        import datetime

        now = datetime.datetime.now()
        return f"{now.strftime('%Y%m%d_%H%M%S')}_{now.microsecond // 1000:03d}"
