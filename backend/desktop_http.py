"""Serve the bundled interface while the local download service starts."""
import asyncio
from contextlib import asynccontextmanager
import logging

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.routing import Router

from .preferences import UiPreferences
from .font_cache import FontCache
from .ui_assets import (DESKTOP_ASSETS, UI_FONTS, UI_FONT_FILES, desktop_asset, homepage,
                        read_bundled_assets, ui_font, workspace_style)


def load_api():
    from .main import app
    return app


class DesktopHTTP:
    def __init__(self, port, home):
        self.host = f'127.0.0.1:{port}'
        self.origin = 'http://' + self.host
        self.preferences = UiPreferences(home / 'data' / 'ui-preferences.json')
        self.api = None
        self._assets = None
        self._fonts = FontCache(UI_FONTS)
        self.error = None
        self.ready = asyncio.Event()
        self.router = Router(lifespan=self.lifespan, default=self.request, redirect_slashes=False)

    def preload(self):
        """Overlap file reads with server setup. Keep API imports in the lifespan."""
        if self._assets is not None:
            return
        from concurrent.futures import ThreadPoolExecutor
        pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix='ui-assets')
        try:
            self._assets = pool.submit(read_bundled_assets, self._fonts)
        finally:
            pool.shutdown(wait=False)

    @asynccontextmanager
    async def lifespan(self, _):
        stopped = asyncio.Event()
        worker = asyncio.create_task(self.run_api(stopped))
        try:
            yield
        finally:
            stopped.set()
            await worker
            # UI preloading is optional. Do not wait for it on early exit.
            if self._assets is not None and self._assets.done():
                self._fonts.flush()

    async def run_api(self, stopped):
        try:
            app = await asyncio.to_thread(load_api)
            # Run startup and shutdown on the server loop, in the same task.
            async with app.router.lifespan_context(app):
                self.api = app
                self.ready.set()
                await stopped.wait()
        except Exception as exc:
            if self.ready.is_set():
                raise
            logging.exception('Local service startup failed')
            self.error = exc
            self.ready.set()

    async def early_response(self, path):
        if path == '/':
            return homepage(self.preferences)
        if path == '/workspace.css':
            return await workspace_style()
        parent, _, name = path.rpartition('/')
        if parent == '/fonts' and name in UI_FONT_FILES:
            return await ui_font(name)
        if parent == '/desktop' and name in DESKTOP_ASSETS:
            return await desktop_asset(name)
        return None

    async def request(self, scope, receive, send):
        # Check the loopback origin before both paths. Forward the original ASGI
        # stream directly so large responses never pass through an extra queue.
        headers = Headers(scope=scope)
        origins = headers.getlist('origin')
        if headers.getlist('host') != [self.host]:
            response = JSONResponse({'detail': 'Local application only'}, status_code=403)
        elif origins and origins != [self.origin]:
            response = JSONResponse({'detail': 'Origin not allowed'}, status_code=403)
        else:
            # Only full GETs for the bundled styles, script and fonts. Do not
            # block requests on preload, cache the themed home page or intercept ranges.
            if (scope['method'] == 'GET' and not scope['path'].startswith('/api/')
                    and 'range' not in headers and self._assets is not None
                    and self._assets.done() and not self._assets.exception()):
                asset = self._assets.result().get(scope['path'])
                if asset is not None:
                    return await asset(scope, receive, send)
            if self.api is None and scope['method'] == 'GET':
                response = await self.early_response(scope['path'])
                if response is not None:
                    return await response(scope, receive, send)
            # Includes health, all reads and all writes. Never expose a partially
            # initialized queue or issue requests to a second application.
            await self.ready.wait()
            if self.api is not None:
                return await self.api(scope, receive, send)
            response = JSONResponse({'detail': 'Local service unavailable'}, status_code=503)
        return await response(scope, receive, send)
