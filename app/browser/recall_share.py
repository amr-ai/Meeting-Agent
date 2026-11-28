"""Meeting-scoped ownership of Recall's outgoing screen output."""
import asyncio
import hashlib
import secrets
import time
from dataclasses import dataclass, field
from enum import StrEnum
from urllib.parse import urlsplit
from uuid import UUID

import httpx

from app.browser.presentation import MAX_CHANNELS, Presentation
from app.browser.sandbox import BrowserDenied
from app.meeting.chat.models import ENDED

VIEWER_SECONDS = 25
BOOTSTRAP_SECONDS = 75
PROVIDER_SECONDS = 22
IN_CALL = {'in_call_recording', 'in_call_not_recording', 'in_call_recording_permission_denied'}
REMOTE_PAGE = '/presentation/recall'
REMOTE_SOCKET = '/ws/presentation/recall'


class Phase(StrEnum):
    IDLE = 'IDLE'
    STARTING = 'STARTING'
    ACTIVE = 'ACTIVE'
    STOPPING = 'STOPPING'
    FAILED = 'FAILED'


def https_origin(url):
    try:
        parsed = urlsplit(url)
        if (parsed.scheme == 'https' and parsed.hostname and parsed.username is None
                and parsed.password is None and parsed.path in ('', '/') and not parsed.query
                and not parsed.fragment and all(char.isascii() and not char.isspace() for char in url)
                and '\\' not in url):
            port = parsed.port
            authority = parsed.netloc.lower()
            return 'https://' + (authority.removesuffix(':443') if port == 443 else authority)
    except ValueError:
        pass
    return None


def digest(token):
    return hashlib.sha256(token.encode('utf-8')).digest()


@dataclass
class Share:
    sid: UUID
    bot: UUID
    display: Presentation
    expiry: float
    phase: Phase = Phase.IDLE
    bootstrap: bytes | None = field(default=None, repr=False)
    bootstrap_expiry: float = 0
    credential: bytes | None = field(default=None, repr=False)
    accepted: bool = False
    possible: bool = False
    error: str | None = None
    starting: asyncio.Task | None = field(default=None, repr=False)
    stopping: asyncio.Task | None = field(default=None, repr=False)
    observer: asyncio.Task | None = field(default=None, repr=False)

    def viewer(self):
        return next((v for v in self.display.viewers if v.remote and not v.revoked), None)

    def revoke(self):
        self.bootstrap = self.credential = None
        # During a possibly live share, suppress narration until the designated viewer is back
        # or Recall confirms the output has stopped. Local acknowledgments cannot substitute.
        if (viewer := self.viewer()) is not None:
            self.display.disconnect(viewer)
        if not self.possible:
            self.display.require_remote(False)

    def result(self):
        viewer = self.viewer()
        frame = self.display.latest
        rendered = bool(viewer and frame.packet and not self.display.changing
                        and viewer.rendered == frame.revision)
        return {'status': 'ok', 'state': self.phase.value, 'recall_start_accepted': self.accepted,
                'viewer_connected': viewer is not None, 'rendered_revision': frame.revision if rendered else None,
                'participant_visibility': 'unverified', 'error': self.error}


