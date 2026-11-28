"""Owner-scoped project storage and the asynchronous meeting projection."""
import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from uuid import UUID

import asyncpg

from app.storage.catalog_sql import MAX_CATALOG_ROWS

log = logging.getLogger(__name__)

PROJECT_FIELDS = 'id,name,description,links,created_at,updated_at'
PROFILE_FIELDS = 'id,name,role,info,project_ids,external_links,created_at,updated_at'
MEETING_FIELDS = '''id,project_id,platform,meeting_url,external_meeting_id,status,
                    started_at,ended_at,created_at,updated_at,retention_until'''


class ProjectInUse(ValueError):
    pass


class UnknownProject(ValueError):
    pass


class UnsafeDatabaseRole(RuntimeError):
    pass


def timestamp(value):
    return datetime.fromtimestamp(value, UTC) if value is not None else None


def decode(row):
    result = dict(row)
    for field in ('links', 'info', 'external_links', 'payload'):
        if field in result:
            result[field] = json.loads(result[field])
    return result


def catalog_text_match(fields, parameter):
    terms = f"trim(regexp_replace(lower(${parameter}::text), '[^[:alnum:]]+', ' ', 'g'))"
    searchable = f"' ' || regexp_replace(lower({fields}), '[^[:alnum:]]+', ' ', 'g')"
    return f'''({terms} <> '' AND NOT EXISTS (
        SELECT 1 FROM unnest(string_to_array({terms}, ' ')) AS term
        WHERE strpos({searchable}, ' ' || term)=0))'''


