# -*- coding: utf-8 -*-
"""URL 解析方案清单（「查看解析方案」抽屉的数据源）。

只描述方案名称、适用场景与匹配规则，不暴露任何实现代码。
新增解析方案时同步在 SCHEMES 里登记，抽屉自动展示。
"""
from __future__ import annotations

# group: single=单视频 / list=普通列表 / series=剧集列表 / common=通用与兜底
SCHEMES: list[dict] = [
    {
        "id": "vod_series",
        "group": "series",
        "name": "VOD 剧集站 · 线路 / 季 / 选集",
        "desc": "识别影视聚合站播放页，从站点 JSON 接口解析出多条线路，选定线路后按「第几季」分栏列出全部选集；支持线路画质与延迟展示、跨季同名区分。",
        "match": "/player/movie/<id> 或 /player/tv/<id> 形式的播放页（同类站点通用）",
        "scopes": ["单视频", "普通列表", "剧集列表"],
        "is_new": True,
    },
    {
        "id": "single_ytdlp",
        "group": "single",
        "name": "单视频通用解析",
        "desc": "用 yt-dlp 提取单个视频的标题、作者、封面、时长、分辨率与媒体直链，并在下载预览对话框里展示确认。",
        "match": "常规视频详情页链接（自动识别平台 / 自动选用已保存凭证）",
        "scopes": ["单视频"],
    },
    {
        "id": "direct_media",
        "group": "single",
        "name": "媒体直链解析",
        "desc": "直接下载 m3u8 / mp4 / mkv 等直链地址，不做页面解析；适用于已经拿到真实媒体地址的场景。",
        "match": "以 http(s) 开头、指向媒体文件的直链",
        "scopes": ["单视频"],
    },
    {
        "id": "generic_web",
        "group": "single",
        "name": "TS 分片列表解析合并方案",
        "desc": "通用模式专有兜底：页面不直接暴露视频地址时，自动分析 HTML 与内联/外链脚本里的接口线索，结合页面 ID 发现播放接口（接口名不固定，靠内容特征识别，GET 不通自动改 POST JSON）；递归读取接口 JSON，提取 m3u8 / TS 分片列表 / 媒体直链，并把 id、timestamp、key、auth 等参数转发到下一跳，接口返回的 CDN 鉴权头透传给后续媒体请求。支持完整 m3u8（master 自动选最高码率、AES-128 加密逐片解密）、JSON 分片列表与 HTML5 媒体标签；每个分片解密后剥离 PKCS#7 填充再顺序合并（保证 188 字节 TS 包对齐），全程写 .part 临时文件并原子转正，取消自动清理；合并完成后若可用 FFmpeg 会自动无损重封装成 MP4，方便播放器与网盘直接打开。直播、SAMPLE-AES/DRM、fMP4、BYTERANGE 等无法保证完整性的流会明确拒绝。yt-dlp 无法解析时自动启用。",
        "match": "页面 JS 调接口获取播放地址的站点；m3u8（含 AES-128 加密）、JSON 格式 TS 分片列表；video/source 标签与 mp4 等直链",
        "scopes": ["单视频", "普通列表"],
        "is_new": True,
    },
    {
        "id": "youtube_playlist",
        "group": "list",
        "name": "YouTube 播放列表 / 频道 / 搜索",
        "desc": "按播放列表、频道主页或搜索关键词拉取视频清单，扁平提取 + 分页加载，支持录入 Cookie 解析受限内容。",
        "match": "youtube.com 播放列表（list=）、频道 / @主页、搜索结果页",
        "scopes": ["普通列表"],
    },
    {
        "id": "bilibili_space",
        "group": "list",
        "name": "哔哩哔哩空间投稿列表",
        "desc": "按 UP 主空间拉取全部投稿，使用 wbi 签名与游客指纹轮换降低风控概率，支持分页。",
        "match": "space.bilibili.com/<uid> 及其投稿页",
        "scopes": ["普通列表"],
    },
    {
        "id": "douyin_user",
        "group": "list",
        "name": "抖音博主主页列表",
        "desc": "解析博主主页全部作品，使用 ABogus + WebSign 双签名客户端模拟网页请求，支持分页。",
        "match": "douyin.com/user/<sec_user_id> 博主主页",
        "scopes": ["普通列表"],
    },
    {
        "id": "douyin_search",
        "group": "list",
        "name": "抖音关键词搜索列表",
        "desc": "按关键词解析抖音搜索结果的视频清单，同样走双签名客户端，支持分页加载。",
        "match": "douyin.com/search/<关键词> 搜索页",
        "scopes": ["普通列表"],
    },
    {
        "id": "xhs_user",
        "group": "list",
        "name": "小红书用户主页列表",
        "desc": "解析用户主页笔记列表，优先读取页面 SSR 初始状态兜底（首页约 30 条），无需额外签名运行时。",
        "match": "xiaohongshu.com/user/profile/<id> 用户主页",
        "scopes": ["普通列表"],
    },
    {
        "id": "xhs_search",
        "group": "list",
        "name": "小红书关键词搜索列表",
        "desc": "按关键词解析小红书搜索结果中的视频 / 笔记条目，走 SSR 兜底通道。",
        "match": "xiaohongshu.com/search_result?keyword=… 搜索页",
        "scopes": ["普通列表"],
    },
    {
        "id": "flat_ytdlp",
        "group": "common",
        "name": "通用列表兜底解析",
        "desc": "未命中任何专用规则时，用 yt-dlp 的扁平提取能力尝试解析页面内的视频合集（B 站收藏夹 / 合集 / 系列等）。",
        "match": "其他包含多个视频条目的页面地址",
        "scopes": ["普通列表"],
    },
    {
        "id": "line_first",
        "group": "common",
        "name": "线路优先探测",
        "desc": "所有下载模式通用的前置步骤：先尝试判断页面是否区分「线路」，有则先展示线路清单让用户选择，选定后再解析该线路对应的直链或列表；没有线路则直接进入对应解析方案。",
        "match": "对所有链接自动执行，探测失败静默回退，不影响原有解析",
        "scopes": ["单视频", "普通列表", "剧集列表"],
        "is_new": True,
    },
]

GROUP_LABELS = {
    "series": "剧集列表解析",
    "single": "单视频解析",
    "list": "普通列表解析",
    "common": "通用与兜底",
    # v1.36.0：插件扩展分组。仅当 plugins/ 中存在贡献 schemes 的插件时该组才有内容；
    # 空插件目录时下方 if items 会跳过，抽屉保持与旧版完全一致，不显示任何扩展说明。
    "plugin": "插件扩展解析方案",
}


def scheme_list() -> dict:
    """返回抽屉所需结构（按分组，带数量统计）；v1.36.0 起合并插件贡献的方案。"""
    from .. import plugins as plugin_hub  # 局部导入，避免模块加载期循环依赖

    all_schemes = list(SCHEMES) + plugin_hub.scheme_items()
    groups = []
    for gid, label in GROUP_LABELS.items():
        items = [s for s in all_schemes if s.get("group") == gid]
        if items:
            groups.append({"id": gid, "label": label, "items": items})
    return {"total": len(all_schemes), "groups": groups}
