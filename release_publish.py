"""GitHub Release 发布：分卷上传 + 重试 + 校验（仅 GitHub，Gitee 已弃用）。

为什么分卷
----------
发布包约 475 MiB（DLSS 5 引擎 DLL 占大头），单个 Release 附件虽然未超 GitHub
2 GB 上限，但一次 475 MiB 的 PUT 在国内网络下极易中途断开，且 GitHub 的资产
上传接口不支持断点续传——断了只能整包重来。切成 ~95 MiB 的分卷后：
- 单卷失败只需重传该卷，成功率高得多；
- 客户端自动更新逐卷下载（每卷独立断点账本），失败代价同样被压到单卷；
- 每卷都有独立 SHA256，便于核对。

用法
----
    python pack_release.py                      # 先产出 out_exe/DLVPlayer_Windows_v<ver>.zip
    python release_publish.py --dry-run         # 只打印将上传哪些分卷
    python release_publish.py                   # 默认按 95 MiB 分卷上传
    python release_publish.py --split 0         # 不分卷，直接上传完整 ZIP

Token 来源：环境变量 GITHUB_TOKEN 优先，否则从 git credential manager 读取
（`git credential fill`），绝不写入任何文件、也不打印。
"""
import argparse
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "out_exe"
REPO = "AiVisualStoryNote/GameSaveCloudDisk"
API = f"https://api.github.com/repos/{REPO}"
UPLOAD = f"https://uploads.github.com/repos/{REPO}"
CHUNK_MB = 95


def _token() -> str:
    tok = os.environ.get("GITHUB_TOKEN", "").strip()
    if tok:
        return tok
    try:
        r = subprocess.run(
            ["git", "credential", "fill"],
            input="protocol=https\nhost=github.com\n\n",
            capture_output=True, text=True, encoding="utf-8", timeout=20, cwd=str(ROOT),
        )
        for line in (r.stdout or "").splitlines():
            if line.startswith("password="):
                return line.split("=", 1)[1].strip()
    except Exception as e:  # noqa: BLE001
        print(f"读取 git 凭据失败：{e}")
    return ""


def _headers(token: str) -> dict:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "GameSaveCloudDisk-Release",
    }


def _release_notes(ver: str) -> str:
    """从 .versions/<ver>.json 生成发布说明。"""
    path = ROOT / ".versions" / f"{ver}.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return f"# GameSaveCloudDisk v{ver}\n"
    lines = [f"# GameSaveCloudDisk v{ver}", "", f"**{data.get('title', '')}**", "", data.get("summary", ""), "", "## 变更"]
    for c in data.get("changes") or []:
        lines.append(f"- `{c.get('type', 'chore')}` {c.get('desc', '')}")
    lines += ["", "## 安装说明", "",
              "1. Windows 下载本页的 `DLVPlayer_Windows_v%s.zip`；若你的程序版本较旧、只识别旧命名，"
              "请改用同内容等价的 `GameSaveCloudDisk_v%s.zip`（两个包 SHA256 相同，二选一即可）。"
              "两个包均不含插件；Mac 用户请下载 `DLVPlayer_macOS_v%s_<架构>.zip`。"
              "下载后用 7-Zip / WinRAR 解压；" % (ver, ver, ver),
              "2. 双击 `DLVPlayer启动器.exe` 启动，浏览器自动打开管理页面；",
              "3. 插件（DLSS 5 神经渲染增强 / FFmpeg 转码组件 / 站点解析等）**不在 GitHub 分发**——"
              "在界面左栏点「插件安装 / 更新插件」，选择百度或夸克网盘即可从官方分享自动转存下载并安装；",
              "4. 不安装任何插件也不影响存档备份、网盘管理与通用下载。", "",
              "程序内「自动更新」可直接升级本工具包并自动重启服务。"]
    return "\n".join(lines)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for c in iter(lambda: f.read(1024 * 1024), b""):
            h.update(c)
    return h.hexdigest()


