import asyncio
import json
from types import SimpleNamespace

import httpx
from google.genai import types
from livekit.agents.llm import ToolContext, ToolResult
from livekit.plugins.google.realtime.realtime_api import RealtimeSession
from livekit.plugins.google.utils import create_tools_config

from app.agent.gating import ResponseGate
from app.agent.worker import MeetingAgent, create_model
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
        }
        assert 'version' in decl.parameters.properties and 'javascript' not in decl.parameters.properties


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
