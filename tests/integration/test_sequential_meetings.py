import asyncio
import os
import time
from itertools import permutations
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import SecretStr

from app.agent.gating import ResponseGate
from app.agent.personas import PERSONAS
from app.browser.sandbox import Document
from app.browser.voice_api import PageTour
from app.config.settings import ROOT
from app.main import create_app, supervise_once
from app.meeting import sequential
from scripts.browser_demo import live_processes, process_sample
from tests.integration.test_api import FakeLiveKit, FakeRecall
from tests.integration.test_browser_voice import HTML, browser_action
from tests.unit.test_recall_screenshare import enabled, heard, tool_context, voice_agent
from tests.unit.test_security import signed_headers

ORIGIN = 'http://127.0.0.1'
URL = 'https://meet.google.com/abc-defg-hij'
REPO = 'https://github.com/amr-ai/Meeting-Agent'
LOCAL = {'Origin': ORIGIN, 'X-Meeting-Dashboard': '1'}


class RecallSimulation(FakeRecall):
    def __init__(self):
        self.bots = {}
        self.hold_departure = set()
        self.lobby = set()
        self.reject = set()
        self.calls = []
        self.max_bots = 0

    async def create(self, url, bridge, *, bot_name=None):
        self.calls.append(('create', bot_name))
        assert url == URL or url.startswith('https://zoom.us/j/')
        assert bot_name and bridge.startswith('https://')
        if bot_name in self.reject:
            self.reject.remove(bot_name)
            raise httpx.HTTPStatusError('Fixture rejected', request=httpx.Request('POST', 'https://example.com'),
                                        response=httpx.Response(400))
        active = sum(not any(code in sequential.DEPARTED for code in codes) for codes in self.bots.values())
        self.max_bots = max(self.max_bots, active + 1)
        assert self.max_bots == 1
        bot = str(uuid4())
        admitted = 'recording_permission_allowed' if bot_name == 'Khaled' else 'in_call_recording'
        self.bots[bot] = ['joining_call', 'in_waiting_room' if bot_name in self.lobby else admitted]
        return {'id': bot}

    async def leave(self, bot):
        self.calls.append(('leave', bot))
        if bot not in self.hold_departure:
            self.confirm_departure(bot)

    def confirm_departure(self, bot):
        self.calls.append(('departed', bot))
        self.bots[bot].append('call_ended')

    async def status(self, bot):
        return {'status_changes': [{'code': code} for code in self.bots[bot]]}

    async def start_screenshare(self, bot, _url):
        self.calls.append(('share_started', str(bot)))

    async def stop_screenshare(self, bot):
        self.calls.append(('share_stopped', str(bot)))


@pytest.fixture
async def meeting_app(settings):
    recall, lk = RecallSimulation(), FakeLiveKit()
    app = create_app(settings, lk, recall, archive_writes=False)
    auth = {'Authorization': 'Bearer ' + settings.admin_api_key.get_secret_value()}
    async with app.router.lifespan_context(app), httpx.AsyncClient(base_url=ORIGIN,
            transport=httpx.ASGITransport(app, client=('127.0.0.1', 55000))) as client:
        yield app, client, auth, recall, lk


async def until(check, seconds=8):
    async with asyncio.timeout(seconds):
        while not (result := await check()):  # noqa: ASYNC110 - provider and renderer states are polled
            await asyncio.sleep(.01)
        return result


async def state(client, auth, sid, expected):
    row = (await client.get(f'/api/meetings/{sid}', headers=auth)).json()
    return row if row['status'] == expected else None


async def join(client, auth, persona='adam', **extra):
    response = await client.post('/api/meetings', headers=auth, json={
        'meeting_url': URL, 'persona': persona, 'consent_confirmed': True, **extra})
    assert response.status_code == 200, response.text
    return response.json()


async def switch(client, auth, sid, target):
    return await client.post(f'/api/meetings/{sid}/handoff', headers=auth, json={'persona': target})


async def lease(client, auth, sid, event, worker):
    return await client.post(f'/api/meetings/{sid}/voice-lifecycle/{event}', headers=auth,
                             json={'worker': worker})


