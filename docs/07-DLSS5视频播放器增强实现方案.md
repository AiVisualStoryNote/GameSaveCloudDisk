# GameSaveCloudDisk DLSS 5 视频播放增强 — 实现方案书（v4）

> **文档性质**：需求结论 + 逆向调研 + 技术方案 + 落地实现说明（重构版，替代 v3）。
> **适用版本**：v1.45.0（2026-12-08）及后续兼容版本
> **日期**：2026-12-08
> **一句话结论**：**彻底放弃浏览器内注入与 WebGL/WebGPU 着色器**，改为 Magpie 式 Windows 层窗口滤镜——独立 helper 进程用 **WGC 捕获播放器窗口 → D3D11 多 pass GPU 滤镜 → 置顶透明叠加窗口输出**，全程**不注入不修改目标进程**；控制面板保持悬浮/拖拽/关闭/滚动/5 层叠层的交互形态不变，字段按滤镜能力重建；同时集成 **Chrome for Testing** 作为内置独立应用窗口（`--app=`），启动即自动拉起，不依赖用户自带浏览器。

---

## 目录

- [0. 需求变更结论（v3 → v4）](#0-需求变更结论v3--v4)
- [1. 逆向调研：Magpie / DLSSNR / Universal NR 到底怎么做的](#1-逆向调研magpie--dlssnr--universal-nr-到底怎么做的)
- [2. 为什么浏览器内实现注定做不好](#2-为什么浏览器内实现注定做不好)
- [3. 总体架构](#3-总体架构)
- [4. 窗口捕获（Windows Graphics Capture）](#4-窗口捕获windows-graphics-capture)
- [5. GPU 滤镜管线（D3D11 多 pass）](#5-gpu-滤镜管线d3d11-多-pass)
- [6. 叠加输出与悬浮面板可点性](#6-叠加输出与悬浮面板可点性)
- [7. 控制面板布局与字段对照](#7-控制面板布局与字段对照)
- [8. 内置 Chromium 应用窗口](#8-内置-chromium-应用窗口)
- [9. 构建、部署、诊断](#9-构建部署诊断)
- [10. 验证记录](#10-验证记录)
- [11. 后续演进：NGX 真神经通路](#11-后续演进ngx-真神经通路)
- [12. 变更文件清单](#12-变更文件清单)

---

## 0. 需求变更结论（v3 → v4）

### 0.1 变更动因（用户实测结论）

v1.44.0 交付的浏览器内方案经用户实测后**被明确否决**，原话：

> 「在浏览器里面我们现在实现的 DLSS 5 这个效果很不好，并不是我们想要的这个效果……你只是把它的就好像只是把里面的图像的颜色什么的去加强了而已，并没有真正的把里面的人物之类的去做到 DLSS 5 的真正的加成的效果。而且现在经常都是 WebGPU 兼容模式，其他的那种都用不了，所以这种方式我们就不要了。」

这不是参数调优能解决的问题，而是**技术路径的先天上限**（见第 2 章）。因此 v1.45.0 做的是**路径级重构**，不是修补。

### 0.2 逐条决策表

| # | 需求点 | v3 方案 | **v4 决策** | 原因 |
|---|--------|---------|-------------|------|
| 1 | DLSS5 生效位置 | 浏览器页面内 WebGL2/WebGPU 着色器二次采样 `<video>` | **Windows 层窗口滤镜**，对播放器窗口整幅画面生效 | 浏览器拿不到引擎 MV/深度，只能做锐化+调色，视觉上就是"加强对比度" |
| 2 | 实现方式 | 页面注入（JS + 着色器） | **独立 helper 进程 + WGC 捕获 + D3D11 + 置顶叠加**，零注入 | 与 Magpie / Universal NR 同构，可复用社区成熟经验 |
| 3 | 效果上限 | WebGPU 兼容模式 / 经常降级不可用 | 与后端解耦，**只要 D3D11 能跑就有画面**；RTX 50 系全支持 | 去掉 WebGPU 依赖，消除"兼容模式"分支 |
| 4 | 「打开 UI 播放器」 | WebView2 原生播放器 + 全量 UI 复刻 | **功能整体删除**（代码 + 界面 + 路由 + SDK） | 滤镜本来就是 Windows 层直对画面，再做一个壳没有意义，且维护成本极高 |
| 5 | 控制面板 | 悬浮/拖拽/关闭/最大高度/垂直滚动/5 层叠层 | **形态完全不变** | 用户明确要求「控制面板实现方式不要去改变」 |
| 6 | 面板字段 | NGX/FSR/XeSS/WebGPU 后端矩阵等 | **按滤镜能力重建为 20 项**（详见第 7 章） | 后端矩阵已无意义；改为「画质/结构/时域/蒙版/性能」维度 |
| 7 | 叠层 | 最多 5 层 | **最多 5 层，ping-pong 逐层累积** | 用户要求「尽可能做到最多叠 5 层」 |
| 8 | 全屏 | 未处理 | **切换全屏必须重启滤镜**（自动 + 手动双通道） | 用户明确要求「切换成全屏，滤镜效果也要重启」 |
| 9 | 页面打开方式 | `webbrowser.open` 走系统默认浏览器（页签） | **内置 Chrome for Testing，`--app=` 独立应用窗口** | 用户明确要求「集成 Chrome 无头浏览器，每次启动自动调用」 |
| 10 | 参数与进度共享 | UI↔原生消息协议 | 仅保留播放进度写入（`app.js` → 后端），消息族删除 | 原生播放器不存在了 |

### 0.3 保留 / 删除 清单

**保留（不动）**

- 面板悬浮、拖拽、关闭按钮、最大高度 62vh、内部垂直滚动
- 面板与「隐藏属性面板」彻底解耦（`HIDE_PROPS` 不影响 DLSS5 面板）
- 叠层选择 1–5
- F6 快捷开关
- 播放器宽高比/黑边自适应（`object-fit: contain` 的几何上报）
- 插件化工程结构 `plugins/dlss5/`
- 播放进度写回主程序

**删除（彻底移除）**

- `plugins/dlss5/bridge/` 整个目录：`gscd_player.cpp`、`build.bat`、`sdk/`（WebView2 SDK）、`WebView2Loader.dll`、`gscd_player.exe`
- `app.js`：`nativeMode` / `nativeBootstrap()` / `nativeSaveProgress()` / `chrome.webview.postMessage` 全部分支
- `plugin.json`：`open_ui_player`、`backend`、`multi_pass`、`preset` 字段
- `plugin.py`：`player_launch()` 钩子与 NGX 后端矩阵探测（`ngx_official` / `ngx_community` / `fsr` / `xess` / `webgpu`）
- `style.css`：`.dlss5-canvas`、`html.native-player`
- 路由：`POST /api/plugins/{pid}/player-launch`

---

## 1. 逆向调研：Magpie / DLSSNR / Universal NR 到底怎么做的

调研材料：本机 Magpie DLSSNR 发行包（`DLSSNR-MULTIPASS.md`、`RELEASE-NOTES.md`、`PARAMETER-INPUT.md`）、`UniversalNR.log`、`capture-*.log`、`profiles/chrome.exe-*.json`，以及 Magpie 开源仓库与 Windows 捕获文档。

### 1.1 核心结论：**不注入**

这是整套方案最关键的认知。Universal NR 运行日志中明确出现：

```
Capture output excluded from recursive capture
no injection
```

即：**它从不往目标进程里塞 DLL、不做 API Hook、不修改目标进程内存**。它是"站在窗外看"——用系统公开的捕获 API 把窗口画面取出来，自己在另一个进程里处理完，再用一个置顶窗口盖回去。

这带来三个决定性优势：

1. **零兼容性风险**：目标进程完全不知道自己被"加滤镜"，不会触发反作弊、不会因为注入失败而崩溃。
2. **对浏览器 / Electron / 游戏 / 任意 Win32 窗口一视同仁**，不需要为每个宿主做适配。
3. **崩溃隔离**：滤镜进程挂了，播放器照常播，只是画面回到原样。

### 1.2 三条链路

```
① 捕获   目标窗口 HWND ──► Windows.Graphics.Capture（WGC）
                          └► IDirect3D11CaptureFramePool（免 DispatcherQueue）
                          └► IDirect3D11CaptureFrame → ID3D11Texture2D（GPU 纹理，零拷贝）

② 滤镜   纹理 ──► D3D11 Pixel Shader 多 pass（ping-pong 两张 RT）
                 └► 常量缓冲（参数）/ 上一帧纹理（时域累积）

③ 输出   滤镜结果 ──► 置顶 layered 窗口（WS_EX_TOPMOST | TRANSPARENT | NOACTIVATE | TOOLWINDOW）
                    └► SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)  ← 防自己捕获自己（无限递归）
```

### 1.3 WGC 关键接口与 IID（手工声明，不依赖 C++/WinRT 头）

MSVC 环境下若不用 C++/WinRT 生成器，可用 `MIDL_INTERFACE` 直接声明这些互操作接口。**IID 一个都不能写错**，写错就是 `E_NOINTERFACE`。

| 接口 | IID / 说明 |
|------|-----------|
| `IGraphicsCaptureItemInterop` | `3628E81B-3CAC-4C60-B7F4-23CE0E0C3356`，提供 `CreateForWindow(hwnd, iid, void**)` |
| `IDirect3D11CaptureFramePoolStatics2` | 提供 `CreateFreeThreaded(...)`，**不需要 DispatcherQueue**，可在任意线程等帧 |
| `IGraphicsCaptureSession` | `StartCapture()` / `Close()` |
| `IGraphicsCaptureSession2` | `put_IsCursorCaptureEnabled(BOOL)` — 排除鼠标指针 |
| `IGraphicsCaptureSession3` | `put_IsBorderRequired(BOOL)` — 排除黄色捕获边框（Win11 22H2+） |
| `IDirect3DDxgiInterfaceAccess` | `A9B3D012-3DF2-4EE3-B8D1-8695F457D3C1`，`GetInterface(IID_ID3D11Texture2D, ...)` 把 WinRT 表面转成原生 D3D11 纹理 |
| `CreateDirect3D11DeviceFromDXGIDevice` | 从 `IDXGIDevice` 造 `IInspectable*`，供 FramePool 使用 |

要点：

- `CreateFreeThreaded` 是**不使用 DispatcherQueue 的唯一途径**。用带 DispatcherQueue 的重载就必须有消息泵，helper 进程是纯 D3D 循环，没有 UI 线程，因此必须走 free-threaded。
- `put_IsBorderRequired` 在 `IGraphicsCaptureSession3`，`put_IsCursorCaptureEnabled` 在 `IGraphicsCaptureSession2`——**这两个方法容易搞反**（本项目踩过），拿 Session2 调 border 会返回 `E_NOINTERFACE`。
- WinRT 类名字符串必须用 `wcslen()` 动态算长度，**不能硬编码**（本项目曾硬编码 45/56 导致 `RoGetActivationFactory` 失败）。

### 1.4 防递归 / 防遮挡 / 防抢焦点

| 问题 | 手段 |
|------|------|
| 叠加窗口被自己捕获 → 无限递归 | `SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)`，系统层面把该窗口从所有捕获源排除 |
| 叠加窗口盖住播放器导致点击失效 | `WS_EX_TRANSPARENT`（鼠标穿透）+ `WS_EX_NOACTIVATE`（不抢焦点） |
| 叠加窗口出现在 Alt+Tab / 任务栏 | `WS_EX_TOOLWINDOW` |
| 被其他窗口压住 | `WS_EX_TOPMOST` + 周期性 `SetWindowPos(HWND_TOPMOST)` |
| 叠加窗口自身不透明导致全黑 | 用分层窗口 / DComp，Universal NR 采用 `alpha 254/255`（**不是 255**，留 1/255 让 DWM 走混合路径，避免独占遮挡） |

### 1.5 Magpie DLSSNR 的多 pass 与参数语义

从 `DLSSNR-MULTIPASS.md` + `PARAMETER-INPUT.md` 提炼：

- **每层独立**：一层的 NGX feature 实例、参数集、时序历史（`prev` 纹理）都是独立的，层与层之间**直接传 D3D12 纹理**，不落 CPU。
- **`multiPass` 取值 1–3**：Magpie 官方上限 3。本项目按用户要求扩到 **5**（D3D11 纹理 ping-pong，显存占用线性增长，1080p 下 5 层约 +40 MB，可接受）。
- **`antiFlicker` 取值 0–4**：0 关闭，1–3 逐级加强时域累积（越大越稳但越容易拖影），4 是"低频时域重建"（只对低频分量做累积，保留高频细节）。
- **出口残差还原（关键技巧）**：最终输出不是直接把最后一层的画面盖上去，而是
  `residual = finalOutput - originalInput`，再把 `residual` 叠回 `originalInput`。这样能保证**未被滤镜意图修改的区域（字幕、UI、纯色背景）逐像素保持原样**，只有真正被增强的细节被加强。本项目在最后一 pass 实现了等效逻辑（`mix(c, res, layerGain)` + UI 保护掩版权重）。

---

## 2. 为什么浏览器内实现注定做不好

用户反馈"只是把颜色加强了"，这不是调参问题，是**信息不足**问题。

| 维度 | 浏览器内（v1.44） | Windows 滤镜（v1.45） |
|------|------------------|----------------------|
| 输入信号 | 只有 `texImage2D(video)` 拿到的 RGB 帧 | 同左（RGB 帧），但可拿到**完整的窗口合成结果**，含所有后处理 |
| 运动矢量 MV | ❌ 拿不到（引擎内部数据） | ⚠️ 仍拿不到（需 NGX + 引擎配合，见第 11 章） |
| 深度 / 法线 | ❌ 拿不到 | ⚠️ 同上 |
| 时序历史 | 只能自己存上一帧，且页面切后台就断 | 独立进程稳定持有，不受页面可见性影响 |
| 后端稳定性 | WebGPU 常退回兼容模式，着色器编译失败即失效 | D3D11 是 Windows 保底能力，**只要机器能显示就能跑** |
| 性能开销 | 与页面共享 GPU 时间片，掉帧影响解码 | 独立进程，独立队列，可与解码并行 |
| 对全屏的支持 | 全屏后 canvas 几何错位、需重建上下文 | `fullscreenchange` 触发重挂，或运行时 `ResizeBuffers` |
| 上限 | **空间域锐化 + 调色**（信息论上不可能凭空造细节） | 同样受限于无 MV/深度，但可用**更大感受野 + 时域累积 + 结构感知**，视觉提升明显高于浏览器 |

**诚实的技术判断**：在没有引擎 MV/深度的前提下，"真 DLSS" 在物理上不可达。v1.45 的目标是把**无 MV 条件下能做到的最好效果**做出来（coring 降噪 + 细节重建 + 宽核局部对比 + 时域累积 + 肤色/UI 保护），并且做到**每一帧都真的有变化、可感知、可调**。真正的 NGX 通路见第 11 章。

---

## 3. 总体架构

```
┌──────────────────────────── 主程序（FastAPI 8765） ────────────────────────────┐
│                                                                               │
│  ┌──────────────┐   ① 几何/参数上报(HTTP)   ┌──────────────────────────────┐  │
│  │ 前端页面      │ ───────────────────────► │ /api/plugins/dlss5/filter/*  │  │
│  │ (Chrome app) │                          │  start|stop|update|remount   │  │
│  │  app.js      │ ◄─── ② 状态轮询 ──────── │  status                      │  │
│  │  ui.js       │                          └──────────────┬───────────────┘  │
│  └──────┬───────┘                                         │ ③ 写共享内存     │
│         │ 播放器窗口 HWND（由后端按 pid+标题定位）           │ struct 252B      │
│         │                                                 ▼                  │
│  ┌──────┴─────────────────────────────────────────────────────────────┐      │
│  │  embedded_browser.py：Chrome for Testing --app= 独立应用窗口         │      │
│  └────────────────────────────────────────────────────────────────────┘      │
│                                                                               │
│  ④ 拉起进程  plugins/dlss5/filter/gscd_filter.exe                             │
└───────────────────────────────┬───────────────────────────────────────────────┘
                                │
        ┌───────────────────────▼──────────────────────────────────┐
        │            gscd_filter.exe（独立 helper 进程）             │
        │                                                          │
        │  共享内存 Local\GSCD_DLSS5_FILTER_STATE（读参数/读退出）     │
        │        │                                                 │
        │        ▼                                                 │
        │  ┌─────────────┐  ┌──────────────┐  ┌────────────────┐   │
        │  │ 窗口定位     │→ │ WGC 捕获      │→ │ D3D11 多 pass  │   │
        │  │ pid+标题     │  │ FramePool    │  │ ping-pong ×5   │   │
        │  └─────────────┘  └──────────────┘  └────────┬───────┘   │
        │                                              │           │
        │                    ┌─────────────────────────▼────────┐  │
        │                    │ 置顶叠加窗口（WDA_EXCLUDEFROMCAPTURE）│  │
        │                    │ Region = 全窗口 − 面板矩形（可点）    │  │
        │                    └──────────────────────────────────┘  │
        └──────────────────────────────────────────────────────────┘
```

### 3.1 进程与数据流

1. 前端悬浮面板开关打开 → `ui.js` 的 `sync()` 判定 `want=true && !filterOn` → `POST filter/start`，body 携带 `{dpr, rect, panel, title, fields}`。
2. 后端 `_FilterBridge.start()`：定位目标窗口 pid（前端上报的 title 作为标记）→ 拉起 `gscd_filter.exe` → 把参数写进共享内存。
3. 300ms 轮询 → 参数/矩形变化 → `POST filter/update`（**签名比对，无变化不请求**）。
4. `fullscreenchange` / `.is-cinema` / dpr 变化 → `POST filter/remount`（滤镜进程收到后重建 FramePool + ResizeBuffers）。
5. 面板关闭或总开关关 → `POST filter/stop` → 共享内存 `active=0` → 滤镜进程淡出并退出。

### 3.2 与主程序的边界

- 滤镜进程**只依赖系统 API**（d3d11/dxgi/d3dcompiler/user32/dwmapi），不依赖主程序任何模块，可单独运行、单独调试。
- 主程序通过**命名共享内存**（`Local\` 前缀，同会话内可见）单向下发参数，通过**退出标志**单向停机；滤镜进程不回写任何数据（只写自己目录下的 `filter.log`）。
- 滤镜进程崩溃不会影响主程序；主程序下次 `update` 时若发现进程不在了会自动重启一次（`_FilterBridge.ensure_alive()`）。

---

## 4. 窗口捕获（Windows Graphics Capture）

### 4.1 目标窗口定位

前端不知道 HWND，只上报 `document.title`。后端把 pid 传给滤镜进程，滤镜进程用「pid 优先 + 标题标记 + 类名 + 面积最大」四重条件定位：

```cpp
static HWND FindTargetWindow(DWORD pid, const wchar_t* titleMarker)
{
    struct Ctx { DWORD pid; const wchar_t* marker; HWND best; LONG bestArea; } ctx{ pid, titleMarker, nullptr, 0 };

    EnumWindows([](HWND h, LPARAM lp) -> BOOL {
        Ctx* c = (Ctx*)lp;
        if (!IsWindowVisible(h)) return TRUE;

        DWORD wpid = 0;
        GetWindowThreadProcessId(h, &wpid);
        if (c->pid && wpid != c->pid) return TRUE;

        wchar_t cls[256] = {};
        GetClassNameW(h, cls, 256);
        bool isChrome = wcsstr(cls, L"Chrome_WidgetWin") != nullptr;

        wchar_t title[256] = {};
        GetWindowTextW(h, title, 256);
        bool titleOk = (!c->marker || !*c->marker) || (wcsstr(title, c->marker) != nullptr);

        if (!isChrome || !titleOk) return TRUE;

        RECT rc; GetWindowRect(h, &rc);
        LONG area = (rc.right - rc.left) * (rc.bottom - rc.top);
        if (area > c->bestArea) { c->bestArea = area; c->best = h; }
        return TRUE;
    }, (LPARAM)&ctx);

    return ctx.best;
}
```

- **标题标记优先**：Chrome `--app=` 模式下，窗口标题就是页面 `<title>`，前端把 `document.title` 报上来即可精确命中。
- **面积最大兜底**：Chrome 会为 `--app=` 建几个隐藏的辅助窗口（同 pid 同类名），取面积最大者即主窗口。
- 定位失败时每 500ms 重试一次，最多 40 次（20 秒），超时写日志 `[WARN] 定位目标窗口超时` 并退出。

### 4.2 捕获初始化顺序（严格）

1. `D3D11CreateDevice`（`D3D_DRIVER_TYPE_HARDWARE`，`D3D11_CREATE_DEVICE_BGRA_SUPPORT`；`_DEBUG` 下加 `DEBUG` 层）。
2. 从 `ID3D11Device` 取 `IDXGIDevice` → `CreateDirect3D11DeviceFromDXGIDevice` 得 `IInspectable*`（WinRT 设备）。
3. `RoGetActivationFactory(RuntimeClass_Windows_Graphics_Capture_GraphicsCaptureItem)` → QI `IGraphicsCaptureItemInterop` → `CreateForWindow(hwnd, IID_IGraphicsCaptureItem)`。
4. `RoGetActivationFactory(RuntimeClass_Windows_Graphics_Capture_Direct3D11CaptureFramePool)` → QI `IDirect3D11CaptureFramePoolStatics2` → `CreateFreeThreaded(winrtDevice, B8G8R8A8UIntNormalized, 2, SizeInt32{w,h})`。
5. `framePool->CreateCaptureSession(item, &session)`。
6. QI `IGraphicsCaptureSession2` → `put_IsCursorCaptureEnabled(FALSE)`；QI `IGraphicsCaptureSession3`（可能失败，Win10 无此接口）→ `put_IsBorderRequired(FALSE)`。
7. `session->StartCapture()`。
8. 创建叠加窗口（尺寸 = 捕获尺寸，位置 = 窗口客户区屏幕坐标）。
9. 创建 ping-pong 纹理（`texA` / `texB`，`texPrev`，格式 `B8G8R8A8_UNORM`，`BIND_SHADER_RESOURCE | BIND_RENDER_TARGET`）与 5 个层间中间纹理。

### 4.3 全屏切换的处理（三层保障）

| 层级 | 触发 | 行为 |
|------|------|------|
| 自动 | 前端 `fullscreenchange` / `.is-cinema` 类变化 / dpr 变化 | `POST filter/remount` → 共享内存 `remount_seq++` → 滤镜进程检测到 → `Close` 旧 session → 重新定位 HWND → 新建 FramePool（新尺寸）→ `ResizeBuffers` 全部 RT |
| 手动 | 面板顶部「重启滤镜」按钮 | 同 `remount`（用户可随时自救） |
| 运行时 | 捕获帧尺寸与 RT 尺寸不一致 | 主循环内检测 `frame->ContentSize()` 变化 → `pool->Recreate(device, fmt, 2, newSize)` + `ResizeBuffers`，不重启进程 |

用户明确要求"切换成全屏滤镜效果也要重启"，因此**自动通道是必须路径，不是兜底**；手动按钮用于极端情况（某些显卡驱动在独占全屏下 WGC 会短暂黑帧）。

---

## 5. GPU 滤镜管线（D3D11 多 pass）

### 5.1 Pass 组成

单层滤镜内部按顺序跑 2 个 pass；多层时**层与层之间 ping-pong**：

| Pass | 输入 | 作用 | 关键参数 |
|------|------|------|---------|
| P0 分析 | 当前帧 | 3×3 模糊得 `b3`，`detail = c - b3`；计算亮度梯度得边缘掩版 | `texel`、`denoise` |
| P1 合成 | 当前帧 + `b3` + 边缘掩版 + `texPrev`（仅首层） | coring → 细节重建 → 5×5 宽核局部对比 → 色调 → 肤色保护 → UI 保护 → 时域累积 → 层增益混合 | `intensity` / `structure` / `tone` / `skin` / `temporal` / `mask` / `uiCorrect` / `layerGain` |

多层执行：

```
src = captured
for layer in 0..layers-1:
     src = FilterPass(src, texPrev=layer0? prev: null, layerGain = layer_val[layer])
最终 out = compare ? mix(captured, src, 0.5) 左右分屏 : src
```

### 5.2 coring 降噪（核心，决定成败）

朴素锐化（`c + (c-b3)*k`）会把噪点、压缩块、蚊式噪声一起放大，观感就是"脏"。coring 的思路是：**只放大幅度超过阈值的差分**，小幅度差分（=噪声）直接归零。

```hlsl
float3 b3 = Blur3(suv);              // 3x3 高斯近似
float3 d  = c - b3;                  // 高频分量
float  mag = length(d);
float  t0 = 0.004 + saturate(denoise) * 0.045;          // denoise 越大 → 阈值越高
float  coring = smoothstep(t0, t0 + 0.035, mag);          // 软阈值，避免硬切产生阶梯
float3 detail = d * coring;

// 亮度主导重建：视频多为 4:2:0，色度分辨率只有一半，RGB 差分整体加回会放大压缩色噪
float3 lw = float3(0.299, 0.587, 0.114);
float  dl = dot(detail, lw);
detail = lw * dl + (detail - lw * dl) * 0.35;            // 亮度吃满，色度只留 35%
```

- `denoise` 越大 → `t0` 越大 → 低于阈值的细碎差分（噪点、压缩块、蚊式噪声）被归零得越多，只留强边缘。低码率网盘资源建议 `0.5–0.7`，高质量片源建议 `0.2–0.35`。
- 视频源干净、想多保留纹理 → `denoise` 调小 → `t0` 变小 → 更多差分通过。
- **语义修正**：初版写成 `(1 - denoise)`，滑杆往右拉反而更吵，与面板「降噪」文案完全相反。修正语义后把默认值从 `0.65` 迁到 `0.35`，保证用户感知到的实际强度不变（两者 `t0` 都约 0.0198）。

### 5.2.1 双重衰减修复（v1.45 画质关键）

初版着色器里存在一处致命逻辑错误：`detail` 增益已经乘过一次 `amt`，最后 `res = lerp(c, toned, amt)` 又乘一次，等效于 **`amt²`**。结果是高频细节被吃掉大半，画面上剩下的主要是 `StyleCurve` / 局部色调曲线 —— 观感就变成「只是把颜色加强了」，而且叠层时每层再衰减一次，**层数越多越接近原图**。

修正后职责分明：

```hlsl
float amt      = saturate(intensity);                 // 总强度，只在最终 lerp 用一次
float layerAtt = layerGain * guard * (1.0 - sk*0.7); // 层相关衰减，不含 intensity
float3 sharp   = c + detail * (0.70 + structure*1.70) * layerAtt;
...
float3 res     = lerp(c, toned, amt);
```

用 4K 实拍照片做 1 层 / 5 层 A/B，实测输出像素有明确差异（10293/15904 采样点差异 > 2，最大差 85），叠层现在真的在累积。

### 5.2.2 过冲抑制（anti-ringing）与方向自适应

朴素锐化在花瓣、发丝、字幕描边这类强边缘会产生白边/黑边光晕和阶梯锯齿，是「数字锐化味」的主要来源。`Blur3` 复用同一次 9 点采样，额外输出邻域 `min/max` 与 x/y 梯度，零额外纹理读取：

```hlsl
float3 lo, hi; float gx, gy;
float3 b3 = Blur3(suv, lo, hi, gx, gy);

float aniso = abs(gx - gy) / max(gx + gy, 1e-4);
layerAtt *= lerp(1.0, 0.78, aniso);        // 强方向边缘少加锐化，抑制锯齿

float slack = 0.006 + amt * 0.018;
sharp = clamp(sharp, lo - slack, hi + slack);  // 不得超出邻域动态范围
```

这是 AMD CAS/RCAS 同类做法。实测 4K 照片左右分屏：右半仍更锐利、层次更清楚，但边缘毛刺与白边明显收敛；应用界面截图上文字保持清晰、无描边光晕。

### 5.2.3 默认参数收敛

面板四个滑杆原本 `max=2`，而着色器用 `saturate()`，**1–2 区间完全无效**；默认值又全是 `1.0`（等于拉满）且肤色保护为 `0`。已统一改为 `0–1`，并与后端 `_default_filter_state()`、离线模式默认值三者严格一致：

| 字段 | 旧默认 | **新默认** |
|------|--------|-----------|
| `intensity` | 1.0 | **0.72** |
| `local_structure` | 1.0 | **0.55** |
| `local_tone` | 1.0 | **0.30** |
| `skin_structure` | 0.0 | **0.50** |
| `denoise` | 0.6 | **0.35**（语义修正后，等效旧 0.65） |
| `layers` | 1 | **2** |
| `auto_mask` | false | **true** |
| `low_latency` | true | **false** |

自动蒙版的收敛系数也由 `0.74` 放宽到 `0.90`（旧值会把刚修回来的细节又砍掉四分之一）。用户本地 `config.json` 中 v1.44 的残留配置（含已删除字段且强度拉满）已备份为 `.v144.bak` 并重置；降噪语义修正后又备份为 `.v145-denoise.bak` 并单独迁移 `denoise`。

### 5.2.4 采样坐标系与多层坐标错位（v1.45 影响最大的结构性修复）

这是本轮通过客观度量才暴露出来的两个坐标系错误，都只在「视频区不是整窗口」时生效 —— 而这恰恰是播放器最常见的工作状态（实测日志：捕获 `1346x853`，视频矩形 `900x640`，`cropScale = 0.669`）。

**① 采样步长用错坐标系。** `texel` 曾写成 `1/intW`，但它是「落在源纹理 uv 空间里的步长」。源纹理是整张捕获图 `capW×capH`，一个输出像素在源 uv 中的步长应为 `cropScale / intW`。少了 `cropScale` 使 3×3 核宽被放大 `1/0.669 = 1.49` 倍，实际跨约 4.5 个源像素：细节被平均掉、邻域 `min/max` 范围被放宽（过冲形同虚设），观感就是「只加强了点颜色」。全屏时 `cropScale=1` 症状消失，这也是「全屏好像还行、窗口模式偏软」的原因。

**② 多层叠层反复裁剪。** 第 0 层采样整张捕获图的子矩形；第 1 层起采样的是 `intW×intH` 的**已裁剪中间纹理**。旧代码所有层共用同一组裁剪常量，于是每多一层就把中间纹理的左上 `cropScale` 区域再拉伸一次 —— **每叠一层画面放大 1.49 倍、右下角被切掉**。默认 `layers=2` 时真实视频区就是被放大裁切的，叠到 5 层已经完全不是同一幅画面。

修正方式是按层写常量缓冲：

```cpp
const float cropScaleX = outW / (float)g_capW, cropScaleY = outH / (float)g_capH;
const float cropOfsX   = st.rect_x / (float)g_capW, cropOfsY = st.rect_y / (float)g_capH;
// 第 0 层：源 = 捕获图，需要裁剪
cb.P0 = { cropScaleX/intW, cropScaleY/intH, cropOfsX, cropOfsY };
cb.P1 = { cropScaleX,      cropScaleY,      intensity, structure };
// 第 1 层起：源 = 已裁剪的中间纹理，坐标必须是全幅
cb.P0 = { 1.0f/intW, 1.0f/intH, 0.0f, 0.0f };
cb.P1 = { 1.0f,      1.0f,      intensity, structure };
```

离线模式新增 `--rect=x,y,w,h`，专门用来复现「视频区只是窗口一部分」的裁剪场景（不模拟这一点，所有离线调参都是假数据）。修复前后用同一张 1280×800 图、裁剪 `857×600` 对照：修复前两张输出根本不是同一幅画面（平坦区差 σ=34.8 灰阶、梯度 ×0.47）；修复后 1/2/3/5 层的梯度增益单调为 `×1.12 / ×1.27 / ×1.38 / ×1.60`，叠层才真正是「同一画面的逐级增强」。

### 5.2.5 亮度主导重建与对比度自适应增益

两项针对视频源的画质改进：

```hlsl
// ① 4:2:0 视频色度带宽只有一半，整包 RGB 差分加回会放大压缩色噪、边缘镶彩边
float  dl = dot(detail, lw);
detail = lw * dl + (detail - lw * dl) * 0.35;   // 亮度吃满锐化，色度只留 35%

// ② CAS 同类思路：高对比边缘本身已够锐，继续堆增益只会拉出白边/黑边
float contrast = saturate((gx + gy) * 3.0);
layerAtt *= lerp(1.0, 0.84, contrast);
```

`quality_probe.py` 在裁剪场景、默认参数、`layers=2` 下的 A/B（强边缘梯度越高越锐、过冲占比越低越干净、平坦区 σ 越低越不吵）：

| 指标 | 修复前 | **最终版** |
|------|--------|-----------|
| 强边缘梯度增益 | ×1.29 | **×1.24** |
| 过冲占比 | 3.49% | **2.68%**（−23%） |
| 平坦区 σ | 3.022 | **3.018**（基本不变） |
| 平坦区色度扰动 | 0.057 | **0.056** |

即：光晕明显收敛，锐度只轻微让步，噪点没有增加。5 层时过冲仍会升到约 21%，属于用户主动选择的极端档位，故保留而不强行阉割。

### 5.2.6 客观质量度量工具

`plugins/dlss5/filter/quality_probe.py`（零第三方依赖，纯 Python 读 32bpp BMP）输出 6 个指标：`grad` 全图梯度、`edge` 强边缘梯度、`local` 局部对比、`flat` 平坦区 σ（噪点）、`halo` 过冲占比（阈值 6 灰阶，高于 anti-ringing 允许的最大 slack ≈5）、`color` 平坦区色度扰动。

```bash
python quality_probe.py orig.bmp filtered.bmp --stride 1 --label "默认参数"
```

判据不是「越锐越好」，而是 **`edge` 明显上升 + `flat` 基本不变 + `halo` 极低**。用它可直接批量跑离线 A/B，不再靠肉眼猜参数。

### 5.3 细节重建 + 宽核局部对比 + 色调

```hlsl
float amt      = saturate(intensity);                  // 总强度只在这里用一次
float layerAtt = layerGain * guard * (1.0 - sk * 0.7);
float aniso    = abs(gx - gy) / max(gx + gy, 1e-4);
layerAtt *= lerp(1.0, 0.78, aniso);                    // 方向自适应（5.2.2）
float contrast = saturate((gx + gy) * 3.0);
layerAtt *= lerp(1.0, 0.84, contrast);                 // 对比度自适应（5.2.5）

// ① 细节重建：coring + 亮度主导后的高频按 structure 强度叠回
float3 sharp = c + detail * (0.70 + structure * 1.70) * layerAtt;

// ② 过冲抑制：不得超出 3x3 邻域动态范围（见 5.2.2）
sharp = clamp(sharp, lo - slack, hi + slack);

// ③ 5x5 宽核局部对比，只作用在亮度上，避免色边（感受野更大 → 人物轮廓的体积感）
float3 lw   = float3(0.299, 0.587, 0.114);
float  lb   = dot(Blur5(suv), lw);
float  lc   = dot(sharp, lw);
float  lNew = lc + (lc - lb) * saturate(tone) * 0.30 * layerAtt;
sharp += (lNew - lc);

float3 res = lerp(c, StyleCurve(sharp, style), amt);
```

**注意**：默认 `style = 0` 时 `StyleCurve` 原样返回，刻意**不做**饱和度提升、不做对比度曲线拉伸——那正是用户诟病的"只是把颜色加强了"。所有增益都作用在**高频细节与亮度局部对比**上。

### 5.4 肤色保护（YCbCr 判定）

锐化过度会让皮肤出现塑料感/砂砾感。用 YCbCr 的 Cb/Cr 落在肤色区间即判定为皮肤，对该像素的增益打折：

```hlsl
float3 ycc = mul(float3x3(0.299,0.587,0.114, -0.169,-0.331,0.500, 0.500,-0.419,-0.081), c);
float  isSkin = smoothstep(0.02, 0.06, ycc.y) * smoothstep(0.02, 0.06, ycc.z)
              * (1.0 - smoothstep(0.10, 0.16, abs(ycc.y - ycc.z)));
float  sk = saturate(isSkin) * saturate(skin);
```

`skin=1` 时皮肤区域增益降至 30%（`1 - sk*0.7`），保留纹理但不出砂砾。

### 5.5 UI / 字幕保护

字幕、台标、进度条是"已经是清晰矢量图"的内容，再锐化会出现描边光晕。判定策略：

- 极高频且**空间连续**（同一行连续 8 像素以上都有强梯度）→ 判为文字。
- 亮度接近纯白/纯黑且邻域平坦 → 判为 UI 底板。

```hlsl
float guard = 1.0 - saturate(uiCorrect) * textMask;
float3 res   = lerp(c, sharp, guard);
```

`uiCorrect=1` 时文字区域完全不动；`uiCorrect=0` 时一视同仁。

### 5.6 时域累积

利用上一帧抑制噪点、稳定细节。关键在于**判运动**——静止区域强累积（去噪），运动区域不累积（不拖影）：

```hlsl
if (firstPass > 0.5 && temporal > 0.001) {
    float3 prev = texPrev.Sample(sampL, uv).rgb;
    float  diff = length(res - prev);
    float  motion = smoothstep(0.012, 0.085, diff);      // 运动越大 → motion→1
    res = lerp(res, prev, saturate(temporal) * (1.0 - motion));
}
```

`antiFlicker` 字段映射到 `temporal` 的离散表：`(0.0, 0.28, 0.46, 0.62, 0.78)`。

### 5.7 常量缓冲对齐（本项目踩过的坑）

`ID3D11Buffer` 的常量缓冲**必须是 16 字节整数倍**，否则 `CreateBuffer` 直接返回 `0x80070057 (E_INVALIDARG)`，且错误信息毫无提示。

解决方案：定义 5 个 `float4`（共 80 字节），HLSL 侧也用 `float4 P0..P4` 并用 `#define` 做语义别名——**完全消除编译器自动打包带来的偏移歧义**：

```hlsl
cbuffer CB : register(b0) {
    float4 P0;  // texel.xy, uvOfs.xy
    float4 P1;  // uvScale.xy, intensity, structure
    float4 P2;  // tone, skin, temporal, maskAmt
    float4 P3;  // uiCorrect, style, firstPass, layerGain
    float4 P4;  // denoise, 保留
};
#define texel      P0.xy
#define uvOfs      P0.zw
#define uvScale    P1.xy
#define intensity  P1.z
#define structure  P1.w
#define tone       P2.x
#define skin       P2.y
#define temporal   P2.z
#define maskAmt    P2.w
#define uiCorrect  P3.x
#define styleId    P3.y
#define firstPass  P3.z
#define layerGain  P3.w
#define denoise    P4.x
```

C++ 侧对应：

```cpp
struct CbFilter {
    float texel[2]; float uvOfs[2];
    float uvScale[2]; float intensity; float structure;
    float tone, skin, temporal, maskAmt;
    float uiCorrect, styleId, firstPass, layerGain;
    float denoise, pad[3];
};  // 80 字节
static_assert(sizeof(CbFilter) == 80, "常量缓冲必须 16 字节对齐");
```

另有一个坑：**`line` 是 HLSL 保留字**，用作变量名会报 `error X3000: syntax error: unexpected token 'line'`，改名 `mark`。

### 5.8 左右对比

`compare > 0.5` 时左半输出原图、右半输出滤镜结果，中间洋红色分割线。用于自证"确实有效果"。**左半原图必须用与滤镜相同的裁剪坐标 `suv` 采样整窗口捕获纹理**，否则播放器画面只占窗口一部分时左右会错位（`CbFinal` 因此扩为 2 个 `float4` = 32 字节，同样满足 16 字节对齐）：

```hlsl
float2 suv = uv * uvScale2 + uvOfs2;             // 与滤镜 pass 相同的裁剪坐标
float3 f = texFinal.Sample(sampL, uv).rgb;
if (compare > 0.5) {
    float3 o = texOrig.Sample(sampL, suv).rgb;
    f = (uv.x < 0.5) ? o : f;
    float mark = step(0.4985, uv.x) * step(uv.x, 0.5015);
    f = lerp(f, float3(0.92, 0.55, 0.98), mark * 0.85);   // 洋红分割线
}
```

---

## 6. 叠加输出与悬浮面板可点性

### 6.1 叠加窗口样式

```cpp
g_overlay = CreateWindowExW(
    WS_EX_TOPMOST | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW,
    kOverlayClass, L"GSCD DLSS5 Filter",
    WS_POPUP, sx, sy, w, h,
    nullptr, nullptr, g_hInst, nullptr);

SetWindowDisplayAffinity(g_overlay, WDA_EXCLUDEFROMCAPTURE);   // 防递归，必须
```

| 标志 | 作用 |
|------|------|
| `WS_EX_TOPMOST` | 盖在播放器之上 |
| `WS_EX_TRANSPARENT` | **鼠标穿透**（默认全窗口穿透） |
| `WS_EX_NOACTIVATE` | 点击不抢焦点，不影响播放器快捷键 |
| `WS_EX_TOOLWINDOW` | 不进 Alt+Tab / 任务栏 |
| `WDA_EXCLUDEFROMCAPTURE` | 从所有捕获源排除自身，否则会捕获到自己输出 → 递归 → 卡死 |

### 6.2 让悬浮面板可点（`RGN_DIFF`）

全窗口穿透意味着面板也点不到。解决：从窗口区域里**扣掉面板矩形**，被扣掉的区域不接收点击（穿透给下层 = 页面），其余区域属于窗口但不穿透 —— 等等，方向要反过来。

正确逻辑：窗口区域 = 整个叠加窗口 **减去** 面板矩形，这样叠加窗口只覆盖"画面部分"，面板那块位置**根本不属于叠加窗口**，鼠标自然落到下层页面上的面板（HTML 元素）。这正是我们要的：

```cpp
static void ApplyWindowRegion(HWND hwnd, const RECT& panelRect)
{
    HRGN full = CreateRectRgn(0, 0, W, H);
    HRGN hole = CreateRectRgn(panelRect.left, panelRect.top, panelRect.right, panelRect.bottom);
    CombineRgn(full, full, hole, RGN_DIFF);          // full = full - hole
    SetWindowRgn(hwnd, full, TRUE);                  // 系统接管 full 的所有权
    DeleteObject(hole);
}
```

面板矩形来自共享内存的 `panel_x/y/w/h`（前端上报 `.plugin-enhance-float` 的 `getBoundingClientRect()` 乘以 dpr）。面板拖拽时矩形变化 → `update` → `ApplyWindowRegion` 重新扣洞 → 无缝跟随。

### 6.3 输出合成

每帧：

1. `frame = framePool->TryGetNextFrame()`（无帧则 `Sleep(1)` 继续，**不做忙等**）。
2. `frame->Surface()` → QI `IDirect3DDxgiInterfaceAccess` → `GetInterface(IID_ID3D11Texture2D)`。
3. 跑滤镜管线 → 结果在 `texOut`。
4. `texOut` 拷到 swapchain backbuffer（或 DComp 表面）→ `Present(0, 0)`。
5. `frame->Close()`（**必须**，否则 FramePool 只有 2 个 buffers 会立刻耗尽卡住）。

---

## 7. 控制面板布局与字段对照

### 7.1 布局（形态与 v1.44 完全一致）

```
┌──────────────────────────────────────────────────────────────┐
│  .plugin-enhance-float（悬浮、可拖拽、默认左上、max-height 62vh）│
│ ┌──────────────────────────────────────────────────────────┐ │
│ │ [●] DLSS 5 画质滤镜   [重启滤镜]              [—] [×]    │ │ ← 顶部行（总开关 + 动作 + 折叠/关闭）
│ ├──────────────────────────────────────────────────────────┤ │
│ │ ╭─ 画质 ──────────────────────────────────────────────╮   │ │
│ │ │ 叠层      [ 1 ▾ ]   风格   [ 标准 ▾ ]               │   │ │
│ │ │ 增强强度  ──────●──────  0.85                       │   │ │
│ │ │ 细节结构  ────────●────  0.60                       │   │ │
│ │ │ 局部色调  ──────●──────  0.35                       │   │ │
│ │ ╰─────────────────────────────────────────────────────╯   │ │
│ │ ╭─ 降噪与保护 ────────────────────────────────────────╮   │ │
│ │ │ 降噪强度  ────────●────  0.60                       │   │ │
│ │ │ 肤色保护  ──────●──────  0.45                       │   │ │
│ │ │ UI 修正   ────────●────  0.70                       │   │ │
│ │ ╰─────────────────────────────────────────────────────╯   │ │
│ │ ╭─ 时域 / 性能 ───────────────────────────────────────╮   │ │
│ │ │ 抗闪烁    [ 标准累积 ▾ ]                            │   │ │
│ │ │ 分辨率比例[ 100% ▾ ]      低延迟 [ ]                │   │ │
│ │ ╰─────────────────────────────────────────────────────╯   │ │
│ │ ╭─ 诊断 ──────────────────────────────────────────────╮   │ │
│ │ │ 运行模式  WGC + D3D11（只读）                        │   │ │
│ │ │ 自动蒙版  [✓]    左右对比 [ ]                        │   │ │
│ │ ╰─────────────────────────────────────────────────────╯   │ │
│ │                     ↕ 内部垂直滚动（超出 max-height）      │ │
│ └──────────────────────────────────────────────────────────┘ │
└──────────────────────────────────────────────────────────────┘
```

- 顶部行：`[总开关] 标题 [重启滤镜] [折叠] [关闭]`，**水平排列、右对齐动作按钮**。
- 分组标题用 `group` 类型，视觉上用左侧竖线 + 小字标签区分（css 在 `plugins/dlss5/web/ui.css`）。
- 与「隐藏属性面板」按钮**完全解耦**：`HIDE_PROPS` 只隐藏主属性面板，不影响此悬浮面板。

### 7.2 字段对照表（`plugin.json` 20 项 → 共享内存）

| # | 字段 id | 类型 | 范围/选项 | 默认 | 共享内存字段 | 滤镜语义 |
|---|---------|------|-----------|------|--------------|----------|
| 1 | `enabled` | bool | — | `false` | `active` | 总开关；关 → 停止滤镜进程 |
| 2 | `remount_filter` | action | `remount-filter` | — | — | 手动重启滤镜（全屏/异常自救） |
| 3 | `hotkey` | text | — | `F6` | — | 前端快捷开关 |
| 4 | `gpu` | readonly | — | 显卡名 | — | 只读展示 |
| 5 | `mode` | readonly | — | `WGC + D3D11` | — | 只读展示运行模式 |
| 6 | `layers` | select | 1–5 | `2` | `layers` | 叠层数，ping-pong 逐层 |
| 7 | `style` | select | 标准/柔和/锐利/电影 | `标准` | `style` | 风格曲线（影响 gain 组合） |
| 8 | `intensity` | range | 0–1 | `0.72` | `intensity` | 总增强强度 `amt` |
| 9 | `local_structure` | range | 0–1 | `0.55` | `structure` | 细节重建 + 宽核局部对比权重 |
| 10 | `local_tone` | range | 0–1 | `0.30` | `tone` | 中间调/暗部微对比，不动饱和度 |
| 11 | `skin_structure` | range | 0–1 | `0.50` | `skin` | 肤色保护强度（越大越保守） |
| 12 | `denoise` | range | 0–1 | `0.35` | `denoise` | 降噪强度，越大越抹噪点（语义已修正） |
| 13 | `resolution_percent` | select | 50/66/75/85/100 | `100` | `resolution_percent` | 滤镜内部工作分辨率（性能档） |
| 14 | `anti_flicker` | select | 无/轻度/标准/强/低频重建 | `标准累积` | `temporal`（查表） | 时域累积强度 |
| 15 | `auto_mask` | bool | — | `true` | `mask` | 自动蒙版（大字幕/人脸区减增益） |
| 16 | `ui_correction` | bool | — | `true` | `ui_correct` | 文字/UI 区域保护 |
| 17 | `low_latency` | bool | — | `false` | `low_latency` | 跳过时域累积的降延迟档 |
| 18 | `compare` | bool | — | `false` | `compare` | 左右分屏对比 |
| 19 | `sep1` / `sep2` | separator | — | — | — | 纯视觉分隔 |
| 20 | （保留）`group` 容器 | — | — | — | — | 画质/降噪/时域/诊断四组 |

`anti_flicker` → `temporal` 映射表（`plugin.py` 的 `_TEMPORAL_TABLE`）：

```python
_TEMPORAL_TABLE = (0.0, 0.28, 0.46, 0.62, 0.78)   # 无 / 轻度 / 标准 / 强 / 低频重建
```

### 7.3 前端上报几何（`ui.js` 的 `buildPayload`）

```js
{
  dpr: window.devicePixelRatio,
  rect:  playerStage.getBoundingClientRect(),     // 播放器画面区域（含黑边）
  panel: panelEl.getBoundingClientRect(),         // 悬浮面板（用于 RGN 扣洞）
  title: document.title,                          // 供后端定位 HWND
  fields: { ...20 项当前值 }
}
```

`signature(p)` 把上述全部序列化成字符串，**只有变化时才发请求**（300ms 轮询，稳态下零请求）。

---

## 8. 内置 Chromium 应用窗口

### 8.1 关于"无头浏览器"的语义澄清

用户要求"集成 Chrome 无头浏览器"。技术上严格区分：

| 模式 | 有无可见窗口 | 能否播放视频 | WGC 能否捕获 | 是否符合需求 |
|------|-------------|-------------|-------------|-------------|
| `--headless=new` | ❌ 无窗口 | ❌ 无渲染输出到屏幕 | ❌ | ❌ 完全不可行 |
| `--app=<url>` 应用窗口 | ✅ 有窗口（无地址栏/标签栏） | ✅ | ✅ | ✅ **采用** |

因此本项目采用 **`--app=` 独立应用窗口**——视觉与体验上"像一个独立的 Windows 播放器应用"（无浏览器 chrome、独立任务栏图标、独立进程），同时保留完整 GPU 合成供 WGC 捕获。已用 `chrome.exe` 实测：可被 WGC 捕获（日志 `WGC 捕获已启动 1186x793`）。

### 8.1.1 测试提示条与窗口外框的最终决策

**测试提示条**：Chrome for Testing 会在窗口顶部显示一条「Chrome for Testing is only for automated testing. For regular browsing, use a standard version of Chrome」的 infobar。这是 CFT 品牌专用 UI，社区曾专门提 issue 要求关闭（[GoogleChromeLabs/chrome-for-testing#56](https://github.com/GoogleChromeLabs/chrome-for-testing/issues/56)），Chromium 于 2023-11 重新引入 **`--disable-infobars`** 作为 CFT 专属开关（crbug 1476789）。实测加入后提示条彻底消失，窗口顶部只剩网页内容与一条系统标题栏。

**窗口外框**：曾尝试用 Win32 `SetWindowLongPtr(GWL_STYLE)` 清掉 `WS_CAPTION | WS_THICKFRAME | WS_SYSMENU` 去掉系统标题栏，实测**无效**——那条标题栏是 Chromium 在 views 层自绘的，Electron 的 Chromium patch（`HwndMessageHandler::OnCreate` 里对 frameless 窗口保留 `WS_CAPTION`）也印证了这一点。随后实现过一个完整的 WebView2 无边框宿主窗口（自绘深色标题栏 + `WM_NCHITTEST` 拖动/缩放），效果达成，但**用户明确表示：保留系统标题栏即可，不需要完全无边框**，该试验工程已整体移除。

> **结论**：最终形态 = 内置 CFT `--app=` 独立应用窗口 + `--disable-infobars`（无测试条、无地址栏/标签栏、独立任务栏图标与 profile）+ 保留系统标题栏。这已满足「看起来是自己的独立应用」的要求，且不引入 WebView2 Runtime 依赖。

### 8.2 启动参数

```python
args = [
    exe,
    "--app=" + url,
    "--user-data-dir=" + str(profile_dir()),   # 独立 profile，不影响用户日常浏览器
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-default-apps",
    "--disable-background-networking",
    "--disable-component-update",
    # 关键：CFT 专属 flag，去掉顶部「仅用于自动化测试，请下载正式版 Chrome」提示条
    "--disable-infobars",
    "--disable-search-engine-choice-screen",
    "--disable-sync",
    "--disable-features=Translate,MediaRouter,OptimizationHints,ChromeWhatsNewUI,"
    "PrivacySandboxSettings4,AutofillServerCommunication,PasswordManagerOnboarding",
    "--noerrdialogs",
    "--window-size=1360,860",
]
proc = subprocess.Popen(
    args, cwd=exe.parent,
    creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
    close_fds=True,
)
```

- `--user-data-dir` 独立 → 用户自己的 Chrome 登录态/书签/扩展完全不受影响，且**避免与已运行的 Chrome 实例冲突**（不共用单例）。
- `DETACHED_PROCESS` → 主程序退出后播放器窗口保留（用户可能还想看）。
- profile 目录：`%LOCALAPPDATA%/GameSaveCloudDisk/browser-profile`（**不写 `save_proj/`**，红线）。

### 8.3 下载与兜底链

`embedded_browser.py` 的 `resolve()` 按优先级：

1. `browser/chrome-win64/chrome.exe`（内置，Chrome for Testing）
2. 系统 Chrome（`%ProgramFiles%\Google\Chrome\Application\chrome.exe` 等常见路径）
3. 系统 Edge（`msedge.exe`）
4. `shutil.which("chrome")`

`ensure_downloaded()` 的流程：

1. GET `https://googlechromelabs.github.io/chrome-for-testing/last-known-good-versions-with-downloads.json`
2. 取 `channels.Stable.version` 与 `win64` 下载 URL
3. 下载 zip（约 150 MB）→ 解压到 `browser/`
4. 写 `browser/version.json`（`{version, source}`）

已实测完成：**158.0.8127.107**，`browser/` 约 451 MB。

`open_page.py` 改为：

```python
st = embedded_browser.status()
if st["source"] != "bundled":
    embedded_browser.ensure_downloaded()      # 首次启动自动下载
ok = embedded_browser.launch(url, port)
if not ok:
    webbrowser.open(url)                      # 最终兜底：系统默认浏览器
```

`下载内置浏览器.bat` → `python passion/app/core/embedded_browser.py --download`，供用户手动触发/修复。

---

## 9. 构建、部署、诊断

### 9.1 构建（`plugins/dlss5/filter/build.bat`）

```bat
@echo off
setlocal
for /f "usebackq tokens=*" %%i in (`"%ProgramFiles(x86)%\Microsoft Visual Studio\Installer\vswhere.exe" -latest -property installationPath`) do set VSPATH=%%i
call "%VSPATH%\VC\Auxiliary\Build\vcvars64.bat" >nul

cl -nologo -std:c++17 -EHsc -O2 -utf-8 -D_WIN32_WINNT=0x0A00 -DNTDDI_VERSION=0x0A00000C ^
   gscd_filter.cpp /link /OUT:gscd_filter.exe ^
   d3d11.lib dxgi.lib d3dcompiler.lib dwmapi.lib user32.lib gdi32.lib ole32.lib ^
   runtimeobject.lib windowsapp.lib
```

- 必须用 `-nologo` 短横线形式（MSYS/Git Bash 会把 `/nologo` 当路径转换），必要时 `MSYS_NO_PATHCONV=1`。
- `windowsapp.lib` 提供 `RoGetActivationFactory` 等 WinRT 基础符号；`runtimeobject.lib` 提供 `CreateDirect3D11DeviceFromDXGIDevice`。
- **批处理文件必须保持纯 ASCII**：`cmd.exe` 按 OEM 代码页解析 `.bat`，UTF-8 中文注释会被拆成乱码命令（本项目踩过，表现为 `'cho' 不是内部或外部命令`）。
- **`vswhere -latest` 必须加 `-requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64`**：否则 `-products *` 可能返回 SSMS 等非 VS 产品，导致找不到 `vcvars64.bat`。脚本优先使用 VS 18 Insiders 固定路径。
- 若环境策略禁止 `vcvars64.bat` 内部调用的 `reg.exe`，可跳过它，直接手工设置 `INCLUDE` / `LIB` / `PATH` 后调用 `cl.exe`：
  ```bash
  M='C:\Program Files\Microsoft Visual Studio\18\Insiders\VC\Tools\MSVC\14.51.36231'
  SDK='C:\Program Files (x86)\Windows Kits\10'
  export INCLUDE="$M\include;$SDK\Include\10.0.26100.0\ucrt;$SDK\Include\10.0.26100.0\um;$SDK\Include\10.0.26100.0\shared;$SDK\Include\10.0.26100.0\winrt"
  export LIB="$M\lib\x64;$SDK\Lib\10.0.26100.0\ucrt\x64;$SDK\Lib\10.0.26100.0\um\x64"
  ```
- 产物 209,920 字节（约 205 KB），**单文件免安装**。

### 9.2 共享内存协议

名称 `Local\GSCD_DLSS5_FILTER_STATE`，容量 256 字节，结构 252 字节，`#pragma pack(4)`。

```
off  type         field
0    LONG         seq          ← 序号（奇=写中，偶=稳定）
4    LONG         active       总开关
8    LONG         exit_flag    1=请求退出
12   LONG         target_pid
16   LONG[4]      rect_x/y/w/h        播放器画面矩形（屏幕坐标）
32   LONG[4]      panel_x/y/w/h       悬浮面板矩形（用于 RGN 扣洞）
48   LONG         style / layers / resolution_percent
60   float[10]    intensity / structure / tone / skin / temporal / mask / ui_correct / compare / low_latency / denoise
100  float[5]     layer_val[5]        每层增益
120  LONG         frame_target        目标帧率
124  wchar_t[64]  title               页面标题（供 HWND 定位）→ 128 字节
     合计 252
static_assert(sizeof(FilterState) == 252, "…");
```

**防撕裂写协议**（读端不会读到半新半旧）：

```python
# 写端（plugin.py）
self.seq += 2
self.mm[0:4]  = struct.pack("<i", self.seq | 1)   # 标记"写中"（奇数）
self.mm[4:252] = payload[4:]                       # 写正文
self.mm[0:4]  = struct.pack("<i", self.seq)        # 标记"写完"（偶数）

# 读端（gscd_filter.cpp）
LONG s1 = st->seq;
if (s1 & 1) return;                 // 正在写，跳过本帧
memcpy(&local, st, sizeof(local));
LONG s2 = st->seq;
if (s1 != s2) return;               // 期间被改，跳过本帧
```

`struct` 格式串 `<15i15fi128s`：

- 15 个 int：`seq, active, exit_flag, target_pid, rect×4, panel×4, style, layers, resolution_percent`（15）
- 15 个 float：10 个参数 + 5 个 `layer_val`（15）
- `frame_target` 是第 16 个 int —— 实际打包顺序按 `_write()` 里的参数顺序排列，`frame_target` 附在 float 之后、`title` 之前。总字节数 60 + 60 + 4 + 128 = 252，一致。

### 9.3 日志与自检

- 日志：`plugins/dlss5/filter/filter.log`（与 exe 同目录，追加写）。**必须共享打开**（`_SH_DENYNO`）——否则进程运行期间宿主读不到文件，`filter/status` 的 `log` 字段会一直为空，界面上的诊断信息等于没有。超过 4 MB 自动滚动为 `filter.log.old`。
  - 关键行：`WGC 捕获已启动 1186x793（含边框排除）`、`叠加窗口就绪 1184x792`、`已导出滤镜帧（共渲染 N 次）`。
- 自检模式（不需要前端配合）：
  ```
  gscd_filter.exe --dump=out.bmp --dump-frames=20
  ```
  导出第 20 帧为 32 位 BMP，用于在没有 UI 的情况验证捕获+滤镜是否正确（本项目用此方法确认了画面方向、UI 清晰度、滤镜生效）。
- **离线调参模式**（v1.45 新增，调画质不需要开播放器/窗口）：用 WIC 解码任意 `jpg/png/bmp` 当作一帧输入，跑一遍完整滤镜管线后导出，单帧时强制关闭时域累积（否则会叠加空历史而变暗）。
  ```
  gscd_filter.exe --input=frame.jpg --out=out.bmp ^
      --intensity=0.72 --structure=0.55 --tone=0.30 --skin=0.50 ^
      --denoise=0.35 --layers=2 --compare=1
  ```
  支持 `--ui=` / `--style=` / `--compare=`。默认值与面板、`_default_filter_state()` 三者严格一致。本项目用 4K 实拍照片与应用界面截图批量跑 A/B，定位并验证了双重衰减、过冲光晕、叠层不累积三个问题。
- **裁剪场景复现**（v1.45 后补）：播放器里视频区通常只占窗口一部分，此时 `uvScale ≠ 1`。用 `--rect=x,y,w,h` 指定视频矩形，才能复现真实采样坐标系：
  ```
  gscd_filter.exe --input=frame.png --out=out.bmp --rect=0,0,857,600 ^
      --denoise=0.35 --layers=2 --compare=0
  gscd_filter.exe --input=frame.png --out=orig.bmp --rect=0,0,857,600 ^
      --intensity=0 --layers=1 --ui=0 --compare=0
  python quality_probe.py orig.bmp out.bmp --stride 1 --label "默认参数"
  ```
  `--intensity=0` 会原样输出裁剪区，作为度量基准。`quality_probe.py` 的 6 个指标与判据见 5.2.6。
- **构建注意**：`build.bat` 必须链 `windowscodecs.lib`（WIC 离线解码），否则离线调参模式链接失败。

### 9.4 常见错误对照

| 现象 | 原因 | 处理 |
|------|------|------|
| `CreateBuffer hr=0x80070057` | 常量缓冲非 16 字节整数倍 | 用 `float4` × 5 = 80 字节 + `static_assert` |
| `error X3000: unexpected token 'line'` | `line` 是 HLSL 保留字 | 改名 `mark` |
| `E_NOINTERFACE` on `put_IsBorderRequired` | 调错接口（Session2 vs Session3） | Session2=cursor，Session3=border |
| `RoGetActivationFactory` 失败 | WinRT 类名字符串长度硬编码错误 | 用 `wcslen(kItemCls)` |
| 画面上下颠倒 | 多 pass 抵消了顶点着色器的 `vUv` 翻转 | 在采样处统一 `1.0 - uv.y`，或只在最后一遍翻转 |
| 捕获到自己的输出 → 卡死 | 未设 `WDA_EXCLUDEFROMCAPTURE` | 创建叠加窗口后立刻设置 |
| 只渲染几帧就停 | 忘记 `frame->Close()` | 每帧处理完必须 Close |
| 面板点不动 | 叠加窗口覆盖了面板区域 | `SetWindowRgn` + `RGN_DIFF` 扣洞 |
| 全屏后画面错位/黑屏 | RT 尺寸未跟随 | 自动 `remount` + 运行时 `ResizeBuffers` |
| 左右对比时左右内容明显不来自同一区域 | 最终合成着色器直接用 `uv` 采样整窗口捕获纹理，未应用裁剪偏移 | 把 `uvOfs/uvScale` 传进 `CbFinal`（2 个 `float4` = 32 字节），原图改用 `suv = uv*uvScale + uvOfs` 采样 |
| `build.bat` 报 `'cho' 不是内部或外部命令` / 找不到 `vcvars64.bat` | 中文注释编码问题 + `vswhere -latest` 命中非 VS 产品 | 批处理改纯 ASCII；优先 VS 18 Insiders 路径，`-requires` 过滤工具集 |
| 导出 BMP 看起来画面颠倒、文字像镜像 | `biHeight` 为正表示自下而上存储，看图脚本按自上而下读取 | 读像素时行号取 `h-1-y` |
| 运行中 `filter/status` 的 `log` 恒为空 | 日志文件被独占打开，别的进程读不了 | 改用 `_wfsopen(path, L"a+, ccs=UTF-8", _SH_DENYNO)` 共享打开，并做 4MB 滚动 |
| 关掉播放器后滤镜进程仍在，日志只有「设备就绪」 | 目标窗口已销毁，定位循环每 200ms 重试（无日志） | 属预期行为：前端 `onPlayerClose` 会 `stop`；保留重试是为了窗口重建后能自动接上 |
| **播放视频出现纯黑矩形 + `gscd_filter.exe 未响应`** | ① `IDirect3D11CaptureFrame` 未调 `IClosable::Close`，2 缓冲帧池耗尽；② 同步 `Present(1)` 在窗口被遮挡/GPU 忙时挂死消息泵；③ FLIP_DISCARD 下缓存旧 back buffer；④ 无帧仍用过期纹理输出；⑤ 未初始化后缓冲提前显示 | 显式 `Close()` + 自有纹理副本；`Present(0, DXGI_PRESENT_DO_NOT_WAIT)`；每帧重新 `GetBuffer(0)`；无帧不绘制；60fps 限帧；消息泵前置；首帧成功呈现后才 `ShowWindow` |
| 静止页面反复闪黑、日志刷「连续无帧，重建」 | 把 WGC「内容不变就不产帧」误判为会话失效 | 只在建会话后一帧都没成功过时有限次自愈 |
| 画面「只是把颜色加强了」、叠层越多反而越平 | 着色器双重乘 `amt`（`amt²`）吃掉高频细节 | `intensity` 只在最终 `lerp` 用一次，层相关衰减独立 |
| 窗口模式偏软、全屏却正常 | `texel` 写成 `1/intW`，漏了 `cropScale`，3×3 核宽被放大 1.49 倍 | 第 0 层用 `cropScale/intW`；第 1 层起用 `1/intW` |
| **叠层后画面被放大、右下角被切掉** | 第 1 层起仍用裁剪坐标采样「已裁剪中间纹理」，每多一层放大 `1/cropScale` 倍 | 按层写常量缓冲：第 0 层裁剪坐标，其余层 `uvScale=1 / uvOfs=0` |
| 离线调参结果和实机观感对不上 | 离线模式默认整图输入（`uvScale=1`），复现不了裁剪场景 | 加 `--rect=x,y,w,h` 模拟真实视频矩形 |
| 「降噪」滑杆往右拉反而更吵 | `t0 = 0.004 + (1-denoise)*0.045` 语义写反 | 改 `t0 = 0.004 + denoise*0.045`，默认 0.65→0.35 保持等效强度 |
| `build.bat` 链接失败（WIC 符号未解析） | 离线模式用到 `IWICImagingFactory`，漏链库 | 链接列表加 `windowscodecs.lib` |
| 锐化后边缘白边光晕、斜边锯齿 | 无过冲限制、无方向自适应 | 3×3 邻域 `min/max` clamp + x/y 梯度方向权重 |
| 拖滑杆到 1 以上没有变化 | 面板 `max=2` 但着色器 `saturate()` | 滑杆范围统一改 `0–1`，前后端默认值同步 |
| Chrome for Testing 顶部「仅供测试使用」横条 | CFT 品牌 infobar | 启动参数加 `--disable-infobars`（CFT 专属，crbug 1476789） |

---

## 10. 验证记录

### 10.1 已完成

| 项 | 方法 | 结果 |
|----|------|------|
| 滤镜进程编译 | `build.bat` | ✅ `gscd_filter.exe` 209,920 字节 |
| WGC 捕获浏览器窗口 | `--dump` 自检 | ✅ 日志 `WGC 捕获已启动 1186x793（含边框排除）`、`叠加窗口就绪 1184x792` |
| D3D11 多 pass 执行 | `--dump-frames=20` | ✅ `已导出滤镜帧（共渲染 20 次）` |
| 画面方向与清晰度 | 导出 BMP → PNG 人工核验 | ✅ 方向正确，UI 文字清晰可读 |
| 内置 Chromium 下载 | `--download` | ✅ 158.0.8127.107，`browser/` 451 MB，`chrome.exe` 存在 |
| 前端语法 | `node --check passion/web/app.js` | ✅ 通过 |
| 前端无残留 | 搜索 `nativeMode` / `chrome.webview` / `open_ui_player` / `dlss5-canvas` | ✅ 计数 0（仅 `__pycache__` 内有旧字节码，源码已清） |
| 旧桥接目录移除 | `ls plugins/dlss5/bridge` | ✅ 不存在 |
| 后端滤镜通道 | `POST filter/status` | ✅ `{"ok":true,"filter_ready":true,"running":false}` |
| 能力探测 | `GET capabilities` | ✅ `backends=[windows_filter]` `available=true` `default_enabled=true` `capture=WGC` |
| 启停协议 | `start` → `status` → `update` → `remount` → `stop` | ✅ `start` 返回 `running=true`；`remount` 换新 pid；`stop` 后日志 `收到停止指令，退出` |
| 内置 Chromium 启动链路 | `python passion/open_page.py` | ✅ 自动打开标题为「游戏存档云备份管理器 · e54b0bed」的独立窗口，进程路径为工程内 `browser/chrome-win64/chrome.exe`，命令行含 `--app=http://127.0.0.1:8765/` 与独立 `--user-data-dir` |
| 内置窗口可被 WGC 捕获 | 在真实应用窗口上启动滤镜 | ✅ 日志 `命中目标窗口 hwnd=0x…0E0C44`、`WGC 捕获已启动 1346x853（含边框排除）`、`叠加窗口就绪 1344x852`，连续运行 14 秒稳定后按停止指令退出 |
| 滤镜输出正确性 | `--dump` 导出 BMP 转缩略图人工核验 | ✅ 画面正立、UI 文字清晰、左右对比洋红分割线可见；叠加窗口因 `WDA_EXCLUDEFROMCAPTURE` 不会被 GDI 屏幕截图抓到（符合 Magpie 预期，用户肉眼可见） |
| 裁剪区域对齐 | 上报非零矩形 `(260,100,800,600)` 后导出 | ✅ 输出尺寸 800×600，左右分屏内容连续，验证最终合成着色器已用相同裁剪坐标采样原图 |
| **黑矩形 / 未响应修复** | 20 秒逐 500ms 采样 `IsHungAppWindow` | ✅ 40 个样本未响应 0 次；日志 `叠加窗口就绪 → 叠加窗口已显示（首帧呈现完成）`，首帧 35ms 内完成，静止页面不再反复重建 |
| 运行中诊断日志 | `filter/status` 在滤镜运行期间读取 | ✅ 可读 2389 字符，含本次启动、命中窗口、WGC 尺寸、叠加尺寸全部记录 |
| **画质 A/B（4K 实拍照片）** | `--input=img14.jpg --compare=1` 左右分屏 | ✅ 修复前右半边缘有明显白边与阶梯锯齿；加过冲抑制+方向自适应后边缘干净、层次保留，无偏色/变暗/模糊 |
| **叠层真实累积** | `--layers=1` vs `--layers=5` 像素比对 | ✅ 10293/15904 采样点差异 > 2，最大差 85；修掉双重衰减后叠层不再是「越多越平」 |
| **UI / 文字保护** | 应用界面截图 `--ui=1` vs `--ui=0` | ✅ 文字清晰无描边光晕；过冲抑制本身已消除文字白边，底部字幕带与四周保护仍生效 |
| 默认参数观感 | 新默认值直接出图 | ✅ 可感知的清晰度提升但不过锐，作为默认合适；4K 单帧离线渲染约 0.03 秒，1080p 60fps 充裕 |
| 测试提示条 | 加 `--disable-infobars` 后截窗口顶部 | ✅ infobar 彻底消失，顶部只有网页内容 + 系统标题栏；用户确认「保留系统标题栏即可」 |
| **多层坐标错位定位** | 1280×800 输入 + `--rect=0,0,857,600` 离线 A/B | ✅ 修复前输出与原图不是同一幅画面（平坦区 σ=34.8、梯度 ×0.47）；修复后 1/2/3/5 层梯度 ×1.12/1.27/1.38/1.60 单调累积 |
| **亮度主导 + 对比度自适应** | `quality_probe.py` 默认参数、`layers=2` | ✅ 强边缘增益 ×1.24、过冲 3.49%→2.68%（−23%）、平坦区 σ 3.022→3.018 不变；界面文字左右分屏无描边光晕、内容对齐 |
| **降噪滑杆方向** | `--denoise=0.10 / 0.35 / 0.90` 三档 | ✅ 梯度增益 ×1.28→×1.27→×1.24、过冲 2.90%→2.68%→2.07% 单调下降，方向与面板文案一致 |
| **新版真实窗口端到端** | 重建后 `POST filter/start`，实窗 `1346x853` / 叠加 `900x640` | ✅ 日志「首帧呈现完成」，30 次 `IsHungAppWindow` 采样未响应 0 次，无黑矩形 |

### 10.2 待用户验收（需要人在屏幕前）

1. 启动 `一键启动.bat` → 确认自动拉起 **Chrome 应用窗口**（无地址栏/标签栏），且是内置那份。
2. 打开视频 → 开启 DLSS5 悬浮面板总开关 → **画面应立刻出现可感知的细节增强**（建议先打开「左右对比」自证）。
3. 拖动强度/结构/降噪滑杆 → 画面实时变化。
4. 点击悬浮面板上的按钮/滑杆 → **必须可点**（验证 RGN 扣洞）。
5. 播放器切全屏 → 滤镜自动重挂，全屏画面同样有效果。
6. 拖动悬浮面板 → 面板可动，且不让画面出现可点击空洞错位。
7. 关闭总开关 → 画面恢复原样，`gscd_filter.exe` 进程退出。

---

## 11. 后续演进：NGX 真神经通路

当前 v1.45 是**空间+时域算法滤镜**，不是神经网络超分。原因不是不想做，而是缺少 NGX 必需的两个输入：**运动矢量（MV）** 与 **深度**。视频播放器（无论浏览器还是原生壳）都没有引擎可以导出这些。

真 NGX 通路的可行路径（按可行性排序）：

1. **光流替代 MV（最可行）**：`NVOFA`（NVIDIA Optical Flow SDK）可从相邻两帧算出稠密光流，直接作为 DLSS 的 MV 输入。需要 RTX 显卡 + Optical Flow 硬件单元。**这是唯一不需要改播放器引擎的路径**，也是社区超分播放器（如 mpv 的某些实验分支）走的路。
2. **深度估计**：用轻量单目深度网络（如 MiDaS 小模型 / ONNX Runtime DirectML）逐帧估深度，精度不足但 DLSS 对深度误差有一定容忍度。
3. **解码器直供**：若改用自研原生播放器（`D3D11VA` 硬解），可在解码后拿到 NV12 与时间戳，配合光流做更精确的时序对齐。

**为什么 v1.45 不直接做**：`NVOFA` 需要额外 SDK 与授权、需要 GPU 侧光流单元可用性探测、需要与 DLSS NGX 的 feature 生命周期严格对齐，工程量与风险远高于窗口滤镜；而窗口滤镜已经能独立交付可感知效果。因此拆为两阶段：v1.45 先落地"稳定、可见、可调"的 Windows 滤镜底座；NGX 作为 v1.46+ 的增量子项，在底座上替换滤镜管线即可（共享内存协议、叠加输出、面板字段都不需要变）。

---

## 12. 变更文件清单

### 12.1 新增

| 文件 | 说明 |
|------|------|
| `plugins/dlss5/filter/gscd_filter.cpp` | 滤镜进程全部实现（约 1250 行）：WGC 捕获、D3D11 多 pass 逐层坐标、叠加输出、共享内存、WIC 离线调参、自检导出 |
| `plugins/dlss5/filter/build.bat` | 一键编译（vswhere → vcvars64 → cl.exe），链接 `windowscodecs.lib` |
| `plugins/dlss5/filter/quality_probe.py` | 零依赖客观质量度量：梯度、强边缘、局部对比、平坦区噪声、过冲、色度扰动 6 项 |
| `passion/app/core/embedded_browser.py` | 内置 Chromium 解析/下载/启动/状态（约 200 行） |
| `下载内置浏览器.bat` | 手动触发下载内置浏览器 |

### 12.2 修改

| 文件 | 变更 |
|------|------|
| `plugins/dlss5/plugin.py` | 删 NGX 后端矩阵与 `player_launch()`；新增 `_FilterBridge`（共享内存 + 进程管理）+ 5 个钩子 `filter_start/stop/update/remount/status`；`_detect()` 改为检测 `gscd_filter.exe` |
| `plugins/dlss5/plugin.json` | 字段重建为 20 项；删 `open_ui_player`/`backend`/`multi_pass`/`preset`；增 `remount_filter`/`mode`/`denoise`；`anti_flicker` 选项改为 5 档 |
| `plugins/dlss5/web/ui.js` | 完全重写（约 200 行）：去掉所有 canvas/WebGL/WebGPU；改为几何上报 + 启停 + 全屏 remount + 签名去重 |
| `plugins/dlss5/web/ui.css` | `.pe-dlss5-open-ui` → `.pe-dlss5-remount` |
| `passion/app/api/plugins.py` | 删 `player-launch` 端点；新增通用 `POST /{pid}/filter/{op}`（op ∈ start/stop/update/remount/status） |
| `passion/open_page.py` | `webbrowser.open` → 内置 Chromium `--app=` 启动，失败才兜底系统浏览器 |
| `passion/web/app.js` | 删 `nativeMode`/`nativeBootstrap`/`nativeSaveProgress`/`chrome.webview.postMessage`；`closePlayer()` 调 `enhanceNotifyPlayerClose()`；`playerStopVideo()` 不再触发（避免切视频频繁重启）；启动日志 v1.45.0 |
| `passion/web/style.css` | 删 `.dlss5-canvas`、`html.native-player` |
| `passion/web/index.html` | 静态资源版本参数 `?v=1.45.0` |
| `.gitignore` | 增 `plugins/dlss5/filter/*.exe`、`*.obj`、`filter.log`、`browser/`、`plugins/dlss5/state/` |
| `README.md` | 版本号 → v1.45.0 |

### 12.3 删除

| 路径 | 说明 |
|------|------|
| `plugins/dlss5/bridge/gscd_player.cpp` | WebView2 原生播放器（约 2000 行） |
| `plugins/dlss5/bridge/build.bat` | 其编译脚本 |
| `plugins/dlss5/bridge/sdk/` | WebView2 SDK 头文件与库 |
| `plugins/dlss5/bridge/WebView2Loader.dll` | WebView2 运行时加载器 |
| `plugins/dlss5/bridge/gscd_player.exe` | 编译产物 |
| `plugins/dlss5/bridge/README.md` | 桥接说明 |
| `passion/app/core/embedded_window/` | 曾实验的 WebView2 无边框宿主窗口（`gscd_window.cpp` / `WebView2Loader.dll` / SDK 头文件）。已验证可去掉系统标题栏，但用户确认「保留系统标题栏即可」，故整体撤销，不进入交付 |

---

## 附：版本记录

| 版本 | 日期 | 变化 |
|------|------|------|
| v1.42.2 | 2026-12-07 | 初版方案（浏览器注入 + 原生播放器双通路） |
| v3 | 2026-12-08 | 第 8 章扩写为开发级规格（NGX/NVOFA/WebView2 真实调用序列） |
| **v4** | **2026-12-08** | **路径级重构：废弃浏览器注入与原生播放器，改为 Magpie 式 Windows 窗口滤镜 + 内置 Chromium 应用窗口** |
