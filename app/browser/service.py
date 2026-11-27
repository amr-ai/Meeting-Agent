"""Bind private browser sessions to existing meeting and project authorization."""
import asyncio
import time
from urllib.parse import urlsplit
from uuid import UUID

from app.browser.sandbox import BrowserDenied, ResourceScope, fetch_document
from app.browser.session import BrowserSession, Snapshot
from app.meeting.chat.models import ENDED
from app.meeting.project_api import resolve_named_project, resolve_project_resource


def github_scope(project: dict | None, resource_key: str | None = None) -> ResourceScope:
    if not project:
        raise BrowserDenied('The project was not found in the owner catalog')
    result = resolve_project_resource(project['links'], 'github', resource_key)
    if result['status'] == 'ambiguous':
        raise BrowserDenied('More than one GitHub resource matches; select a resource key')
    if result['status'] != 'ok':
        raise BrowserDenied('The project has no matching GitHub resource')
    scope = ResourceScope(result['resource']['url'])
    parts = urlsplit(scope.root)
    if parts.hostname != 'github.com' or len(parts.path.strip('/').split('/')) != 2:
        raise BrowserDenied('The registered resource must be a public GitHub repository URL')
    return scope


async def resolve_project_github(repository, project_name: str, resource_key: str | None = None) -> ResourceScope:
    named = resolve_named_project(await repository.search_projects(project_name))
    if named['status'] == 'ambiguous':
        raise BrowserDenied('More than one project matches; use the exact project name')
    return github_scope(named.get('project'), resource_key)


class BrowserSessions:
    def __init__(self, *, headless: bool = True, reader=fetch_document):
        self._headless, self._reader = headless, reader
        self._sessions: dict[UUID, BrowserSession] = {}
        self._lock = asyncio.Lock()
        self._closed = False

    async def _session(self, canonical_id: UUID, scope: ResourceScope) -> BrowserSession:
        async with self._lock:
            if self._closed:
                raise BrowserDenied('Browser sessions are shutting down')
            browser = self._sessions.get(canonical_id)
            if browser is not None and browser.stopped:
                await browser.close()
                browser = None
            if browser is None:
                browser = BrowserSession(scope, headless=self._headless, reader=self._reader)
                self._sessions[canonical_id] = browser
            elif browser.scope != scope:
                raise BrowserDenied('Close the current resource before authorizing another one in this meeting')
            return browser

    async def open_for_meeting(self, store, repository, sid: str, *, project_id: UUID | None = None,
                               resource_key: str | None = None) -> tuple[BrowserSession, Snapshot]:
        meeting = await store.get(sid)
        archive = await store.archive_info(sid)
        if (repository is None or not meeting or meeting['mode'] != 'meeting' or meeting['status'] in ENDED
                or meeting['expires'] <= time.time() or not archive or archive['owner_id'] != str(repository.owner_id)):
            raise BrowserDenied('This meeting has no active owner-scoped browser access')
        selected = project_id or (UUID(archive['project_id']) if archive['project_id'] else None)
        scope = github_scope(await repository.project(selected) if selected else None, resource_key)
        canonical = UUID(archive['id'])
        browser = await self._session(canonical, scope)
        return browser, await browser.navigate(scope.root)

    async def close_meeting(self, canonical_id: UUID) -> None:
        async with self._lock:
            browser = self._sessions.get(canonical_id)
            if browser is not None:
                await browser.close()
                del self._sessions[canonical_id]

    async def reap(self, store, owner_id: UUID) -> None:
        now = time.time()
        for canonical in tuple(self._sessions):
            group = await store.archive_group(str(owner_id), str(canonical))
            if not any(row['status'] not in ENDED and row['expires'] > now for row in group):
                await self.close_meeting(canonical)

    async def close(self) -> None:
        async with self._lock:
            self._closed = True
            browsers = tuple(self._sessions.values())
            self._sessions.clear()
        await asyncio.gather(*(browser.close() for browser in browsers))
