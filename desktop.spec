# Build with: .venv\Scripts\python -m PyInstaller desktop.spec --distpath ...
from pathlib import Path
import runpy
from PyInstaller.utils.hooks import collect_all, collect_data_files

root = Path(SPECPATH)
vendor = root / 'vendor'
if not vendor.is_dir():
    vendor = root.parents[1] / 'vendor'
datas = [(str(root / 'frontend'), 'frontend'),
         (str(root / 'backend' / 'live_vendor' / 'licenses'), 'live-licenses'),
         (str(root / 'assets' / 'desktop.ico'), 'assets'),
         (str(vendor), 'vendor')]
adapter = runpy.run_path(str(root / 'native' / 'build.py'))
for artifact in adapter['build'](Path(workpath).resolve() / 'native'):
    datas.append((str(artifact), 'native'))
hiddenimports = ['backend.native_window', 'backend.main', 'backend.douyin', 'socksio', 'uvicorn.logging',
                 'uvicorn.loops.asyncio', 'uvicorn.protocols.http.h11_impl',
                 'uvicorn.lifespan.on', 'webview.platforms.edgechromium',
                 'webview.platforms.winforms']
binaries = []
for package in ('yt_dlp', 'playwright', 'webview'):
    package_datas, package_binaries, package_imports = collect_all(package)
    datas += package_datas
    binaries += package_binaries
    hiddenimports += package_imports

a = Analysis([str(root / 'desktop.py')], pathex=[str(root)], binaries=binaries,
             datas=datas, hiddenimports=hiddenimports,
             excludes=['pytest', 'tkinter', 'webview.platforms.qt',
                       'webview.platforms.gtk', 'webview.platforms.cocoa',
                       'webview.platforms.android', 'webview.platforms.cef'],
             noarchive=False)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name='RuiC-VideoGrab',
          debug=False, bootloader_ignore_signals=False, strip=False, upx=False,
          console=False, icon=str(root / 'assets' / 'desktop.ico'))
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False,
               name='RuiC-VideoGrab-Desktop')