async def test_verified_legacy_departure_releases_room_without_rewriting_history(meeting_app):
    app, client, auth, recall, _ = meeting_app
    store = app.state.store
    legacy, bot = str(uuid4()), str(uuid4())
    await store.create(legacy, 'meeting', -10)
    await store.update(legacy, 'in_call_recording', bot)
    before = await store.get(legacy)
    assert await store.confirm_legacy_provider_departure(str(uuid4())) == 0
    blocked = await client.post('/api/meetings', headers=auth, json={
        'meeting_url': URL, 'persona': 'adam', 'consent_confirmed': True})
    assert blocked.status_code == 409 and not recall.calls
    assert await store.confirm_legacy_provider_departure(bot) == 1
    assert await store.confirm_legacy_provider_departure(bot) == 0
    assert await store.get(legacy) == before
    first = await join(client, auth)
    assert await store.confirm_legacy_provider_departure(first['bot_id']) == 0
    duplicate = await client.post('/api/meetings', headers=auth, json={
        'meeting_url': URL, 'persona': 'mariam', 'consent_confirmed': True})
    assert duplicate.status_code == 409
    await supervise_once(app, app.state.settings)
    assert recall.calls == [('create', 'Adam')]


@pytest.mark.parametrize(('persona', 'target'), list(permutations(PERSONAS, 2)))
async def test_each_persona_handoff_preserves_one_bot(meeting_app, persona, target):
    app, client, auth, recall, lk = meeting_app
    first = await join(client, auth, persona)
    sid, bot = first['session_id'], first['bot_id']
    assert not lk.rooms
    assert (await switch(client, auth, sid, target)).status_code == 409
    await supervise_once(app, app.state.settings)
    assert lk.rooms == {sid}
    response = await switch(client, auth, sid, target)
    assert response.status_code == 202
    accepted = response.json()
    assert not accepted['joined'] and accepted['meeting_id'] == first['meeting_id']
    next_sid = accepted['replacement_id']
    await until(lambda: state(client, auth, next_sid,
                              'recording_permission_allowed' if target == 'khaled' else 'in_call_recording'))
    await until(lambda: no_pending(app))
    assert lk.rooms == {next_sid}
    assert recall.calls == [('create', PERSONAS[persona].name), ('leave', bot),
                            ('departed', bot), ('create', PERSONAS[target].name)]
    again = (await switch(client, auth, sid, target)).json()
    assert again['replacement_id'] == next_sid and again['joined']
    assert await state(client, auth, sid, 'left')
    assert (await client.post(f'/api/meetings/{sid}/leave', headers=auth)).status_code == 200
    assert not lk.rooms


async def no_pending(app):
    return not app.state.sequential.active


async def test_concurrent_join_and_confirmed_departure_then_voice_shutdown(meeting_app, monkeypatch):
    monkeypatch.setattr(sequential, 'POLL_SECONDS', .02)
    app, client, auth, recall, lk = meeting_app
    first, second = await asyncio.gather(*[
        client.post('/api/dashboard/join', headers=LOCAL,
                    json={'meeting_url': URL, 'consent_confirmed': True, 'persona': persona})
        for persona in ('adam', 'mariam')])
    assert sorted([first.status_code, second.status_code]) == [200, 409]
    invited = next(response.json() for response in (first, second) if response.status_code == 200)
    sid = invited['id']
    await supervise_once(app, app.state.settings)
    row = await state(client, auth, sid, 'in_call_recording')
    bot = row['bot_id']
    worker = str(uuid4())
    assert (await lease(client, auth, sid, 'start', worker)).status_code == 200
    assert (await lease(client, auth, sid, 'start', str(uuid4()))).status_code == 409
    recall.hold_departure.add(bot)
    recall.lobby.add('Youssef')
    request = await switch(client, auth, sid, 'youssef')
    assert request.status_code == 202
    next_sid = request.json()['replacement_id']
    duplicate = await switch(client, auth, sid, 'youssef')
    assert duplicate.json()['replacement_id'] == next_sid
    assert (await switch(client, auth, sid, 'khaled')).status_code == 409
    await asyncio.sleep(.07)
    assert len(recall.bots) == 1
    assert lk.rooms == {sid}
    recall.confirm_departure(bot)
    # A late provider callback cannot reopen the source, including a duplicate delivery.
    raw = ('{"event":"bot.in_call_recording","data":{"bot":{"id":"' + bot + '"}}}').encode()
    signed = signed_headers(app.state.settings, raw)
    for _ in range(2):
        assert (await client.post('/webhooks/recall/', headers=signed, content=raw)).status_code == 200
    await asyncio.sleep(.07)
    assert len(recall.bots) == 1 and not lk.rooms
    assert (await lease(client, auth, sid, 'closed', str(uuid4()))).status_code == 200
    assert len(recall.bots) == 1
    assert (await lease(client, auth, sid, 'closed', worker)).status_code == 200
    replacement = await until(lambda: state(client, auth, next_sid, 'in_waiting_room'))
    assert (await lease(client, auth, next_sid, 'start', str(uuid4()))).status_code == 409
    assert not lk.rooms
    recall.bots[replacement['bot_id']].append('in_call_recording')
    await until(lambda: no_pending(app))
    assert lk.rooms == {next_sid}
    assert (await client.post(f'/api/meetings/{sid}/conversation', headers=auth, json={
        'event_key': 'old-output', 'role': 'assistant', 'text': 'Stale response'})).status_code == 410
    assert (await client.post(f'/api/meetings/{sid}/leave', headers=auth)).status_code == 200


