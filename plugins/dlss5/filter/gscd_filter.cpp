// =============================================================================
//  gscd_filter.cpp —— DLSS 5 画质滤镜（Magpie 式窗口捕获 + GPU 滤镜 + 叠加输出）
//
//  v1.46 架构（与 Magpie / Universal NR 同构，全程不注入目标进程）：
//    1) 屏幕合成捕获：GDI BitBlt 抓「播放画面矩形」对应的屏幕区域。
//       必须用屏幕而非窗口纹理 —— Chromium 用硬件视频覆盖层呈现 <video>，
//       WGC 抓窗口纹理拿不到视频层，只会得到深色窗口背景（用户看到的「一块黑」）。
//    2) 跑 1–5 层 GPU 滤镜（细节重建 + 降噪 coring + 局部对比 + 肤色保护 +
//       时域累积 + 逐层叠加强度），输入与输出 1:1，叠层不再放大/裁切。
//    3) 输出到自己的置顶窗口（WS_EX_TRANSPARENT 鼠标穿透），RGN_DIFF 扣掉
//       悬浮控制面板保证可点；仅在确认渲染成功时才显示，失败立即隐藏露出原视频。
//    4) 防递归用 WDA_EXCLUDEFROMCAPTURE：窗口对屏幕捕获 API 不可见、对显示器
//       与人眼正常可见，于是 BitBlt 抓到的是未经滤镜的原始视频，窗口则持续
//       显示滤镜画面。绝不能每帧「隐藏窗口→抓屏→显示窗口」——那样窗口几乎
//       没机会把 Present 的内容合成到屏幕，用户看到的永远只是原始视频，
//       正是「开与关一模一样、没有渲染效果」的根因。
//
//  参数通道：与后端共享内存（Local\GSCD_DLSS5_FILTER_STATE），Python 写、本进程读；
//  active=0 时隐藏叠加窗口并低频等待（软开关，进程常驻，F6 切换不再重启进程）；
//  exit_flag=1 或心跳(seq)停滞 1.8 秒则销毁窗口并退出，
//  彻底杜绝主程序关闭后黑色区域残留。
//
//  自检：--dump=<bmp> 抓取若干帧后把滤镜结果写成 BMP 便于比对（不影响正常模式）。
// =============================================================================
#ifndef UNICODE
#define UNICODE
#endif
#ifndef _UNICODE
#define _UNICODE
#endif
#define WIN32_LEAN_AND_MEAN
#define NOMINMAX

#include <windows.h>
#include <wrl/client.h>
#include <d3d11.h>
#include <dxgi1_2.h>
#include <d3dcompiler.h>
#include <inspectable.h>
#include <eventtoken.h>
#include <roapi.h>
#include <winstring.h>
#include <hstring.h>

#include <windows.graphics.capture.h>
#include <windows.graphics.directx.h>
#include <windows.graphics.directx.direct3d11.h>
#include <wincodec.h>

#include <cstdio>
#include <cstdlib>
#include <cstdarg>
#include <share.h>
#include <string>
#include <vector>
#include <algorithm>

#pragma comment(lib, "d3d11.lib")
#pragma comment(lib, "dxgi.lib")
#pragma comment(lib, "d3dcompiler.lib")
#pragma comment(lib, "dwmapi.lib")
#pragma comment(lib, "user32.lib")
#pragma comment(lib, "gdi32.lib")
#pragma comment(lib, "ole32.lib")
#pragma comment(lib, "runtimeobject.lib")
#pragma comment(lib, "windowsapp.lib")

using Microsoft::WRL::ComPtr;
using namespace ABI::Windows::Graphics;
using namespace ABI::Windows::Graphics::Capture;
using namespace ABI::Windows::Graphics::DirectX;
using namespace ABI::Windows::Graphics::DirectX::Direct3D11;

// ---------------------------------------------------------------------------
// WinRT 互操作接口（SDK 未提供头文件，按公开 IID 手工声明）
// ---------------------------------------------------------------------------
MIDL_INTERFACE("3628E81B-3CAC-4C60-B7F4-23CE0E0C3356")
IGraphicsCaptureItemInterop : public IUnknown {
public:
    virtual HRESULT STDMETHODCALLTYPE CreateForWindow(HWND window, REFIID iid, void** result) = 0;
    virtual HRESULT STDMETHODCALLTYPE CreateForMonitor(HMONITOR monitor, REFIID iid, void** result) = 0;
};

MIDL_INTERFACE("A9B3D012-3DF2-4EE3-B8D1-8695F457D3C1")
IDirect3DDxgiInterfaceAccess : public IUnknown {
public:
    virtual HRESULT STDMETHODCALLTYPE GetInterface(REFIID iid, void** p) = 0;
};

extern "C" HRESULT WINAPI CreateDirect3D11DeviceFromDXGIDevice(::IDXGIDevice* dxgiDevice, ::IInspectable** graphicsDevice);

// ---------------------------------------------------------------------------
// 与 Python 侧共享的状态布局（必须逐字节一致）
//   Python: struct.pack("<15i15fi128s", ...)
// ---------------------------------------------------------------------------
#pragma pack(push, 4)
struct FilterState {
    LONG seq;             // 写入序号（奇数表示正在写）
    LONG active;          // 1 = 开启滤镜
    LONG exit_flag;       // 1 = 请求退出
    LONG target_pid;      // 目标浏览器进程 PID
    LONG rect_x, rect_y, rect_w, rect_h;          // 播放画面矩形（物理像素，相对客户区）
    LONG panel_x, panel_y, panel_w, panel_h;      // 悬浮面板矩形（0 宽高表示无面板）
    LONG style;           // 0 默认 / 1 自然 / 2 电影
    LONG layers;          // 1–5
    LONG resolution_percent;                      // 40–100 内部推理分辨率
    float intensity;      // 总强度 0–2
    float structure;      // 局部结构 0–2
    float tone;           // 局部色调 0–2
    float skin;           // 皮肤结构 0–2
    float temporal;       // 抗闪烁累积系数 0–0.9
    float mask;           // 自动蒙版 0/1
    float ui_correct;     // UI 修正 0/1
    float compare;        // 左右对比 0/1
    float low_latency;    // 低延迟 0/1
    float denoise;        // 降噪（coring 阈值）0–1
    float layer_val[5];   // 每层强度
    LONG frame_target;    // 0 = 跟随垂直同步
    wchar_t title[64];    // 目标窗口标题标记（UTF-16，含实例 ID，最可靠）
};
#pragma pack(pop)
static_assert(sizeof(FilterState) == 252, "FilterState 布局必须与 Python 一致");

static const wchar_t* kShmName = L"Local\\GSCD_DLSS5_FILTER_STATE";

// ---------------------------------------------------------------------------
// 日志
// ---------------------------------------------------------------------------
static FILE* g_log = nullptr;

static void LogInit() {
    wchar_t path[MAX_PATH]{};
    GetModuleFileNameW(nullptr, path, MAX_PATH);
    wchar_t* slash = wcsrchr(path, L'\\');
    if (slash) slash[1] = 0;
    wcscat_s(path, L"filter.log");

    // 超过 4MB 先滚动成 .old，避免长期运行把磁盘写满
    WIN32_FILE_ATTRIBUTE_DATA fad{};
    if (GetFileAttributesExW(path, GetFileExInfoStandard, &fad)) {
        ULONGLONG size = ((ULONGLONG)fad.nFileSizeHigh << 32) | fad.nFileSizeLow;
        if (size > 4ull * 1024 * 1024) {
            wchar_t old[MAX_PATH]{};
            wcscpy_s(old, path);
            wcscat_s(old, L".old");
            DeleteFileW(old);
            MoveFileW(path, old);
        }
    }
    // 必须 _SH_DENYNO：默认独占会让宿主（filter/status 的诊断日志）整个运行期间都读不到
    g_log = _wfsopen(path, L"a+, ccs=UTF-8", _SH_DENYNO);
}

// 高精度秒：限帧用（GetTickCount64 只有毫秒级，抖动大）
static double NowSec() {
    static LARGE_INTEGER freq{};
    if (!freq.QuadPart) QueryPerformanceFrequency(&freq);
    LARGE_INTEGER c{};
    QueryPerformanceCounter(&c);
    return (double)c.QuadPart / (double)freq.QuadPart;
}

static void Log(const wchar_t* fmt, ...) {
    if (!g_log) return;
    SYSTEMTIME st{};
    GetLocalTime(&st);
    fwprintf(g_log, L"[%02d:%02d:%02d.%03d] ", st.wHour, st.wMinute, st.wSecond, st.wMilliseconds);
    va_list ap;
    va_start(ap, fmt);
    vfwprintf(g_log, fmt, ap);
    va_end(ap);
    fwprintf(g_log, L"\n");
    fflush(g_log);
}

// ---------------------------------------------------------------------------
// 着色器
// ---------------------------------------------------------------------------
static const char* kFullscreenVS = R"(
struct VSOut { float4 pos : SV_POSITION; float2 uv : TEXCOORD0; };
VSOut VSMain(uint id : SV_VertexID) {
    float2 p = float2(id == 1 ? 3.0 : -1.0, id == 2 ? 3.0 : -1.0);
    VSOut o;
    o.pos = float4(p, 0.0, 1.0);
    o.uv  = float2((p.x + 1.0) * 0.5, 1.0 - (p.y + 1.0) * 0.5);
    return o;
}
)";

// 主滤镜 pass：噪声抑制（coring）+ 细节重建 + 局部对比 + 肤色保护 + 时域累积
static const char* kFilterPS = R"(
Texture2D<float4> texSrc  : register(t0);
Texture2D<float4> texPrev : register(t1);
SamplerState sampL : register(s0);

// 常量缓冲固定 5 个 float4（80 字节），与 C++ CbFilter 逐字段对应，
// 避免 HLSL 自动打包规则造成的隐式偏移
cbuffer CB : register(b0) {
    float4 P0;  // texel.xy, uvOfs.xy
    float4 P1;  // uvScale.xy, intensity, structure
    float4 P2;  // tone, skin, temporal, maskAmt
    float4 P3;  // uiCorrect, style, firstPass, layerGain
    float4 P4;  // denoise, 保留
};
#define texel     P0.xy
#define uvOfs     P0.zw
#define uvScale   P1.xy
#define intensity P1.z
#define structure P1.w
#define tone      P2.x
#define skin      P2.y
#define temporal  P2.z
#define maskAmt   P2.w
#define uiCorrect P3.x
#define style     P3.y
#define firstPass P3.z
#define layerGain P3.w
#define denoise   P4.x

