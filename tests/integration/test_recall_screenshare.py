import asyncio
import datetime as dt
import ipaddress
import json
import os
import socket
import ssl
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest
import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from fastapi.testclient import TestClient
from pydantic import SecretStr
from starlette.websockets import WebSocketDisconnect

from app.browser.recall_share_api import COOKIE
from app.config.settings import ROOT, Settings
from app.integrations.recall import RecallClient
from app.main import create_app
from app.storage.history import Enrollment
from scripts.browser_demo import live_processes, process_sample, usage
from tests.integration.test_api import FakeLiveKit
from tests.integration.test_browser_presentation import read_fixture
from tests.integration.test_browser_voice import ROOT_URL
from tests.unit.test_recall_screenshare import enabled, heard, tool_context, voice_agent


@pytest.fixture
def share_settings(settings, monkeypatch):
    if os.environ.get('MEETING_AGENT_M5_HOSTED_PROBE') == '1':
        hosted = Settings(_env_file=ROOT / '.env')
        assert hosted.supabase_persistence_enabled
        return enabled(settings).model_copy(update={'supabase_owner_id': hosted.supabase_owner_id,
                                                    'supabase_db_dsn': hosted.supabase_db_dsn})
    owner = uuid4()
    project = {'name': 'Meeting Agent', 'description': '', 'exact': True, 'links': [
        {'key': 'repo', 'type': 'github', 'label': 'Example', 'url': ROOT_URL},
    ]}
    repo = SimpleNamespace(owner_id=owner, open=AsyncMock(), close=AsyncMock(),
                           projects=AsyncMock(return_value=[project]), search_projects=AsyncMock(return_value=[project]))
    monkeypatch.setattr('app.main.PostgresRepository', lambda *_: repo)
    return enabled(settings).model_copy(update={'supabase_owner_id': owner, 'supabase_db_dsn': SecretStr('test')})


def auth(settings):
    return {'Authorization': 'Bearer ' + settings.admin_api_key.get_secret_value()}


def mock_recall(client):
    departed = set()

    async def leave(bot_id):
        departed.add(bot_id)

    async def status(bot_id):
        return {'status_changes': [{'code': 'call_ended' if bot_id in departed else 'in_call_recording'}]}

    return SimpleNamespace(start_screenshare=client.start_screenshare, stop_screenshare=client.stop_screenshare,
                           leave=AsyncMock(side_effect=leave), status=AsyncMock(side_effect=status),
                           final_transcript=AsyncMock(return_value=None),
                           create=AsyncMock(side_effect=AssertionError('M5 must never create a new bot')))


async def seed(app, bot, *, platform='meet.google.com'):
    sid = uuid4()
    await app.state.store.create(str(sid), 'meeting', 600, persona='adam',
        meeting_url=f'https://{platform}/abc-defg-hij',
        enrollment=Enrollment(app.state.archive_repository.owner_id, None, False, 30))
    await app.state.store.update(str(sid), 'in_call_recording', str(bot))
    await app.state.lk.ensure({'id': str(sid)})
    return sid


def test_remote_https_routes_cookie_origin_and_teardown(share_settings):
    settings = share_settings
    recall = SimpleNamespace(start_screenshare=AsyncMock(), stop_screenshare=AsyncMock(), leave=AsyncMock(),
                             status=AsyncMock(return_value={'status_changes': [{'code': 'call_ended'}]}),
                             final_transcript=AsyncMock())
    app = create_app(settings, FakeLiveKit(), recall, archive_writes=False)
    origin = settings.public_base_url
    with TestClient(app, base_url='http://127.0.0.1', client=('127.0.0.1', 5050)) as client:
        sid = client.portal.call(seed, app, uuid4())

        def command(action):
            return client.post(f'/api/meetings/{sid}/screen-share/{action}', headers=auth(settings))

        assert client.post(f'/api/meetings/{sid}/screen-share/start').status_code == 401
        assert client.post(f'{origin}/api/meetings/{sid}/screen-share/start', headers=auth(settings)).status_code == 404
        assert client.get(f'{origin}/api/meetings/{sid}', headers=auth(settings)).status_code == 404
        assert command('start').json()['state'] == 'STARTING'
        url = recall.start_screenshare.call_args.args[1]
        token = urlsplit(url).fragment
        redeem = f'{origin}/api/presentation/recall/redeem'
        payload = {'bootstrap': token}
        assert client.post(redeem, json=payload).status_code == 403
        assert client.post(redeem, headers={'Origin': 'https://wrong.example'}, json=payload).status_code == 403
        assert client.post(redeem.replace('https:', 'http:'), headers={'Origin': origin}, json=payload).status_code == 403
        page = client.get(url.split('#')[0])
        assert page.status_code == 200
        assert page.headers['referrer-policy'] == 'no-referrer'
        assert 'microphone=()' in page.headers['permissions-policy']
        assert client.get(origin + '/dashboard').status_code == 404
        assert client.get(origin + '/json/list').status_code == 404
        response = client.post(redeem, headers={'Origin': origin}, json=payload)
        cookie = response.headers['set-cookie']
        assert response.status_code == 200 and all(flag in cookie for flag in ('HttpOnly', 'Secure', 'SameSite=strict'))
        assert token not in cookie and token not in response.text
        assert client.post(redeem, headers={'Origin': origin}, json=payload).status_code == 401
        path = response.json()['socket']
        wss = origin.replace('https:', 'wss:') + path
        credential = response.cookies[COOKIE]
        ws_headers = {'Origin': origin, 'Cookie': f'{COOKIE}={credential}'}
        with pytest.raises(WebSocketDisconnect), client.websocket_connect(wss, headers={'Origin': origin,
                'Cookie': f'{COOKIE}={token}'}):
            pass
        with pytest.raises(WebSocketDisconnect), client.websocket_connect(wss.rsplit('/', 1)[0] + '/' + str(uuid4()),
                headers=ws_headers):
            pass
        with client.websocket_connect(wss, headers=ws_headers) as peer:
            assert peer.receive_json()['type'] == 'ready'
            assert peer.receive_json()['type'] == 'waiting'
            assert command('status').json()['state'] == 'ACTIVE'
            assert client.post(f'/api/meetings/{sid}/leave', headers=auth(settings)).status_code == 200
            with pytest.raises(WebSocketDisconnect) as closed:
                peer.receive_json()
            assert closed.value.code == 4004
        recall.stop_screenshare.assert_awaited_once()
        with pytest.raises(WebSocketDisconnect), client.websocket_connect(wss, headers=ws_headers):
            pass


