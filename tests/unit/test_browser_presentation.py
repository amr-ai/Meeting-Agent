import asyncio
import struct
from types import SimpleNamespace
from uuid import uuid4

from app.agent.parallel_tools import ParallelTools
from app.browser.presentation import Presentation
from app.browser.presentation_api import send_latest
from tests.unit.test_voice_tool_regression import agent_state

FRAME = SimpleNamespace(mime_type='image/png', width=1280, height=720, data=b'image')


async def test_render_ack_designation_exact_revision_and_timeout():
    state = Presentation()
    state.publish('browser:1', FRAME, 4)
    assert (await state.wait_rendered('browser:1'))['status'] == 'no_viewer'
    primary, secondary = [state.connect(uuid4()) for _ in range(2)]
    primary.sent = secondary.sent = 1
    waiting = asyncio.create_task(state.wait_rendered('browser:1', seconds=.1))
    assert state.ack(secondary, 1, 1)
    assert not state.ack(primary, 0, 1)
    assert not waiting.done()
    assert state.ack(primary, 1, 2)
    assert (await waiting)['status'] == 'rendered'
    state.begin()
    assert (await state.wait_rendered('browser:1'))['status'] == 'superseded'
    state.publish('browser:2', FRAME, 4)
    assert struct.unpack('>Q', state.latest.packet[:8]) == (2,)
    assert (await state.wait_rendered('browser:2', seconds=.01))['status'] == 'timed_out'
    assert not state.ack(primary, 1, 2)
    assert (await state.wait_rendered('browser:1'))['status'] == 'superseded'


async def test_slow_viewer_has_one_inflight_frame_and_other_viewers_get_latest():
    state = Presentation()
    slow, fast = [state.connect(uuid4()) for _ in range(2)]

    class Sink:
        def __init__(self):
            self.data = asyncio.Queue()

        async def send_bytes(self, data):
            self.data.put_nowait(struct.unpack('>Q', data[:8])[0])

    sinks = [Sink(), Sink()]
    state.publish('browser:1', FRAME, 1)
    tasks = [asyncio.create_task(send_latest(sink, state, viewer)) for sink, viewer in zip(sinks, (slow, fast))]
    try:
        assert [await asyncio.wait_for(sink.data.get(), 1) for sink in sinks] == [1, 1]
        state.ack(fast, 1, 4)
        state.publish('browser:2', FRAME, 1)
        state.publish('browser:3', FRAME, 1)
        assert await asyncio.wait_for(sinks[1].data.get(), 1) == 3
        assert sinks[0].data.empty() and state.ack(fast, 3, 5)
        assert not state.ack(slow, 1, 7)  # Stale credit lets the lagging socket catch up.
        assert await asyncio.wait_for(sinks[0].data.get(), 1) == 3
        state.disconnect(slow)
        assert (await state.wait_rendered('browser:3'))['status'] == 'rendered'
    finally:
        state.end()
        await asyncio.wait_for(asyncio.gather(*tasks), 1)


async def test_mid_revision_disconnect_and_reconnect():
    state = Presentation()
    viewer = state.connect(uuid4())
    state.publish('browser:1', FRAME, 2)
    pending = asyncio.create_task(state.wait_rendered('browser:1'))
    await asyncio.sleep(0)
    state.disconnect(viewer)
    assert (await pending)['status'] == 'disconnected'
    replacement = state.connect(viewer.sid)
    replacement.sent = 1
    assert state.ack(replacement, 1, 3)
    assert (await state.wait_rendered('browser:1'))['status'] == 'rendered'


async def test_native_visual_reply_is_held_until_ack_without_blocking_later_voice():
    agent, _ = agent_state()
    agent.native_tool_replies = True
    agent.native_tool_model = SimpleNamespace(register_native_tool=lambda *_: True)
    tools = ParallelTools(agent)
    state = Presentation()
    viewer = state.connect(uuid4())
    state.publish('browser:1', FRAME, 1)
    viewer.sent = 1
    progressed = asyncio.Event()

    async def update(*args, **kwargs):
        progressed.set()

    async def run():
        return await tools.run(SimpleNamespace(function_call=SimpleNamespace(call_id=uuid4().hex), update=update),
            'control_project_browser', 'Checking', lambda: state.wait_rendered(state.latest.version),
            native_reply=True, same_turn=True, hold_reply=True)

    assert agent.gate.transcript('Khaled open the project')
    pending = asyncio.create_task(run())
    await progressed.wait()
    assert agent.gate.decide() == (False, 'presentation_pending')
    assert state.ack(viewer, 1, 4)
    assert (await pending).output['status'] == 'rendered'
    assert agent.gate.decide()[0]

    state.publish('browser:2', FRAME, 1)
    viewer.sent = 2
    progressed.clear()
    pending = asyncio.create_task(run())
    await progressed.wait()
    assert not agent.gate.decide()[0]
    agent.gate.reset()
    assert agent.gate.transcript('Khaled what is 2 + 2?') and agent.gate.decide()[0]
    assert state.ack(viewer, 2, 4)
    result = await pending
    assert result.output == {'status': 'superseded'} and not result.reply_required
    assert not agent.gate.reply_held and agent.gate.claimed
