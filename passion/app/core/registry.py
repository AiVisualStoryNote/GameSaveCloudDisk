"""Provider 工厂：按网盘 ID + 生效 Cookie 构造适配器实例。"""
from typing import Optional

from ..providers.baidu import BaiduProvider
from ..providers.base import CloudProvider, ProviderError
from ..providers.quark import QuarkProvider
from .credential_store import credential_store

PROVIDERS = {"baidu": BaiduProvider, "quark": QuarkProvider}


def get_provider(cloud: str, alias: Optional[str] = None) -> CloudProvider:
    """构造网盘适配器：alias 为项目级指定，缺省回退网盘默认选用项。"""
    cls = PROVIDERS.get(cloud)
    if not cls:
        raise ProviderError(f"未知网盘 {cloud}")
    record = credential_store.get_effective(cloud, alias)
    if not record:
        raise ProviderError("尚未配置 Cookie 凭据，请先在 Cookie 管理中添加并选用", "NEED_CREDENTIAL")

    def refresh(name: str, value: str):
        credential_store.update_cookie_field(cloud, record["alias"], name, value)

    return cls(record, on_cookie_refresh=refresh)


def cloud_display(cloud: str) -> str:
    return {"baidu": "百度网盘", "quark": "夸克网盘"}.get(cloud, cloud)
