# API 接口说明文档 — GameSaveCloudDisk

> 版本：v1.9 ｜ 日期：2026-12-02 ｜ 基于实际实现代码整理（passion/app/api/），全部接口已在 Swagger 实测通过
>
> v1.42.0 变更：新增备份历史批量删除（5.7 启动任务 / 5.8 查询进度），三网盘统一——先递归删除本地快照文件夹再删历史记录，逐条日志与进度，单条失败保留记录，共享快照只删记录。
>
> v1.9 变更：导入导出纳入 Cookie——导出包新增 credentials.json（全部 Cookie 记录 + 默认选用指针，明文）；导入合并语义（同名覆盖/异名追加/现有不删除/选用指针恢复）；预览与应用响应新增 credentials/cookies 统计。
>
> v1.8 变更：新增全量数据导入导出（6.x）——导出全部项目（注册表 + 配置 + 备份历史快照）为 ZIP 包；导入两段式（预览校验 + 覆盖式合并应用），上传采用原始字节流（octet-stream，零 multipart 依赖）。
>
> v1.4 变更：后台任务幂等加固——调度任务与自动刷新的启停全部幂等（重复启动/重复停止不重复创建、不报错），响应新增 `already_running`/`already_stopped` 标志；修复停止进行中被误判为运行中的竞态。
>
> v1.3 变更：移除追加备份模式，统一覆盖上传——创建项目不再传 `mode`（携带也会被忽略）、`MODE_LOCKED` 错误码删除、Project 对象 `mode` 字段转为历史遗留（不再写入新值）、备份流程一律先删除云端同名旧内容再上传。
>
> v1.2 变更：新增备份历史快照与还原（5.1c/5.1d）；History 条目新增 `snapshot` 字段；save_proj 项目目录新增 `备份历史/` 快照存档。
>
> v1.1 变更：新增跨网盘目录同步（1.6）、一致性时间戳校验（1.7，含 TST 机制说明）、本地路径存在性检查（2.6）；创建项目支持选定备份模式且创建后锁定（1.2/1.5）；History 条目与任务对象新增 `stamp` 字段。
>
> Swagger 在线调试：服务启动后访问 `http://127.0.0.1:8765/docs`

---

## 0. 启动与通用约定

### 0.1 启动方式

```
# 工作目录：d:\workspaceComfyui\GameSaveCloudDisk
python\python.exe passion\run.py
```

- 监听 `http://127.0.0.1:8765`，启动后自动打开浏览器进入 Web UI；
- Swagger：`http://127.0.0.1:8765/docs`；
- 启动时执行 `scheduler.boot_restore()`：自动恢复上次运行中（run_state=running）的调度任务；开关已关闭或凭据缺失的任务置为停止并在控制台提示。

### 0.2 通用约定

| 项 | 说明 |
|----|------|
| Base URL | `http://127.0.0.1:8765/api` |
| 内容类型 | 请求/响应均为 JSON（`PUT /cookies/{alias}` 等表单类接口除外） |
| cloud 参数 | 路径中的 `{cloud}` 取值 `baidu` / `quark` / `xunlei`；非法值返回 400 |
| 凭据隔离 | 每个网盘独立 Cookie 库；项目页签可用 `credential_alias` 覆盖该网盘"当前选用"的 Cookie |
| 目录标识 handle | 前端不感知差异：百度传网盘绝对路径（如 `/游戏存档`），夸克传 fid（根目录传 `0` 或空串），迅雷传文件/目录 ID（根目录传空串） |

### 0.3 错误响应结构

两类形态并存：

1. **API 层 HTTPException**（大部分接口）：`HTTP <状态码>` + `{"detail": {"code": "<错误码>", "message": "<面向用户的中文提示>"}}`
2. **全局异常处理器**（ProviderError / ProjectError 直接冒泡时）：`HTTP <状态码>` + `{"code": "...", "message": "..."}`

状态码映射：

| 状态码 | 触发条件 | 错误码示例 |
|--------|---------|-----------|
| 400 | 参数非法 / 业务规则不满足 | `PROJECT_ERROR`、`CREDENTIAL_ERROR`、`EXPLORER_ERROR`、`BAD_REQUEST` |
| 401 | Cookie 缺失或失效 | `NEED_CREDENTIAL`、`CREDENTIAL_EXPIRED` |
| 404 | 项目 / Cookie / 目录不存在 | `NOT_FOUND` |
| 409 | 该页签已有备份任务进行中；同步目录下 `.GameSaveCloudDisk` 被同名文件占用 | `BUSY`、`STAMP_CONFLICT` |
| 502 | 网盘接口调用失败 | `API_ERROR` |

---

## 1. 项目管理（api/projects.py）

### 1.1 `GET /api/projects` — 项目列表

响应：

```json
{"projects": [ <Project对象>, ... ]}
```

**save_proj 目录布局与注册表**（用户数据统一根目录，整体被 .gitignore 忽略）：

```
save_proj/
├── registry.json            # 项目注册表：项目列表只列出登记在册的文件夹（create 登记 / delete 移除；缺失时启动自愈收编已有项目目录）
├── <项目名>/project.json    # 各项目记录
├── <项目名>/备份历史/<YYYYMMDD_HHMMSS>/  # 每次备份的本地快照存档（与备份历史条目 snapshot 字段一一对应，支持一键还原）
├── <项目名>/file_states.json # 文件状态基线（本地变化检测）
├── data/                    # 运行时敏感数据（自 passion/data 迁入，启动时自动迁移旧布局）
│   ├── secret.key           # Fernet 密钥
│   ├── credentials.bin      # Cookie 密文
│   └── logs/
└── Cookie备份/              # 用户手动备份的 Cookie 文档
```

Project 对象结构（存于 `save_proj/<项目名>/project.json`）：

```json
{
  "name": "备份自测",
  "created_at": "2026-11-25 00:30:12",
  "sync_path": "D:\\Saves\\MySaveDir",     // 本地同步目录/文件，未选择时为 null
  "is_file": false,                         // true 表示 sync_path 是单个文件
  "clouds": {
    "baidu": {
      "enabled": false,                     // 定时备份开关
      "credential_alias": "主账号",          // 项目级 Cookie 覆盖；null=用网盘当前选用
      "target_dir": "/游戏存档/_备份测试",    // 百度：网盘绝对路径；未选择时 null
      "target_dir_label": "/游戏存档/_备份测试",
      "mode": "overwrite",                  // 历史遗留字段：旧项目可能为 append；执行时一律按覆盖处理，不再提供修改入口
      "interval": "00:05:00",               // 时:分:秒（兼容旧 MM:SS 存量值），最小 10 秒
      "run_state": "stopped",               // running | stopped（调度状态机持久化）
      "run_started_at": null,
      "last_backup_at": "2026-11-25 01:12:30",
      "last_backup_status": "成功",
      "history": [ <History条目>, ... ]      // 有效备份最近 100 条 + 「无变化」最近 20 条 + 收藏条目（不限量、永不被自动裁剪），新的在前（v1.9.0，v1.11.0 增收藏/别名）
    },
    "quark": { ...同结构，target_dir 为 fid，target_dir_label 为显示路径... }
  }
}
```

History 条目（实测结构）：

```json
{
  "time": "2026-11-25 01:12:30",
  "source": "手动",            // 手动 | 定时
  "mode": "覆盖",              // 固定"覆盖"（下载恢复为"下载恢复"）；v1.3 前旧条目可能为"追加"（历史事实，原样保留显示）
  "result": "成功",            // 成功 | 部分成功 | 失败
  "message": "备份完成：3 个文件",
  "duration_s": 70.8,
  "files": 3,
  "stamp": "TST_20261125_093223_711",  // 本次备份写入的一致性时间戳文件名；时间戳凭证缺失时为 null
  "snapshot": "20261125_162129",       // 本次备份的本地快照目录名（save_proj/<项目名>/备份历史/<snapshot>/）；v1.5.0 前的旧条目无此字段
  "favorite": false,                   // 收藏开关（v1.11.0）：已收藏条目不参与自动裁剪、不占保留名额，永久保留；旧条目读时补 false
  "alias": ""                          // 别名（v1.11.0）：默认空，≤60 字，可用于备份历史模糊搜索；旧条目读时补 ""
}
```

### 1.2 `POST /api/projects` — 创建项目

请求体：`{"name": "我的存档"}`

- 名称规则：非空、≤64 字符、不含 `\ / : * ? " < > |`、不可为 `.`/`..`、全库唯一（重名返回 400）；
- 备份方式固定为**覆盖上传**（v1.31.0 路径语义统一）：每次备份先清空云端**备份目标目录内的全部现有子项**（删除范围由各 Provider 的 `delete_same_names` 限定在该目标目录内，绝不越界），再把本地同步目录**下的内容**直接上传到该目标目录——不再创建一层与同步目录同名的外壳文件夹，百度 / 夸克 / 迅雷三家统一；一致性时间戳 `.GameSaveCloudDisk` 仍写在目标目录下并在覆盖后重建。恢复侧兼容旧版云端 `目标目录/同步目录名/内容` 结构，仅当该同名目录是唯一非时间戳顶层项时才剥壳，避免把新版中正常的同名子目录误判为外壳（旧版本可在备份历史中一键还原）。旧客户端携带 `mode` 字段会被 Pydantic 静默忽略（Project 对象中 `mode` 为历史遗留字段，新项目固定写 `overwrite`）；
- 项目以 `save_proj/<名称>/` 目录形式存在，**创建后不可改名**。

响应：`{"project": <Project对象>}`

### 1.3 `DELETE /api/projects/{name}` — 删除项目

- 删除前自动停止该项目全部页签的调度任务；
- 仅删除 `save_proj` 一级子目录（安全兜底），**不影响网盘文件**。

响应：`{"ok": true}`

### 1.4 `GET /api/projects/{name}` — 项目详情

响应：`{"project": <Project对象>}`；不存在返回 404。

响应中 `project.snapshot_summary` 为仅接口附加字段（不写入 project.json）：`{"count": <快照份数>, "bytes": <快照总字节>, "dir": "<快照根目录绝对路径>"}`，供前端备份历史区"本地记录"提示条展示。

### 1.5 `PATCH /api/projects/{name}/config` — 更新配置

请求体（所有字段可选，按需携带）：

```json
{
  "sync_path": "D:\\Saves\\MySaveDir",   // 更新本地同步路径
  "is_file": false,                       // sync_path 是否为单文件
  "rename_conflict": false,               // .GameSaveCloudDisk 冲突时用户已确认改名（见下方说明）
  "cloud": "quark",                       // 携带时必须同时携带 cloud_patch
  "cloud_patch": {
    "enabled": true,                      // 关闭(false)时联动停止该页签调度任务
    "credential_alias": "备用账号",        // 项目级 Cookie 覆盖
    "target_dir": "deb2d324b89e4d5eb7c59ad6ddfdc4ef",
    "target_dir_label": "/游戏存档/_备份测试",
    "interval": "00:10:00"                // 时:分:秒 格式（兼容 MM:SS 输入），最小 10 秒
  }
}
```

- **备份模式（v1.3 已移除）**：`cloud_patch` 中不再接受 `mode` 字段，携带会被静默忽略（不再返回 400）；备份方式固定为覆盖上传，前端备份设置中仅展示"备份方式"提示；
- **一致性时间戳文件夹**：目录项目的 `sync_path` 更新时自动在同步目录下创建隐藏文件夹 `.GameSaveCloudDisk`（Windows 下 attrib +h）。若该名称被一个**文件**占用：
  - `rename_conflict=false`（默认）→ 不保存任何变更，返回 409 `STAMP_CONFLICT`（前端弹确认框询问是否改名）；
  - `rename_conflict=true` → 将占用文件改名为 `.GameSaveCloudDisk_replaced_<时间戳>`，再创建隐藏文件夹；
  - 若同名路径已是目录则直接复用，不视为冲突。

响应：`{"project": <更新后的Project对象>, "cloud_cfg": <更新后的页签配置>}`（cloud_cfg 仅在携带 cloud+cloud_patch 时返回）

### 1.6 `POST /api/projects/{name}/cloud-sync-target` — 同步目录到其他网盘

把当前页签的备份目标目录**结构**同步到另一个网盘（只同步文件夹层级，不复制任何文件内容）：

- 按显示路径（`target_dir_label`，`/段1/段2` 格式）在另一网盘**逐级检查**：已存在同名文件夹则复用、不做任何改动；缺失则自动新建；
- 目标是保证每个网盘的备份目标目录层级保持一致；
- 同步完成后自动把另一网盘页签的 `target_dir`/`target_dir_label` 设置为该目录；
- 两页签已指向同一显示路径时幂等返回 `already=true`，不做任何操作；
- 源页签未设置目标目录、或目标为网盘根目录时返回 400；另一网盘凭据缺失/失效时返回 401，调用失败返回 502。

请求体：`{"cloud": "baidu", "target_cloud": "xunlei"}`（源页签；`target_cloud` 可选，指定目标网盘，须与 `cloud` 不同，非法值回退自动选择；未携带时两网盘时代自动取另一网盘、三网盘时代取配置中下一个可用网盘）

响应含 `other_name`（目标网盘显示名，v1.15.0 新增）。

响应（实测）：

```json
{
  "cloud": "quark",
  "target_dir": "deb2d324b89e4d5eb7c59ad6ddfdc4ef",
  "target_dir_label": "/游戏存档/_备份测试",
  "created": ["游戏存档", "_备份测试"],   // 本次新建的层级的名称；全部复用时为 []
  "already": false,
  "cloud_cfg": { ...更新后的另一页签配置... }
}
```

### 1.7 `GET /api/projects/{name}/consistency?cloud=baidu` — 一致性时间戳校验

校验本地与云端备份内容是否来自同一次备份（时间戳完全相同才算一致）。

**TST 时间戳机制**（实现于 project_store.py / engine.py）：

1. 目录项目设置同步目录时，自动在其下创建隐藏文件夹 `.GameSaveCloudDisk`；
2. 每次备份（立即/定时）**开始前**：删除本地 `.GameSaveCloudDisk` 内旧 `TST_*` 文件，新建 `TST_<YYYYMMDD_HHMMSS_mmm>`（文件名即时间戳，无需读取内容）；
3. 文件上传完成后：把该 TST 文件上传到网盘备份目标目录内的 `.GameSaveCloudDisk` 文件夹（覆盖上传：目标目录内**全部原有子项**已先清空，`.GameSaveCloudDisk` 由备份末尾的 `_ensure_stamp_dir` 重新创建）；
4. 一致性判定：本地与云端 `.GameSaveCloudDisk` 内字典序最大的 `TST_*` 文件名相同 → 一致。

响应字段：

```json
{
  "cloud": "baidu",
  "local_stamp": "TST_20261125_093223_711",   // 本地最新时间戳文件名，无则 null
  "cloud_stamp": "TST_20261125_093223_711",   // 云端最新时间戳文件名，无则 null
  "consistent": true,                          // true 一致 | false 不一致 | null 无法校验
  "reason": ""                                 // 无法校验或不一致时的中文说明
}
```

网盘接口调用失败返回 502；TST 上传失败不中断备份（任务标记部分成功并在 message 中提示"时间戳上传失败，一致性凭证缺失"）。

---

## 2. 本地资源管理器（api/explorer.py）

### 2.1 `GET /api/local/drives` — 盘符与用户目录

响应：

```json
{
  "drives": [{"letter": "C:", "label": "系统"}, {"letter": "D:", "label": "数据"}],
  "user_dirs": [{"name": "桌面", "path": "C:\\Users\\Mic\\Desktop"}, ...]
}
```

### 2.2 `GET /api/local/list?path=D:\Saves` — 目录列表

响应：

```json
{
  "path": "D:\\Saves",
  "entries": [
    {"name": "MySaveDir", "is_dir": true, "size": 0, "mtime": 1764000000.5},
    {"name": "save.txt", "is_dir": false, "size": 1024, "mtime": 1764000100.0}
  ]
}
```

路径不存在返回 400（`EXPLORER_ERROR`）。

### 2.3 `POST /api/local/mkdir` — 新建文件夹

请求体：`{"parent": "D:\\Saves", "name": "新目录"}` → 响应 `{"path": "D:\\Saves\\新目录"}`

### 2.4 `POST /api/local/delete` — 删除文件/目录

请求体：`{"path": "D:\\Saves\\新目录"}` → 响应 `{"ok": true}`（注意是 POST，不是 DELETE 方法）

### 2.5 `GET /api/local/search?root=D:\Saves&keyword=save` — 递归搜索

响应：`{"entries": [<同 list 条目，含相对路径信息>]}`

### 2.6 `GET /api/local/exists?path=D:\Saves` — 路径存在性检查

用于打开项目时校验同步目录是否仍存在（不存在时前端红色警告并禁用整个网盘区）。

响应：`{"exists": true, "is_dir": true}`；`path` 为空或非法时返回 `{"exists": false, "is_dir": false}`（不报错）。

---

## 3. Cookie 管理库（api/cookies.py，前缀 `/api/cloud/{cloud}`）

### 3.1 `GET /api/cloud/{cloud}/cookies` — Cookie 列表

响应（字段值统一掩码，`raw` 保留原文供编辑对话框回显）：

```json
{
  "cookies": [
    {
      "alias": "主账号",
      "raw": "BDUSS=FhIan5QU...; STOKEN=...",
      "fields_masked": {"BDUSS": "FhIa********（掩码）", "STOKEN": "4c16********"}
    }
  ],
  "current": "主账号"
}
```

### 3.2 `POST /api/cloud/{cloud}/cookies` — 添加 Cookie

请求体：`{"alias": "主账号", "raw": "<完整 Cookie 串>"}`

- 自动解析 Cookie/凭据串为字段表（如百度解析出 BDUSS/STOKEN，夸克解析出 `__pus`/`__puus`/`__kp`/`__kps` 等；迅雷识别 `Authorization: Bearer <JWT>`、纯 JWT、**整段 F12 请求头**或含 `refresh_token` 的 JSON，本地解 payload 补 `user_id`/`exp`，raw 以 JSON 回写）。**v1.31.0 起迅雷长期凭证**：Bearer 是约 12 小时的 `access_token`，凭据生效且无 `refresh_token` 时后端自动以 PKCE 换发长期 `refresh_token` 并回写 `access_token`/`exp`；令牌过期后自动 `grant_type=refresh_token` 续期并轮换，无需用户重贴；解析时 `refresh_token` 不会覆盖已回写的 `access_token`。`x-captcha-token` 为约 5 分钟短期令牌，由 Provider 用内置 `CLIENT_VERSION` / `DEVICE_ID` 与盐链现场生成，不落盘为长期凭证。Cookie 列表对迅雷额外返回 `xunlei_status {has_access_token, has_refresh_token, access_exp, auto_renew}`，前端据此显示「长期有效 · 自动续期」；
- 别名全网盘唯一，重复返回 400（`Cookie 别名 xxx 已存在，请更换名称`）；
- 夸克 Cookie 缺少 `__pus`/`__puus` 字段时，调用接口时报 `NEED_CREDENTIAL`；迅雷凭据缺少 access_token 时同样报 `NEED_CREDENTIAL`。

