import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from livekit.agents import llm

from app.agent.browser_tools import BrowserTools
from app.agent.parallel_tools import ParallelTools
from app.agent.personas import PERSONAS
from tests.unit.test_native_tool_replies import agent_state
from tests.unit.test_recall_screenshare import enabled, heard, tool_context, voice_agent


async def test_same_native_call_is_idempotent_but_distinct_call_still_runs():
    agent, events = agent_state()
    agent.gate.transcript('Khaled show the heading')
    runner = ParallelTools(agent)
    work_started, release = asyncio.Event(), asyncio.Event()
    effects = 0

    async def work():
        nonlocal effects
        effects += 1
        work_started.set()
        await release.wait()
        return {'status': 'ok'}

    def context(call_id):
        return SimpleNamespace(function_call=llm.FunctionCall(call_id=call_id, name='test', arguments='{}'),
                               update=AsyncMock())

    original = asyncio.create_task(runner.run(context('id1'), 'test', 'Working', work))
    await asyncio.wait_for(work_started.wait(), 2)
    try:
        duplicate = await runner.run(context('id1'), 'test', 'Working', work)
        assert duplicate.output == {'status': 'duplicate'} and not duplicate.reply_required
        assert effects == 1
    finally:
        release.set()
        await original
    assert not (await runner.run(context('id1'), 'test', 'Working', work)).reply_required
    await runner.run(context('id2'), 'test', 'Working', work)
    assert effects == 2 and events.count('parallel_tool_duplicate_ignored') == 2


class Speech:
    def __init__(self):
        self.played = asyncio.Event()
        self.interrupted = False

    async def wait_for_playout(self):
        await self.played.wait()

    def exception(self):
        return None

    def done(self):
        return self.played.is_set()

    def interrupt(self, *, force=False):
        self.interrupted = True
        self.played.set()


@pytest.mark.parametrize('outcome', ['stopped', 'silent', 'completed'])
async def test_walkthrough_waits_for_playout_and_only_counts_published_audio(outcome):
    agent, _ = agent_state()
    agent.gate.transcript('Khaled walk me through this project')
    agent.user_speaking = False
    first, second = Speech(), Speech()
    agent.session = SimpleNamespace(current_speech=first, generate_reply=Mock(return_value=second))
    browser = BrowserTools(agent)
    epoch, serial = agent.gate.epoch, agent.gate.stop_serial
    browser.tour_narration = {'epoch': epoch, 'stop_serial': serial, 'speech': None,
                              'version': 'first', 'index': 1, 'count': 2}
    moved = asyncio.Event()

    async def request(payload, received_epoch, received_serial):
        assert received_epoch == epoch and received_serial == serial
        if payload['action'] == 'finish_tour':
            assert payload == {'action': 'finish_tour', 'version': 'second'}
            return {'tour_complete': True}
        assert payload == {'action': 'next_section', 'version': 'first'}
        browser.tour_narration = {'epoch': epoch, 'stop_serial': serial, 'speech': None,
                                  'version': 'second', 'index': 2, 'count': 2}
        moved.set()
        return {'viewport': {'heading': 'Architecture'},
                'page': {'excerpt': 'Local fixture facts', 'evidence_scope': 'semantic_snapshot'}}

    browser.request = AsyncMock(side_effect=request)
    browser.observe_narration(epoch)
    await asyncio.sleep(0)
    browser.request.assert_not_awaited()
    first.played.set()
    await asyncio.wait_for(moved.wait(), 2)
    assert 'Architecture' in agent.session.generate_reply.call_args.kwargs['instructions']
    assert agent.session.generate_reply.call_args.kwargs['tool_choice'] == 'none'
    if outcome == 'stopped':
        agent.gate.silence()
        browser.cancel()
        await browser.close()
        assert second.interrupted and browser.request.await_count == 1
        return
    if outcome == 'completed':
        agent.session.current_speech = second
        browser.observe_narration(epoch)
    second.played.set()
    await asyncio.wait_for(browser.tour_task, 2)
    assert browser.request.await_count == (2 if outcome == 'completed' else 1)


@pytest.mark.parametrize('persona', PERSONAS)
async def test_actual_configured_tool_registry_and_share_state(settings, persona):
    async def handler(request):
        assert request.url.path == f'/api/meetings/{sid}/runtime-context'
        return httpx.Response(200, json={'browser_open': False, 'presentation': {'state': 'idle'}})

    sid = uuid4()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        for configured, has_share in [(settings, False), (enabled(settings), True)]:
            agent = voice_agent(configured, http, sid, persona=persona)
            heard(agent, 'capability-question', f'{PERSONAS[persona].name}, can you present?')
            result = await agent.meeting_capabilities(tool_context('capabilities'))
            tools = set(result.output['registered_tools'])
            assert tools == {tool.id for tool in agent.tools}
            assert ('start_screen_share' in tools) == has_share
            assert ('control_project_browser' in tools) == has_share
            assert result.output['persona'] == PERSONAS[persona].name
            assert result.output['runtime']['presentation']['state'] == 'idle'