// 3x3 高斯近似；顺带输出邻域 min/max（过冲抑制用）与 x/y 梯度（方向自适应用），
// 全部复用同一次 9 点采样，不增加纹理读取次数
float3 Blur3(float2 uv, out float3 lo, out float3 hi, out float gx, out float gy) {
    float2 t = texel;
    float3 a0 = texSrc.Sample(sampL, uv + float2(-1, -1) * t).rgb;
    float3 a1 = texSrc.Sample(sampL, uv + float2( 0, -1) * t).rgb;
    float3 a2 = texSrc.Sample(sampL, uv + float2( 1, -1) * t).rgb;
    float3 a3 = texSrc.Sample(sampL, uv + float2(-1,  0) * t).rgb;
    float3 a4 = texSrc.Sample(sampL, uv                    ).rgb;
    float3 a5 = texSrc.Sample(sampL, uv + float2( 1,  0) * t).rgb;
    float3 a6 = texSrc.Sample(sampL, uv + float2(-1,  1) * t).rgb;
    float3 a7 = texSrc.Sample(sampL, uv + float2( 0,  1) * t).rgb;
    float3 a8 = texSrc.Sample(sampL, uv + float2( 1,  1) * t).rgb;
    lo = min(a4, min(min(a0, a1), min(a2, min(a3, min(a5, min(a6, min(a7, a8)))))));
    hi = max(a4, max(max(a0, a1), max(a2, max(a3, max(a5, max(a6, max(a7, a8)))))));
    float3 lw = float3(0.299, 0.587, 0.114);
    gx = dot(abs(a5 - a3), lw);
    gy = dot(abs(a7 - a1), lw);
    return (a0 + a2 + a6 + a8 + (a1 + a3 + a5 + a7) * 2.0 + a4 * 4.0) / 16.0;
}

// 宽核低通：用于提取「大尺度」亮度，做局部对比
float3 Blur5(float2 uv) {
    float3 s = 0;
    [unroll] for (int y = -2; y <= 2; ++y) {
        [unroll] for (int x = -2; x <= 2; ++x) {
            float w = (x == 0 && y == 0) ? 6.0 : ((abs(x) + abs(y) == 1) ? 4.0 : 1.0);
            s += texSrc.Sample(sampL, uv + float2(x, y) * texel * 1.6).rgb * w;
        }
    }
    return s / 36.0;
}

float SkinMask(float3 c) {
    float y  = dot(c, float3(0.299, 0.587, 0.114));
    float cb = (c.b - y) * 0.564 + 0.5;
    float cr = (c.r - y) * 0.713 + 0.5;
    float m = smoothstep(0.32, 0.40, cb) * (1.0 - smoothstep(0.47, 0.55, cb));
    m *= smoothstep(0.51, 0.58, cr) * (1.0 - smoothstep(0.67, 0.75, cr));
    return saturate(m);
}

float3 StyleCurve(float3 c, float st) {
    if (st < 0.5) return c;
    if (st < 1.5) return lerp(c, pow(saturate(c), 0.94), 0.55);
    float3 warm = c * float3(1.035, 1.0, 0.972);
    return lerp(warm, smoothstep(0.015, 0.985, warm), 0.3);
}

float4 PSMain(float4 pos : SV_POSITION, float2 uv : TEXCOORD0) : SV_TARGET {
    float2 suv = uv * uvScale + uvOfs;
    float3 c = texSrc.Sample(sampL, suv).rgb;

    // 降噪：把高频分成「真实细节」与「传感器噪声」，小幅差分归零后再重建，
    // 这是让画面「干净又锐」的关键（纯锐化会把噪点一起放大）
    float3 lo, hi;
    float  gx, gy;
    float3 lw = float3(0.299, 0.587, 0.114);
    float3 b3 = Blur3(suv, lo, hi, gx, gy);
    float3 d  = c - b3;
    float  mag = length(d);
    // denoise 是「降噪强度」：越大 → 阈值越高 → 越多的细碎差分被判定为噪声归零。
    // 旧版写成 (1-denoise) 是反的，滑杆往右拉反而更吵，与面板文案完全相反。
    float  t0 = 0.004 + saturate(denoise) * 0.045;
    float  coring = smoothstep(t0, t0 + 0.035, mag);  // 低于阈值视为噪声
    float3 detail = d * coring;

    // 亮度主导重建：视频绝大多数是 4:2:0，色度分辨率只有亮度的一半。
    // 直接把 RGB 差分整体加回去会把压缩色噪一起放大，边缘镶彩边、肤色发脏。
    // 这里让亮度分量吃满锐化，色度分量只保留 35%，观感更「干净而锐」。
    float dl = dot(detail, lw);
    detail = lw * dl + (detail - lw * dl) * 0.35;

    float sk = SkinMask(c) * saturate(skin * 1.5);
    float guard = 1.0;
    if (uiCorrect > 0.5) {
        float edgeD = min(min(uv.x, 1.0 - uv.x), min(uv.y, 1.0 - uv.y));
        guard = lerp(0.45, 1.0, smoothstep(0.0, 0.05, edgeD));
        guard *= lerp(0.55, 1.0, smoothstep(0.0, 0.07, 1.0 - uv.y));  // 字幕带
    }

    // 关键修复：总强度 intensity 只在最终 lerp 使用一次。
    // 旧版在 detail 增益里也乘了一次 amt，等于 amt²，把高频细节吃掉，
    // 剩下的是色调/风格曲线 —— 观感就变成「只是把颜色加强了」。
    // 叠层时每层还再衰减一次，层数越多反而越接近原图。
    float amt = saturate(intensity);
    float layerAtt = layerGain * guard * (1.0 - sk * 0.7);

    // 方向自适应：强方向边缘（斜线、细线）少加锐化，抑制阶梯状锯齿
    float aniso = abs(gx - gy) / max(gx + gy, 1e-4);
    layerAtt *= lerp(1.0, 0.78, aniso);

    // 对比度自适应（CAS 同类思路）：高对比边缘本身已经够锐，继续堆增益
    // 只会在两侧拉出白边/黑边；低对比的纹理区反而需要更多增益才能「显形」。
    // 这一项专门压住多层叠加时累积的过冲，同时保住细节提升量。
    float contrast = saturate((gx + gy) * 3.0);
    layerAtt *= lerp(1.0, 0.84, contrast);

    float3 sharp = c + detail * (0.70 + structure * 1.70) * layerAtt;

    // 过冲抑制（anti-ringing）：结果不得超出 3x3 邻域 min/max + 少量余量。
    // 这是消除白边/黑边光晕、避免「数字锐化味」的关键，也是 CAS/RCAS 的同类做法。
    float slack = 0.006 + amt * 0.018;
    sharp = clamp(sharp, lo - slack, hi + slack);

    // 局部对比：只作用在亮度上，避免色边；系数收敛，防止塑料感
    float3 base = Blur5(suv);
    float  lb = dot(base, lw);
    float  lc = dot(sharp, lw);
    float  lNew = lc + (lc - lb) * saturate(tone) * 0.30 * layerAtt;
    sharp += (lNew - lc);

    float3 toned = StyleCurve(sharp, style);
    float3 res = lerp(c, toned, amt);

    // 时域累积（仅首层）：按帧间差判定运动，静止区多累积 → 抑制闪烁与压缩噪声
    if (firstPass > 0.5 && temporal > 0.001) {
        float3 prev = texPrev.Sample(sampL, uv).rgb;
        float  diff = length(res - prev);
        float  motion = smoothstep(0.012, 0.085, diff);
        res = lerp(res, prev, saturate(temporal) * (1.0 - motion));
    }

    // 自动蒙版：只做轻微整体收敛（旧版 0.74 会把刚修回来的细节又砍掉四分之一）
    res = lerp(c, res, lerp(1.0, 0.90, saturate(maskAmt)));
    return float4(saturate(res), 1.0);
}
)";

// 呈现 pass：可选左右对比 + 线性放大到输出尺寸
static const char* kFinalPS = R"(
Texture2D<float4> texFinal : register(t0);
Texture2D<float4> texOrig  : register(t1);
SamplerState sampL : register(s0);
cbuffer CB : register(b0) {
    float4 A;  // compare, 保留, uvOfs.xy
    float4 B;  // uvScale.xy, 保留
};
#define compare  A.x
#define uvOfs2   A.zw
#define uvScale2 B.xy
float4 PSFinal(float4 pos : SV_POSITION, float2 uv : TEXCOORD0) : SV_TARGET {
    // 原图必须用与滤镜相同的裁剪坐标采样，否则播放器只占窗口一部分时左右分屏会错位
    float2 suv = uv * uvScale2 + uvOfs2;
    float3 f = texFinal.Sample(sampL, uv).rgb;
    if (compare > 0.5) {
        float3 o = texOrig.Sample(sampL, suv).rgb;
        f = (uv.x < 0.5) ? o : f;
        float mark = step(0.4985, uv.x) * step(uv.x, 0.5015);
        f = lerp(f, float3(0.92, 0.55, 0.98), mark * 0.85);
    }
    return float4(f, 1.0);
}
)";

// ---------------------------------------------------------------------------
// 工具
// ---------------------------------------------------------------------------
static std::wstring Utf8ToWide(const std::string& s) {
    if (s.empty()) return L"";
    int n = MultiByteToWideChar(CP_UTF8, 0, s.c_str(), -1, nullptr, 0);
    std::wstring w(n > 0 ? n - 1 : 0, L'\0');
    if (n > 1) MultiByteToWideChar(CP_UTF8, 0, s.c_str(), -1, &w[0], n);
    return w;
}

static ComPtr<ID3DBlob> CompileShader(const char* src, const char* entry, const char* target) {
    ComPtr<ID3DBlob> code, err;
    UINT flags = D3DCOMPILE_ENABLE_STRICTNESS | D3DCOMPILE_OPTIMIZATION_LEVEL3;
    HRESULT hr = D3DCompile(src, strlen(src), nullptr, nullptr, nullptr, entry, target, flags, 0, &code, &err);
    if (FAILED(hr)) {
        Log(L"着色器编译失败 %S：%S", entry, err ? (const char*)err->GetBufferPointer() : "?");
        return nullptr;
    }
    return code;
}

