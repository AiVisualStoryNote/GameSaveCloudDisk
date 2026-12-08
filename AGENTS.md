# AGENTS.md — 工程协作规范（Agent 必读）

> **本文件是 Agent 的行为规范。每次执行任务前、每次提交代码前，Agent 都必须先读取并遵循本文件。**

## 1. 工程速览

- **项目**：游戏存档云备份管理器（GameSaveCloudDisk）——把本地游戏存档备份到百度/夸克网盘
- **技术栈**：Python 3.13 便携版（`python/`）+ FastAPI + Uvicorn（127.0.0.1:8765）；前端 Vue 3 + Element Plus（vendored，运行时模板编译）
- **启动**：双击工程根目录 `一键启动.bat`（启动服务并自动打开浏览器）
- **后端入口**：`passion/app/main.py`；API 路由在 `passion/app/api/`；核心逻辑在 `passion/app/core/`
- **前端**：`passion/web/`（index.html 模板 + app.js + style.css），静态资源已加 no-cache 与版本参数

## 2. 用户数据隔离（红线，必须遵守）

- `save_proj/` 是**唯一用户数据根目录**（项目记录、registry.json、Cookie 密文/密钥/日志 `save_proj/data/`、Cookie 备份 `save_proj/Cookie备份/`）
- `save_proj/` 与 `python/`（便携运行时）已被 `.gitignore` 忽略，**任何情况下不得提交、不得改动其忽略规则来"恢复跟踪"**
- 调试脚本、临时文件放系统 TEMP，不进工程根目录
- `help/` 目录（捐赠二维码等展示资源）与 `.versions/` 目录**应提交**

## 3. 版本管理规则（每次更新必须执行）

- 版本目录：`.versions/`（本地隐藏属性，但**必须提交进 Git**）
- **每完成一轮功能/修复，必须新建版本文件**：`.versions/<版本号>.json`，文件名与版本号完全一致
- JSON 字段：`version / date / title / summary / changes[]（type: feature|fix|refactor|docs|chore + desc）/ files[]（本次变更文件清单）`
- 版本号递增：**跟功能挂钩**——小修复/样式微调 +0.0.1（如 1.1.3→1.1.4）；新功能 +0.1.0；大改版 +1.0.0
- **纯文档/协议类改动不升版本号**（LICENSE、README、AGENTS 规则、docs/ 说明等，与程序功能无关的一切文档改动）：不新建 `.versions/` 文件、不改程序版本号、**不打包 ZIP、不发布 Release**，只需以 `docs` 类型 commit 并 push 推送到 GitHub 即可，流程到此结束
- 首页顶部与左栏底部自动显示 `.versions/` 中最新版本号（后端 `GET /api/version`）
- **README 版本同步（必做）**：每次新建 `.versions/<版本号>.json` 更新版本时，必须同步更新根目录 [README.md](../README.md) **顶部显眼位置**的版本号（徽章 + "当前版本"行及发布日期）——README 面向远程仓库展示，版本号必须与 `.versions/` 最新记录一致；遗漏同步视为提交不合格

## 4. Commit 规范（Conventional Commits，每次提交必须遵循）

格式：`<type>(<scope>): <中文主题>`，主题 ≤50 字，不加句号。

| type | 含义 | 示例 |
|------|------|------|
| feat | 新功能 | `feat(backup): 一致性时间戳校验` |
| fix | 缺陷修复 | `fix(web): 修复面板消失的运行时编译问题` |
| refactor | 重构（不改行为） | `refactor(core): 抽取资源管理器公共逻辑` |
| docs | 仅文档 | `docs: 新增 AGENTS.md 工程协作与提交规范` |
| chore | 构建/工具/杂项 | `chore: 用户数据统一收纳至 save_proj` |
| style | 仅样式/格式 | `style(web): 捐赠对话框暖色主题` |
| perf | 性能优化 | `perf(engine): 文件清单并行扫描` |
| test | 测试 | `test: 调度间隔解析用例` |
| revert | 回滚 | `revert: 回滚 xxx` |

- scope 可选，常用：`api` / `core` / `web` / `docs` / `version`
- 多内容提交用 body 列要点（每行一个 `- ` 条目），版本发布提交在 body 注明版本号并指向 `.versions/` 记录
- **提交前流程**：① 读本文件；② `git status` 确认不含用户数据；③ `node --check passion/web/app.js`（若改了前端）；④ 服务健康检查通过后才提交
- 一次提交聚焦一个主题；版本文件随对应功能一起提交
- **单远程（强制）**：仅 `origin` = GitHub 一个远程；每次提交后执行 `git push origin main`。**Gitee 远程已被移除并永久弃用**：禁止新增 `gitee` 远程、禁止向其推送任何分支 / tag / Release

## 5. 验证要求（提交前必须完成）

- 后端改动：重启服务 + 对应接口实测（urllib 冒烟）
- 前端改动：`node --check` + 浏览器实测（元素渲染、交互流程、控制台无错误）
- 数据迁移类改动：验证旧数据兼容（如 Cookie 解密、registry 收编）
- 交付时向用户说明：改了什么、为什么、验证结果、遗留项

## 6. 其他约定

- 用户沟通语言：中文
- 后端注释、文档、commit message 均用中文
- 前端全局函数必须挂 `app.config.globalProperties`（运行时模板编译限制）
- Pydantic 模型新增字段必须显式声明（未声明字段被静默丢弃）
- PowerShell 5 下 JSON 反斜杠转义需谨慎，验证以原始 JSON 片段为准

## 7. 远程仓库与 Release 发布（仅 GitHub）

- **唯一远程**：`origin` → `https://github.com/AiVisualStoryNote/GameSaveCloudDisk.git`
- **Gitee 已移除**：本地 `gitee` 远程已删除，不再向 Gitee 推送分支、tag 或 Release；文档、脚本、对话中一律不再提双仓库同步
- 普通提交：`git push origin main`
- 版本发布：tag 名统一为 `v<版本号>`，`git push origin v<版本号>`
- **打包双包（v1.50.0 起）**：`pack_release.py` 一次产出 `GameSaveCloudDisk_v<版本>.zip`（工具包，排除 `plugins/`，约 70–90 MiB）与 `GameSaveCloudDisk_Plugins_v<版本>.zip`（插件包，仅 `plugins/`，约 400 MiB），两包版本号必须严格一致
- Release 资产：**只上传工具包**（`release_publish.py --split 0`，不再分卷）；插件包**绝不**上传 GitHub，由发布者放到百度 / 夸克官方分享目录，用户通过界面「插件安装」转存安装
- 自动更新客户端同时兼容「单个完整 ZIP」与「`.zip.NNN` 分卷」两种资产形态（分卷能力保留，包体再次变大时可回退 `--split 95`）
- 发布后核对：`origin/main` 最新提交、tag 指向、Release 资产名与大小、SHA256SUMS 一致；`out_exe/` 内只有本次两个包与 `pack_report.txt`
