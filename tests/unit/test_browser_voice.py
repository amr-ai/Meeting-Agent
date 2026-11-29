import asyncio
import json
from types import SimpleNamespace

import httpx
from google.genai import types
from livekit import rtc
from livekit.agents import llm
from livekit.agents.llm import ToolContext, ToolResult
from livekit.agents.voice import ModelSettings
from livekit.plugins.google.realtime.realtime_api import RealtimeSession
from livekit.plugins.google.utils import create_tools_config

from app.agent.gating import ResponseGate
from app.agent.worker import MeetingAgent, create_model
from app.memory.live import MeetingLink
from app.observability.telemetry import Telemetry
from app.voice.native_tools import NATIVE_TOOL_REPLY
from tests.unit.test_native_tool_replies import history


def make_agent(settings, http, *, enabled=True, mode='meeting'):
    settings = settings.model_copy(update={'browser_mcp_enabled': enabled, 'browser_voice_enabled': enabled,
                                          'supabase_persistence_enabled': enabled})
    gate = ResponseGate('Adam,آدم', followup_until_stop=True)
    return MeetingAgent(settings, gate, Telemetry('browser-test', settings.latency_path), http, 'browser-test',
                        mode, persona='adam')


async def test_browser_declaration_is_opt_in_and_has_only_typed_read_only_operations(settings):
    async with httpx.AsyncClient() as http:
        assert not make_agent(settings, http, enabled=False).browser_tools
        assert not make_agent(settings, http, mode='local').browser_tools
        agent = make_agent(settings, http)
        tools, _ = create_tools_config(ToolContext(agent.tools), use_parameters_json_schema=False)
        decl = next(d for t in tools for d in t.function_declarations or () if d.name == 'control_project_browser')
        assert decl.parameters.required == ['action']
        assert set(decl.parameters.properties['action'].enum) == {
            'open', 'read', 'click', 'scroll', 'highlight', 'clear_highlight', 'navigate', 'back',
            'list_tabs', 'open_tab', 'select_tab', 'close_tab', 'close',
            'show_section', 'start_tour', 'resume_tour', 'pause_tour',
        }
        assert 'version' in decl.parameters.properties and 'javascript' not in decl.parameters.properties
        chat_decl = next(d for t in tools for d in t.function_declarations or () if d.name == 'open_meeting_chat_link')
        assert set(chat_decl.parameters.properties) == {'posted_url'}
        assert not chat_decl.parameters.required and 'Call with no arguments' in chat_decl.description


async def test_recent_chat_link_reaches_gemini_as_context_without_starting_a_turn(settings, monkeypatch):
    async def idle(self):
        pass

    monkeypatch.setattr(RealtimeSession, '_main_task', idle)
    model = create_model(settings)
    provider = model.session()
    sent = []
    monkeypatch.setattr(provider, '_send_client_event', sent.append)
    agent = SimpleNamespace(chat_ctx=llm.ChatContext())

    async def remember(ctx):
        agent.chat_ctx = ctx
        provider._sync_chat_ctx(ctx)

    agent.update_chat_ctx = remember
    try:
        async with httpx.AsyncClient() as http:
            link = MeetingLink(agent, http, settings, 'browser-test', Telemetry('browser-test', settings.latency_path))
            await link.apply({'active_speakers': [], 'participants': [], 'messages': [], 'cursor': 0,
                              'browser_chat_link': 'single'})
        assert len(sent) == 1 and isinstance(sent[0], types.LiveClientContent)
        assert sent[0].turn_complete is False
        text = sent[0].turns[0].parts[0].text
        assert 'not a request to speak' in text and '"latest_link_message": "single"' in text
    finally:
        await provider.aclose()
        await model.aclose()


async def test_open_chat_link_uses_native_browser_operation_without_requiring_link_or_project(settings):
    payloads = []

    def respond(request):
        payloads.append(json.loads(request.content))
        return httpx.Response(200, json={'status': 'ok'})

    async def update(message, *, silent):
        assert silent

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        agent = make_agent(settings, http)
        source = SimpleNamespace(call_id='posted-link')
        context = SimpleNamespace(function_call=source, update=update)
        tool = agent.browser_tools.open_meeting_chat_link
        assert 'error' in await tool(context) and not payloads
        assert agent.gate.transcript('يا آدم افتح اللينك اللي بعته')
        result = await tool(context)
        assert result.output == {'status': 'ok'}
        assert source.extra[NATIVE_TOOL_REPLY]['root'] == 'posted-link'
        assert payloads == [{'action': 'open', 'source': 'chat', 'url': ''}]


