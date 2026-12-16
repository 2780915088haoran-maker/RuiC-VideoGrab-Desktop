// Windows x64. Keep the WebView2 pump on the creating STA. Python owns
// the application lock, the loopback server and all application data.
#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#define UNICODE
#define _UNICODE
#define _WIN32_WINNT 0x0A00
#include <windows.h>
#include <dwmapi.h>
#include <shellapi.h>
#include <commdlg.h>
#include <wrl.h>
#include <string>
#include <utility>
#include <vector>
#include <memory>
#include <mutex>
#include <WebView2.h>
#include <WebView2EnvironmentOptions.h>

using Microsoft::WRL::Callback;
using Microsoft::WRL::ComPtr;
using std::wstring;

namespace {
using Notify = int(WINAPI*)(HWND, int, LPCWSTR);
using Factory = decltype(&CreateCoreWebView2EnvironmentWithOptions);
constexpr UINT Deliver = WM_APP + 82, Launch = WM_APP + 83;
constexpr UINT_PTR BootTimer = 71;
enum Event {
    Created = 1,
    Message = 2,
    CheckClose = 3,
    Loaded = 4,
    External = 5
};
struct Text {
    LPWSTR ptr = nullptr;
    ~Text() { CoTaskMemFree(ptr); }
};
struct Browser;
using Weak = std::weak_ptr<Browser>;
std::mutex queueLock;
std::vector<std::pair<int, wstring>> replies;
HWND current = nullptr;
constexpr wchar_t className[] = L"RuiC.VideoGrab.Desktop.1";

void setDark(HWND window, bool dark) {
    BOOL enabled = dark;
    if (FAILED(DwmSetWindowAttribute(window, 20, &enabled, sizeof enabled)))
        DwmSetWindowAttribute(window, 19, &enabled, sizeof enabled);
}

struct Browser : std::enable_shared_from_this<Browser> {
    HWND window = nullptr;
    HBRUSH background = nullptr;
    HANDLE process = nullptr;
    COLORREF color;
    int width, height;
    Notify notify;
    wstring address, bridge;
    ComPtr<ICoreWebView2Controller> controller;
    ComPtr<ICoreWebView2> view;
    bool running = false, closing = false, visible = false;
    HRESULT error = S_OK;

    Browser(LPCWSTR url, LPCWSTR code, Notify listener, COLORREF bg, int w, int h)
        : color(bg), width(w), height(h), notify(listener), address(url), bridge(code) {}
    ~Browser() {
        if (process)
            CloseHandle(process);
        if (background)
            DeleteObject(background);
    }
    void end(HRESULT hr) {
        if (closing)
            return;
        closing = true;
        error = hr;
        running = false;
    }
    void resize() {
        if (controller && !IsIconic(window)) {
            RECT bounds{};
            if (GetClientRect(window, &bounds))
                controller->put_Bounds(bounds);
        }
    }
    void requestClose() {
        if (closing)
            return;
        int busy = notify(window, CheckClose, L"");
        if (busy < 0)
            return;
        if (busy) {
            LPCWSTR prompt =
                busy == 2
                    ? L"退出会停止直播录制，保存已录片段并暂停下载。重新打开后将继续自动监控。确定退出吗？"
                    : L"退出会停止解析，并保存未完成的下载。下次打开可点击“继续全部”；能否断点续传取决于服务"
                      L"器支持。确定退出吗？";
            if (MessageBoxW(window, prompt, L"退出视频下载器", MB_YESNO | MB_ICONQUESTION) != IDYES)
                return;
        }
        end(S_OK);
    }
    void deliver() {
        std::vector<std::pair<int, wstring>> items;
        {
            std::lock_guard<std::mutex> guard(queueLock);
            items.swap(replies);
        }
        for (auto& item : items) {
            if (closing)
                break;
            if (item.first == 1)
                end(S_OK);
            else if (item.first == 2)
                setDark(window, item.second == L"1");
            else if (view)
                view->PostWebMessageAsJson(item.second.c_str());
        }
    }
    LRESULT handle(UINT msg, WPARAM wp, LPARAM lp) {
        switch (msg) {
        case WM_GETMINMAXINFO: {
            auto sizing = reinterpret_cast<MINMAXINFO*>(lp);
            int dpi = GetDpiForWindow(window);
            sizing->ptMinTrackSize = {MulDiv(width, dpi, 96), MulDiv(height, dpi, 96)};
            return 0;
        }
        case WM_DPICHANGED: {
            auto r = reinterpret_cast<RECT*>(lp);
            SetWindowPos(window, nullptr, r->left, r->top, r->right - r->left, r->bottom - r->top,
                         SWP_NOZORDER | SWP_NOACTIVATE);
            return 0;
        }
        case WM_SIZE:
            if (controller)
                controller->put_IsVisible(wp != SIZE_MINIMIZED);
            resize();
            return 0;
        case WM_MOVE:
            if (controller)
                controller->NotifyParentWindowPositionChanged();
            break;
        case WM_SETFOCUS:
            if (controller && visible)
                controller->MoveFocus(COREWEBVIEW2_MOVE_FOCUS_REASON_PROGRAMMATIC);
            return 0;
        case WM_CLOSE:
            requestClose();
            return 0;
        case WM_TIMER:
            if (wp == BootTimer && !visible)
                end(HRESULT_FROM_WIN32(ERROR_TIMEOUT));
            return 0;
        case WM_DESTROY:
            end(S_OK);
            return 0;
        case Deliver:
            deliver();
            return 0;
        case Launch:
            if (view && !closing) {
                HRESULT hr = view->Navigate(address.c_str());
                if (FAILED(hr))
                    end(hr);
            }
            return 0;
        }
        return DefWindowProcW(window, msg, wp, lp);
    }
    static LRESULT CALLBACK proc(HWND hwnd, UINT msg, WPARAM wp, LPARAM lp) {
        auto self = reinterpret_cast<Browser*>(GetWindowLongPtrW(hwnd, GWLP_USERDATA));
        if (msg == WM_NCCREATE) {
            self = static_cast<Browser*>(reinterpret_cast<CREATESTRUCTW*>(lp)->lpCreateParams);
            self->window = hwnd;
            SetWindowLongPtrW(hwnd, GWLP_USERDATA, reinterpret_cast<LONG_PTR>(self));
        }
        if (!self)
            return DefWindowProcW(hwnd, msg, wp, lp);
        if (msg == WM_NCDESTROY)
            SetWindowLongPtrW(hwnd, GWLP_USERDATA, 0);
        return self->handle(msg, wp, lp);
    }