// ---------------------------------------------------------------------------
// 全局对象
// ---------------------------------------------------------------------------
static HWND  g_overlay = nullptr;
static bool  g_running = true;
// 首帧成功呈现前不显示窗口：否则未初始化的后缓冲会先给用户看一块纯黑矩形
static bool   g_overlayShown = false;
// 限帧：没有上限时 D3D11 立即上下文会被 GPU 队列反压阻塞，消息泵随之饥饿 → 系统判定「未响应」
static double g_lastFrameSec = 0.0;
// WGC 只在窗口内容发生变化时才给帧：静止页面长时间无帧是正常现象，不能据此重建会话，
// 否则会反复重建、画面反复闪黑。这里只在「一帧都没成功过」时才有限次自愈。
static int    g_noFrameCount = 0;
static bool   g_everGotFrame = false;
static int    g_rebuildTries = 0;
// 捕获尺寸变化（浏览器全屏、窗口缩放）时置位，由主循环统一重建会话
static bool   g_needRebuild = false;
static bool  g_dumpMode = false;
static std::wstring g_dumpPath;
static int   g_dumpFrames = 0;
static int   g_dumpWant = 12;

// ---------------------------------------------------------------------------
// v1.46 架构重构：捕获源从「WGC 窗口纹理」改为「屏幕合成画面」
//
// 实测结论（摄像头 + GDI 同刻对比确认）：Chromium 用硬件视频覆盖层
// (DirectComposition / MPO) 呈现 <video>，WGC 抓到的窗口纹理里根本没有视频层，
// 只有深色窗口背景 —— 滤镜把它输出成不透明窗口盖上去，就是用户看到的「一块黑」。
// 而 GDI BitBlt 抓屏幕拿到的是 DWM 最终合成结果（含视频层）；叠加窗口设了
// WDA_EXCLUDEFROMCAPTURE，会被系统从所有屏幕捕获中剔除，因此天然不会抓到
// 自己的输出，也不需要任何额外的防递归逻辑。
// ---------------------------------------------------------------------------
static bool   g_captureIsRect = true;   // true: g_texCap 已是裁剪后的视频矩形；false: 离线整图
static double g_lastSeqChangeSec = 0.0; // 后端心跳（共享内存 seq）最后变化时刻
static LONG   g_lastSeqSeen = -1;

static ComPtr<ID3D11Device>        g_dev;
static ComPtr<ID3D11DeviceContext> g_ctx;
static ComPtr<IDXGISwapChain1>     g_swap;
static ComPtr<ID3D11Texture2D>     g_backBuf;

static ComPtr<ID3D11VertexShader> g_vs;
static ComPtr<ID3D11PixelShader>  g_psFilter;
static ComPtr<ID3D11PixelShader>  g_psFinal;
static ComPtr<ID3D11SamplerState> g_samp;
static ComPtr<ID3D11Buffer>       g_cbFilter;
static ComPtr<ID3D11Buffer>       g_cbFinal;
static ComPtr<ID3D11RasterizerState> g_rs;
static ComPtr<ID3D11BlendState>   g_blend;

// WGC
static ComPtr<IDirect3DDevice>            g_winrtDev;
static ComPtr<IDirect3D11CaptureFramePool> g_pool;
static ComPtr<IGraphicsCaptureSession>    g_session;
static ComPtr<IGraphicsCaptureItem>       g_item;
static SIZE_T g_capW = 0, g_capH = 0;

// 滤镜资源
static ComPtr<ID3D11Texture2D> g_texA, g_texB, g_texHist, g_texOut;
static ComPtr<ID3D11ShaderResourceView> g_srvA, g_srvB, g_srvHist, g_srvOut;
static ComPtr<ID3D11RenderTargetView>   g_rtA, g_rtB;
static UINT g_intW = 0, g_intH = 0;
static UINT g_outW = 0, g_outH = 0;
static ComPtr<ID3D11ShaderResourceView> g_srvCap;
// 捕获帧的自有副本：WGC 纹理在 Close 后会被下一帧覆写，必须拷出来再用
static ComPtr<ID3D11Texture2D> g_texCap;
static ComPtr<ID3D11RenderTargetView>   g_rtOut;

struct CbFilter {
    float P0[4];  // texel.xy, uvOfs.xy
    float P1[4];  // uvScale.xy, intensity, structure
    float P2[4];  // tone, skin, temporal, maskAmt
    float P3[4];  // uiCorrect, style, firstPass, layerGain
    float P4[4];  // denoise, 保留
};
// 32 字节（2 个 float4），与 kFinalPS 的 cbuffer 完全一致；必须 16 字节整数倍
struct CbFinal {
    float compare, pad0;
    float uvOfs[2];
    float uvScale[2];
    float pad1[2];
};
static_assert(sizeof(CbFinal) == 32, "最终合成常量缓冲必须 16 字节对齐");

// 叠加窗口只在「确认渲染出有效帧」时可见；任何一步失败立刻隐藏，
// 露出下面原始视频 —— 绝不允许一块未初始化/错误的黑窗口盖住画面。
// 首帧成功后窗口保持常显（防递归靠 WDA_EXCLUDEFROMCAPTURE，不靠隐藏窗口）；
// quiet=true 用于每帧的常规「呈现前确保可见」，避免刷日志；
// 异常与退出路径仍用默认（带日志），便于诊断。
static void SetOverlayVisible(bool show, bool quiet = false) {
    if (!g_overlay) return;
    if (show) {
        if (!g_overlayShown) {
            ShowWindow(g_overlay, SW_SHOWNOACTIVATE);
            g_overlayShown = true;
            if (!quiet) Log(L"叠加窗口显示（已确认有效帧）");
        }
    } else {
        if (g_overlayShown) {
            ShowWindow(g_overlay, SW_HIDE);
            g_overlayShown = false;
            if (!quiet) Log(L"叠加窗口隐藏（无有效帧，露出原始视频）");
        }
    }
}

static void ApplyWindowRegion(const FilterState& st) {
    if (!g_overlay) return;
    // 扣掉悬浮面板：overlay 铺满视频矩形，但面板区域必须让位，否则面板被盖住点不到
    if (st.panel_w > 8 && st.panel_h > 8) {
        HRGN full = CreateRectRgn(0, 0, st.rect_w, st.rect_h);
        int px = st.panel_x - st.rect_x;
        int py = st.panel_y - st.rect_y;
        HRGN hole = CreateRectRgn(px - 2, py - 2, px + st.panel_w + 2, py + st.panel_h + 2);
        CombineRgn(full, full, hole, RGN_DIFF);
        DeleteObject(hole);
        SetWindowRgn(g_overlay, full, TRUE);   // 区域所有权移交系统
    } else {
        SetWindowRgn(g_overlay, nullptr, TRUE);
    }
}

static void UpdateOverlayGeometry(const FilterState& st, POINT clientOrigin) {
    if (!g_overlay) return;
    int x = clientOrigin.x + st.rect_x;
    int y = clientOrigin.y + st.rect_y;
    SetWindowPos(g_overlay, HWND_TOPMOST, x, y, (int)st.rect_w, (int)st.rect_h,
                 SWP_NOACTIVATE);   // 显隐统一由 SetOverlayVisible 控制
}

// ---------------------------------------------------------------------------
// 状态共享内存
// ---------------------------------------------------------------------------
static HANDLE g_shm = nullptr;
static FilterState* g_state = nullptr;
static LONG g_lastSeq = -1;

static bool OpenSharedState() {
    g_shm = OpenFileMappingW(FILE_MAP_READ | FILE_MAP_WRITE, FALSE, kShmName);
    if (!g_shm) {
        Log(L"未找到共享状态（后端尚未创建），稍后重试");
        return false;
    }
    g_state = static_cast<FilterState*>(MapViewOfFile(g_shm, FILE_MAP_READ | FILE_MAP_WRITE, 0, 0, sizeof(FilterState)));
    if (!g_state) { CloseHandle(g_shm); g_shm = nullptr; return false; }
    return true;
}

static bool ReadState(FilterState& out) {
    if (!g_state) return false;
    for (int i = 0; i < 200; ++i) {
        LONG s1 = g_state->seq;
        if (s1 & 1) { Sleep(0); continue; }
        out = *g_state;
        if (g_state->seq == s1) { g_lastSeq = s1; return true; }
        Sleep(0);
    }
    out = *g_state;
    return true;
}

// ---------------------------------------------------------------------------
// D3D11 初始化
// ---------------------------------------------------------------------------
static bool InitDevice() {
    UINT flags = D3D11_CREATE_DEVICE_BGRA_SUPPORT;
    D3D_FEATURE_LEVEL want[] = { D3D_FEATURE_LEVEL_11_1, D3D_FEATURE_LEVEL_11_0 };
    D3D_FEATURE_LEVEL got{};
    HRESULT hr = D3D11CreateDevice(nullptr, D3D_DRIVER_TYPE_HARDWARE, nullptr, flags,
                                   want, 2, D3D11_SDK_VERSION, &g_dev, &got, &g_ctx);
    if (FAILED(hr)) {
        Log(L"D3D11 硬件设备创建失败 hr=0x%08X", hr);
        return false;
    }
    Log(L"D3D11 设备就绪 featureLevel=0x%X", got);
    return true;
}

static bool InitPipelines() {
    auto vs = CompileShader(kFullscreenVS, "VSMain", "vs_5_0");
    auto ps1 = CompileShader(kFilterPS, "PSMain", "ps_5_0");
    auto ps2 = CompileShader(kFinalPS, "PSFinal", "ps_5_0");
    if (!vs || !ps1 || !ps2) { Log(L"着色器对象为空"); return false; }
    HRESULT h{};
    h = g_dev->CreateVertexShader(vs->GetBufferPointer(), vs->GetBufferSize(), nullptr, &g_vs);
    if (FAILED(h)) { Log(L"CreateVertexShader hr=0x%08X", h); return false; }
    h = g_dev->CreatePixelShader(ps1->GetBufferPointer(), ps1->GetBufferSize(), nullptr, &g_psFilter);
    if (FAILED(h)) { Log(L"CreatePixelShader(filter) hr=0x%08X", h); return false; }
    h = g_dev->CreatePixelShader(ps2->GetBufferPointer(), ps2->GetBufferSize(), nullptr, &g_psFinal);
    if (FAILED(h)) { Log(L"CreatePixelShader(final) hr=0x%08X", h); return false; }

    D3D11_SAMPLER_DESC sd{};
    sd.Filter = D3D11_FILTER_MIN_MAG_MIP_LINEAR;
    sd.AddressU = sd.AddressV = sd.AddressW = D3D11_TEXTURE_ADDRESS_CLAMP;
    sd.MaxLOD = D3D11_FLOAT32_MAX;
    if (FAILED(h = g_dev->CreateSamplerState(&sd, &g_samp))) { Log(L"CreateSamplerState hr=0x%08X", h); return false; }

    D3D11_BUFFER_DESC bd{};
    bd.Usage = D3D11_USAGE_DEFAULT;
    bd.BindFlags = D3D11_BIND_CONSTANT_BUFFER;
    bd.ByteWidth = sizeof(CbFilter);
    if (FAILED(h = g_dev->CreateBuffer(&bd, nullptr, &g_cbFilter))) { Log(L"CreateBuffer(filter) hr=0x%08X", h); return false; }
    bd.ByteWidth = sizeof(CbFinal);
    if (FAILED(h = g_dev->CreateBuffer(&bd, nullptr, &g_cbFinal))) { Log(L"CreateBuffer(final) hr=0x%08X", h); return false; }

    D3D11_RASTERIZER_DESC rd{};
    rd.FillMode = D3D11_FILL_SOLID;
    rd.CullMode = D3D11_CULL_NONE;
    rd.DepthClipEnable = TRUE;
    if (FAILED(h = g_dev->CreateRasterizerState(&rd, &g_rs))) { Log(L"CreateRasterizerState hr=0x%08X", h); return false; }

    D3D11_BLEND_DESC bld{};
    bld.RenderTarget[0].BlendEnable = FALSE;
    bld.RenderTarget[0].RenderTargetWriteMask = D3D11_COLOR_WRITE_ENABLE_ALL;
    if (FAILED(h = g_dev->CreateBlendState(&bld, &g_blend))) { Log(L"CreateBlendState hr=0x%08X", h); return false; }
    return true;
}

