"""网盘适配器抽象基类与统一错误。"""
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Callable, Optional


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
        """删除网盘文件夹（含其全部内容）；根目录必须拒绝删除。"""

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

    # ---------- 工具 ----------
    @staticmethod
    def timestamp() -> str:
        """时间戳：YYYYMMDD_HHMMSS_mmm（毫秒三位）。"""
        import datetime

        now = datetime.datetime.now()
        return f"{now.strftime('%Y%m%d_%H%M%S')}_{now.microsecond // 1000:03d}"
