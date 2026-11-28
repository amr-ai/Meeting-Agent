import asyncio
import json
import os
import time
from datetime import UTC, datetime
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import asyncpg
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.main import create_app, supervise_once
from app.storage.history import Enrollment
from app.storage.models import Utterance
from app.storage.postgres import ArchiveSync, PostgresRepository, UnknownProject
from app.storage.sqlite import Store
from tests.integration.test_api import FakeLiveKit, FakeRecall
from tests.unit.test_security import signed_headers

ORIGIN = 'http://127.0.0.1:8000'
LOCAL = {'Origin': ORIGIN, 'X-Meeting-Dashboard': '1'}
MEETING = 'https://meet.google.com/abc-defg-hij'
LINKS = [
    {'key': 'source-code', 'type': 'github', 'label': 'GitHub', 'url': 'https://github.com/amr-ai/Meeting-Agent'},
    {'key': 'docs', 'type': 'documentation', 'label': 'Docs', 'url': 'https://example.org/docs'},
]


@pytest.fixture
def postgres_dsn():
    dsn = os.environ.get('MEETING_AGENT_TEST_POSTGRES_DSN')
    if not dsn:
        pytest.skip('Requires a disposable local PostgreSQL instance with the M1 migration')
    target = urlsplit(dsn)
    assert target.hostname in {'127.0.0.1', 'localhost', '::1'}, 'Integration database must be local'
    assert target.path in {'/meeting_agent_verify', '/meeting_agent_test'}, 'Use a disposable test database'
    return dsn


async def sync_all(sync):
    while await sync.drain():
        pass


class MeetingRecall(FakeRecall):
    async def create(self, meeting_url, bridge_url, *, bot_name=None):
        return {'id': str(uuid4())}

    async def send_chat_message(self, bot_id, content):
        return {}


def auth_headers(settings):
    return {'Authorization': 'Bearer ' + settings.admin_api_key.get_secret_value()}


def closed_session_client(app):
    return TestClient(app, base_url=ORIGIN, client=('127.0.0.1', 50000))


async def eventually(check):
    for _ in range(240):
        if result := await check():
            return result
        await asyncio.sleep(.05)
    pytest.fail('The expected durable state was not reached')


