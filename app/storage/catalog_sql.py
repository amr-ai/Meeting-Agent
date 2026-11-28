"""Run model-authored SQLite SELECTs against a fresh, owner-scoped catalog snapshot."""
import json
import re
import sqlite3
import time
from contextlib import closing

MAX_CATALOG_ROWS = 1_000
MAX_RESULT_ROWS = 25
MAX_RESULT_BYTES = 16_000
CATALOG_COLUMNS = {
    'projects': ('id', 'name', 'description', 'created_at', 'updated_at'),
    'profiles': ('id', 'name', 'role', 'created_at', 'updated_at'),
    'project_links': ('project_id', 'type', 'label', 'url', 'key'),
    'profile_projects': ('profile_id', 'project_id'),
}
FUNCTIONS = frozenset('''abs avg coalesce concat concat_ws count date datetime dense_rank glob group_concat
    ifnull instr julianday lag lead length like lower ltrim max min nullif rank replace round row_number rtrim
    strftime substr substring sum time total trim unixepoch upper'''.split())


def run_catalog_sql(sql, projects, profiles):
    if not re.match(r'\s*(?:SELECT|WITH)\b', sql, flags=re.IGNORECASE):
        return {'status': 'invalid_query'}
    with closing(sqlite3.connect(':memory:')) as db:
        db.execute('PRAGMA temp_store=MEMORY')
        for table, columns in CATALOG_COLUMNS.items():
            db.execute(f'CREATE TABLE {table} (' + ','.join(f'{column} TEXT' for column in columns) + ')')
        db.executemany('INSERT INTO projects VALUES (?,?,?,?,?)', (
            (str(p['id']), p['name'], p['description'], p['created_at'].isoformat(), p['updated_at'].isoformat())
            for p in projects))
        db.executemany('INSERT INTO profiles VALUES (?,?,?,?,?)', (
            (str(p['id']), p['name'], p['role'], p['created_at'].isoformat(), p['updated_at'].isoformat())
            for p in profiles))
        db.executemany('INSERT INTO project_links VALUES (?,?,?,?,?)', (
            (str(p['id']), link['type'], link['label'], link['url'], link['key'])
            for p in projects for link in p['links']))
        project_ids = {p['id'] for p in projects}
        db.executemany('INSERT INTO profile_projects VALUES (?,?)', (
            (str(p['id']), str(project)) for p in profiles for project in p['project_ids'] if project in project_ids))
        db.execute('PRAGMA query_only=ON')
        db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 65_536)
        db.setlimit(sqlite3.SQLITE_LIMIT_COLUMN, 50)
        return select_catalog(db, sql)


def select_catalog(db, sql):
    read_catalog = False

    def authorize(action, table, column, database, _source):
        nonlocal read_catalog
        allowed = action == sqlite3.SQLITE_SELECT or (action == sqlite3.SQLITE_FUNCTION and column in FUNCTIONS)
        if action == sqlite3.SQLITE_READ:
            # A table-level read, such as COUNT(*), can omit the database and column names.
            allowed = table in CATALOG_COLUMNS and (
                database == 'main' and (not column or column in CATALOG_COLUMNS[table])
                or database is None and column == ''
            )
            read_catalog |= allowed
        return sqlite3.SQLITE_OK if allowed else sqlite3.SQLITE_DENY

    db.set_authorizer(authorize)
    deadline = time.monotonic() + .5
    db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1_000)
    try:
        cursor = db.execute(sql)
        if not read_catalog or cursor.description is None:
            return {'status': 'invalid_query'}
        columns = [column[0] for column in cursor.description]
        rows, size = [], len(json.dumps(columns, ensure_ascii=False).encode('utf-8'))
        for row in cursor:
            # SQLite supports BLOBs, but the tool transports only JSON values.
            encoded = json.dumps(row, ensure_ascii=False, allow_nan=False).encode('utf-8')
            size += len(encoded)
            if len(rows) == MAX_RESULT_ROWS or size > MAX_RESULT_BYTES:
                return {'status': 'ok', 'columns': columns, 'rows': rows, 'truncated': True}
            rows.append(row)
        return {'status': 'ok', 'columns': columns, 'rows': rows, 'truncated': False}
    except sqlite3.Error as exc:
        interrupted = getattr(exc, 'sqlite_errorcode', None) == sqlite3.SQLITE_INTERRUPT
        return {'status': 'query_timeout' if interrupted else 'invalid_query'}
    except (TypeError, ValueError):
        return {'status': 'invalid_query'}
