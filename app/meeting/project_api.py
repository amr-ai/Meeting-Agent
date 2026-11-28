"""Trusted local catalog and session-scoped, read-only worker endpoints."""
import asyncio
import json
import logging
import re
from contextlib import asynccontextmanager
from ipaddress import ip_address
from typing import Literal
from urllib.parse import parse_qsl, unquote, urlsplit
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator

from app.storage.catalog_sql import run_catalog_sql
from app.storage.postgres import ProjectInUse, UnknownProject, UnsafeDatabaseRole

log = logging.getLogger(__name__)
SECRET_FIELDS = re.compile(r'(?i)"(?:password|passcode|api[_-]?key|secret|token|access[_-]?token|'
                           r'refresh[_-]?token|authorization|private[_-]?key)"\s*:')
ResourceType = Literal['github', 'website', 'documentation', 'figma', 'other']
DataType = Literal['transcript', 'chat_message', 'participant', 'summary', 'decision', 'task',
                   'screen_sharing_event', 'tool_call', 'artifact_metadata']


class CatalogInput(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)


class ResourceLink(CatalogInput):
    key: str = Field(pattern=r'^[a-z0-9][a-z0-9_-]{0,63}$')
    type: ResourceType
    label: str = Field(min_length=1, max_length=160)
    url: str = Field(max_length=1024)

    @field_validator('url')
    @classmethod
    def public_resource(cls, value):
        error = 'Enter a public HTTPS resource URL without credentials or private parameters'
        try:
            url = urlsplit(value)
            host = (url.hostname or '').rstrip('.')
            if (url.scheme != 'https' or not host or '.' not in host or url.username is not None
                    or url.password is not None or url.port or '\\' in value
                    or any(c.isspace() or ord(c) < 32 for c in value)
                    or host.endswith(('.local', '.internal', '.localhost'))):
                raise ValueError(error)
            try:
                address = ip_address(host)
            except ValueError:
                address = None
            if address is not None and not address.is_global:
                raise ValueError(error)
            if url.query and (host not in {'figma.com', 'www.figma.com'} or not all(
                key in {'node-id', 'page-id'} and item and len(item) <= 40
                and all(char.isdigit() or char in '-:' for char in item)
                for key, item in parse_qsl(url.query, keep_blank_values=True, strict_parsing=True)
            )):
                raise ValueError(error)
            if any(marker in unquote(url.path + url.fragment).casefold()
                   for marker in ('whsec_', 'access_token', 'auth_token', 'api_key', 'password=',
                                  'passcode=', 'token=', 'secret=', 'code=', 'jwt=')):
                raise ValueError(error)
        except ValueError:
            raise ValueError(error) from None
        return value


def unique_links(links: list[ResourceLink]):
    if len({link.key for link in links}) != len(links):
        raise ValueError('Resource keys must be unique')
    return links


class ProjectInput(CatalogInput):
    name: str = Field(min_length=1, max_length=160)
    description: str = Field(default='', max_length=4000)
    links: list[ResourceLink] = Field(default_factory=list, max_length=32)

    @field_validator('links')
    @classmethod
    def validate_links(cls, links):
        return unique_links(links)


class ProjectUtterance(CatalogInput):
    utterance: str = Field(min_length=1, max_length=500)


class CatalogQuery(CatalogInput):
    entity: Literal['projects', 'profiles']
    operation: Literal['count', 'list']
    text: str = Field(default='', max_length=160)
    project: str = Field(default='', max_length=160)
    resource_type: ResourceType | None = None
    sort: Literal['name', 'newest', 'oldest'] = 'name'
    limit: int = Field(default=8, ge=1, le=15)
    include_links: bool = False


class CatalogSQL(CatalogInput):
    sql: str = Field(min_length=1, max_length=4_000)


class ProfileInput(CatalogInput):
    name: str = Field(min_length=1, max_length=160)
    role: str = Field(default='', max_length=160)
    info: dict[str, JsonValue] = Field(default_factory=dict)
    project_ids: list[UUID] = Field(default_factory=list, max_length=32)
    external_links: list[ResourceLink] = Field(default_factory=list, max_length=32)

    @field_validator('external_links')
    @classmethod
    def validate_links(cls, links):
        return unique_links(links)

    @field_validator('project_ids')
    @classmethod
    def unique_projects(cls, project_ids):
        return list(dict.fromkeys(project_ids))

    @field_validator('info')
    @classmethod
    def bounded_info(cls, info):
        try:
            text = json.dumps(info, ensure_ascii=False, allow_nan=False)
            size = len(text.encode('utf-8'))
        except (UnicodeError, ValueError, RecursionError):
            raise ValueError('Profile information must be a small JSON object') from None
        if size > 14000:
            raise ValueError('Profile information must be a small JSON object')
        return info


