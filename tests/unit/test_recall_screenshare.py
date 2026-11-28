import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest
from livekit.agents.llm import ToolContext
from livekit.plugins.google.utils import create_tools_config

from app.agent.gating import ResponseGate
from app.agent.personas import PERSONAS
from app.agent.worker import MeetingAgent
from app.browser.presentation import Presentations
from app.browser.recall_share import RecallScreenShares, https_origin
from app.browser.sandbox import BrowserDenied
from app.integrations.recall import RecallClient
from app.observability.telemetry import Telemetry
from app.voice.native_tools import NATIVE_TOOL_REPLY


def fake_meeting(settings, recall):
    canonical, sid, other = uuid4(), uuid4(), uuid4()
    row = {'mode': 'meeting', 'status': 'in_call_recording', 'expires': time.time() + 600}
    rows = {str(key): {**row, 'bot_id': str(uuid4())} for key in (sid, other)}
    store = SimpleNamespace(get=AsyncMock(side_effect=rows.get),
                            archive_info=AsyncMock(return_value={'id': str(canonical), 'platform': 'google_meet'}))
    sessions = SimpleNamespace(voice_scope=AsyncMock(return_value=(canonical, None, None)))
    manager = RecallScreenShares(settings, store, sessions, object(), Presentations(), recall)
    return manager, canonical, sid, other


def credentials(url):
    return urlsplit(url).fragment


def publish(display, version):
    display.publish(version, SimpleNamespace(mime_type='image/png', width=1280, height=720, data=b'png'), 1)
    return display.latest.revision


def render(display, viewer, revision):
    viewer.sent = revision
    return display.ack(viewer, revision, 1)


async def test_recall_reuses_bot_and_changes_only_screenshare(settings):
    calls = []
    media = {'camera': {'kind': 'webpage', 'config': {'url': 'https://example.test/bridge'}}}

    def reply(request):
        calls.append(request)
        body = json.loads(request.content)
        if request.method == 'POST':
            media.update(body)
            return httpx.Response(200, json={})
        for key, enabled in body.items():
            if enabled:
                media.pop(key)
        return httpx.Response(204)

    bot = uuid4()
    url = 'https://example.test/presentation/recall#test-token'
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as http:
        recall = RecallClient(http, settings)
        await recall.start_screenshare(bot, url)
        assert set(media) == {'camera', 'screenshare'}
        await recall.stop_screenshare(bot)
    assert [req.method for req in calls] == ['POST', 'DELETE']
    assert all(req.url == f'https://{settings.recall_region}.recall.ai/api/v1/bot/{bot}/output_media/' for req in calls)
    assert json.loads(calls[0].content) == {'screenshare': {'kind': 'webpage', 'config': {'url': url}}}
    assert json.loads(calls[1].content) == {'screenshare': True}
    assert media == {'camera': {'kind': 'webpage', 'config': {'url': 'https://example.test/bridge'}}}


async def test_delayed_start_stop_conflict_and_duplicate_requests(settings):
    ready, release, stop_ready, stop_release = [asyncio.Event() for _ in range(4)]
    calls = []

    async def start(bot, url):
        calls.append(('POST', bot))
        ready.set()
        await release.wait()

    async def stop(bot):
        calls.append(('DELETE', bot))
        stop_ready.set()
        await stop_release.wait()

    manager, canonical, sid, other = fake_meeting(settings, SimpleNamespace(start_screenshare=start,
                                                                            stop_screenshare=stop))
    start1 = asyncio.create_task(manager.command(sid, 'start'))
    await ready.wait()
    start2 = asyncio.create_task(manager.command(sid, 'start'))
    assert (await manager.command(sid, 'status'))['state'] == 'STARTING'
    with pytest.raises(BrowserDenied, match='authorized presenter'):
        await manager.command(other, 'start')
    assert not manager.browser_allowed(canonical, other)
    start1.cancel()
    with pytest.raises(asyncio.CancelledError):
        await start1
    stop1 = asyncio.create_task(manager.command(sid, 'stop'))
    stop2 = asyncio.create_task(manager.command(sid, 'stop'))
    for _ in range(5):
        await asyncio.sleep(0)
    assert not stop_ready.is_set()
    assert (await manager.command(sid, 'status'))['state'] == 'STOPPING'
    release.set()
    await stop_ready.wait()
    assert not manager.shares[canonical].viewer()
    assert (await start2)['state'] == 'STOPPING'
    stop_release.set()
    assert (await stop1)['state'] == (await stop2)['state'] == 'IDLE'
    assert (await manager.command(sid, 'stop'))['state'] == 'IDLE'
    assert calls == [('POST', calls[0][1]), ('DELETE', calls[0][1])]
    await manager.close()


