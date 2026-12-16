# Windows 安装包

本目录用于打包已验收的 Windows x64 版本。编译使用 Inno Setup 6.7.3。主程序、内置组件和前端以 PyInstaller 的干净输出为准。安装器只收录主程序、_internal 目录和使用说明，排除 debug.log。请勿使用正在运行的便携版目录打包。

## 编译输入

- Payload 指向包含 RuiC-VideoGrab.exe 与 _internal 的发行目录。
- Dependencies 包含 [简体中文翻译](https://raw.githubusercontent.com/jrsoftware/issrc/refs/heads/main/Files/Languages/ChineseSimplified.isl) 与 [微软 WebView2 引导程序](https://go.microsoft.com/fwlink/p/?LinkId=2124703)。文件名分别为 ChineseSimplified.isl 和 MicrosoftEdgeWebview2Setup.exe。引导程序仅在电脑缺少运行时的情况下使用，详见[微软部署说明](https://learn.microsoft.com/microsoft-edge/webview2/concepts/distribution)。
- Output 指向独立的输出目录。请使用新目录以保留之前的安装包。
- 此版本使用的翻译 SHA-256 为 E0B0B350E2245F3C5E65586DFE43D574F6E7F06F2261149ABA284954B3FC9A8D，已验证微软签名的引导程序 SHA-256 为 AA0D34BC63AE42C4F6164C2EE6ECFDF573004A2D073234EF23394A8D8ADA2577。再次下载时版本可能变化，须重新核对。

在此目录中用 PowerShell 编译。先将三个路径变量设为对应的绝对路径。

~~~powershell
$Signature = Get-AuthenticodeSignature -LiteralPath (Join-Path $Dependencies 'MicrosoftEdgeWebview2Setup.exe')
if ($Signature.Status -ne 'Valid' -or $Signature.SignerCertificate.Subject -notmatch '^CN=Microsoft Corporation,') {throw 'WebView2 引导程序签名校验失败'}
& "$env:LOCALAPPDATA\Programs\InnoSetup6\ISCC.exe" "/DPayload=$Payload" "/DDependencies=$Dependencies" "/O$Output" ".\RuiC-VideoGrab.iss"
if ($LASTEXITCODE) {throw '安装包编译失败'}
~~~

## 更新和验证

保留 AppId、卸载目录与主程序名称。新版本需同步修改应用版本、使用说明和安装脚本中的 AppVersion。默认按用户安装。应用在安装目录下创建自己的 data、downloads 和 logs，卸载只移除安装器管理的文件。

验收时应先确认测试用户没有使用同一 AppId 的安装记录或同名快捷方式。使用独立的中文路径进行安装，逐个核对程序文件及快捷方式。运行主程序的 --diagnose 和 --smoke-test。用模拟数据验证覆盖安装和卸载后仍保留作品与任务，并确认被占用的程序和已有便携版不会被覆盖。