def issue_test_certificate(directory):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, '127.0.0.1')])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(minutes=1))
            .not_valid_after(now + dt.timedelta(hours=1)).add_extension(
                x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]), critical=False)
            .sign(key, hashes.SHA256()))
    certfile, keyfile = directory / 'test-tls.pem', directory / 'test-key.pem'
    certfile.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    keyfile.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                          serialization.NoEncryption()))
    return str(certfile), str(keyfile)


async def test_real_chromium_recall_screen_share_simulation(share_settings, tmp_path):
    pytest.importorskip('mcp')
    if not (ROOT / 'node_modules' / '@playwright' / 'mcp' / 'cli.js').is_file():
        pytest.skip('Install the locked Playwright runtime')
    hosted = os.environ.get('MEETING_AGENT_M5_HOSTED_PROBE') == '1'
    baseline = set(process_sample())
    subprocesses = set()
    bot = uuid4()
    calls = []
    mock_media = {'camera': object()}
    started = mock_dispatch_ms = 0

    def mock_output(request):
        nonlocal mock_dispatch_ms
        if request.url.path != f'/api/v1/bot/{bot}/output_media/':
            return httpx.Response(404)
        body = json.loads(request.content)
        calls.append((request.method, body))
        if request.method == 'POST':
            mock_dispatch_ms = (time.perf_counter() - started) * 1000
            mock_media.update(body)
            return httpx.Response(200, json={})
        assert body == {'screenshare': True}
        mock_media.pop('screenshare')
        return httpx.Response(204)

    cert, key = issue_test_certificate(tmp_path)
    runner = None
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        origin = f'https://127.0.0.1:{listener.getsockname()[1]}'
        settings = share_settings.model_copy(update={'public_base_url': origin, 'api_base_url': origin,
                                                    'browser_headless': True})
        async with httpx.AsyncClient(transport=httpx.MockTransport(mock_output)) as provider, \
                httpx.AsyncClient(base_url=origin, verify=ssl.create_default_context(cafile=cert),
                                  timeout=55, trust_env=False) as http:
            recall = mock_recall(RecallClient(provider, settings))
            app = create_app(settings, FakeLiveKit(), recall, archive_writes=False)
            server = uvicorn.Server(uvicorn.Config(app, log_level='warning', ssl_certfile=cert, ssl_keyfile=key,
                                                  timeout_graceful_shutdown=5))
            serving = asyncio.create_task(server.serve(sockets=[listener]))
            try:
                async with asyncio.timeout(25):
                    while not server.started:  # noqa: ASYNC110 - uvicorn exposes only a polling flag
                        await asyncio.sleep(.04)
                if not hosted:
                    app.state.browser_sessions._reader = read_fixture
                sid = await seed(app, bot)
                agent = voice_agent(settings, http, sid)
                tools = agent.recall_share_tools
                runner = await asyncio.create_subprocess_exec(
                    'node', str(ROOT / 'tests/browser/recall_presentation_probe.cjs'), cwd=ROOT,
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)

                async def line():
                    return (await asyncio.wait_for(runner.stdout.readline(), 35)).decode().strip()

                async def send(command):
                    runner.stdin.write((command + '\n').encode())
                    await runner.stdin.drain()
                    return await line()

                assert await line() == 'listening'
                command = 'يا آدم ممكن تعرض المتصفح لكل اللي في الميتنج'
                heard(agent, 'start', command)
                started = time.perf_counter()
                accepted = (await tools.start_screen_share(tool_context('gemini-start'), command, True)).output
                assert accepted['state'] == 'STARTING' and accepted['recall_start_accepted']
                assert set(mock_media) == {'camera', 'screenshare'}
                bootstrap_url = mock_media['screenshare']['config']['url']
                assert await send(bootstrap_url) == 'ready'

                async def act(action, **kwargs):
                    heard(agent, action, f'Adam, please {action} the project browser.')
                    result = await agent.browser_tools.control_project_browser(tool_context('gemini-' + action),
                                                                               action, **kwargs)
                    assert result.output.get('status') == 'ok', result.output.get('error')
                    return result.output

                opened = await act('open', project_name='Meeting Agent')
                assert await send('image') == 'image'
                expected = 'https://github.com/amr-ai/Meeting-Agent' if hosted else ROOT_URL
                assert opened['page']['url'].casefold() == expected.casefold()
                assert opened['presentation']['status'] == 'rendered'
                assert 'excerpt' in opened['page']
                read = await act('read', section='README')
                assert read['page']['excerpt'] and read['presentation']['revision'] == opened['presentation']['revision']
                subprocesses.update(set(process_sample()) - baseline)
                initial_metrics = json.loads(await send('metrics'))
                idle_started, idle_before = time.perf_counter(), process_sample()
                await asyncio.sleep(1)
                idle_seconds = time.perf_counter() - idle_started
                idle = usage(idle_before, process_sample(), idle_seconds)
                after_idle = json.loads(await send('metrics'))
                assert after_idle['frames'] == initial_metrics['frames']
                start_active, active_before = time.perf_counter(), process_sample()
                canonical, _, _ = await app.state.browser_sessions.voice_scope(
                    app.state.store, app.state.archive_repository, sid)
                display = app.state.presentations.channels[canonical]
                previous_png = display.latest.packet[8:]
                scrolled = await act('scroll', pixels=200)
                assert display.latest.packet[8:] != previous_png
                target = scrolled['page']['headings'][0]
                marked = await act('highlight', version=scrolled['page']['version'], ref=target['ref'])
                active = usage(active_before, process_sample(), time.perf_counter() - start_active)
                after_actions = json.loads(await send('metrics'))
                assert after_actions['frames'] == after_idle['frames'] + 2
                assert marked['presentation']['revision'] == scrolled['presentation']['revision'] + 1
                assert await send('reload') == 'reload'
                checked = (await tools.get_screen_share_status(tool_context('gemini-status'))).output
                assert checked['state'] == 'ACTIVE' and checked['viewer_connected']
                assert checked['participant_visibility'] == 'unverified'
                # Ordinary speech and explicit speech-stop do not stop the outgoing output.
                heard(agent, 'question', 'Adam, what should we discuss next?')
                assert agent.gate.decide()[0]
                agent.stop_speech()
                assert len(calls) == 1
                command = 'Adam, please stop sharing the screen with the meeting'
                assert not agent.gate.is_stop_request(command)
                heard(agent, 'stop', command)
                stop_started = time.perf_counter()
                ended = (await tools.stop_screen_share(tool_context('gemini-stop'), command, True)).output
                assert ended['state'] == 'IDLE' and set(mock_media) == {'camera'}
                assert await send('ended') == 'ended'
                stop_confirmed_ms = (time.perf_counter() - stop_started) * 1000
                heard(agent, 'after', 'Adam, are you still there?')
                assert agent.gate.decide()[0]
                assert str(sid) in app.state.lk.rooms
                recall.create.assert_not_called()
                await act('close')
                stopped = await http.post(f'/api/meetings/{sid}/leave', headers=auth(settings))
                assert stopped.status_code == 200 and str(sid) not in app.state.lk.rooms
                assert [method for method, _ in calls] == ['POST', 'DELETE']
                print('M5 local sample:', json.dumps({
                    'catalog': 'hosted-read-only' if hosted else 'fixture',
                    'tool_to_mock_recall_ms': round(mock_dispatch_ms, 2),
                    'viewer_redeem_ms': round(initial_metrics['redeemMs'], 2),
                    'viewer_navigation_to_ready_ms': round(initial_metrics['readyMs'], 2),
                    'stop_to_viewer_blank_ms': round(stop_confirmed_ms, 2),
                    'idle_image_bytes_per_second': round((after_idle['bytes'] - initial_metrics['bytes']) / idle_seconds),
                    'active_image_bytes_per_second': round((after_actions['bytes'] - after_idle['bytes']) /
                                                           active['sample_seconds']),
                    'open_ms': opened['duration_ms'], 'open': opened['presentation'],
                    'scroll_ms': scrolled['duration_ms'], 'scroll': scrolled['presentation'],
                    'highlight_ms': marked['duration_ms'], 'highlight': marked['presentation'],
                    'idle': idle, 'active': active,
                }, sort_keys=True))
            finally:
                if runner is not None and runner.returncode is None:
                    runner.stdin.write(b'quit\n')
                    try:
                        await asyncio.wait_for(runner.wait(), 8)
                    except TimeoutError:
                        runner.terminate()
                        await runner.wait()
                await http.aclose()
                server.should_exit = True
                await asyncio.wait_for(serving, 20)
    for _ in range(25):
        if not live_processes(subprocesses):
            break
        await asyncio.sleep(.1)
    assert subprocesses and not live_processes(subprocesses)