    HRESULT setup(ICoreWebView2Controller* host) {
        controller = host;
        controller->put_IsVisible(!IsIconic(window));
        resize();
        ComPtr<ICoreWebView2Controller2> themed;
        if (SUCCEEDED(controller.As(&themed)))
            themed->put_DefaultBackgroundColor({255, GetRValue(color), GetGValue(color), GetBValue(color)});
        HRESULT hr = controller->get_CoreWebView2(&view);
        if (FAILED(hr) || !view)
            return FAILED(hr) ? hr : E_FAIL;
        UINT32 pid = 0;
        if (SUCCEEDED(view->get_BrowserProcessId(&pid)) && pid)
            process = OpenProcess(SYNCHRONIZE, FALSE, pid);
        ComPtr<ICoreWebView2Settings> settings;
        if (FAILED(view->get_Settings(&settings)))
            return E_FAIL;
        settings->put_IsStatusBarEnabled(FALSE);
        settings->put_AreDefaultContextMenusEnabled(FALSE);
        settings->put_AreDevToolsEnabled(FALSE);
        settings->put_AreHostObjectsAllowed(FALSE);
        settings->put_IsWebMessageEnabled(TRUE);
        ComPtr<ICoreWebView2Settings3> keys;
        if (SUCCEEDED(settings.As(&keys)))
            keys->put_AreBrowserAcceleratorKeysEnabled(FALSE);
        ComPtr<ICoreWebView2Settings6> gestures;
        if (SUCCEEDED(settings.As(&gestures)))
            gestures->put_IsSwipeNavigationEnabled(FALSE);

        Weak weak = shared_from_this();
        EventRegistrationToken token{};
        // Only the bundled, top-level document is entitled to a desktop bridge.
        // Foreign navigation never inherits a privileged host or native object.
        hr = view->add_NavigationStarting(
            Callback<ICoreWebView2NavigationStartingEventHandler>(
                [weak](ICoreWebView2*, ICoreWebView2NavigationStartingEventArgs* args) -> HRESULT {
                    auto host = weak.lock();
                    Text uri;
                    if (!host || FAILED(args->get_Uri(&uri.ptr)) || !uri.ptr || host->address != uri.ptr)
                        args->put_Cancel(TRUE);
                    return S_OK;
                })
                .Get(),
            &token);
        if (FAILED(hr))
            return hr;
        hr = view->add_NewWindowRequested(
            Callback<ICoreWebView2NewWindowRequestedEventHandler>(
                [weak](ICoreWebView2*, ICoreWebView2NewWindowRequestedEventArgs* args) -> HRESULT {
                    args->put_Handled(TRUE);
                    auto host = weak.lock();
                    Text uri;
                    if (host && !host->closing && SUCCEEDED(args->get_Uri(&uri.ptr)) && uri.ptr)
                        host->notify(host->window, External, uri.ptr);
                    return S_OK;
                })
                .Get(),
            &token);
        if (FAILED(hr))
            return hr;
        ComPtr<ICoreWebView2_4> downloads;
        if (FAILED(view.As(&downloads)))
            return E_NOINTERFACE;
        // A cancelled top-level navigation can already have started its GET.
        // Intercept documents only, so media, fonts and API streaming stay on
        // their ordinary paths without a round trip through the window pump.
        ComPtr<ICoreWebView2Environment> environment;
        hr = downloads->get_Environment(&environment);
        if (FAILED(hr) || !environment)
            return FAILED(hr) ? hr : E_FAIL;
        ComPtr<ICoreWebView2WebResourceResponse> denied;
        hr = environment->CreateWebResourceResponse(
            nullptr, 403, L"Forbidden", L"Content-Type: text/plain\r\nCache-Control: no-store", &denied);
        if (FAILED(hr) || !denied)
            return FAILED(hr) ? hr : E_FAIL;
        hr = view->AddWebResourceRequestedFilter(L"*", COREWEBVIEW2_WEB_RESOURCE_CONTEXT_DOCUMENT);
        if (FAILED(hr))
            return hr;
        hr = view->add_WebResourceRequested(
            Callback<ICoreWebView2WebResourceRequestedEventHandler>(
                [weak, denied](ICoreWebView2*, ICoreWebView2WebResourceRequestedEventArgs* args) -> HRESULT {
                    auto host = weak.lock();
                    ComPtr<ICoreWebView2WebResourceRequest> request;
                    Text uri;
                    if (host && !host->closing && SUCCEEDED(args->get_Request(&request)) && request &&
                        SUCCEEDED(request->get_Uri(&uri.ptr)) && uri.ptr && host->address == uri.ptr)
                        return S_OK;
                    return args->put_Response(denied.Get());
                })
                .Get(),
            &token);
        if (FAILED(hr))
            return hr;
        hr = downloads->add_DownloadStarting(
            Callback<ICoreWebView2DownloadStartingEventHandler>(
                [](ICoreWebView2*, ICoreWebView2DownloadStartingEventArgs* args) -> HRESULT {
                    args->put_Cancel(TRUE);
                    args->put_Handled(TRUE);
                    return S_OK;
                })
                .Get(),
            &token);
        if (FAILED(hr))
            return hr;
        hr = view->add_WebMessageReceived(
            Callback<ICoreWebView2WebMessageReceivedEventHandler>(
                [weak](ICoreWebView2*, ICoreWebView2WebMessageReceivedEventArgs* args) -> HRESULT {
                    auto host = weak.lock();
                    Text uri, text;
                    if (host && !host->closing && SUCCEEDED(args->get_Source(&uri.ptr)) && uri.ptr &&
                        host->address == uri.ptr && SUCCEEDED(args->TryGetWebMessageAsString(&text.ptr)) &&
                        text.ptr && wcsnlen(text.ptr, 65537) <= 65536)
                        host->notify(host->window, Message, text.ptr);
                    return S_OK;
                })
                .Get(),
            &token);
        if (FAILED(hr))
            return hr;
        hr = view->add_NavigationCompleted(
            Callback<ICoreWebView2NavigationCompletedEventHandler>(
                [weak](ICoreWebView2*, ICoreWebView2NavigationCompletedEventArgs* args) -> HRESULT {
                    auto host = weak.lock();
                    if (!host || host->closing)
                        return S_OK;
                    BOOL ok = FALSE;
                    if (FAILED(args->get_IsSuccess(&ok)) || !ok) {
                        if (!host->visible)
                            host->end(E_FAIL);
                    } else {
                        host->visible = true;
                        if (GetForegroundWindow() == host->window && IsWindowEnabled(host->window))
                            host->controller->MoveFocus(COREWEBVIEW2_MOVE_FOCUS_REASON_PROGRAMMATIC);
                        KillTimer(host->window, BootTimer);
                        host->notify(host->window, Loaded, L"");
                    }
                    return S_OK;
                })
                .Get(),
            &token);
        if (FAILED(hr))
            return hr;
        hr = view->AddScriptToExecuteOnDocumentCreated(
            bridge.c_str(), Callback<ICoreWebView2AddScriptToExecuteOnDocumentCreatedCompletedHandler>(
                                [weak](HRESULT result, LPCWSTR) -> HRESULT {
                                    auto host = weak.lock();
                                    if (!host || host->closing)
                                        return S_OK;
                                    if (FAILED(result))
                                        host->end(result);
                                    else
                                        PostMessageW(host->window, Launch, 0, 0);
                                    return S_OK;
                                })
                                .Get());
        return hr;
    }
    HRESULT begin(Factory factory, LPCWSTR folder, bool smoke) {
        auto opts = Microsoft::WRL::Make<CoreWebView2EnvironmentOptions>();
        if (!opts)
            return E_OUTOFMEMORY;
        opts->put_AdditionalBrowserArguments(
            smoke ? L"--disable-features=ElasticOverscroll --disable-backgrounding-occluded-windows"
                  : L"--disable-features=ElasticOverscroll");
        Weak weak = shared_from_this();
        return factory(
            nullptr, folder, opts.Get(),
            Callback<ICoreWebView2CreateCoreWebView2EnvironmentCompletedHandler>(
                [weak](HRESULT result, ICoreWebView2Environment* env) -> HRESULT {
                    auto host = weak.lock();
                    if (!host || host->closing)
                        return S_OK;
                    if (FAILED(result) || !env) {
                        host->end(FAILED(result) ? result : E_FAIL);
                        return S_OK;
                    }
                    HRESULT hr = env->CreateCoreWebView2Controller(
                        host->window,
                        Callback<ICoreWebView2CreateCoreWebView2ControllerCompletedHandler>(
                            [weak](HRESULT status, ICoreWebView2Controller* controller) -> HRESULT {
                                auto ready = weak.lock();
                                if (!ready || ready->closing)
                                    return S_OK;
                                if (FAILED(status) || !controller)
                                    ready->end(FAILED(status) ? status : E_FAIL);
                                else {
                                    HRESULT hr = ready->setup(controller);
                                    if (FAILED(hr))
                                        ready->end(hr);
                                }
                                return S_OK;
                            })
                            .Get());
                    if (FAILED(hr))
                        host->end(hr);
                    return S_OK;
                })
                .Get());
    }

