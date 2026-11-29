import asyncio
import json
import socket
import struct
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from pydantic import SecretStr
from starlette.websockets import WebSocketDisconnect

from app.browser.sandbox import Document
from app.browser.voice_api import BrowserCommand
from app.config.settings import ROOT
from app.main import create_app
from scripts.browser_demo import live_processes, process_sample, usage
from tests.integration.test_api import FakeLiveKit
from tests.integration.test_browser_voice import HTML, ROOT_URL, browser_action


@pytest.fixture
def presentation_app(settings, monkeypatch):
    pytest.importorskip('mcp')
    if not (ROOT / 'node_modules' / '@playwright' / 'mcp' / 'cli.js').is_file():
        pytest.skip('Install the locked Playwright runtime')
    owner = uuid4()
    project = {'name': 'Example', 'description': '', 'exact': True, 'links': [
        {'key': 'repo', 'type': 'github', 'label': 'Example', 'url': ROOT_URL},
    ]}
    repository = SimpleNamespace(owner_id=owner, open=AsyncMock(), close=AsyncMock(),
                                 projects=AsyncMock(return_value=[project]),
                                 search_projects=AsyncMock(return_value=[project]))
    monkeypatch.setattr('app.main.PostgresRepository', lambda *_: repository)
    settings = settings.model_copy(update={'browser_mcp_enabled': True, 'browser_voice_enabled': True,
        'browser_voice_local_demo': True, 'browser_presentation_enabled': True, 'supabase_persistence_enabled': True,
        'supabase_owner_id': owner, 'supabase_db_dsn': SecretStr('test')})
    recall = SimpleNamespace(create=AsyncMock(side_effect=AssertionError('Recall must not run')))
    return create_app(settings, FakeLiveKit(), recall, archive_writes=False), {
        'Authorization': 'Bearer ' + settings.admin_api_key.get_secret_value(),
    }


async def read_fixture(scope, url):
    return Document(scope.authorize(url), HTML)


def test_denied_first_open_keeps_presentation_waiting(presentation_app):
    app, auth = presentation_app
    with TestClient(app, base_url='http://127.0.0.1', client=('127.0.0.1', 5050)) as client:
        session = client.post('/api/browser-demo/session', headers=auth, json={'project_name': 'Example'})
        sid = UUID(session.json()['session_id'])
        rejected = client.post(f'/api/meetings/{sid}/browser/{uuid4()}', headers=auth,
                               json={'action': 'open', 'url': 'https://github.com/other/unapproved'})
        assert rejected.json()['status'] == 'denied'
        display = app.state.presentations.channels[sid]
        assert display.latest.status == 'waiting'
        assert display.latest.revision == 0 and not display.changing


