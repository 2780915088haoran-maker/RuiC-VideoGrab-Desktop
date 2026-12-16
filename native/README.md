# Windows 桌面窗口

Windows x64 正式包用 RuiCWindow.dll 托管 WebView2。界面仍由 frontend 提供。desktop.py 保留单实例锁、下载服务启动、关闭确认、导出校验和子进程清理。兼容窗口只在适配器缺失或首次导航前创建失败时接手。两个路径共享同一份服务和退出判断。

## 运行边界

- 窗口、控制器和消息循环都在同一个 STA 上。耗时导出单独排队，通过 RuiCPost 回到窗口线程。参考 [WebView2 线程模型](https://learn.microsoft.com/en-us/microsoft-edge/webview2/concepts/threading-model)。
- 只有本次保留的回环地址根页面能获得接口。页面仅能发送任务编号。素材位置由本地服务解析，另存目标由系统文件对话框选择，原有哈希校验仍在写入前执行。
- 每次打开窗口使用独立的 [WebView2 用户数据目录](https://learn.microsoft.com/en-us/microsoft-edge/webview2/concepts/user-data-folder)。正常退出后只保留已校验的着色器快照。清理前要核对临时目录身份。
- 跨盘安装时可在当前用户的本地应用数据目录下复用原始字体。使用前按 SHA-256 校验，缓存未命中时仍从安装目录读取。缓存写入在退出阶段执行。删除字体缓存不影响启动。

## 构建

安装 Visual Studio 2022 的 MSVC x64 构建工具和 Windows 10 或 11 SDK。在已准备桌面版依赖的 Python 3.12 x64 环境中，从版本目录运行原来的 PyInstaller 构建。desktop.spec 会调用 native/build.py，编译静态 CRT 的适配器，并将 DLL 与 WebView2-LICENSE.txt 放入 _internal/native。

使用与包内加载器匹配的 [Microsoft.Web.WebView2 1.0.3856.49](https://www.nuget.org/packages/Microsoft.Web.WebView2/1.0.3856.49)。可以将环境变量 VIDEOGRAB_WEBVIEW2_SDK 指向已下载的原始 nupkg 离线构建。未设置时，构建脚本从 NuGet 获取。两种路径都必须通过脚本中固定的 SHA-256 校验，只取头文件和许可。运行时无需 MSVC 或 NuGet。

如需单独检查编译，在开发环境执行 `python native/build.py <临时输出目录>`。不要将测试产物复制到正式程序目录。

## 验收

1. 在版本目录执行 `python -m pytest tests -q`。
2. 使用独立、可写、没有真实任务的测试目录，运行打包的 `RuiC-VideoGrab.exe --home <测试目录> --smoke-test`。测试窗口在屏幕外。核对生成的 native-smoke.json 中 window_engine 为 win32，input 和 bridge 为 true。
3. 同一测试目录再次启动，核对已创建的着色器缓存、临时浏览器目录清理和窗口唯一性。需要测兼容路径时使用不含适配器的临时副本。
4. 性能测试分别记录首个内容绘制和作品库就绪。对比不同版本时使用同一份合成记录、相同尺寸和着色器种子，交替启动。不要把仅创建窗口或连接服务的时间当作界面可用时间。