    HRESULT show(Factory factory, LPCWSTR folder, LPCWSTR title, LPCWSTR icon, bool smoke) {
        HINSTANCE app = GetModuleHandleW(nullptr);
        // A registered class owns its background brush until UnregisterClass.
        background = CreateSolidBrush(color);
        HICON big =
            static_cast<HICON>(LoadImageW(nullptr, icon, IMAGE_ICON, 0, 0, LR_LOADFROMFILE | LR_DEFAULTSIZE));
        HICON smallIcon = static_cast<HICON>(LoadImageW(nullptr, icon, IMAGE_ICON, 16, 16, LR_LOADFROMFILE));
        WNDCLASSEXW wc{};
        wc.cbSize = sizeof wc;
        wc.hInstance = app;
        wc.hIcon = big;
        wc.hIconSm = smallIcon;
        wc.lpfnWndProc = proc;
        wc.lpszClassName = className;
        wc.hbrBackground = background;
        wc.hCursor = LoadCursorW(nullptr, IDC_ARROW);
        if (!RegisterClassExW(&wc)) {
            HRESULT hr = HRESULT_FROM_WIN32(GetLastError());
            if (big)
                DestroyIcon(big);
            if (smallIcon)
                DestroyIcon(smallIcon);
            return hr;
        }
        RECT area{};
        SystemParametersInfoW(SPI_GETWORKAREA, 0, &area, 0);
        const int dpi = GetDpiForSystem();
        int w = MulDiv(width, dpi, 96), h = MulDiv(height, dpi, 96);
        int x = smoke ? -20000 : area.left + max0((area.right - area.left - w) / 2);
        int y = smoke ? -20000 : area.top + max0((area.bottom - area.top - h) / 2);
        HWND root =
            CreateWindowExW(smoke ? WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE : 0, className, title,
                            WS_OVERLAPPEDWINDOW | WS_CLIPCHILDREN, x, y, w, h, nullptr, nullptr, app, this);
        if (!root)
            error = HRESULT_FROM_WIN32(GetLastError());
        else {
            {
                std::lock_guard<std::mutex> guard(queueLock);
                current = root;
            }
            running = true;
            notify(root, Created, L"");
            setDark(root, GetRValue(color) < 128);
            // Consume a launcher's STARTUPINFO before showing an off-screen test.
            if (smoke)
                ShowWindow(root, SW_HIDE);
            ShowWindow(root, smoke ? SW_SHOWNOACTIVATE : SW_SHOWNORMAL);
            UpdateWindow(root);
            SetTimer(root, BootTimer, 60000, nullptr);
            HRESULT hr = begin(factory, folder, smoke);
            if (FAILED(hr))
                end(hr);
            MSG message{};
            while (running) {
                BOOL got = GetMessageW(&message, nullptr, 0, 0);
                if (got <= 0) {
                    end(got == 0 ? S_OK : HRESULT_FROM_WIN32(GetLastError()));
                    break;
                }
                TranslateMessage(&message);
                DispatchMessageW(&message);
            }
            {
                std::lock_guard<std::mutex> guard(queueLock);
                current = nullptr;
                replies.clear();
            }
            if (controller)
                controller->Close();
            view.Reset();
            controller.Reset();
            if (IsWindow(root))
                DestroyWindow(root);
            window = nullptr;
            if (process)
                WaitForSingleObject(process, 3000);
        }
        if (UnregisterClassW(className, app))
            background = nullptr;
        if (big)
            DestroyIcon(big);
        if (smallIcon)
            DestroyIcon(smallIcon);
        return error;
    }
    static int max0(int n) { return n < 0 ? 0 : n; }
};
} // anonymous namespace

