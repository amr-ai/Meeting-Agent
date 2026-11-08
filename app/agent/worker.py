import asyncio
import json
import logging
import os
import time
from collections.abc import AsyncIterable, AsyncIterator
from uuid import UUID

import httpx
from dotenv import load_dotenv
from google.genai import types
from livekit import rtc
from livekit.agents import (
    Agent,
    AgentServer,
    AgentSession,
    JobContext,
    JobRequest,
    RunContext,
    cli,
    function_tool,
    room_io,
)
from livekit.agents.llm import ToolFlag
from livekit.agents.voice import ModelSettings
from livekit.plugins import google

from app.agent.chat_tools import VoiceChatTools
from app.agent.gating import ResponseGate
from app.agent.parallel_tools import ParallelTools
from app.agent.turns import VoiceTurns
from app.config.settings import ROOT, Settings
from app.meeting.security import room_name
from app.memory.live import MeetingLink
from app.observability.telemetry import Telemetry, configure_logging
from app.voice.network import google_http_options, tls_context, warm_network_runtime
from app.voice.recovery import RecoveringRealtimeModel
from app.voice.runtime import initialize_audio_runtime, setup_worker
from app.workflows.search import SearchWorkflow

load_dotenv(ROOT / '.env')
server = AgentServer(setup_fnc=setup_worker,
                     **({'port': int(os.environ['AGENT_HTTP_PORT'])} if 'AGENT_HTTP_PORT' in os.environ else {}))
log = logging.getLogger(__name__)


def create_model(settings: Settings) -> google.realtime.RealtimeModel:
    return RecoveringRealtimeModel(
        model=settings.gemini_model, api_key=settings.google_api_key.get_secret_value(),
        voice=settings.gemini_voice, api_version=settings.gemini_api_version,
        http_options=google_http_options(),
        modalities=[types.Modality.AUDIO],
        input_audio_transcription=types.AudioTranscriptionConfig(
            language_codes=[code.strip() for code in settings.input_languages.split(',') if code.strip()],
            custom_vocabulary=[name.strip() for name in settings.wake_names.split(',') if name.strip()]),
        output_audio_transcription=types.AudioTranscriptionConfig(),
        realtime_input_config=types.RealtimeInputConfig(
            automatic_activity_detection=types.AutomaticActivityDetection(
                disabled=False, silence_duration_ms=settings.gemini_silence_duration_ms,
                prefix_padding_ms=100)),
        context_window_compression=types.ContextWindowCompressionConfig(
            sliding_window=types.SlidingWindow()),
        session_resumption=types.SessionResumptionConfig())


def audio_room_options(sid: str) -> room_io.RoomOptions:
    return room_io.RoomOptions(
        participant_identity=f'input-{sid}',
        audio_input=room_io.AudioInputOptions(sample_rate=16000, num_channels=1, frame_size_ms=20),
        audio_output=room_io.AudioOutputOptions(sample_rate=24000, num_channels=1),
        text_input=False, text_output=False, close_on_disconnect=True)


def build_instructions(settings: Settings, mode: str) -> str:
    if mode not in {'local', 'meeting'}:
        raise ValueError('Invalid voice mode')
    common = settings.prompt_path.read_text(encoding='utf-8')
    policy = (ROOT / 'prompts' / f'{mode}_policy.md').read_text(encoding='utf-8')
    return (common + '\n' + policy).format(assistant_name=settings.assistant_name)


def create_session(model) -> AgentSession:
    # Match the SDK voice defaults of the user-confirmed working browser path.
    # Explicit stop is enforced by gate revocation and session.interrupt().
    return AgentSession(llm=model, allow_interruptions=True)


