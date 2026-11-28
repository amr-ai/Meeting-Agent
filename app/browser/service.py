"""Bind private browser sessions to existing meeting and project authorization."""
import asyncio
import re
import time
from urllib.parse import urlsplit
from uuid import UUID

from app.browser.sandbox import BrowserDenied, ResourceScope, fetch_document
from app.browser.session import BrowserSession, Snapshot
from app.meeting.chat.models import ENDED, QUIESCED
from app.meeting.project_api import resolve_named_project, resolve_project_resource
from app.storage.chat_repository import ChatRepository

CHAT_URL = re.compile(r'https?://[^\s<>"\']+', re.IGNORECASE)


def recent_link_groups(messages):
    for message in reversed(messages):
        if message['direction'] != 'incoming' and message['delivery_status'] not in {'accepted', 'observed'}:
            continue
        urls = list(dict.fromkeys(match.rstrip('.,;!؟،)]}') for match in CHAT_URL.findall(message['content'])))
        if urls:
            yield urls


def posted_link(messages, requested=''):
    for urls in recent_link_groups(messages):
        if requested:
            if requested in urls:
                return requested
        else:
            if len(urls) != 1:
                raise BrowserDenied('The latest chat message has multiple links. Ask which link to open.')
            return urls[0]
    raise BrowserDenied('No matching link was received in the current meeting chat')


async def chat_link_state(store, sid):
    latest = next(recent_link_groups(await ChatRepository(store).history(str(sid), limit=20)), [])
    return 'none' if not latest else 'single' if len(latest) == 1 else 'multiple'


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
        self.demos: dict[UUID, str] = {}
        self._lock = asyncio.Lock()
        self._closed = False

    async def _session(self, canonical_id: UUID, scope: ResourceScope, *, replace=False) -> BrowserSession:
        async with self._lock:
            if self._closed:
                raise BrowserDenied('Browser sessions are shutting down')
            browser = self._sessions.get(canonical_id)
            if browser is not None and browser.stopped:
                await browser.close()
                browser = None
            if browser is not None and browser.scope != scope and replace:
                await browser.close()
                browser = None
            if browser is None:
                browser = BrowserSession(scope, headless=self._headless, reader=self._reader)
                self._sessions[canonical_id] = browser
            elif browser.scope != scope:
                raise BrowserDenied('Close the current resource before authorizing another one in this meeting')
            return browser

    async def voice_scope(self, store, repository, sid: UUID):
        meeting = await store.get(str(sid))
        if (repository is None or not meeting or meeting['status'] in ENDED | QUIESCED
                or meeting['expires'] <= time.time()):
            raise BrowserDenied('This session has no active owner-scoped browser access')
        if meeting['mode'] == 'local' and sid in self.demos:
            return sid, None, self.demos[sid]
        archive = await store.archive_info(str(sid))
        if meeting['mode'] != 'meeting' or not archive or archive['owner_id'] != str(repository.owner_id):
            raise BrowserDenied('This session has no active owner-scoped browser access')
        return UUID(archive['id']), UUID(archive['project_id']) if archive['project_id'] else None, None

    async def open_voice(self, repository, canonical: UUID, project_id: UUID | None, demo_project: str | None,
                         project_name: str, resource_key: str | None, url: str = '') -> BrowserSession:
        if demo_project:
            if project_name and project_name.casefold() != demo_project.casefold():
                raise BrowserDenied('This local demo is bound to the configured project')
            project_name = demo_project
        if project_name:
            scope = await resolve_project_github(repository, project_name, resource_key)
        elif project_id:
            scope = github_scope(await repository.project(project_id), resource_key)
        else:
            projects = await repository.projects()
            if len(projects) != 1:
                raise BrowserDenied('Please name the project to open')
            scope = github_scope(projects[0], resource_key)
        if url:
            scope.authorize(url)
        return await self._session(canonical, scope, replace=bool(project_name or resource_key))

    async def open_chat(self, store, repository, sid: UUID, canonical: UUID, project_id: UUID | None, url: str):
        target = posted_link(await ChatRepository(store).history(str(sid), limit=20), url)
        projects = [await repository.project(project_id)] if project_id else await repository.projects()
        for project in projects:
            for link in project['links'] if project else ():
                if link['type'] != 'github':
                    continue
                try:
                    scope = github_scope({'links': [link]})
                    destination = scope.authorize(target)
                except BrowserDenied:
                    continue
                return await self._session(canonical, scope, replace=True), destination
        raise BrowserDenied('The chat link is outside the approved GitHub resources for this meeting')

    def current(self, canonical: UUID) -> BrowserSession:
        browser = self._sessions.get(canonical)
        if browser is None or browser.stopped:
            raise BrowserDenied('Open a project GitHub resource first')
        return browser

    async def open_for_meeting(self, store, repository, sid: str, *, project_id: UUID | None = None,
                               resource_key: str | None = None) -> tuple[BrowserSession, Snapshot]:
        meeting = await store.get(sid)
        archive = await store.archive_info(sid)
        if (repository is None or not meeting or meeting['mode'] != 'meeting' or meeting['status'] in ENDED | QUIESCED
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
        for canonical in self._sessions.keys() | self.demos.keys():
            if canonical in self.demos:
                group = [await store.get(str(canonical))]
            else:
                group = await store.archive_group(str(owner_id), str(canonical))
                if await store.recovery_pending(canonical):
                    continue
            if not any(row and row['status'] not in ENDED and row['expires'] > now for row in group):
                self.demos.pop(canonical, None)
                await self.close_meeting(canonical)

    async def close(self) -> None:
        async with self._lock:
            self._closed = True
            browsers = tuple(self._sessions.values())
            self._sessions.clear()
            self.demos.clear()
        await asyncio.gather(*(browser.close() for browser in browsers))