def test_presentation_websocket_scope_ack_late_join_and_cleanup(presentation_app):
    app, auth = presentation_app
    origin = {'Origin': 'http://127.0.0.1'}
    with TestClient(app, base_url=origin['Origin'], client=('127.0.0.1', 5050)) as client:
        app.state.browser_sessions._reader = read_fixture
        demo = {'project_name': 'Example'}
        sid, other = [UUID(client.post('/api/browser-demo/session', headers=auth, json=demo).json()['session_id'])
                      for _ in range(2)]
        local = {**origin, 'X-Meeting-Dashboard': '1'}
        assert client.post('/api/presentation/ticket', headers=local, json={}).status_code == 409
        assert client.post('/api/presentation/ticket', json={'sid': str(sid)}).status_code == 403
        ticket = client.post('/api/presentation/ticket', headers=local, json={'sid': str(sid)}).json()
        assert client.post(f'/api/meetings/{sid}/presentation/ticket').status_code == 401
        assert ticket['token'] not in ticket['socket']
        assert client.post(f'/api/meetings/{sid}/browser/{uuid4()}', json={'action': 'open'},
                           headers={'Authorization': 'Bearer ' + ticket['token']}).status_code == 401
        path = 'ws://127.0.0.1' + ticket['socket']
        with pytest.raises(WebSocketDisconnect), client.websocket_connect(path, headers={'Origin': 'https://elsewhere.example'}):
            pass
        with client.websocket_connect(f'ws://127.0.0.1/ws/presentation/{other}', headers=origin) as peer:
            peer.send_json({'type': 'auth', 'token': ticket['token']})
            with pytest.raises(WebSocketDisconnect) as wrong:
                peer.receive_json()
            assert wrong.value.code == 1008

        async def operation(action, **kwargs):
            return await app.state.browser_voice.execute(sid, uuid4(), BrowserCommand(action=action, **kwargs))

        with client.websocket_connect(path, headers=origin) as peer:
            peer.send_json({'type': 'auth', 'token': ticket['token']})
            assert peer.receive_json()['type'] == 'ready'
            assert peer.receive_json()['type'] == 'waiting'
            # Start in the ASGI loop without blocking the client's synthetic viewer.
            pending = client.portal.start_task_soon(operation, 'open')
            packet = peer.receive_bytes()
            revision = struct.unpack('>Q', packet[:8])[0]
            assert packet[8:16] == b'\x89PNG\r\n\x1a\n' and not pending.done()
            peer.send_json({'type': 'rendered', 'revision': revision - 1, 'render_ms': 1})
            assert not pending.done()
            assert client.get('/health').status_code == 200
            peer.send_json({'type': 'rendered', 'revision': revision, 'render_ms': 5})
            opened = pending.result(5)
            assert opened['presentation']['status'] == 'rendered' and 'page' in opened
            first = opened['page']['version']

            async def scroll():
                return await operation('scroll', version=first)

            timeout = client.portal.start_task_soon(scroll)
            second = struct.unpack('>Q', peer.receive_bytes()[:8])[0]
            assert second > revision
            result = timeout.result(6)
            assert result['presentation']['status'] == 'timed_out' and 'page' not in result
            evidence_only = client.portal.call(operation, 'read')
            assert evidence_only['presentation']['status'] == 'timed_out'
            assert evidence_only['page']['evidence_scope'] == 'semantic_snapshot'
            assert 'Do not describe it as visible' in evidence_only['instruction']
        with client.websocket_connect(path, headers=origin) as rejoined:
            rejoined.send_json({'type': 'auth', 'token': ticket['token']})
            assert rejoined.receive_json()['type'] == 'ready'
            latest = rejoined.receive_bytes()
            assert struct.unpack('>Q', latest[:8])[0] == second
            rejoined.send_json({'type': 'rendered', 'revision': second, 'render_ms': 5})
            read = client.portal.call(operation, 'read')
            assert read['presentation']['revision'] == second
            interrupted_id = uuid4()

            async def interrupted_scroll():
                return await app.state.browser_voice.execute(sid, interrupted_id,
                    BrowserCommand(action='scroll', version=read['page']['version']))

            interrupted = client.portal.start_task_soon(interrupted_scroll)
            newer = struct.unpack('>Q', rejoined.receive_bytes()[:8])[0]
            assert newer > second and not interrupted.done()
            cancelled = client.delete(f'/api/meetings/{sid}/browser/{interrupted_id}', headers=auth)
            assert cancelled.json()['status'] == interrupted.result(4)['status'] == 'cancelled'
            rejoined.send_json({'type': 'rendered', 'revision': newer, 'render_ms': 5})
            assert client.portal.call(operation, 'read')['presentation']['revision'] == newer
            assert client.post(f'/api/meetings/{sid}/leave', headers=auth).status_code == 200
            with pytest.raises(WebSocketDisconnect):
                rejoined.receive_json()
        assert client.post('/api/presentation/ticket', headers=local, json={'sid': str(sid)}).status_code == 404
        assert sid not in app.state.presentations.channels