class MeetingAgent(Agent):
    def __init__(self, settings: Settings, gate: ResponseGate, telemetry: Telemetry,
                 http: httpx.AsyncClient, sid: str, mode: str):
        self.chat_tools = VoiceChatTools(self) if mode == 'meeting' else None
        super().__init__(instructions=build_instructions(settings, mode),
                         tools=self.chat_tools.functions if self.chat_tools else [])
        self.settings, self.gate, self.telemetry, self.http, self.sid = settings, gate, telemetry, http, sid
        self.search_workflow = SearchWorkflow(http, settings.tavily_api_key.get_secret_value())
        self.pending_tools: set[asyncio.Task] = set()
        self.turns = VoiceTurns(self)
        self.parallel = ParallelTools(self)
        self.published_audio = False
        self.is_speaking = False
        self.voice_state = 'initializing'
        self.meeting_link: MeetingLink | None = None

    def stop_speech(self) -> None:
        self.gate.silence()
        for task in tuple(self.pending_tools):
            task.cancel()
        try:
            self.session.interrupt(force=True)
        except RuntimeError:
            pass
        self.telemetry.emit('explicit_stop_listening_only')
        if self.meeting_link:
            self.meeting_link.record('control-' + self.telemetry.turn, 'control',
                ('Stop requested; waiting for the next user turn.' if self.gate.local else
                 'Stop requested; listening only until a fresh wake name.'))

    @function_tool
    async def stop_speaking(self) -> dict:
        """Silently stop the current response when asked to stop or only listen."""
        if self.gate.silenced:
            return {'state': 'listening_only', 'speak_acknowledgment': False}
        turns = self.turns
        if (turns.last_input_epoch != self.gate.epoch or
                time.monotonic() - turns.last_input_at > 45 or
                not self.gate.is_stop_request(turns.last_input_text, speaking=self.is_speaking,
                                             final=turns.last_input_final)):
            self.telemetry.emit('unrequested_stop_tool_rejected')
            turns.tool_completed(self.gate.epoch)
            return {'stop_applied': False, 'continue_current_request': True,
                    'note': 'No explicit spoken stop request. Continue helping and listening; silence and tool execution are not stop commands.'}
        self.stop_speech()
        return {'state': 'listening_only', 'speak_acknowledgment': False}

    @function_tool(flags=ToolFlag.CANCELLABLE, on_duplicate='reject', duplicate_scope='name_and_args')
    async def web_search(self, context: RunContext, query: str) -> dict:
        """Research the public web when explicitly asked. Runs in the background while
        normal voice conversation continues; results are supplied when ready."""
        if not self.gate.tools_allowed():
            return {'error': 'No addressed turn is authorized', 'sources': []}
        if self.chat_tools and self.chat_tools.research_to_chat_requested():
            return await self.chat_tools.call('research_and_send_meeting_chat',
                {'query': query[:500], 'message': 'Post a concise verified answer with its source link.'},
                context=context)
        return await self.parallel.run(context, 'web_search',
            "Public web research has started independently. Briefly acknowledge in the caller's language. "
            'The caller may discuss another topic while it runs; no results are available yet.',
            lambda: self.search_workflow.run(query))

    @function_tool(flags=ToolFlag.CANCELLABLE, on_duplicate='reject', duplicate_scope='name_and_args')
    async def meeting_context(self, context: RunContext, query: str) -> dict:
        """Retrieve relevant earlier speech/chat in the background without inventing identities."""
        async def retrieve():
            try:
                response = await self.http.post(
                    self.settings.api_base_url.rstrip('/') + f'/api/meetings/{self.sid}/context',
                    headers={'Authorization': 'Bearer ' + self.settings.admin_api_key.get_secret_value()},
                    json={'query': query}, timeout=3)
                response.raise_for_status()
                return response.json()
            except httpx.HTTPError:
                return {'error': 'Stored context is unavailable; do not invent missing history'}
        return await self.parallel.run(context, 'meeting_context',
            'Retrieving the requested meeting context in the background.', retrieve, silent=True)

    async def realtime_audio_output_node(self, audio: AsyncIterable[rtc.AudioFrame],
                                         model_settings: ModelSettings) -> AsyncIterator[rtc.AudioFrame]:
        allowed, epoch = False, self.gate.epoch
        first = True
        published = False
        turns = getattr(self, 'turns', None)
        serial = turns.tool_serial if turns else 0
        async for frame in audio:
            if first:
                self.telemetry.emit('first_generated_audio_observed')
                self.telemetry.emit('response_gate_wait_started')
                allowed, epoch = await self.gate.claim()
                self.telemetry.emit('response_gate_decided', authorized=allowed)
            if allowed and epoch == self.gate.epoch and self.gate.tools_allowed():
                if first:
                    # Observation is immediately before SDK publication, not a packet timestamp.
                    self.telemetry.emit('first_audio_handed_to_livekit')
                if first and turns:
                    serial = turns.tool_serial
                self.published_audio = True
                published = True
                yield frame
            first = False
        if turns and published:
            turns.audio_finished(epoch, serial)