static bool EnsureTargets(UINT outW, UINT outH, UINT intW, UINT intH) {
    if (outW == g_outW && outH == g_outH && intW == g_intW && intH == g_intH && g_texOut) return true;
    g_outW = outW; g_outH = outH; g_intW = intW; g_intH = intH;

    auto makeTex = [&](UINT w, UINT h, ComPtr<ID3D11Texture2D>& tex, ComPtr<ID3D11ShaderResourceView>& srv,
                       ComPtr<ID3D11RenderTargetView>* rtv) -> bool {
        D3D11_TEXTURE2D_DESC d{};
        d.Width = w; d.Height = h; d.MipLevels = 1; d.ArraySize = 1;
        d.Format = DXGI_FORMAT_R8G8B8A8_UNORM;
        d.SampleDesc.Count = 1;
        d.Usage = D3D11_USAGE_DEFAULT;
        d.BindFlags = D3D11_BIND_SHADER_RESOURCE | (rtv ? D3D11_BIND_RENDER_TARGET : 0);
        if (FAILED(g_dev->CreateTexture2D(&d, nullptr, &tex))) return false;
        if (FAILED(g_dev->CreateShaderResourceView(tex.Get(), nullptr, &srv))) return false;
        if (rtv) {
            if (FAILED(g_dev->CreateRenderTargetView(tex.Get(), nullptr, rtv->ReleaseAndGetAddressOf()))) return false;
        }
        return true;
    };

    g_srvA.Reset(); g_srvB.Reset(); g_srvHist.Reset(); g_srvOut.Reset();
    g_rtA.Reset(); g_rtB.Reset(); g_rtOut.Reset();
    g_texA.Reset(); g_texB.Reset(); g_texHist.Reset(); g_texOut.Reset();

    if (!makeTex(intW, intH, g_texA, g_srvA, &g_rtA)) return false;
    if (!makeTex(intW, intH, g_texB, g_srvB, &g_rtB)) return false;
    if (!makeTex(intW, intH, g_texHist, g_srvHist, nullptr)) return false;
    if (!makeTex(outW, outH, g_texOut, g_srvOut, &g_rtOut)) return false;

    // 历史纹理清零，避免首帧伪影
    ComPtr<ID3D11Texture2D> zero;
    D3D11_TEXTURE2D_DESC zd{};
    g_texHist->GetDesc(&zd);
    zd.BindFlags = D3D11_BIND_SHADER_RESOURCE;
    zd.Usage = D3D11_USAGE_STAGING;
    zd.CPUAccessFlags = D3D11_CPU_ACCESS_WRITE;
    if (SUCCEEDED(g_dev->CreateTexture2D(&zd, nullptr, &zero))) {
        std::vector<BYTE> buf((size_t)zd.Width * zd.Height * 4, 0);
        g_ctx->UpdateSubresource(zero.Get(), 0, nullptr, buf.data(), zd.Width * 4, 0);
        g_ctx->CopyResource(g_texHist.Get(), zero.Get());
    }
    return true;
}

// ---------------------------------------------------------------------------
// WGC
// ---------------------------------------------------------------------------
// 优先按标题标记匹配（页面写入的「应用名 · 实例ID」，与启动方式无关）；
// 标题还没就绪时退回按进程号匹配。只接受可见的 Chromium 顶层窗口。
static HWND FindTargetWindow(DWORD pid, const wchar_t* titleMarker) {
    struct Ctx {
        DWORD pid;
        const wchar_t* marker;
        HWND bestTitle;
        long titleArea;
        HWND bestPid;
        long pidArea;
    } ctx{ pid, titleMarker, nullptr, 0, nullptr, 0 };

    EnumWindows([](HWND hwnd, LPARAM lp) -> BOOL {
        Ctx* c = reinterpret_cast<Ctx*>(lp);
        if (!IsWindowVisible(hwnd)) return TRUE;
        RECT rc{};
        if (!GetClientRect(hwnd, &rc)) return TRUE;
        long area = (rc.right - rc.left) * (rc.bottom - rc.top);
        if (area <= 0) return TRUE;
        wchar_t cls[128]{};
        GetClassNameW(hwnd, cls, 128);
        if (!wcsstr(cls, L"Chrome_WidgetWin")) return TRUE;

        wchar_t title[256]{};
        GetWindowTextW(hwnd, title, 256);
        if (c->marker && c->marker[0] && wcsstr(title, c->marker)) {
            if (area > c->titleArea) { c->titleArea = area; c->bestTitle = hwnd; }
            return TRUE;
        }
        DWORD wpid = 0;
        GetWindowThreadProcessId(hwnd, &wpid);
        if (c->pid && wpid == c->pid) {
            if (area > c->pidArea) { c->pidArea = area; c->bestPid = hwnd; }
        }
        return TRUE;
    }, reinterpret_cast<LPARAM>(&ctx));

    return ctx.bestTitle ? ctx.bestTitle : ctx.bestPid;
}

static bool InitCapture(HWND target) {
    ComPtr<IDXGIDevice> dxgiDev;
    if (FAILED(g_dev.As(&dxgiDev))) return false;
    ComPtr<IInspectable> insp;
    if (FAILED(CreateDirect3D11DeviceFromDXGIDevice(dxgiDev.Get(), &insp))) return false;
    if (FAILED(insp.As(&g_winrtDev))) return false;

    const wchar_t* kItemCls = L"Windows.Graphics.Capture.GraphicsCaptureItem";
    HSTRING hcls{};
    if (FAILED(WindowsCreateString(kItemCls, (UINT32)wcslen(kItemCls), &hcls))) return false;
    ComPtr<IGraphicsCaptureItemInterop> interop;
    HRESULT hr = RoGetActivationFactory(hcls, __uuidof(IGraphicsCaptureItemInterop),
                                        reinterpret_cast<void**>(interop.GetAddressOf()));
    WindowsDeleteString(hcls);
    if (FAILED(hr)) { Log(L"GraphicsCaptureItem 工厂获取失败 hr=0x%08X", hr); return false; }

    hr = interop->CreateForWindow(target, __uuidof(IGraphicsCaptureItem),
                                  reinterpret_cast<void**>(g_item.GetAddressOf()));
    if (FAILED(hr)) { Log(L"CreateForWindow 失败 hr=0x%08X（可能被系统禁止捕获）", hr); return false; }

    SizeInt32 size{};
    g_item->get_Size(&size);
    g_capW = size.Width; g_capH = size.Height;
    if (!g_capW || !g_capH) { Log(L"捕获尺寸为 0"); return false; }

    const wchar_t* kPoolCls = L"Windows.Graphics.Capture.Direct3D11CaptureFramePool";
    HSTRING hpool{};
    WindowsCreateString(kPoolCls, (UINT32)wcslen(kPoolCls), &hpool);
    ComPtr<IDirect3D11CaptureFramePoolStatics2> statics2;
    hr = RoGetActivationFactory(hpool, __uuidof(IDirect3D11CaptureFramePoolStatics2),
                                reinterpret_cast<void**>(statics2.GetAddressOf()));
    WindowsDeleteString(hpool);
    if (FAILED(hr) || !statics2) { Log(L"FramePool 工厂获取失败 hr=0x%08X", hr); return false; }

    // FreeThreaded 版本不需要 DispatcherQueue，适合纯 Win32 循环
    hr = statics2->CreateFreeThreaded(g_winrtDev.Get(), DirectXPixelFormat_B8G8R8A8UIntNormalized,
                                      2, size, &g_pool);
    if (FAILED(hr)) { Log(L"CreateFreeThreaded 失败 hr=0x%08X", hr); return false; }

    hr = g_pool->CreateCaptureSession(g_item.Get(), &g_session);
    if (FAILED(hr)) { Log(L"CreateCaptureSession 失败 hr=0x%08X", hr); return false; }

    // 不捕获鼠标指针（否则叠加层里会出现两个光标）
    ComPtr<IGraphicsCaptureSession2> s2;
    if (SUCCEEDED(g_session.As(&s2))) s2->put_IsCursorCaptureEnabled(FALSE);
    // 去掉黄色捕获边框（Win11 22H2+，旧系统忽略）
    ComPtr<IGraphicsCaptureSession3> s3;
    if (SUCCEEDED(g_session.As(&s3))) s3->put_IsBorderRequired(FALSE);

    hr = g_session->StartCapture();
    if (FAILED(hr)) { Log(L"StartCapture 失败 hr=0x%08X", hr); return false; }
    Log(L"WGC 捕获已启动 %zux%zu（含边框排除）", g_capW, g_capH);
    return true;
}

// 取一帧；返回 false 表示暂无新帧
// WinRT IClosable：IDirect3D11CaptureFrame 的 Close 不在自身接口上，而在 IClosable。
// 不释放帧会让帧池（BufferCount=2）迅速耗尽，之后永久拿不到新帧。
MIDL_INTERFACE("30d5a829-7fa4-4026-83bb-d75bae4ea99e")
GscdIClosable : public IInspectable {
    virtual HRESULT STDMETHODCALLTYPE Close() = 0;
};