响应：`{"ok": true, "current": "主账号"}`（首个添加的自动设为当前选用）

### 3.3 `PUT /api/cloud/{cloud}/cookies/{alias}` — 编辑 Cookie

请求体（均可选）：`{"alias": "新别名", "raw": "<新Cookie串>"}` → 响应 `{"ok": true}`

### 3.4 `DELETE /api/cloud/{cloud}/cookies/{alias}` — 删除 Cookie

联动行为：清除所有引用该 Cookie 的项目页签 `credential_alias`（置回 null=跟随网盘当前选用），并停止相关调度任务。

响应：`{"ok": true}`

### 3.5 `POST /api/cloud/{cloud}/cookies/{alias}/select` — 设为当前选用

响应：`{"ok": true, "current": "别名"}`

### 3.6 `POST /api/cloud/{cloud}/cookies/{alias}/check` — 有效性检测

实际调用低风险接口（账号信息）验证。**无论成功失败都返回 200**，以 `ok` 区分：

```json
// 成功
{"ok": true, "account": {"name": "昵称", "total": 2097152000, "used": 104857600, "cloud": "quark"}}
// 失败
{"ok": false, "code": "CREDENTIAL_EXPIRED", "message": "夸克网盘凭据失效（code=32003）：..."}
```

### 3.7 `GET /api/cloud/{cloud}/account` — 当前选用 Cookie 的账号信息

响应：`{"account": {"name": ..., "total": <字节>, "used": <字节>, "cloud": "..."}}`

凭据缺失/失效返回 401。

---

## 4. 网盘浏览（api/cloud.py，前缀 `/api/cloud/{cloud}`）

### 4.1 `GET /api/cloud/{cloud}/nodes?dir=` — 目录列表

`dir`：目录 handle（百度=绝对路径、夸克=fid；根目录传空串或 `0`）。服务端自动分页拉全。

响应：

```json
{
  "dir": "/游戏存档",
  "nodes": [
    {"id": "/游戏存档/_备份测试", "name": "_备份测试", "is_dir": true, "size": 0, "mtime": 1764010000},
    {"id": "/游戏存档/save.zip", "name": "save.zip", "is_dir": false, "size": 5242880, "mtime": 1764010200}
  ]
}
```

- `id` 即该节点的 handle（子目录浏览/选作备份目标时直接回传）；
- 夸克目录判断以 `dir` 布尔字段为准（接口 `file_type` 实测返回数字，不作为依据）。

### 4.2 `POST /api/cloud/{cloud}/mkdir` — 新建网盘文件夹

请求体：`{"parent": "<父目录handle>", "name": "新文件夹"}` → 响应 `{"id": "<新目录handle>"}`

- 夸克同名冲突时视为已存在，返回现有目录 fid；百度同名冲突（errno -8）同样按已存在处理返回目标路径，两者天然幂等；
- 前端「浏览网盘」对话框的「新建项目同名文件夹」按钮即以当前项目名调用本接口（`name=<项目名>`），免手动输入。

### 4.2b `POST /api/cloud/{cloud}/delete` — 删除网盘文件夹（v1.7.0 新增）

请求体：`{"handle": "<节点自身handle>"}` → 响应 `{"ok": true}`

- 删除文件夹及其**全部内容**（百度直接删除、夸克移入回收站，夸克删除任务轮询确认后返回）；
- 根目录拒绝删除（百度 `/`、夸克 `0`、迅雷空串），返回 502 `API_ERROR`「不能删除网盘根目录」；
- 仅支持文件夹（前端「浏览网盘」对话框单击选中文件夹后经二次确认调用；目标为当前备份目录时前端额外警示）。

### 4.3 `GET /api/cloud/{cloud}/search?dir=&keyword=` — 目录内搜索

- 夸克走服务端搜索接口；百度为客户端过滤（能力矩阵 `capabilities.search`）。

响应：`{"nodes": [<同 nodes 条目>]}`

### 4.4 `GET /api/cloud/{cloud}/capabilities` — 能力矩阵

响应：`{"cloud": "quark", "capabilities": {"search": "server", "download": true, "capacity": true}, "cloud_name": "夸克网盘"}`；迅雷为 `{"cloud": "xunlei", "capabilities": {"search": "client", "download": true, "capacity": false}, "cloud_name": "迅雷云盘"}`（无官方容量接口，前端隐藏容量数值）

---

## 5. 备份与调度（api/backup.py）

### 5.1 `POST /api/projects/{name}/backup` — 立即备份

请求体：`{"cloud": "baidu"}`（必填，取值 baidu/quark）

前置条件（不满足返回 400）：项目已选同步目录、该页签已选备份目标文件夹。页签忙时返回 409 `BUSY`。

响应：`{"job_id": "job_1764010000_1"}`

**备份统一逻辑（v1.8.0，手动/定时一致）**：任务启动后按两步执行——

- **第一步：刷新本地文件状态**（自动扫描同步目录并与基线比对，有变化 → 重写本地一致性时间戳 + 更新基线；任务日志记「第一步·本地文件状态」）。独立自动刷新线程/接口已移除，此扫描即原"刷新文件状态"能力的内置化；
- **第二步：一致性预检**，以下条件**全部满足**才跳过备份（任务状态 `skipped`、历史结果「无变化」、前端 Toast「网盘和本地文件完全一致，无需备份」），不删云端、不上传：
  1. 目录项目（单文件项目无一致性凭证，照常备份）；
  2. 本地存在一致性时间戳（首次备份 → 照常备份）；
  3. 云端 `TST_*` 时间戳与本地一致；
  4. 本地文件与基线逐项一致（兜底：第一步扫描失败时仍能拦住漏备）。

任一环节无法确认（云端读取失败、无基线等）都按「不一致」处理照常备份，绝不漏备。

### 5.1b `POST /api/projects/{name}/restore` — 网盘覆盖本地（下载恢复）

请求体：`{"cloud": "baidu"}`（必填，取值 baidu/quark）

前置条件（不满足返回 400）：项目已选同步目录且为文件夹（单文件项目不支持）、该页签已选备份目标、本地同步目录存在。页签忙时返回 409 `BUSY`。

响应：`{"job_id": "..."}`。任务经 `GET /api/backup/tasks` 轮询（job 带 `direction: "download"`）。

恢复行为：
1. 若云端目标目录下存在与同步目录同名的顶层目录（覆盖模式备份结构），自动"剥壳"——下载该目录内部内容映射到本地同步目录根；
2. 逐文件流式下载覆盖本地（百度：PCS+BDUSS 直连；夸克：`file/download` 直链）；
3. 清理本地多余文件（云端没有而本地有的，排除 `.GameSaveCloudDisk`）；
4. 时间戳对齐：云端最新 `TST_*` 文件名写回本地隐藏文件夹，恢复后一致性检查即为"一致"。

备份历史条目：`source: "恢复"`、`mode: "下载恢复"`（同样带 `snapshot` 字段，记录恢复完成时刻的本地快照）。

### 5.1c `GET /api/projects/{name}/snapshot-info?snapshot=20261125_162129` — 备份快照内容预览

查询某次备份的本地快照存档（`save_proj/<项目名>/备份历史/<snapshot>/`）内容统计，还原对话框预览用。

响应：

```json
{"exists": true, "files": 3, "bytes": 5242924}
```

- `exists=false` 时 `files/bytes` 为 0（快照目录已被手动清理）；
- `snapshot` 参数不合法（非 `YYYYMMDD_HHMMSS` 格式）返回 400（防路径穿越）。

### 5.1d `POST /api/projects/{name}/snapshot-restore` — 备份历史快照还原

把某次备份的本地快照覆盖回同步目录（回滚旧存档），**危险操作**：

0. **预检（v1.9.0）**：先刷新本地文件状态，再比对本地当前时间戳与该次备份记录的时间戳——完全一致时**不创建任务**，直接返回 `{"skipped": true, "message": "备份历史与本地完全一致，无需还原"}`；
1. 快照内文件逐个复制覆盖本地同步目录（进度按文件数推进）；
2. 删除本地多余文件（快照没有而本地有的，排除 `.GameSaveCloudDisk`）；
3. 一致性时间戳回滚：从备份历史条目取该次备份的 `stamp` 写回本地（删旧 `TST_*`）；找不到记录时生成本地新时间戳兜底；
4. 完成后后台重建文件状态基线。

请求体：`{"snapshot": "20261125_162129"}`

- 项目忙（任一网盘页签或快照还原任务运行中）返回 409 `BUSY`；快照不存在返回 404；
- 还原期间禁止发起备份/下载恢复（返回 400），反之亦然；
- **还原后本地与云端不一致属预期行为**（本地时间戳为旧版本），用户可再点"立即备份"把回滚后的内容覆盖云端。

响应：`{"job_id": "..."}`。任务经 `GET /api/backup/tasks` 轮询时 `cloud: "snapshot"`、`direction: "snapshot"`、`snapshot` 字段为正在还原的快照名。快照还原为项目级操作，不写入网盘页签备份历史。

### 5.2 `POST /api/projects/{name}/schedule/{cloud}/start` — 启动定时调度

前置条件（不满足返回 400）：

1. 该页签定时开关已开启（`enabled=true`）；
2. 已选备份目标文件夹；
3. 项目已选同步目录；
4. 该页签存在可用 Cookie（项目级 alias 或网盘当前选用，仅检查存在性）。

**幂等语义**（多浏览器页签共用后端任务）：任务已在运行时重复启动无效——不创建第二个线程，返回 200 + `already_running: true`；正常启动返回 `already_running: false`。每个网盘页签任务相互独立（百度/夸克各自启停）。

响应：`{"run_state": "running", "message": "调度任务已启动", "already_running": false}`；重复启动返回 `{"run_state": "running", "message": "任务已在运行中（可能由其他页面启动），未重复创建", "already_running": true}`。

调度行为：启动后**立即执行首轮备份**，随后按 `interval`（时:分:秒，最小 10 秒）循环；运行状态持久化到 project.json（关网页不停，关终端/进程才停）。

### 5.3 `POST /api/projects/{name}/schedule/{cloud}/stop` — 停止定时调度

**幂等语义**：任务未在运行时重复停止无效——不报错，返回 200 + `already_stopped: true`；真实停止返回 `already_stopped: false`。停止期间（join 中）的并发启动请求会在锁上排队，看到的一定是停止完成后的干净状态。

响应：`{"run_state": "stopped", "message": "调度任务已停止", "already_stopped": false}`；重复停止返回 `{"run_state": "stopped", "message": "任务未在运行（可能已在其他页面停止），无需重复停止", "already_stopped": true}`。

### 5.4 `GET /api/backup/tasks` — 任务与调度状态（前端自适应轮询：忙碌 1.5s / 空闲 5s）

响应在 `jobs`/`schedules` 之外还包含：

- `file_scans`（项目 → 最近一次文件扫描信息，备份第一步与手动刷新都会更新）：
  `{ "<项目名>": { "last_scan": {"at","changed","removed","total","baseline"} } }`
  （v1.8.0：独立自动刷新已移除，原 `auto_refresh`/`monitor_running` 字段不再返回）
- `recent`（v1.7.0 新增，近 15 秒内结束任务的摘要数组）：每项 `{job_id, project, cloud, direction, source, status, message, logs}`（v1.9.0：`logs` 为任务日志最近 15 条，供前端失败错误对话框一键复制），前端据此对每个任务做一次性结果提示（`skipped` → Toast「网盘和本地文件完全一致，无需备份」；`failed` → 错误详情对话框；快照还原按真实结果提示）。

### 5.5 `POST /api/projects/{name}/file-states/refresh` — 刷新文件状态（本地变化检测）

扫描同步目录全部文件（size+mtime 指纹，排除 `.GameSaveCloudDisk`），与项目基线 `save_proj/<项目名>/file_states.json` 比对：

- 首次扫描建立基线：返回 `{baseline: true, total, changed: [], removed: [], stamp_refreshed: false}`
- 检出变化（新增/修改/删除）：自动**重写本地一致性时间戳**（删旧 `TST_*`、写 `TST_<now>`）并更新基线，返回 `{baseline: false, changed: [...], removed: [...], stamp_refreshed: true}`
- 备份/恢复任务成功完成后基线会自动重建（此刻云端已与本地一致）

> **v1.8.0：独立"自动刷新"功能已移除**（原 `PATCH /api/projects/{name}/auto-refresh` 接口不再存在）。
> 文件状态扫描已并入备份流程第一步（手动/定时备份执行前自动扫描，见 5.1），手动「刷新文件状态」接口（5.5）保留。

### 5.5b `POST /api/projects/{name}/open-dir` — 打开同步目录（v1.12.0）

用 Windows 资源管理器打开/定位当前项目的同步目录（前端「打开目录」按钮，位于「文件状态」行）：

- 目录项目：`explorer <同步目录>` 直接打开该目录；
- 单文件项目：`explorer /select,<文件>` 打开所在目录并选中文件；
- explorer 返回码恒为 1 不作为成败依据，Popen 非阻塞调用，立即返回 `{"ok": true}`；
- 同步目录未设置 → 400「尚未设置同步目录，请先选择同步目录」；目录已被移动/重命名/删除 → 400「同步目录不存在…」；项目不存在 → 404。

`GET /api/backup/tasks` 响应实测结构（对应 5.4）：

```json
{
  "jobs": [
    {
      "job_id": "job_1764010000_1",
      "project": "备份自测",
      "cloud": "quark",
      "mode": "overwrite",         // 任务元数据（历史遗留）；执行一律按覆盖上传
      "source": "manual",          // manual | scheduled
      "status": "running",         // running | success | partial | failed（仅返回 running 中的任务）
      "message": "",
      "started_at": "2026-11-25 01:00:00",
      "finished_at": null,
      "duration_s": null,
      "total_files": 3,
      "done_files": 1,
      "total_bytes": 31457280,
      "done_bytes": 10485760,
      "current_file": "nested/deep/big.bin",
      "logs": ["[01:00:01] 开始备份（覆盖上传）...", "..."],   // 最近 200 条
      "stamp": null,               // 备份成功后为本次写入的 TST 文件名（如 TST_20261125_093223_711）
      "progress": 33
    }
  ],
  "schedules": [
    {
      "project": "备份自测",
      "cloud": "baidu",
      "run_state": "running",        // running | stopped（内存态，权威）
      "persisted_state": "running",  // project.json 持久化值
      "enabled": true,
      "interval": "05:00"
    }
  ]
}
```

`jobs` 只含进行中任务；`schedules` 覆盖全部项目的全部页签。

### 5.5 `GET /api/projects/{name}/backup/history?cloud=baidu` — 备份历史

响应：`{"history": [<History条目，全量，新的在前>]}`，条目结构见 1.1 节。保留规则：非收藏有效备份最近 100 条 + 非收藏「无变化」最近 20 条 + 收藏条目全保留（v1.9.0 起分页/筛选在前端进行）。

### 5.6 `PATCH /api/projects/{name}/backup/history` — 更新收藏/别名（v1.11.0）

按 `cloud + time + snapshot` 组合定位单条历史记录（snapshot 为 null 时匹配无快照的旧条目），更新收藏开关与别名；**PATCH 不触发裁剪**，收藏条目在后续每次备份裁剪时均被豁免保留。

请求体（favorite / alias 至少传一个）：

```json
{
  "cloud": "baidu",                    // 定位用：baidu | quark（未知网盘返回 400）
  "time": "2026-11-25 01:12:30",       // 定位用：条目 time
  "snapshot": "20261125_162129",       // 定位用：条目 snapshot（旧条目无快照传 null）
  "favorite": true,                    // 可选：收藏开关（bool）
  "alias": "通关存档"                   // 可选：别名（trim 后 ≤60 字，空串清除）
}
```

响应：`{"ok": true, "entry": <更新后的 History条目>}`；cloud/time/snapshot 组合定位不到返回 404 `NOT_FOUND`（提示列表可能已刷新变化，请刷新后重试）。

### 5.7 `POST /api/projects/{name}/backup/history/delete` — 批量删除备份历史（v1.42.0）

三网盘统一：启动后台任务，**先递归删除每条记录对应的本地快照文件夹（`save_proj/<项目名>/备份历史/<snapshot>/` 连同全部子文件/子文件夹），成功后才删除该条历史记录**。项目有备份/恢复/下载任务进行中、或该项目已有删除任务时返回 409 `BUSY`；项目不存在 404；cloud 非法或 items 格式错误 400。

请求体：

```json
{
  "cloud": "baidu",                       // baidu | quark | xunlei
  "items": [                              // 非空，最多 500 条，按 (time, snapshot) 自动去重
    {"time": "2026-12-07 20:00:00", "snapshot": "20261207_200000"},
    {"time": "2026-12-07 19:30:00", "snapshot": null}   // 旧条目无快照传 null（只删记录）
  ]
}
```

响应：`{"job_id": "hist_del_<时间戳>_<序号>"}`。

安全与容错语义：
- 快照标签须匹配 `YYYYMMDD_HHMMSS`，且目标目录必须位于项目 `备份历史/` 的直接子层，否则拒绝删除（防路径穿越）；
- 快照被多条历史记录（跨网盘）引用时，**只删当前记录、保留本地文件夹**并写日志说明；
- 单条删除失败（文件被占用 / 权限不足）时**保留该条记录**，继续处理其余条目，任务结束为 `partial`；
- 记录删除成功后同步修正该网盘的 `last_backup_at` / `last_backup_status` 摘要。

### 5.8 `GET /api/backup/history/delete/status?job_id=` — 批量删除进度（v1.42.0）

响应：`{"job_id", "status", "progress", "logs", "error", "result"}`。`status` 为 `running | success | partial | failed`，`progress` 为 0–100，`logs` 为带时分秒前缀的逐条日志（最多保留 300 行）。`result` 结构：

```json
{"total": 3, "deleted": 3, "failed": 0, "folders_deleted": 1, "folders_skipped": 1}
```

任务不存在返回 404 `NOT_FOUND`。前端每 600ms 轮询一次，终态后自动刷新项目数据。

---

## 6. 全量数据导入导出（v1.8 新增，v1.10.2 增强，v1.30.0 双模式改造）