@pytest.mark.parametrize('failure', ['departure', 'voice_close', 'admission', 'create', 'voice_start', 'user_end'])
async def test_switch_failure_and_cancel(meeting_app, monkeypatch, failure):
    monkeypatch.setattr(sequential, 'POLL_SECONDS', .02)
    monkeypatch.setattr(sequential, 'DEPARTURE_SECONDS', .15)
    monkeypatch.setattr(sequential, 'VOICE_CLOSE_SECONDS', .15)
    monkeypatch.setattr(sequential, 'ADMISSION_SECONDS', .4)
    app, client, auth, recall, lk = meeting_app
    first = await join(client, auth)
    sid, bot = first['session_id'], first['bot_id']
    await supervise_once(app, app.state.settings)
    worker = str(uuid4())
    if failure in {'departure', 'user_end'}:
        recall.hold_departure.add(bot)
    elif failure == 'voice_close':
        assert (await lease(client, auth, sid, 'start', worker)).status_code == 200
    elif failure == 'create':
        recall.reject.add('Mariam')
    elif failure == 'admission':
        recall.lobby.add('Mariam')
    accepted = await switch(client, auth, sid, 'mariam')
    assert accepted.status_code == 202
    candidate = accepted.json()['replacement_id']
    if failure == 'user_end':
        ending = asyncio.create_task(client.post(f'/api/meetings/{sid}/leave', headers=auth))
        await asyncio.sleep(.04)
        recall.confirm_departure(bot)
        assert (await ending).status_code == 200
        assert [entry for entry in recall.calls if entry[0] == 'create'] == [('create', 'Adam')]
        assert not lk.rooms
        return
    await until(lambda: no_pending(app))
    if failure == 'voice_start':
        assert (await lease(client, auth, candidate, 'start', worker)).status_code == 200
        assert (await lease(client, auth, candidate, 'failed', worker)).status_code == 200
        await supervise_once(app, app.state.settings)
    assert await state(client, auth, candidate, 'failed')
    dashboard = (await client.get('/api/dashboard')).json()
    assert dashboard['switch_failures'][0]['id'] == candidate
    if failure in {'departure', 'voice_close'}:
        assert (await client.post(f'/api/dashboard/{candidate}/recover', headers=LOCAL,
                                  json={'persona': 'youssef'})).status_code == 409
        assert len(recall.bots) == 1
        if failure == 'departure':
            assert await state(client, auth, sid, 'departure_unconfirmed')
            recall.confirm_departure(bot)
            await supervise_once(app, app.state.settings)
            recovered = await client.post(f'/api/dashboard/{candidate}/recover', headers=LOCAL,
                                          json={'persona': 'youssef'})
            assert recovered.status_code == 202
            await until(lambda: no_pending(app))
            new_sid = recovered.json()['replacement_id']
            context = (await client.post(f'/api/meetings/{new_sid}/context', headers=auth, json={})).json()
            assert 'Transcript coverage gap' in context['context']
        else:
            assert await state(client, auth, sid, 'voice_shutdown_unconfirmed')
            await lease(client, auth, sid, 'closed', worker)
        assert (await client.post(f'/api/meetings/{sid}/leave', headers=auth)).status_code == 200
    else:
        assert not lk.rooms
        recovered = await client.post(f'/api/dashboard/{candidate}/recover', headers=LOCAL,
                                      json={'persona': 'youssef'})
        assert recovered.status_code == 202
        assert recovered.json()['meeting_id'] == first['meeting_id']
        await until(lambda: no_pending(app))
        assert (await client.post(f'/api/meetings/{sid}/leave', headers=auth)).status_code == 200
    assert not lk.rooms