// session / frame pool / frame 三者的 Close 都在 IClosable 上，统一走这里
static void CloseClosable(IUnknown* obj) {
    if (!obj) return;
    const GUID kIID = { 0x30d5a829, 0x7fa4, 0x4026,
                        { 0x83, 0xbb, 0xd7, 0x5b, 0xae, 0x4e, 0xa9, 0x9e } };
    ComPtr<GscdIClosable> c;
    if (SUCCEEDED(obj->QueryInterface(kIID, reinterpret_cast<void**>(c.GetAddressOf())))) c->Close();
}

static void CloseCaptureFrame(IDirect3D11CaptureFrame* frame) { CloseClosable(frame); }

// 离线模式：把任意图片（jpg/png/bmp，WIC 解码）当作"一帧捕获"灌进 g_texCap。
// 这样调画质时不用开播放器、不用窗口，可以批量跑参数并导出对照图。
static bool LoadImageAsCapture(const std::wstring& path) {
    ComPtr<IWICImagingFactory> factory;
    if (FAILED(CoCreateInstance(CLSID_WICImagingFactory, nullptr, CLSCTX_INPROC_SERVER,
                                IID_PPV_ARGS(&factory)))) {
        Log(L"WIC 工厂创建失败");
        return false;
    }
    ComPtr<IWICBitmapDecoder> decoder;
    if (FAILED(factory->CreateDecoderFromFilename(path.c_str(), nullptr, GENERIC_READ,
                                                  WICDecodeMetadataCacheOnLoad, &decoder))) {
        Log(L"图片解码失败：%s", path.c_str());
        return false;
    }
    ComPtr<IWICBitmapFrameDecode> frame;
    if (FAILED(decoder->GetFrame(0, &frame))) return false;
    ComPtr<IWICFormatConverter> conv;
    if (FAILED(factory->CreateFormatConverter(&conv))) return false;
    if (FAILED(conv->Initialize(frame.Get(), GUID_WICPixelFormat32bppBGRA,
                                WICBitmapDitherTypeNone, nullptr, 0.0,
                                WICBitmapPaletteTypeCustom))) return false;

    UINT w = 0, h = 0;
    conv->GetSize(&w, &h);
    if (!w || !h) return false;
    std::vector<BYTE> buf((size_t)w * h * 4);
    if (FAILED(conv->CopyPixels(nullptr, w * 4, (UINT)buf.size(), buf.data()))) return false;

    D3D11_TEXTURE2D_DESC td{};
    td.Width = w; td.Height = h; td.MipLevels = 1; td.ArraySize = 1;
    td.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
    td.SampleDesc.Count = 1;
    td.Usage = D3D11_USAGE_DEFAULT;
    td.BindFlags = D3D11_BIND_SHADER_RESOURCE;
    D3D11_SUBRESOURCE_DATA srd{ buf.data(), w * 4, 0 };
    if (FAILED(g_dev->CreateTexture2D(&td, &srd, g_texCap.GetAddressOf()))) return false;
    if (FAILED(g_dev->CreateShaderResourceView(g_texCap.Get(), nullptr,
                                               g_srvCap.GetAddressOf()))) return false;
    g_capW = w; g_capH = h;
    Log(L"离线输入已加载 %zux%zu：%s", g_capW, g_capH, path.c_str());
    return true;
}

// 彻底释放捕获会话。尺寸变化或无帧超时时重建，比在活跃会话上调 Recreate 更安全
// （Recreate 在部分驱动/系统版本上会卡住调用线程，进而拖死消息泵）
static void ResetCapture() {
    g_srvCap.Reset();
    g_texCap.Reset();
    if (g_session) { CloseClosable(g_session.Get()); g_session.Reset(); }
    if (g_pool) { CloseClosable(g_pool.Get()); g_pool.Reset(); }
    g_item.Reset();
    g_capW = g_capH = 0;
}

// 取一帧到 g_texCap；返回 false 表示暂无新帧。
// 关键：IDirect3D11CaptureFrame 必须显式 Close，否则帧池（BufferCount=2）会被耗尽，
// 之后 TryGetNextFrame 永久失败 —— 表现为叠加窗口定格/纯黑，并让调用线程长时间卡住。
static bool GrabFrame() {
    ComPtr<IDirect3D11CaptureFrame> frame;
    if (!g_pool || FAILED(g_pool->TryGetNextFrame(&frame)) || !frame) return false;

    SizeInt32 sz{};
    frame->get_ContentSize(&sz);
    if ((SIZE_T)sz.Width != g_capW || (SIZE_T)sz.Height != g_capH) {
        // 尺寸变了：交给主循环重建会话。这里持有 frame 时不能关闭 frame pool
        g_needRebuild = true;
        CloseCaptureFrame(frame.Get());
        return false;
    }
    ComPtr<IDirect3DSurface> surface;
    if (FAILED(frame->get_Surface(&surface)) || !surface) { CloseCaptureFrame(frame.Get()); return false; }
    ComPtr<IDirect3DDxgiInterfaceAccess> access;
    if (FAILED(surface.As(&access))) { CloseCaptureFrame(frame.Get()); return false; }
    ComPtr<ID3D11Texture2D> tex;
    if (FAILED(access->GetInterface(__uuidof(ID3D11Texture2D),
                                    reinterpret_cast<void**>(tex.GetAddressOf())))) {
        CloseCaptureFrame(frame.Get());
        return false;
    }

    // 捕获纹理归 WGC 所有，Close 后内容随时会被覆写：先拷到自己的纹理再 Close，
    // 否则画面会撕裂或整块变黑
    D3D11_TEXTURE2D_DESC d{};
    tex->GetDesc(&d);
    if (!g_texCap || !g_srvCap) {
        D3D11_TEXTURE2D_DESC cd = d;
        cd.Usage = D3D11_USAGE_DEFAULT;
        cd.BindFlags = D3D11_BIND_SHADER_RESOURCE;
        cd.CPUAccessFlags = 0;
        cd.MiscFlags = 0;
        cd.MipLevels = 1;
        cd.ArraySize = 1;
        if (FAILED(g_dev->CreateTexture2D(&cd, nullptr, g_texCap.GetAddressOf()))) {
            CloseCaptureFrame(frame.Get());
            return false;
        }
        if (FAILED(g_dev->CreateShaderResourceView(g_texCap.Get(), nullptr,
                                                   g_srvCap.GetAddressOf()))) {
            g_texCap.Reset();
            CloseCaptureFrame(frame.Get());
            return false;
        }
    }
    g_ctx->CopyResource(g_texCap.Get(), tex.Get());
    CloseCaptureFrame(frame.Get());
    return true;
}

// ---------------------------------------------------------------------------
// v1.46 屏幕合成捕获（在线主路径）
//
// 抓的是 DWM 合成后的桌面矩形，因此一定包含 Chromium 的硬件视频层。
// 叠加窗口的 WDA_EXCLUDEFROMCAPTURE 让系统把该窗口从屏幕捕获中剔除，
// 所以这里拿到的是「未经滤镜的原始画面」，不会递归、不会越处理越黑。
// ---------------------------------------------------------------------------
static bool GrabScreenFrame(const FilterState& st, POINT origin) {
    const int w = st.rect_w, h = st.rect_h;
    if (w < 16 || h < 16) return false;
    // rect 是相对播放器客户区的物理像素；origin 是客户区左上角的屏幕坐标
    const int sx = origin.x + st.rect_x;
    const int sy = origin.y + st.rect_y;

    HDC screen = GetDC(nullptr);
    if (!screen) return false;
    HDC mem = CreateCompatibleDC(screen);
    HBITMAP bmp = CreateCompatibleBitmap(screen, w, h);
    if (!mem || !bmp) {
        if (mem) DeleteDC(mem);
        if (bmp) DeleteObject(bmp);
        ReleaseDC(nullptr, screen);
        return false;
    }
    HGDIOBJ old = SelectObject(mem, bmp);
    // 只用 SRCCOPY：与实测验证过的屏幕截图一致。不加 CAPTUREBLT 可避免把
    // WDA_EXCLUDEFROMCAPTURE 已排除的叠加窗口重新带入捕获内容（防止递归）。
    BOOL ok = BitBlt(mem, 0, 0, w, h, screen, sx, sy, SRCCOPY);
    SelectObject(mem, old);

    std::vector<BYTE> buf;
    bool got = false;
    if (ok) {
        buf.resize((size_t)w * h * 4);
        BITMAPINFOHEADER bi{};
        bi.biSize = sizeof(bi);
        bi.biWidth = w;
        bi.biHeight = -(LONG)h;          // 负值 = 自上而下，与纹理行序一致
        bi.biPlanes = 1;
        bi.biBitCount = 32;
        bi.biCompression = BI_RGB;
        got = GetDIBits(mem, bmp, 0, (UINT)h, buf.data(),
                        reinterpret_cast<BITMAPINFO*>(&bi), DIB_RGB_COLORS) != 0;
    }
    DeleteObject(bmp);
    DeleteDC(mem);
    ReleaseDC(nullptr, screen);
    if (!got) return false;

    // 像素健全性检查：抽样亮度均值/方差。近乎纯黑/纯色说明捕获异常
    // （窗口最小化、显示器关闭、抓到未初始化表面），此时绝不把黑块盖到视频上。
    double sum = 0.0, sum2 = 0.0;
    int n = 0;
    for (int y = 0; y < h; y += 16) {
        for (int x = 0; x < w; x += 16) {
            const BYTE* p = buf.data() + ((size_t)y * w + x) * 4;  // BGRA
            double lum = (0.114 * p[0] + 0.587 * p[1] + 0.299 * p[2]) / 255.0;
            sum += lum; sum2 += lum * lum; ++n;
        }
    }
    if (n > 0) {
        double mean = sum / n;
        double var = sum2 / n - mean * mean;
        if (var < 0.00003 && mean < 0.045) {
            // 节流输出：全屏切换时可能连着几帧纯黑，逐帧写日志会刷屏
            static int badLogTick = 0;
            if ((badLogTick++ % 60) == 0) {
                Log(L"捕获画面异常（均值 %.3f 方差 %.5f）", mean, var);
            }
            return false;
        }
    }

    // 尺寸变化时重建自有纹理（首次或窗口缩放）
    if ((int)g_capW != w || (int)g_capH != h || !g_texCap || !g_srvCap) {
        g_srvCap.Reset();
        g_texCap.Reset();
        D3D11_TEXTURE2D_DESC td{};
        td.Width = (UINT)w; td.Height = (UINT)h;
        td.MipLevels = 1; td.ArraySize = 1;
        td.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
        td.SampleDesc.Count = 1;
        td.Usage = D3D11_USAGE_DEFAULT;
        td.BindFlags = D3D11_BIND_SHADER_RESOURCE;
        if (FAILED(g_dev->CreateTexture2D(&td, nullptr, g_texCap.GetAddressOf()))) return false;
        if (FAILED(g_dev->CreateShaderResourceView(g_texCap.Get(), nullptr,
                                                   g_srvCap.GetAddressOf()))) {
            g_texCap.Reset();
            return false;
        }
        g_capW = (SIZE_T)w; g_capH = (SIZE_T)h;
        Log(L"屏幕捕获纹理就绪 %dx%d", w, h);
    }
    g_ctx->UpdateSubresource(g_texCap.Get(), 0, nullptr, buf.data(), (UINT)w * 4, 0);
    g_captureIsRect = true;
    return true;
}

