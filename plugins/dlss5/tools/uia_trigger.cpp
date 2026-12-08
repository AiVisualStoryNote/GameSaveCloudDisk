// ============================================================================
// uia_trigger.cpp —— Magpie 无界面触发器（DLSS5 插件私有工具）
//
// 背景（逆向结论，勿轻易改回鼠标点击 / 隐藏窗口）：
//   * Magpie Experimental 0.6.10 没有任何命令行参数，profiles 里也不存在
//     autoScale / trigger / launch 之类的自动触发字段，写进去会被当未知键丢弃。
//   * SW_HIDE 主窗口后 UIA 树只剩 6 个系统节点，IUIAutomationInvokePattern
//     完全失效；WS_EX_LAYERED 透明化、SetWindowRgn 裁剪、PostMessage 到 XAML
//     子窗三种「隐形点击」方案实测全部会破坏 WinUI 输入桥，点击不触发。
//   * 唯一可行解：主窗口保持 WS_VISIBLE，但用 SetWindowPos 移到屏幕外
//     （例如 -3200,-3200）。此时 WinUI 内容照常渲染、UIA 树完整保留 117 个
//     节点（IsOffscreen 仍为 FALSE），InvokePattern::Invoke 可以正常点击按钮。
//
// 本工具做的事：在 Magpie 主窗口的 UIA 后代里，找到「延时启用」分组后的
// 第一个 Button（其内联 TextBlock 为「开始」，左侧那个 = 全屏模式），调用
// Invoke() 触发 3 秒延时缩放。若检测到进度环 /「取消」按钮，说明倒计时
// 已在进行，返回 ALREADY_RUNNING 而不是误点「取消」。
//
// 用法：
//   uia_trigger.exe <hwnd_hex> probe    只探测，不点击
//   uia_trigger.exe <hwnd_hex> start    探测并点击
// 输出（stdout，UTF-8，单行）：
//   READY / OK / ALREADY_RUNNING / ERROR:xxx
// 退出码：0 成功，非 0 失败。
// ============================================================================
#include <windows.h>
#include <UIAutomation.h>
#include <stdio.h>
#include <stdarg.h>
#include <string>

static void Out(const wchar_t *fmt, ...) {
    wchar_t buf[1024];
    va_list ap;
    va_start(ap, fmt);
    _vsnwprintf_s(buf, _countof(buf), _TRUNCATE, fmt, ap);
    va_end(ap);
    int n = WideCharToMultiByte(CP_UTF8, 0, buf, -1, nullptr, 0, nullptr, nullptr);
    std::string s(n > 0 ? n : 0, '\0');
    if (n > 0) WideCharToMultiByte(CP_UTF8, 0, buf, -1, &s[0], n, nullptr, nullptr);
    fwrite(s.c_str(), 1, s.size() ? s.size() - 1 : 0, stdout);
    fputc('\n', stdout);
    fflush(stdout);
}

static std::wstring GetStr(IUIAutomationElement *e, PROPERTYID id) {
    VARIANT v;
    VariantInit(&v);
    std::wstring out;
    if (SUCCEEDED(e->GetCurrentPropertyValue(id, &v))) {
        if (v.vt == VT_BSTR && v.bstrVal) out = v.bstrVal;
    }
    VariantClear(&v);
    return out;
}

static std::wstring NameOf(IUIAutomationElement *e) {
    return GetStr(e, UIA_NamePropertyId);
}

