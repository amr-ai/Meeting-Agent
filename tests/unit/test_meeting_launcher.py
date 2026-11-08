import json

import httpx
from pydantic import SecretStr

from scripts import meeting_tunnel


def configure(monkeypatch, settings, tmp_path, handler):
    settings = settings.model_copy(update={'ngrok_authtoken': SecretStr('offline-test-token')})
    monkeypatch.setattr(meeting_tunnel, 'Settings', lambda: settings)
    monkeypatch.setattr(meeting_tunnel, 'ROOT', tmp_path)
    monkeypatch.setattr(meeting_tunnel.shutil, 'which', lambda _: 'ngrok')
    entries = []

    def answer(prompt):
        entries.append(prompt)
        return 'https://meet.google.com/abc-defg-hij'

    monkeypatch.setattr('builtins.input', answer)
    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(meeting_tunnel.httpx, 'Client', lambda **kwargs: client)
    monkeypatch.setattr(meeting_tunnel.time, 'sleep', lambda _: None)
    return entries


def test_only_url_required_and_meeting_leaves_on_completion(monkeypatch, settings, tmp_path):
    calls = []

    def handler(request):
        calls.append(request)
        if request.url.path == '/health':
            return httpx.Response(200, json={'status': 'ok', 'protocol_version': 10})
        if request.method == 'POST' and request.url.path == '/api/meetings':
            assert json.loads(request.content)['consent_confirmed'] is True
            return httpx.Response(200, json={'session_id': 'session-test', 'bot_id': 'bot-test'})
        if request.url.path.endswith('/leave'):
            return httpx.Response(200, json={'status': 'left'})
        return httpx.Response(200, json={'status': 'done'})

    entries = configure(monkeypatch, settings, tmp_path, handler)
    assert meeting_tunnel.main() == 0
    assert len(entries) == 1
    assert sum(r.url.path == '/api/meetings' for r in calls) == 1
    assert any(r.url.path.endswith('/leave') for r in calls)
    assert (tmp_path / 'data/last-meeting.json').exists()


def test_failed_join_does_not_create_duplicate_bot(monkeypatch, settings, tmp_path):
    joins = []

    def handler(request):
        if request.url.path == '/health':
            return httpx.Response(200, json={'status': 'ok', 'protocol_version': 10})
        joins.append(request)
        return httpx.Response(503, json={'detail': 'ambiguous creation failure'})

    configure(monkeypatch, settings, tmp_path, handler)
    assert meeting_tunnel.main() == 1
    assert len(joins) == 1