class RecallScreenShares:
    def __init__(self, settings, store, sessions, repository, presentations, recall):
        self.origin = https_origin(settings.public_base_url)
        self.store, self.sessions, self.repository = store, sessions, repository
        self.presentations, self.recall = presentations, recall
        self.shares: dict[UUID, Share] = {}
        self.ending: set[UUID] = set()
        self.closed = False

    async def command(self, sid, action):
        canonical, _, demo = await self.sessions.voice_scope(self.store, self.repository, sid)
        archive = await self.store.archive_info(str(sid))
        # Read the transport's live state last, before reserving the share.
        row = await self.store.get(str(sid))
        if (self.closed or sid in self.ending or demo is not None or not row or not archive
                or row['mode'] != 'meeting' or row['status'] not in IN_CALL or row['expires'] <= time.time()
                or archive['id'] != str(canonical) or archive['platform'] != 'google_meet'):
            raise BrowserDenied('Screen sharing requires an active Google Meet bot in this meeting')
        try:
            bot = UUID(row['bot_id'])
        except (AttributeError, TypeError, ValueError):
            raise BrowserDenied('No active Recall bot is available') from None
        share = self.shares.get(canonical)
        if action == 'status':
            return share.result() if share else {'status': 'ok', 'state': Phase.IDLE.value,
                'recall_start_accepted': False, 'viewer_connected': False, 'rendered_revision': None,
                'participant_visibility': 'unverified', 'error': None}
        if share and (share.sid != sid or share.bot != bot):
            raise BrowserDenied('This meeting already has an authorized presenter')
        if action == 'stop':
            if share:
                await self.stop(share)
                return share.result()
            return {'status': 'ok', 'state': Phase.IDLE.value}
        if not self.origin:
            raise BrowserDenied('A configured public HTTPS origin is required to share')
        if share is None:
            display = self.presentations.channel(canonical)
            if display is None or len(self.shares) >= MAX_CHANNELS:
                raise BrowserDenied('The presentation service is at capacity')
            share = self.shares[canonical] = Share(sid, bot, display, row['expires'])
        if share.phase == Phase.IDLE or (share.phase == Phase.FAILED and not share.possible):
            token = secrets.token_urlsafe(32)
            share.phase, share.error, share.accepted = Phase.STARTING, None, False
            share.stopping = share.observer = None
            share.possible = True
            share.bootstrap = digest(token)
            share.bootstrap_expiry = min(time.time() + BOOTSTRAP_SECONDS, share.expiry)
            share.display.require_remote(True)
            share.starting = asyncio.create_task(self.start(share, self.origin + REMOTE_PAGE + '#' + token))
        if share.phase == Phase.STARTING and share.starting:
            await asyncio.shield(share.starting)
        return share.result()

    async def start(self, share, url):
        if share.phase != Phase.STARTING:
            share.possible = False
            return
        try:
            async with asyncio.timeout(PROVIDER_SECONDS):
                await self.recall.start_screenshare(share.bot, url)
        except httpx.HTTPStatusError as exc:
            # A gateway error or timeout can arrive after Recall accepted the output.
            code = exc.response.status_code
            share.possible = code >= 500 or code in {408, 409}
            self.start_failed(share, 'recall_start_uncertain' if share.possible else 'recall_start_rejected')
        except (httpx.HTTPError, TimeoutError, ValueError):
            self.start_failed(share, 'recall_start_uncertain')
        else:
            share.accepted = True
            if share.phase == Phase.STARTING:
                share.observer = asyncio.create_task(self.observe(share))
                # Let an already connected viewer advance the state before returning it.
                if share.viewer():
                    share.phase = Phase.ACTIVE

    def start_failed(self, share, error):
        if share.phase == Phase.STARTING:
            share.phase, share.error = Phase.FAILED, error
            share.revoke()

    async def observe(self, share):
        deadline = time.monotonic() + VIEWER_SECONDS
        while share.phase in {Phase.STARTING, Phase.ACTIVE}:
            connected = share.viewer() is not None
            if connected:
                share.phase = Phase.ACTIVE
                await share.display.changed.wait()
                deadline = time.monotonic() + VIEWER_SECONDS
                continue
            try:
                async with asyncio.timeout(max(0, deadline - time.monotonic())):
                    await share.display.changed.wait()
            except TimeoutError:
                await self.stop(share, error='viewer_unavailable')
                return

    def request_stop(self, share, error=None):
        if share.phase == Phase.STOPPING:
            return share.stopping
        if share.phase == Phase.IDLE:
            return None
        share.phase = Phase.STOPPING
        share.revoke()
        if share.observer and share.observer is not asyncio.current_task():
            share.observer.cancel()
        share.stopping = asyncio.create_task(self.finish_stop(share, error))
        return share.stopping

    async def stop(self, share, error=None):
        task = self.request_stop(share, error)
        if task is not None:
            await asyncio.shield(task)

    async def finish_stop(self, share, error):
        if share.starting:
            await share.starting
        if share.possible:
            try:
                async with asyncio.timeout(PROVIDER_SECONDS):
                    await self.recall.stop_screenshare(share.bot)
            except (httpx.HTTPError, TimeoutError, ValueError):
                share.phase, share.error = Phase.FAILED, 'recall_stop_unconfirmed'
                return
        share.possible = share.accepted = False
        share.revoke()
        share.phase, share.error = (Phase.FAILED, error) if error else (Phase.IDLE, None)

    def redeem(self, token):
        now = time.time()
        hashed = digest(token)
        for canonical, share in self.shares.items():
            if (share.phase in {Phase.STARTING, Phase.ACTIVE} and share.bootstrap
                    and share.bootstrap_expiry > now and secrets.compare_digest(share.bootstrap, hashed)):
                share.bootstrap = None
                credential = secrets.token_urlsafe(32)
                share.credential = digest(credential)
                return canonical, credential, share.expiry
        return None

    def connect(self, canonical, credential):
        share = self.shares.get(canonical)
        if (not share or not share.credential or share.expiry <= time.time()
                or share.phase not in {Phase.STARTING, Phase.ACTIVE}
                or not secrets.compare_digest(share.credential, digest(credential))):
            return None
        viewer = share.display.connect(share.sid, remote=True)
        if viewer is not None:
            if share.accepted:
                share.phase = Phase.ACTIVE
            return share, viewer
        return None

    def browser_allowed(self, canonical, sid):
        share = self.shares.get(canonical)
        return share is None or not share.possible or share.sid == sid

    def end(self, sid):
        """Revoke immediately, then clean up the same output asynchronously."""
        for share in self.shares.values():
            if share.sid == sid:
                self.request_stop(share)

    async def reap(self):
        for canonical, share in tuple(self.shares.items()):
            row = await self.store.get(str(share.sid))
            if not row or row['status'] in ENDED or row['expires'] <= time.time():
                if share.phase != Phase.STOPPING and share.possible and not share.stopping:
                    self.request_stop(share)
                if share.phase != Phase.STOPPING:
                    share.possible = False
                    share.revoke()
                    self.shares.pop(canonical, None)

    async def close(self):
        self.closed = True
        tasks = [task for share in self.shares.values() if (task := self.request_stop(share)) is not None]
        if tasks:
            await asyncio.gather(*tasks)
        for share in self.shares.values():
            share.possible = False
            share.revoke()
        self.shares.clear()
