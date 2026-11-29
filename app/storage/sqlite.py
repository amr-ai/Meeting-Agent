import asyncio
import json
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

import aiosqlite

from app.meeting.chat.models import ADMITTED
from app.storage.chat_repository import CHAT_SCHEMA
from app.storage.history import (
    ARCHIVE_ID,
    ARCHIVE_OWNER,
    ARCHIVE_PROJECT,
    ArchiveConflict,
    Enrollment,
    HistoryQueue,
    meeting_identity,
)
from app.storage.models import Utterance

LEGACY_DEPARTURE_CONFIRMED = """EXISTS (
    SELECT 1 FROM memory evidence WHERE evidence.meeting_id=m.id
    AND evidence.kind='legacy_provider_departed' AND evidence.text=m.bot_id
)"""


def reservation_key(url):
    platform, _, external_id, room_key = meeting_identity(url)
    if platform == 'zoom':
        return (platform, external_id)
    if platform == 'microsoft_teams':
        return (platform, urlsplit(url).path.rstrip('/'))
    return room_key


class Store:
    def __init__(self, path: Path, *, archive_enabled: bool = False, archive_secrets: tuple[str, ...] = ()):
        self.path = path
        self.lock = asyncio.Lock()
        self.speech_dirty: set[str] = set()
        self.speech_deleted: set[str] = set()
        self.speech_file_lock = asyncio.Lock()
        self.history = HistoryQueue(archive_enabled, archive_secrets)

    async def open(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = await aiosqlite.connect(self.path)
        self.db.row_factory = aiosqlite.Row
        await self.db.executescript('''
        PRAGMA journal_mode=WAL;
        PRAGMA foreign_keys=ON;
        PRAGMA busy_timeout=5000;
        CREATE TABLE IF NOT EXISTS meetings (
          id TEXT PRIMARY KEY, bot_id TEXT UNIQUE, mode TEXT NOT NULL,
          status TEXT NOT NULL, created REAL NOT NULL, expires REAL NOT NULL, persona TEXT);
        CREATE TABLE IF NOT EXISTS meeting_invites (
          meeting_id TEXT PRIMARY KEY REFERENCES meetings(id) ON DELETE CASCADE,
          url TEXT NOT NULL, replacement_id TEXT REFERENCES meetings(id) ON DELETE SET NULL);
        CREATE TABLE IF NOT EXISTS events (
          id TEXT PRIMARY KEY, meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
          payload TEXT NOT NULL, processed INTEGER DEFAULT 0, attempts INTEGER DEFAULT 0,
          error TEXT);
        CREATE TABLE IF NOT EXISTS utterances (
          meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
          participant_id TEXT NOT NULL, start REAL NOT NULL, final INTEGER NOT NULL,
          source TEXT NOT NULL, payload TEXT NOT NULL,
          PRIMARY KEY(meeting_id, participant_id, start));
        CREATE TABLE IF NOT EXISTS participants (
          meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
          id TEXT NOT NULL, name TEXT NOT NULL, updated REAL NOT NULL,
          PRIMARY KEY(meeting_id,id));
        CREATE TABLE IF NOT EXISTS memory (
          meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
          kind TEXT NOT NULL, text TEXT NOT NULL, PRIMARY KEY(meeting_id,kind,text));
        CREATE TABLE IF NOT EXISTS participant_state (
          meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
          id TEXT NOT NULL, present INTEGER NOT NULL, speaking INTEGER NOT NULL,
          membership_stamp REAL NOT NULL, speech_stamp REAL NOT NULL, observed REAL NOT NULL,
          PRIMARY KEY(meeting_id,id));
        CREATE TABLE IF NOT EXISTS conversation (
          seq INTEGER PRIMARY KEY AUTOINCREMENT,
          meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
          event_key TEXT NOT NULL, role TEXT NOT NULL, speaker TEXT NOT NULL,
          participant_id TEXT, text TEXT NOT NULL, source TEXT NOT NULL,
          interrupted INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL,
          UNIQUE(meeting_id,event_key));
        CREATE INDEX IF NOT EXISTS conversation_session ON conversation(meeting_id,seq);
        CREATE INDEX IF NOT EXISTS events_pending ON events(processed, attempts);
        CREATE TABLE IF NOT EXISTS bridge_metrics (
          meeting_id TEXT NOT NULL REFERENCES meetings(id) ON DELETE CASCADE,
          turn_id TEXT NOT NULL, duration_ms REAL NOT NULL, payload TEXT NOT NULL,
          created REAL NOT NULL, PRIMARY KEY(meeting_id,turn_id));
        ''')
        await self.db.executescript(CHAT_SCHEMA)
        async with self.db.execute('PRAGMA table_info(events)') as cursor:
            columns = {r[1] for r in await cursor.fetchall()}
        if 'received_at' not in columns:
            await self.db.execute('ALTER TABLE events ADD COLUMN received_at REAL')
        async with self.db.execute('PRAGMA table_info(meetings)') as cursor:
            columns = {row[1] for row in await cursor.fetchall()}
        if 'persona' not in columns:
            await self.db.execute('ALTER TABLE meetings ADD COLUMN persona TEXT')
        async with self.db.execute('PRAGMA table_info(meeting_invites)') as cursor:
            invite_columns = {row[1] for row in await cursor.fetchall()}
        if 'canonical_id' not in invite_columns:
            await self.db.execute('ALTER TABLE meeting_invites ADD COLUMN canonical_id TEXT')
        await self.history.open(self.db, columns)
        await self.db.commit()

    async def close(self) -> None:
        await self.db.close()

    async def execute(self, sql: str, args: tuple = ()) -> None:
        async with self.lock:
            await self.db.execute(sql, args)
            await self.db.commit()

    @asynccontextmanager
    async def transaction(self):
        """One lock acquisition for a multi-statement unit of work.

        Replaces the ad-hoc BEGIN IMMEDIATE blocks. A cancellation during the body must
        still release the write transaction: rollback is shielded so the pending cancel
        cannot pre-empt it.
        """
        async with self.lock:
            await self.db.execute('BEGIN IMMEDIATE')
            try:
                yield self.db
            except BaseException:
                await asyncio.shield(self.db.rollback())
                raise
            else:
                await self.db.commit()

    async def rows(self, sql: str, args: tuple = ()) -> list[dict]:
        async with self.lock:
            async with self.db.execute(sql, args) as cursor:
                return [dict(row) for row in await cursor.fetchall()]

    async def create(self, sid: str, mode: str, lifetime: float, *, persona: str | None = None,
                     meeting_url: str | None = None, replaces: str | None = None,
                     enrollment: Enrollment | None = None, save_invite: bool = True,
                     meeting_goal: str | None = None, managed=False, switching=False) -> dict:
        created = time.time()
        async with self.transaction() as db:
            canonical = None
            if managed:
                canonical = await self.reserve_slot(db, sid, meeting_url, replaces, switching)
            await db.execute('INSERT INTO meetings (id,mode,status,created,expires,persona) VALUES (?,?,?,?,?,?)',
                             (sid, mode, 'switch_pending' if switching else 'starting', created, created + lifetime, persona))
            if meeting_goal:
                await db.execute("INSERT INTO memory(meeting_id,kind,text) VALUES (?,'meeting_goal',?)",
                                 (sid, meeting_goal))
            if meeting_url is not None and (save_invite or managed):
                await db.execute('INSERT INTO meeting_invites (meeting_id,url,canonical_id) VALUES (?,?,?)',
                                 (sid, meeting_url, canonical))
            if replaces is not None:
                await db.execute('UPDATE meeting_invites SET replacement_id=? WHERE meeting_id=?', (sid, replaces))
            if self.history.enabled and mode == 'meeting' and meeting_url and (enrollment or replaces):
                await self.history.enroll(db, sid, meeting_url, enrollment, replaces, created, sequential=managed)
                if managed and (meta := await self.history.session(db, sid)):
                    await db.execute('UPDATE meeting_invites SET canonical_id=? WHERE meeting_id=?', (meta['id'], sid))
        return await self.get(sid)

    async def reserve_slot(self, db, sid, url, replaces, switching):
        room_key = reservation_key(url)
        legacy_key = meeting_identity(url)[3]
        canonical = sid
        if replaces:
            async with db.execute('''SELECT m.status,i.canonical_id,i.replacement_id
                    FROM meetings m JOIN meeting_invites i ON m.id=i.meeting_id WHERE m.id=?''', (replaces,)) as cursor:
                parent = await cursor.fetchone()
            if (not parent or not parent['canonical_id'] or parent['replacement_id']
                    or (switching and parent['status'] not in ADMITTED)
                    or (not switching and parent['status'] != 'failed')):
                raise ArchiveConflict('The source meeting can no longer be replaced')
            canonical = parent['canonical_id']
        async with db.execute(f'''SELECT m.*,i.url AS invitation_url FROM meetings m
                LEFT JOIN meeting_invites i ON m.id=i.meeting_id
                WHERE m.mode='meeting' AND m.status NOT IN ('left','done','failed','fatal','call_ended')
                AND NOT {LEGACY_DEPARTURE_CONFIRMED}''') as cursor:
            rows = await cursor.fetchall()
        for raw in rows:
            row = dict(raw)
            if row['id'] == replaces and switching:
                continue
            archive = json.loads(row.get('archive') or '{}')
            key = None
            if row['invitation_url']:
                try:
                    key = reservation_key(row['invitation_url'])
                except ValueError:
                    pass
            ambiguous = key is None and row['bot_id'] and (
                not archive.get('room_key') or isinstance(room_key, tuple))
            if key == room_key or (key is None and archive.get('room_key') == legacy_key) or ambiguous:
                raise ArchiveConflict('This meeting already has a bot or an unresolved provider operation')
        if switching:
            await db.execute("UPDATE meetings SET status='switch_departing' WHERE id=?", (replaces,))
        return canonical

    async def confirm_legacy_provider_departure(self, bot_id: str) -> int:
        """Record a verified Recall departure without rewriting historical sessions."""
        bot_id = str(UUID(bot_id))
        async with self.transaction() as db:
            cursor = await db.execute("""INSERT OR IGNORE INTO memory(meeting_id,kind,text)
                SELECT m.id,'legacy_provider_departed',m.bot_id FROM meetings m
                WHERE m.bot_id=? AND m.mode='meeting' AND m.expires<=?
                AND NOT EXISTS (SELECT 1 FROM meeting_invites i WHERE i.meeting_id=m.id AND i.canonical_id IS NOT NULL)
                AND NOT EXISTS (SELECT 1 FROM memory e WHERE e.meeting_id=m.id AND e.kind='voice_lease')""",
                (bot_id, time.time()))
            return cursor.rowcount

    async def invitation(self, sid: str) -> dict | None:
        rows = await self.rows('SELECT url,replacement_id,canonical_id FROM meeting_invites WHERE meeting_id=?', (sid,))
        return rows[0] if rows else None

    async def logical_group(self, sid: str) -> list[dict]:
        invite = await self.invitation(sid)
        if not invite or not invite['canonical_id']:
            row = await self.get(sid)
            return [row] if row else []
        return await self.rows('''SELECT m.id,m.status,m.bot_id,m.persona,m.expires,m.created
             FROM meetings m JOIN meeting_invites i ON m.id=i.meeting_id
             WHERE i.canonical_id=? ORDER BY m.created,m.id''', (invite['canonical_id'],))

    async def recovery_pending(self, canonical):
        return bool(await self.rows("""SELECT 1 FROM meeting_invites i JOIN memory e ON i.meeting_id=e.meeting_id
            JOIN meetings m ON m.id=i.meeting_id WHERE i.canonical_id=? AND m.status='failed'
            AND i.replacement_id IS NULL AND e.kind='switch_failure' AND m.expires>?""", (str(canonical), time.time())))

    async def previous_participant_names(self, sid):
        rows = await self.rows("""SELECT DISTINCT p.name FROM participants p JOIN meeting_invites i
            ON i.meeting_id=p.meeting_id WHERE p.meeting_id<>? AND p.name<>'Unknown'
            AND i.canonical_id=(SELECT canonical_id FROM meeting_invites WHERE meeting_id=?)
            ORDER BY p.name LIMIT 16""", (sid, sid))
        return [row['name'] for row in rows]

    async def voice_lease(self, sid, token, *, release=False):
        async with self.transaction() as db:
            if release:
                cursor = await db.execute("DELETE FROM memory WHERE meeting_id=? AND kind='voice_lease' AND text=?", (sid, token))
                return bool(cursor.rowcount)
            async with db.execute('SELECT status,expires FROM meetings WHERE id=?', (sid,)) as cursor:
                row = await cursor.fetchone()
            if not row or row['status'] not in ADMITTED or row['expires'] <= time.time():
                return False
            async with db.execute("""SELECT 1 FROM memory WHERE kind='voice_lease' AND (
                    meeting_id=? OR meeting_id IN (SELECT meeting_id FROM meeting_invites
                        WHERE canonical_id=(SELECT canonical_id FROM meeting_invites WHERE meeting_id=?)))""",
                                  (sid, sid)) as cursor:
                if await cursor.fetchone():
                    return False
            await db.execute("INSERT INTO memory VALUES (?,'voice_lease',?)", (sid, token))
            return True

    async def meeting_goal(self, sid: str) -> str | None:
        rows = await self.rows("SELECT text FROM memory WHERE meeting_id=? AND kind='meeting_goal' LIMIT 1", (sid,))
        return rows[0]['text'] if rows else None

    async def get(self, sid: str) -> dict | None:
        rows = await self.rows('SELECT * FROM meetings WHERE id=?', (sid,))
        if not rows:
            return None
        rows[0].pop('archive', None)
        return rows[0]

    async def archive_info(self, sid: str) -> dict | None:
        if not self.history.available:
            return None
        async with self.lock:
            return await self.history.session(self.db, sid)

    async def archive_group(self, owner_id: str, meeting_id: str) -> list[dict]:
        if not self.history.available:
            return []
        async with self.lock:
            return [dict(row) for row in await self.history.group(self.db, owner_id, meeting_id)]

    async def project_is_referenced(self, owner_id: str, project_id: str) -> bool:
        rows = await self.rows(f'''SELECT 1 FROM meetings WHERE archive IS NOT NULL
            AND {ARCHIVE_OWNER}=? AND {ARCHIVE_PROJECT}=?
            AND status NOT IN ('left','done','failed','fatal','call_ended') LIMIT 1''',
            (owner_id, project_id))
        if rows:
            return True
        return bool(await self.rows('''SELECT 1 FROM archive_outbox WHERE owner_id=? AND operation='meeting'
            AND json_extract(payload,'$.project_id')=? LIMIT 1''', (owner_id, project_id)))

    async def delete_archive(self, owner_id: str, meeting_id: str, *, remote: bool = True) -> None:
        async with self.transaction() as db:
            if remote:
                await self.history.delete(db, owner_id, meeting_id)
            await db.execute(f'''DELETE FROM meetings WHERE archive IS NOT NULL
                AND {ARCHIVE_ID}=? AND {ARCHIVE_OWNER}=?''', (meeting_id, owner_id))

    async def archive_event(self, sid, data_type, key, payload, occurred_at=None, *, inbound=False):
        if self.history.enabled:
            async with self.transaction() as db:
                await self.history.record(db, sid, data_type, key, payload, occurred_at, inbound=inbound)

    async def mark_departed(self, sid, occurred_at):
        async with self.transaction() as db:
            async with db.execute("SELECT text FROM memory WHERE meeting_id=? AND kind='provider_departed_at'",
                                  (sid,)) as cursor:
                if existing := await cursor.fetchone():
                    return float(existing['text'])
            await db.execute("INSERT INTO memory VALUES (?,'provider_departed_at',?)", (sid, str(occurred_at)))
            if self.history.enabled:
                meta = await self.history.session(db, sid)
                if meta and meta['capture_from'] is not None and meta['capture_until'] is None:
                    await self.history.save_meta(db, sid, dict(meta, capture_until=occurred_at))
            return occurred_at

    async def update(self, sid: str, status: str, bot_id: str | None = None) -> None:
        sql = 'UPDATE meetings SET status=?,bot_id=COALESCE(?,bot_id) WHERE id=?'
        if not self.history.enabled:
            await self.execute(sql, (status, bot_id, sid))
            return
        async with self.transaction() as db:
            cursor = await db.execute(sql + ' AND (status<>? OR (? IS NOT NULL AND bot_id IS NOT ?))',
                                      (status, bot_id, sid, status, bot_id, bot_id))
            if cursor.rowcount:
                await self.history.on_status(db, sid, status, time.time())

    async def ingest(self, eid: str, sid: str, payload: dict) -> None:
        await self.execute('INSERT OR IGNORE INTO events(id,meeting_id,payload,received_at) VALUES (?,?,?,?)',
                           (eid, sid, json.dumps(payload), time.time()))

    async def upsert_utterance(self, item: Utterance) -> None:
        # A late partial may never overwrite a final; post-meeting data wins over live finals.
        sql = '''INSERT INTO utterances SELECT ?,?,?,?,?,?
        WHERE NOT EXISTS (SELECT 1 FROM memory WHERE meeting_id=? AND kind='reconciled')
        ON CONFLICT(meeting_id,participant_id,start) DO UPDATE SET
          final=excluded.final,source=excluded.source,payload=excluded.payload
        WHERE (excluded.final > utterances.final) OR
          (excluded.final = utterances.final AND
           (utterances.source != 'recall-final' OR excluded.source = 'recall-final'))'''
        args = (item.meeting_id, item.participant_id, item.start, int(item.final),
                item.source, item.model_dump_json(), item.meeting_id)
        if self.history.enabled and item.final and item.source == 'recall-live':
            async with self.transaction() as db:
                cursor = await db.execute(sql, args)
                if cursor.rowcount:
                    key = f'recall:{item.participant_id}:{item.start}'
                    observed = item.metadata.get('absolute_time')
                    payload = self.history.utterance_event(item)
                    await self.history.record(db, item.meeting_id, 'transcript', key, payload, observed,
                                              inbound=True, relative=item.start)
                    if item.text.casefold().startswith('decision:'):
                        await self.history.record(db, item.meeting_id, 'decision', key, payload, observed,
                                                  inbound=True, relative=item.start)
        else:
            await self.execute(sql, args)
        self.speech_dirty.add(item.meeting_id)

    async def transcript(self, sid: str) -> list[dict]:
        rows = await self.rows('SELECT payload FROM utterances WHERE meeting_id=? ORDER BY start', (sid,))
        return [json.loads(row['payload']) for row in rows]

    async def context_utterances(self, sid: str, terms: list[str]) -> list[dict]:
        recent = await self.rows('''SELECT payload FROM utterances WHERE meeting_id=? AND final=1
            ORDER BY start DESC LIMIT 20''', (sid,))
        matches = []
        if terms:
            predicates = ' OR '.join("instr(lower(json_extract(payload,'$.text')), ?) > 0" for _ in terms)
            matches = await self.rows(f'''SELECT payload FROM utterances WHERE meeting_id=? AND final=1
                AND ({predicates}) ORDER BY start DESC LIMIT 20''', (sid, *terms))
        return [json.loads(payload) for payload in dict.fromkeys(row['payload'] for row in matches + recent)]

    async def add_conversation(self, sid: str, event_key: str, role: str, text: str,
                               speaker: str = 'Unknown', participant_id: str | None = None,
                               source: str = 'gemini-live', interrupted: bool = False,
                               created: float | None = None) -> None:
        sql = '''INSERT OR IGNORE INTO conversation
          (meeting_id,event_key,role,speaker,participant_id,text,source,interrupted,created)
          VALUES (?,?,?,?,?,?,?,?,?)'''
        observed = created if created is not None else time.time()
        args = (sid, event_key, role, speaker, participant_id, text, source, int(interrupted), observed)
        if self.history.enabled and role == 'assistant' and source == 'agent-playout':
            async with self.transaction() as db:
                cursor = await db.execute(sql, args)
                if cursor.rowcount:
                    await self.history.record(db, sid, 'transcript', f'agent:{event_key}', {
                        'origin': 'agent', 'role': role, 'source': source, 'speaker': speaker,
                        'text': text, 'interrupted': interrupted,
                    }, observed)
        else:
            await self.execute(sql, args)
        if role in {'user', 'assistant'}:
            self.speech_dirty.add(sid)

    async def live_context(self, sid: str, after: int = 0, *, include_messages: bool = True) -> dict:
        participants = await self.rows('''SELECT p.id,p.name,COALESCE(s.present,1) AS present,
          COALESCE(s.speaking,0) AS speaking,s.observed FROM participants p
          LEFT JOIN participant_state s ON s.meeting_id=p.meeting_id AND s.id=p.id
          WHERE p.meeting_id=? ORDER BY p.id''', (sid,))
        # A stale platform timeline is not proof of who is speaking now.
        speakers = [p for p in participants if p['present'] and p['speaking'] and
                    p['observed'] is not None and time.time() - p['observed'] < 60]
        messages = []
        if include_messages:
            messages = await self.rows('''SELECT * FROM conversation WHERE meeting_id=? AND seq>?
                                       ORDER BY seq LIMIT 100''', (sid, after))
        return {'participants': participants, 'active_speakers': speakers,
                'messages': messages, 'cursor': messages[-1]['seq'] if messages else after}

    async def reconcile(self, sid: str, items: list[Utterance]) -> None:
        # Replace segmentation atomically: final resources can split live utterances differently.
        async with self.transaction() as db:
            await db.execute('DELETE FROM utterances WHERE meeting_id=?', (sid,))
            await db.executemany('INSERT INTO utterances VALUES (?,?,?,?,?,?)', [
                (sid, u.participant_id, u.start, 1, 'recall-final', u.model_dump_json()) for u in items])
            await db.execute('INSERT OR IGNORE INTO memory VALUES (?,?,?)', (sid, 'reconciled', 'true'))
            if self.history.enabled:
                await self.history.reconcile(db, sid, items)
        self.speech_dirty.add(sid)

    async def purge(self, retention_days: int) -> None:
        expired = await self.rows('SELECT id FROM meetings WHERE created < ? AND status IN (?,?,?)',
                           (time.time() - retention_days * 86400, 'done', 'left', 'failed'))
        for row in expired:
            await self.cleanup_journals(row['id'])
        await self.execute('DELETE FROM meetings WHERE created < ? AND status IN (?,?,?)',
                           (time.time() - retention_days * 86400, 'done', 'left', 'failed'))

    async def cleanup_journals(self, sid: str) -> None:
        canonical = str(UUID(sid))
        parent = self.path.parent.resolve()

        def remove() -> None:
            for path in parent.glob(f'conversation-{canonical}-*.jsonl'):
                if path.resolve().parent == parent:
                    path.unlink(missing_ok=True)

        async with self.speech_file_lock:
            self.speech_deleted.add(canonical)
            self.speech_dirty.discard(canonical)
            await asyncio.to_thread(remove)
            for extension in ('jsonl', 'txt'):
                path = parent / 'transcripts' / (canonical + '.' + extension)
                await asyncio.to_thread(path.unlink, missing_ok=True)