def _split_zip(zip_path: Path, chunk_mb: int) -> list:
    """按 chunk_mb 切分；同名分卷已存在且大小一致时复用（幂等）。"""
    if chunk_mb <= 0:
        return [zip_path]
    size = zip_path.stat().st_size
    chunk = chunk_mb * 1024 * 1024
    parts = []
    with open(zip_path, "rb") as src:
        idx = 1
        while True:
            data = src.read(chunk)
            if not data:
                break
            part = zip_path.with_name(f"{zip_path.name}.{idx:03d}")
            if not part.exists() or part.stat().st_size != len(data):
                part.write_bytes(data)
            parts.append(part)
            idx += 1
    print(f"已切分为 {len(parts)} 个分卷（原包 {size / 1024 / 1024:.1f} MiB，每卷 {chunk_mb} MiB）")
    return parts


def _find_release(s: requests.Session, tag: str):
    r = s.get(f"{API}/releases/tags/{tag}", timeout=30)
    if r.status_code == 200:
        return r.json()
    if r.status_code == 404:
        return None
    raise RuntimeError(f"查询 Release 失败 HTTP {r.status_code}: {r.text[:200]}")


def _ensure_release(s: requests.Session, tag: str, body: str) -> dict:
    rel = _find_release(s, tag)
    if rel:
        r = s.patch(f"{API}/releases/{rel['id']}", json={"body": body}, timeout=30)
        if r.status_code != 200:
            print(f"更新发布说明失败 HTTP {r.status_code}（继续上传资产）")
        return rel
    payload = {"tag_name": tag, "name": tag, "body": body, "draft": False, "prerelease": False}
    r = s.post(f"{API}/releases", json=payload, timeout=60)
    if r.status_code not in (200, 201):
        raise RuntimeError(f"创建 Release 失败 HTTP {r.status_code}: {r.text[:300]}")
    return r.json()


def _delete_asset(s: requests.Session, asset_id: int) -> None:
    r = s.delete(f"{API}/releases/assets/{asset_id}", timeout=30)
    if r.status_code not in (204, 404):
        print(f"删除旧资产 {asset_id} 失败 HTTP {r.status_code}")


def _upload(s: requests.Session, release_id: int, path: Path, retries: int = 4) -> dict:
    """上传单个资产（流式 PUT），失败指数退避重试。

    单连接跨境上行常被压到 1 Mbps 左右，多卷并行能显著提高总吞吐，
    因此 release_publish 默认并行上传（每线程独立 Session）。
    """
    name = path.name
    q = urllib.parse.urlencode({"name": name})
    last = ""
    for attempt in range(1, retries + 1):
        started = time.monotonic()
        try:
            with open(path, "rb") as f:
                r = s.post(
                    f"{UPLOAD}/releases/{release_id}/assets?{q}",
                    headers={"Content-Type": "application/octet-stream"},
                    data=f, timeout=(30, 3600),
                )
            if r.status_code in (200, 201):
                cost = time.monotonic() - started
                mb = path.stat().st_size / 1024 / 1024
                print(f"  ✓ {name}（{mb:.0f} MiB，{cost:.0f}s，{mb / max(cost, 1):.2f} MiB/s）", flush=True)
                return r.json()
            last = f"HTTP {r.status_code}: {r.text[:200]}"
        except requests.RequestException as e:
            last = f"{e.__class__.__name__}: {e}"
        wait = min(60, 4 * (2 ** (attempt - 1)))
        print(f"  ! {name} 第 {attempt} 次失败（{last}），{wait}s 后重试", flush=True)
        time.sleep(wait)
    raise RuntimeError(f"{name} 上传失败：{last}")


def _upload_one(token: str, release_id: int, path: Path) -> dict:
    """独立 Session 上传（requests.Session 非线程安全）。"""
    s = requests.Session()
    s.headers.update(_headers(token))
    return _upload(s, release_id, path)