async def test_designated_ack_and_restart_revocation(settings, monkeypatch):
    manager, canonical, sid, _ = fake_meeting(settings, SimpleNamespace(start_screenshare=AsyncMock(),
                                                                        stop_screenshare=AsyncMock()))
    monkeypatch.setattr('app.browser.recall_share.VIEWER_SECONDS', .1)
    display = manager.presentations.channel(canonical)
    local = display.connect(sid)
    assert (await manager.command(sid, 'start'))['recall_start_accepted']
    share = manager.shares[canonical]
    token = credentials(manager.recall.start_screenshare.call_args.args[1])
    share.bootstrap_expiry = time.time() - 1
    assert manager.redeem(token) is None
    share.bootstrap_expiry = time.time() + 30
    room, credential, _ = manager.redeem(token)
    assert room == canonical
    assert manager.redeem(token) is None
    assert manager.connect(uuid4(), credential) is None
    assert manager.connect(room, token) is None
    assert manager.connect(room, 'different') is None
    _, remote = manager.connect(room, credential)
    assert (await manager.command(sid, 'status'))['state'] == 'ACTIVE'
    old = publish(display, 'first')
    new = publish(display, 'second')
    assert render(display, local, new)
    assert not render(display, remote, old)
    assert (await display.wait_rendered('second', seconds=.01))['status'] == 'timed_out'
    assert (await manager.command(sid, 'status'))['rendered_revision'] is None
    assert render(display, remote, new)
    assert (await display.wait_rendered('second'))['revision'] == new
    assert (await manager.command(sid, 'status'))['participant_visibility'] == 'unverified'
    _, reconnect = manager.connect(room, credential)
    assert remote.revoked and not display.ack(remote, new, 1)
    assert render(display, reconnect, new)
    display.clear('closed')
    assert share.result()['state'] == 'ACTIVE' and share.result()['rendered_revision'] is None
    publish(display, 'restored')
    display.disconnect(reconnect)
    assert (await display.wait_rendered('restored', seconds=.01))['status'] == 'timed_out'
    pending = asyncio.create_task(display.wait_rendered('restored'))
    await asyncio.sleep(0)
    manager.end(sid)
    assert manager.connect(room, credential) is None
    await manager.shares[canonical].stopping
    assert (await pending)['status'] == 'superseded'
    manager.recall.stop_screenshare.assert_awaited_once()
    manager.store.get.side_effect = None
    manager.store.get.return_value = {'status': 'done', 'expires': time.time() + 30}
    await manager.reap()
    assert canonical not in manager.shares


async def test_tunnel_timeout_removes_the_output_and_deauthenticates_viewer(settings, monkeypatch):
    manager, canonical, sid, _ = fake_meeting(settings, SimpleNamespace(start_screenshare=AsyncMock(),
                                                                        stop_screenshare=AsyncMock()))
    monkeypatch.setattr('app.browser.recall_share.VIEWER_SECONDS', .01)
    await manager.command(sid, 'start')
    share = manager.shares[canonical]
    await asyncio.wait_for(share.observer, 1)
    assert share.result()['state'] == 'FAILED'
    assert share.result()['error'] == 'viewer_unavailable'
    assert share.bootstrap is None
    assert not share.display.remote_required
    manager.recall.stop_screenshare.assert_awaited_once()
    await manager.close()


@pytest.mark.parametrize('code,expected', [(422, 'recall_start_rejected'), (503, 'recall_start_uncertain'),
                                            (None, 'recall_start_uncertain')])
async def test_raw_provider_errors_are_bounded_and_never_retry_post(settings, code, expected):
    methods = []

    def respond(request):
        methods.append(request.method)
        if request.method == 'POST':
            if code is None:
                raise httpx.ReadTimeout('provider timeout', request=request)
            return httpx.Response(code)
        return httpx.Response(502 if methods.count('DELETE') == 1 else 204)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        manager, _, sid, _ = fake_meeting(settings, RecallClient(http, settings))
        assert (await manager.command(sid, 'start'))['error'] == expected
        if expected == 'recall_start_uncertain':
            assert (await manager.command(sid, 'start'))['state'] == 'FAILED'
            assert (await manager.command(sid, 'stop'))['error'] == 'recall_stop_unconfirmed'
            assert (await manager.command(sid, 'stop'))['state'] == 'IDLE'
            assert methods == ['POST', 'DELETE', 'DELETE']
        else:
            assert (await manager.command(sid, 'stop'))['state'] == 'IDLE'
            assert methods == ['POST']
        await manager.close()


@pytest.mark.parametrize('value', ['http://viewer.example', 'https://user:pass@viewer.example',
                                   'https://viewer.example/path', 'https://viewer.example/?x=1'])
