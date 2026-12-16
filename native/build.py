"""Build the native Win32 adapter with MSVC, using the SDK matching pywebview."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import subprocess
from zipfile import ZipFile

SDK = 'Microsoft.Web.WebView2.1.0.3856.49.nupkg'
SHA256 = 'bc0f76eb911b569838dc4aa8f8d325269b966bedb592863d26211aef3a099f1a'
URL = f'https://api.nuget.org/v3-flatcontainer/microsoft.web.webview2/1.0.3856.49/{SDK.lower()}'


def sdk_headers(target: Path):
    # Headers only. WebView2Loader.dll already ships in webview/lib/runtimes.
    supplied = os.getenv('VIDEOGRAB_WEBVIEW2_SDK')
    if supplied:
        raw = Path(supplied).read_bytes()
    else:
        import urllib.request
        with urllib.request.urlopen(URL, timeout=60) as response:
            raw = response.read(64 * 1024 * 1024)
    if hashlib.sha256(raw).hexdigest() != SHA256:
        raise ValueError(f'Unexpected SHA-256 for {SDK}')
    import io
    with ZipFile(io.BytesIO(raw)) as archive:
        for name in ('WebView2.h', 'WebView2EnvironmentOptions.h'):
            (target / name).write_bytes(archive.read('build/native/include/' + name))
        (target / 'WebView2-LICENSE.txt').write_bytes(archive.read('LICENSE.txt'))


def msvc():
    import winreg
    vswhere = Path(os.environ['ProgramFiles(x86)']) / 'Microsoft Visual Studio/Installer/vswhere.exe'
    path = subprocess.check_output([str(vswhere), '-latest', '-products', '*',
        '-requires', 'Microsoft.VisualStudio.Component.VC.Tools.x86.x64',
        '-property', 'installationPath', '-utf8'], encoding='utf-8-sig').strip()
    if not path:
        raise RuntimeError('Install the Microsoft C++ build tools for x64.')
    tools = Path(path) / 'VC/Tools/MSVC'
    vc = max((d for d in tools.iterdir() if (d/'bin/Hostx64/x64/cl.exe').is_file()),
             key=lambda p: tuple(map(int, p.name.split('.'))))
    key = r'SOFTWARE\Microsoft\Windows Kits\Installed Roots'
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, key) as roots:
        kits = Path(winreg.QueryValueEx(roots, 'KitsRoot10')[0])
    inc = max((d for d in (kits/'Include').glob('10.*') if (d/'um/windows.h').is_file()),
              key=lambda p: tuple(map(int, p.name.split('.'))))
    return vc, inc, kits / 'Lib' / inc.name


def build(dest: Path):
    dest.mkdir(parents=True, exist_ok=True)
    sdk_headers(dest)
    source = Path(__file__).with_name('window.cpp').resolve()
    dll = dest / 'RuiCWindow.dll'
    vc, inc, lib = msvc()
    compiler = vc / 'bin/Hostx64/x64/cl.exe'
    cmd = [str(compiler), '/nologo', '/std:c++17', '/W3', '/O2', '/MT', '/EHsc', '/utf-8', '/LD',
           '/guard:cf', '/GS', '/permissive-', f'/I{vc/"include"}', f'/I{dest}']
    cmd.extend(f'/I{inc/k}' for k in ('ucrt', 'um', 'shared', 'winrt'))
    cmd.extend([str(source), '/link', '/Brepro', '/DYNAMICBASE', '/NXCOMPAT', '/guard:cf', f'/OUT:{dll}',
                f'/LIBPATH:{vc/"lib/x64"}', f'/LIBPATH:{lib/"um/x64"}', f'/LIBPATH:{lib/"ucrt/x64"}',
                'user32.lib', 'ole32.lib', 'gdi32.lib', 'dwmapi.lib', 'comdlg32.lib', 'uuid.lib'])
    subprocess.run(cmd, check=True, cwd=dest)
    return dll, dest / 'WebView2-LICENSE.txt'


if __name__ == '__main__':
    import sys
    for artifact in build(Path(sys.argv[1]).resolve()):
        print(artifact)