def _remote_assets(s: requests.Session, release_id: int) -> dict:
    """已完成的远程资产（只认 state=uploaded）。

    注意：上传中断时 GitHub 会先建一条 `state=pending` 的资产记录并带上最终大小，
    若只看 size 会误判「已上传完成」而跳过，最终缺卷。必须过滤 state。
    """
    r = s.get(f"{API}/releases/{release_id}/assets?per_page=100", timeout=30)
    r.raise_for_status()
    return {
        a["name"]: a for a in r.json()
        if str(a.get("state") or "").lower() == "uploaded"
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="GameSaveCloudDisk GitHub Release 发布（分卷上传）")
    ap.add_argument("--version", default="", help="版本号，缺省取 .versions 最新")
    ap.add_argument("--split", type=int, default=CHUNK_MB, help="分卷大小 MiB，0 表示不分卷")
    ap.add_argument("--parallel", type=int, default=3, help="并行上传卷数（默认 3）")
    ap.add_argument("--dry-run", action="store_true", help="只打印计划，不上传")
    args = ap.parse_args()

    sys.path.insert(0, str(ROOT / "passion"))
    from app.core import version as version_core

    ver = args.version.strip() or version_core.current()["version"]
    tag = f"v{ver}"
    # v1.70.1：新旧两个命名各一个包（内容字节完全一致），两个都上传 Release。
    # 新客户端优先取 DLVPlayer_Windows_v，老客户端只认 GameSaveCloudDisk_v，
    # 两边都能在 Release 里找到自己认得的包并正常升级。
    zip_names = [f"DLVPlayer_Windows_v{ver}.zip", f"GameSaveCloudDisk_v{ver}.zip"]
    packages = [OUT_DIR / name for name in zip_names]
    missing = [str(p) for p in packages if not p.is_file()]
    if missing:
        print("错误：找不到发布包 " + "、".join(missing) + "，请先运行 python pack_release.py")
        return 1

    print(f"版本：{tag}")
    plan: list[tuple[Path, list, str]] = []  # (完整包, 分卷列表, 完整包 SHA)
    for zp in packages:
        parts = _split_zip(zp, args.split)
        full_sha = _sha256(zp)
        plan.append((zp, parts, full_sha))
        print(f"发布包：{zp}（{zp.stat().st_size / 1024 / 1024:.1f} MiB）  SHA256：{full_sha}")

    token = _token()
    if not token and not args.dry_run:
        print("错误：未获取到 GitHub Token（设置 GITHUB_TOKEN 或配置 git 凭据）")
        return 1

    if args.dry_run:
        for zp, parts, full_sha in plan:
            for p in parts:
                print(f"  计划上传：{p.name}（{p.stat().st_size / 1024 / 1024:.1f} MiB）")
        return 0

    s = requests.Session()
    s.headers.update(_headers(token))
    rel = _ensure_release(s, tag, _release_notes(ver))
    print(f"Release #{rel['id']} 就绪：{rel['html_url']}")

    sums = []
    remote = _remote_assets(s, rel["id"])
    pending = []
    for zp, parts, full_sha in plan:
        # 单个完整包：一行即可（分卷时另记「合并后完整包」+ 各分卷 digest）
        if len(parts) == 1:
            sums.append(f"{full_sha}  {zp.name}")
        else:
            sums.append(f"{full_sha}  {zp.name}（合并后完整包）")
        for p in parts:
            digest = _sha256(p)
            sums.append(f"{digest}  {p.name}")
            old = remote.get(p.name)
            if old:
                if old.get("size") == p.stat().st_size:
                    print(f"  = {p.name} 已存在且大小一致，跳过", flush=True)
                    continue
                _delete_asset(s, old["id"])
            pending.append(p)
    if pending:
        print(f"开始上传 {len(pending)} 个资产（并行 {args.parallel}）…", flush=True)
        with ThreadPoolExecutor(max_workers=max(1, args.parallel)) as pool:
            list(pool.map(lambda p: _upload_one(token, rel["id"], p), pending))

    sums_path = OUT_DIR / f"SHA256SUMS_v{ver}.txt"
    sums_path.write_text("\n".join(sums) + "\n", encoding="utf-8")
    old = _remote_assets(s, rel["id"]).get(sums_path.name)
    if old:
        _delete_asset(s, old["id"])
    _upload(s, rel["id"], sums_path)

    final = _remote_assets(s, rel["id"])
    print("\n远程资产核对：")
    for name, a in sorted(final.items()):
        print(f"  {a['size'] / 1024 / 1024:9.1f} MiB  {name}")
    print(f"\nRelease：{rel['html_url']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