导出包为 ZIP：`manifest.json`（应用标识/导出时间/项目清单/模式）+ `registry.json` + `credentials.json`（Cookie 记录与默认选用，明文）+ `downloader_tags.json`（标签库，如有）+ `projects/<项目名>/project.json` + `file_states.json`（如有）+ `下载器/<网盘>/*.json` + `备份历史/` 快照文件（仅完整版）。

**两种导出模式（v1.30.0）**：

| 模式 | `mode` | 内容 | 文件名后缀 |
|----|----|----|----|
| 仅数据 | `data` | 排除备份历史与所有实际文件；含项目目录、本地/网盘目录设置、网盘 Cookie、下载地址记录、下载平台凭证、标签库、文件状态 | `__仅数据` |
| 完整版 | `full` | 全部项目数据与相关文件（备份历史快照、封面缓存、其它附属文件） | `__完整版` |

**Cookie（v1.10.2 起）**：导出包含全部 Cookie 记录（alias/raw/fields）与各网盘默认选用指针；导入为**合并语义**——同名覆盖、异名追加、现有 Cookie 一律不删除；包内 current 指针在别名存在时恢复选用，为空则不动现有。导入方按本机密钥重新加密落盘。标签库按 id 覆盖 + 绑定合并。

### 6.1 `POST /api/data/export` — 启动后台导出任务

请求：`{"dir": "D:\\导出目录", "mode": "data|full"}`（`dir` 必须为存在的文件夹；`mode` 省略按 `full`）

响应：`{"job_id": "export_..."}`。任务在后台线程执行，前端轮询 6.1b 获取进度与日志，避免大包导出时界面卡死。

### 6.1b `GET /api/data/export/status?job_id=...` — 导出进度与日志（v1.30.0 新增）

响应：`{"job_id": "...", "status": "running|success|failed", "progress": 0-100, "logs": ["[12:00:01] 正在打包…"], "file": "...", "file_name": "GameSaveCloudDisk_导出_...__完整版.zip", "projects": 3, "snapshot_files": 44, "bytes": 123456, "error": ""}`

运行中仅返回进度与日志尾部（最多 300 行）；成功时附带导出文件路径与统计；失败时 `status=failed` 且 `error` 为可读原因。

### 6.2 `POST /api/data/import/preview` — 上传导出包并预览

请求体：**原始 ZIP 字节流**（`Content-Type: application/octet-stream`，可选 `X-Filename` 头传递文件名）；后端校验清单与包结构、暂存并返回预览。

响应：`{"token": "一次性导入凭证", "file_name": "...", "exported_at": "...", "mode": "data|full", "mode_label": "仅数据|完整版", "snapshots_included": true|false, "tags": 5, "projects": [{"name": "...", "snapshot_files": 2, "extra_files": 1}], "overwrite": ["与现有同名的项目"], "new": ["新增项目"], "credentials": {"baidu": {"total": 3, "overwrite": ["主号"], "new": ["备用"], "current": "主号"}, "quark": {...}}}`。两种模式的包都可直接导入；预览中的 `snapshots_included` 告知是否含备份历史快照。

非法包（非 ZIP / 缺清单 / 应用标识不符 / 无有效项目）返回 400。

### 6.3 `POST /api/data/import/apply` — 确认应用导入

请求：`{"token": "<6.2 返回的凭证>"}`

行为：**覆盖式合并**——同名项目整体覆盖（调度运行态复位为 stopped）、新项目追加；现有不冲突项目不受影响；解压逐条防 zip-slip。token 一次性，应用后即失效（重复使用返回 404）。

响应：`{"imported": 1, "overwritten": 0, "added": 1, "mode": "data", "cookies": {"added": 2, "overwritten": 1}, "tags": {"added": 1, "overwritten": 0}}`。仅数据包不含快照时不会误删现有项目的备份历史；仅补入包内已有的目录与凭证数据。

> v1.32.0 起前端改用 6.4 / 6.5 的后台任务模式（进度条 + 实时日志）；本同步接口保留兼容，行为不变。

### 6.4 `POST /api/data/import/start` — 启动后台导入任务（v1.32.0 新增）

请求：`{"token": "<6.2 返回的凭证>"}`

立即返回 `{"job_id": "import_<ts>_<n>"}`，把 `apply_import` 放入后台线程执行，大包导入不再阻塞请求。token 合法性 / 暂存包存在性在启动前同步校验，非法 token 返回 400、会话过期返回 404。

### 6.5 `GET /api/data/import/status?job_id=...` — 导入进度与实时日志（v1.32.0 新增）

前端 600ms 轮询，返回：

```
{
  "job_id": "...", "status": "running|success|failed",
  "progress": 0-100, "logs": ["[HH:MM:SS] 开始导入导出包…", ...],
  "error": "", "result": {6.3 的统计结果}, "file_name": "...", "mode": "data|full"
}
```

`apply_import` 内部分阶段上报进度：`2%` 读取包 → `8%` 清单读取完成 → 每个项目按文件数细分（每 20 个文件追加一条日志）→ `89%` 注册表与 Cookie 合并 → `95%` 标签库合并 → `99%` 收尾 → `100%` 完成。日志上限 300 条，失败时 `status=failed`、`error` 为中文原因并附服务端堆栈尾部，前端进度对话框完整展示。

> 实测：完整版 1.3GB 导出包，预览分析 3.18 秒（由前端全屏 loading 覆盖），启动导入 0.043 秒非阻塞，进度 `8→12→40→…→72→100` 渐进、20 条实时日志，终态 success。

---

## 6. 与需求条目的对应关系

| 需求 | 对应接口 |
|------|---------|
| 项目唯一命名、不可改名 | 1.2 创建校验；未提供改名接口 |
| 自研本地资源管理器 | 2.1-2.6 |
| 网盘页签目录浏览/备份目标选择 | 4.1-4.2（前端过滤 `.GameSaveCloudDisk`，不可选作备份目标） |
| Cookie 管理（别名唯一/解析掩码/选用） | 3.1-3.7 |
| 覆盖上传（唯一备份方式：先删云端同名旧内容再上传，旧版本可从备份历史还原） | 1.2 创建固定覆盖；1.5 `mode` 字段已废弃（携带被忽略） |
| 备份目标目录同步到其他网盘（同名复用/缺失新建，只建目录不复制内容） | 1.6 cloud-sync-target |
| 云端与本地一致性校验（时间戳相同才算一致） | 1.7 consistency + TST 机制 |
| 同步目录冲突检测（`.GameSaveCloudDisk` 被文件占用，提示改名） | 1.5 `rename_conflict` / 409 `STAMP_CONFLICT` |
| 时:分:秒 间隔默认 00:05:00（最小 10 秒） | 1.5 `interval`；5.2 调度按其循环（兼容旧 MM:SS 存量值） |
| 立即备份（前端二次确认弹窗 + 进度展示） | 5.1 |
| 定时状态机（关网页不停/开关联动停止/持久化自恢复） | 5.2-5.4 + 0.1 boot_restore |
| 同步目录不存在红色警告并禁用网盘区 | 2.6 + 前端 checkSyncPath |
| 严禁误删网盘已有文件 | 引擎层约束：覆盖前仅清空备份目标目录内的子项（由各 Provider 的 `delete_same_names` 限定删除范围），不暴露任何网盘删除 API |
| 应用自动更新（GitHub Release 检查/下载/静默部署，v1.29.0 起经 winvpet.top 代理） | 7.1-7.6 |
| 内置 Chrome 下载（v1.53.0 起经 winvpet.top Chrome 代理，国内可下载） | 7.7 |
| 手动更新：本地 ZIP 拖拽 / 选择导入（插件批量 / 工具包单选，v1.55.0） | 7.8 |
| 播放器多级目录选择（本地 / 三家网盘任意层级） | 8.8b + 8.9 / 8.10 |
| 仅数据 / 完整版双模式导出与进度日志，导入兼容两种包 | 6.1 / 6.1b / 6.2 / 6.3 |

---

## 7. 应用自动更新与代理下载（api/update.py，v1.13.0 新增，v1.24.0 下载引擎重写，v1.29.0 接入更新代理，7.7 为 v1.53.0 Chrome 下载代理，7.8 为 v1.55.0 本地 ZIP 手动更新）

基于 GitHub Releases 的应用自更新；v1.29.0 起版本检查与下载默认经 `https://www.winvpet.top/` 代理中转（详见 7.6）。整体流程：启动时前端调 7.1 检查 → 有新版本时左栏版本号旁显示「可更新」标签 → 点击弹出更新对话框（v1.49.0 起为 GitHub / 百度网盘 / 夸克网盘 三张单选卡片，渠道状态由 7.1.1 提供）→ 选择渠道后调 7.2 下载（前端轮询 7.3 展示进度与阶段日志）→ 下载解压完成后前端自动调 7.4 部署：服务退出、部署脚本逐项覆盖安装目录并重启服务。**仅发布目录（安装根存在 `.packaged` 标记）支持下载与部署**，开发目录仅提供版本检查（7.2/7.4 返回 400）。

安全约束：部署脚本只覆盖更新包内存在的顶层项（目录 robocopy /E、文件 copy /Y），绝不整目录镜像，安装目录内的 `save_proj/` 用户数据不受影响；部署前检查引擎任务，有备份/还原任务进行中时拒绝安装（409）。

### 7.1 `GET /api/update/check` — 检查最新版本

行为：v1.29.0 起优先经 www.winvpet.top 代理查询 GitHub `releases/latest`（5 分钟缓存），代理不可用时按配置回退 GitHub 直连；与本地版本按语义版本逐段比较。**网络失败不报错**：返回 `offline=true`，前端静默处理。响应新增 `update_source`（`proxy` / `github`）标识本次查询来源，前端可忽略。

响应：`{"has_update": true, "offline": false, "current_version": "1.23.0", "latest_version": "1.24.0", "notes": "<Release 说明 markdown，截取前 1200 字>", "published_at": "...", "asset": {"name": "GameSaveCloudDisk_v1.24.0.zip", "size": 81822848, "id": 123456789, "digest": "sha256:c1e73e6b...", "download_url": "https://github.com/.../releases/download/..."}, "can_auto_update": true}`

- v1.24.0 起 `asset` 新增 `id`（asset 数字 ID，供 API 直链重解析使用）与 `digest`（Release API 给出的 `sha256:` 摘要，下载完成后做完整性校验，坏包自动重下一轮）。
- v1.49.0 起新增 `assets` 数组：优先返回单个完整 ZIP；若 Release 只上传了分卷（`GameSaveCloudDisk_vX.Y.Z.zip.001…`），则按序号返回全部分卷，客户端逐卷下载后合并。`asset` 字段保留为 `assets[0]` 以兼容旧前端。

### 7.1.1 `GET /api/update/sources` — 三渠道可用性（v1.49.0）

行为：只读本地凭据库，**不发起任何网络请求**。GitHub 渠道的 `ready` 取决于是否发布目录（`.packaged`）；网盘渠道的 `ready = 已配置官方分享地址 && 已配置 Cookie`。真实 Cookie 有效性与分享可转存性在 7.2 点击确定后才校验。

响应：`{"can_auto_update": true, "sources": [{"source": "github", "name": "GitHub", "ready": true, "has_cookie": true, "alias": "", "reason": "", "detail": "从 GitHub Release 直接下载，无需网盘账号"}, {"source": "baidu", "name": "百度网盘", "ready": false, "has_cookie": false, "alias": "", "reason": "尚未配置 Cookie 凭据", "detail": "转存官方分享到你的网盘根目录后下载升级包"}, {"source": "quark", ...}]}`

### 7.2 `POST /api/update/download` — 开始更新

请求体（可选）：`{"source": "github" | "baidu" | "quark"}`，缺省 `github`。

行为：后端重新查询 latest（不信任前端传参）。GitHub 渠道选取完整 ZIP 或分卷附件，后台线程按 7.5 的极速引擎下载并合并；网盘渠道由 `core/update_netdisk.py` 执行：校验当前 Cookie（`account_info` + `list_dir`）→ 解析官方分享（`share_items` / `share_children`）→ 把目标版本 ZIP 转存到用户网盘根目录的同名发布文件夹（已存在则只补转存缺失包）→ 轮询定位并下载。两条链路最终都解压校验（必须含 `GameSaveCloudDisk/` 顶层目录）并生成部署脚本。

响应：`{"state": "downloading", "percent": 0, "downloaded": 0, "total": 0, "message": "正在准备从百度网盘更新…", "error": "", "latest_version": "1.49.0", "source": "baidu", "logs": []}`

错误：400 开发目录 / 当前已最新 / Release 无附件 / 未配置该网盘 Cookie / 未知来源；409 已有更新在进行中。网盘链路的失败原因（Cookie 失效、分享未提供目标版本、平台禁止转存自己的分享等）通过 7.3 的 `error` 返回。

### 7.3 `GET /api/update/download/status` — 下载/部署进度

响应（state 状态机）：`{"state": "idle|downloading|extracting|ready|deploying|error", "percent": 0-100, "downloaded": 123, "total": 81822848, "message": "8 连接 · 12.4 MB/s · 预计剩余 5 秒", "error": "", "latest_version": "1.24.0", "speed": 13000000, "eta": 5, "connections": 8, "source": "github", "logs": [{"t": "21:39:41", "msg": "正在验证百度网盘 Cookie 有效性…"}]}`

- v1.49.0 新增 `source`（本次更新来源）与 `logs`（阶段日志，最多 300 条，含 `t` 时间与 `msg` 文案）。网盘渠道在下载前会写入凭据验证 / 分享解析 / 转存 / 定位等阶段日志，前端进度对话框据此展示日志区。

- v1.24.0 新增字段：`speed`（最近 3 秒滑动窗口的实时字节/秒速度）、`eta`（按当前速度估算的剩余秒数）、`connections`（本次实际启用的并行连接数）；`message` 同步包含这三项的可读文本，现有前端零改动即可直接展示。
- `ready`：更新包就绪，前端自动调 7.4 部署
- `error`：`error` 字段含失败原因，前端提供重新下载/手动更新入口

### 7.4 `POST /api/update/apply` — 部署更新并重启服务

前置：state 必须为 `ready`；无进行中的备份/还原任务。

行为：脱离启动部署脚本（等待本服务进程退出 → 逐项覆盖安装目录 → 拉起启动器 exe → 清理临时目录并自删）→ 本服务进程约 1.5 秒后自动退出。前端随即转入"服务重启中"等待态，轮询 `/api/version` 直到服务恢复。

响应：`{"exiting": true}`；错误：400 未就绪/开发目录；409 有任务进行中。

### 7.5 v1.24.0 极速下载引擎（core/update.py）

**问题**：更新包增至约 78MB 后，旧版 `urllib.request.urlopen` 单连接 + `read(512KB)` 循环下载常在前 60% 较快、之后越来越慢；定位为单条长连接在跨境链路 / CDN / 代理的突发配额与后段 throttle 下衰减。旧版同时存在下载头误用 REST API 的 `Accept: application/vnd.github+json`（二进制下载应为 `application/octet-stream`）、无 Range / 无断点 / 无完整性校验等问题。

**实现**：

1. **签名直链解析与复用**：对 `browser_download_url` 发一次不自动跟随的请求，取 302 `Location`（`release-assets.githubusercontent.com` 的 Azure Blob 签名 URL，含 `se=` 有效期），后续所有分段复用同一条直链，避免每段重复跳转。
2. **Range 探测**：先请求 `Range: bytes=0-0`，确认返回 `206 Partial Content` + `Content-Range` 且总长与可信 `asset.size` 一致，才启用分段；否则自动回退单连接流式。
3. **8 连接 × 4MB 动态领段**：按 4MB 切段（真实资产实测 8×4MB 聚合约 53.69 MB/s，优于单连接 33.47 MB/s；16 连接小段反被代理压低），`ThreadPoolExecutor` 工作池让每条连接只领一段、跑完即回收，从根本上避开「一条连接越跑越慢」；段内用稀疏 `.part` 文件按偏移并发写。
4. **可靠性**：段内断流只续该段而非整段重来；遇 401/403 签名过期自动重新解析新鲜直链并指数退避重试；跨次断点账本 `.resume_<version>.json` 记录每段已完成偏移，同版本重开自动跳过已完成段；下载完成按 7.1 的 `digest`(sha256) 校验，坏包换一条直链自动重下一轮（最多 2 轮）。
5. **回退与调优**：目标不支持 Range 时回退单连接流式（同样带续传与重试）；`GSCD_UPDATE_CONNECTIONS`（默认 8，上限 32）、`GSCD_UPDATE_SEG_MB`（默认 4）可按网络环境调优；`GSCD_UPDATE_MIRROR` 为可选镜像前缀，**默认不启用**，避免更新包经不可信第三方中转。

**产物命名**：下载中为 `<版本号>.part` + `.resume_<版本号>.json`，完成后改名 `<版本号>.zip` 再解压；账本在校验通过后删除。

### 7.6 v1.29.0 更新代理（winvpet.top / simple_saas）

**背景**：国内直连 `api.github.com`（7.1 版本检查）与 `github.com/.../releases/download/...`（7.2 包下载）经常不可达，导致检查更新失败、自动更新下载不动。v1.29.0 起，版本检查与包下载默认经部署在 `https://www.winvpet.top/` 的 simple_saas 代理接口中转，客户端只与该站点通信，由**服务端**访问 GitHub。

**配置文件**：`passion/app/update_config.json`（随 Git 提交、随发布包分发），由 `config.py` 的 `_load_update_config()` 读取并暴露 `UPDATE_*` 常量，`core/update.py` 只引用常量，**域名与接口路径不在代码中硬编码**。

```json
{
  "enabled": true,
  "base_url": "https://www.winvpet.top",
  "latest_path": "/api/gscd-release/latest",
  "download_path": "/api/gscd-release/download",
  "timeout_seconds": 20,
  "fallback_to_github": true
}
```

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `enabled` | `true` | 是否启用代理；置 `false` 完全回到旧版 GitHub 直连 |
| `base_url` | `https://www.winvpet.top` | 站点基址 |
| `latest_path` | `/api/gscd-release/latest` | 版本 / 下载地址查询代理 |
| `download_path` | `/api/gscd-release/download` | ZIP 下载代理（支持 Range） |
| `timeout_seconds` | `20` | 版本检查请求超时（秒，最小 5） |
| `fallback_to_github` | `true` | 代理不可用时自动回退 GitHub 直连 |

**对应代理接口**（simple_saas 侧，完整文档见其仓库 `Docs/GameSaveCloudDisk_Release代理接口说明_v1.0.0.md`）：