async def test_real_viewer_render_barrier_and_sample_benchmark(presentation_app):
    app, auth = presentation_app
    baseline = set(process_sample())
    children = set()
    runner = None
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        base = f'http://127.0.0.1:{listener.getsockname()[1]}'
        server = uvicorn.Server(uvicorn.Config(app, log_level='warning', timeout_keep_alive=1,
                                              timeout_graceful_shutdown=5))
        serve = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with httpx.AsyncClient(base_url=base, timeout=55, trust_env=False) as http:
                for _ in range(250):
                    if server.started or serve.done():
                        break
                    await asyncio.sleep(.02)
                assert server.started
                app.state.browser_sessions._reader = read_fixture
                demo = (await http.post('/api/browser-demo/session', headers=auth, json={
                    'project_name': 'Example',
                })).json()
                sid = UUID(demo['session_id'])

                async def act(action, **kwargs):
                    result = await browser_action(http, auth, sid, action, **kwargs)
                    assert result['status'] == 'ok', result
                    return result

                controller = app.state.browser_voice
                controller.presentations = None
                m3 = await act('open')
                children.update(set(process_sample()) - baseline)
                m3_scroll, version = [], m3['page']['version']
                for _ in range(3):
                    result = await act('scroll', version=version, pixels=180)
                    version = result['page']['version']
                    m3_scroll.append(result['duration_ms'])
                await act('close')
                controller.presentations = app.state.presentations
                runner = await asyncio.create_subprocess_exec(
                    'node', str(ROOT / 'tests/browser/presentation_probe.cjs'), f'{base}/presentation?session={sid}',
                    cwd=ROOT, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                )

                async def expect(label, seconds=30):
                    line = await asyncio.wait_for(runner.stdout.readline(), seconds)
                    assert line.decode().strip() == label, line.decode().strip()

                async def viewer(command):
                    runner.stdin.write((command + '\n').encode())
                    await runner.stdin.drain()
                    await expect(command)

                await expect('ready')
                opened = await act('open')
                children.update(set(process_sample()) - baseline)
                assert opened['presentation']['status'] == 'rendered' and opened['presentation']['viewer_render_ms'] > 0
                await viewer('image')
                state = app.state.presentations.channels[sid]
                revision = state.latest.revision
                idle_before = {key: value for key, value in process_sample().items() if key not in baseline}
                idle_start = time.perf_counter()
                await asyncio.sleep(1.0)
                idle = usage(idle_before, {k:v for k,v in process_sample().items() if k not in baseline},
                             time.perf_counter() - idle_start)
                assert state.latest.revision == revision
                previous = opened['page']['version']
                active_at, active_before = time.perf_counter(), process_sample()
                scrolled = []
                for _ in range(3):
                    result = await act('scroll', version=previous, pixels=180)
                    assert result['presentation']['status'] == 'rendered'
                    previous = result['page']['version']
                    scrolled.append(result)
                active_seconds = time.perf_counter() - active_at
                active = usage(active_before, {k:v for k,v in process_sample().items() if k not in baseline}, active_seconds)
                assert state.latest.revision == revision + 3
                await viewer('reload')
                read = await act('read', section='README')
                assert read['presentation']['revision'] == revision + 3
                setup = next(item for item in read['page']['links'] if item['url'].endswith('#setup'))
                selected = await act('click', version=read['page']['version'], ref=setup['ref'])
                assert selected['page']['url'].endswith('#setup') and selected['presentation']['status'] == 'rendered'
                heading = next(item for item in selected['page']['headings'] if item['text'] == 'Quick start (Windows)')
                marked = await act('highlight', version=selected['page']['version'], ref=heading['ref'])
                assert marked['presentation']['revision'] == selected['presentation']['revision'] + 1
                returned = await act('back', version=marked['page']['version'])
                assert returned['page']['url'] == ROOT_URL and returned['presentation']['status'] == 'rendered'
                await act('close')
                await viewer('closed')
                assert state.latest.packet is None
                await http.post(f'/api/meetings/{sid}/leave', headers=auth)
                print('M4 viewport sample:', json.dumps({
                    'm3_open_ms': m3['duration_ms'], 'm3_scroll_ms': m3_scroll,
                    'm4_open_ms': opened['duration_ms'], 'open_frame': opened['presentation'],
                    'scroll_ms': [item['duration_ms'] for item in scrolled],
                    'scroll_frames': [item['presentation'] for item in scrolled],
                    'scroll_wire_bytes_per_second': round(sum(item['presentation']['bytes'] for item in scrolled) / active_seconds),
                    'idle': idle, 'active': active,
                }, sort_keys=True))
        finally:
            if runner is not None and runner.returncode is None:
                runner.stdin.write(b'quit\n')
                try:
                    async with asyncio.timeout(8):
                        await runner.wait()
                except TimeoutError:
                    runner.terminate()
                    await runner.wait()
            server.should_exit = True
            await asyncio.wait_for(serve, 12)
        for _ in range(10):
            if not live_processes(children):
                break
            await asyncio.sleep(.1)
        assert not live_processes(children)
