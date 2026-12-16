"""Static UI responses shared by the desktop startup path and FastAPI."""
import os
from pathlib import Path
import stat

from starlette.exceptions import HTTPException
from starlette.responses import FileResponse, HTMLResponse, Response


FRONTEND = Path(__file__).resolve().parent.parent / 'frontend' / 'index.html'
UI_FONTS = FRONTEND.parent / 'fonts' / 'HarmonyOS_Sans_SC'
UI_FONT_FILES = ('HarmonyOS_Sans_SC_Regular.ttf', 'HarmonyOS_Sans_SC_Medium.ttf',
                 'HarmonyOS_Sans_SC_Bold.ttf', 'LICENSE.txt')
DESKTOP_ASSETS = ('live.js', 'extensions.css')


class FontResponse(FileResponse):
    # Three 8 MB fonts are read together on first paint. Reduce thread-pool
    # round trips while keeping bounded buffers and FileResponse range handling.
    chunk_size = 256 * 1024


def homepage(preferences):
    # Apply the allowlisted theme before the first paint, without localStorage.
    html = FRONTEND.read_text(encoding='utf-8').replace('__THEME_MODE__', preferences.get()['theme'])
    return HTMLResponse(html, headers={'Cache-Control': 'no-store'})


def _style_response():
    return FileResponse(FRONTEND.parent / 'workspace.css', media_type='text/css',
                        headers={'Cache-Control': 'no-cache'})


async def workspace_style():
    return _style_response()


def _font_response(name):
    is_license = name == 'LICENSE.txt'
    return FontResponse(UI_FONTS / name, media_type='text/plain; charset=utf-8' if is_license else 'font/ttf',
                        headers={'Cache-Control': 'no-cache' if is_license else 'private, max-age=3600'})


async def ui_font(name: str):
    if name not in UI_FONT_FILES:
        raise HTTPException(404)
    return _font_response(name)


def _desktop_response(asset):
    return FileResponse(FRONTEND.parent / asset,
                        media_type='text/css' if asset.endswith('.css') else 'text/javascript',
                        headers={'Cache-Control': 'no-store'})


async def desktop_asset(asset: str):
    if asset not in DESKTOP_ASSETS:
        raise HTTPException(404)
    return _desktop_response(asset)


def read_bundled_assets(fonts=None):
    """Only immutable application resources, never index.html, API data or user files."""
    files = {'/workspace.css': _style_response()}
    files.update(('/desktop/' + name, _desktop_response(name)) for name in DESKTOP_ASSETS)
    files.update(('/fonts/' + name, _font_response(name))
                 for name in UI_FONT_FILES if name.endswith('.ttf'))
    result = {}
    for url, response in files.items():
        try:
            with response.path.open('rb') as stream:
                state = os.fstat(stream.fileno())
                if not stat.S_ISREG(state.st_mode) or not 0 < state.st_size <= 12 * 1024 * 1024:
                    continue
                blob = fonts.read(response.path, state.st_size) if fonts is not None else None
                if blob is None:
                    blob = stream.read(state.st_size + 1)
                    if len(blob) != state.st_size or state.st_mtime_ns != os.fstat(stream.fileno()).st_mtime_ns:
                        continue
                    if fonts is not None:
                        fonts.remember(response.path, blob)
            response.set_stat_headers(state)
            result[url] = Response(blob, headers=response.headers)
        except (OSError, MemoryError):
            continue  # An unavailable asset still has its normal FileResponse path.
    return result
