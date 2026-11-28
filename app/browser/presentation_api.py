"""Loopback ticket issuance and bounded binary viewport delivery."""
import asyncio
import json
import time
from contextlib import suppress
from uuid import UUID

import jwt
from fastapi import Depends, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict

from app.browser.sandbox import BrowserDenied
from app.config.settings import ROOT

AUDIENCE = 'meeting-browser-viewer'
TOKEN_SECONDS = 120
SEND_SECONDS = 2
SLOW_SECONDS = 6


class PreviewRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    sid: UUID | None = None


def issue_ticket(settings, sid, canonical, session_expiry):
    now = int(time.time())
    claims = {'sub': str(sid), 'room': str(canonical), 'iat': now, 'exp': min(now + TOKEN_SECONDS, int(session_expiry)),
              'iss': 'meeting-agent', 'aud': AUDIENCE}
    token = jwt.encode(claims, settings.bridge_signing_secret.get_secret_value(), algorithm='HS256')
    return {'token': token, 'socket': f'/ws/presentation/{canonical}'}


def verify_ticket(settings, token, canonical):
    data = jwt.decode(token, settings.bridge_signing_secret.get_secret_value(), algorithms=['HS256'],
                      issuer='meeting-agent', audience=AUDIENCE,
                      options={'require': ['sub', 'room', 'iat', 'exp', 'iss', 'aud']})
    if UUID(data['room']) != canonical:
        raise ValueError('Viewer scope mismatch')
    return UUID(data['sub']), data['exp']


def valid_origin(socket):
    scheme = 'https' if socket.url.scheme == 'wss' else 'http'
    return bool(socket.client and socket.client.host in {'127.0.0.1', '::1', 'localhost'}
                and socket.url.hostname in {'127.0.0.1', '::1', 'localhost'}
                and socket.headers.get('origin') == f'{scheme}://{socket.url.netloc}'
                and not any(key in socket.headers for key in ('forwarded', 'x-forwarded-for', 'x-forwarded-host')))


async def receive_object(socket):
    raw = await socket.receive_text()
    if len(raw) > 1024:
        raise ValueError('Oversized viewer message')
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError('Invalid viewer message')
    return data


async def receive_acks(socket, state, viewer):
    while not viewer.revoked:
        data = await receive_object(socket)
        revision, rendered = data.get('revision'), data.get('render_ms')
        if (data.get('type') != 'rendered' or type(revision) is not int or revision < 0
                or type(rendered) not in (int, float) or not 0 <= rendered <= 120_000):
            raise ValueError('Invalid viewer acknowledgment')
        state.ack(viewer, revision, rendered)


async def send_latest(socket, state, viewer):
    last = -1
    flow_deadline = 0
    while not viewer.revoked and not state.ended:
        changed, frame = state.changed, state.latest
        if frame.revision > last and not state.changing and (viewer.sent <= viewer.credit or not frame.packet):
            last = frame.revision
            async with asyncio.timeout(SEND_SECONDS):
                if frame.packet:
                    viewer.sent = last
                    flow_deadline = time.monotonic() + SLOW_SECONDS
                    await socket.send_bytes(frame.packet)
                else:
                    viewer.credit = viewer.sent
                    await socket.send_json({'type': frame.status, 'revision': last})
            continue
        # No per-client queue. Once a frame is sent, dispatch just the newest revision after credit.
        remaining = flow_deadline - time.monotonic() if viewer.sent > viewer.credit else None
        del frame
        async with asyncio.timeout(remaining):
            await changed.wait()


async def serve(socket, state, viewer, expiry):
    async with asyncio.timeout(SEND_SECONDS):
        await socket.send_json({'type': 'ready', 'stream': state.stream})
    tasks = (asyncio.create_task(send_latest(socket, state, viewer)),
             asyncio.create_task(receive_acks(socket, state, viewer)))
    try:
        async with asyncio.timeout(max(0, expiry - time.time())):
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def register_presentation(app, settings, authorized, local_dashboard, require_loopback, active_sessions):
    async def scope(sid):
        return (await app.state.browser_sessions.voice_scope(app.state.store, app.state.archive_repository, sid))[0]

    async def ticket(sid):
        try:
            canonical = await scope(sid)
            meeting = await app.state.store.get(str(sid))
            if meeting is None or int(meeting['expires']) <= int(time.time()):
                raise BrowserDenied('The presentation session expired')
            return issue_ticket(settings, sid, canonical, meeting['expires'])
        except BrowserDenied:
            raise HTTPException(404, 'No active presentation for that session') from None

    @app.get('/presentation', include_in_schema=False)
    async def viewer_page(request: Request):
        require_loopback(request)
        return FileResponse(ROOT / 'static/presentation/index.html', headers={
            'Content-Security-Policy': "default-src 'none'; img-src blob:; script-src 'self'; style-src 'self'; "
                                       "connect-src 'self'; frame-ancestors 'none'",
            'Permissions-Policy': 'microphone=(), camera=(), autoplay=()',
        })

    @app.post('/api/presentation/ticket', dependencies=[Depends(local_dashboard)])
    async def preview(body: PreviewRequest):
        sid = body.sid
        if sid is None:
            candidates = {}
            ids = [UUID(item['id']) for item in await active_sessions()] + list(app.state.browser_sessions.demos)
            for active in ids:
                with suppress(BrowserDenied):
                    candidates[await scope(active)] = active
            if not candidates:
                raise HTTPException(404, 'No active presentation session')
            if len(candidates) != 1:
                raise HTTPException(409, 'Select one active session for the presentation')
            sid = next(iter(candidates.values()))
        return await ticket(sid)

    @app.post('/api/meetings/{sid}/presentation/ticket', dependencies=[Depends(authorized)])
    async def scoped_ticket(sid: UUID):
        return await ticket(sid)

    @app.websocket('/ws/presentation/{canonical}')
    async def connect(socket: WebSocket, canonical: UUID):
        if not valid_origin(socket):
            await socket.close(code=1008)
            return
        await socket.accept()
        state = viewer = None
        code = 1008
        try:
            async with asyncio.timeout(3):
                request = await receive_object(socket)
                if request.get('type') != 'auth' or not isinstance(request.get('token'), str):
                    raise ValueError('Missing viewer ticket')
                sid, expiry = verify_ticket(settings, request['token'], canonical)
                if await scope(sid) != canonical:
                    raise ValueError('Viewer session is out of scope')
            state = app.state.presentations.channel(canonical)
            if state is None or (viewer := state.connect(sid)) is None:
                code = 1013
                return
            await serve(socket, state, viewer, expiry)
            code = 4004
        except TimeoutError:
            code = 4008 if viewer else 1008
        except (ValueError, KeyError, TypeError, jwt.InvalidTokenError, BrowserDenied):
            pass
        except (RuntimeError, WebSocketDisconnect):
            return
        finally:
            if viewer is not None:
                state.disconnect(viewer)
            with suppress(RuntimeError, WebSocketDisconnect):
                await socket.close(code=code)
