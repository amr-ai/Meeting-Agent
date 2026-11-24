import json
import time
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.main import create_app, supervise_once
from app.meeting.security import sign_bridge
from tests.unit.test_security import signed_headers


class FakeLiveKit:
    def __init__(self):
        self.rooms = set()

    async def ensure(self, meeting):
        self.rooms.add(meeting['id'])

    def token(self, sid):
        return 'mock-room-token'

    async def cleanup(self, sid):
        self.rooms.discard(sid)

    async def close(self):
        pass


class FakeRecall:
    async def create(self, meeting_url, bridge_url):
        assert bridge_url.startswith('https://agent.example/bridge#')
        self.bridge_url = bridge_url
        return {'id': 'provider-bot'}

    async def leave(self, bot_id):
        pass

    async def status(self, bot_id):
        return {'status_changes': [{'code': 'in_call_recording'}]}

    async def final_transcript(self, bot_id):
        return None


def test_meeting_bridge_session_renewal_and_revocation(settings):
    lk = FakeLiveKit()
    recall = FakeRecall()
    with TestClient(create_app(settings, lk, recall)) as client:
        auth = {'Authorization': 'Bearer ' + settings.admin_api_key.get_secret_value()}
        body = {'meeting_url': 'https://meet.google.com/abc-defg-hij', 'consent_confirmed': True}
        assert client.post('/api/meetings', json=body).status_code == 401
        sid = client.post('/api/meetings', headers=auth, json=body).json()['session_id']
        assert client.get('/bridge').status_code == 200
        bridge = client.post('/api/bridge/session', json={'token': recall.bridge_url.split('#', 1)[1]})
        assert bridge.status_code == 200
        assert bridge.json()['session_id'] == sid
        assert client.get(f'/api/meetings/{sid}/transcript').status_code == 401
        assert client.post(f'/api/meetings/{sid}/leave', headers=auth).status_code == 200
        assert client.post('/api/bridge/session', json={'token': bridge.json()['bridge_token']}).status_code == 410
        assert sid not in lk.rooms


def test_health_identifies_the_current_api_instance(settings):
    with TestClient(create_app(settings, FakeLiveKit(), FakeRecall())) as client:
        first = client.get('/health').json()['instance_id']
        assert first
        assert client.get('/health').json()['instance_id'] == first
    with TestClient(create_app(settings, FakeLiveKit(), FakeRecall())) as client:
        assert client.get('/health').json()['instance_id'] != first


def test_meeting_join_signed_webhook_and_deletion(settings):
    with TestClient(create_app(settings, FakeLiveKit(), FakeRecall())) as client:
        auth = {'Authorization': 'Bearer ' + settings.admin_api_key.get_secret_value()}
        assert client.post('/api/meetings', headers=auth, json={
            'meeting_url': 'https://meet.google.com/abc-defg-hij', 'consent_confirmed': False}).status_code == 400
        joined = client.post('/api/meetings', headers=auth, json={
            'meeting_url': 'https://meet.google.com/abc-defg-hij', 'consent_confirmed': True})
        assert joined.status_code == 200
        sid = joined.json()['session_id']
        payload = {'event': 'transcript.data', 'data': {'bot': {'id': 'provider-bot'}, 'data': {
            'participant': {'id': 7, 'name': 'Alice'}, 'words': [{'text': 'Hello',
                'start_timestamp': {'relative': 1}, 'end_timestamp': {'relative': 2}}]}}}
        body = json.dumps(payload).encode()
        assert client.post('/webhooks/recall/', content=body).status_code == 401
        headers = signed_headers(settings, body)
        assert client.post('/webhooks/recall/', content=body, headers=headers).status_code == 200
        assert client.post('/webhooks/recall/', content=body, headers=headers).status_code == 200
        assert client.delete(f'/api/meetings/{sid}', headers=auth).status_code == 409
        assert client.post(f'/api/meetings/{sid}/leave', headers=auth).status_code == 200
        assert client.delete(f'/api/meetings/{sid}', headers=auth).status_code == 200
        assert client.get(f'/api/meetings/{sid}', headers=auth).status_code == 404


def test_meeting_join_with_existing_extended_schema(settings):
    recall = FakeRecall()
    app = create_app(settings, FakeLiveKit(), recall)
    with TestClient(app) as client:
        store = app.state.store
        client.portal.call(store.execute, 'ALTER TABLE meetings ADD COLUMN project_id TEXT')
        old_sid = str(uuid4())
        now = time.time()
        client.portal.call(store.execute, '''INSERT INTO meetings
            (id,mode,status,created,expires,project_id) VALUES (?,'meeting','done',?,?,'existing')''',
            (old_sid, now - 60, now))

        auth = {'Authorization': 'Bearer ' + settings.admin_api_key.get_secret_value()}
        joined = client.post('/api/meetings', headers=auth, json={
            'meeting_url': 'https://meet.google.com/abc-defg-hij', 'consent_confirmed': True})
        assert joined.status_code == 200
        token = recall.bridge_url.split('#', 1)[1]
        bridge = client.post('/api/bridge/session', json={'token': token})
        assert bridge.status_code == 200
        assert bridge.json()['session_id'] == joined.json()['session_id']
        assert client.portal.call(store.get, old_sid)['project_id'] == 'existing'