async def test_unconfirmed_share_shutdown_prevents_replacement(meeting_app):
    app, client, auth, recall, lk = meeting_app
    first = await join(client, auth)
    sid = first['session_id']
    await supervise_once(app, app.state.settings)
    share = SimpleNamespace(sid=UUID(sid), possible=True)
    shares = SimpleNamespace(shares={UUID(first['meeting_id']): share}, stop=AsyncMock(), ending=set(),
                             close=AsyncMock(), reap=AsyncMock())
    app.state.recall_shares = shares
    accepted = await switch(client, auth, sid, 'mariam')
    assert accepted.status_code == 202
    await until(lambda: no_pending(app))
    shares.stop.assert_awaited_once_with(share)
    assert await state(client, auth, accepted.json()['replacement_id'], 'failed')
    assert await state(client, auth, sid, 'in_call_recording')
    assert recall.calls == [('create', 'Adam')] and lk.rooms == {sid}
    assert (await client.post(f'/api/meetings/{sid}/leave', headers=auth)).status_code == 200


def test_provider_history_fences_terminal_and_out_of_order_statuses():
    history = {'status_changes': [
        {'code': 'in_waiting_room', 'created_at': '2026-11-28T08:11:02Z'},
        {'code': 'joining_call', 'created_at': '2026-11-28T08:11:00Z'},
        {'code': 'in_call_recording', 'created_at': '2026-11-28T08:11:06Z'},
        {'code': 'breakout_room_entered', 'created_at': '2026-11-28T08:11:10Z'},
    ]}
    assert sequential.provider_status(history) == 'in_call_recording'
    history['status_changes'].append({'code': 'recording_done', 'created_at': '2026-11-28T08:11:12Z'})
    assert sequential.provider_status(history) not in sequential.DEPARTED
    history['status_changes'].append({'code': 'fatal', 'created_at': '2026-11-28T08:11:15Z'})
    assert sequential.provider_status(history) == 'departure_unconfirmed'
    history['status_changes'].append({'code': 'call_ended', 'created_at': '2026-11-28T08:11:16Z'})
    assert sequential.provider_status(history) == 'call_ended'