// ---------------------------------------------------------------------------
// BMP 导出（自检用）
// ---------------------------------------------------------------------------
static bool SaveTextureBmp(ID3D11Texture2D* tex, const std::wstring& path) {
    D3D11_TEXTURE2D_DESC d{};
    tex->GetDesc(&d);
    D3D11_TEXTURE2D_DESC sd = d;
    sd.Usage = D3D11_USAGE_STAGING;
    sd.BindFlags = 0;
    sd.CPUAccessFlags = D3D11_CPU_ACCESS_READ;
    sd.MiscFlags = 0;
    ComPtr<ID3D11Texture2D> staging;
    if (FAILED(g_dev->CreateTexture2D(&sd, nullptr, &staging))) return false;
    g_ctx->CopyResource(staging.Get(), tex);
    D3D11_MAPPED_SUBRESOURCE m{};
    if (FAILED(g_ctx->Map(staging.Get(), 0, D3D11_MAP_READ, 0, &m))) return false;

    const UINT w = d.Width, h = d.Height;
    BITMAPFILEHEADER fh{};
    BITMAPINFOHEADER ih{};
    fh.bfType = 0x4D42;
    fh.bfOffBits = sizeof(fh) + sizeof(ih);
    fh.bfSize = fh.bfOffBits + w * h * 4;
    ih.biSize = sizeof(ih);
    ih.biWidth = (LONG)w;
    ih.biHeight = (LONG)h;      // 正值 = 自下而上
    ih.biPlanes = 1;
    ih.biBitCount = 32;
    ih.biCompression = BI_RGB;
    ih.biSizeImage = w * h * 4;

    FILE* f = nullptr;
    _wfopen_s(&f, path.c_str(), L"wb");
    if (!f) { g_ctx->Unmap(staging.Get(), 0); return false; }
    fwrite(&fh, sizeof(fh), 1, f);
    fwrite(&ih, sizeof(ih), 1, f);
    const BYTE* base = static_cast<const BYTE*>(m.pData);
    for (int y = (int)h - 1; y >= 0; --y) fwrite(base + (size_t)y * m.RowPitch, 1, w * 4, f);
    fclose(f);
    g_ctx->Unmap(staging.Get(), 0);
    return true;
}

// 在线诊断：在 filter 目录放一个 dump.flag 文件，下一帧成功呈现后导出
// 「实际捕获到的源帧」与「滤镜输出帧」各一张 BMP，随后删除 flag。
// 用于区分「抓到的就是黑的」和「抓到了但渲染成黑的」，不依赖命令行参数，
// 也不需要重启服务（后端用固定参数启动本进程）。
static void MaybeDumpOnline(ID3D11Texture2D* back) {
    FILE* f = nullptr;
    if (_wfopen_s(&f, L"dump.flag", L"rb") != 0 || !f) return;
    fclose(f);
    // 每放一次 flag 导出一次，方便同一进程内反复对比不同参数/层数，不用重启。
    if (g_texCap) Log(L"在线诊断：导出捕获帧 %s",
                      SaveTextureBmp(g_texCap.Get(), L"online_cap.bmp") ? L"成功" : L"失败");
    // 逐层中间纹理：区分「第一层就没画出来」与「后续 ping-pong 把画面弄黑」。
    if (g_texA) Log(L"在线诊断：导出中间A %s",
                    SaveTextureBmp(g_texA.Get(), L"online_a.bmp") ? L"成功" : L"失败");
    if (g_texB) Log(L"在线诊断：导出中间B %s",
                    SaveTextureBmp(g_texB.Get(), L"online_b.bmp") ? L"成功" : L"失败");
    if (g_texHist) Log(L"在线诊断：导出时域历史 %s",
                       SaveTextureBmp(g_texHist.Get(), L"online_hist.bmp") ? L"成功" : L"失败");
    // 在线最终 pass 已直接画入 back buffer，它才是真正呈现给用户的内容
    if (back) Log(L"在线诊断：导出实际呈现帧 %s",
                  SaveTextureBmp(back, L"online_out.bmp") ? L"成功" : L"失败");
    _wunlink(L"dump.flag");
}

// ---------------------------------------------------------------------------
// 渲染一帧
// ---------------------------------------------------------------------------
static bool RenderFrame(const FilterState& st, bool haveNewFrame, POINT clientOrigin) {
    if (!st.rect_w || !st.rect_h) return false;

    UINT outW = (UINT)st.rect_w, outH = (UINT)st.rect_h;
    int pct = st.resolution_percent < 40 ? 40 : (st.resolution_percent > 100 ? 100 : st.resolution_percent);
    UINT intW = std::max<UINT>(2, (UINT)((ULONGLONG)outW * pct / 100));
    UINT intH = std::max<UINT>(2, (UINT)((ULONGLONG)outH * pct / 100));
    if (!EnsureTargets(outW, outH, intW, intH)) { Log(L"目标纹理创建失败"); return false; }

    // 交换链尺寸跟随矩形
    if (g_swap) {
        DXGI_SWAP_CHAIN_DESC1 d{};
        g_swap->GetDesc1(&d);
        if (d.Width != outW || d.Height != outH) {
            g_ctx->OMSetRenderTargets(0, nullptr, nullptr);
            g_backBuf.Reset();
            if (FAILED(g_swap->ResizeBuffers(0, outW, outH, DXGI_FORMAT_UNKNOWN, 0))) {
                Log(L"交换链 Resize 失败");
                return false;
            }
        }
    }

    ID3D11ShaderResourceView* capSrv = g_srvCap.Get();
    if (!capSrv) return false;

    g_ctx->IASetInputLayout(nullptr);
    g_ctx->IASetPrimitiveTopology(D3D11_PRIMITIVE_TOPOLOGY_TRIANGLELIST);
    g_ctx->VSSetShader(g_vs.Get(), nullptr, 0);
    g_ctx->PSSetSamplers(0, 1, g_samp.GetAddressOf());
    g_ctx->RSSetState(g_rs.Get());
    g_ctx->OMSetBlendState(g_blend.Get(), nullptr, 0xFFFFFFFF);
    D3D11_VIEWPORT vp{ 0, 0, (float)intW, (float)intH, 0, 1 };
    g_ctx->RSSetViewports(1, &vp);

    CbFilter cb{};
    // P0/P1（texel、uvOfs、uvScale）逐层不同，在下面的循环里按源纹理赋值。
    cb.P1[2] = st.intensity;
    cb.P1[3] = st.structure;
    cb.P2[0] = st.tone;
    cb.P2[1] = st.skin;
    cb.P2[2] = st.temporal;
    cb.P2[3] = st.mask;
    cb.P3[0] = st.ui_correct;
    cb.P3[1] = (float)st.style;
    cb.P4[0] = st.denoise;

    // 第 0 层采样的是「整张捕获图」的一个矩形子区（视频区），必须用裁剪坐标：
    //   suv = uv·cropScale + cropOfs，核步长 = cropScale / intW（换算到捕获图 uv）。
    // 第 1 层起采样的是「已经裁好的中间纹理」(intW×intH)，若继续套裁剪坐标，
    // 就会把中间纹理的左上 cropScale 部分再拉伸一次 —— 每叠一层画面放大 1/cropScale
    // 倍、右下角被切掉，叠层越多越糊越偏。这是叠层功能失效的根因。
    // 在线模式：g_texCap 已经是「屏幕上的视频矩形」，与输出 1:1，无需再裁剪。
    // 这同时根治了历史叠层 bug —— 每层采样坐标完全一致，5 层叠加只会逐层增强，
    // 不会再把画面一层层放大、切掉右下角。
    // 离线模式（--input 整图 + --rect）：保留原裁剪语义，用于画质自检。
    const float cropScaleX = g_captureIsRect ? 1.0f : outW / (float)g_capW;
    const float cropScaleY = g_captureIsRect ? 1.0f : outH / (float)g_capH;
    const float cropOfsX   = g_captureIsRect ? 0.0f : st.rect_x / (float)g_capW;
    const float cropOfsY   = g_captureIsRect ? 0.0f : st.rect_y / (float)g_capH;
    const float texelCapX = cropScaleX / (float)intW;   // 一个中间像素 = 一个源像素
    const float texelCapY = cropScaleY / (float)intH;
    const float texelIntX = 1.0f / (float)intW;
    const float texelIntY = 1.0f / (float)intH;

    int layers = st.layers < 1 ? 1 : (st.layers > 5 ? 5 : st.layers);
    ComPtr<ID3D11ShaderResourceView> src = g_srvCap;
    bool first = true;

    g_ctx->PSSetConstantBuffers(0, 1, g_cbFilter.GetAddressOf());
    g_ctx->PSSetShader(g_psFilter.Get(), nullptr, 0);

    for (int i = 0; i < layers; ++i) {
        ID3D11RenderTargetView* rtv = (i % 2 == 0) ? g_rtA.Get() : g_rtB.Get();
        g_ctx->OMSetRenderTargets(1, &rtv, nullptr);
        ID3D11ShaderResourceView* srvs[2] = { src.Get(), g_srvHist.Get() };
        g_ctx->PSSetShaderResources(0, 2, srvs);
        cb.P3[2] = first ? 1.0f : 0.0f;
        cb.P3[3] = st.layer_val[i] > 0.01f ? st.layer_val[i] : 1.0f;
        if (first) {
            cb.P0[0] = texelCapX;  cb.P0[1] = texelCapY;
            cb.P0[2] = cropOfsX;   cb.P0[3] = cropOfsY;
            cb.P1[0] = cropScaleX; cb.P1[1] = cropScaleY;
        } else {
            cb.P0[0] = texelIntX;  cb.P0[1] = texelIntY;
            cb.P0[2] = 0.0f;       cb.P0[3] = 0.0f;
            cb.P1[0] = 1.0f;       cb.P1[1] = 1.0f;
        }
        g_ctx->UpdateSubresource(g_cbFilter.Get(), 0, nullptr, &cb, 0, 0);
        g_ctx->Draw(3, 0);
        src = (i % 2 == 0) ? g_srvA : g_srvB;
        first = false;
    }

    // 更新时域历史
    ID3D11Texture2D* lastTex = (layers % 2 == 1) ? g_texA.Get() : g_texB.Get();
    g_ctx->CopyResource(g_texHist.Get(), lastTex);

    // 呈现 pass。在线模式【直接把最终画面画进交换链 back buffer】，不再
    // CopyResource(g_texOut → back)：实测 FLIP_DISCARD 下该拷贝会静默失败，
    // back buffer 保持全黑，置顶窗口于是显示为一块黑 —— 正是用户长期看到的
    // 「DLSS5 一开就一片黑」。离线 --dump 仍画到 g_texOut 以导出 BMP 自检。
    vp.Width = (float)outW; vp.Height = (float)outH;
    g_ctx->RSSetViewports(1, &vp);
    g_ctx->PSSetShader(g_psFinal.Get(), nullptr, 0);
    CbFinal cbf{};
    cbf.compare = st.compare;
    // 与第 0 层使用完全相同的采样坐标：在线为 1:1，离线按 --rect 裁剪
    cbf.uvOfs[0] = cropOfsX;
    cbf.uvOfs[1] = cropOfsY;
    cbf.uvScale[0] = cropScaleX;
    cbf.uvScale[1] = cropScaleY;
    g_ctx->UpdateSubresource(g_cbFinal.Get(), 0, nullptr, &cbf, 0, 0);
    g_ctx->PSSetConstantBuffers(0, 1, g_cbFinal.GetAddressOf());
    ID3D11ShaderResourceView* finSrv[2] = { src.Get(), g_srvCap.Get() };

    // 【关键修复 · 滤镜输出全黑的真因】绑定顺序必须是
    //   「解绑 PS SRV → 切换 OM RTV → 重新绑定 PS SRV」。
    // 滤镜链最后一次 Draw 把 g_texA/g_texB 设成了 OM 的渲染目标，而 src 恰好
    // 就是这张纹理的 SRV。若先把 finSrv[0] 绑到 t0，D3D11 运行时会判定
    // 「同一纹理同时为 RenderTarget 和 ShaderResource」而自动把 t0 解绑为
    // NULL，texFinal.Sample() 返回 0 —— 最终画面全黑（compare 模式下表现成
    // 「左半原图正常、右半纯黑」）。中间纹理导出却是正常彩色的，所以这个
    // bug 一直被误判成 Present 到隐藏窗口 / CopyResource 到 FLIP_DISCARD 失败。
    ID3D11ShaderResourceView* nullSrv[2] = { nullptr, nullptr };
    g_ctx->PSSetShaderResources(0, 2, nullSrv);

    ComPtr<ID3D11Texture2D> back;
    ComPtr<ID3D11RenderTargetView> backRtv;
    ID3D11RenderTargetView* finalRtv = g_rtOut.Get();
    if (!g_dumpMode) {
        if (!g_swap) return false;
        // 每帧重新 GetBuffer：FLIP_DISCARD 下 Present 后 back buffer 会轮换，
        // 缓存旧指针会把内容画到已经换走的 buffer 上。
        if (FAILED(g_swap->GetBuffer(0, __uuidof(ID3D11Texture2D),
                                     reinterpret_cast<void**>(back.GetAddressOf())))) return false;
        if (FAILED(g_dev->CreateRenderTargetView(back.Get(), nullptr,
                                                 backRtv.GetAddressOf()))) return false;
        finalRtv = backRtv.Get();
    }
    g_ctx->OMSetRenderTargets(1, &finalRtv, nullptr);
    g_ctx->PSSetShaderResources(0, 2, finSrv);
    g_ctx->Draw(3, 0);

    if (g_dumpMode) {
        static ULONGLONG t0 = GetTickCount64();
        ++g_dumpFrames;
        if (g_dumpFrames >= g_dumpWant || (GetTickCount64() - t0) > 4000) {
            // 读回前彻底解绑管线：NumViews 必须为 0，传 1 + 空指针是无效调用，
            // g_texOut 仍挂在 OM 上时 CopyResource 会静默失败，导出成全黑 BMP。
            g_ctx->OMSetRenderTargets(0, nullptr, nullptr);
            g_ctx->Flush();
            ID3D11ShaderResourceView* nullSrv[2] = { nullptr, nullptr };
            g_ctx->PSSetShaderResources(0, 2, nullSrv);
            if (SaveTextureBmp(g_texOut.Get(), g_dumpPath)) Log(L"已导出滤镜帧：%s（共渲染 %d 次）", g_dumpPath.c_str(), g_dumpFrames);
            else Log(L"导出滤镜帧失败");
            g_running = false;
        }
        return true;
    }

    // 先显示窗口再 Present：Present 到隐藏窗口会丢弃内容。
    // quiet 静默：这里是每帧的常规切换，不刷日志。
    SetOverlayVisible(true, true);
    MaybeDumpOnline(back.Get());
    // 同步 Present：DO_NOT_WAIT 在 GPU 繁忙时返回 WAS_STILL_DRAWING，代码跳过本帧，
    // 长时间不提交就会定格成黑。已有 62fps 限帧与前置消息泵，同步提交不会挂死。
    HRESULT ph = g_swap->Present(0, 0);
    if (FAILED(ph)) { g_backBuf.Reset(); return false; }   // 交换链/设备失效，交给上层重建
    return true;
}

