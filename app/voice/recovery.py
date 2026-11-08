"""Bounded workaround for the pinned Google plugin's fatal resumption collision.

LiveKit 1.8.11 treats a failed reconnect handshake as fatal, even when a stale
resume handle is the only problem. Retain normal SDK behavior for every other
error; retry this exact conflict once with fresh transport and SDK history replay.
The private SDK extension points below are covered by explicit contract tests.
"""
import asyncio
import logging

from livekit.agents import APIConnectionError
from livekit.plugins.google.realtime.realtime_api import RealtimeModel, RealtimeSession

log = logging.getLogger(__name__)


def is_resume_collision(error: Exception) -> bool:
    text = str(error).casefold()
    return '1008' in text and 'session is already connected to an existing client' in text


class RecoveringRealtimeSession(RealtimeSession):
    def __init__(self, model):
        self._collision_retries = 0
        self._recover_collision = False
        super().__init__(model)

    def _emit_error(self, error: Exception, recoverable: bool) -> None:
        if (not recoverable and is_resume_collision(error) and self._collision_retries < 1
                and not self._msg_ch.closed):
            self._recover_collision = True
            # Prevent AgentSession closing before the transport can be recovered.
            super()._emit_error(error, recoverable=True)
            return
        super()._emit_error(error, recoverable=recoverable)

    def _report_connection_acquired(self, elapsed: float) -> None:
        super()._report_connection_acquired(elapsed)
        # Bound consecutive failed handshakes, not the lifetime of a meeting.
        # A second independent network drop after a successful recovery is recoverable too.
        if self._collision_retries:
            log.info('voice_connection_recovered')
        self._collision_retries = 0

    async def _main_task(self) -> None:
        while True:
            try:
                await super()._main_task()
                return
            except APIConnectionError:
                if not self._recover_collision or self._msg_ch.closed:
                    raise
                self._recover_collision = False
                self._collision_retries += 1
                await self._close_active_session()
                self._session_resumption_handle = None
                self._resumption_chat_ctx = None
                self._num_retries = 0
                log.warning('voice_resume_collision_recovering_with_retained_history')
                await asyncio.sleep(.75)


class RecoveringRealtimeModel(RealtimeModel):
    def session(self, *, turn_detection_disabled: bool = False) -> RealtimeSession:
        session = RecoveringRealtimeSession(self)
        self._sessions.add(session)
        return session
