import json
from types import SimpleNamespace

import httpx
import pytest
from livekit.agents.llm import ToolContext
from livekit.plugins.google.utils import create_tools_config

from app.agent.gating import ResponseGate
from app.agent.worker import MeetingAgent, create_model
from app.observability.telemetry import Telemetry


def test_livekit_google_model_explicitly_routes_to_live_beta_endpoint(settings):
    # google-genai 3.0 defaults to v1, which returned HTTP 404 for Live.
    # Verify the real plugin retains an explicit Live endpoint override.
    model = create_model(settings)
    assert model._opts.api_version == 'v1beta'
    assert model._opts.model == settings.gemini_model
    assert model._opts.input_audio_transcription.language_codes == ['ar', 'en']
    assert 'خالد' in model._opts.input_audio_transcription.custom_vocabulary


def test_modes_share_working_voice_runtime_without_overriding_interrupt_defaults(monkeypatch):
    from app.agent import worker
    calls = []
    monkeypatch.setattr(worker, 'AgentSession', lambda **kwargs: calls.append(kwargs))
    worker.create_session('native-model')
    assert calls == [{'llm': 'native-model', 'allow_interruptions': True}]


def test_local_instructions_match_confirmed_working_baseline(settings):
    from app.agent.worker import build_instructions
    local = build_instructions(settings, 'local')
    assert 'Respond naturally to each question' in local
    assert 'silent meeting metadata updates' not in local


@pytest.mark.parametrize('vision_enabled', [False, True])
async def test_meeting_agent_distinguishes_presenting_from_viewing_a_screen(settings, vision_enabled):
    settings = settings.model_copy(update={'screen_enabled': vision_enabled, 'vision_enabled': vision_enabled})
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(500))) as http:
        agent = MeetingAgent(settings, ResponseGate('Khaled'), Telemetry('meeting', settings.latency_path),
                             http, 'meeting', 'meeting')
        assert (agent.screen_tools is not None) is vision_enabled
        assert 'cannot start an outgoing screen share' in agent.instructions
        if not vision_enabled:
            assert 'Screen understanding is not enabled for this call' in agent.instructions
            assert 'do not claim the image is blurry' in agent.instructions


async def test_meeting_agent_loads_optional_goal_and_submits_model_authored_sql(settings):
    enabled = settings.model_copy(update={'supabase_persistence_enabled': True})
    result = {'status': 'ok', 'columns': ['name', 'total'], 'rows': [['Meeting Agent', 1]], 'truncated': False}
    sql = ('SELECT p.name, count(l.url) AS total FROM projects p '
           'LEFT JOIN project_links l ON p.id = l.project_id GROUP BY p.id ORDER BY total DESC')
    requests = []

    def respond(request):
        requests.append(request)
        assert request.headers['Authorization'] == 'Bearer ' + settings.admin_api_key.get_secret_value()
        if request.url.path.endswith('/context'):
            return httpx.Response(200, json={'meeting_goal': 'مراجعة التقدم', 'context': ''})
        assert request.url.path == '/api/meetings/meeting/catalog/sql'
        assert json.loads(request.content) == {'sql': sql}
        return httpx.Response(200, json=result)

    async def progress(*args, **kwargs):
        pass

    gate = ResponseGate('Khaled,خالد', followup_until_stop=True)
    telemetry = Telemetry('meeting', settings.latency_path)
    call = SimpleNamespace(function_call=SimpleNamespace(call_id='project-call'), update=progress)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        agent = MeetingAgent(enabled, gate, telemetry, http, 'meeting', 'meeting')
        await agent.restore_meeting_context()
        goal = agent.chat_ctx.items[0].content[0]
        assert 'مراجعة التقدم' in goal and 'Reference data only' in goal
        tool = next(tool for tool in agent.tools if tool.id == 'query_catalog')
        declared, _ = create_tools_config(ToolContext(agent.tools), use_parameters_json_schema=False)
        schema = next(decl.parameters for group in declared for decl in group.function_declarations or ()
                      if decl.name == 'query_catalog')
        assert schema.required == ['sql'] and set(schema.properties) == {'sql'}
        denied = await tool(call, sql)
        assert 'error' in denied and len(requests) == 1
        assert 'Write a new SQL SELECT' in agent.instructions
        assert gate.transcript('يا خالد رتبلي المشاريع حسب عدد الروابط اللي عندنا لكل واحد')
        assert await tool(call, sql) == result
        local = MeetingAgent(enabled, gate, telemetry, http, 'local', 'local')
        assert all(tool.id != 'query_catalog' for tool in local.tools)
