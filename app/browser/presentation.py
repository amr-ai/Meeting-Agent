"""One bounded viewport and a render barrier per canonical meeting."""
import asyncio
import struct
import time
from dataclasses import dataclass
from uuid import UUID, uuid4

from app.browser.sandbox import BrowserDenied
from app.meeting.chat.models import ENDED

MAX_CHANNELS = 24
MAX_VIEWERS = 4
MAX_BYTES = 4 * 1024 * 1024
ACK_SECONDS = 2.0


@dataclass(frozen=True)
class Viewport:
    revision: int = 0
    status: str = 'waiting'
    version: str = ''
    packet: bytes | None = None
    published: float = 0
    capture_ms: float = 0
    publish_ms: float = 0


@dataclass(eq=False)
class Viewer:
    sid: UUID
    remote: bool = False
    sent: int = -1
    credit: int = -1
    rendered: int = -1
    render_ms: float = 0
    received_ack: float = 0
    revoked: bool = False


class Presentation:
    def __init__(self):
        self.stream = uuid4().hex
        self.latest = Viewport()
        self.changed = asyncio.Event()
        self.viewers: list[Viewer] = []
        self.changing = False
        self.ended = False
        self.remote_required = False
        self.remote_generation = 0
        self.mode = 'browser'
        self.deck = None
        self.slide_index = 0
        self.highlighted = 0

    def notify(self):
        event, self.changed = self.changed, asyncio.Event()
        event.set()

    def connect(self, sid, *, remote=False):
        if self.ended or (remote and not self.remote_required):
            return None
        if remote:
            for previous in tuple(self.viewers):
                if previous.remote:
                    self.disconnect(previous)
        elif sum(not peer.remote for peer in self.viewers) >= MAX_VIEWERS:
            return None
        viewer = Viewer(sid, remote=remote)
        self.viewers.append(viewer)
        self.notify()
        return viewer

    def require_remote(self, required):
        if self.remote_required != required:
            self.remote_required = required
            self.remote_generation += 1
            self.notify()
        if not required:
            for viewer in tuple(self.viewers):
                if viewer.remote:
                    self.disconnect(viewer)

    def disconnect(self, viewer):
        viewer.revoked = True
        if viewer in self.viewers:
            self.viewers.remove(viewer)
        self.notify()

    def begin(self):
        self.changing = True
        self.notify()

    def unchanged(self):
        self.changing = False
        self.notify()

    def publish(self, version, frame, capture_ms):
        if self.ended:
            return
        if (frame.mime_type != 'image/png' or (frame.width, frame.height) != (1280, 720)
                or not frame.data or len(frame.data) > MAX_BYTES):
            self.clear('unavailable')
            return
        started = time.perf_counter()
        revision = self.latest.revision + 1
        packet = struct.pack('>Q', revision) + frame.data
        self.latest = Viewport(revision, 'frame', version, packet, time.perf_counter(), capture_ms,
                               (time.perf_counter() - started) * 1000)
        self.unchanged()

    def clear(self, status):
        if not self.ended:
            self.latest = Viewport(self.latest.revision + 1, status)
            self.unchanged()

    def end(self):
        self.clear('ended')
        self.deck = None
        self.ended = True
        for viewer in self.viewers:
            viewer.revoked = True
        self.notify()

    def ack(self, viewer, revision, render_ms):
        if viewer.revoked or revision != viewer.sent or revision <= viewer.credit:
            return False
        # Old deliveries can release one socket's transport credit, never the render barrier.
        viewer.credit = revision
        current = not self.changing and self.latest.packet is not None and revision == self.latest.revision
        if current:
            viewer.rendered, viewer.render_ms = revision, render_ms
            viewer.received_ack = time.perf_counter()
        self.notify()
        return current

    async def wait_rendered(self, version, *, seconds=ACK_SECONDS):
        if self.ended or self.changing:
            return {'status': 'superseded'}
        remote = self.remote_required
        generation = self.remote_generation
        if not remote and not self.viewers:
            return {'status': 'no_viewer'}
        started = time.perf_counter()
        try:
            async with asyncio.timeout(seconds):
                while True:
                    frame = self.latest
                    if self.ended or self.changing or generation != self.remote_generation:
                        return {'status': 'superseded'}
                    if not frame.packet:
                        return {'status': 'unavailable'}
                    if frame.version != version:
                        return {'status': 'superseded'}
                    designated = next((viewer for viewer in self.viewers if viewer.remote == remote), None)
                    if designated is None and not remote:
                        return {'status': 'disconnected'}
                    if designated is not None and designated.rendered == frame.revision:
                        return {'status': 'rendered', 'revision': frame.revision, 'bytes': len(frame.packet),
                                'capture_ms': round(frame.capture_ms, 2), 'publish_ms': round(frame.publish_ms, 2),
                                'publish_to_ack_ms': round((designated.received_ack - frame.published) * 1000, 2),
                                'viewer_render_ms': designated.render_ms,
                                'wait_ms': round((time.perf_counter() - started) * 1000, 2)}
                    await self.changed.wait()
        except TimeoutError:
            return {'status': 'timed_out'}


class Presentations:
    def __init__(self):
        self.channels: dict[UUID, Presentation] = {}

    def channel(self, canonical):
        existing = self.channels.get(canonical)
        if existing is None and len(self.channels) < MAX_CHANNELS:
            existing = self.channels[canonical] = Presentation()
        return existing

    def disconnect_session(self, sid):
        for state in self.channels.values():
            for viewer in tuple(state.viewers):
                if viewer.sid == sid:
                    state.disconnect(viewer)

    async def reap(self, store, sessions, owner):
        now = time.time()
        for canonical, state in tuple(self.channels.items()):
            if await store.recovery_pending(canonical):
                continue
            if canonical in sessions.demos:
                group = [await store.get(str(canonical))]
            else:
                group = await store.archive_group(str(owner), str(canonical))
            active = {UUID(row['id']) for row in group if row and row['status'] not in ENDED and row['expires'] > now}
            if not active:
                self.channels.pop(canonical, None)
                state.end()
                continue
            for viewer in tuple(state.viewers):
                if viewer.sid not in active:
                    state.disconnect(viewer)
            if state.mode == 'browser' and state.latest.packet and not state.changing:
                try:
                    sessions.current(canonical)
                except BrowserDenied:
                    state.clear('closed')

    def close(self):
        for state in self.channels.values():
            state.end()
        self.channels.clear()
