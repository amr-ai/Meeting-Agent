from datetime import UTC, datetime

import pytest

from app.storage.catalog_sql import MAX_RESULT_ROWS, run_catalog_sql

DATE = datetime(2026, 11, 27, tzinfo=UTC)
LINK = {'type': 'github', 'label': 'Source', 'url': 'https://example.com/source', 'key': 'source'}
PROJECT = {'id': 'project', 'name': 'Example', 'description': 'Example description',
           'links': [LINK], 'created_at': DATE, 'updated_at': DATE}
PROFILE = {'id': 'profile', 'name': 'Example engineer', 'role': 'Engineer', 'project_ids': ['project'],
           'created_at': DATE, 'updated_at': DATE}


def test_arbitrary_select_combines_relationships_filters_and_aggregation():
    result = run_catalog_sql('''WITH matches AS (
        SELECT p.name, r.role FROM projects p
        JOIN profile_projects pp ON p.id=pp.project_id
        JOIN profiles r ON pp.profile_id=r.id
        WHERE EXISTS (SELECT 1 FROM project_links l WHERE l.project_id=p.id AND l.type='github')
          AND date(p.created_at) >= '2026-11-01'
    ) SELECT role, COUNT(DISTINCT name) AS total FROM matches GROUP BY role''', [PROJECT], [PROFILE])
    assert result == {'status': 'ok', 'columns': ['role', 'total'], 'rows': [('Engineer', 1)], 'truncated': False}


@pytest.mark.parametrize('sql', [
    'DELETE FROM projects',
    'WITH x AS (SELECT id FROM projects) DELETE FROM projects WHERE id IN (SELECT id FROM x)',
    'SELECT name FROM projects; SELECT role FROM profiles',
    'PRAGMA database_list',
    'SELECT name FROM sqlite_master',
    'SELECT info FROM profiles',
    'SELECT count(*) FROM meeting_data',
    'SELECT sqlite_version() FROM projects',
    'WITH RECURSIVE loop AS (SELECT 1 UNION ALL SELECT 1 FROM loop) SELECT * FROM loop, projects',
    'SELECT 1',
])
def test_sandbox_rejects_non_catalog_or_non_read_only_sql(sql):
    assert run_catalog_sql(sql, [PROJECT], [PROFILE]) == {'status': 'invalid_query'}


def test_aggregate_on_empty_snapshot_and_explicit_truncation():
    assert run_catalog_sql('SELECT count(*) FROM projects', [], [])['rows'] == [(0,)]
    projects = [{**PROJECT, 'id': str(i)} for i in range(MAX_RESULT_ROWS + 1)]
    result = run_catalog_sql('SELECT name FROM projects', projects, [])
    assert result['truncated'] and len(result['rows']) == MAX_RESULT_ROWS