@asynccontextmanager
async def database_request():
    try:
        yield
    except (ProjectInUse, UnknownProject) as exc:
        raise HTTPException(409 if isinstance(exc, ProjectInUse) else 422, str(exc)) from None
    except (asyncpg.DataError, asyncpg.CheckViolationError):
        raise HTTPException(422, 'One or more stored values are invalid or too large') from None
    except (asyncpg.PostgresError, OSError, TimeoutError, UnsafeDatabaseRole) as exc:
        log.warning('project_database_unavailable', extra={'error_type': type(exc).__name__})
        raise HTTPException(503, 'Project database is temporarily unavailable') from None


def resolve_project_resource(resources, resource_type, resource_key=None):
    matches = [item for item in resources if item['type'] == resource_type
               and (resource_key is None or item['key'] == resource_key)]
    if len(matches) > 1:
        return {'status': 'ambiguous', 'choices': [
            {'key': item['key'], 'label': item['label']} for item in matches]}
    return {'status': 'ok', 'resource': matches[0]} if matches else {'status': 'not_found'}


def resolve_named_project(matches):
    matches = [project for project in matches if project['exact']] or matches
    if not matches:
        return {'status': 'not_found'}
    if len(matches) > 1:
        return {'status': 'ambiguous', 'choices': [
            {'name': project['name'], 'description': project['description'][:160]}
            for project in matches[:5]], 'more_matches': len(matches) > 5}
    return {'status': 'ok', 'project': {key: matches[0][key] for key in ('name', 'description', 'links')}}