def test_local_dashboard_invites_only_the_selected_persona(settings):
    class RosterRecall(FakeRecall):
        async def create(self, meeting_url, bridge_url, *, bot_name=None):
            self.invite = (meeting_url, bridge_url, bot_name)
            return {'id': 'selected-persona-bot'}

    recall = RosterRecall()
    app = create_app(settings, FakeLiveKit(), recall)
    origin = 'http://127.0.0.1:8000'
    headers = {'Origin': origin, 'X-Meeting-Dashboard': '1'}
    body = {'meeting_url': 'https://meet.google.com/abc-defg-hij', 'consent_confirmed': True, 'persona': 'mariam'}
    with TestClient(app, base_url=origin, client=('127.0.0.1', 50000)) as client:
        dashboard = client.get('/dashboard')
        assert dashboard.status_code == 200 and 'type="checkbox"' not in dashboard.text
        assert client.get('/dashboard', headers={'X-Forwarded-For': '127.0.0.1'}).status_code == 404
        assert client.get('/dashboard', headers={'Host': 'agent.example'}).status_code == 404
        assert client.post('/api/dashboard/join', json=body).status_code == 403
        assert client.post('/api/dashboard/join', headers=headers, json={**body, 'persona': 'unknown'}).status_code == 422
        response = client.post('/api/dashboard/join', headers=headers, json=body)
        assert response.status_code == 200
        session = response.json()
        assert session['persona'] == 'mariam'
        url, bridge_url, bot_name = recall.invite
        assert url == body['meeting_url'] and bot_name == 'Mariam'
        assert bridge_url.startswith('https://agent.example/bridge?persona=mariam#')
        assert '/avatars/Mariam.png' in client.get('/bridge?persona=mariam').text
        assert client.get('/avatars/Mariam.png').content.startswith(b'\x89PNG')
        assert '/avatars/Yousef.png' in client.get('/bridge?persona=youssef').text
        assert client.get('/avatars/Yousef.png').content.startswith(b'\x89PNG')
        assert client.post('/api/dashboard/join', headers=headers, json=body).status_code == 409
        assert client.get('/api/dashboard').json()['sessions'][0]['id'] == session['id']
        assert client.post(f"/api/dashboard/{session['id']}/leave", headers=headers).status_code == 200
        assert client.get('/api/dashboard').json()['sessions'] == []


@pytest.mark.parametrize('failure', [None, 'invite', 'leave'])
def test_persona_handoff_invites_same_meeting_before_leaving(settings, failure):
    calls = []

    class HandoffRecall(FakeRecall):
        async def create(self, meeting_url, bridge_url, *, bot_name=None):
            calls.append(('invite', bot_name, meeting_url))
            assert f'persona={bot_name.lower()}' in bridge_url
            if bot_name == 'Mariam' and failure == 'invite':
                raise OSError('Provider did not confirm the replacement')
            return {'id': bot_name.lower()}

        async def leave(self, bot_id):
            calls.append(('leave', bot_id))
            if failure == 'leave' and calls.count(('leave', 'khaled')) == 1:
                raise OSError('First leave attempt failed')

    app = create_app(settings, FakeLiveKit(), HandoffRecall())
    auth = {'Authorization': 'Bearer ' + settings.admin_api_key.get_secret_value()}
    url = 'https://meet.google.com/abc-defg-hij'
    with TestClient(app) as client:
        original = client.post('/api/meetings', headers=auth, json={
            'meeting_url': url, 'consent_confirmed': True, 'persona': 'khaled'}).json()
        sid = original['session_id']
        path = f'/api/meetings/{sid}'
        assert 'url' not in client.get(path, headers=auth).json()
        assert client.post(path + '/handoff', json={'persona': 'mariam'}).status_code == 401
        switched = client.post(path + '/handoff', headers=auth, json={'persona': 'mariam'})
        assert calls[:2] == [('invite', 'Khaled', url), ('invite', 'Mariam', url)]
        if failure == 'invite':
            assert switched.status_code == 502
            assert client.get(path, headers=auth).json()['status'] in {'joining', 'in_call_recording'}
            assert client.post(path + '/handoff', headers=auth, json={'persona': 'mariam'}).status_code == 409
            assert len(calls) == 2
            return
        assert switched.status_code == 200
        result = switched.json()
        assert result['departed'] is (failure is None)
        if failure == 'leave':
            client.portal.call(supervise_once, app, settings)
        assert client.get(path, headers=auth).json()['status'] == 'left'
        assert client.get(f"/api/meetings/{result['replacement_id']}", headers=auth).json()['persona'] == 'mariam'
        retry = client.post(path + '/handoff', headers=auth, json={'persona': 'mariam'})
        assert retry.json()['replacement_id'] == result['replacement_id']
        assert retry.json()['departed']
        assert calls[2:] == [('leave', 'khaled')] * (2 if failure == 'leave' else 1)


