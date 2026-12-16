# RuiC VideoGrab Desktop

Windows x64 桌面版 **1.8.20**。在一个窗口里解析作品链接、管理批量下载、录制直播，并按博主或归档月份浏览本地作品。

## 使用

1. 在“新建下载”粘贴作品、博主主页或合集的分享文本，点击“解析”。
2. 勾选要保存的作品，确认下载。在“下载”里可以暂停、继续和处理失败任务。
3. 在“已下载”按月份或博主浏览，点击封面播放。批量移除前请确认是否同时处理本地文件。
4. 录制直播时，从“直播录制”添加直播间，在该页查看任务状态。

可用范围取决于平台接口、登录状态和访问权限。请仅下载或录制有权使用的内容。更多说明见[使用说明](tools/installer/使用说明.txt)和[桌面版更新记录](DESKTOP-README.md)。

## 从源码运行

开发环境为 Windows 10 或 11 x64、Python 3.12 x64 和 [Microsoft Edge WebView2 Runtime](https://developer.microsoft.com/microsoft-edge/webview2/)。在仓库根目录打开 PowerShell，执行以下命令。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-test.txt
.\.venv\Scripts\python.exe -m playwright install chromium
```

媒体处理需要 FFmpeg 和 FFprobe，部分平台还需要 Node.js。开发时将这几个可执行文件放入下表所列目录。若使用 Playwright 安装的 Chromium，开发模式可以直接使用其浏览器缓存。

| 本地路径 | 用途 |
| --- | --- |
| `vendor/ffmpeg/ffmpeg.exe` 与 `vendor/ffmpeg/ffprobe.exe` | 媒体处理、检查与录制 |
| `vendor/node.exe` | JavaScript 运行环境 |
| `vendor/chromium/chrome-headless-shell.exe` 及其配套文件 | 打包时随程序分发的 Chromium Headless Shell |

```powershell
.\.venv\Scripts\python.exe desktop.py --home .\work\dev
```

启动后，任务、登录配置、日志和下载内容会保存在指定的运行目录里。请勿将该目录或包含个人记录的安装目录上传到仓库。

## 测试与构建

测试使用本地样例。先确保 FFmpeg 和 FFprobe 位于搜索路径中。如果使用本地的 Chromium Headless Shell，设置 `VIDEOGRAB_BROWSER` 后运行测试。

```powershell
$env:PATH = "$PWD\vendor\ffmpeg;$env:PATH"
if (Test-Path .\vendor\chromium\chrome-headless-shell.exe) {
    $env:VIDEOGRAB_BROWSER = "$PWD\vendor\chromium\chrome-headless-shell.exe"
}
.\.venv\Scripts\python.exe -m pytest tests -q
```

构建前备齐上表中的运行组件，并安装 MSVC x64 构建工具和 Windows SDK。仓库包含源代码、打包脚本和界面资源，运行组件需单独准备。

```powershell
.\.venv\Scripts\python.exe -m PyInstaller desktop.spec --distpath dist --workpath build
```

- [原生窗口与 WebView2 构建说明](native/README.md)
- [Inno Setup 安装包制作说明](tools/installer/README.md)

## 来源与许可

本项目基于 [HRuiCcc/RuiC-VideoGrab](https://github.com/HRuiCcc/RuiC-VideoGrab) 开发。本仓库的项目代码采用 [MIT 许可证](LICENSE)。第三方组件和素材保留各自的许可。

| 组件 | 说明 |
| --- | --- |
| HarmonyOS Sans SC | 界面使用 HarmonyOS Sans，随软件保留未修改的字体原件及[字体许可](frontend/fonts/HarmonyOS_Sans_SC/LICENSE.txt) |
| Lucide | [图标许可](frontend/LUCIDE-LICENSE.txt) |
| StreamGet 与 StreamCap | [来源和改动记录](backend/live_vendor/licenses/NOTICE.txt)、[MIT](backend/live_vendor/licenses/StreamGet-LICENSE.txt)、[Apache-2.0](backend/live_vendor/licenses/StreamCap-LICENSE.txt) |

外部运行组件按各自的条款使用和分发。项目许可不授予对第三方作品的下载、复制或传播权。