def register_project_routes(app, local_dashboard, authorized):
    dashboard = APIRouter(prefix='/api/dashboard', dependencies=[Depends(local_dashboard)])
    worker = APIRouter(prefix='/api/meetings/{sid}', dependencies=[Depends(authorized)])

    def repository():
        if app.state.archive_repository is None:
            raise HTTPException(404, 'Project database is disabled')
        return app.state.archive_repository

    def safe_catalog(body):
        serialized = body.model_dump_json()
        secrets = app.state.store.history.secrets
        decoded = unquote(serialized)
        if ('\\u0000' in serialized or SECRET_FIELDS.search(serialized)
                or any(secret in serialized or secret in decoded for secret in secrets)):
            raise HTTPException(422, 'Remove credentials and invalid characters from this record')

    async def scope(sid):
        repo = repository()
        archive = await app.state.store.archive_info(sid)
        if not archive or archive['owner_id'] != str(repo.owner_id):
            raise HTTPException(404, 'Meeting has no project data scope')
        return repo, archive

    def require_row(row, message):
        if not row:
            raise HTTPException(404, message)
        return row

    @dashboard.get('/projects')
    async def projects():
        async with database_request():
            return {'projects': await repository().projects()}

    @dashboard.post('/projects', status_code=201)
    async def create_project(body: ProjectInput):
        safe_catalog(body)
        async with database_request():
            return await repository().save_project(**body.model_dump())

    @dashboard.put('/projects/{project_id}')
    async def update_project(project_id: UUID, body: ProjectInput):
        safe_catalog(body)
        async with database_request():
            return require_row(await repository().save_project(**body.model_dump(), project_id=project_id),
                               'Project not found')

    @dashboard.delete('/projects/{project_id}')
    async def delete_project(project_id: UUID):
        repo = repository()
        async with app.state.meeting_changes, database_request():
            if await app.state.store.project_is_referenced(str(repo.owner_id), str(project_id)):
                raise HTTPException(409, 'This project has an active meeting or pending meeting data')
            require_row(await repo.delete_project(project_id), 'Project not found')
        return {'deleted': True}

    @dashboard.get('/profiles')
    async def profiles():
        async with database_request():
            return {'profiles': await repository().profiles()}

    @dashboard.post('/profiles', status_code=201)
    async def create_profile(body: ProfileInput):
        safe_catalog(body)
        async with database_request():
            values = body.model_dump()
            values['links'] = values.pop('external_links')
            return await repository().save_profile(**values)

    @dashboard.put('/profiles/{profile_id}')
    async def update_profile(profile_id: UUID, body: ProfileInput):
        safe_catalog(body)
        async with database_request():
            values = body.model_dump()
            values['links'] = values.pop('external_links')
            return require_row(await repository().save_profile(**values, profile_id=profile_id),
                               'Profile not found')

    @dashboard.delete('/profiles/{profile_id}')
    async def delete_profile(profile_id: UUID):
        async with database_request():
            require_row(await repository().delete_profile(profile_id), 'Profile not found')
        return {'deleted': True}

    @worker.get('/project')
    async def current_project(sid: UUID):
        repo, archive = await scope(str(sid))
        project_id = archive['project_id']
        async with database_request():
            project = await repo.project(UUID(project_id)) if project_id else None
        return {'meeting_id': archive['id'], 'project': project}

    @worker.get('/project/resources')
    async def project_resources(sid: UUID):
        result = await current_project(sid)
        return {'resources': result['project']['links'] if result['project'] else []}

    @worker.get('/project/lookup')
    async def lookup_project(sid: UUID, name: str = Query(min_length=1, max_length=160)):
        repo, _ = await scope(str(sid))
        name = name.strip()
        if not name:
            raise HTTPException(422, 'Enter a project name')
        async with database_request():
            return resolve_named_project(await repo.search_projects(name))

    @worker.post('/project/lookup')
    async def lookup_mentioned_project(sid: UUID, body: ProjectUtterance):
        repo, _ = await scope(str(sid))
        async with database_request():
            return resolve_named_project(await repo.mentioned_projects(body.utterance))

    @worker.post('/catalog/query')
    async def query_catalog(sid: UUID, body: CatalogQuery):
        repo, _ = await scope(str(sid))
        if (body.entity == 'projects' and body.project
                or body.entity == 'profiles' and (body.resource_type or body.include_links)):
            raise HTTPException(422, 'The selected filter does not apply to this catalog')
        async with database_request():
            return await repo.query_catalog(**body.model_dump())

    @worker.post('/catalog/sql')
    async def query_catalog_sql(sid: UUID, body: CatalogSQL):
        repo, _ = await scope(str(sid))
        async with database_request():
            snapshot = await repo.catalog_snapshot()
        if snapshot is None:
            return {'status': 'catalog_too_large'}
        return await asyncio.to_thread(run_catalog_sql, body.sql, *snapshot)

    @worker.get('/project/resource')
    async def resolve_resource(sid: UUID, resource_type: ResourceType,
                               resource_key: str | None = Query(default=None, max_length=64)):
        resources = (await project_resources(sid))['resources']
        return resolve_project_resource(resources, resource_type, resource_key)

    @worker.get('/project/profiles')
    async def project_profiles(sid: UUID, query: str = Query(default='', max_length=120),
                               limit: int = Query(default=10, ge=1, le=25)):
        repo, archive = await scope(str(sid))
        if not archive['project_id']:
            return {'profiles': []}
        async with database_request():
            return {'profiles': await repo.profiles(query, project_id=UUID(archive['project_id']), limit=limit)}

    @worker.get('/history')
    async def history(sid: UUID, limit: int = Query(default=10, ge=1, le=25)):
        repo, archive = await scope(str(sid))
        if not archive['project_id']:
            return {'meetings': []}
        async with database_request():
            return {'meetings': await repo.meeting_history(UUID(archive['project_id']), limit)}

    @worker.get('/history/{meeting_id}/data')
    async def meeting_data(sid: UUID, meeting_id: UUID, data_type: DataType | None = None,
                           limit: int = Query(default=20, ge=1, le=50)):
        repo, archive = await scope(str(sid))
        project_id = archive['project_id']
        if not project_id and str(meeting_id) != archive['id']:
            raise HTTPException(404, 'Meeting data not found')
        async with database_request():
            return {'data': await repo.meeting_data(meeting_id, data_type, limit,
                                                   project_id=UUID(project_id) if project_id else None)}

    app.include_router(dashboard)
    app.include_router(worker)
