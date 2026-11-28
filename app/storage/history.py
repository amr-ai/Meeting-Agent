"""Durable SQLite projection queue. Remote writes run separately from the runtime."""
import hashlib
import json
import math
import re
import time
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from app.meeting.chat.models import ENDED
from app.meeting.security import meeting_platform

ARCHIVE_ID = "json_extract(archive, '$.id')"
ARCHIVE_OWNER = "json_extract(archive, '$.owner_id')"
ARCHIVE_PROJECT = "json_extract(archive, '$.project_id')"
ARCHIVE_ROOM = "json_extract(archive, '$.room_key')"
LIVE = "status NOT IN ('left','done','failed','fatal','call_ended')"


@dataclass(frozen=True)
class Enrollment:
    owner_id: UUID
    project_id: UUID | None
    consented: bool
    retention_days: int


class ArchiveConflict(ValueError):
    pass


def meeting_identity(url: str) -> tuple[str, str, str | None, str]:
    platform = meeting_platform(url)
    parsed = urlsplit(url)
    host, path = parsed.hostname, parsed.path.rstrip('/')
    room_key = hashlib.sha256(f'{host}{path}'.encode()).hexdigest()
    # The legacy Teams path contains an opaque join context. Keep only its digest locally.
    external_id = path.rsplit('/', 1)[1]
    if platform == 'microsoft_teams' and path.startswith('/l/meetup-join/'):
        path, external_id = '/l/meetup-join', None
    return platform, f'https://{host}{path}', external_id, room_key


def absolute_time(timestamp) -> float | None:
    value = timestamp.get('absolute') if isinstance(timestamp, dict) else None
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.timestamp() if parsed.tzinfo is not None else None
    except (ValueError, OverflowError, OSError):
        return None


async def all_rows(db, sql, parameters=()):
    async with db.execute(sql, parameters) as cursor:
        return await cursor.fetchall()