// ---------------------------------------------------------------------------
// 窗口
// ---------------------------------------------------------------------------
static LRESULT CALLBACK OverlayProc(HWND h, UINT m, WPARAM w, LPARAM l) {
    if (m == WM_DESTROY) { g_running = false; return 0; }
    return DefWindowProcW(h, m, w, l);
}

static bool CreateOverlay(int w, int h) {
    WNDCLASSEXW wc{};
    wc.cbSize = sizeof(wc);
    wc.lpfnWndProc = OverlayProc;
    wc.hInstance = GetModuleHandleW(nullptr);
    wc.lpszClassName = L"GSCD_DLSS5_FILTER_OVERLAY";
    RegisterClassExW(&wc);

    g_overlay = CreateWindowExW(
        WS_EX_TOPMOST | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW,
        wc.lpszClassName, L"GSCD DLSS5 Filter",
        WS_POPUP, 0, 0, w, h, nullptr, nullptr, wc.hInstance, nullptr);
    if (!g_overlay) { Log(L"叠加窗口创建失败"); return false; }

    // 防递归：把叠加窗口从所有「屏幕捕获 API」中排除，于是 BitBlt 抓到的是
    // 未经滤镜的原始视频；而 WDA_EXCLUDEFROMCAPTURE 的语义是「仅对捕获不可见，
    // 显示器上正常可见」（DRM 视频防录屏同理），人眼/摄像头仍看得到滤镜画面。
    //
    // 【历史误判纠正】此前把「窗口显示纯黑」错误归因给 WDA，改成每帧
    // 「隐藏窗口→抓屏→显示窗口」，结果窗口几乎没机会把 Present 的内容合成到
    // 屏幕上，摄像头拍到的永远是隐藏瞬间露出的原始视频 —— 这才是用户指出的
    // 「开与关一模一样、根本没有渲染效果」的根因。黑块其实是旧版
    // 「Present 到隐藏窗口 + CopyResource 到 FLIP_DISCARD 失败」造成的。
    if (!SetWindowDisplayAffinity(g_overlay, WDA_EXCLUDEFROMCAPTURE)) {
        Log(L"WDA_EXCLUDEFROMCAPTURE 设置失败（旧系统），捕获可能递归，注意画质");
    }
    // 先不显示：等第一帧真正呈现成功后再 ShowWindow（见 RenderFrame 末尾），
    // 否则用户会先看到一块未初始化的纯黑矩形
    DXGI_SWAP_CHAIN_DESC1 sd{};
    sd.Width = w; sd.Height = h;
    sd.Format = DXGI_FORMAT_B8G8R8A8_UNORM;
    sd.SampleDesc.Count = 1;
    sd.BufferUsage = DXGI_USAGE_RENDER_TARGET_OUTPUT;
    sd.BufferCount = 2;
    sd.SwapEffect = DXGI_SWAP_EFFECT_FLIP_DISCARD;
    sd.Scaling = DXGI_SCALING_STRETCH;
    sd.AlphaMode = DXGI_ALPHA_MODE_IGNORE;

    ComPtr<IDXGIDevice> dxgiDev;
    ComPtr<IDXGIAdapter> adapter;
    ComPtr<IDXGIFactory2> factory;
    g_dev.As(&dxgiDev);
    dxgiDev->GetAdapter(&adapter);
    adapter->GetParent(__uuidof(IDXGIFactory2), reinterpret_cast<void**>(factory.GetAddressOf()));
    HRESULT hr = factory->CreateSwapChainForHwnd(g_dev.Get(), g_overlay, &sd, nullptr, nullptr, &g_swap);
    if (FAILED(hr)) { Log(L"交换链创建失败 hr=0x%08X", hr); return false; }
    // 禁止 Alt+Enter 自动全屏，避免抢走用户状态
    factory->MakeWindowAssociation(g_overlay, DXGI_MWA_NO_ALT_ENTER);
    // 背压由 Present(DO_NOT_WAIT) 的「画不完就跳过」提供，这里不再设置最大帧延迟
    Log(L"叠加窗口就绪 %dx%d（首帧呈现后才显示）", w, h);
    return true;
}

