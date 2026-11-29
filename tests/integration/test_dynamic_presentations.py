import asyncio
import json
import os
import socket
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
import uvicorn
from livekit.agents.llm import ToolContext
from livekit.plugins.google.utils import create_tools_config
from pydantic import SecretStr, ValidationError

from app.agent.personas import PERSONAS
from app.browser.presentation import Presentations
from app.browser.sandbox import BrowserError, Document
from app.browser.session import BrowserFrame
from app.browser.visuals import Deck, VisualCommand, render_slide, slide_html, stop_renderer, verify_evidence
from app.browser.voice_api import BrowserVoiceController
from app.config.settings import ROOT
from app.main import create_app, supervise_once
from scripts.browser_demo import live_processes, process_sample, usage
from tests.integration.test_api import FakeLiveKit
from tests.integration.test_sequential_meetings import REPO, RecallSimulation, join, no_pending, switch, until
from tests.unit.test_recall_screenshare import enabled, heard, tool_context, voice_agent

QUOTE = 'Gemini Live handles native audio.'
VOICE_TRANSPORT_QUOTE = 'Gemini Live native audio over LiveKit'
ARCHITECTURE = {'title': 'طبقة الصوت · Voice architecture', 'kind': 'architecture', 'basis': 'factual',
                'source': 'browser', 'evidence': QUOTE, 'nodes': ['Gemini Live', 'الصوت الفوري'],
                'edges': [{'source': 1, 'target': 2, 'label': 'handles audio'}]}
SUMMARY = {'title': 'ملخص المشروع', 'subtitle': 'تجربة العرض باللغة العربية', 'kind': 'summary',
           'basis': 'factual', 'source': 'browser', 'evidence': QUOTE,
           'bullets': ['Gemini Live يتولى معالجة الصوت الفوري.']}


@pytest.mark.parametrize('slide', [
    {**SUMMARY, 'title': '<img src=x onerror=alert(1)>'},
    {**SUMMARY, 'bullets': ['a' * 241]},
    {**SUMMARY, 'nodes': ['incompatible']},
    {**ARCHITECTURE, 'edges': [{'source': 1, 'target': 3}]},
    {'kind': 'table', 'title': 'Mismatch', 'basis': 'proposal', 'columns': ['A'], 'rows': [['a', 'b']]},
    {'kind': 'chart', 'title': 'Fabricated', 'basis': 'proposal', 'labels': ['a'], 'values': [2]},
])
def test_invalid_decks(slide):
    with pytest.raises(ValidationError):
        Deck.model_validate({'slides': [slide]})


def test_evidence_and_literal_code():
    with pytest.raises(BrowserError, match='not found'):
        verify_evidence(Deck.model_validate({'slides': [ARCHITECTURE]}), {'browser': 'unrelated page'})
    slide = {'kind': 'chart', 'title': 'Count', 'basis': 'factual', 'source': 'meeting', 'evidence': 'One: 20 Two: 30',
             'values': [30, 20], 'labels': ['One', 'Two']}
    with pytest.raises(BrowserError, match='exact label'):
        verify_evidence(Deck.model_validate({'slides': [slide]}), {'meeting': slide['evidence']})
    slide['values'] = [20, 30]
    verify_evidence(Deck.model_validate({'slides': [slide]}), {'meeting': slide['evidence']})
    deck = Deck.model_validate({'slides': [{'kind': 'code', 'basis': 'illustration', 'title': 'Code',
                                          'code': '<script>bad()</script>'}]})
    html = slide_html(deck.slides[0], 0, 1, 0)
    assert '<script>' not in html and '&lt;script&gt;' in html and "default-src 'none'" in html
    rtl = Deck.model_validate({'slides': [{**SUMMARY, 'bullets': ['Gemini Live يتولى معالجة الصوت.']}]})
    assert '<span dir="rtl">Gemini Live' in slide_html(rtl.slides[0], 0, 1, 0)


async def test_visual_denial_returns_actionable_schema_or_evidence_error(monkeypatch):
    sid, canonical = uuid4(), uuid4()
    sessions = SimpleNamespace(voice_scope=AsyncMock(return_value=(canonical, None, None)), demos={})
    store = SimpleNamespace(get=AsyncMock(return_value={'mode': 'meeting', 'status': 'in_call_recording'}))
    controller = BrowserVoiceController(sessions, store, None, Presentations(), dynamic_visuals=True)
    monkeypatch.setattr(controller, 'visual_sources', AsyncMock(return_value={'browser': 'Unrelated project notes'}))
    try:
        invalid = {**ARCHITECTURE, 'edges': [{'source': 1, 'target': 2, 'label': 'x' * 33}]}
        response = await controller.execute(sid, uuid4(), VisualCommand(
            action='create_presentation', slides_json=json.dumps({'slides': [invalid]})))
        assert response['code'] == 'invalid_deck' and response['field'] == 'slides.0.edges.0.label'
        response = await controller.execute(sid, uuid4(), VisualCommand(
            action='create_presentation', slides_json=json.dumps({'slides': [ARCHITECTURE]})))
        assert response['code'] == 'visual_evidence_missing' and 'exact excerpt' in response['instruction']
    finally:
        await controller.close()


