"""Bounded context retrieval and reuse of the compiled chat workflow."""
import pytest

from app.memory.context import context
from app.storage.models import Utterance
from app.workflows.chat_tools import ChatToolsWorkflow


async def _seed(store, sid, count, start=0.0):
    for index in range(count):
        await store.upsert_utterance(Utterance(
            meeting_id=sid, bot_id='bot-1', participant_id='p1', speaker='Khaled',
            text=f'line {index}', start=start + index, source='gemini-live',
            provider_event_id=f'{sid}-{index}'))


async def test_context_reads_current_final_and_same_key_corrections(store):
    db, sid = store
    await _seed(db, sid, 1)
    assert 'line 0' in await context(db, sid)
    await db.execute("""UPDATE utterances SET payload=json_set(payload,'$.text','corrected','$.speaker','Mariam')
                     WHERE meeting_id=? AND start=0""", (sid,))
    updated = await context(db, sid)
    assert 'Mariam: corrected' in updated and 'line 0' not in updated
    await db.execute('UPDATE utterances SET final=0 WHERE meeting_id=? AND start=0', (sid,))
    assert 'corrected' not in await context(db, sid)


async def test_hour_of_context_keeps_early_topic_and_recent_correction(store):
    db, sid = store
    await db.execute('INSERT INTO memory VALUES (?,?,?)', (sid, 'decision', 'Ship the revised design'))
    for index in range(241):
        await db.upsert_utterance(Utterance(meeting_id=sid, bot_id='bot-1', participant_id='p1',
            speaker='Khaled', text='Architecture starts here' if index == 0 else 'meeting discussion ' * 40,
            start=index * 15, source='recall-live', provider_event_id=str(index)))
    await db.add_conversation(sid, 'correction', 'user', 'Correction: use the revised architecture.')
    snapshot = await context(db, sid, 'architecture', limit=3000)
    assert len(snapshot) <= 3000
    assert 'Ship the revised design' in snapshot and 'Architecture starts here' in snapshot
    assert 'Correction: use the revised architecture.' in snapshot
    assert len(await db.context_utterances(sid, ['architecture'])) <= 40


async def test_one_workflow_instance_serves_many_meetings(store):
    db, sid = store
    await db.create('second-meeting', 'meeting', 7200)
    workflow = ChatToolsWorkflow(db, sender=None)

    first = await workflow.run('read_meeting_chat', {}, authorized=True, sid=sid)
    second = await workflow.run('read_meeting_chat', {}, authorized=True, sid='second-meeting')
    missing = await workflow.run('read_meeting_chat', {}, authorized=True, sid='absent')

    assert 'error' not in first and 'error' not in second
    assert missing == {'error': 'Meeting not found'}


async def test_workflow_still_rejects_unauthorized_and_unbound_meeting(store):
    db, _ = store
    workflow = ChatToolsWorkflow(db, sender=None)

    assert (await workflow.run('read_meeting_chat', {}))['error'] == \
        'No addressed voice/chat operation is authorized'
    # No sid bound anywhere: must not guess one.
    assert (await workflow.run('read_meeting_chat', {}, authorized=True))['error'] == \
        'Meeting not found'


async def test_graph_is_not_rebuilt_per_call(store):
    db, sid = store
    workflow = ChatToolsWorkflow(db, sender=None)
    graph = workflow.graph
    await workflow.run('read_meeting_chat', {}, authorized=True, sid=sid)
    assert workflow.graph is graph


@pytest.mark.parametrize('operation', ['send_meeting_chat', 'research_and_send_meeting_chat'])
async def test_sending_still_requires_an_idempotency_key(store, operation):
    db, sid = store
    workflow = ChatToolsWorkflow(db, sender=None)
    result = await workflow.run(operation, {'message': 'hi'}, authorized=True, sid=sid)
    assert 'idempotency key' in result['error']