| 用途 | 地址 | 说明 |
| --- | --- | --- |
| 版本检查 | `GET https://www.winvpet.top/api/gscd-release/latest[?tag=vX.Y.Z]` | 返回结构与 GitHub `releases/latest` 兼容；`assets[].browser_download_url` 已重写为本站代理下载地址 |
| 包下载 | `GET https://www.winvpet.top/api/gscd-release/download?tag=vX.Y.Z&file=DLVPlayer_Windows_vX.Y.Z.zip`（老客户端可用 `GameSaveCloudDisk_vX.Y.Z.zip`） | 流式转发 ZIP，透传 `Range` → 返回 `206` + `Content-Range`；v1.70.1 起 Release 同时挂新名与旧名两份内容一致的包，客户端按新名优先、旧名兜底选取 |

**链路变化（对既有前端零改动）**：

1. `check_latest()`（7.1）改为优先 GET 代理 `/latest`；代理返回 `tag_name / body / published_at / assets[]`（含 `id` / `size` / `digest` / `browser_download_url`），原解析代码无需区分来源。响应新增 `update_source`（`proxy` / `github`）字段便于排障，前端可忽略；`offline` 语义保持不变。
2. 代理下发的 `browser_download_url` 已是代理下载地址。若版本检查因回退走了 GitHub 直连，`core/update.py` 会把原始 `https://github.com/...` 地址同样重写为代理端点，保证**下载流量始终经国内可访问的站点中转**。
3. `_resolve_direct()` 识别到代理端点后直接返回该地址，不再对它做一次无意义的 302 解析；代理内部负责解析 GitHub 签名直链并**透传 Range**。因此 7.5 的 8 连接 × 4MB 分段下载、`Content-Range` 起始偏移校验、断点账本、401/403 换链重试全部原样工作。
4. 代理不改变 ZIP 任何字节（上游强制 `Accept-Encoding: identity`，不透传 `Content-Encoding`），按 Release `digest`(sha256) 的完整性校验依旧有效。

**回退策略**：代理请求失败（网络异常 / 超时 / 响应无法解析）且 `fallback_to_github=true` 时，自动改用原 `LATEST_API` 直连查询；两条链路都失败才返回 `offline=true`（前端静默跳过，与旧版行为一致）。`enabled=false` 时完全回到旧版直连。

**环境变量（临时覆盖，优先级高于配置文件）**：

| 变量 | 作用 |
| --- | --- |
| `GSCD_UPDATE_BASE_URL` | 覆盖 `base_url`，本地联调 simple_saas 时可指向 `http://127.0.0.1:3000` |
| `GSCD_UPDATE_DISABLE_PROXY=1` | 临时关闭代理 |
| `GSCD_UPDATE_CONNECTIONS` / `GSCD_UPDATE_SEG_MB` / `GSCD_UPDATE_MIRROR` | 沿用 7.5 的下载调优参数，行为不变 |

**维护约定**：

- 更换站点域名或代理路径**只改 `passion/app/update_config.json`**，且必须与 simple_saas 的 `PROXY_LATEST_PATH` / `PROXY_DOWNLOAD_PATH` 保持一致，否则下载地址 404。
- 新 Release 发布后，代理 `/latest` 与客户端各有 5 分钟缓存，验证请用 `?tag=vX.Y.Z` 指定版本。
- 发布包必须包含该配置文件：`pack_release.py` 的 `COPY_TOP` 已包含 `passion`，会自动带入。
- 安全：代理端对仓库、`tag`、资产名均为白名单校验；客户端只重写 `https://github.com/` 开头的原始地址，不会接受任意 URL。

### 7.7 v1.53.0 Chrome 内置浏览器下载代理（winvpet.top / mini-dreamer）

**背景**：服务首次启动 / 用户运行「下载内置浏览器.bat」时，`core/embedded_browser.py` 会下载 Chrome for Testing 稳定版（约 206MB）到 `browser/`。旧链路直连 `googlechromelabs.github.io` 查版本、`storage.googleapis.com` 下载，国内经常失败导致「未找到可用的 Chromium」。v1.53.0 起改经 `https://www.winvpet.top` 的 Chrome 代理中转，**国内用户只连国内站点**。

**联动项目**：代理接口由 MiniDreamer（`NeumorphismProject/mini-dreamer`，线上 `https://www.winvpet.top`）提供，完整说明见其 `Docs/GameSaveCloudDisk_Release代理接口_v1.0.0.md`（内容版本 v1.1.0）：

| 用途 | 地址 | 说明 |
| --- | --- | --- |
| 版本查询 | `GET /api/gscd-chrome/latest[?version=158.0.8127.107]` | 返回 `version` / `size` / `download_url`（指向本站）/ `proxy.chunk_bytes`；省略 `version` 取官方 Stable |
| 包下载 | `GET\|HEAD /api/gscd-chrome/download?version=...` | 按 Range 返回 `206` + `Content-Range: bytes s-e/<总大小>`；HEAD 无 Range 返回 `200` + 完整长度；Range 越界 `416` |

**配置**（`passion/app/update_config.json`，与 7.6 **共用同一个 `base_url`**）：

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `chrome_proxy_enabled` | `true` | 是否启用 Chrome 代理；置 `false` 直接走官方直连 |
| `chrome_latest_path` | `/api/gscd-chrome/latest` | 版本 / 下载地址查询代理 |
| `chrome_download_path` | `/api/gscd-chrome/download` | ZIP 下载代理（支持 Range） |
| `chrome_timeout_seconds` | `30` | 版本查询超时（秒，最小 10）；下载单片超时为该值的 3 倍且不小于 60 秒 |
| `chrome_fallback_direct` | `true` | 代理查询 / 下载失败时自动回退官方直连 |

> `config.py` 同步暴露 `CHROME_PROXY_ENABLED` / `CHROME_LATEST_API` / `CHROME_DOWNLOAD_API` / `CHROME_TIMEOUT` / `CHROME_FALLBACK_DIRECT`。
> **`core/embedded_browser.py` 自包含读取同一份 JSON**（不 import `app.config`），因此「下载内置浏览器.bat」与 `--download` CLI 在服务未启动时也能拿到配置。

**链路**：

1. `ensure_downloaded()` → `GET {base_url}{chrome_latest_path}[?version=X.Y.Z.W]`，得到 `version` / `download_url` / `size` / `proxy.chunk_bytes`；
2. 对 `download_url` 循环发 `Range: bytes=<done>-<done+chunk-1>`，按 `206` 的 `Content-Range` 推进写偏移，直到 `done == size`；
   - ★ 代理受 Serverless 响应体限制**每次只回吐不超过 2MB 的一片**，客户端必须循环续取，不能一次 `urlopen()` 就当整包解压（否则只会拿到 2MB 后解压失败）；
   - 上游忽略 Range 返回 200 整包时，流式写完整包后结束；
3. `.download/chrome-win64.zip.part` + `.meta` 记录 `version / url / total / done`；三者一致才复用，来源不一致则丢弃残留分片，**绝不拼接代理与直连的字节**；
4. 完成后校验文件实际大小 == `size`，改名为 `chrome-win64.zip` 再解压到 `browser/`；`browser/version.json` 写入 `version / source / via / size`，`status()` 暴露 `via`；
5. 代理查询失败或代理下载失败，且 `chrome_fallback_direct=true` 时回退并打印阶段日志：
   - 若失败原因是「省略 `version` 时服务端访问不了 `googlechromelabs.github.io` 索引」（部署平台出口网络受限时的常见情况），客户端先直连官方索引（几 KB 小 JSON）取到版本号，再**带 `version` 重试一次代理 `/latest`**——代理此时无需访问索引、只需探测包体大小，因此 206MB 的 ZIP 下载**仍走国内站点**，不让查索引失败把整包拖回直连；
   - 只有代理彻底不可用（带 version 的查询也失败，或下载中途失败）才整体回退官方 CFT 索引 + `storage.googleapis.com` 直连（旧行为）；两条链路都失败才返回 `ok=false`。

**版本指定**：`python\python.exe passion\app\core\embedded_browser.py --download --version=158.0.8127.107`；留空取官方最新 Stable。

**环境变量（临时覆盖，优先级高于配置文件）**：

| 变量 | 作用 |
| --- | --- |
| `GSCD_UPDATE_BASE_URL` | 覆盖 `base_url`，本地联调代理时可指向 `http://127.0.0.1:3000`（与 7.6 共用） |
| `GSCD_UPDATE_DISABLE_PROXY=1` | 关闭全部代理（与 7.6 共用），Chrome 一并回退直连 |
| `GSCD_CHROME_DISABLE_PROXY=1` | 仅关闭 Chrome 代理，不影响自动更新代理 |

**安全与维护约定**：

- 代理端对版本号做正则白名单（`^\d+\.\d+\.\d+(\.\d+)?$`）、平台与 CDN 基址硬编码、跟随重定向后校验最终域名白名单；客户端不接受任意 URL，接口不可被用作开放代理 / SSRF 跳板；
- 更换域名或路径只改 `passion/app/update_config.json`，且必须与 MiniDreamer 的 `PROXY_CHROME_LATEST_PATH` / `PROXY_CHROME_DOWNLOAD_PATH` 一致，否则下载地址 404；
- 发布包必须包含该配置文件：`pack_release.py` 的 `COPY_TOP` 已包含 `passion`，会自动带入；
- `browser/version.json` 的 `via` 用于排障：`proxy` = 经国内代理，`direct` = 回退官方直连；旧版文件无 `via` 时 `status()` 返回空字符串，兼容不报错。

### 7.8 v1.55.0 手动更新：本地 ZIP 拖拽 / 选择导入

用户已自行从官网下载好工具包或插件包 ZIP 时，可走「手动更新」直接导入本地文件，无需网盘 Cookie、无需转存分享。前端共用一个 `dlgZipImport` 对话框：插件模式可多选多个 ZIP，工具包模式单选一个 ZIP 并在顶部醒目展示官网下载地址。**拖拽 / 选择后只做结构校验并列出文件，不立即安装；点击「确定安装 / 确定更新升级」后才上传并启动后台任务**，进度条与阶段日志复用既有状态接口。

因运行环境未安装 `python-multipart`，上传**不采用** multipart `UploadFile`，而是 `fetch` 直接把 `File` 作为 raw body 流式提交（`Content-Type: application/octet-stream`），文件名经 `encodeURIComponent` 放在 ASCII 头 `X-GSCD-Filename` 里，后端 `Request.stream()` 分块写盘。插件包可达数百 MB，绝不走 JSON / base64。临时文件只用 `uuid4().hex` 随机 token 命名，绝不拼接用户文件名，避免路径穿越；校验失败或安装结束后一律删除，并清理两小时前的残留。

| 端点 | 用途 |
| --- | --- |
| `POST /api/plugins/manual/upload` | 上传并解析**一个插件包** ZIP，返回 token 与插件元信息 |
| `POST /api/plugins/manual/install` | 按 `{"tokens": [...]}` 批量安装已解析的插件包（后台线程） |
| `POST /api/update/manual/upload` | 上传并解析**一个工具包** ZIP，返回 token 与从文件名解析出的版本号 |
| `POST /api/update/manual/apply` | 按 `{"token": "..."}` 载入工具包 ZIP，后台解压校验 → `ready` → 前端自动调 7.4 部署重启 |

上传响应（成功）：插件 `{"ok": true, "token": "...", "name": "...", "size": 428, "plugin_id": "iqiyi", "plugin_name": "爱奇艺解析", "version": "1.0.0"}`；工具包 `{"ok": true, "token": "...", "name": "GameSaveCloudDisk_v1.55.0.zip", "size": 49000000, "version": "1.55.0", "error": ""}`。校验失败返回 `{"ok": false, "error": "<面向用户的中文原因>"}`（HTTP 仍为 200，前端据此弹窗列出有问题的压缩包）。

**插件包校验规则**：必须是有效 ZIP；所有条目都在 `GameSaveCloudDisk/plugins/<id>/` 下且只能有一个 `<id>`；含 `plugin.json`，其中 `id` 与目录名一致；拒绝绝对路径 / `..` / 反斜杠路径。工具包误选为插件包会提示缺少 `GameSaveCloudDisk/plugins/<id>/` 结构。

**工具包校验规则**：必须是有效 ZIP；含 `GameSaveCloudDisk/` 顶层目录；至少包含 `passion/`、`python/` 或 `DLVPlayer启动器.exe` 之一（插件包误选为工具包时提示「更像插件包」）；拒绝非法路径。`version` 从文件名 `GameSaveCloudDisk_vX.Y.Z.zip` 解析，解析不到时留空，版本标签回退为 `manual`。

**进度与状态机**：插件安装复用 `POST /api/plugins/install/status`（`state=running|done|error`，含 `count` / `index` / `current` / `done[]` / `failed[]` / `logs[]`）；工具包更新复用 7.3 的 `GET /api/update/download/status`（`source=manual`，`downloading → extracting → ready`），`ready` 后由既有 `pollUpdate()` 自动调 7.4 完成部署与重启。手动安装失败时前端「重新选择更新包」直接回到导入对话框，不会用 `source=manual` 去调 7.2。

---

### 7.9 `POST /api/plugins/{pid}/action/{op}` — 通用插件动作转发（v1.63.0）

宿主不认识任何具体插件业务，只按插件 `plugin.json` 的 `actions[]` 白名单转发：

| 项 | 说明 |
|----|------|
| 路径参数 | `pid` = 插件 id；`op` = 动作名，须匹配 `[a-z][a-z0-9_]{0,31}` 且列入该插件 `actions[]` |
| 请求体 | JSON object，原样作为 `action_<op>(body)` 的参数；可为空 `{}` |
| 成功 | HTTP 200 + 插件钩子返回的 dict；返回值非 dict 时宿主返回 `{"ok": false, "error": "..."}` |
| 失败 | 插件不存在 / 未正常加载 / 动作不在白名单 → 404；动作执行异常由插件宿主隔离后返回 `ok=false` |

示例（`plugins/cast_tv` 声明 `actions: ["scan","play","status","stop","next","prev"]`）：

- `POST /api/plugins/cast_tv/action/scan`，body `{"target_ip": ""}` 或 `{"target_ip": "192.168.31.14"}` → `{"ok": true, "devices": [{udn,name,ip,is_tv,avt_control}], "local_ip": "...", "count": 1}`；
- `POST .../action/play`，body `{"device": {...}, "origin": "http://127.0.0.1:8765", "src_url": "/api/projects/.../media/stream?file=...", "name": "x.mp4", "title": "标题"}` → `{"ok": true, "session_id": "...", "transport": "PLAYING", "media_url": "..."}`；
  - **列表播放**（可选字段）：body 另加 `queue: [{src_url,name,title,exists}]`、`play_mode: "list"|"loop_list"|"loop_one"`、`start_index: 0` → 插件按该模式自动切集；响应多返回 `index/count/title/play_mode`。插件自行维护队列并用 `GetPositionInfo` 轮询检测本集播完，宿主不参与。
- `POST .../action/status` → `{"ok": true, "active": true, "state": "PLAYING", "device_name": "...", "device": {udn,name,ip,avt_control,...}, "session_id": "cast-...", "index": 0, "count": 3, "play_mode": "loop_list", "rel": 12.0, "duration": 694.0, ...}`。其中 `device` / `session_id` 供对话框再次打开时显示「当前投屏设备」并提供退出按钮；无会话时返回 `{"ok": true, "active": false, "reason": "...", "session_id": "", "device": null}`。`reason` 可能为：`已退出投屏` / `电视端已退出播放` / `与电视的连接已中断` / `列表已播完最后一集` / `媒体服务已结束`。
- **STOPPED 二义性处理**：电视「本集自然播完」和「用户按返回退出」在 AVTransport 上都表现为 `STOPPED`。插件只有在观察到「进度到片尾」的正面证据（本轮 `RelTime >= TrackDuration - 2.5`，或最近 8 秒内到过片尾 / 峰值进度贴近片尾）时才自动切集；孤立的 `STOPPED`、连续读不到电视状态一律判定会话结束并收尾，**不会**把下一集重新推上电视。切集后 8 秒为保护期，期间 `STOPPED` 视为缓冲过渡。`status` 只做 12 秒长时间 STOPPED 的兜底收尾，判定权优先归 2 秒一轮的 watch 线程，避免轮询抢先掐断自动切集。
- `POST .../action/next` / `.../prev` → 手动切上/下一集 → `{"ok": true, "index": 1, "title": "第2集", "count": 3, "transport": "PLAYING"}`；列表模式到头返回 `{"ok": false, "at_end": true, "error": "..."}`。
- `POST .../action/stop` → `{"ok": true}`。先置 `stop_requested` 并让会话代际 `generation + 1`、断岗 watch 线程，再向电视下发 `Stop`，保证在途的自动切集线程不会把下一集重新推上去；重复调用幂等。

> 另有配套通用槽位：`GET /api/plugins/meta` 的 `playerEnhancements[].control_actions[]` 描述播放器控制条按钮与向上菜单，宿主据此通用渲染，插件 ui.js 负责实际交互。
> 详细实现见 [docs/09-视频投屏TV功能技术方案.md](09-视频投屏TV功能技术方案.md) 第 0 章与 [docs/plugins/01-插件体系总览.md](plugins/01-插件体系总览.md)。

---

## 8. 剧集站线路 / 解析方案 / 标签接口（api/downloader.py，v1.26.0 新增）

> 前缀统一为 `/api/projects/{name}/downloader/{cloud}`，三个网盘页签（baidu / quark / xunlei）行为完全一致。

### 8.1 `POST /resolve_vod` — 线路优先两阶段解析

请求：`{"url": "https://.../player/tv/45790", "mode": "single|list|series", "line_id": ""}`

- **阶段一（不带 `line_id`）**：仅对 `/player/(movie|tv)/<数字 id>` 形式的播放页生效，请求同源 `/api/vod/resolve?type=...&id=...&v=15`（依次降级 `7` / 不带 `v`），返回：
  `{"result": {"stage":"lines", "scheme":"vod_series", "title":"JOJO的奇妙冒险", "lines":[{"id":"server1","name":"Server 1","quality":"1080P","latency_ms":145,"season_count":6,"episode_count":189,"poster":"...","vod_name":"..."}]}}`。
- **阶段二（带 `line_id`）**：返回 `stage="content"`，含 `seasons`（按第几季分组，label 优先用 TMDB 中文篇名）、`videos`（跨季扁平去重后的全部选集）、`info`（单视频模式用的 `title` / `direct_url` / `thumbnail` / `resolution`）：
  `{"result": {"stage":"content", "seasons":[{"key":"s1","season_number":1,"label":"第1季 · 幻影之血和战斗潮流篇","episode_count":26,"videos":[{"url":"...index.m3u8","title":"第1季 第01集","episode_name":"第01集","season":"..."}]}], "videos":[...], "info":{"direct_url":"...index.m3u8","title":"JOJO的奇妙冒险 第01集"}}}`。