def test_public_viewer_requires_bare_https_origin(value):
    assert https_origin(value) is None


def voice_agent(settings, http, sid, mode='meeting', *, persona='adam'):
    gate = ResponseGate(PERSONAS[persona].names, followup_until_stop=True)
    agent = MeetingAgent(settings, gate, Telemetry(str(sid), settings.latency_path), http, str(sid),
                         mode, persona=persona)
    agent.native_tool_replies = True
    agent.native_tool_model = SimpleNamespace(register_native_tool=lambda *_: True)
    return agent


def heard(agent, item_id, text, *, final=True):
    assert agent.turns.transcribed(SimpleNamespace(item_id=item_id, transcript=text, is_final=final))
    assert agent.gate.transcript(text, final=final)


def tool_context(call_id):
    async def update(message, *, silent):
        assert silent
    return SimpleNamespace(function_call=SimpleNamespace(call_id=call_id), update=update)


def enabled(settings):
    return settings.model_copy(update=dict(browser_mcp_enabled=True, browser_voice_enabled=True,
        browser_presentation_enabled=True, supabase_persistence_enabled=True, recall_screenshare_enabled=True))


async def test_native_tool_requires_current_completed_request_and_suppresses_stale_reply(settings):
    hit, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def reply(request):
        calls.append(request.url.path)
        hit.set()
        await release.wait()
        return httpx.Response(200, json={'status': 'ok', 'state': 'ACTIVE'})

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as http:
        sid = uuid4()
        assert not voice_agent(settings, http, sid).recall_share_tools
        assert not voice_agent(enabled(settings), http, sid, 'local').recall_share_tools
        agent = voice_agent(enabled(settings), http, sid)
        declarations, _ = create_tools_config(ToolContext(agent.tools), use_parameters_json_schema=False)
        tools = {d.name: d for t in declarations for d in t.function_declarations or ()}
        assert set(tools['start_screen_share'].parameters.required) == {'request_text', 'user_requested'}
        assert 'get_screen_share_status' in tools and 'stop_screen_share' in tools
        action = agent.recall_share_tools.start_screen_share
        words = 'يا آدم ممكن تعرض اللي عندك لكل اللي معانا'
        assert 'error' in await action(tool_context('unaddressed'), words, True)
        heard(agent, 'open', words, final=False)
        assert (await action(tool_context('inferred'), words, False)).output['status'] == 'denied'
        ctx = tool_context('original-provider-id')
        waiting = asyncio.create_task(action(ctx, words, True))
        await asyncio.sleep(0)
        assert not calls
        heard(agent, 'open', words)
        await asyncio.wait_for(hit.wait(), 2)
        assert agent.gate.reply_held
        heard(agent, 'new', 'Adam, what is the time?')
        assert not agent.gate.reply_held
        release.set()
        assert (await waiting).output['status'] == 'superseded'
        assert ctx.function_call.extra[NATIVE_TOOL_REPLY]['root'] == 'original-provider-id'
        assert ctx.function_call.extra[NATIVE_TOOL_REPLY]['superseded']
        assert len(calls) == 1
        agent.stop_speech()
        assert len(calls) == 1


async def test_share_accepts_formatting_variants_and_allows_one_native_evidence_correction(settings):
    calls = []

    def reply(request):
        calls.append(request.url.path)
        return httpx.Response(200, json={'status': 'ok', 'state': 'STARTING'})

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as http:
        agent = voice_agent(enabled(settings), http, uuid4())
        start = agent.recall_share_tools.start_screen_share
        spoken = 'يا آدم، ممكن تعمل share screen لكل الناس؟'
        heard(agent, 'first', spoken)

        correction = (await start(tool_context('paraphrase'), 'Adam, present to everyone', True)).output
        assert correction['status'] == 'needs_verified_request'
        assert correction['current_utterance'] == spoken
        assert not calls
        second_mismatch = (await start(tool_context('wrong-again'), 'Present the window', True)).output
        assert second_mismatch['status'] == 'denied' and 'current_utterance' not in second_mismatch
        assert not calls
        normalized_copy = 'يا آدم ممكن تعمل SHARE SCREEN لكل الناس'
        assert (await start(tool_context('corrected'), normalized_copy, True)).output['state'] == 'STARTING'
        assert len(calls) == 1
        assert (await start(tool_context('duplicate'), spoken, True)).output['status'] == 'denied'
        assert len(calls) == 1

        # A verified quote from a previous turn must never dispatch a new request.
        heard(agent, 'later', 'Adam, what is the next topic?')
        stale = (await start(tool_context('old-quote'), spoken, True)).output
        assert stale['status'] == 'needs_verified_request'
        assert stale['current_utterance'] == 'Adam, what is the next topic?'
        assert len(calls) == 1