async def test_chromium_persona_switch_demo(settings, monkeypatch):
    pytest.importorskip('mcp')
    if not (ROOT / 'node_modules' / '@playwright' / 'mcp' / 'cli.js').is_file():
        pytest.skip('Install the locked Playwright MCP runtime')
    owner = uuid4()
    project = {'id': str(uuid4()), 'name': 'Meeting Agent', 'description': '', 'exact': True, 'links': [
        {'key': 'repo', 'type': 'github', 'label': 'GitHub', 'url': REPO}]}
    repo = SimpleNamespace(owner_id=owner, open=AsyncMock(), close=AsyncMock(),
                           project=AsyncMock(return_value=project), search_projects=AsyncMock(return_value=[project]))
    monkeypatch.setattr('app.main.PostgresRepository', lambda *_: repo)
    settings = enabled(settings).model_copy(update={'api_base_url': ORIGIN, 'supabase_owner_id': owner,
                                                    'supabase_db_dsn': SecretStr('fixture')})
    recall, lk = RecallSimulation(), FakeLiveKit()
    app = create_app(settings, lk, recall, archive_writes=False)
    auth = {'Authorization': 'Bearer ' + settings.admin_api_key.get_secret_value()}
    baseline = set(process_sample())
    live_page = os.environ.get('MEETING_AGENT_M6_PUBLIC_GITHUB') == '1'
    opened = time.perf_counter()
    async with app.router.lifespan_context(app), httpx.AsyncClient(base_url=ORIGIN, timeout=50,
            transport=httpx.ASGITransport(app, client=('127.0.0.1', 55000))) as client:
        async def repository_fixture(scope, url):
            return Document(scope.authorize(url), HTML)

        if not live_page:
            app.state.browser_sessions._reader = repository_fixture
        original = await join(client, auth, project_id=project['id'], meeting_goal='Review delivery')
        sid, bot = original['session_id'], original['bot_id']
        await supervise_once(app, settings)
        assert (await client.post(f'/api/meetings/{sid}/conversation', headers=auth, json={
            'event_key': 'context-before-switch', 'role': 'user', 'text': 'The agreed target is Friday.'})).status_code == 200
        adam = voice_agent(settings, client, sid)
        heard(adam, 'open-repository', 'Adam, open the Meeting Agent repository.')
        page = (await adam.browser_tools.control_project_browser(tool_context('open-repository'),
            'open', project_name='Meeting Agent')).output
        assert page['page']['url'] == REPO

        async def share(agent, action, expected):
            command = f'{agent.persona.name}, please {action} sharing the browser with the meeting.'
            heard(agent, f'{agent.persona.key}-{action}', command)
            tool = (agent.recall_share_tools.start_screen_share if action == 'start'
                    else agent.recall_share_tools.stop_screen_share)
            result = await tool(tool_context(f'{agent.persona.key}-{action}-share'), command, True)
            assert result.output['state'] == expected, result.output

        await share(adam, 'start', 'STARTING')
        canonical = UUID(original['meeting_id'])
        browser = app.state.browser_sessions.current(canonical)
        display = app.state.presentations.channels[canonical]
        viewer = display.connect(UUID(sid), remote=True)
        assert viewer
        async def render_update(operation, viewer):
            prior_revision = display.latest.revision
            pending_action = asyncio.create_task(operation)

            async def next_frame():
                if pending_action.done():
                    pytest.fail(f'Browser action completed before rendering: {pending_action.result()}')
                return display.latest if display.latest.revision > prior_revision and display.latest.packet else None

            frame = await until(next_frame, seconds=20)
            viewer.sent = frame.revision
            assert display.ack(viewer, frame.revision, 0)
            return await pending_action

        section = '#setup'
        if live_page:
            assert any('Quick start' in heading['text'] for heading in page['page']['headings'])
            section = '#user-content-quick-start-windows'
            action = 'navigate'
            kwargs = {'url': REPO + section, 'version': browser.version}
        else:
            action = 'click'
            kwargs = {'link_text': 'Quick start (Windows)'}
        navigated = await render_update(browser_action(client, auth, sid, action, **kwargs), viewer)
        assert navigated['presentation']['status'] == 'rendered'
        assert navigated['page']['url'].endswith(section)
        version = browser.version
        title = next(heading['text'] for heading in navigated['page']['headings'] if 'Quick start' in heading['text'])
        browser.tour = PageTour(navigated['page']['url'], (title,), acknowledged_version=version)
        browser_ms = (time.perf_counter() - opened) * 1000
        processes = set(process_sample()) - baseline
        # Simulate an outgoing tool still waiting for its result after the last safe frame.
        pending = asyncio.create_task(asyncio.Event().wait())
        pending_key = (UUID(sid), uuid4())
        app.state.browser_voice.pending[pending_key] = pending
        command = 'يا آدم، اطلع من الميتنج ودخل مريم مكانك'
        heard(adam, 'switch-1', command)
        before = time.perf_counter()
        replacement = await adam.persona_switch.run('mariam', command, True)
        assert replacement['handoff_requested'] and not replacement['switched'] and adam.gate.silenced
        await until(lambda: no_pending(app))
        assert pending.cancelled()
        app.state.browser_voice.pending.pop(pending_key)
        first_switch_ms = (time.perf_counter() - before) * 1000
        mariam = (await app.state.store.logical_group(sid))[-1]
        assert mariam['persona'] == 'mariam' and mariam['status'] == 'in_call_recording'
        assert recall.calls.index(('share_stopped', bot)) < recall.calls.index(('leave', bot))
        assert viewer.revoked
        assert app.state.browser_sessions.current(canonical) is browser and browser.version == version
        recovery = (await client.post(f"/api/meetings/{mariam['id']}/context", headers=auth, json={})).json()
        assert 'Friday' in recovery['context'] and 'coverage gap' in recovery['context']
        assert recovery['meeting_goal'] == 'Review delivery'
        assert recovery['browser_context']['url'].endswith(section)
        assert recovery['browser_context']['recent_actions'][-1]['action'] == action
        assert recovery['browser_context']['last_display_revision'] == version
        assert recovery['browser_context']['walkthrough']['section'] == title
        assert recovery['browser_context']['walkthrough']['requires_explicit_resume']
        # Mock the Gemini boundary: explicitly addressed input authorizes a response
        # from Mariam, and its transcript is accepted under her new transport ID.
        gate = ResponseGate(PERSONAS['mariam'].names)
        assert gate.transcript('يا مريم، إيه اللي اتفقنا عليه؟', final=True)
        assert gate.decide()[0]
        assert (await client.post(f"/api/meetings/{mariam['id']}/conversation", headers=auth, json={
            'event_key': 'simulated-mariam-answer', 'role': 'assistant', 'speaker': 'Mariam',
            'text': 'اتفقنا على يوم الجمعة.'})).status_code == 200
        before = time.perf_counter()
        for persona, target in [('mariam', 'youssef'), ('youssef', 'khaled'), ('khaled', None)]:
            row = (await app.state.store.logical_group(sid))[-1]
            assert row['persona'] == persona
            agent = voice_agent(settings, client, row['id'], persona=persona)
            await agent.restore_meeting_context()
            assert any('Friday' in (item.text_content or '') for item in agent.chat_ctx.items)
            assert app.state.browser_sessions.current(canonical) is browser and browser.version == version
            await share(agent, 'start', 'STARTING')
            assert recall.calls[-1] == ('share_started', row['bot_id'])
            viewer = display.connect(UUID(row['id']), remote=True)
            assert viewer and display.latest.packet
            viewer.sent = display.latest.revision
            assert display.ack(viewer, viewer.sent, 0)
            heard(agent, f'{persona}-read', f'{agent.persona.name}, explain the current page.')
            inspected = (await agent.browser_tools.control_project_browser(tool_context(f'{persona}-read'),
                'read')).output
            assert inspected['page']['url'].endswith(section) and inspected['page']['excerpt']
            assert inspected['presentation']['status'] == 'rendered'
            assert agent.gate.decide()[0]
            if persona != 'khaled':
                operation = 'scroll' if persona == 'mariam' else 'highlight'
                arguments = ({'pixels': 180} if operation == 'scroll'
                             else {'ref': inspected['page']['headings'][0]['ref'], 'version': version})
                heard(agent, f'{persona}-update', f'{agent.persona.name}, {operation} the page.')
                update = agent.browser_tools.control_project_browser(tool_context(f'{persona}-update'),
                    operation, **arguments)
                updated = (await render_update(update, viewer)).output
                assert updated['presentation']['status'] == 'rendered'
                assert updated['page']['url'].endswith(section) and updated['page']['version'] != version
                version = updated['page']['version']
            await share(agent, 'stop', 'IDLE')
            assert recall.calls[-1] == ('share_stopped', row['bot_id'])
            assert viewer.revoked and row['id'] in lk.rooms
            if target:
                assert (await switch(client, auth, row['id'], target)).status_code == 202
                await until(lambda: no_pending(app))
                assert recall.calls.index(('departed', row['bot_id'])) < recall.calls.index(
                    ('create', PERSONAS[target].name))
        remaining_ms = (time.perf_counter() - before) * 1000
        assert recall.max_bots == 1 and len(recall.bots) == 4
        assert repo.search_projects.await_count >= 1
        assert (await client.post(f'/api/meetings/{sid}/leave', headers=auth)).status_code == 200
        assert not lk.rooms and not app.state.browser_sessions._sessions
        assert not app.state.recall_shares.shares and not app.state.presentations.channels
    assert not live_processes(processes)
    source = 'public GitHub' if live_page else 'fixture'
    print(f'M6 demo ({source}) ms: browser+share+navigation={browser_ms:.0f}; '
          f'Adam-to-Mariam={first_switch_ms:.0f}; remaining persona checks={remaining_ms:.0f}')