extern "C" __declspec(dllexport) HRESULT WINAPI RuiCRun(HMODULE loader, LPCWSTR folder, LPCWSTR address,
                                                        LPCWSTR bridge, LPCWSTR title, LPCWSTR icon,
                                                        COLORREF color, int width, int height, int smoke,
                                                        Notify notify) {
    auto factory =
        reinterpret_cast<Factory>(GetProcAddress(loader, "CreateCoreWebView2EnvironmentWithOptions"));
    if (!factory)
        return HRESULT_FROM_WIN32(ERROR_PROC_NOT_FOUND);
    HRESULT hr = OleInitialize(nullptr);
    if (FAILED(hr))
        return hr;
    auto old = SetThreadDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
    try {
        auto browser = std::make_shared<Browser>(address, bridge, notify, color, width, height);
        hr = browser->show(factory, folder, title, icon, smoke != 0);
    } catch (...) {
        hr = E_UNEXPECTED;
    }
    if (old)
        SetThreadDpiAwarenessContext(old);
    OleUninitialize();
    return hr;
}

// Post only to this STA. Messages carry no raw pointers and no window
// message or web request can supply a file path for native export.
extern "C" __declspec(dllexport) BOOL WINAPI RuiCPost(HWND target, int kind, LPCWSTR content) {
    std::lock_guard<std::mutex> guard(queueLock);
    if (!current || current != target)
        return FALSE;
    if (!content)
        return FALSE;
    try {
        replies.emplace_back(kind, content);
    } catch (...) {
        return FALSE;
    }
    if (PostMessageW(current, Deliver, 0, 0))
        return TRUE;
    replies.pop_back();
    return FALSE;
}

// Called from the export worker, after the web message callback has returned.
extern "C" __declspec(dllexport) DWORD WINAPI RuiCSaveAs(HWND owner, LPCWSTR folder, LPWSTR name,
                                                         DWORD capacity) {
    if (!IsWindow(owner) || !name || !capacity)
        return ERROR_INVALID_PARAMETER;
    HRESULT hr = OleInitialize(nullptr);
    if (FAILED(hr))
        return static_cast<DWORD>(hr);
    OPENFILENAMEW dialog{};
    dialog.lStructSize = sizeof dialog;
    dialog.hwndOwner = owner;
    dialog.lpstrInitialDir = folder;
    dialog.lpstrFile = name;
    dialog.nMaxFile = capacity;
    dialog.Flags = OFN_EXPLORER | OFN_NOCHANGEDIR | OFN_OVERWRITEPROMPT | OFN_PATHMUSTEXIST;
    DWORD result = 0;
    if (!GetSaveFileNameW(&dialog)) {
        result = CommDlgExtendedError();
        if (!result)
            result = ERROR_CANCELLED;
    }
    OleUninitialize();
    return result;
}