class HistoryQueue:
    def __init__(self, enabled: bool, secrets: tuple[str, ...] = ()):
        self.enabled = enabled
        self.available = False
        self.secrets = tuple(sorted((value for value in secrets if len(value) >= 8), key=len, reverse=True))

    async def open(self, db, columns: set[str]):
        if not self.enabled and 'archive' not in columns:
            return
        if 'archive' not in columns:
            await db.execute('ALTER TABLE meetings ADD COLUMN archive TEXT')
        await db.executescript(f'''
          CREATE INDEX IF NOT EXISTS meetings_archive_id ON meetings ({ARCHIVE_ID}, {ARCHIVE_OWNER})
            WHERE archive IS NOT NULL;
          CREATE INDEX IF NOT EXISTS meetings_archive_room ON meetings ({ARCHIVE_OWNER}, {ARCHIVE_ROOM})
            WHERE archive IS NOT NULL;
          CREATE TABLE IF NOT EXISTS archive_outbox (
            sequence INTEGER PRIMARY KEY AUTOINCREMENT,
            owner_id TEXT NOT NULL,
            meeting_id TEXT NOT NULL,
            operation TEXT NOT NULL,
            payload TEXT NOT NULL
          );
          CREATE INDEX IF NOT EXISTS archive_outbox_owner ON archive_outbox (owner_id, sequence);
          CREATE INDEX IF NOT EXISTS archive_outbox_meeting ON archive_outbox (owner_id, meeting_id);
        ''')
        self.available = True

    async def session(self, db, sid):
        rows = await all_rows(db, 'SELECT archive FROM meetings WHERE id=? AND archive IS NOT NULL', (sid,))
        return json.loads(rows[0]['archive']) if rows else None

    async def group(self, db, owner_id, meeting_id):
        return await all_rows(db, f'''SELECT id,status,expires,archive FROM meetings
            WHERE archive IS NOT NULL AND {ARCHIVE_ID}=? AND {ARCHIVE_OWNER}=? ORDER BY created,id''',
            (meeting_id, owner_id))

    async def enqueue(self, db, meta, operation, payload):
        await db.execute('INSERT INTO archive_outbox(owner_id,meeting_id,operation,payload) VALUES (?,?,?,?)',
                         (meta['owner_id'], meta['id'], operation, json.dumps(payload, ensure_ascii=False)))

    async def enroll(self, db, sid, url, enrollment, replaces, created, *, sequential=False):
        parent = await self.session(db, replaces) if replaces else None
        if replaces and not parent:
            return  # A legacy invitation has no archive scope or durable consent.
        if parent:
            meta = dict(parent, capture_from=None, capture_until=None, started_at=None, ended_at=None)
            if sequential:
                meta['sequential'] = True
        else:
            platform, public_url, external_id, room_key = meeting_identity(url)
            owner_id = str(enrollment.owner_id)
            project_id = str(enrollment.project_id) if enrollment.project_id else None
            rows = await all_rows(db, f'''SELECT archive FROM meetings WHERE archive IS NOT NULL
                AND {ARCHIVE_OWNER}=? AND {ARCHIVE_ROOM}=? AND {LIVE} AND expires>?
                ORDER BY created,id LIMIT 1''', (owner_id, room_key, created))
            if rows:
                existing = json.loads(rows[0]['archive'])
                if project_id and project_id != existing['project_id']:
                    raise ArchiveConflict('Use the project already selected for this active meeting')
                if enrollment.consented and not existing['consented']:
                    raise ArchiveConflict('Persistent storage was not selected for this active meeting')
                meta = dict(existing, capture_from=None, capture_until=None, started_at=None, ended_at=None)
            else:
                meta = {
                    'id': str(uuid4()), 'owner_id': owner_id, 'project_id': project_id,
                    'platform': platform, 'meeting_url': public_url, 'external_meeting_id': external_id,
                    'room_key': room_key, 'consented': enrollment.consented, 'created_at': created,
                    'retention_until': created + enrollment.retention_days * 86400 if enrollment.retention_days else None,
                    'capture_from': 0, 'capture_until': None, 'started_at': None, 'ended_at': None,
                }
        await self.save_meta(db, sid, meta)
        await self.snapshot(db, meta, created)

    async def save_meta(self, db, sid, meta):
        await db.execute('UPDATE meetings SET archive=? WHERE id=?', (json.dumps(meta), sid))

    async def on_status(self, db, sid, status, now):
        meta = await self.session(db, sid)
        if not meta:
            return
        if status.startswith(('in_call', 'recording_permission')) or status == 'active':
            if meta['started_at'] is None:
                meta['started_at'] = now
            if meta.get('sequential') and meta['capture_from'] is None:
                meta['capture_from'] = now
        if status in ENDED:
            if meta['ended_at'] is None:
                meta['ended_at'] = now
            if meta['capture_from'] is not None and meta['capture_until'] is None:
                meta['capture_until'] = now
                for row in await self.group(db, meta['owner_id'], meta['id']):
                    if row['id'] != sid and row['status'] not in ENDED and row['expires'] > now:
                        successor = json.loads(row['archive'])
                        if successor.get('sequential'):
                            continue
                        successor['capture_from'] = now
                        await self.save_meta(db, row['id'], successor)
                        break
        await self.save_meta(db, sid, meta)
        await self.snapshot(db, meta, now)

    async def snapshot(self, db, meta, now):
        if not meta['consented']:
            return
        group = await self.group(db, meta['owner_id'], meta['id'])
        states = [row['status'] for row in group]
        active = [status for status in states if status not in ENDED]
        records = [json.loads(row['archive']) for row in group]
        starts = [item['started_at'] for item in records if item['started_at'] is not None]
        ends = [item['ended_at'] for item in records if item['ended_at'] is not None]
        if active:
            status = ('active' if any(value.startswith(('in_call', 'recording_permission'))
                                     or value == 'active' for value in active)
                      else 'starting' if all(value == 'starting' for value in active) else 'joining')
        else:
            status = 'failed' if all(value == 'failed' for value in states) else (
                'left' if 'left' in states and not any(value in states for value in ('done', 'call_ended')) else 'done')
        payload = {key: meta[key] for key in ('project_id', 'platform', 'meeting_url',
            'external_meeting_id', 'created_at', 'retention_until')}
        payload.update(status=status, started_at=min(starts, default=None),
                       ended_at=None if active else max(ends, default=now), updated_at=now)
        await self.enqueue(db, meta, 'meeting', payload)

    def clean(self, value, limit=20000):
        value = str(value or '').replace('\x00', '')[:limit]
        for secret in self.secrets:
            value = value.replace(secret, '[redacted]')
        value = re.sub(r'(?i)\bhttps?://[^\s<>]+', '[link redacted]', value)
        value = re.sub(r'(?i)\b(?:bearer\s+|(?:password|passcode|api[_ -]?key|secret|access[_ -]?token)'
                       r'\s*[:=]\s*)\S+|\bwhsec_\S+|\beyJ[\w-]+\.[\w-]+\.[\w-]+'
                       r'|\b(?:gh[pousr]_|github_pat_|sk-(?:proj-)?|AIza)[\w-]{20,}',
                       '[redacted]', value)
        return value

    async def accepts_inbound(self, db, meta, occurred_at):
        start, end = meta['capture_from'], meta['capture_until']
        if start is None:
            return False
        if occurred_at is not None:
            return start <= occurred_at and (end is None or occurred_at < end)
        if start != 0:
            return False
        if end is None:
            return True
        rows = await self.group(db, meta['owner_id'], meta['id'])
        return len(rows) == 1

    def event(self, sid, data_type, key, payload, occurred_at):
        identifier = hashlib.sha256(f'{sid}:{key}'.encode()).hexdigest()
        clean = {k: self.clean(v, 20000 if k in {'text', 'content'} else 512) if isinstance(v, str) else v
                 for k, v in payload.items() if v is None or isinstance(v, (str, int))
                 or isinstance(v, float) and math.isfinite(v)}
        return {'data_type': data_type, 'source_event_id': identifier, 'payload': {
            **clean, 'runtime_session_id': sid}, 'occurred_at': occurred_at}

    async def record(self, db, sid, data_type, key, payload, occurred_at=None, *, inbound=False, relative=None):
        meta = await self.session(db, sid)
        if (not meta or not meta['consented']
                or inbound and not await self.accepts_inbound(db, meta, occurred_at)):
            return
        if occurred_at is None:
            occurred_at = time.time() if relative is None else meta['created_at'] + relative
        await self.enqueue(db, meta, 'event', self.event(sid, data_type, key, payload, occurred_at))

    def utterance_event(self, item):
        return {'origin': 'recall', 'source': item.source, 'role': 'user', 'speaker': item.speaker,
                'participant_id': item.participant_id, 'text': item.text, 'relative_start': item.start,
                'relative_end': item.end}

    async def reconcile(self, db, sid, items):
        meta = await self.session(db, sid)
        if not meta or not meta['consented'] or meta['capture_from'] is None:
            return
        allow_unknown = await self.accepts_inbound(db, meta, None)
        if not allow_unknown and any(item.metadata.get('absolute_time') is None for item in items):
            return  # A partially timestamped replacement could erase valid earlier speech.
        accepted = []
        for item in items:
            occurred = item.metadata.get('absolute_time')
            if occurred is None or await self.accepts_inbound(db, meta, occurred):
                accepted.append(self.event(sid, 'transcript', f'recall:{item.participant_id}:{item.start}',
                    self.utterance_event(item), occurred if occurred is not None else meta['created_at'] + item.start))
        if accepted:  # Ambiguous timing must never replace existing authoritative speech with nothing.
            await self.enqueue(db, meta, 'reconcile', {'runtime_session_id': sid, 'items': accepted})

    async def delete(self, db, owner_id, meeting_id):
        await db.execute('DELETE FROM archive_outbox WHERE owner_id=? AND meeting_id=?', (owner_id, meeting_id))
        await self.enqueue(db, {'owner_id': owner_id, 'id': meeting_id}, 'delete', {})