def test_dashboard_crud_scoped_resource_lookup_and_opt_in(settings, postgres_dsn):
    settings = settings.model_copy(update={'supabase_persistence_enabled': True,
        'supabase_owner_id': uuid4(), 'supabase_db_dsn': SecretStr(postgres_dsn)})
    recall = MeetingRecall()
    app = create_app(settings, FakeLiveKit(), recall)
    auth = auth_headers(settings)
    join = {'meeting_url': MEETING, 'consent_confirmed': True, 'persona': 'adam'}
    project = {'name': 'Meeting Agent', 'description': 'Local test', 'links': LINKS}
    with closed_session_client(app) as client:
        assert client.get('/api/dashboard').json()['projects_enabled']
        assert client.post('/api/dashboard/projects', json=project).status_code == 403
        assert client.get('/api/dashboard/projects', headers={'X-Forwarded-For': '127.0.0.1'}).status_code == 404
        assert client.post('/api/dashboard/projects', json=project, headers=LOCAL).status_code == 201
        project_id = client.get('/api/dashboard/projects').json()['projects'][0]['id']
        project['description'] = 'Updated description'
        assert client.put(f'/api/dashboard/projects/{project_id}', json=project, headers=LOCAL).json()['links'] == LINKS
        bad = {**project, 'links': [{**LINKS[0], 'url': 'https://example.org/?token=test'}]}
        assert client.post('/api/dashboard/projects', json=bad, headers=LOCAL).status_code == 422
        assert client.post('/api/dashboard/join', headers=LOCAL, json={
            **join, 'persist_meeting': True, 'consent_confirmed': False,
        }).status_code == 400
        profile = {'name': 'Human Tester', 'role': 'Technical lead', 'info': {'skills': ['Python']},
                   'project_ids': [project_id], 'external_links': [LINKS[0]]}
        saved = client.post('/api/dashboard/profiles', headers=LOCAL, json=profile)
        assert saved.status_code == 201
        profile_id = saved.json()['id']
        profile['role'] = 'Engineer'
        assert client.put(f'/api/dashboard/profiles/{profile_id}', headers=LOCAL, json=profile).status_code == 200
        assert client.get('/api/dashboard/profiles').json()['profiles'][0]['role'] == 'Engineer'

        joined = client.post('/api/dashboard/join', headers=LOCAL, json={**join, 'project_id': project_id})
        assert joined.status_code == 200, joined.text
        sid, mid = joined.json()['id'], joined.json()['meeting_id']
        path = f'/api/meetings/{sid}'
        assert client.get(path + '/project/resource?resource_type=github').status_code == 401
        assert client.get(path + '/project/resource?resource_type=github&resource_key=source-code',
                          headers=auth).json()['resource']['url'] == LINKS[0]['url']
        assert client.get(path + '/project/resources', headers=auth).json()['resources'] == LINKS
        assert client.get(path + '/project/profiles?query=Engineer', headers=auth).json()['profiles'][0]['id'] == profile_id
        assert not client.portal.call(app.state.archive_repository.meeting_exists, UUID(mid))
        assert client.delete(f'/api/dashboard/projects/{project_id}', headers=LOCAL).status_code == 409
        assert client.post(path + '/leave', headers=auth).status_code == 200

        response = client.post('/api/dashboard/join', headers=LOCAL, json={**join,
            'meeting_url': 'https://meet.google.com/abc-defg-ijk', 'persist_meeting': True})
        assert response.status_code == 200
        standalone = response.json()
        current = client.get(f"/api/meetings/{standalone['id']}/project", headers=auth).json()
        assert current['project'] is None and current['meeting_id'] == standalone['meeting_id']
        lookup = f"/api/meetings/{standalone['id']}/project/lookup"
        assert client.get(lookup, params={'name': 'Meeting Agent'}).status_code == 401
        other = client.post('/api/dashboard/projects', headers=LOCAL, json={'name': 'Meeting Agent Web'})
        assert other.status_code == 201
        exact = client.get(lookup, headers=auth, params={'name': ' meeting agent '}).json()
        assert exact == {'status': 'ok', 'project': project}
        ambiguous = client.get(lookup, headers=auth, params={'name': 'Meeting'}).json()
        assert ambiguous['status'] == 'ambiguous'
        assert [choice['name'] for choice in ambiguous['choices']] == ['Meeting Agent', 'Meeting Agent Web']
        assert client.get(lookup, headers=auth, params={'name': '%'}).json() == {'status': 'not_found'}
        mention = {'utterance': 'هات رابط Meeting-Agent من قاعدة البيانات'}
        assert client.post(lookup, json=mention).status_code == 401
        assert client.post(lookup, headers=auth, json=mention).json() == exact
        assert client.post(lookup, headers=auth, json={'utterance': 'ابحث في قاعدة البيانات'}).json() == {
            'status': 'not_found',
        }
        catalog = f"/api/meetings/{standalone['id']}/catalog/query"
        count = {'entity': 'projects', 'operation': 'count'}
        assert client.post(catalog, json=count).status_code == 401
        assert client.post(catalog, headers=auth, json={**count, 'sql': 'SELECT 1'}).status_code == 422
        assert client.post(catalog, headers=auth, json=count).json() == {'status': 'ok', 'total': 2, **count}
        assert client.post(catalog, headers=auth, json={**count, 'text': 'No such project'}).json()['total'] == 0
        first_page = {'entity': 'projects', 'operation': 'list', 'limit': 1, 'text': 'Meet Agen', 'sort': 'newest'}
        listed = client.post(catalog, headers=auth, json=first_page).json()
        assert listed['total'] == 2 and [row['name'] for row in listed['records']] == ['Meeting Agent Web']
        github = {**first_page, 'text': 'updated desc', 'resource_type': 'github', 'include_links': True}
        links = client.post(catalog, headers=auth, json=github).json()
        assert links['total'] == 1 and links['records'][0]['links'] == [LINKS[0]]
        profiles = {'entity': 'profiles', 'operation': 'list', 'text': 'eng', 'project': 'meet agen'}
        matched = client.post(catalog, headers=auth, json=profiles).json()
        assert matched['records'] == [{'name': 'Human Tester', 'role': 'Engineer'}]
        sql_route = f"/api/meetings/{standalone['id']}/catalog/sql"
        statement = {'sql': '''SELECT p.name, count(DISTINCT pp.profile_id) AS people, count(l.url) AS links
            FROM projects p JOIN profile_projects pp ON pp.project_id=p.id
            JOIN project_links l ON l.project_id=p.id AND l.type='github'
            GROUP BY p.id HAVING COUNT(l.url) > 0 ORDER BY people DESC'''}
        assert client.post(sql_route, json=statement).status_code == 401
        assert client.post(f'/api/meetings/{uuid4()}/catalog/sql', headers=auth, json=statement).status_code == 404
        assert client.post(sql_route, headers=auth, json=statement).json() == {
            'status': 'ok', 'columns': ['name', 'people', 'links'], 'rows': [['Meeting Agent', 1, 1]],
            'truncated': False,
        }
        assert client.post(sql_route, headers=auth, json={'sql': 'SELECT info FROM profiles'}).json() == {
            'status': 'invalid_query',
        }
        client.portal.call(eventually, lambda: app.state.archive_repository.meeting_exists(UUID(current['meeting_id'])))
        assert client.delete(f'/api/dashboard/projects/{project_id}', headers=LOCAL).status_code == 200
        assert client.get('/api/dashboard/profiles').json()['profiles'][0]['project_ids'] == []
        assert client.delete(f'/api/dashboard/profiles/{profile_id}', headers=LOCAL).status_code == 200
        assert client.get('/api/dashboard/profiles').json()['profiles'] == []