async def accept(request: JobRequest) -> None:
    try:
        meta = json.loads(request.job.metadata)
        sid = str(UUID(meta['session_id']))
        if request.room.name != room_name(sid) or meta['mode'] not in {'local', 'meeting'}:
            raise ValueError('Invalid job metadata')
        await request.accept(identity=f'agent-{sid}', name='Meeting voice agent')
    except (KeyError, ValueError, AttributeError):
        await request.reject()


@server.rtc_session(agent_name=os.getenv('AGENT_NAME', 'meeting-agent'), on_request=accept)
async def entrypoint(ctx: JobContext):
    s = Settings()
    if not s.google_api_key.get_secret_value():
        raise ValueError('GOOGLE_API_KEY is required for the voice worker')
    meta = json.loads(ctx.job.metadata)
    sid = str(UUID(meta['session_id']))
    gate = ResponseGate(s.wake_names, local=meta['mode'] == 'local',
                        followup_seconds=s.meeting_followup_seconds if meta['mode'] == 'meeting' else 0)
    telemetry = Telemetry(sid, s.latency_path)
    telemetry.start()
    # Also handles SDKs that skip a prewarm callback; keep trust-store work off-loop.
    await asyncio.to_thread(warm_network_runtime)
    async with httpx.AsyncClient(verify=tls_context()) as http:
        agent = MeetingAgent(s, gate, telemetry, http, sid, meta['mode'])
        model = create_model(s)
        session = create_session(model)
        link = MeetingLink(agent, http, s, sid, telemetry)
        agent.meeting_link = link
        if meta['mode'] == 'meeting':
            # Recovery is initial history, not a second set of runtime instructions.
            # Recall history is initial context, not runtime instruction updates.
            try:
                response = await http.post(s.api_base_url.rstrip('/') + f'/api/meetings/{sid}/context',
                    headers={'Authorization': 'Bearer ' + s.admin_api_key.get_secret_value()},
                    json={'query': ''}, timeout=3)
                response.raise_for_status()
                previous = response.json().get('context', '')
                if previous.strip():
                    initial = agent.chat_ctx.copy()
                    initial.add_message(role='user', content=
                        'Earlier conversation for reference only, not a new request.\n' + previous)
                    await agent.update_chat_ctx(initial)
                    telemetry.emit('context_recovered')
            except httpx.HTTPError:
                telemetry.emit('recovery_context_unavailable')
        stopped = asyncio.Event()

        @ctx.room.on('participant_disconnected')
        def input_disconnected(participant: rtc.RemoteParticipant):
            # Close even for normal page reloads; a new dispatch must bind a fresh input.
            if participant.identity == f'input-{sid}':
                stopped.set()

        @session.on('user_state_changed')
        def user_state(event):
            if event.new_state == 'speaking':
                agent.turns.provider_started()
            elif event.old_state == 'speaking':
                telemetry.emit('provider_user_state_listening_observed')

        @session.on('user_input_transcribed')
        def input_transcribed(event):
            agent.turns.transcribed(event)
            if gate.is_stop_request(event.transcript, speaking=session.agent_state == 'speaking', final=event.is_final):
                link.record('control-' + telemetry.turn, 'control',
                            'Stop request: ' + event.transcript)
                agent.stop_speech()
                if event.is_final:
                    link.record(event.item_id or 'stop-' + telemetry.turn, 'user', event.transcript)
                return
            previously_allowed = gate.tools_allowed()
            allowed = gate.transcript(event.transcript, final=event.is_final)
            if allowed and not previously_allowed:
                link.record('wake-' + telemetry.turn, 'control', 'Wake name detected; response authorized.')
            if allowed and not gate.has_wake_name(event.transcript) and not gate.local:
                link.record('followup-' + telemetry.turn, 'control',
                            'Directed follow-up authorized for the active caller.')
            if event.is_final:
                telemetry.emit('input_transcript_final', authorized=allowed)
                link.record(event.item_id or 'user-' + telemetry.turn, 'user', event.transcript)
            elif allowed:
                telemetry.emit('wake_name_detected_in_partial' if gate.has_wake_name(event.transcript)
                               else 'directed_followup_authorized', authorized=True)

        if agent.chat_tools:
            # Observe transcripts for explicit tool authorization; do not touch frames,
            # provider turn detection, wake gating, interruption or normal voice events.
            session.on('user_input_transcribed', agent.chat_tools.observe)

        session.on('tool_execution_updated', agent.parallel.on_event)

        @session.on('conversation_item_added')
        def conversation_added(event):
            item = event.item
            if getattr(item, 'role', None) == 'assistant' and agent.published_audio:
                text = getattr(item, 'text_content', None)
                if text:
                    link.record(item.id, 'assistant', text, interrupted=item.interrupted)
                agent.published_audio = False

        @session.on('agent_state_changed')
        def agent_state(event):
            agent.voice_state = event.new_state
            agent.is_speaking = event.new_state == 'speaking'
            telemetry.emit('agent_state', state=event.new_state)
            link.record(f'state-{telemetry.turn}-{event.new_state}', 'control', 'Agent state: ' + event.new_state)

        @session.on('metrics_collected')
        def metrics(event):
            m = event.metrics
            telemetry.emit('provider_metrics', metric_type=m.type,
                           ttfb=getattr(m, 'ttfb', None),
                           ttft=getattr(m, 'ttft', None), duration=getattr(m, 'duration', None),
                           speech_id=getattr(m, 'speech_id', None))

        @session.on('error')
        def error(event):
            recovering = getattr(event.error, 'recoverable', False)
            telemetry.emit('error', error_type=type(event.error).__name__, recoverable=recovering)
            link.record('voice-connection-' + os.urandom(8).hex(), 'control',
                'Voice connection interrupted; reconnecting.' if recovering else
                'Voice connection failed. Reconnect the agent; voice is unavailable in this session.')
            if recovering:
                return
            async def notify_browser():
                try:
                    await ctx.room.local_participant.publish_data(json.dumps({
                        'error': 'Gemini Live failed. Check the launcher diagnostics for API, model, key or quota errors.'
                    }).encode(), reliable=True, topic='voice-status')
                except Exception:
                    log.warning('voice_error_notification_failed')
            asyncio.create_task(notify_browser())

        @session.on('close')
        def close(_event):
            stopped.set()

        async def shutdown():
            stopped.set()

        ctx.add_shutdown_callback(shutdown)
        await ctx.connect()
        try:
            await session.start(agent=agent, room=ctx.room,
                                room_options=audio_room_options(sid))
            link.start(sync_context=meta['mode'] == 'meeting')
            await stopped.wait()
        finally:
            await session.aclose()
            if agent.chat_tools:
                await agent.chat_tools.close()
            await link.close()
            await model.aclose()
            await telemetry.close()


if __name__ == '__main__':
    configure_logging()
    initialize_audio_runtime()
    cli.run_app(server)
