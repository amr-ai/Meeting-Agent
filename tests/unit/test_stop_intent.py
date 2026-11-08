import time
from types import SimpleNamespace

import pytest

from app.agent.gating import ResponseGate
from app.agent.worker import MeetingAgent
from tests.unit.test_voice_tool_regression import agent_state


@pytest.mark.parametrize('text', [
    'خالد خلاص ابحثلي عن ورقة بحثية واكتبها في الشات',
    'خلاص دورلي على آخر بحث', 'شكرا', 'خالد شكرا',
    'خالد متسكتش وكمل البحث', 'خالد لما اقول اسكت تبقى تسكت',
    'عايزك تكتب كلمة اسكت في الشات', 'خالد اشرح معنى خلاص',
    "Khaled, don't stop talking", 'Please search for stop speaking detection',
    'Khaled say be quiet in Arabic',
])
@pytest.mark.parametrize('speaking', [False, True])
def test_work_requests_thanks_negation_and_quoted_stop_never_mute(text, speaking):
    gate = ResponseGate('Khaled,خالد', followup_seconds=30)
    gate.transcript('Khaled help')
    assert not gate.is_stop_request(text, speaking=speaking)
    assert not gate.silenced and gate.tools_allowed()


@pytest.mark.parametrize('text', [
    'يا خالد اسكت بقى', 'ممكن تسكت لو سمحت', 'خلاص كفاية',
    'خالد خليك سامع', 'اسكت وخليك سامع', 'stop talking please',
    'Khaled please be quiet now',
])
def test_explicit_spoken_stop_still_works(text):
    gate = ResponseGate('Khaled,خالد', followup_seconds=30)
    gate.transcript('Khaled help')
    assert gate.is_stop_request(text)


def test_cumulative_partial_done_word_cannot_stop_a_later_work_request():
    gate = ResponseGate('خالد', followup_seconds=30)
    gate.transcript('خالد')
    assert not gate.is_stop_request('خالد خلاص', final=False, speaking=True)
    assert not gate.is_stop_request('خالد خلاص ابحثلي عن RAG', final=True, speaking=True)
    assert gate.is_stop_request('خالد خلاص', final=True)
    assert gate.is_stop_request('خالد اسكت', final=False, speaking=True)


async def test_pause_and_stale_unchanged_recall_metadata_preserve_followup_window():
    gate = ResponseGate('خالد', followup_seconds=30)
    gate.set_reported_speaker('amr')
    gate.transcript('خالد')
    await gate.claim()
    gate.speaker_observed = time.monotonic() - 20
    gate.reset()
    assert not gate.silenced
    assert gate.transcript('سامعني؟')
    assert (await gate.claim())[0]
    gate.set_reported_speaker('different-person')
    gate.reset()
    assert not gate.transcript('This is unrelated conversation')


async def test_model_cannot_silence_without_current_explicit_spoken_request():
    agent, events = agent_state()
    agent.is_speaking = True
    agent.gate.transcript('Khaled help')
    agent.turns.transcribed(SimpleNamespace(item_id='request', transcript='خالد ابحث عن RAG', is_final=True))
    agent.gate.transcript('خالد ابحث عن RAG')
    agent.stop_speech = lambda: pytest.fail('Model tool must not mute on a task request')
    result = await MeetingAgent.stop_speaking(agent)
    assert not result['stop_applied'] and not agent.gate.silenced
    assert 'unrequested_stop_tool_rejected' in events
    assert (await agent.gate.claim())[0]


async def test_model_cannot_reuse_old_stop_intent_after_new_epoch():
    agent, _ = agent_state()
    agent.is_speaking = False
    agent.gate.transcript('Khaled help')
    agent.turns.transcribed(SimpleNamespace(item_id='stop', transcript='خالد اسكت', is_final=True))
    agent.gate.reset()
    agent.gate.transcript('Khaled new request')
    agent.stop_speech = lambda: pytest.fail('Stale stop transcript cannot mute a new turn')
    assert not (await MeetingAgent.stop_speaking(agent))['stop_applied']


async def test_model_stop_tool_accepts_current_explicit_stop_once():
    agent, _ = agent_state()
    agent.is_speaking = True
    agent.turns.transcribed(SimpleNamespace(item_id='stop', transcript='خالد اسكت', is_final=True))
    agent.gate.transcript('خالد اسكت')
    applied = []

    def stop():
        applied.append(True)
        agent.gate.silence()

    agent.stop_speech = stop
    assert (await MeetingAgent.stop_speaking(agent))['state'] == 'listening_only'
    await MeetingAgent.stop_speaking(agent)
    assert applied == [True] and agent.gate.silenced