@pytest.mark.asyncio
async def test_database_role_enforces_isolation_and_there_are_four_tables(postgres_dsn):
    first = PostgresRepository(postgres_dsn, uuid4())
    second = PostgresRepository(postgres_dsn, uuid4())
    await first.open()
    await second.open()
    try:
        project = await first.save_project('First owner', '', LINKS)
        assert not await second.search_projects('First owner')
        assert not await second.mentioned_projects('look up First owner')
        foreign_count = await second.query_catalog(entity='projects', operation='count', text='',
            project='', resource_type=None, sort='name', limit=8, include_links=False)
        assert foreign_count['total'] == 0
        assert await second.catalog_snapshot() == ([], [])
        assert await second.project(project['id']) is None
        assert await second.save_project('Denied', '', [], project['id']) is None
        assert not await second.delete_project(project['id'])
        with pytest.raises(UnknownProject):
            await second.save_profile('Cross owner', '', {}, [project['id']], [])
        async with first.pool.acquire() as conn:
            assert not await conn.fetch('SELECT id FROM meeting_app.projects')
            rows = await conn.fetch('''SELECT tablename,rowsecurity FROM pg_tables
                WHERE schemaname='meeting_app' ORDER BY tablename''')
            assert [row['tablename'] for row in rows] == ['meeting_data', 'meetings', 'profiles', 'projects']
            assert all(row['rowsecurity'] for row in rows)
            assert not await conn.fetchval('''SELECT has_table_privilege(current_user,
                'meeting_app.projects','TRUNCATE')''')
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await conn.execute("INSERT INTO meeting_app.projects(owner_id,name) VALUES ($1,'no scope')",
                                   first.owner_id)
    finally:
        await first.close()
        await second.close()


def recall_event(event, bot_id, data):
    return json.dumps({'event': event, 'data': {'bot': {'id': bot_id}, 'data': data}}).encode()


def observation(relative=1, absolute=None):
    value = absolute if absolute is not None else time.time()
    return {'relative': relative, 'absolute': datetime.fromtimestamp(value, UTC).isoformat()}


def words(text, relative=1, absolute=None):
    return {'participant': {'id': 7, 'name': 'Human Speaker'}, 'words': [
        {'text': text, 'start_timestamp': observation(relative, absolute)}]}


