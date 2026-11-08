"""Distinguish Gemini generation notifications from actual transcribed user turns."""
import time


class VoiceTurns:
    def __init__(self, agent):
        self.agent = agent
        self.input_id = None
        self.awaiting_transcript = False
        self.awaiting_tool_reply = False
        self.tool_serial = 0
        self.last_input_text = ''
        self.last_input_at = 0.0
        self.last_input_epoch = -1
        self.last_input_final = False

    def provider_started(self):
        if self.agent.gate.silenced:
            return
        # Gemini also emits this on model/tool continuations. It is not a reliable
        # physical microphone boundary and must not cancel/revoke its own tool work.
        if (self.agent.pending_tools or self.awaiting_tool_reply) and self.agent.gate.tools_allowed():
            self.agent.telemetry.emit('tool_continuation_preserved')
            return
        if not self.awaiting_transcript:
            self.agent.gate.reset()
            self.agent.telemetry.begin_turn()
            self.awaiting_transcript = True

    def transcribed(self, event):
        if not event.transcript.strip():
            return
        self.last_input_text = event.transcript
        self.last_input_at = time.monotonic()
        self.last_input_final = getattr(event, 'is_final', True)
        item_id = getattr(event, 'item_id', None)
        new_input = self.awaiting_transcript or (item_id is not None and item_id != self.input_id)
        if not new_input:
            self.last_input_epoch = self.agent.gate.epoch
            return
        if not self.awaiting_transcript:
            self.agent.gate.reset()
            self.agent.telemetry.begin_turn()
        self.input_id = item_id
        self.awaiting_transcript = False
        self.awaiting_tool_reply = False
        self.last_input_epoch = self.agent.gate.epoch
        for task in tuple(self.agent.pending_tools):
            task.cancel()

    def tool_started(self):
        self.agent.gate.commit_turn()
        self.awaiting_tool_reply = True

    def tool_completed(self, epoch):
        if self.agent.gate.rearm_tool_reply(epoch):
            self.tool_serial += 1
            self.awaiting_tool_reply = True
            self.agent.telemetry.emit('tool_reply_authorized')

    def audio_finished(self, epoch, serial):
        if epoch == self.agent.gate.epoch and serial == self.tool_serial and not self.agent.pending_tools:
            self.awaiting_tool_reply = False
            gate = self.agent.gate
            if gate.turn_committed and gate.authorized and not gate.silenced:
                gate.active_until = time.monotonic() + gate.followup_seconds