def test_authenticated_live_context_and_assistant_history(settings):
    with TestClient(create_app(settings, FakeLiveKit(), FakeRecall())) as client:
        auth = {'Authorization': 'Bearer ' + settings.admin_api_key.get_secret_value()}
        sid = client.post('/api/meetings', headers=auth, json={
            'meeting_url': 'https://meet.google.com/abc-defg-hij', 'consent_confirmed': True}).json()['session_id']
        path = f'/api/meetings/{sid}'
        assert client.get(path + '/live-context').status_code == 401
        item = {'event_key': 'assistant-1', 'role': 'assistant', 'text': 'Earlier reply', 'interrupted': True}
        assert client.post(path + '/conversation', json=item).status_code == 401
        assert client.post(path + '/conversation', headers=auth, json=item).status_code == 200
        assert client.post(path + '/conversation', headers=auth, json=item).status_code == 200
        result = client.get(path + '/live-context', headers=auth).json()
        assert len(result['messages']) == 1
        assert result['messages'][0]['speaker'] == settings.assistant_name
        assert result['messages'][0]['interrupted']
        second = client.get(path + '/live-context', headers=auth, params={'after': result['cursor']}).json()
        assert not second['messages']
        persona_item = {**item, 'event_key': 'mariam-1', 'speaker': 'Mariam', 'text': 'Client objection'}
        assert client.post(path + '/conversation', headers=auth, json=persona_item).status_code == 200
        messages = client.get(path + '/live-context', headers=auth).json()['messages']
        assert [m['speaker'] for m in messages] == [settings.assistant_name, 'Mariam']
        invalid = {**persona_item, 'speaker': 'Unconfigured identity'}
        assert client.post(path + '/conversation', headers=auth, json=invalid).status_code == 422


def test_bridge_clock_latency_is_scoped_and_validated(settings):
    recall = FakeRecall()
    with TestClient(create_app(settings, FakeLiveKit(), recall)) as client:
        auth = {'Authorization': 'Bearer ' + settings.admin_api_key.get_secret_value()}
        sid = client.post('/api/meetings', headers=auth, json={
            'meeting_url': 'https://meet.google.com/abc-defg-hij', 'consent_confirmed': True}).json()['session_id']
        item = {'token': recall.bridge_url.split('#', 1)[1], 'turn_id': 'measured-turn', 'duration_ms': 1250,
                'speech_end_ms': 100, 'first_received_audio_ms': 1350, 'clock_origin_ms': 100000}
        assert client.post('/api/bridge/latency', json={**item, 'token': 'invalid'}).status_code == 401
        assert client.post('/api/bridge/latency', json={**item, 'duration_ms': 10}).status_code == 422
        assert client.post('/api/bridge/latency', json=item).status_code == 200
        assert client.post('/api/bridge/latency', json=item).status_code == 200
        assert client.get(f'/api/meetings/{sid}/latency').status_code == 401
        report = client.get(f'/api/meetings/{sid}/latency', headers=auth).json()
        assert report['samples'] == 1 and report['p50_ms'] == 1250


def test_standalone_browser_voice_routes_are_removed(settings):
    with TestClient(create_app(settings, FakeLiveKit(), FakeRecall()), base_url='http://localhost:8000',
                    client=('127.0.0.1', 50000)) as client:
        auth = {'Authorization': 'Bearer ' + settings.admin_api_key.get_secret_value()}
        headers = {'Origin': 'http://localhost:8000', 'X-Voice-UI': '1'}
        assert client.get('/').status_code == 404
        assert client.get('/static/index.html').status_code == 404
        assert client.post('/api/local', headers=auth).status_code == 404
        assert client.post('/api/ui/session', headers=headers).status_code == 404
        assert client.post('/api/ui/leave', headers=headers).status_code == 404


def test_bridge_rejects_legacy_local_session(settings):
    lk = FakeLiveKit()
    app = create_app(settings, lk, FakeRecall())
    with TestClient(app) as client:
        sid = str(uuid4())
        client.portal.call(app.state.store.create, sid, 'local', 7200)
        response = client.post('/api/bridge/session', json={'token': sign_bridge(sid, settings)})
        assert response.status_code == 403
        assert sid not in lk.rooms