def test_one_canonical_meeting_projects_supported_events_and_reconciles(settings, postgres_dsn):
    settings = settings.model_copy(update={'supabase_persistence_enabled': True,
        'supabase_owner_id': uuid4(), 'supabase_db_dsn': SecretStr(postgres_dsn),
        'supabase_retention_days': 0})
    app = create_app(settings, FakeLiveKit(), MeetingRecall())
    auth = auth_headers(settings)
    with closed_session_client(app) as client:
        project = client.post('/api/dashboard/projects', headers=LOCAL, json={
            'name': 'Meeting Context', 'links': LINKS,
        }).json()
        base = {'consent_confirmed': True, 'persist_meeting': True, 'project_id': project['id'],
                'meeting_url': 'https://zoom.us/j/12345678901?pwd=fixture-private-password'}
        first = client.post('/api/dashboard/join', headers=LOCAL, json={**base, 'persona': 'adam'}).json()
        assert client.post('/api/dashboard/join', headers=LOCAL, json={**base, 'persona': 'mariam',
            'meeting_url': 'https://sprints.zoom.us/j/12345678901?pwd=another-invite'}).status_code == 409
        mid = UUID(first['meeting_id'])
        repo, store = app.state.archive_repository, app.state.store
        primary = client.get(f"/api/meetings/{first['id']}", headers=auth).json()['bot_id']
        client.portal.call(supervise_once, app, settings)
        voice = words('An Arabic fixture جملة', 2)
        participant = {'id': 7, 'name': 'Human Speaker'}

        for event, bot, data in [
            ('transcript.partial_data', primary, words('intermediate', 2)),
            ('transcript.data', primary, voice),
            ('transcript.data', primary, voice),
            ('participant_events.join', primary, {'participant': participant, 'timestamp': observation(3)}),
            ('participant_events.chat_message', primary, {'participant': participant, 'timestamp': observation(4),
                'data': {'text': 'Notes https://example.org/?token=fixture-token', 'to': 'everyone'}}),
        ]:
            body = recall_event(event, bot, data)
            headers = signed_headers(settings, body, mid=str(uuid4()))
            assert client.post('/webhooks/recall/', content=body, headers=headers).status_code == 200
        assert client.post(f"/api/meetings/{first['id']}/conversation", headers=auth,
            json={'event_key': 'same-native-id', 'role': 'assistant',
                  'text': 'This agent reply is distinct', 'speaker': 'Adam'}).status_code == 200
        assert client.portal.call(app.state.chat.sender.send_chat_message,
                                  first['id'], 'Test outgoing chat', 'm1-outgoing')['accepted']

        async def projected():
            rows = await repo.meeting_data(mid, None, 20)
            return rows if len(rows) >= 5 else None

        rows = client.portal.call(eventually, projected)
        assert len(rows) == 5
        assert {row['data_type'] for row in rows} == {'transcript', 'chat_message', 'participant'}
        assert sum(row['payload'].get('text') == voice['words'][0]['text'] for row in rows) == 1
        assert {row['payload']['speaker'] for row in rows if row['payload'].get('role') == 'assistant'} == {
            'Adam',
        }
        assert all('fixture-token' not in str(row) and 'intermediate' not in str(row) for row in rows)
        assert any(row['payload'].get('direction') == 'outgoing' for row in rows)
        assert client.get(f"/api/meetings/{first['id']}/history", headers=auth).json()['meetings'][0]['id'] == str(mid)
        history = client.portal.call(repo.meeting_history, UUID(project['id']), 10)
        assert len(history) == 1 and history[0]['meeting_url'] == 'https://zoom.us/j/12345678901'
        assert history[0]['external_meeting_id'] == '12345678901' and history[0]['retention_until'] is None
        assert client.delete(f"/api/dashboard/projects/{project['id']}", headers=LOCAL).status_code == 409

        handoff = client.post(f"/api/meetings/{first['id']}/handoff", headers=auth, json={'persona': 'mariam'})
        assert handoff.status_code == 202 and not handoff.json()['joined']
        second = handoff.json()['replacement_id']

        async def admitted():
            candidate = await store.get(second)
            return candidate if candidate['status'] == 'in_call_recording' else None

        secondary = client.portal.call(eventually, admitted)['bot_id']
        assert client.portal.call(store.archive_info, second)['id'] == str(mid)
        cutoff = client.portal.call(store.archive_info, second)['capture_from']
        outgoing_cutoff = client.portal.call(store.archive_info, first['id'])['capture_until']
        assert outgoing_cutoff <= cutoff
        assert client.post(f'/api/meetings/{second}/conversation', headers=auth,
            json={'event_key': 'same-native-id', 'role': 'assistant',
                  'text': 'This agent reply is distinct', 'speaker': 'Mariam'}).status_code == 200
        for spoken, stamp in [('overlap dropped', cutoff - 1), ('after handoff', cutoff + .1)]:
            body = recall_event('transcript.data', secondary, words(spoken, 5, stamp))
            headers = signed_headers(settings, body, mid=str(uuid4()))
            assert client.post('/webhooks/recall/', content=body, headers=headers).status_code == 200
        reconciled = Utterance(meeting_id=first['id'], bot_id=primary, participant_id='7',
            speaker='Human Speaker', text='Correct authoritative phrasing', start=2,
            source='recall-final', provider_event_id='artifact',
            metadata={'absolute_time': outgoing_cutoff - .1})
        client.portal.call(store.reconcile, first['id'], [reconciled])

        async def updated():
            records = await repo.meeting_data(mid, 'transcript', 20)
            texts = [record['payload']['text'] for record in records]
            return texts if 'after handoff' in texts and reconciled.text in texts else None

        texts = client.portal.call(eventually, updated)
        assert len(texts) == 4 and 'overlap dropped' not in texts
        async def coverage_gap():
            rows = await repo.meeting_data(mid, 'decision', 20)
            return next((row['payload'] for row in rows if row['payload'].get('event') == 'capture_gap'), None)

        assert client.portal.call(eventually, coverage_gap)['duration_seconds'] >= 0
        assert client.delete(f'/api/meeting-history/{mid}', headers=auth).status_code == 409
        assert client.post(f'/api/meetings/{second}/leave', headers=auth).status_code == 200
        deleted = client.delete(f'/api/meeting-history/{mid}', headers=auth)
        assert deleted.json() == {'deleted': True, 'persistent_delete_pending': True}

        async def absent():
            return not await repo.meeting_exists(mid)

        assert client.portal.call(eventually, absent)
        assert client.get(f"/api/meetings/{first['id']}", headers=auth).status_code == 404
        next_call = client.post('/api/dashboard/join', headers=LOCAL, json={**base, 'persona': 'adam'}).json()
        assert next_call['meeting_id'] != str(mid)
        client.portal.call(supervise_once, app, settings)
        new_handoff = client.post(f"/api/meetings/{next_call['id']}/handoff", headers=auth,
                                  json={'persona': 'youssef'})
        assert new_handoff.status_code == 202
        assert client.portal.call(store.archive_info, new_handoff.json()['replacement_id'])['id'] == (
            next_call['meeting_id'])


