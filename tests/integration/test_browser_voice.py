import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import SecretStr

from app.browser.presentation import Presentations
from app.browser.sandbox import BrowserDenied, Document
from app.browser.service import BrowserSessions
from app.browser.voice_api import BrowserCommand
from app.config.settings import ROOT
from app.main import create_app
from app.storage.history import Enrollment
from scripts.browser_demo import live_processes, process_sample
from tests.integration.test_api import FakeLiveKit

ROOT_URL = 'https://github.com/example/fixture'
HTML = b'''<!doctype html><title>Voice browser fixture</title><style>section{min-height:900px}</style>
<main><h1>Example repository</h1><button type="button">README</button><article>
<h2>Project overview</h2><p>Grounded overview from the README.</p>
<a href="#setup">Quick start (Windows)</a><a href="/example/fixture/next">Next document</a>
<a href="#">Next document</a>
<a href="http://127.0.0.1/private">Blocked address</a>
<section id="setup"><h3>Quick start (Windows)</h3><p>Run the fixture locally.</p></section>
<section><h3>Details</h3><p>Further inspected content.</p></section></article></main>'''


@pytest.fixture
async def browser_api(settings, monkeypatch):
    owner = uuid4()
    project = {'name': 'Example', 'description': '', 'exact': True, 'links': [
        {'key': 'repo', 'type': 'github', 'label': 'Example repository', 'url': ROOT_URL},
    ]}
    repository = SimpleNamespace(owner_id=owner, open=AsyncMock(), close=AsyncMock(),
                                 search_projects=AsyncMock(return_value=[project]),
                                 projects=AsyncMock(return_value=[project]))
    monkeypatch.setattr('app.main.PostgresRepository', lambda *_: repository)
    monkeypatch.setattr('app.main.ArchiveSync', lambda *_: SimpleNamespace(start=lambda: None, close=AsyncMock()))
    settings = settings.model_copy(update={'browser_mcp_enabled': True, 'browser_voice_enabled': True,
        'browser_voice_local_demo': True, 'supabase_persistence_enabled': True,
        'supabase_owner_id': owner, 'supabase_db_dsn': SecretStr('test')})
    recall = SimpleNamespace(create=AsyncMock(side_effect=AssertionError('Recall must not run')))
    lk = FakeLiveKit()
    app = create_app(settings, lk, recall)
    headers = {'Authorization': 'Bearer ' + settings.admin_api_key.get_secret_value()}
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        base_url='http://127.0.0.1', transport=httpx.ASGITransport(app, client=('127.0.0.1', 5555)),
    ) as client:
        yield app, client, headers, lk, recall


async def browser_action(client, headers, sid, action, **kwargs):
    response = await client.post(f'/api/meetings/{sid}/browser/{uuid4()}', headers=headers,
                                 json={'action': action, **kwargs})
    assert response.status_code == 200
    return response.json()


async def test_chat_link_must_be_posted_and_inside_registered_github_scope():
    sessions = BrowserSessions()
    slot = uuid4()
    chat = [{'direction': 'incoming', 'content': f'Docs {ROOT_URL}/blob/main/README.md'}]
    store = SimpleNamespace(rows=AsyncMock(side_effect=lambda *_: list(reversed(chat))))
    repository = SimpleNamespace(projects=AsyncMock(return_value=[{'links': [
        {'key': 'repo', 'type': 'github', 'url': ROOT_URL},
    ]}]))
    try:
        browser, destination = await sessions.open_chat(store, repository, slot, slot, None, '')
        assert browser.scope.root == ROOT_URL and destination.endswith('/blob/main/README.md')
        chat.append({'direction': 'incoming', 'content': 'https://example.com/other'})
        with pytest.raises(BrowserDenied, match='outside the approved'):
            await sessions.open_chat(store, repository, slot, slot, None, '')
        with pytest.raises(BrowserDenied, match='No matching link'):
            await sessions.open_chat(store, repository, slot, slot, None, ROOT_URL + '/issues')
        chat.append({'direction': 'incoming', 'content': f'{ROOT_URL}/issues {ROOT_URL}/pulls'})
        with pytest.raises(BrowserDenied, match='multiple links'):
            await sessions.open_chat(store, repository, slot, slot, None, '')
        _, requested = await sessions.open_chat(store, repository, slot, slot, None, ROOT_URL + '/issues')
        assert requested == ROOT_URL + '/issues'
    finally:
        await sessions.close()


async def test_default_browser_api_is_absent(settings):
    app = create_app(settings)
    assert all('/browser' not in path for path in app.openapi()['paths'])


