"""Authenticated remote access to the same read-only viewport used by the local preview."""
import asyncio
import json
import re
import time
from contextlib import suppress
from typing import Literal
from uuid import UUID

from fastapi import Depends, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from starlette.requests import ClientDisconnect

from app.browser.presentation_api import serve
from app.browser.recall_share import REMOTE_PAGE, REMOTE_SOCKET
from app.browser.sandbox import BrowserDenied
from app.config.settings import ROOT

TOKEN = re.compile(r'[A-Za-z0-9_-]{43}\Z')
COOKIE = '__Secure-meeting_recall_view'
VIEWER_HEADERS = {
    'Cache-Control': 'no-store',
    'Referrer-Policy': 'no-referrer',
    'Content-Security-Policy': ("default-src 'none'; script-src 'self'; style-src 'self'; img-src blob:; "
                                "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"),
    'Permissions-Policy': 'microphone=(), camera=(), display-capture=(), geolocation=()',
}


def public_request(connection, manager, *, origin_required):
    scheme = 'wss' if isinstance(connection, WebSocket) else 'https'
    origin = manager.origin
    return bool(origin and connection.url.scheme == scheme
                and connection.headers.get('host', '').lower().removesuffix(':443') == origin[8:]
                and (not origin_required or connection.headers.get('origin') == origin))


async def bootstrap_token(request):
    if request.headers.get('content-type', '').partition(';')[0] != 'application/json':
        return None
    body = bytearray()
    try:
        async with asyncio.timeout(3):
            async for chunk in request.stream():
                if len(body) + len(chunk) > 512:
                    return None
                body.extend(chunk)
        obj = json.loads(body)
    except (ClientDisconnect, TimeoutError, UnicodeError, ValueError):
        return None
    token = obj.get('bootstrap') if isinstance(obj, dict) else None
    return token if isinstance(token, str) and TOKEN.fullmatch(token) else None


def register_recall_share(app, authorized):
    @app.post('/api/meetings/{sid}/screen-share/{action}', dependencies=[Depends(authorized)])
    async def screen_share_command(sid: UUID, action: Literal['start', 'stop', 'status']):
        try:
            return await app.state.recall_shares.command(sid, action)
        except BrowserDenied as exc:
            return {'status': 'denied', 'error': str(exc)}

    @app.get(REMOTE_PAGE)
    async def recall_viewer(request: Request):
        if not public_request(request, app.state.recall_shares, origin_required=False):
            raise HTTPException(404)
        return FileResponse(ROOT / 'static/presentation/index.html', headers=VIEWER_HEADERS)

    @app.post('/api/presentation/recall/redeem')
    async def redeem(request: Request):
        manager = app.state.recall_shares
        if not public_request(request, manager, origin_required=True):
            raise HTTPException(403)
        token = await bootstrap_token(request)
        result = manager.redeem(token) if token else None
        if result is None:
            raise HTTPException(401, 'Presentation authorization expired or unavailable')
        canonical, credential, expiry = result
        path = f'{REMOTE_SOCKET}/{canonical}'
        response = JSONResponse({'socket': path}, headers=VIEWER_HEADERS)
        response.set_cookie(COOKIE, credential, path=path, max_age=max(0, int(expiry - time.time())),
                            secure=True, httponly=True, samesite='strict')
        return response

    @app.websocket(f'{REMOTE_SOCKET}/{{canonical}}')
    async def recall_viewer_socket(socket: WebSocket, canonical: UUID):
        manager = app.state.recall_shares
        credential = socket.cookies.get(COOKIE, '')
        if (not public_request(socket, manager, origin_required=True) or not TOKEN.fullmatch(credential)
                or (connection := manager.connect(canonical, credential)) is None):
            await socket.close(code=1008)
            return
        share, viewer = connection
        code = 4004
        try:
            await socket.accept()
            await serve(socket, share.display, viewer, share.expiry)
        except TimeoutError:
            code = 4008
        except (KeyError, ValueError, TypeError):
            code = 1008
        except (RuntimeError, WebSocketDisconnect):
            return
        finally:
            share.display.disconnect(viewer)
            with suppress(RuntimeError, WebSocketDisconnect):
                await socket.close(code=code)