- **回退**：非此类站点 / 接口不可用 / 无线路 → `stage="fallback"`，前端无缝回退原有 `/parse_list`、`/video_info` 链路，不影响既有下载。
- 实测目标链接：8 条线路、6 季、189 集，选集为可直接交 yt-dlp 下载的 m3u8 直链；URL 中的中文路径自动百分号编码。实现见 `core/downloader/vod_series.py`（逆向页面 `__EARLY_FETCH__` 预取脚本所得）。

### 8.2 `GET /parse_schemes` — 解析方案清单

返回 `{"total": 11, "groups": [{"id":"series","label":"剧集列表解析","items":[{"id":"vod_series","name":"...","desc":"...","match":"...","scopes":["单视频","普通列表","剧集列表"],"is_new":true}]}]}`。只返回方案名称与简要说明，不含实现代码；新增方案在 `core/downloader/schemes.py` 登记一次即自动出现在抽屉中。

### 8.3 `GET /records` — 下载记录（v1.26.0 附加字段）

原响应 `records[]` 每条动态附加 3 个字段（不落盘、兼容旧数据）：

| 字段 | 含义 |
|------|------|
| `exists` | 按项目同步目录实时 stat：`true` 文件存在 / `false` 文件已丢失 |
| `tag_id` | 绑定的标签 id（未绑定为空串） |
| `tag_name` | 绑定的标签名称（未绑定为空串） |

播放列表同样展示 ✓/✕ 状态，列表播放与列表循环播放会自动跳过 `exists=false` 的条目。

### 8.4 标签（书签）接口

| 接口 | 请求 / 响应 | 说明 |
|------|-------------|------|
| `GET /tags` | → `{"tags":[{"id":"tg_...","name":"收藏","created_at":"..."}]}` | 全局共享标签库 `save_proj/data/downloader_tags.json` |
| `POST /tags` | `{"name":"追剧"}` → `{"tag":{...}}` | 名称去首尾空白、最长 24 字、大小写不敏感唯一；重复返回 400 `TAG_ERROR`「标签名称已存在，不可重复添加」 |
| `POST /tags/assign` | `{"sub_dir":"剧集","file":"xxx.mp4","tag_id":"tg_..."}` → `{"tag_id":"...","tag_name":"追剧"}` | `tag_id` 传空串表示清除绑定；绑定键为 `项目|网盘|子目录/文件名` |
| `DELETE /tags/{tag_id}`（v1.33.0 新增） | → `{"id":"tg_...","name":"追剧","cleared":3}` | 删除标签库中的该标签，并**级联清除所有引用它的 `assignments`**（跨项目 / 网盘，因为标签库全局共享）；`cleared` 为被清理的绑定数；标签不存在或 id 为空返回 400 `TAG_ERROR` |

#### 8.4b 播放器「上次播放记录」与下载任务表格字段（v1.33.0）

- **上次播放记录**：随 `GET/PUT /settings` 的 `settings.player` 一起持久化，字段结构为
  `{sort, order, play_mode, last}`。`last` 形如
  `{"source":"local|baidu|quark|xunlei","dir":"目录id或相对路径","key":"唯一视频键","file":"文件名","title":"标题","cur_time":372.5,"duration":1440.0,"updated_at":"ISO8601"}`。
  `PUT /settings` 的 `player` 分支在**未传 `last` 时沿用已有值**（因此 `playerPersist()` 只发排序 / 播放模式不会抹掉播放记录），传 `last: null` 或不合法值则规范化为 `null`。数据按「项目 × 网盘」存于各自的 settings 文件，天然实现不同项目互相独立；导出 / 导入会随 settings 一起迁移。
- **下载任务表格**：`GET /task` 返回的 `task.items[]` 原本已含 `url` 与 `total_bytes`（`_set_items()` 统一生成，列表下载与单视频下载一致）；v1.33.0 起 `total_bytes` 在下载中由 `progress_hook` 的 `total_bytes` / `total_bytes_estimate` 回填，在 `completed` / `skipped` 时以磁盘实际文件大小回填，前端展示为「文件大小」，值为 0 时显示「—」。`url` 单行省略展示并提供复制小图标。
- **下载提速**：`POST /start` 启动的任务在 `engine.py::_download_phase` 固定 `fragment_concurrency=16`；`_download_one()` 的 yt-dlp 参数新增 `concurrent_fragment_downloads=16`、`hls_prefer_native=True`、`buffersize=1MB`、`socket_timeout=20`、`retries/fragment_retries=10`、`extractor_retries=5`、`file_access_retries=3`、`skip_unavailable_fragments=True`、`keep_fragments=False`，不设置 `ratelimit` / `throttled_rate` / `retry_sleep_functions`（默认失败立即重试）。任务日志会打印「高速下载已启用：HLS/DASH 分片并发 16，原生 HLS 下载器」。

### 8.5 下载启动与命名

`POST /start` 的 `items` 勾选模式在 v1.26.0 起对「单条勾选」也强制使用已解析标题命名文件（不再显示「正在解析视频…」占位标题），避免剧集站单视频的裸 m3u8 直链被 yt-dlp 命名为 `index`；普通单视频（不带 `items`）仍由解析器回填真实标题。