async def test_explicit_voice_project_switch_validates_the_new_scope_before_closing():
    repo = SimpleNamespace(search_projects=AsyncMock(side_effect=lambda name: [{
        'name': name, 'description': '', 'exact': True, 'links': [
            {'type': 'github', 'key': 'repo', 'label': 'GitHub', 'url': f'https://github.com/example/{name}'},
        ],
    }]))
    sessions = BrowserSessions()
    canonical = uuid4()
    try:
        original = await sessions.open_voice(repo, canonical, None, None, 'fixture', None)
        with pytest.raises(BrowserDenied, match='outside the registered'):
            await sessions.open_voice(repo, canonical, None, None, 'second', None, ROOT_URL)
        assert sessions.current(canonical) is original and not original.closed
        current = await sessions.open_voice(repo, canonical, None, None, 'second', None)
        assert original.closed and sessions.current(canonical) is current
        assert current.scope.root == 'https://github.com/example/second'
    finally:
        await sessions.close()


async def test_live_context_marks_chat_link_without_opening_or_exposing_chat(browser_api):
    app, client, headers, _, _ = browser_api
    sid, other = [str(uuid4()) for _ in range(2)]
    owner = app.state.archive_repository.owner_id
    for active, scope in ((sid, owner), (other, uuid4())):
        await app.state.store.create(active, 'meeting', 600, enrollment=Enrollment(scope, None, False, 30),
                                     meeting_url='https://meet.google.com/abc-defg-hij')
    path = f'/api/meetings/{sid}/live-context'
    assert (await client.get(path, headers=headers)).json()['browser_chat_link'] == 'none'
    for timestamp, content, expected in [(1, ROOT_URL, 'single'), (2, f'{ROOT_URL}/issues {ROOT_URL}/pulls', 'multiple')]:
        await app.state.store.execute('''INSERT INTO meeting_chat_messages
            (id,meeting_id,bot_id,participant_name,content,direction,event_time,received_at,source,metadata,
             processing_status,delivery_status) VALUES (?,?,?,?,?,'incoming',?,?,'fixture','{}','handled','observed')''',
            (str(uuid4()), sid, 'test-bot', 'Test speaker', content, timestamp, timestamp))
        feed = await client.get(path, headers=headers)
        assert feed.json()['browser_chat_link'] == expected and ROOT_URL not in feed.text
    assert 'browser_chat_link' not in (await client.get(f'/api/meetings/{other}/live-context', headers=headers)).json()
    assert not app.state.browser_sessions._sessions