@pytest.mark.asyncio
async def test_recovery_preserves_pending_events_and_delete_fences_retries(tmp_path, postgres_dsn):
    owner = uuid4()
    store = Store(tmp_path / 'recovery.sqlite3', archive_enabled=True)
    repo = PostgresRepository(postgres_dsn, owner)
    await store.open()
    await repo.open()
    sid = str(uuid4())
    await store.create(sid, 'meeting', 600, meeting_url=MEETING, enrollment=Enrollment(owner, None, True, 30))
    mid = UUID((await store.archive_info(sid))['id'])

    class Offline:
        owner_id = owner

        @staticmethod
        async def apply(rows):
            raise OSError('fixture outage')

    try:
        sync = ArchiveSync(store, Offline())
        with pytest.raises(OSError):
            await sync.drain()
        for _ in range(3):
            await store.add_conversation(sid, 'original', 'assistant', 'Persist once', source='agent-playout')
        assert not await repo.meeting_exists(mid)
        await store.close()
        await store.open()
        assert (await store.archive_info(sid))['id'] == str(mid)
        sync = ArchiveSync(store, repo)
        await sync_all(sync)
        assert [row['payload']['text'] for row in await repo.meeting_data(mid, None, 20)] == ['Persist once']

        started, continue_writer = asyncio.Event(), asyncio.Event()

        class Slow:
            owner_id = owner

            @staticmethod
            async def apply(rows):
                started.set()
                await continue_writer.wait()
                await repo.apply(rows)

        await store.update(sid, 'left')
        slow = ArchiveSync(store, Slow())
        task = asyncio.create_task(slow.drain())
        await asyncio.wait_for(started.wait(), 2)
        try:
            await asyncio.wait_for(store.add_conversation(sid, 'voice-while-db-blocked',
                'assistant', 'No remote await', source='agent-playout'), 2)
            await store.delete_archive(str(owner), str(mid))
            await store.archive_event(sid, 'transcript', 'late-after-delete', {'text': 'Do not recreate'})
        finally:
            continue_writer.set()
            await task
        await sync_all(sync)
        assert not await repo.meeting_exists(mid)
        assert await repo.meeting_data(mid, None, 20) == []
        assert await store.archive_info(sid) is None

        expired, retained = str(uuid4()), str(uuid4())
        await store.create(expired, 'meeting', 600, meeting_url='https://meet.google.com/abc-defg-ijk',
                           enrollment=Enrollment(owner, None, True, 30))
        await store.create(retained, 'meeting', 600, meeting_url='https://meet.google.com/abc-defg-ikl',
                           enrollment=Enrollment(owner, None, True, 0))
        expired_id = UUID((await store.archive_info(expired))['id'])
        retained_id = UUID((await store.archive_info(retained))['id'])
        await sync_all(sync)
        async with repo.transaction() as conn:
            await conn.execute("UPDATE meeting_app.meetings SET retention_until=now()-interval '1 day' WHERE id=$1",
                               expired_id)
        await repo.expire()
        assert not await repo.meeting_exists(expired_id)
        assert await repo.meeting_exists(retained_id)
    finally:
        await repo.close()
        await store.close()