**v1.35.0 起** `items[]` 新增可选字段 `group`（列表下载页签名），`sub_dir` 允许为空，目录计算与上传规则见 [8.13 节](#813-下载子目录可空与列表按页签分组v1350)。

### 8.6 `POST /records/delete` — 删除勾选的已下载记录（v1.27.0 新增）

请求：`{"keys": [{"sub_dir": "剧集", "file": "第1季 第01集.mp4"}, {"sub_dir": "", "file": "演示视频.mp4"}]}`

| 项 | 说明 |
|----|------|
| `keys` | 必填、非空数组；每项用 `(sub_dir, file)` 二元组精确定位一条记录，`sub_dir` 为相对子目录（没有则传空串） |
| 参数错误 | `keys` 非数组或为空 → 400 `BAD_REQUEST`「请先勾选要删除的记录」 |
| 成功响应 | `{"ok": true, "removed": 2}`（返回实际删除条数，未命中的 key 静默忽略） |

- 由 `core/downloader/store.py::delete_records()` 实现：进程内加锁 → 读 `records.json` → 按 key 过滤 → 临时文件原子替换写回，保留 `version` 字段以兼容旧数据；
- 删除后同步调用 `core/downloader/tags.py::remove_assignments()` 清理这些记录对应的孤儿标签绑定；标签库本身保留；
- **只改记录元数据，绝不 `unlink` 本地视频文件、封面或其他用户文件**；
- 前端删除成功后自动重新拉取 `GET /records` 并恢复默认全选。

### 8.7 `POST /records/cleanup_invalid` — 清理「文件已丢失」类无效记录（v1.27.0 新增）

无请求体。用于一键清理「已下载记录」中文件已不在本地的失效条目。

| 场景 | 响应 |
|------|------|
| 正常清理 | `{"ok": true, "removed": N}` |
| 未配置同步目录 / 目录不存在 / 项目数据异常 | `{"ok": true, "removed": 0, "skipped": true, "message": "未配置同步目录或目录不存在，无法判断文件是否丢失，已跳过清理"}` |

- 判定完全在后端完成：先取项目 `sync_path`，再对 `GET /records` 的全部记录调用 `tags.decorate_records()` 实时 `stat`，只挑出 `exists === false` 且 `file` 非空的条目交给 §8.6 的删除逻辑，**不信任前端传来的 `exists` 字段**，避免伪造请求误删；
- 无法判定文件状态时**保守跳过**（`skipped=true`），防止把全部记录误判为丢失而清空；
- 与 §8.6 一样只移除记录元数据与对应标签绑定，绝不删除本地文件；
- 前端按钮在无效记录数为 0 时禁用；接口返回 `skipped` 时以警告提示用户而非报成功。

> §8.6 / §8.7 三个网盘页签（baidu / quark / xunlei）行为完全一致，共用同一套 `store.py` / `tags.py` 实现。

### 8.8 `GET /player/directories` — 播放器根目录与一级目录（v1.28.0 新增，v1.30.0 起仅作兼容）

前端 v1.30.0 起目录切换改用 8.8b 的懒加载目录树；本接口保留用于兼容旧前端与默认目录探测。

`GET /api/projects/{name}/downloader/{cloud}/player/directories?source=local|baidu|quark|xunlei&refresh=0|1`

| 项 | 说明 |
|----|------|
| `source` | 存储来源。`local`=本地同步目录；其余三个=对应网盘在项目里设置的「备份目标目录」 |
| `refresh` | 传 `1` 时清空该来源的 Provider / 目录清单 / 直链缓存后重新读取（对应播放器「重试」） |
| 成功 | `{"dirs": [{"id": "...", "label": "...", "name": "...", "root": true|false}], "error": ""}`，第一项恒为根目录 |
| 失败 | HTTP 200 + `{"dirs": [], "error": "具体原因"}`，前端在播放列表区域渲染错误面板，不弹异常堆栈 |

- 本地根目录 id 为空串，label 为「根目录（同步目录）」；其余为同步目录下的一级子目录（排除 `.GameSaveCloudDisk` 标记目录）；
- 云盘根目录 id **固定为空串**（v1.31.0 修正：旧版误把 `clouds[source].target_dir` 自身 handle 当一级子目录 id 返回，导致 `/player/videos`、`/player/stream` 按 `|` 分隔的目录链路逐级校验必然失败，表现为三家网盘视频全部无法播放）；label 取自 `target_dir_label`；其余为该备份目录下的一级子目录，其 id 即目录链路的第一级；
- 凭据缺失 / 凭据失效 / 未设置备份目标目录 / 列目录接口异常，均返回可读 `error` 文本。

### 8.8b `GET /player/dir/children` — 多级目录树懒加载（v1.30.0 新增）

`GET /api/projects/{name}/downloader/{cloud}/player/dir/children?source=...&dir=...&refresh=0|1`

返回**指定目录的直接子目录**（不含视频文件），支持任意层级：

- 本地：`dir` 为相对同步目录的 posix 路径，空串为根目录；后端 `resolve()` 后强制校验仍在同步目录内（防 `..` 穿越），并排除 `.GameSaveCloudDisk`；
- 云盘：`dir` 为用 `|` 连接的**目录 id 链路**（从备份目标目录的第一级子目录开始），空串为根目录；后端逐级 `list_dir` 校验每一级确实存在且为目录，任一环失效即返回错误，无法伪造 handle 越权访问；
- 响应：`{"children": [{"id": "...", "label": "...", "name": "...", "mtime": 秒, "has_children": true|false}], "error": "", "path": "当前路径可读名"}`；失败为 HTTP 200 + `error` 文本。

前端点击「目录」按钮打开目录选择框，逐级展开时调用本接口；选中任意层级后把该 `id` 传给 8.9 / 8.10 即可加载该目录的视频或播放。

### 8.9 `GET /player/videos` — 播放列表（v1.28.0 新增，v1.30.0 支持多级目录）

`dir` 语义与 8.8b 一致：本地为多级相对路径，云盘为 `|` 分隔的目录链路。其余不变。

**v1.31.0 修复**：云盘条目回传的 `dir_id` 改为**目录链路 trail**（不再是解析后的目录 handle），`dir_handle` 单独给出解析后的 handle；这样前端把 `dir_id` 原样传给 8.10 才能逐级校验成功，三家网盘视频恢复正常播放。旧版误传 handle 的播放列表数据由 `_find_dir_trail()` 在目标目录树内 BFS 兜底找回合法 trail，不越出备份目录。

`GET /api/projects/{name}/downloader/{cloud}/player/videos?source=...&dir=...&refresh=0|1`

只返回**当前来源、当前目录**下的视频文件，不做递归、不混入下载记录里已丢失的条目。

- 支持的常见视频扩展名：`mp4 / mkv / webm / flv / avi / mov / m4v / ts / m2ts / mts / 3gp / wmv / mpg / mpeg / m2v / vob / f4v / asf / ogv / ogm / rmvb / rm / divx / qt`；
- 本地条目会把「已下载记录」的标题、封面、标签按 `(sub_dir, file)` 合并进来，`_key` 保持 `sub_dir/file`，标签功能不受影响；
- 云盘条目 `_key` 为 `cloud:<source>:<dir>:<file_id>`，附带 `id` / `dir_id` / `source` / `file` / `size` / `downloaded_at`；
- 目录为空 → `{"items": [], "error": ""}`；读取失败 → `{"items": [], "error": "具体原因"}`。

### 8.10 `GET /player/stream` — 播放器视频流（v1.28.0 新增，v1.31.0 修复与增强）

`GET /api/projects/{name}/downloader/{cloud}/player/stream?source=...&dir=...&id=...&name=<文件名>&transcode=0|1|2`

`dir` 必须是**从备份目标目录开始的 `|` 分隔目录链路**（根目录为空串），由 8.9 返回的 `dir_id` 原样回传；v1.31.0 前 8.9 误回传「已解析后的目录 handle」，导致逐级校验必然失败、三家网盘视频全部无法播放，现已统一修正，并保留在目标目录树内 BFS 找回合法 trail 的旧数据兼容逻辑。

| 来源 | 行为 |
|------|------|
| `local` | 解析 `dir/name` 为同步目录下的真实文件，复用 §8.x 的 `media.py`：编码不兼容自动 ffmpeg 转码代理 + Range 206 流式 |
| 云盘 | 校验 `id` 属于 `dir` 且为受支持视频 → 调用各 Provider 的 `download_links()` 取带鉴权直链 → 后端转发浏览器 `Range` 请求，注入 Cookie / UA / Referer，**浏览器不接触任何凭据** |
| `transcode=1` / `transcode=2` | 仅云盘生效，ffmpeg 直接以 HTTP 直链为输入（注入鉴权头）：`1`=H.264/AAC 全量重编码，`2`=快速转封装为 fragmented MP4。`mkv/avi/ts/flv/rmvb` 等浏览器不支持的容器会自动按 `2` 处理；直链首次播放失败前端自动按 `1` 重试一次 |

- 直链带签名会过期：进程内缓存 5 分钟，失败时强制刷新并轮换候选线路（百度 PCS 双 UA + filemetas dlink、夸克双 UA、迅雷多 CDN 播放直链）；
- 代理层过滤 `application/json` / `text/html` / `mpegurl` 等非视频响应，避免把错误页当视频流返回；ffmpeg 输入增加 `-reconnect` 断线重连与多线路可达探测；
- 部分 CDN 忽略 `Range` 返回 200：后端按请求偏移跳过前缀并合成 `206 Content-Range`，保证拖动进度条可用；
- 百度：`d.pcs.baidu.com/rest/2.0/pcs/file` + `BDUSS` Cookie + 客户端 UA；备用 `api/filemetas` 的 `dlink`；
- 夸克：`POST /1/clouddrive/file/download` 取 `download_url`（带 `speedup_session`），直链需 `Referer: https://pan.quark.cn`、Cookie 与客户端 / Chrome 双 UA 候选；
- 迅雷：`GET /drive/v1/files/{id}` **优先取 `medias[].link.url` 播放链接**（v1.31.0：`web_content_link` 是限速下载直链，非会员在线播放会被限速），再回退 `links` 字典 / `web_content_link` / `_multi_links()`；直链需网页版 UA 与 `Referer: https://pan.xunlei.com/`，并连续取多条直链轮换 CDN 节点。

> 云盘在线播放依赖各网盘网页版私有接口与用户自身有效凭据，接口变更或账号风控时前端会显示对应错误信息，可点「重试」刷新；本地播放与「兼容转码」不依赖外网直链有效期。

### 8.11 `POST /directories/delete` — 删除下载子目录（v1.31.0 新增）

`POST /api/projects/{name}/downloader/{cloud}/directories/delete`

请求体：`{"name": "<一级子目录名>"}`

删除的是**本地同步目录下的一级子目录**，会连同目录内所有本地文件与子文件夹一并递归删除（前端先弹二次确认，明确「该目录下可能存有已下载的视频等本地文件，确认删除会把该目录连同目录内的所有文件、子文件夹一并永久删除且不可恢复」）。后端约束：

- `name` 必须通过 `validate_sub_dir()`：非空、无 `\ / : * ? " < > |`、不含路径分隔符与 `..`、非 Windows 保留名、长度 ≤80；
- 显式拒绝 `.GameSaveCloudDisk`（一致性时间戳目录）、同步目录根、`resolve()` 后越出同步目录的 junction / 符号链接，以及不存在或非目录的目标；
- 实际删除复用 `core/explorer.py` 的 `delete_entry()`（`shutil.rmtree` + 只读属性清除 + 删除后存在性兜底校验，文件被占用时如实报错）；
- 若被删目录正是当前 `settings.sub_dir`，自动清空该设置并返回 `cleared_sub_dir: true`，避免后续下载落到失效路径。

响应：`{"ok": true, "name": "<目录名>", "cleared_sub_dir": true|false}`；失败为 HTTP 400 + `{"detail": {"code": ..., "message": "中文原因"}}`。

> 本接口只删**本地**目录，不删除网盘上的任何文件；与「删除已下载记录」（8.6，仅删记录元数据、保留本地视频）是两个完全不同的操作。配套 `GET /directories` 列目录、`POST /directories` 新建目录。

### 8.12 收藏夹接口（api/downloader.py，v1.34.0 新增）

收藏夹数据文件为 `save_proj/data/downloader_favorites.json`，**全局唯一**，所有项目 × 所有网盘共用一份；URL 中的 `{name}` / `{cloud}` 仅用于校验项目与网盘合法，收藏记录自身携带 `project` / `cloud` / `source_id` 标记来源。存储层 `core/downloader/favorites.py` 使用 `RLock` + tmp/replace 原子写入。

#### 8.12.1 `GET /favorites` — 收藏夹清单

`GET /api/projects/{name}/downloader/{cloud}/favorites`

响应 `{"favorites": [...]}`，按加入时间正序返回全量收藏；搜索、时间范围、时间排序与分页均由前端完成。单条结构：

| 字段 | 说明 |
| --- | --- |
| `id` | 收藏唯一 id（`fv_` 前缀） |
| `alias` | 别名，全局唯一（大小写不敏感）、非空、最长 40 字 |
| `url` | 下载地址 |
| `created_at` | 原下载历史的创建时间（用于排序与时间范围筛选） |
| `favorited_at` | 加入收藏夹的时间 |
| `project` / `cloud` | 来源项目名 / 来源网盘 id（`baidu` / `quark` / `xunlei`） |
| `source_id` | 原下载历史记录 id，移除时用它精确还原 |

#### 8.12.2 `POST /favorites` — 加入收藏（从下载历史转移）

请求体：`{"history_id": "uh_xxx", "alias": "别名"}`。后端先校验 `history_id` 属于当前项目 / 网盘的下载历史，再校验别名（非空、≤40、全局唯一），写入全局收藏夹后**从下载历史删除该条**，实现「转移」而非「复制」。

响应：`{"favorite": {...}, "history": [...]}`（`history` 为删除后的下载历史，前端可直接替换本地列表）。

#### 8.12.3 `PUT /favorites/{fav_id}/alias` — 修改别名

请求体 `{"alias": "新别名"}`；排除自身做全局唯一校验。响应 `{"favorite": {...}}`。

#### 8.12.4 `DELETE /favorites/{fav_id}` — 移除并还原

从全局收藏夹删除，并按记录里的 `project` / `cloud` / `source_id` 把 URL、原 id、原时间还原到**原来的那一个下载历史列表**（`store.restore_history()` 按 id 去重，重复还原返回 `false`）。若原项目已不存在（`project_store.project_path()` 抛 `ProjectError`），则不再还原并在 `message` 中如实说明。

响应：`{"ok": true, "restored": true|false, "message": "中文说明", "project": "...", "cloud": "..."}`；成功还原时 `message` 包含原项目名与中文网盘名，例如 `已还原到原项目「日漫JoJo」/ 百度网盘 的下载历史`。

#### 8.12.5 错误与导入导出

- 别名重复 / 空别名 / 收藏不存在 / 下载历史不存在：统一 HTTP 400 + `{"detail": {"code": "FAVORITE_ERROR" 或 "BAD_REQUEST", "message": "中文原因"}}`；
- 全量导出包（仅数据版与完整版）新增 `downloader_favorites.json`；`POST /api/data/import/preview` 预览响应新增 `favorites` 字段表示收藏条数；应用导入时按 `id` 覆盖合并，别名冲突或结构损坏的条目跳过，统计写入导入结果 `favorites: {"added": n, "overwritten": n}`。

### 8.13 下载子目录可空与列表按页签分组（v1.35.0）

百度 / 夸克 / 迅雷三家网盘下载器共用以下目录规则，作用于 `POST /start` 之后的下载与上传链路。

#### 8.13.1 `sub_dir` 允许为空

- `PUT /settings` 可传 `{"sub_dir": null}` 或 `{"sub_dir": ""}` 清空子目录；`GET /settings` 回读为 `null` / 空。
- `POST /start` **不再**因为 `sub_dir` 为空返回「请先选择下载子目录」；`DownloadEngine.start()` 用 `str(settings.get("sub_dir") or "").strip().strip("\\/")` 归一化，空串即根目录。
- `GET /task` 返回 `task.sub_dir == ""`（空字符串）表示根目录。
- 关闭「下载到网盘」时文件直接落在本地同步目录根；开启时直接上传到网盘备份目标目录根（`cfg["target_dir"]`），两端都不会建空名子目录。
- `POST /records/upload`（手动上传下载记录）不再要求子目录非空：空时记录 JSON 落在 `target_dir` 根，非空时定位到 `target_dir/<sub_dir>`。

#### 8.13.2 相对目录计算

每条下载项的相对目录由 `engine.py::_rel_dir(job, group)` 统一计算，本地与网盘两侧一一对应：

| `sub_dir` | `group` | 相对目录 | 本地路径 | 网盘路径 |
| --- | --- | --- | --- | --- |
| 空 | 空 | `""` | 同步目录根 | 备份目标目录根 |
| 空 | `第1季` | `第1季` | 同步目录/第1季 | 备份目标目录/第1季 |
| `剧集` | 空 | `剧集` | 同步目录/剧集 | 备份目标目录/剧集 |
| `剧集` | `第1季` | `剧集/第1季` | 同步目录/剧集/第1季 | 备份目标目录/剧集/第1季 |

- `group` 用 `_safe_group_name()` 复用 `store.sanitize_name()` 清洗：替换 `\ / : * ? " < > |`、拒绝 `..`、防 Windows 保留名、限长 80，保证是安全的单层目录名。
- 相对目录为空时本地直接复用同步目录根，`_ensure_remote_path()` 直接返回 `target_handle`，不创建空名子目录。
- 非空相对目录在网盘侧按 `/` 逐级 `list_dir()` / `mkdir()`（`_ensure_remote_path()` → `_ensure_remote_dir()`），兼容百度的路径 handle 与夸克 / 迅雷的 fid/id handle；上传阶段用 `remote_cache` 按相对目录缓存 handle，同名目录只解析一次。

#### 8.13.3 `POST /start` 的 `items[].group`

列表下载（普通列表 / 剧集列表）解析出多个页签时，前端给每条勾选条目附加 `group`（页签名；优先取视频自带的 `season` 字段，缺失时按 URL 反查所属 tab 的 `label` / `key`）：

```json
{
  "url": "https://example.com/play/1",
  "platform": "general",
  "items": [
    {"url": "https://example.com/a.m3u8", "title": "第1季 01", "group": "第1季"},
    {"url": "https://example.com/b.m3u8", "title": "第2季 01", "group": "第2季"}
  ],
  "concurrency": 1
}
```

- 后端 `start()` 逐条用 `_safe_group_name()` 清洗并保留 `group`；`_set_items()` 由 `[(标题, URL)]` 改为 `[(标题, URL, 分组名)]`，`job["items"][].group` 与 `GET /task` 一并返回。
- 单页签或单视频时前端不传 `group`，该条不额外分组。
- `POST /resolve_vod` 对 `mode=list` 与 `mode=series` 都返回 `seasons`（多页签）与摊平后的 `videos`（每条带 `season`），因此普通列表与剧集列表均生效；探测失败回退到 `POST /parse_list` 时无多页签，不分组。

#### 8.13.4 下载记录、封面与网盘上传

- `records.json` 每条记录的 `sub_dir` 与 `thumbnail` 写的是**实际相对目录**（`sub_dir/group` 或空串），播放器多级目录树、播放列表与标签绑定按此定位文件；`resolve_media_file()` 支持 `sub_dir/file` 与 `file`，空串表示文件在同步目录根。
- `_download_phase()` 按每条 item 预建本地目录（相对目录为空时直接复用同步目录根），避免多个下载线程同时 `mkdir()` 的竞态。
- `_upload_phase()` 逐条把文件传到对应相对目录；创建网盘目录失败只把该条标记 `upload_status=failed` 并记日志，不影响其它分组继续上传。
- `下载记录.json` 固定上传到**基础目录**（`sub_dir` 或备份目标目录根），不进各页签子目录。
- 前端「上传记录到网盘」按钮取消「未选子目录时禁用」的限制；子目录选择对话框新增「使用根目录（不选择子目录）」按钮，等价于 `PUT /settings {"sub_dir": null}`。

### 8.14 插件体系、免责声明与界面扩展接口（v1.36.0）

本节描述 v1.36.0 新增的 `api/plugins.py`、`api/misc.py` 免责声明相关接口，以及插件槽位对**既有下载器接口**的影响。插件体系是可选扩展：`plugins/` 为空时本节所有接口返回全空结构，主程序行为与界面和未引入插件体系时完全一致（详见 [docs/plugins/01-插件体系总览.md](plugins/01-插件体系总览.md)）。

#### 8.14.1 `GET /api/plugins/meta` — 插件界面元数据

前端启动时调用一次，据此动态扩展平台下拉、「查看解析方案」抽屉分组与未来的网盘页签；**不缓存到用户数据**，每次随服务启动重新扫描 `plugins/`。

```json
{
  "total": 2,
  "schemes_count": 4,
  "plugins": [
    {
      "id": "iqiyi",
      "name": "爱奇艺公开流解析",
      "version": "1.0.0",
      "description": "移动版公开 SSR + 公开播放流接口……",
      "requires_cookie": false,
      "cookie_hint": "",
      "capabilities": { "single": true, "list": true, "series": true, "lines": false },
      "status": "ok",
      "error": ""
    }
  ],
  "platforms": [
    {
      "id": "iqiyi",
      "label": "爱奇艺",
      "hosts": ["iqiyi.com", "iqiyi.cn"],
      "required": [],
      "optional": [],
      "cookie_domain": "",
      "requires_cookie": false,
      "cookie_hint": ""
    }
  ],
  "clouds": [
    {
      "id": "mycloud",
      "name": "我的云盘",
      "provider_class": "provider:MyCloudProvider",
      "web_url": "https://pan.example.com/disk/main"
    }
  ],
  "errors": []
}
```

| 字段 | 说明 |
| --- | --- |
| `total` | 扫描到的插件总数（含加载失败的） |
| `schemes_count` | 所有插件贡献的解析方案条目数 |
| `plugins[]` | 每个插件的清单摘要；`status=error` 时 `error` 为中文诊断信息，**该插件不影响其它插件与主程序** |
| `platforms[]` | 追加到下载器「自动识别」平台下拉的项；`hosts` 供 URL 自动识别合并，`requires_cookie=false` 时不会生成 cookiefile |
| `clouds[]` | 预留的新网盘 provider 槽位；仅在插件同时提供可用 `provider_class` 实现时才真正接入工厂 |
| `errors[]` | `[{"id": "<插件id>", "error": "..."}]`，清单损坏 / import 失败 / 钩子异常均记录在此 |

空插件目录时返回 `{"total": 0, "schemes_count": 0, "plugins": [], "platforms": [], "clouds": [], "errors": []}`，前端 `applyPluginMeta()` 保持内置硬编码默认值，界面不出现任何「插件 / 扩展」字样、不新增下拉项或网盘页签。

#### 8.14.2 `POST /api/plugins/reload` — 运行时热重载

改完 `plugins/` 内的清单或代码后无需重启服务即可重新扫描并合并槽位，可重复调用。

```json
{
  "ok": true,
  "installed": {
    "platforms": ["iqiyi", "kpkuang"],
    "clouds": [],
    "errors": []
  },
  "meta": { "…": "同 GET /api/plugins/meta 的完整响应" }
}
```

`install()` 会 `load(force=True)` 重新读取清单，并把平台 **原地** 合并进 `platforms.PLATFORMS`（v1.36.0 起为 `list`）、`PLATFORM_LABELS` / `PLATFORM_HOSTS` / `FIELD_DEFINITIONS` / `REQUIRED_KEYS` / `COOKIE_DOMAINS`；新网盘则写入 `config.CLOUD_IDS`（同样由 tuple 改 list）、`CLOUD_NAMES` 与 `registry.PROVIDERS`。已 import 这些对象的模块共享同一引用，自动生效。重复调用不会重复追加（`pid in PLATFORMS` / `cid in CLOUD_IDS` 时跳过）。

#### 8.14.3 免责声明接口（`api/misc.py`）

| 接口 | 方法 | 说明 |
| --- | --- | --- |
| `/api/app/disclaimer` | GET | 查询同意状态与文案 |
| `/api/app/disclaimer/agree` | POST | 同意并使用 |
| `/api/app/disclaimer/reject` | POST | 不同意（锁定 + 关闭服务） |

**`GET /api/app/disclaimer` 响应：**

```json
{
  "agreed": false,
  "rejected": false,
  "required": true,
  "version": "1.36.0",
  "text": "1. 本工具（GameSaveCloudDisk）及其源代码仅供个人学习与技术研究使用……"
}
```

- `required = !agreed`：前端据此在首次启动时把「支持开发者」对话框切为 `consent` 模式（禁用关闭按钮 / 点遮罩 / Esc），必须点「同意并使用」。
- `text` 为完整免责声明文案（5 条），前端原样渲染在独立免责声明框内，**与上方暖色支持语使用不同字体颜色**。

**`POST /api/app/disclaimer/agree` 响应：** `{"ok": true, "agreed": true}`。写 `save_proj/data/.disclaimer_agreed`（记录版本号与时间）、删除 `.disclaimer_rejected`、清除运行期 `_REJECTED`；兼容性地补写旧 `.first_run_done` 标记，避免同意后又被旧的首次运行捐赠弹窗打扰。之后再次打开「支持开发者」对话框时，免责声明下方显示绿色打勾「用户已同意」。

**`POST /api/app/disclaimer/reject` 响应：**

```json
{
  "ok": true,
  "shutdown": true,
  "message": "您未同意《免责声明》，本地服务即将停止。必须同意《免责声明》才能使用本工具。"
}
```

删除 `.disclaimer_agreed`、写 `.disclaimer_rejected`、置 `_REJECTED=True`，并启动守护线程延迟 2 秒 `SIGTERM` 关闭服务；**这 2 秒内若用户重新同意则取消关闭**。

**拒绝态的请求中间件（`main.py`）：** 只要 `misc.is_rejected()` 为真，所有 `/api/*`（放行 `misc.is_disclaimer_path()` 即 `/api/app/disclaimer*` 前缀）一律返回：

```json
HTTP 403
{
  "code": "DISCLAIMER_REJECTED",
  "message": "您未同意《免责声明》，本地服务已停止。必须同意《免责声明》才能使用本工具。"
}
```

即便服务进程未成功退出、或拒绝标记在重启后仍然存在（`is_rejected()` 兼容磁盘标记），未同意前都无法调用任何业务接口，从而实现「必须同意才能使用」。

#### 8.14.4 插件槽位对既有下载器接口的影响

> 下表中 `GET /platforms`、`POST /start` 等为**相对路径简写**，与本章 8.1～8.13 一致；完整前缀统一为 `/api/projects/{name}/downloader/{cloud}`（例如 `GET /api/projects/日漫七龙珠_比鲁斯/downloader/baidu/platforms`）。`GET /api/cloud/{cloud}/account` 与 `POST /api/local/mkdir` 已是完整路径。

| 既有接口 | v1.36.0 变化 |
| --- | --- |
| `GET /platforms` | 平台清单由 `platforms_meta()` 用 `PLATFORM_LABELS.get()` / `FIELD_DEFINITIONS.get()` 生成，自动包含插件平台；「爱奇艺 / 看片狂人」即由此进入「自动识别」下拉 |
| `GET /parse_schemes` | `schemes.scheme_list()` 合并 `plugin_hub.scheme_items()`，新增 `plugin` 分组「插件扩展解析方案」；空插件不产生该分组 |
| `POST /parse_list` / `POST /parse_list/more` | `list_sources.detect_list_kind()` 先派发插件 `detect_list_kind`；`preview()` / `more()` 按 `kind.plugin` / `context.plugin` 精确路由插件钩子，返回 `None` 时抛 `ListSourceError`，内置规则不变 |
| `POST /resolve_vod` | `vod_series.resolve()` 先派发插件 `resolve_vod(url, mode, line_id)`；返回 `stage != "fallback"` 时直接采用。`stage="lines"` 表示先展示线路，`stage="content"` 表示直接展示季 / 选集，插件站点**不会**被误回退到普通解析 |
| `GET /video_info` | 单视频预览先派发插件 `resolve_media()`，命中即返回 `{"info": ...}` |
| `POST /start` | 真正启动下载前由 `_pluginize()` 用线程池并发调用插件 `resolve_media()`，把页面地址转换为真实媒体直链；已是 `.m3u8` / `.mp4` 直链或 `direct_url == url` 时原样保留，失败静默交回 yt-dlp 兜底 |
| `GET /api/cloud/{cloud}/account` | **既有接口**（`cookies.py`），v1.36.0 起前端在备份目标对话框打开时并行读取，`total > 0` 时展示「已用 / 总容量 + 进度条」；`total = 0`（迅雷官方不返回容量）静默隐藏 |
| `POST /api/local/mkdir` | **既有接口**（`explorer.py`），v1.36.0 起同步目录资源管理器「新建项目同名文件夹」复用；同名目录已存在时返回 `ExplorerError("{name} 已存在")`，前端提示「已存在，可直接选用」而非报错 |

#### 8.14.5 状态文件与用户数据隔离

免责声明相关状态文件全部落在 `save_proj/data/`，属用户数据，被 `.gitignore` 忽略，**绝不入库、不随导出包分发**：

| 文件 | 含义 |
| --- | --- |
| `.disclaimer_agreed` | 已同意（内容含版本号与时间戳） |
| `.disclaimer_rejected` | 已拒绝（重启后仍强制要求同意） |
| `.first_run_done` | 旧版首次运行标记（兼容保留） |

插件目录 `plugins/` 与文档 `docs/plugins/` 属于代码资产、随版本提交；插件运行期 `__pycache__/` 由 `.gitignore` 忽略。插件**不得**把 Cookie、站点抓取结果或用户数据写入工程目录，实测数据一律放系统 TEMP。

---

### 8.15 使用密语自动转存（v1.37.0）

#### 8.15.1 新增接口

| 接口 | 说明 |
| --- | --- |
| `GET /api/app/secret-transfer/notice` | **一次性消费**「转存成功」通知队列，返回 `{"notices": [...]}`，取走即清空。前端随主轮询调用，按 `id` 去重后弹出 **5 秒自动关闭**的 Toast。通知字段：`id / cloud / cloud_name / action(saved\|updated) / method(transfer\|upload) / reason(cookie\|update\|version_change) / message` |
| `GET /api/app/secret-transfer/status` | 诊断快照：`version / flags / pending / inflight / notices`，**不含任何凭据内容** |

文案：`action=saved` → 「已转存使用密语到百度网盘中」；`action=updated` → 「已更新使用密语到百度网盘中」（网盘名按 `cloud` 动态替换）。

#### 8.15.2 触发链路（全部异步，不阻塞 Cookie 对话框）

| 触发点 | 后端动作 |
| --- | --- |
| `POST /api/cloud/{cloud}/cookies`（新增） | 保存成功后调用 `secret_transfer.schedule(cloud, "cookie")` |
| `PUT /api/cloud/{cloud}/cookies/{alias}`（编辑） | 同上 |
| `POST /api/cloud/{cloud}/cookies/{alias}/select`（选用） | 同上 |
| 自动更新 `POST /api/update/apply` → `trigger_restart()` | 部署前写 `.pending_post_update` 标记 |
| 服务启动 `main.on_startup` | `startup_check()`：pending 标记存在或 `.versions` 版本号变化时，**还原三家标记**并逐个重新调度 |

后台线程内的判定顺序：

1. `credential_store.get_effective(cloud)` 取当前生效凭据 → `account_info()` + `list_dir(根目录)` **真实有效性检测**；
2. 该网盘的独立标记未置位才继续（置位后任何 Cookie 操作都不再转存）；
3. 网盘根目录无同名文件夹 → 转存整个官方分享目录（`action=saved`）；已有同名文件夹 → **只移除其中同名 `README.md`、绝不删除文件夹**，再转存最新 README（`action=updated`）；
4. 转存**成功**才写标记；失败不置位、静默跳过，用户重设有效 Cookie 时自动补转存；
5. 成功写一次性通知 → 前端 5 秒 Toast。

#### 8.15.3 三家转存 API（provider 内部实现，前端不感知）

| 网盘 | 链路 |
| --- | --- |
| 百度 | `/api/gettemplatevariable`(bdstoken) → `/share/verify`(randsk→BDCLND/sekey) → `/share/list`(root=1 / dir=子目录) → `/share/transfer`(fsidlist + path) |
| 夸克 | `share/sharepage/token`(pwd_id+passcode→stoken) → `share/sharepage/detail` → `share/sharepage/save`(fid_list+fid_token_list+to_pdir_fid) → `task`(status=2) |
| 迅雷 | `GET /drive/v1/share` → `GET /drive/v1/share/detail` → `POST /drive/v1/share/restore`(file_ids+parent_id+ancestor_ids) → `GET /drive/v1/tasks/{id}`(progress=100) |

三层能力由 `providers/base.py` 的 `ShareItem / ShareSnapshot` 与 `share_items() / transfer_items()` 抽象，编排逻辑（`core/secret_transfer.py`）对三家完全一致。官方分享地址集中在 `passion/app/share_links.json`，改地址只需改这一份配置。

> **平台限制**：三家网盘均不允许「转存自己创建的分享」（夸克 `code=41017`、迅雷明确报错、百度 `errno=2`）。若当前账号正是分享者本人，主路径会被平台拒绝，此时自动降级为上传工程内 `docs/GSYCD网盘同步工具二开和使用密语/README.md`（与分享中 README 内容一致），功能结果不变，`method=upload`。

#### 8.15.4 状态文件（全部在 `save_proj/data/`，用户数据、绝不入库）

| 文件 | 含义 |
| --- | --- |
| `.secret_transfer_flags.json` | 三家独立的「首次有效 Cookie 已转存」标记，含版本与时间戳；与工具首次使用标记 `.first_run_done` / `.disclaimer_agreed` 完全隔离 |
| `.pending_post_update` | 自动更新部署前写入，服务重启后消费 |
| `.secret_transfer_notices.json` | 一次性 Toast 通知队列（取走即清空） |


### 8.16 播放器视频轨道与跳过区域（v1.38.0）

> 本地、百度、夸克、迅雷四处的播放器共用同一个 `dlgPlayer` 单例（通过 `source` 切换来源），因此视频轨道 / 跳过区域只需实现一处，三家逻辑天然一致。原 `<input type="range" class="pl-seek">` 进度条被自绘 `player-track-panel` 替代：刻度、已播放填充、**红色播放头**（`:style="{ left: skipPct(dlgPlayer.curTime) }"`）与叠加的跳过区域矩形。

#### 8.16.1 新增接口

全部挂在 `api/misc.py` 的 `misc.router` 上（已在 `main.py` 注册），无需新增 router。

| 接口 | 说明 |
| --- | --- |
| `GET /api/app/skip-configs` | 返回 `{"active_id": "...", "configs": [...]}`：全局配置清单 + 当前「使用中」配置 id，供播放器打开时初始化 |
| `POST /api/app/skip-configs` | 新建配置。body `{"name": "...", "regions": [...], "activate": true}`；**名称唯一**（去首尾空白 + 大小写不敏感）、最长 24 字，默认同时设为「使用中」。返回 `{"config": {...}, "active_id": "..."}` |
| `PUT /api/app/skip-configs/{config_id}` | 更新既有配置的区域（可选 `name` 改名，改名同样做唯一校验）。body `{"regions": [...], "name": "..."}` |
| `DELETE /api/app/skip-configs/{config_id}` | 删除配置；若删除的是「使用中」配置，同步清空 `active_id` |
| `POST /api/app/skip-configs/active` | 设置 / 取消「使用中」。body `{"id": "..."}`，传空字符串 `{"id": ""}` 表示取消自动套用 |

业务错误统一返回 `400`，响应体为 `{"detail": {"code": "SKIP_CONFIG_ERROR", "message": "面向用户的中文提示"}}`。配置条数上限 60、单条配置区域上限 10、单个时间点上限 86400 秒；所有区域写入前按起点排序并校验 `end > start`。

#### 8.16.2 数据模型与状态文件

| 字段 | 含义 |
| --- | --- |
| `id` | 区域 / 配置唯一 id（前端 `sk_`、后端 `skc_` 前缀） |
| `start` / `end` | 绝对秒数，浮点，保留 2 位小数 |
| `to_end` | 末点是否**锚定视频末尾**（拖动右边缘到距末尾 ≤0.25 秒即自动置位） |
| `tail_offset` | `to_end` 区域「距视频末尾多少秒开始」，使片尾跳过区在片长不同的视频上保持相同尾部跨度 |
| `active_id` | 全局「使用中」配置 id；打开任意视频 `loadedmetadata` 后自动套用，切换视频重新套用 |

状态文件：`save_proj/data/player_skip_configs.json`（用户数据，随 `save_proj/` 被 `.gitignore` 忽略，**绝不入代码库**）。写入用临时文件原子替换 + `threading.RLock` 保护；`active_id` 指向不存在的配置时自动归零，兼容手工改坏的数据。

#### 8.16.3 前端状态机要点

- **拖拽**：`skipRegionDown()` 在按下瞬间记录 `{mode, startX, rectW, dur, origStart, origEnd, pointerId}` 快照，`skipDragMove()` 用 `(clientX - startX) / rectW * dur` 换算 delta，绝不在上一次结果上累加，避免浮点漂移与「越拖越偏」；`mode = start | end | move` 三态分别只改起点 / 只改末点 / 整体平移（宽度严格保持 `origEnd - origStart`）。最短宽度 `SKIP_MIN_LEN = 0.5` 秒。
- **定位到播放**：`skipLocate('start' | 'end')` 把起点或末点对齐红线，另一侧按原宽度跟随平移；触边时整体反向平移，保证 `start < end` 且完整落在 `[0, duration]`。贴尾锚定区域无法右移时保持贴尾并给出明确提示，不静默无反应。
- **自动跳过**：`skipMerged()` 合并重叠 / 相邻区间（否则跳到 A 的末点仍落在 B 里会连锁反复 seek）；`timeupdate` 命中区间即 `video.currentTime = end + 0.02`，配合 `SKIP_SETTLE_MS = 700` 冷却；拖拽编辑中、配置 / 标签对话框打开时暂停自动跳过。
- **开头区域**：`skipOnMetaReady()` 在 `loadedmetadata` 后（且在恢复上次播放进度之后）检查当前时间，若落在开头区域则直接从末点起播。
- **贴尾结束**：`skipHandleTailEnd()` 暂停视频、1500ms 防抖后复用 `playerOnEnded()`，从而自动套用列表播放 / 列表循环 / 单视频循环逻辑切到下一个视频；`playerStartCurrent()` 切换视频时清零 `_endGuardAt` 与 `_settleUntil`，避免上一集防抖拖住下一集。
- **属性面板**：首次选中自动展开一次（`propsAutoShown`），用户手动隐藏后不再强制弹出；`dirty` 标记相对当前配置的未保存改动，工具栏显示「有未保存的修改」。

#### 8.16.4 配置流程

1. 「保存配置」→ 输入**唯一名称** → `POST /api/app/skip-configs`（默认设为使用中）→ 按钮变为「更新配置」；
2. 「选择已有配置」→ 列表选用 / 取消使用中 / 二次确认删除 → `POST /active` 或 `DELETE`；
3. 已选用配置后点「更新配置」→ 弹窗二选一：「保存为新配置」（需输入不重复的新名称）或「更新原有配置」（`PUT` 写回）；
4. 选用后播放其他视频，`loadedmetadata` 自动套用：普通区域按绝对秒数映射，贴尾区域 `end = 新视频时长`、`start = 新视频时长 - tail_offset`。

#### 8.16.5 验证

后端 `py_compile` + 5 个接口 CRUD / 校验冒烟全通过；前端 `node --check`、Vue 3.4.38 运行时模板真实编译、50 条状态机断言、Chrome headless CDP 真实浏览器 40 条交互断言（轨道渲染、鼠标拖拽左右边缘与整体平移、Delete 键、属性面板显示 / 隐藏、定位到播放、保存 / 选用 / 更新配置、自动跳过、贴尾结束、控制台无 JS 异常）全部通过。测试配置均在使用后清理，不污染用户数据。

### 8.17 备份设置「跳过已有同名文件」（v1.39.0）

> 右侧内容区「备份设置」卡片的「立即备份」按钮右侧新增开关，**默认关闭**、需用户手动开启。开关状态按「项目 × 网盘」持久化，百度 / 夸克 / 迅雷三家页签各自独立；由同一份备份引擎 `core/engine.py::_run` 读取，因此**立即备份**（`POST /api/projects/{name}/backup`）与**定时备份**（`scheduler.start_backup(..., source="scheduled")`）天然统一生效，三家 provider 也共用同一实现。

#### 8.17.1 配置字段与接口

沿用既有接口，无新增路由：

| 项 | 说明 |
| --- | --- |
| `PATCH /api/projects/{name}/config` | body `{"cloud": "baidu", "cloud_patch": {"skip_existing": true}}`；`CloudPatch` 显式声明 `skip_existing: bool \| None`，`update_cloud_cfg` 白名单放行该字段 |
| `GET /api/projects/{name}` | 返回 `project.clouds[cloud].skip_existing`，老项目由 `project_store.load()` 在内存中补默认 `false`（不改已有数据），前端与引擎都能稳定拿到布尔值 |
| 默认值 | `false`（`_cloud_default()`），关闭时备份行为与 v1.38.0 **完全一致**：覆盖式清空目标目录 + 全量上传 |

> AGENTS.md 约定：Pydantic 模型新增字段必须显式声明，否则会被静默丢弃；`update_cloud_cfg` 另有字段白名单，两处都要加。

#### 8.17.2 语义（对齐 `rsync --ignore-existing`）

| 规则 | 实现 |
| --- | --- |
| 同名即跳过 | 只要「文件实际要上传到的那个网盘目录」下已存在同名文件就跳过，**不比较内容 / 大小 / 修改时间**；即使本地较新也不会更新云端 |
| 目录不参与判定 | 只把 `list_dir` 中 `is_dir=False` 的条目当作「已有同名文件」；目录名不算同名，目录本身仍照常下钻 / 创建（与 rsync 的目录语义一致） |
| 精确匹配 | 云端清单以 **`(相对目录元组, 文件名)`** 为键，避免 `S1/ep1.mp4` 与 `S2/ep1.mp4` 互误跳过；文件名精确匹配（区分大小写），云端同名项是文件夹时不跳过 |
| 只检查目标目录层次 | 仅递归快照网盘备份目标目录树，隐藏时间戳目录 `.GameSaveCloudDisk` 不下钻、不计入 |
| 保留云端原有内容 | 开启后**不再执行覆盖式清空**，只补传云端缺少的文件；云端已有文件原样保留，本地已删除的文件也不会从云端移除 |

**为什么开启时必须不清空**：原备份是覆盖式 —— `_run` 会先 `delete_same_names(target_handle, existing_names)` 清空目标目录再全量上传。若开启跳过仍清空，云端就没有任何同名文件可跳过，功能形同虚设。因此开关开启时跳过清空步骤，改为增量补传；关闭时完全保持原逻辑，零风险。

#### 8.17.3 云端同名清单与容错

`BackupEngine._cloud_file_index(provider, target_handle, job, max_dirs=300)` 在上传**开始前一次性** BFS 递归列出目标目录树，返回 `{相对目录元组: 该目录下已有文件名集合}`：

- 一次性快照而非逐文件查询：避免并发上传时把刚上传的文件误判为「已存在」，也避免大量请求；
- `max_dirs=300` 防止目录过多导致请求风暴；
- **任一目录读取失败 / 超限时抛异常，调用方立即把 `skip_existing` 置为 `False` 并回退到原覆盖式逻辑**（清空 + 全量上传），同时在任务日志写明「本次按原覆盖逻辑备份，跳过同名不生效」。原则是**宁可重复上传，绝不漏备**，绝不在信息不完整时误跳过。

#### 8.17.4 备份主链路改动点

| 阶段 | 关闭（默认） | 开启 |
| --- | --- | --- |
| 云端清单 | 不读取 | 上传前递归快照一次 |
| 目标目录 | `delete_same_names` 清空全部子项 | **不清空**，保留原有内容 |
| 文件集合 | 全部本地文件 | 过滤掉「对应目录下已有同名」的文件，`job.skipped_files` 计数 |
| `total_files` / `total_bytes` | 全部文件 | 仅待上传文件（进度条按实际上传字节计算） |
| 隐藏时间戳目录 | 随清空被删除后由 `_ensure_stamp_dir` 重建 | 复用已有目录，上传新 TST 前**单独删除旧 `TST_` 项**（仅该隐藏目录内，绝不触碰用户文件） |
| 结果 | `备份完成：N 个文件` | `备份完成：X 个文件，跳过 N 个同名文件`；全部同名时 `网盘已存在全部 N 个同名文件，本次无需上传`（仍照常写时间戳 / 快照 / 基线） |
| 备份历史 `mode` | 覆盖 | 跳过同名 |

一致性预检（本地 / 云端时间戳比对）仍位于上传之前：完全一致时直接 `status=skipped` 不进入上传；本地有增删时 `_refresh_local_states` 会刷新时间戳、基线逐项比对兜底，不会误判一致而漏掉新文件。

#### 8.17.5 前端

`passion/web/index.html` 备份设置「立即执行」行：`<el-switch v-model="projectDetail.clouds[c].skip_existing" @change="v => onSkipExistingChange(c, !!v)">`，外包 `.skip-existing-box` 暗色小卡片（开关 + 标题 + 简要说明 + `title` 悬浮完整说明），开启时 `.is-on` 蓝色高亮；`app.js::onSkipExistingChange` 经 `saveCloudCfg` 持久化并给出操作提示。「备份方式」说明随开关状态动态切换为「跳过同名：本次备份不再清空…」，避免与覆盖上传文案自相矛盾。

#### 8.17.6 验证

- `node --check`、`py_compile`、Vue 3.4.38 运行时模板真实编译（无 warning）；
- 备份引擎真实逻辑单测 **23 passed, 0 failed**：默认关闭覆盖式、开启不清空且精确跳过、不同子目录同名不误跳过、云端同名是目录不跳过、列目录失败安全回退、全部同名 0 上传、隐藏时间戳目录不下钻；
- 配置接口冒烟 **ALL_PASSED**：老项目默认关闭、三家独立持久化与回读、未声明字段被丢弃、测试后配置完全恢复原值；
- Chrome headless CDP 真实浏览器 **16 passed, 0 failed**：开关位于「立即备份」右侧、默认关闭、说明文案、真实 DOM 点击开启 / 关闭并落盘、高亮样式、备份方式文案动态切换、三家页签均渲染、控制台无 JS 异常。

### 8.18 播放器双轨道：红线专用拖拽轨道（v1.39.1）

> 本节为**纯前端交互**优化，不新增任何后端接口；`GET /api/app/skip-configs*` 等既有接口与全局跳过区域配置数据格式保持不变。本地 / 百度 / 夸克 / 迅雷三家播放器共用同一个 `dlgPlayer` 单例，因此改一处即四端统一生效。

#### 8.18.1 双轨道职责分离

v1.38.0 的 `ptrack-lane` 同时承担三件事（红线显示、点击 seek、跳过区域编辑），拖拽红线与拖拽区域共用一套指针事件，容易互相误触。v1.39.1 拆成上下两根轨道：

| | 主轨道 `.ptrack-lane`（32px） | 矮轨道 `.ptrack-scrub`（12px，新增） |
| :--- | :--- | :--- |
| 职责 | **跳过区域编辑**：选中、左右边缘拖拽改起止、中间整体平移、Delete 删除 | **红线 / 当前播放位置**：点选定位、按住拖拽 |
| 红线 | `.ptrack-playhead` 红色竖线 + 菱形，**只读展示**，保留 v1.38.0 观感 | `.pscr-playhead` + `.pscr-thumb` 可抓握红色圆点，可交互 |
| 点击空白 | `skipTrackClear()`：仅清空 `selectedId`，**不再 seek** | `scrubDown()`：立即定位播放并进入拖拽态 |
| 拖拽 | `skipRegionDown()` 三态快照状态机（不变） | `scrub*` 独立状态机 |

两根轨道都是 `.ptrack-main` 的 100% 宽子元素、共用 `skipPct(curTime)` 百分比基准且 border 宽度一致，因此**同一播放位置下两根红线的屏幕 x 严格对齐**（浏览器实测偏差 < 1.5px）。右侧属性面板仍跨两行、可显示 / 隐藏。

#### 8.18.2 scrub 状态机与「丝滑」实现

| 方法 | 作用 |
| :--- | :--- |
| `scrubDown(ev)` | 校验左键 / `duration`；快照 `{pointerId, rectLeft, rectW, dur}`，立即 `d.curTime = t` 并 `skipSeek(t, true)`；在 `window` 上注册 `pointermove` / `pointerup` / `pointercancel` |
| `scrubMove(ev)` | 按 `pointerId` 过滤；`scrubTimeFromX()` 换算时间，**每次移动都即时更新 `d.curTime`**（红线跟手零延迟），真实 seek 交给 `scrubQueueSeek()` |
| `scrubQueueSeek(t)` | `requestAnimationFrame` 节流：每帧最多一次 `skipSeek`，避免云盘直链 / 高码率视频被密集 seek 打爆；无 rAF 环境降级为 `setTimeout(…, 16)` |
| `scrubUp(ev)` | 取消尚未提交的帧，以最后一次指针位置做一次精确 seek，然后 `scrubCleanup()` |
| `scrubHover` / `scrubLeave` | hover 位置换算为 `_scrubHoverT`，驱动时间气泡与幽灵填充；拖拽中忽略 hover |
| `scrubCleanup()` | 取消 rAF、清空 `_scrub` / `_scrubHoverT`、移除全部 window 监听；由 `skipCleanupDrag()` 统一调用，切视频 / 关播放器 / 重选区域时一并收尾 |

参考 Video.js `SeekBar`（`mousedown` → scrubbing → `mousemove` 按 `距离 × duration` 换算 → `mouseup` 结束）与主流播放器的拖拽实践，针对本项目的**自动跳过机制**补了四个防坑设计：

1. **拖拽期冻结 `timeupdate` 回写**：`playerOnTime()` 在 `_scrub` 存在时既不覆盖 `d.curTime`，也不调用 `skipAutoCheck()`。seek 是异步的，`timeupdate` 会带回旧 `currentTime`，若照常回写会造成红线「回弹 / 抖动」的视觉欺骗。`skipAutoCheck()` 内另有 `_scrub` 判断双保险。
2. **持续刷新自动跳过冷却**：`skipSeek(t, true)` 每次把 `_settleUntil` 推到 `now + SKIP_SETTLE_MS(700)`，松手时再设一次。用户把红线拖进某个跳过区域后，不会被立刻弹到该区域末点；冷却结束后若仍在区域内才按既有规则跳过。
3. **末尾保护 `SCRUB_END_GUARD = 0.05`**：所有手动定位钳在 `[0, duration - 0.05]`。`currentTime` 精确等于 `duration` 会立即触发 `ended`，在「列表播放」下会误切下一集（Video.js 同样做了 `newTime === duration → -0.1` 的保护）。
4. **气泡不被裁切**：矮轨道刻意 `overflow: visible`（主轨道仍为 hidden），时间气泡 `bottom: calc(100% + 6px)` 向上浮出、`z-index: 20`。这是播放器进度条 tooltip 的经典 bug。

#### 8.18.3 「添加跳过区域」规则变化

| 项 | v1.38.0 | v1.39.1 |
| :--- | :--- | :--- |
| 起点 | 固定从轨道开头 `0` 起找空位 | **红线当前位置 `d.curTime`** |
| 默认长度 | 10 秒 | **30 秒**（`SKIP_ADD_LEN`），短片按可用长度收缩 |
| 冲突处理 | 从开头向后顺延 | 以红线为锚点向后顺延到最近空位，**宽度保持 30 秒**；靠近片尾放不下时整体贴尾 |
| 反馈 | 固定文案 | 落点等于红线时提示「已在当前红线位置新增 30 秒…」；因避让 / 贴尾而偏离时提示实际起点 |

短视频（时长 < 30 秒）收缩时**刻意留出大于 `SKIP_TAIL_EPS(0.25)` 的尾部余量**（`want = min(30, max(0.5, dur - 0.3))`）。否则 `skipNormalizeRegions()` 会把这个「自然覆盖到末尾」的区域判定为 `to_end: true` 的贴尾锚定区，播放时按「本集结束」处理、直接切下一集；默认长度从 10 秒改为 30 秒后该边界明显更容易触发。配置恢复时 `skipRegionsFromConfig()` 缺失 `end` 的兜底值同步改为 30 秒。

#### 8.18.4 样式与主题

矮轨道用蓝色凹槽（`#1b2838 → #101a27`、亮蓝边框、内阴影）与主轨道的中性深灰明确区分；红色圆点 `radial-gradient` + 光晕，hover 放大 1.2 倍、dragging 放大 1.35 倍并转红色描边；`cursor` 依次 `pointer → grab → grabbing`。已播放填充、hover 幽灵填充、时间气泡均为暗色主题配色。影院模式 UI 淡出时整块 `player-track-panel`（含双轨道）同步淡出，无需额外处理。

#### 8.18.5 验证

- `node --check`、`py_compile`、Vue 3.4.38 运行时模板真实编译（无 warning，30 个 `skip*` / `scrub*` 方法引用全部有定义）；
- 状态机逻辑单测 **75 passed, 0 failed**：30 秒默认长度 / 起点对齐红线 / 重叠顺延 / 贴尾 / 短片 / 上限、主轨道点击不 seek、点选定位与末尾保护、rAF 节流（连续 move 只入队一帧）、松手精确 seek、拖拽期冻结回写、hover 气泡、清理链路、自动跳过回归；
- v1.38.0 原有逻辑回归 **50 passed, 0 failed**（定位到播放宽度不变、三态拖拽、区间合并、贴尾切集、配置跨片长映射等）；
- Chrome headless CDP 真实浏览器 **49 passed, 0 failed**：双轨道 DOM / 尺寸 / 等宽对齐 / overflow visible、工具栏与提示文案、真实 DOM 点击添加区域、主轨道点击空白不 seek、真实鼠标点选与多步拖拽、dragging 视觉态、拖拽中 `timeupdate` 不回弹、末尾保护不触发 ended、hover 气泡与幽灵填充、红线 x 对齐、主轨道区域拖拽与自动跳过回归、控制台无 JS 异常；
- 真实渲染截图目视检查：矮轨道清晰可辨、与橙色跳过区域明确区分，气泡完整不裁切，配色与暗色主题一致。

### 8.19 「同步到其他网盘」前置勾选对话框（v1.39.2）

> 本节为**纯前端交互**优化，**后端零改动**：`POST /api/projects/{name}/cloud-sync-target` 接口、请求体 `CloudSyncTarget{cloud, target_cloud}`、返回 `created` / `already` 字段，以及「同名目录复用、缺失新建、完成后自动把目标页签备份目标指向该目录」的既有语义全部保持不变。

#### 8.19.1 交互变化

| | v1.39.1 及之前 | v1.39.2 |
| :--- | :--- | :--- |
| 点击按钮 | `ElMessageBox.confirm` 单确认框 | 弹出 `dlgSyncTarget` 勾选对话框 |
| 目标范围 | 除当前页签外的**全部**其他网盘，不可选择 | 列出三家（按 `cloudIds` 渲染）**默认全勾选**，可逐家取消 / 全选 |
| 确认后 | 一次性遍历全部其他网盘 | 只遍历「非源 + 已勾选」的目标 |

对话框 `width=520px`、`align-center`；顶部 `.st-src` 显示**同步来源**（网盘名 + 备份目标显示路径），`.st-tip` 说明「默认已全部勾选，仅同步**文件夹结构**，各网盘逐级检查同名目录，已存在则复用不做任何改动、缺失才自动新建，完成后被勾选网盘的备份目标将自动指向该目录，不会复制任何存档内容」；`.st-list` 每行一张整行可点击的勾选卡片，当前网盘显示为「来源」且禁用；底部「全选 / 取消全选」与「将同步 N 个网盘」实时计数；footer「取消 / 确认同步」。

#### 8.19.2 后端零改动的设计

后端 `cloud_sync_target` 一次只处理**一个** `target_cloud`：

```python
target = (body.target_cloud or "").strip()
if target and target != body.cloud and target in config.CLOUD_IDS:
    other = target
else:
    other = next((c for c in config.CLOUD_IDS if c != body.cloud), None)
```

因此前端按勾选集合逐个调用即可，无需新增批量接口、无需改后端：

```js
const targets = (this.cloudIds || []).filter((c) => c !== d.source && !!d.selected[c]);
for (const target of targets) {
  await api('POST', `/api/projects/${encodeURIComponent(this.selectedName)}/cloud-sync-target`,
    { cloud: d.source, target_cloud: target });
}
```

**源网盘必须严格排除**：由上面的 fallback 可见，若把 `target_cloud == body.cloud` 传进去，后端不会报错，而是静默取「第一个非源网盘」，会把目录同步到用户没有勾选、也没有预期的网盘。前端在 UI（`:disabled` + 「来源」徽标）、`syncTargetSet` / `syncTargetToggleAll`（跳过源）、`syncTargetConfirm`（过滤 `c !== d.source`）四处同时拦截。

#### 8.19.3 前置校验与取值对齐

原 `syncTargetToOther` 用 `this.cfg`（`activeCloud` 的计算属性）取 `target_dir_label`，跨页签时可能误读。v1.39.2 改为按传入的 `cloud` 从 `projectDetail.clouds[cloud]` 取值，并与后端 `cloud_sync_target` 第 209–215 行完全同款：

```js
const cfg = (this.projectDetail && this.projectDetail.clouds && this.projectDetail.clouds[cloud]) || {};
const label = String(cfg.target_dir_label || (cloud === 'baidu' ? cfg.target_dir : '') || '').trim();
if (!label)            → '当前页签备份目标缺少显示名称，请先重新浏览选择一次备份目标目录'
if (label === '网盘根目录') → '备份目标为网盘根目录，无法同步目录结构'
```

百度允许用 `target_dir`（本身即路径）回退，普通网盘必须要有 `target_dir_label`，避免拿目录 id 冒充显示路径通过校验。前置校验放在弹框之前，避免逐个网盘调用时重复报同一错误；`cloudIds` 中没有其他网盘时同样在弹框前提示「没有其他网盘可同步」。

#### 8.19.4 结果汇总与边界

确认时逐个 `await`，按 `already` / `created` / 异常分别汇总 `ok`（新建 N 级目录）、`dup`（已存在同名目录、未做改动）、`fail`（错误原因）：

| 场景 | 处理 |
| :--- | :--- |
| 有新建 + 有已存在 | 先给「同步完成」成功 Toast，再补一条「已存在同名目录，未做改动」 |
| 全部已存在 | 只提示「已勾选的 X 均已有同名目录，未做任何改动」，**不误报**「同步完成」 |
| 单个网盘抛异常 | 记入 `fail`，**不中断**其余勾选网盘，最后一条错误 Toast 汇总全部失败原因 |
| 零勾选 | **保持对话框打开**，提示「请至少勾选一个需要同步的其他网盘」，不发起任何请求 |
| `busy` 期间 | 全部勾选控件禁用、确认按钮 loading，重复点击确认直接忽略 |

每次打开对话框都重置为「全部勾选」，避免沿用上次的取消状态；完成后调用 `loadProject()` 刷新项目详情，使新指向的备份目标即时可见。

#### 8.19.5 样式与主题

`.st-*` 系列暗色主题样式：整行卡片 `.st-item` 用透明原生 `<input type="checkbox" class="st-native">`（`position:absolute; inset:0; opacity:0`）铺满覆盖，既保留原生 `checked` / `disabled` / `change` 语义与键盘可访问性，又让点击卡片任意位置都能切换；视觉层自绘 `.st-box` 勾选框（18px 圆角方块、选中蓝色 + 外发光）+ `.st-tick` 打勾动画（`rotate(42deg) scale(0→1)`）、`.st-dot` 三家品牌色圆点（百度 `#4a9eff` / 夸克 `#a78bfa` / 迅雷 `#ff9f66`，由 `syncTargetTint()` 提供）、`.st-badge` 来源徽标；选中态蓝色高亮边框 + 内发光，来源态虚线边框 + 低对比 + 灰色打勾，hover / locked 各有区分。配色全部走现有 `--primary` / `--border-soft` / `--text-*` 变量与蓝色半透明叠加，与当前暗色主题一致。

#### 8.19.6 验证

- `node --check`、`py_compile`、Vue 3.4.38 运行时模板真实编译（无 warning，`syncTarget*` 8 个方法引用全部有定义）；
- 专项逻辑单测 **48 passed, 0 failed**：仅弹框不发起同步 / 默认全勾选 / 每次打开重置 / 前置校验（缺名称、根目录、无其他网盘）/ 勾选与全选与计数与品牌色 / 源网盘不可取消且不传后端 / 只同步勾选目标 / 零勾选保持打开 / 已存在·新建·失败·混合结果汇总 / 单个失败不中断 / 忙碌防连点 / 插件扩展网盘自动适配；
- v1.38.0 回归 **50 passed, 0 failed**、v1.39.1 回归 **75 passed, 0 failed**；
- Chrome headless CDP 真实浏览器 **30 passed, 0 failed**：对话框真实渲染可见 / 标题与来源路径 / 说明文案、三家默认全勾选 / 源网盘禁用与「来源」徽标 / 品牌色互异 / 实时计数、暗色背景与蓝色高亮 computed 样式 / 自绘勾选框 18px、真实鼠标点击取消勾选 / 全选 / 取消全选、零勾选保持对话框打开且不发请求、只同步被勾选的迅雷（未勾选的夸克与源网盘均不处理）、确认后关闭对话框并刷新项目详情、全流程控制台无 JS 异常；
- 真实渲染截图目视检查：卡片层次、蓝色高亮、打勾动画、品牌色圆点与来源徽标清晰，源网盘的虚线低对比态与可选项区分明确，无错位 / 重叠 / 文字截断，配色与当前暗色主题一致。

---

### 8.20 UI 窗口显示器选择（api/misc.py + core/display_settings.py，v1.56.0 新增）

左栏项目列表页脚右侧新增设置齿轮，点击弹出设置对话框，可把本程序界面窗口指定到某块显示器。默认选中主显示器，与启动终端所在屏无关——解决此前 `--app=` 窗口被硬编码到副屏、总开在「另一个显示器」的问题。

#### 8.20.1 `GET /api/app/monitors` — 枚举显示器与当前选择

响应：

```json
{
  "ok": true,
  "monitors": [
    { "id": "\\\\.\\DISPLAY2", "name": "主显示器", "label": "主显示器 · 2560 × 1440",
      "width": 2560, "height": 1440, "x": 0, "y": 0, "primary": true },
    { "id": "\\\\.\\DISPLAY1", "name": "副显示器", "label": "副显示器 · 1920 × 1080",
      "width": 1920, "height": 1080, "x": -1920, "y": 0, "primary": false }
  ],
  "current_id": "\\\\.\\DISPLAY2", "count": 2, "platform": "windows"
}
```

- `id` 用 Win32 显示器设备名（`\\.\DISPLAYn`），比枚举序号更能扛住显示器插拔 / 顺序变化；
- `label` 是「名称 · 宽 × 高」，直接作为下拉框显示文案；`x/y` 是该屏在虚拟桌面中的左上角坐标（副屏可为负）；
- `current_id` 为当前生效选择：**未设置时为 `primary=true` 的主显示器**，无主标记时退回枚举第一个；
- 非 Windows 平台返回 `monitors: []`、`platform: "unsupported"`，界面降级为提示、不影响其他功能。

#### 8.20.2 `POST /api/app/display-settings` — 保存选择并立即移动窗口

请求体：`{"monitor_id": "\\\\.\\DISPLAY1"}`。响应：

```json
{ "ok": true, "monitor_id": "\\\\.\\DISPLAY1",
  "monitor": { "id": "\\\\.\\DISPLAY1", "name": "副显示器", "...": "..." },
  "moved": 1 }
```

- `monitor_id` 必须是当前系统真实存在的显示器 id，否则 `400` + `{"detail":{"code":"INVALID_MONITOR","message":"显示器不存在或已断开连接（…）"}}`；
- 保存后同步调用 `MoveWindow` 把**已打开**的本应用窗口移动到目标屏（`moved` 为成功移动的窗口数，按类名 `Chrome_WidgetWin_1` + 标题含「游戏存档云备份管理器」精确匹配，绝不碰其他程序），无需重启即可生效；
- 选择持久化到 `save_proj/data/display_settings.json`（用户数据，随 save_proj 被 gitignore 忽略）；下次 `embedded_browser.launch()` 开新窗口时读取该 id 设置 `--window-position/--window-size`，保证「改了就生效」与「下次启动仍正确」两条路径一致。

#### 8.20.3 环境变量强制覆盖（高级）

`GSCD_BROWSER_MONITOR` 可覆盖界面选择，供 DLSS 5 整屏捕获等固定屏幕场景使用：`primary` / `secondary` / `auto` / `terminal`（跟随终端窗口所在屏，历史行为）/ `off`（不指定位置，沿用 Chrome 默认）。不设置时走界面选择（默认主显示器）。

#### 8.20.4 验证

- `py_compile`（display_settings / embedded_browser / misc）+ `node --check` 通过；
- 离线核心逻辑单测通过：枚举 2 屏、默认主显示器、设备名定位几何、未设置回退主屏；
- 8766 真实 HTTP 冒烟通过：枚举接口返回 2 屏且 `current_id` 为主屏、切换到副屏后回读持久化生效、非法 id 返回 400、恢复主屏成功、`moved=1`；
- CDP 真浏览器验证通过：齿轮右对齐 + SVG 图标、真实鼠标点击弹出「设置」对话框（520×276）、字段名与说明正确、下拉框默认选中「主显示器 · 2560 × 1440」、展开后 2 个选项（主 / 副 + 分辨率）、切换到副屏保存成功且对话框关闭、控制台 JS 异常 0；截图目视确认暗色主题一致、无错位截断。

### 8.21 凭证获取教学视频与系统默认浏览器外链（api/misc.py，v1.59.0 新增）

「凭证获取说明」对话框顶部新增教学视频区：百度 / 夸克显示 Cookie 教程（`ss513353063`），迅雷显示 Authorization 教程（`ep3499038`）；完整 URL 放在只读输入框里并带一键复制按钮。界面内所有外链统一改走本地后端调用系统默认浏览器，解决内置 Chrome 应用窗口里 `target="_blank"` 无法保证用正规浏览器打开的问题。

#### 8.21.1 `POST /api/app/open-external` — 用系统默认浏览器打开白名单外链

请求体：`{"key": "cookie_tutorial"}`。响应：

```json
{ "ok": true, "url": "https://www.bilibili.com/cheese/play/ss513353063", "key": "cookie_tutorial" }
```

- 后端用 `webbrowser.open(url, new=2, autoraise=True)`（Windows 下走 ShellExecute），失败时回退 `os.startfile(url)`；**不接受任意 URL**，只查服务端白名单 `EXTERNAL_LINKS`；
- 合法 key：`cookie_tutorial` / `authorization_tutorial` / `baidu_web` / `quark_web` / `xunlei_web` / `official_site` / `magpie_source` / `manual_download`；
- 未知 key 返回 `400` + `{"detail":{"code":"INVALID_LINK",...}}`；带 `Origin` 头且来源不是本机（`127.0.0.1` / `localhost` / `[::1]`）返回 `403` + `{"code":"BAD_ORIGIN",...}`，防止外部站点把本地接口当任意 URL 启动器；
- 前端 `openExternalLink(key, fallbackUrl)`：后端返回 `ok` 即结束；后端不可用或异常时退回 `window.open(fallbackUrl, '_blank', 'noopener,noreferrer')`，保证不因接口故障断链。

#### 8.21.2 验证

- `py_compile`（misc）+ `node --check`（app.js）通过；
- 8766 真实 HTTP 冒烟：非法 key → 400、外部 Origin → 403、本机 key → 200 且返回正确 URL；
- CDP 真浏览器验证：百度 / 夸克帮助框显示 Cookie 教程 URL、迅雷显示 Authorization 教程 URL，输入框只读、复制按钮存在、链接文案为「用默认浏览器观看」，三个网盘标题正确，控制台异常 0，截图目视确认教学区置顶醒目、无截断。