// 一次扫描：返回 1=找到可点的开始按钮并已点击（或 probe 下就绪），
//           0=UIA 树尚未构建好，需要重试，-1=倒计时进行中，-2=Invoke 失败
static int Scan(IUIAutomation *au, HWND hwnd, bool doInvoke,
                IUIAutomationElement *&outBtn, HRESULT &outHr) {
    IUIAutomationElement *root = nullptr;
    if (FAILED(au->ElementFromHandle(hwnd, &root)) || !root) return 0;
    IUIAutomationCondition *cond = nullptr;
    au->CreateTrueCondition(&cond);
    IUIAutomationElementArray *arr = nullptr;
    HRESULT hr = root->FindAll(TreeScope_Descendants, cond, &arr);
    if (cond) cond->Release();
    root->Release();
    if (FAILED(hr) || !arr) return 0;

    int count = 0;
    arr->get_Length(&count);
    if (count < 20) { arr->Release(); return 0; }   // XAML 还没加载完

    bool running = false, seenDelay = false, seenStartText = false;
    IUIAutomationElement *chosen = nullptr;
    for (int i = 0; i < count; ++i) {
        IUIAutomationElement *e = nullptr;
        if (FAILED(arr->GetElement(i, &e)) || !e) continue;
        std::wstring nm = NameOf(e);
        CONTROLTYPEID ct = 0;
        e->get_CurrentControlType(&ct);

        // 倒计时中：进度环(50012) 或「取消」文字/按钮
        if (ct == 50012 || nm == L"取消" || nm == L"Cancel") running = true;
        if (nm.find(L"延时启用") != std::wstring::npos ||
            nm.find(L"Delayed") != std::wstring::npos) seenDelay = true;

        // 「延时启用」分组之后的第一个 Button 就是左侧「↗ 开始」（全屏模式）。
        // 额外校验紧跟其后的 TextBlock 是「开始」，避免误点其它按钮。
        if (!chosen && seenDelay && ct == UIA_ButtonControlTypeId) {
            IUIAutomationElement *nxt = nullptr;
            if (SUCCEEDED(arr->GetElement(i + 1, &nxt)) && nxt) {
                CONTROLTYPEID nct = 0;
                nxt->get_CurrentControlType(&nct);
                std::wstring nnm = NameOf(nxt);
                if (nct == UIA_TextControlTypeId &&
                    (nnm.find(L"开始") != std::wstring::npos || nnm.find(L"Start") != std::wstring::npos)) {
                    seenStartText = true;
                    chosen = e;
                    chosen->AddRef();
                }
                nxt->Release();
            }
        }
        e->Release();
    }
    arr->Release();

    if (running) return -1;
    if (!chosen || !seenStartText) return 0;
    outBtn = chosen;
    if (!doInvoke) return 1;   // probe：就绪

    IUnknown *pat = nullptr;
    hr = chosen->GetCurrentPattern(UIA_InvokePatternId, &pat);
    if (FAILED(hr) || !pat) { outHr = hr; return -2; }
    IUIAutomationInvokePattern *inv = nullptr;
    pat->QueryInterface(__uuidof(IUIAutomationInvokePattern), (void **)&inv);
    if (!inv) { pat->Release(); outHr = E_NOINTERFACE; return -2; }
    hr = inv->Invoke();
    outHr = hr;
    inv->Release();
    pat->Release();
    return SUCCEEDED(hr) ? 1 : -2;
}

int wmain(int argc, wchar_t **argv) {
    if (argc < 3) { Out(L"ERROR:usage"); return 2; }
    HWND hwnd = (HWND)(ULONG_PTR)wcstoull(argv[1], nullptr, 0);
    std::wstring mode = argv[2];
    bool doInvoke = (mode == L"start");
    if (!IsWindow(hwnd)) { Out(L"ERROR:bad_hwnd"); return 3; }

    HRESULT hr = CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED);
    if (FAILED(hr) && hr != RPC_E_CHANGED_MODE) { Out(L"ERROR:coinit %08X", (unsigned)hr); return 4; }
    IUIAutomation *au = nullptr;
    hr = CoCreateInstance(__uuidof(CUIAutomation), nullptr, CLSCTX_INPROC_SERVER,
                          __uuidof(IUIAutomation), (void **)&au);
    if (FAILED(hr) || !au) { Out(L"ERROR:uia_init %08X", (unsigned)hr); CoUninitialize(); return 4; }

    // start 模式：冷启动后 XAML 树需要几百毫秒，最多重试 8 秒。
    // probe 模式：Python 侧自己以 20ms 高频轮询并持续 park，这里只扫一次，
    // 否则两边重试会互相拖长，还会不断拉起新进程。
    int maxAttempts = doInvoke ? 40 : 1;
    int rc = 0;
    for (int attempt = 0; attempt < maxAttempts; ++attempt) {
        IUIAutomationElement *btn = nullptr;
        HRESULT ihr = S_OK;
        rc = Scan(au, hwnd, doInvoke, btn, ihr);
        if (btn) btn->Release();
        if (rc == -1) { Out(L"ALREADY_RUNNING"); break; }
        if (rc == -2) { Out(L"ERROR:invoke %08X", (unsigned)ihr); break; }
        if (rc == 1) { Out(doInvoke ? L"OK" : L"READY"); break; }
        Sleep(200);
    }
    if (rc == 0) Out(L"ERROR:timeout_start_button");

    au->Release();
    CoUninitialize();
    return rc == 1 ? 0 : 1;
}