def test_native_schema_available_to_every_persona(settings):
    def tools(agent):
        declarations, _ = create_tools_config(ToolContext(agent.tools), use_parameters_json_schema=False)
        return {d.name: d for t in declarations for d in t.function_declarations or ()}

    for persona in PERSONAS:
        off = voice_agent(enabled(settings), None, uuid4(), persona=persona)
        on = voice_agent(enabled(settings).model_copy(update={'dynamic_presentations_enabled': True}),
                         None, uuid4(), persona=persona)
        assert 'present_visual' not in tools(off)
        schema = tools(on)['present_visual'].parameters
        assert set(schema.required) == {'action', 'request_text', 'user_requested'}
        assert schema.properties['slides_json'].type == 'STRING'


async def test_missing_ack_and_cancelled_render_cannot_supply_narration(monkeypatch):
    sid, canonical = uuid4(), uuid4()
    sessions = SimpleNamespace(voice_scope=AsyncMock(return_value=(canonical, None, None)), demos={})
    store = SimpleNamespace(get=AsyncMock(return_value={'mode': 'meeting', 'status': 'in_call_recording'}))
    presentations = Presentations()
    controller = BrowserVoiceController(sessions, store, None, presentations, dynamic_visuals=True)
    state = presentations.channel(canonical)
    state.require_remote(True)
    monkeypatch.setattr('app.browser.voice_api.render_slide',
                        AsyncMock(return_value=BrowserFrame(0, 'image/png', 1280, 720, b'fixture')))
    deck = {'slides': [{'title': 'Example', 'kind': 'summary', 'basis': 'illustration', 'bullets': ['Sample']}]}
    result = await controller.execute(sid, uuid4(),
                                     VisualCommand(action='create_presentation', slides_json=json.dumps(deck)))
    assert result['presentation']['status'] == 'timed_out' and 'slide' not in result
    revision = state.latest.revision
    started = asyncio.Event()

    async def delayed(_html):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr('app.browser.voice_api.render_slide', delayed)
    pending = asyncio.create_task(controller.execute(sid, uuid4(), VisualCommand(action='show_presentation')))
    await asyncio.wait_for(started.wait(), 5)
    await controller.end_session(sid)
    assert (await pending)['status'] == 'cancelled'
    assert state.latest.revision == revision and not state.changing
    await controller.close()


@pytest.mark.parametrize(('kind', 'content'), [
    ('table', {'columns': ['المشروع', 'الوضع'], 'rows': [['ألف', 'جاهز']]}),
    ('chart', {'labels': ['Today'], 'values': [4], 'basis': 'factual', 'source': 'meeting', 'evidence': 'Today: 4'}),
    ('code', {'code': 'def run():\n    return 42'}),
    ('timeline', {'milestones': ['اليوم: مراجعة', 'غدًا: تجربة']}),
    ('flowchart', {'nodes': ['استلام', 'مراجعة'], 'edges': [{'source': 1, 'target': 2}]}),
])
async def test_other_types_use_same_chromium_renderer(kind, content):
    if not (ROOT / 'node_modules/playwright').is_dir():
        pytest.skip('Install the locked Playwright runtime')
    deck = Deck.model_validate({'slides': [{'kind': kind, 'title': 'أمثلة العرض', 'basis': 'illustration', **content}]})
    frame = await render_slide(slide_html(deck.slides[0], 0, 1, 1))
    assert (frame.width, frame.height) == (1280, 720) and len(frame.data) > 1000


async def test_overflow_rejected_by_chromium():
    if not (ROOT / 'node_modules/playwright').is_dir():
        pytest.skip('Install the locked Playwright runtime')
    deck = Deck.model_validate({'slides': [{**SUMMARY, 'title': 'أ' * 72, 'subtitle': 'و' * 140,
                                           'bullets': [('overflow ' * 24).strip()] * 5}]})
    with pytest.raises(BrowserError, match='does not fit'):
        await render_slide(slide_html(deck.slides[0], 0, 1, 0))


