"""Use LiveKit's public async-tool lifecycle without blocking the voice turn."""
from livekit.agents.llm import ToolResult


class ParallelTools:
    def __init__(self, agent):
        self.agent = agent
        self.calls = {}
        self.inline = {}

    async def run(self, context, name, progress, work, *, silent=False):
        agent = self.agent
        if not agent.gate.tools_allowed():
            return {'error': 'No addressed tool operation is authorized'}
        call_id = context.function_call.call_id
        record = {'name': name, 'status': 'running', 'stop_serial': agent.gate.stop_serial}
        self.calls[call_id] = record
        # This is the original addressed turn's acknowledgment, not a stale result.
        agent.turns.tool_started()
        agent.turns.tool_completed(agent.gate.epoch)
        try:
            # Public SDK API: first update releases the conversation; the remaining
            # coroutine belongs to the async-tool executor, not pending voice tasks.
            await context.update(progress, silent=silent)
            result = await work()
            record['status'] = 'done'
            agent.telemetry.emit('parallel_tool_completed', operation=name)
            if record['stop_serial'] != agent.gate.stop_serial or agent.gate.silenced:
                # Keep the result in context, but don't restart speech after "stop".
                return ToolResult(result.output if isinstance(result, ToolResult) else result, reply_required=False)
            return result
        except BaseException:
            record['status'] = 'cancelled_or_failed'
            raise

    def on_event(self, event):
        update = event.update
        if update.type == 'tool_call_started' and update.function_call.name in {'lk_agents_get_running_tasks', 'lk_agents_cancel_task'}:
            if self.agent.gate.tools_allowed():
                self.inline[update.function_call.call_id] = self.agent.gate.epoch
                self.agent.turns.tool_started()
            return
        if update.type == 'tool_call_ended' and update.call_id in self.inline:
            self.agent.turns.tool_completed(self.inline.pop(update.call_id))
            return
        if update.type != 'tool_reply_updated' or update.status != 'scheduled':
            return
        # The SDK coalesces completed results and schedules them only when idle.
        # Accept only replies originating from our explicitly authorized calls.
        records = [record for call_id, record in self.calls.items()
                   if any(entry == call_id or entry.startswith(call_id + '_') for entry in update.update_ids)]
        gate = self.agent.gate
        if not records or gate.silenced or not any(r['stop_serial'] == gate.stop_serial for r in records):
            return
        gate.authorize_background_reply()
        self.agent.turns.awaiting_tool_reply = True
        self.agent.turns.tool_serial += 1
        self.agent.telemetry.emit('parallel_result_reply_scheduled', tasks=len(records))
