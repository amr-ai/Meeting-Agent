import asyncio
import ssl

import pytest
from livekit.agents import APIConnectionError
from livekit.plugins.google.realtime.realtime_api import RealtimeSession

from app.agent.worker import create_model
from app.voice.network import tls_context, warm_network_runtime
from app.voice.recovery import is_resume_collision

COLLISION = '1008 None. BidiGenerateContent session is already connected to an existing client'


@pytest.mark.parametrize('message,expected', [
    (COLLISION, True), ('1008 invalid API key', False),
    ('1006 abnormal closure', False), ('1007 invalid argument', False),
])
def test_only_exact_resumption_conflict_can_trigger_fallback(message, expected):
    assert is_resume_collision(RuntimeError(message)) == expected


async def test_voice_session_constructs_without_blocking_tls_initialization(settings, monkeypatch):
    await asyncio.to_thread(warm_network_runtime)
    context = tls_context()

    def forbidden(*args, **kwargs):
        pytest.fail('Voice session must reuse prewarmed certificate contexts')

    async def idle(self):
        pass

    monkeypatch.setattr(ssl, 'create_default_context', forbidden)
    monkeypatch.setattr(RealtimeSession, '_main_task', idle)
    model = create_model(settings)
    session = model.session()
    try:
        # Verify the actual installed Google SDK accepted the public HttpOptions
        # and reused our verified context across HTTP, aiohttp and WebSocket.
        client = session._client._api_client
        assert client._websocket_ssl_ctx['ssl'] is context
        assert client._websocket_ssl_ctx['ping_interval'] == 10
        assert client._websocket_ssl_ctx['ping_timeout'] == 10
        assert client._async_client_session_request_args['ssl'] is context
        assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
        await session._main_atask
    finally:
        await session.aclose()


async def test_stale_resume_collision_recovers_once_and_preserves_chat_history(settings, monkeypatch):
    emitted, attempts = [], []

    async def failing_then_working(self):
        attempts.append((self._session_resumption_handle, self._chat_ctx))
        if len(attempts) == 1:
            self._session_resumption_handle = 'synthetic-stale-handle'
            self._resumption_chat_ctx = self._chat_ctx.copy()
            self._emit_error(RuntimeError(COLLISION), recoverable=False)
            raise APIConnectionError('Failed to connect to Gemini Live')

    monkeypatch.setattr(RealtimeSession, '_main_task', failing_then_working)
    monkeypatch.setattr(RealtimeSession, '_emit_error',
                        lambda self, error, recoverable: emitted.append(recoverable))
    session = create_model(settings).session()
    session._chat_ctx.add_message(role='user', content='Earlier meeting question')
    try:
        await asyncio.wait_for(session._main_atask, timeout=3)
        assert len(attempts) == 2 and attempts[1][0] is None
        assert attempts[0][1] is attempts[1][1]
        assert session._chat_ctx.items[0].text_content == 'Earlier meeting question'
        assert emitted == [True] and session._collision_retries == 1
    finally:
        await session.aclose()


async def test_successful_connection_renews_budget_for_a_later_independent_drop(settings, monkeypatch):
    emitted, attempts = [], []

    async def separate_drops(self):
        attempts.append(1)
        if len(attempts) in {1, 3}:
            self._emit_error(RuntimeError(COLLISION), recoverable=False)
            raise APIConnectionError('Resume handshake conflict')
        if len(attempts) == 2:
            self._report_connection_acquired(.1)
            self._emit_error(RuntimeError(COLLISION), recoverable=False)
            raise APIConnectionError('Later independent resume conflict')
        self._report_connection_acquired(.1)

    monkeypatch.setattr(RealtimeSession, '_main_task', separate_drops)
    monkeypatch.setattr(RealtimeSession, '_emit_error',
                        lambda self, error, recoverable: emitted.append(recoverable))
    session = create_model(settings).session()
    try:
        # First conflict -> fresh success -> another conflict -> fresh attempt.
        # A third consecutive failed handshake must still remain fatal.
        with pytest.raises(APIConnectionError):
            await session._main_atask
        assert len(attempts) == 3 and emitted == [True, True, False]
    finally:
        await session.aclose()


@pytest.mark.parametrize('message,expected_attempts,expected_errors', [
    ('1008 invalid API key', 1, [False]),
    (COLLISION, 2, [True, False]),
])
async def test_recovery_is_bounded_and_does_not_hide_other_fatal_errors(
        settings, monkeypatch, message, expected_attempts, expected_errors):
    attempts, emitted = [], []

    async def failing(self):
        attempts.append(1)
        self._emit_error(RuntimeError(message), recoverable=False)
        raise APIConnectionError('Failed to connect')

    monkeypatch.setattr(RealtimeSession, '_main_task', failing)
    monkeypatch.setattr(RealtimeSession, '_emit_error',
                        lambda self, error, recoverable: emitted.append(recoverable))
    session = create_model(settings).session()
    try:
        with pytest.raises(APIConnectionError):
            await asyncio.wait_for(session._main_atask, timeout=3)
        assert len(attempts) == expected_attempts and emitted == expected_errors
    finally:
        await session.aclose()