async def test_browser_background_work_does_not_claim_a_new_turn_and_stop_cancels_on_server(settings):
    arrived, release = asyncio.Event(), asyncio.Event()
    calls, progress = [], []

    async def respond(request):
        calls.append((request.method, request.url.path))
        if request.method == 'DELETE':
            return httpx.Response(200, json={'status': 'cancelled'})
        assert json.loads(request.content)['action'] == 'open'
        arrived.set()
        await release.wait()
        return httpx.Response(200, json={'status': 'ok', 'page': {'excerpt': 'Actual inspected text'}})

    async def update(message, *, silent):
        progress.append((message, silent))

    def context(id):
        return SimpleNamespace(function_call=SimpleNamespace(call_id=id), update=update)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        agent = make_agent(settings, http)
        agent.native_tool_replies = True
        agent.native_tool_model = SimpleNamespace(register_native_tool=lambda *_: True)
        tool = agent.browser_tools.control_project_browser
        assert 'error' in await tool(context('unaddressed'), 'open') and not calls

        assert agent.gate.transcript('يا آدم افتح GitHub بتاع المشروع')
        first = context('gemini-issued-runtime-id')
        running = asyncio.create_task(tool(first, 'open'))
        await asyncio.wait_for(arrived.wait(), 1)
        assert progress[0][1] and not running.done()
        assert agent.turns.transcribed(SimpleNamespace(item_id='new', transcript='آدم، كام 2 + 2؟', is_final=True))
        assert agent.gate.transcript('آدم، كام 2 + 2؟') and (await agent.gate.claim())[0]
        release.set()
        result = await running
        assert isinstance(result, ToolResult) and not result.reply_required
        assert result.output == {'status': 'superseded'}
        binding = first.function_call.extra[NATIVE_TOOL_REPLY]
        assert binding['root'] == 'gemini-issued-runtime-id' and not binding['reply']
        assert agent.gate.claimed

        arrived.clear()
        release.clear()
        running = asyncio.create_task(tool(context('stop-call'), 'open'))
        await asyncio.wait_for(arrived.wait(), 1)
        agent.stop_speech()
        await asyncio.gather(running, return_exceptions=True)
        assert running.cancelled() and calls[-1] == ('DELETE', calls[-2][1])
        assert 'error' in await tool(context('while-stopped'), 'close')
        agent.gate.reset()
        assert agent.gate.transcript('يا آدم اقفل المتصفح') and agent.gate.tools_allowed()


async def test_pinned_native_transport_sends_stale_browser_result_with_original_id_and_silent(settings, monkeypatch):
    async def idle(self):
        pass

    monkeypatch.setattr(RealtimeSession, '_main_task', idle)
    model = create_model(settings)
    model.scoped_reply_current = lambda _: False
    session = model.session()
    sent = []
    monkeypatch.setattr(session, '_send_client_event', sent.append)
    try:
        context = history()
        binding = context.items[0].extra[NATIVE_TOOL_REPLY]
        binding['same_turn'] = True
        for item in context.items:
            item.name = 'control_project_browser'
        session._open_call_ids.add(binding['root'])
        assert model.register_native_tool(binding['root'], binding)
        session._sync_chat_ctx(context)
        replies = [msg.function_responses[0] for msg in sent if isinstance(msg, types.LiveClientToolResponse)]
        assert len(replies) == 1 and replies[0].id == 'provider-call'
        assert replies[0].scheduling == types.FunctionResponseScheduling.SILENT
        assert replies[0].response['output'] == '{"status":"superseded"}'
    finally:
        await session.aclose()
        await model.aclose()


async def test_slow_browser_sends_native_progress_and_keeps_speech_independent(settings, monkeypatch):
    async def idle(self):
        pass

    monkeypatch.setattr(RealtimeSession, '_main_task', idle)
    monkeypatch.setattr('app.agent.parallel_tools.PROGRESS_DELAY_SECONDS', .01)
    arrived, release, announced = asyncio.Event(), asyncio.Event(), asyncio.Event()
    sent = []

    def send(session, message):
        if isinstance(message, types.LiveClientToolResponse):
            sent.extend(message.function_responses)
            if sent[-1].will_continue:
                announced.set()

    monkeypatch.setattr(RealtimeSession, '_send_client_event', send)

    async def perform(request):
        arrived.set()
        await release.wait()
        return httpx.Response(200, json={'status': 'ok', 'page': {'excerpt': 'Inspected evidence'}})

    async def update(message, *, silent):
        assert silent  # The SDK progress ID stays local. Gemini gets its original ID.

    async def audio():
        yield rtc.AudioFrame.create(24_000, 1, 240)

    settings = settings.model_copy(update={'browser_presentation_enabled': True})
    model = create_model(settings)
    provider = model.session()
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(perform)) as http:
            agent = make_agent(settings, http)
            agent.native_tool_model = model
            model.scoped_reply_current = lambda call: (call['epoch'] == agent.gate.epoch
                and call['stop_serial'] == agent.gate.stop_serial and agent.gate.tools_allowed())
            assert agent.gate.transcript('Adam, open the project GitHub')
            source = llm.FunctionCall(call_id='browser-native', name='control_project_browser', arguments='{}')
            provider._open_call_ids.add(source.call_id)
            running = asyncio.create_task(agent.browser_tools.control_project_browser(
                SimpleNamespace(function_call=source, update=update), 'open'))
            await asyncio.wait_for(arrived.wait(), 1)
            assert agent.gate.reply_held and not running.done()
            await asyncio.wait_for(announced.wait(), 1)
            assert sent[0].id == 'browser-native' and sent[0].will_continue
            assert sent[0].scheduling == types.FunctionResponseScheduling.WHEN_IDLE
            assert sent[0].response['status'] == 'in_progress' and not running.done()
            assert len([frame async for frame in agent.realtime_audio_output_node(audio(), ModelSettings())]) == 1

            new = 'Adam, can you hear me?'
            assert agent.turns.transcribed(SimpleNamespace(item_id='new', transcript=new, is_final=True))
            assert agent.gate.transcript(new)
            assert len([frame async for frame in agent.realtime_audio_output_node(audio(), ModelSettings())]) == 1
            assert not running.done()
            release.set()
            result = await running
            assert result.output == {'status': 'superseded'}
            provider._sync_chat_ctx(llm.ChatContext([
                source,
                source.model_copy(update={'call_id': source.call_id + '_final'}),
                llm.FunctionCallOutput(name=source.name, call_id=source.call_id + '_final',
                                       output='inspection complete', reply_required=False, is_error=False),
            ]))
            assert len(sent) == 2
            assert sent[1].id == sent[0].id and sent[1].will_continue is False
            assert sent[1].scheduling == types.FunctionResponseScheduling.SILENT
            assert sent[1].response['output'] == '{"status":"superseded"}'
    finally:
        await provider.aclose()
        await model.aclose()