class PostgresRepository:
    def __init__(self, dsn: str, owner_id: UUID):
        self.dsn, self.owner_id = dsn, owner_id
        self.pool = None

    async def open(self):
        self.pool = await asyncpg.create_pool(self.dsn, min_size=0, max_size=3,
            timeout=4, command_timeout=5, init=self.check_role)

    async def close(self):
        if self.pool is not None:
            try:
                await asyncio.wait_for(self.pool.close(), timeout=3)
            except TimeoutError:
                self.pool.terminate()

    @staticmethod
    async def check_role(conn):
        allowed = await conn.fetchval('''SELECT
            pg_has_role(current_user, 'meeting_agent_app', 'USAGE') AND NOT EXISTS (
                SELECT FROM pg_roles
                WHERE pg_has_role(current_user, oid, 'MEMBER')
                  AND (rolsuper OR rolbypassrls OR rolcreaterole OR rolreplication)
            ) AND NOT EXISTS (
                SELECT FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                WHERE n.nspname='meeting_app' AND c.relkind='r'
                  AND pg_has_role(current_user, c.relowner, 'MEMBER')
            )''')
        if not allowed:
            raise UnsafeDatabaseRole('Use the dedicated non-owner meeting database role')

    @asynccontextmanager
    async def transaction(self, *, readonly=False, isolation=None):
        async with self.pool.acquire(timeout=5) as conn, conn.transaction(readonly=readonly, isolation=isolation):
            await conn.execute("SELECT set_config('meeting_app.owner_id', $1, true)", str(self.owner_id))
            yield conn

    async def projects(self):
        async with self.transaction() as conn:
            rows = await conn.fetch(f'''SELECT {PROJECT_FIELDS} FROM meeting_app.projects
                WHERE owner_id=$1 ORDER BY lower(name),id LIMIT 200''', self.owner_id)
        return [decode(row) for row in rows]

    async def project(self, project_id):
        async with self.transaction() as conn:
            row = await conn.fetchrow(f'''SELECT {PROJECT_FIELDS} FROM meeting_app.projects
                WHERE id=$1 AND owner_id=$2''', project_id, self.owner_id)
        return decode(row) if row else None

    async def search_projects(self, name):
        async with self.transaction() as conn:
            match = catalog_text_match('name', 2)
            rows = await conn.fetch(f'''SELECT name,description,links,lower(name)=lower($2) AS exact
                FROM meeting_app.projects WHERE owner_id=$1 AND (strpos(lower(name),lower($2))>0 OR {match})
                ORDER BY exact DESC,lower(name),id LIMIT 6''', self.owner_id, name)
        return [decode(row) for row in rows]

    async def mentioned_projects(self, utterance):
        async with self.transaction() as conn:
            rows = await conn.fetch('''SELECT name,description,links,false AS exact
                FROM meeting_app.projects
                CROSS JOIN LATERAL (SELECT trim(regexp_replace(lower(name), '[^[:alnum:]]+', ' ', 'g'))
                    AS phrase) AS project_name
                WHERE owner_id=$1 AND length(project_name.phrase)>=3
                  AND strpos(' ' || regexp_replace(lower($2), '[^[:alnum:]]+', ' ', 'g') || ' ',
                      ' ' || project_name.phrase || ' ')>0
                ORDER BY lower(name),id LIMIT 6''', self.owner_id, utterance)
        return [decode(row) for row in rows]

    async def catalog_snapshot(self):
        async with self.transaction(readonly=True, isolation='repeatable_read') as conn:
            project_rows = await conn.fetch(f'''SELECT {PROJECT_FIELDS} FROM meeting_app.projects
                WHERE owner_id=$1 LIMIT $2''', self.owner_id, MAX_CATALOG_ROWS + 1)
            profile_rows = await conn.fetch('''SELECT id,name,role,project_ids,created_at,updated_at
                FROM meeting_app.profiles WHERE owner_id=$1 LIMIT $2''', self.owner_id, MAX_CATALOG_ROWS + 1)
        if max(len(project_rows), len(profile_rows)) > MAX_CATALOG_ROWS:
            return None
        return [decode(row) for row in project_rows], profile_rows

    async def query_catalog(self, *, entity, operation, text, project, resource_type, sort, limit, include_links):
        # Only application-selected SQL fragments are interpolated. Every filter value is bound.
        args = [self.owner_id]
        filters = ['item.owner_id=$1']
        if entity == 'projects':
            table = 'meeting_app.projects'
            fields = 'item.name,left(item.description,400) AS description'
            search_fields = "item.name || ' ' || item.description"
            if resource_type:
                args.append(resource_type)
                link_filter = f"WHERE resource->>'type'=${len(args)}"
                filters.append(f'EXISTS (SELECT 1 FROM jsonb_array_elements(item.links) AS resource {link_filter})')
            else:
                link_filter = ''
            if include_links:
                fields += f''',COALESCE((SELECT jsonb_agg(resource ORDER BY position)
                    FROM jsonb_array_elements(item.links) WITH ORDINALITY AS link(resource,position)
                    {link_filter}),'[]'::jsonb) AS links'''
        else:
            table = 'meeting_app.profiles'
            fields = 'item.name,item.role'
            search_fields = "item.name || ' ' || item.role"
            if project:
                args.append(project)
                match = catalog_text_match('project.name', len(args))
                filters.append(f'''EXISTS (SELECT 1 FROM meeting_app.projects AS project
                    WHERE project.owner_id=item.owner_id AND project.id=ANY(item.project_ids) AND {match})''')
        if text:
            args.append(text)
            filters.append(catalog_text_match(search_fields, len(args)))
        source = f'FROM {table} AS item WHERE ' + ' AND '.join(filters)
        async with self.transaction(readonly=True) as conn:
            if operation == 'count':
                total = await conn.fetchval(f'SELECT count(*) {source}', *args)
                return {'status': 'ok', 'entity': entity, 'operation': operation, 'total': total}
            order = {'name': 'lower(item.name)', 'newest': 'item.created_at DESC',
                     'oldest': 'item.created_at ASC'}[sort]
            args.append(limit)
            rows = await conn.fetch(f'''SELECT {fields},count(*) OVER () AS total {source}
                ORDER BY {order},item.id LIMIT ${len(args)}''', *args)
        records = [decode(row) for row in rows]
        total = records[0]['total'] if records else 0
        for record in records:
            del record['total']
        return {'status': 'ok', 'entity': entity, 'operation': operation, 'total': total, 'records': records}

    async def save_project(self, name, description, links, project_id=None):
        async with self.transaction() as conn:
            if project_id is None:
                row = await conn.fetchrow(f'''INSERT INTO meeting_app.projects(owner_id,name,description,links)
                    VALUES($1,$2,$3,$4) RETURNING {PROJECT_FIELDS}''',
                    self.owner_id, name, description, json.dumps(links))
            else:
                row = await conn.fetchrow(f'''UPDATE meeting_app.projects SET name=$2,description=$3,links=$4,
                    updated_at=now() WHERE id=$5 AND owner_id=$1 RETURNING {PROJECT_FIELDS}''',
                    self.owner_id, name, description, json.dumps(links), project_id)
        return decode(row) if row else None

    async def delete_project(self, project_id):
        try:
            async with self.transaction() as conn:
                deleted = await conn.fetchval('''DELETE FROM meeting_app.projects WHERE id=$1 AND owner_id=$2
                    RETURNING id''', project_id, self.owner_id)
                if deleted:
                    await conn.execute('''UPDATE meeting_app.profiles
                        SET project_ids=array_remove(project_ids,$1),updated_at=now()
                        WHERE $1=ANY(project_ids) AND owner_id=$2''', project_id, self.owner_id)
        except asyncpg.ForeignKeyViolationError:
            raise ProjectInUse('This project has stored meetings') from None
        return deleted is not None

    async def profiles(self, query='', *, project_id=None, limit=100):
        async with self.transaction() as conn:
            rows = await conn.fetch(f'''SELECT {PROFILE_FIELDS} FROM meeting_app.profiles
                WHERE owner_id=$1 AND ($2::uuid IS NULL OR $2=ANY(project_ids))
                AND ($3='' OR strpos(lower(name),lower($3))>0 OR strpos(lower(role),lower($3))>0)
                ORDER BY lower(name),id LIMIT $4''', self.owner_id, project_id, query, limit)
        return [decode(row) for row in rows]

    async def save_profile(self, name, role, info, project_ids, links, profile_id=None):
        async with self.transaction() as conn:
            if project_ids:
                allowed = await conn.fetch('''SELECT id FROM meeting_app.projects WHERE owner_id=$1
                    AND id=ANY($2::uuid[]) ORDER BY id FOR KEY SHARE''', self.owner_id, project_ids)
                if len(allowed) != len(project_ids):
                    raise UnknownProject('One or more projects are unavailable')
            args = (self.owner_id, name, role, json.dumps(info), project_ids, json.dumps(links))
            if profile_id is None:
                row = await conn.fetchrow(f'''INSERT INTO meeting_app.profiles
                    (owner_id,name,role,info,project_ids,external_links)
                    VALUES($1,$2,$3,$4,$5,$6) RETURNING {PROFILE_FIELDS}''', *args)
            else:
                row = await conn.fetchrow(f'''UPDATE meeting_app.profiles SET name=$2,role=$3,info=$4,
                    project_ids=$5,external_links=$6,updated_at=now()
                    WHERE owner_id=$1 AND id=$7 RETURNING {PROFILE_FIELDS}''', *args, profile_id)
        return decode(row) if row else None

    async def delete_profile(self, profile_id):
        async with self.transaction() as conn:
            return (await conn.fetchval('''DELETE FROM meeting_app.profiles
                WHERE owner_id=$1 AND id=$2 RETURNING id''', self.owner_id, profile_id)) is not None

    async def meeting_history(self, project_id, limit):
        async with self.transaction() as conn:
            rows = await conn.fetch(f'''SELECT {MEETING_FIELDS} FROM meeting_app.meetings
                WHERE owner_id=$1 AND project_id=$2 AND (retention_until IS NULL OR retention_until>now())
                ORDER BY created_at DESC,id DESC LIMIT $3''', self.owner_id, project_id, limit)
        return [decode(row) for row in rows]

    async def meeting_data(self, meeting_id, data_type, limit, *, project_id=None):
        async with self.transaction() as conn:
            rows = await conn.fetch('''SELECT d.id,d.data_type,d.payload,d.occurred_at,d.source_event_id,d.created_at
                FROM meeting_app.meeting_data d JOIN meeting_app.meetings m ON m.id=d.meeting_id
                WHERE m.id=$1 AND m.owner_id=$2 AND ($3::text IS NULL OR d.data_type=$3)
                AND (m.retention_until IS NULL OR m.retention_until>now())
                AND ($4::uuid IS NULL OR m.project_id=$4)
                ORDER BY d.occurred_at DESC,d.id DESC LIMIT $5''',
                meeting_id, self.owner_id, data_type, project_id, limit)
        return [decode(row) for row in rows]

    async def meeting_exists(self, meeting_id):
        async with self.transaction() as conn:
            return bool(await conn.fetchval('SELECT 1 FROM meeting_app.meetings WHERE id=$1 AND owner_id=$2',
                                            meeting_id, self.owner_id))

    async def apply(self, operations):
        async with self.transaction() as conn:
            for row in operations:
                meeting_id = UUID(row['meeting_id'])
                payload = json.loads(row['payload'])
                operation = row['operation']
                if operation == 'meeting':
                    await self.upsert_meeting(conn, meeting_id, payload)
                elif operation == 'event':
                    await self.append_events(conn, meeting_id, [payload])
                elif operation == 'reconcile':
                    await conn.execute('''DELETE FROM meeting_app.meeting_data WHERE meeting_id=$1
                        AND data_type='transcript' AND payload->>'origin'='recall'
                        AND payload->>'runtime_session_id'=$2''', meeting_id, payload['runtime_session_id'])
                    await self.append_events(conn, meeting_id, payload['items'])
                elif operation == 'delete':
                    await conn.execute('DELETE FROM meeting_app.meetings WHERE id=$1 AND owner_id=$2',
                                       meeting_id, self.owner_id)
                else:
                    raise ValueError('Unknown projection operation')

    async def upsert_meeting(self, conn, mid, payload):
        project_id = UUID(payload['project_id']) if payload['project_id'] else None
        await conn.execute('''INSERT INTO meeting_app.meetings
            (id,owner_id,project_id,platform,meeting_url,external_meeting_id,status,
             started_at,ended_at,created_at,updated_at,retention_until)
            SELECT $1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12 WHERE $12::timestamptz IS NULL OR $12>now()
            ON CONFLICT(id) DO UPDATE SET status=excluded.status,
              started_at=COALESCE(LEAST(meetings.started_at,excluded.started_at),excluded.started_at),
              ended_at=excluded.ended_at,updated_at=excluded.updated_at
            WHERE meetings.owner_id=excluded.owner_id AND meetings.updated_at<=excluded.updated_at''',
            mid, self.owner_id, project_id, payload['platform'], payload['meeting_url'],
            payload['external_meeting_id'], payload['status'], timestamp(payload['started_at']),
            timestamp(payload['ended_at']), timestamp(payload['created_at']), timestamp(payload['updated_at']),
            timestamp(payload['retention_until']))

    @staticmethod
    async def append_events(conn, mid, events):
        await conn.executemany('''INSERT INTO meeting_app.meeting_data
            (meeting_id,data_type,payload,occurred_at,source_event_id)
            SELECT $1,$2,$3,$4,$5 FROM meeting_app.meetings WHERE id=$1
                AND (retention_until IS NULL OR retention_until>now())
            ON CONFLICT (meeting_id,data_type,source_event_id)
            DO UPDATE SET payload=excluded.payload,occurred_at=excluded.occurred_at''',
            [(mid, item['data_type'], json.dumps(item['payload']), timestamp(item['occurred_at']),
              item['source_event_id']) for item in events])

    async def expire(self):
        async with self.transaction() as conn:
            await conn.execute('''DELETE FROM meeting_app.meetings WHERE id IN (
                SELECT id FROM meeting_app.meetings WHERE owner_id=$1 AND retention_until<=now()
                ORDER BY retention_until LIMIT 100)''', self.owner_id)


class ArchiveSync:
    def __init__(self, store, repository):
        self.store, self.repository = store, repository
        self.owner_id = str(repository.owner_id)
        self.last_cleanup = None
        self.task = None

    def start(self):
        self.task = asyncio.create_task(self.run(), name='meeting-archive-sync')

    async def close(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)

    async def drain(self):
        rows = await self.store.rows('''SELECT sequence,meeting_id,operation,payload FROM archive_outbox
            WHERE owner_id=? ORDER BY sequence LIMIT 32''', (self.owner_id,))
        if rows:
            await self.repository.apply(rows)
            await self.store.execute('DELETE FROM archive_outbox WHERE owner_id=? AND sequence<=?',
                                     (self.owner_id, rows[-1]['sequence']))
        return len(rows)

    async def run(self):
        delay = 1
        while True:
            try:
                drained = await self.drain()
                now = time.monotonic()
                if self.last_cleanup is None or now - self.last_cleanup >= 60:
                    await self.repository.expire()
                    self.last_cleanup = now
                delay = 1
                await asyncio.sleep(0 if drained else 1)
            except Exception as exc:
                log.warning('archive_sync_retry', extra={'error_type': type(exc).__name__})
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)