// ---------------------------------------------------------------------------
int wmain(int argc, wchar_t** argv) {
    // 进程 DPI 感知：ClientToScreen / BitBlt 必须使用物理像素，
    // 否则高 DPI 下捕获区域与叠加窗口会错位，画面偏移或露出黑边
    SetProcessDPIAware();
    LogInit();
    Log(L"===== gscd_filter 启动 =====");
    // 离线调参模式（--input= 图片）：不捕获窗口、不建叠加窗口，只跑一遍滤镜并导出
    std::wstring inputPath, outPath;
    // 离线模式默认值与面板（plugin.json / _default_filter_state）保持一致
    float pInt = 0.72f, pStr = 0.55f, pTone = 0.30f, pSkin = 0.50f, pDen = 0.35f;
    int pLayers = 2, pCompare = 0, pUi = 1, pStyle = 0;
    // --rect=x,y,w,h：模拟真实场景「视频区只是窗口的一部分」。
    // 只占一部分时 uvScale≠1，滤镜的采样步长与核宽都会随之改变，
    // 不模拟这一点就无法复现「窗口模式偏软、全屏才正常」这类问题。
    int pRectX = -1, pRectY = 0, pRectW = 0, pRectH = 0;
    for (int i = 1; i < argc; ++i) {
        std::wstring a = argv[i];
        auto val = [&](size_t off) { return a.substr(off); };
        if (a.rfind(L"--dump=", 0) == 0) { g_dumpMode = true; g_dumpPath = val(7); }
        else if (a.rfind(L"--dump-frames=", 0) == 0) { g_dumpWant = _wtoi(a.c_str() + 14); }
        else if (a.rfind(L"--input=", 0) == 0) inputPath = val(8);
        else if (a.rfind(L"--out=", 0) == 0) outPath = val(6);
        else if (a.rfind(L"--intensity=", 0) == 0) pInt = (float)_wtof(a.c_str() + 12);
        else if (a.rfind(L"--structure=", 0) == 0) pStr = (float)_wtof(a.c_str() + 12);
        else if (a.rfind(L"--tone=", 0) == 0) pTone = (float)_wtof(a.c_str() + 7);
        else if (a.rfind(L"--skin=", 0) == 0) pSkin = (float)_wtof(a.c_str() + 7);
        else if (a.rfind(L"--denoise=", 0) == 0) pDen = (float)_wtof(a.c_str() + 10);
        else if (a.rfind(L"--layers=", 0) == 0) pLayers = _wtoi(a.c_str() + 9);
        else if (a.rfind(L"--compare=", 0) == 0) pCompare = _wtoi(a.c_str() + 10);
        else if (a.rfind(L"--ui=", 0) == 0) pUi = _wtoi(a.c_str() + 5);
        else if (a.rfind(L"--style=", 0) == 0) pStyle = _wtoi(a.c_str() + 8);
        else if (a.rfind(L"--rect=", 0) == 0) {
            swscanf_s(a.c_str() + 7, L"%d,%d,%d,%d", &pRectX, &pRectY, &pRectW, &pRectH);
        }
    }

    HRESULT hrCo = RoInitialize(RO_INIT_MULTITHREADED);
    if (FAILED(hrCo)) CoInitializeEx(nullptr, COINIT_MULTITHREADED);

    if (!InitDevice() || !InitPipelines()) { Log(L"初始化失败"); return 2; }

    // ---- 离线调参：一张图进，一张图出，不碰窗口与捕获 ----
    if (!inputPath.empty()) {
        if (!LoadImageAsCapture(inputPath)) { Log(L"离线输入加载失败"); return 6; }
        if (outPath.empty()) outPath = inputPath + L".filtered.bmp";
        FilterState st{};
        st.rect_x = 0; st.rect_y = 0;
        st.rect_w = (LONG)g_capW; st.rect_h = (LONG)g_capH;
        if (pRectX >= 0 && pRectW > 8 && pRectH > 8) {
            st.rect_x = pRectX; st.rect_y = pRectY;
            st.rect_w = pRectW; st.rect_h = pRectH;
        }
        if ((SIZE_T)st.rect_w > g_capW) st.rect_w = (LONG)g_capW;
        if ((SIZE_T)st.rect_h > g_capH) st.rect_h = (LONG)g_capH;
        st.panel_w = 0; st.panel_h = 0;
        st.style = pStyle;
        st.layers = pLayers;
        st.resolution_percent = 100;
        st.intensity = pInt;
        st.structure = pStr;
        st.tone = pTone;
        st.skin = pSkin;
        st.temporal = 0.0f;          // 单帧输入：必须关时域，否则会叠加空的上一帧而变暗
        st.mask = 0.0f;
        st.ui_correct = (float)pUi;
        st.compare = (float)pCompare;
        st.low_latency = 0.0f;
        st.denoise = pDen;
        for (int i = 0; i < 5; ++i) st.layer_val[i] = 1.0f - i * 0.18f;
        g_dumpMode = true;
        g_dumpPath = outPath;
        g_dumpWant = 1;
        Log(L"离线渲染 intensity=%.2f structure=%.2f tone=%.2f skin=%.2f denoise=%.2f ui=%d layers=%d compare=%d",
            st.intensity, st.structure, st.tone, st.skin, st.denoise, pUi, pLayers, pCompare);
        g_captureIsRect = false;   // 离线是整图输入，按 --rect 裁剪
        RenderFrame(st, true, POINT{ 0, 0 });
        Log(L"离线渲染完成 → %s", outPath.c_str());
        return 0;
    }

    // 等待后端创建共享内存
    for (int i = 0; i < 100 && !g_state; ++i) { if (!OpenSharedState()) Sleep(100); }
    if (!g_state) { Log(L"共享状态不可用，退出"); return 3; }

    FilterState st{};
    HWND target = nullptr;
    bool overlayReady = false;

    // 帧率上限约 60fps。不限帧时 D3D11 立即上下文会被 GPU 队列反压阻塞，
    // 主线程回不到消息泵，系统 5 秒后就把窗口标成「未响应」
    const double kMinInterval = 1.0 / 62.0;
    // 后端每 400ms 推进一次共享内存 seq；停滞超过 1.8 秒判定主进程已退出。
    // 这是「关掉程序后黑色区域一直留在屏幕上」的根治手段：即使父进程崩溃、
    // 共享内存握手失效，滤镜进程也会在 2 秒内自己销毁窗口并退出。
    const double kHeartbeatTimeout = 1.8;

    // 瞬时黑帧容错状态：见主循环里 GrabScreenFrame 失败分支的说明
    int  g_badFrames = 0;
    bool g_hasGoodFrame = false;

    while (g_running) {
        // 消息泵放在循环最前面：任何一次渲染耗时都不会再延误窗口消息
        MSG msg{};
        while (PeekMessageW(&msg, nullptr, 0, 0, PM_REMOVE)) {
            if (msg.message == WM_QUIT) { g_running = false; break; }
            TranslateMessage(&msg);
            DispatchMessageW(&msg);
        }
        if (!g_running) break;

        if (!ReadState(st)) { Sleep(50); continue; }
        if (st.exit_flag) { Log(L"收到退出指令，退出"); break; }

        // 心跳：主进程存活时 seq 持续递增；主进程一退出 seq 就停滞。
        // 无论滤镜开着还是关着都要检查，否则软关闭期间会一直挂着不退出。
        if (st.seq != g_lastSeqSeen) {
            g_lastSeqSeen = st.seq;
            g_lastSeqChangeSec = NowSec();
        }
        if (g_lastSeqChangeSec > 0.0 && NowSec() - g_lastSeqChangeSec > kHeartbeatTimeout) {
            Log(L"心跳超时（主进程已退出），自动清除叠加窗口并退出");
            break;
        }

        // 软开关：F6 关闭时不结束进程，只隐藏叠加窗口并低频等待。
        // 这样开关滤镜无需反复 CreateProcess（既快，也避开部分环境对
        // 后台服务反复派生子进程的限制）；主进程退出仍由心跳负责收尾。
        if (!st.active) {
            SetOverlayVisible(false, true);
            Sleep(50);
            continue;
        }

        // 定位播放器窗口：只需要它的客户区原点，把页面上报的 rect 换算成屏幕坐标
        if (!target || !IsWindow(target)) {
            if (target) { Log(L"目标窗口已失效，重新定位"); target = nullptr; }
            target = FindTargetWindow((DWORD)st.target_pid, st.title);
            if (!target) { SetOverlayVisible(false); Sleep(200); continue; }
            Log(L"命中播放器窗口 hwnd=0x%p pid=%ld title=%s", target, st.target_pid, st.title);
        }

        if (!overlayReady && st.rect_w > 16 && st.rect_h > 16) {
            if (!CreateOverlay((int)st.rect_w, (int)st.rect_h)) return 5;
            overlayReady = true;
        }
        if (!overlayReady) { Sleep(20); continue; }

        // 客户区原点（每次刷新：窗口移动 / 全屏切换都能跟上）
        POINT origin{ 0, 0 };
        if (!ClientToScreen(target, &origin)) origin = POINT{ 0, 0 };
        static POINT lastOrigin{ -1, -1 };
        static RECT lastRect{};
        RECT want{ st.rect_x, st.rect_y, st.rect_x + st.rect_w, st.rect_y + st.rect_h };
        if (origin.x != lastOrigin.x || origin.y != lastOrigin.y || memcmp(&want, &lastRect, sizeof(RECT)) != 0) {
            UpdateOverlayGeometry(st, origin);
            ApplyWindowRegion(st);
            lastOrigin = origin;
            lastRect = want;
        }

        if (NowSec() - g_lastFrameSec < kMinInterval) { Sleep(1); continue; }
        g_lastFrameSec = NowSec();

        // WDA_EXCLUDEFROMCAPTURE 已让屏幕捕获自动排除叠加窗口，直接抓屏即可，
        // 无需（也绝不能）每帧隐藏窗口：隐藏会让 Present 的画面来不及被 DWM
        // 合成，用户看到的就一直是原始视频，滤镜等于没开。
        //
        // 【瞬时黑帧容错】进入/退出全屏、视频切场景、解码器重建时，屏幕合成
        // 会有 1–3 帧是纯黑。若一检测到异常就隐藏叠加窗口，摄像头/肉眼会看到
        // 明显的「闪一下黑」。因此已有过有效帧时先沿用上一帧画面继续显示，
        // 只有连续失败超过 ~1.2 秒才认定捕获真的失效（窗口最小化 / 显示器休眠 /
        // 目标窗口跑到了别的屏幕），此时才隐藏、露出原始视频。
        if (!GrabScreenFrame(st, origin)) {
            ++g_badFrames;
            if (!g_hasGoodFrame || g_badFrames > 72) {
                if (g_hasGoodFrame) Log(L"捕获连续失败 %d 帧，隐藏叠加窗口", g_badFrames);
                SetOverlayVisible(false);
            }
            Sleep(8);
            continue;
        }
        if (g_badFrames) { g_badFrames = 0; }
        g_hasGoodFrame = true;
        // 渲染失败同样立刻隐藏窗口，露出原始视频，绝不显示黑块
        if (!RenderFrame(st, true, origin)) {
            SetOverlayVisible(false);
        }
    }

    ResetCapture();
    if (g_overlay) { DestroyWindow(g_overlay); g_overlay = nullptr; }
    Log(L"===== gscd_filter 退出 =====");
    if (g_log) fclose(g_log);
    RoUninitialize();
    return 0;
}