async def test_chromium_walkthrough_requires_a_distinct_viewer_ack_for_each_heading(browser_api):
    if not (ROOT / 'node_modules' / '@playwright' / 'mcp' / 'cli.js').is_file():
        pytest.skip('Install the locked Node browser dependencies')
    app, client, headers, _, _ = browser_api
    app.state.browser_voice.presentations = Presentations()
    sid = (await client.post('/api/browser-demo/session', headers=headers,
                             json={'project_name': 'Example'})).json()['session_id']
    # The setup heading starts well below the 720px viewport.
    html = HTML.replace(b'<section id="setup">', b'<section><h2>Architecture</h2><p>Local notes.</p></section>'
                        b'<section id="setup">')

    async def reader(scope, url):
        return Document(scope.authorize(url), html)

    app.state.browser_sessions._reader = reader
    before_browser = set(process_sample())
    opened = await browser_action(client, headers, sid, 'open')
    assert opened['status'] == 'ok', opened
    browser_processes = set(process_sample()) - before_browser
    assert browser_processes
    controller = app.state.browser_voice
    canonical = UUID(sid)
    display = controller.presentations.channel(canonical)
    unseen = await browser_action(client, headers, sid, 'start_tour')
    assert unseen['tour']['paused'] and 'viewport' not in unseen
    assert unseen['presentation']['status'] == 'no_viewer'
    viewer = display.connect(canonical)

    async def move(action, **kwargs):
        before = display.latest.revision
        task = asyncio.create_task(controller.execute(canonical, uuid4(), BrowserCommand(action=action, **kwargs)))
        try:
            async with asyncio.timeout(10):
                while display.latest.revision == before and not task.done():
                    notification = asyncio.create_task(display.changed.wait())
                    try:
                        await asyncio.wait({task, notification}, return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        notification.cancel()
                        await asyncio.gather(notification, return_exceptions=True)
            if task.done():
                pytest.fail(f'Operation finished without publishing a new frame: {task.result()}')
            assert display.latest.packet and not task.done()
            assert not display.ack(viewer, before, 1)
            assert not task.done()
            viewer.sent = display.latest.revision
            assert display.ack(viewer, display.latest.revision, 1)
            return await task
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    first = await move('resume_tour')
    assert first['viewport']['heading'] == 'Project overview'
    assert first['page']['evidence_scope'] == 'semantic_snapshot'
    assert first['tour']['count'] == 3
    assert (await client.get(f'/api/meetings/{sid}/runtime-context')).status_code == 401
    runtime = (await client.get(f'/api/meetings/{sid}/runtime-context', headers=headers)).json()
    assert runtime['browser_open'] and runtime['walkthrough']['index'] == 1
    second = await move('next_section', version=first['viewport']['version'])
    assert second['viewport']['heading'] == 'Architecture'
    stale = await browser_action(client, headers, sid, 'next_section', version=first['viewport']['version'])
    assert stale['status'] == 'denied'
    pause = await browser_action(client, headers, sid, 'pause_tour')
    assert pause['paused']
    resumed = await move('resume_tour')
    assert resumed['viewport']['heading'] == 'Architecture'
    third = await move('next_section', version=resumed['viewport']['version'])
    assert third['viewport']['heading'] == 'Quick start (Windows)'
    assert third['presentation']['revision'] > first['presentation']['revision']
    finished = await browser_action(client, headers, sid, 'finish_tour', version=third['viewport']['version'])
    assert finished['tour_complete']
    for step in (first, second, resumed, third):
        frame = step['presentation']
        print(f"M8 {step['tour']['index']}: capture {frame['capture_ms']} ms, "
              f"publish {frame['publish_ms']} ms, frame {frame['bytes']} bytes")
    assert (await browser_action(client, headers, sid, 'close'))['closed']
    for _ in range(10):
        if not live_processes(browser_processes):
            break
        await asyncio.sleep(.1)
    assert not live_processes(browser_processes)


async def test_loopback_demo_and_actual_mcp_voice_actions(browser_api):
    pytest.importorskip('mcp')
    if not (ROOT / 'node_modules' / '@playwright' / 'mcp' / 'cli.js').is_file():
        pytest.skip('Install the locked Node browser dependencies')
    app, client, headers, lk, recall = browser_api

    async def reader(scope, url):
        return Document(scope.authorize(url), HTML)

    app.state.browser_sessions._reader = reader
    payload = {'project_name': 'Example'}
    assert (await client.post('/api/browser-demo/session', json=payload)).status_code == 401
    assert (await client.post('/api/browser-demo/session', json=payload,
                              headers={**headers, 'X-Forwarded-For': '127.0.0.1'})).status_code == 404
    demo = await client.post('/api/browser-demo/session', headers=headers, json=payload)
    assert demo.status_code == 201
    sid, bridge = demo.json()['session_id'], demo.json()['bridge_path']
    assert bridge.startswith('/bridge?persona=adam&mic=1#')
    token = bridge.split('#', 1)[1]
    rejected = await client.post('/api/bridge/session', json={'token': token}, headers={'Host': 'external.example'})
    assert rejected.status_code == 404
    assert (await client.post('/api/bridge/session', json={'token': token})).status_code == 200
    assert sid in lk.rooms
    recall.create.assert_not_awaited()
    path = f'/api/meetings/{sid}/browser/{uuid4()}'
    assert (await client.post(path, json={'action': 'open'})).status_code == 401
    assert (await client.post(path, headers=headers, json={'action': 'evaluate'})).status_code == 422

    baseline = set(process_sample())
    timings = {}

    async def act(action, **kwargs):
        response = await browser_action(client, headers, sid, action, **kwargs)
        assert response['status'] == 'ok', response
        timings.setdefault(action, []).append(response['duration_ms'])
        return response

    opened = (await act('open'))['page']
    assert opened['url'] == ROOT_URL and 'Voice browser fixture' == opened['title']
    assert all('127.0.0.1' not in link['url'] for link in opened['links'])
    children = process_sample().keys() - baseline
    assert len(children) > 1
    read = (await act('read', section='README'))['page']
    assert read['requested_section_found'] and 'Grounded overview from the README.' in read['excerpt']
    start = next(link for link in read['links'] if link['url'].endswith('#setup'))
    selected = (await act('click', version=read['version'], ref=start['ref'], section='Quick start'))['page']
    assert selected['url'].endswith('#setup') and 'Run the fixture locally.' in selected['excerpt']
    # Relative movement follows the current view even when Gemini supplies no revision.
    scrolled = (await act('scroll', pixels=180))['page']
    stale = await browser_action(client, headers, sid, 'back', version=selected['version'])
    assert stale['status'] == 'denied' and stale['code'] == 'stale_view'
    heading = next(item for item in scrolled['headings'] if item['text'] == 'Quick start (Windows)')
    highlight = (await act('highlight', version=scrolled['version'], ref=heading['ref']))['page']
    assert highlight['version'] != scrolled['version']
    heading = next(item for item in highlight['headings'] if item['text'] == 'Quick start (Windows)')
    clear = (await act('clear_highlight', version=highlight['version'], ref=heading['ref']))['page']
    back = (await act('back', version=clear['version']))['page']
    assert back['url'] == ROOT_URL
    link = (await act('click', link_text='Next document'))['page']
    assert link['url'] == ROOT_URL + '/next'
    back = (await act('back'))['page']
    outside = await browser_action(client, headers, sid, 'navigate', version=back['version'],
                                   url='http://127.0.0.1/private')
    assert outside['status'] == 'denied'
    navigated = (await act('navigate', version=back['version'], url=ROOT_URL + '/next'))['page']
    assert navigated['url'] == ROOT_URL + '/next'
    back = (await act('back', version=navigated['version']))['page']
    assert back['url'] == ROOT_URL
    new = (await act('open_tab', version=back['version'], url=ROOT_URL + '/next'))['page']
    tabs = await act('list_tabs')
    assert len(tabs['tabs']) == 2 and tabs['version'] == new['version']
    old = (await act('select_tab', version=tabs['version'], tab_index=0))['page']
    assert old['url'] == ROOT_URL
    assert len((await act('close_tab', version=old['version'], tab_index=1))['tabs']) == 1
    await app.state.store.execute('''INSERT INTO meeting_chat_messages
        (id,meeting_id,bot_id,participant_name,content,direction,event_time,received_at,source,metadata,
         processing_status,delivery_status) VALUES (?,?,?,?,?,'incoming',0,0,'fixture','{}','handled','observed')''',
        (str(uuid4()), sid, 'test-bot', 'Test speaker', ROOT_URL + '/next'))
    posted = (await act('open', source='chat'))['page']
    assert posted['url'] == ROOT_URL + '/next'
    assert (await act('close'))['closed']
    for _ in range(10):
        if not live_processes(children):
            break
        await asyncio.sleep(.1)
    assert not live_processes(children)
    assert (await browser_action(client, headers, sid, 'read'))['status'] == 'denied'
    assert (await client.post(f'/api/meetings/{sid}/leave', headers=headers)).status_code == 200
    assert sid not in lk.rooms
    print('M3 fixture browser milliseconds:', json.dumps(timings, sort_keys=True))


async def test_canonical_scope_and_stop_during_cold_start(browser_api):
    app, client, headers, _, _ = browser_api
    first, second = uuid4(), uuid4()
    live = app.state.archive_repository.owner_id
    enrollment = Enrollment(live, None, False, 30)
    for sid in (first, second):
        await app.state.store.create(str(sid), 'meeting', 600, enrollment=enrollment,
                                     meeting_url='https://meet.google.com/abc-defg-hij')
    controller = app.state.browser_voice
    owners = [await controller.sessions.voice_scope(controller.store, controller.repository, sid)
              for sid in (first, second)]
    assert owners[0][0] == owners[1][0]
    outsiders = uuid4()
    await app.state.store.create(str(outsiders), 'meeting', 600, enrollment=Enrollment(uuid4(), None, False, 30),
                                 meeting_url='https://meet.google.com/abc-defg-hij')
    assert (await browser_action(client, headers, outsiders, 'open'))['status'] == 'denied'

    started = asyncio.Event()

    async def delayed_read(scope, url):
        started.set()
        await asyncio.Future()

    controller.sessions._reader = delayed_read
    route = f'/api/meetings/{first}/browser/{uuid4()}'
    op = asyncio.create_task(client.post(route, headers=headers, json={'action': 'open'}))
    try:
        await asyncio.wait_for(started.wait(), 2)
        assert (await client.get('/health')).status_code == 200 and not op.done()
        assert (await client.delete(route, headers=headers)).json()['status'] == 'cancelled'
        assert (await asyncio.wait_for(op, 3)).json()['status'] == 'cancelled'
        assert not controller.sessions._sessions
        assert (await client.post(route, headers=headers, json={'action': 'open'})).json()['status'] == 'cancelled'
        started.clear()
        close_during_open = asyncio.create_task(browser_action(client, headers, first, 'open'))
        try:
            await asyncio.wait_for(started.wait(), 2)
            assert (await browser_action(client, headers, first, 'close'))['closed']
            assert (await close_during_open)['status'] == 'cancelled'
            assert not controller.sessions._sessions
        finally:
            close_during_open.cancel()
            await asyncio.gather(close_during_open, return_exceptions=True)
    finally:
        op.cancel()
        await asyncio.gather(op, return_exceptions=True)