async def test_m7_viewer_demo(settings, monkeypatch):
    if not (ROOT / 'node_modules/playwright').is_dir():
        pytest.skip('Install the locked Playwright runtime')
    owner = uuid4()
    project = {'id': str(uuid4()), 'name': 'Meeting Agent', 'description': QUOTE, 'exact': True,
               'links': [{'key': 'repo', 'type': 'github', 'label': 'Repository', 'url': REPO}]}
    repo = SimpleNamespace(owner_id=owner, open=AsyncMock(), close=AsyncMock(),
                           project=AsyncMock(return_value=project), search_projects=AsyncMock(return_value=[project]))
    monkeypatch.setattr('app.main.PostgresRepository', lambda *_: repo)
    before, children = set(process_sample()), set()
    viewer = None
    with socket.socket() as port:
        port.bind(('127.0.0.1', 0))
        port.listen()
        origin = f'http://127.0.0.1:{port.getsockname()[1]}'
        settings = enabled(settings).model_copy(update={'dynamic_presentations_enabled': True,
            'api_base_url': origin, 'supabase_owner_id': owner, 'supabase_db_dsn': SecretStr('fixture')})
        recall, lk = RecallSimulation(), FakeLiveKit()
        app = create_app(settings, lk, recall, archive_writes=False)
        server = uvicorn.Server(uvicorn.Config(app, log_level='warning', timeout_graceful_shutdown=5))
        task = asyncio.create_task(server.serve(sockets=[port]))
        headers = {'Authorization': 'Bearer ' + settings.admin_api_key.get_secret_value()}
        try:
            async with asyncio.timeout(20):
                while not server.started:  # noqa: ASYNC110 - uvicorn exposes readiness as a flag
                    await asyncio.sleep(.05)
            if os.environ.get('MEETING_AGENT_M7_PUBLIC_GITHUB') != '1':
                async def fixture(scope, url):
                    return Document(scope.authorize(url),
                                    f'<title>Meeting Agent</title><main><h1>README</h1><p>{QUOTE}</p></main>'.encode())
                app.state.browser_sessions._reader = fixture

            async with httpx.AsyncClient(base_url=origin, timeout=55, trust_env=False) as http:
                original = await join(http, headers, project_id=project['id'], meeting_goal='Explain system design')
                sid = original['session_id']
                canonical = UUID(original['meeting_id'])
                await supervise_once(app, settings)
                viewer = await asyncio.create_subprocess_exec('node', str(ROOT / 'tests/browser/presentation_probe.cjs'),
                    f'{origin}/presentation?session={sid}', cwd=ROOT, stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                    **({'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt'
                       else {'start_new_session': True}))
                assert (await asyncio.wait_for(viewer.stdout.readline(), 25)).strip() == b'ready'
                adam = voice_agent(settings, http, sid)
                heard(adam, 'repository', 'Adam, open the Meeting Agent repository.')
                opened = (await adam.browser_tools.control_project_browser(tool_context('repository'), 'open',
                                                                         project_name='Meeting Agent')).output
                assert opened.get('presentation', {}).get('status') == 'rendered', opened.get('error') or opened.get('presentation')
                excerpt = opened['page']['excerpt']
                architecture_slide, summary_slide = ARCHITECTURE, SUMMARY
                if QUOTE not in excerpt:
                    assert VOICE_TRANSPORT_QUOTE in excerpt, 'Architecture evidence was absent from the inspected README'
                    architecture_slide = {**ARCHITECTURE, 'evidence': VOICE_TRANSPORT_QUOTE,
                        'nodes': ['Gemini Live', 'LiveKit'], 'edges': [{'source': 1, 'target': 2,
                                                                     'label': 'native audio'}]}
                    summary_slide = {**SUMMARY, 'evidence': VOICE_TRANSPORT_QUOTE,
                                     'bullets': ['Gemini Live يقدّم الصوت الفوري عبر LiveKit.']}
                browser = app.state.browser_sessions.current(canonical)
                state = app.state.presentations.channels[canonical]
                stream = state.stream
                children.update(set(process_sample()) - before)

                async def visual(action, agent=adam, **kwargs):
                    command = f'{agent.persona.name}, do this presentation action: {action}.'
                    call = str(uuid4())
                    heard(agent, call, command)
                    result = await agent.browser_tools.present_visual(tool_context(call), action, command, True, **kwargs)
                    assert result.output['status'] == 'ok', result.output
                    return result.output

                denied = await http.post(f'/api/meetings/{uuid4()}/browser/{uuid4()}', headers=headers,
                                         json={'action': 'show_presentation'})
                assert denied.json()['status'] == 'denied'
                assert (await http.post(f'/api/meetings/{sid}/browser/{uuid4()}',
                                        json={'action': 'show_presentation'})).status_code == 401
                generating = asyncio.create_task(visual('create_presentation',
                    slides_json=json.dumps({'slides': [architecture_slide, summary_slide]})))
                samples = {}
                peak = 0
                render_started = asyncio.get_running_loop().time()
                while not generating.done():
                    sample = await asyncio.to_thread(process_sample)
                    samples.update(sample)
                    peak = max(peak, sum(rss for _, rss in sample.values()))
                    await asyncio.sleep(.05)  # noqa: ASYNC110 - sample short-lived renderer workers
                architecture = await generating
                render_elapsed = asyncio.get_running_loop().time() - render_started
                renderers = set(samples) - children - before
                children.update(renderers)
                assert architecture['presentation']['status'] == 'rendered'
                assert architecture['slide']['nodes'][0] == 'Gemini Live' and adam.gate.decide()[0]
                folder = os.environ.get('MEETING_AGENT_M7_ARTIFACT_DIR')
                if folder:
                    directory = Path(folder)
                    await asyncio.to_thread(directory.mkdir, parents=True, exist_ok=True)
                    await asyncio.to_thread((directory / 'architecture.png').write_bytes, state.latest.packet[8:])
                marked = await visual('highlight_presentation_element', element=2)
                summary = await visual('next_slide')
                assert summary['slide']['title'] == SUMMARY['title']
                assert summary['presentation']['revision'] > marked['presentation']['revision']
                if folder:
                    await asyncio.to_thread((directory / 'summary.png').write_bytes, state.latest.packet[8:])
                adam.stop_speech()
                denied = await adam.browser_tools.present_visual(tool_context('stale'), 'previous_slide',
                    'Adam, use the previous slide.', True)
                assert denied.output['status'] == 'denied' and not adam.gate.decide()[0]
                restored = await visual('return_to_browser')
                assert restored['mode'] == 'browser' and state.latest.version == browser.version
                assert restored['presentation']['status'] == 'rendered'
                shown = await visual('show_presentation')
                assert shown['slide_index'] == 2 and state.stream == stream
                idle_start, idle_before = asyncio.get_running_loop().time(), process_sample()
                revision = state.latest.revision
                await asyncio.sleep(1)
                idle = usage(idle_before, process_sample(), asyncio.get_running_loop().time() - idle_start)
                assert state.latest.revision == revision
                # M5 applies output to the active bot, then M6 removes it at handoff.
                share_url = f'/api/meetings/{sid}/screen-share'
                assert (await http.post(share_url + '/start', headers=headers)).json()['state'] == 'STARTING'
                assert (await switch(http, headers, sid, 'mariam')).status_code == 202
                await until(lambda: no_pending(app))
                replacement = (await app.state.store.logical_group(sid))[-1]
                target = replacement['id']
                context = (await http.post(f'/api/meetings/{target}/context', headers=headers, json={})).json()
                assert context['presentation_context']['title'] == SUMMARY['title']
                assert app.state.browser_sessions.current(canonical) is browser and state.stream == stream
                assert recall.calls.index(('share_stopped', original['bot_id'])) < recall.calls.index(
                    ('departed', original['bot_id'])) < recall.calls.index(('create', 'Mariam'))
                assert not any(entry == ('share_started', replacement['bot_id']) for entry in recall.calls)
                assert (await http.post(f'/api/meetings/{target}/screen-share/start',
                                        headers=headers)).json()['state'] == 'STARTING'
                assert recall.calls[-1] == ('share_started', replacement['bot_id'])
                assert (await http.post(f'/api/meetings/{target}/screen-share/stop',
                                        headers=headers)).json()['state'] == 'IDLE'
                mariam = voice_agent(settings, http, target, persona='mariam')
                closed = await visual('close_presentation', mariam)
                assert closed['closed'] and state.deck is None and state.mode == 'browser'
                heard(mariam, 'ordinary', 'Mariam, what should we discuss?')
                assert mariam.gate.decide()[0]
                assert (await http.post(f'/api/meetings/{target}/leave', headers=headers)).status_code == 200
                assert recall.max_bots == 1 and len(recall.bots) == 2
                assert not lk.rooms and not app.state.presentations.channels
                print('M7 benchmark:', json.dumps({'architecture': architecture['presentation'],
                    'summary': summary['presentation'], 'return_to_browser': restored['presentation'],
                    'validation_ms': architecture['validation_ms'], 'end_to_end_ms': architecture['duration_ms'],
                    'idle': idle, 'idle_revision_delta': 0, 'peak_child_rss_mib': round(peak / 2**20, 1),
                    'new_child_cpu_percent_one_core': round(
                        sum(samples[child][0] for child in renderers) * 100 / render_elapsed, 1)}))
        finally:
            try:
                if viewer is not None and viewer.returncode is None:
                    try:
                        await asyncio.wait_for(viewer.communicate(b'quit\n'), 8)
                    except TimeoutError:
                        await stop_renderer(viewer)
            finally:
                server.should_exit = True
                await asyncio.wait_for(task, 15)
    assert not live_processes(children)
