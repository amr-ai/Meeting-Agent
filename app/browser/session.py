"""Read-only browser operations for one approved resource and canonical meeting."""
import asyncio
import json
import re
import struct
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urldefrag, urljoin
from uuid import uuid4

from app.browser.mcp import VIEWPORT, PlaywrightMcp
from app.browser.sandbox import (
    MAX_DOCUMENT_BYTES,
    MAX_SESSION_ASSET_BYTES,
    BrowserDenied,
    BrowserError,
    Document,
    ResourceScope,
    fetch_document,
)

MAX_FRAME_BYTES = 4 * 1024 * 1024
MAX_PAGES = 24
MAX_TABS = 5
MAX_SEMANTIC_CHARS = 60_000
SNAPSHOT_REF = re.compile(
    r'''^(\s*)- ['"]?([a-z][\w-]*)(?: ("(?:[^"\\]|\\.)*"))?(?: \[[^\]\r\n]*\])*? \[ref=((?:f\d+)*e\d+)\]'''
)
TAB = re.compile(r'^- (\d+):( \(current\))? \[(.*)\]\((.*)\)(?: \[.*\])?$')


@dataclass(frozen=True)
class Element:
    ref: str
    role: str
    text: str
    href: str | None = None


@dataclass(frozen=True)
class Snapshot:
    revision: int
    url: str
    title: str
    semantic_text: str
    elements: tuple[Element, ...]


@dataclass(frozen=True)
class Tab:
    index: int
    active: bool
    title: str
    url: str


@dataclass(frozen=True)
class BrowserFrame:
    revision: int
    mime_type: str
    width: int
    height: int
    data: bytes


def _section(output: str, name: str) -> str:
    section = re.search(rf'^### {name}\r?\n(.*?)(?=^### |\Z)', output, re.MULTILINE | re.DOTALL)
    return section.group(1).strip() if section else ''


def _scalar(value: str) -> str:
    if value.startswith('"') and value.endswith('"'):
        try:
            return json.loads(value)
        except ValueError:
            return value[1:-1]
    if value.startswith("'") and value.endswith("'"):
        return value[1:-1].replace("''", "'")
    return value


def _elements(text: str) -> tuple[Element, ...]:
    lines = text.splitlines()
    elements = []
    for i, line in enumerate(lines):
        match = SNAPSHOT_REF.match(line)
        if not match:
            continue
        indent, role, label, ref = match.groups()
        href = None
        if role == 'link' and i + 1 < len(lines):
            prop = lines[i + 1].removeprefix(indent + '  - /url: ')
            if prop != lines[i + 1]:
                href = _scalar(prop)
        elements.append(Element(ref, role, _scalar(label or '')[:240], href))
    return tuple(elements)


class _AnchorIds(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = set()

    def handle_starttag(self, tag, attrs):
        self.ids.update(value for name, value in attrs if name == 'id' and value)


class BrowserSession:
    def __init__(self, scope: ResourceScope, *, headless: bool = True,
                 reader: Callable[[ResourceScope, str], Awaitable[Document]] = fetch_document):
        self.scope = scope
        self.identity = uuid4().hex
        self.headless = headless
        self._reader = reader
        self._lock = asyncio.Lock()
        self._temp = None
        self._mcp = None
        self._documents: dict[str, str] = {}
        self._styles: dict[str, list[str]] = {}
        self._assets = {}
        self._asset_bytes = 0
        self._current: Snapshot | None = None
        self._revision = 0
        self.recent_actions = []
        self.tour = None
        self._has_page = False
        self.closed = False

    @property
    def stopped(self) -> bool:
        return self.closed or (self._mcp is not None and self._mcp.stopped)

    @property
    def version(self) -> str:
        return f'{self.identity}:{self._revision}'

    @property
    def revision(self) -> int:
        return self._revision

    def _transport(self) -> PlaywrightMcp:
        if self.closed:
            raise BrowserError('This browser session is closed')
        if self._mcp is None:
            self._temp = tempfile.TemporaryDirectory(prefix='meeting-playwright-')
            self._mcp = PlaywrightMcp(Path(self._temp.name), self.headless)
        return self._mcp

    async def discover(self) -> tuple[str, ...]:
        """Verify schemas over stdio without opening Chromium."""
        async with self._lock:
            return await self._transport().discover()

    async def _call(self, tool: str, args: dict, *, limit_seconds: float = 12) -> str:
        result = await self._transport().call(tool, args, limit_seconds=limit_seconds)
        output = '\n'.join(part.text for part in result.content if part.type == 'text')
        if result.isError or _section(output, 'Error'):
            raise BrowserError(f'Playwright could not complete {tool.removeprefix("browser_")}')
        return output

    async def _prepare(self, url: str) -> str:
        destination, fragment = urldefrag(self.scope.authorize(url))
        if destination not in self._documents:
            if len(self._documents) >= MAX_PAGES:
                raise BrowserDenied('This browser reached its read-only document limit')
            try:
                async with asyncio.timeout(13):
                    document = await self._reader(self.scope, destination)
            except TimeoutError:
                raise BrowserError('Reading the approved resource timed out') from None
            destination = urldefrag(self.scope.authorize(document.url)).url
            if len(document.html) > MAX_DOCUMENT_BYTES:
                raise BrowserDenied('The page exceeds the HTML byte limit')
            directory = self._transport().directory
            if destination not in self._documents:
                filename = f'page-{len(self._documents)}.html'
                (directory / filename).write_bytes(document.html)
                self._documents[destination] = filename
                styles = self._styles[destination] = []
                for asset in document.assets:
                    if asset.url not in self._assets:
                        if self._asset_bytes + len(asset.body) > MAX_SESSION_ASSET_BYTES:
                            continue
                        asset_file = f'asset-{len(self._assets)}.bin'
                        (directory / asset_file).write_bytes(asset.body)
                        self._assets[asset.url] = {'file': asset_file, 'type': asset.media_type}
                        self._asset_bytes += len(asset.body)
                    if asset.media_type == 'text/css':
                        styles.append(self._assets[asset.url]['file'])
                manifest = directory / 'documents.tmp'
                manifest.write_text(json.dumps({'documents': self._documents, 'assets': self._assets,
                                                'styles': self._styles}), encoding='utf-8')
                manifest.replace(directory / 'documents.json')
        return f'{destination}#{fragment}' if fragment else destination

    def _invalidate(self) -> None:
        self._revision += 1
        self._current = None

    async def _snapshot(self, target: str | None = None) -> Snapshot:
        if not self._has_page:
            raise BrowserError('Open an approved page first')
        output = await self._call('browser_snapshot', {'target': target} if target else {})
        header = _section(output, 'Page')
        fields = dict(line.removeprefix('- ').split(': ', 1) for line in header.splitlines() if ': ' in line)
        url = self.scope.authorize(fields.get('Page URL', ''))
        if urldefrag(url).url not in self._documents:
            raise BrowserDenied('The active tab has no approved document')
        text = _section(output, 'Snapshot').removeprefix('```yaml\n').removesuffix('\n```').strip()
        if not text:
            raise BrowserError('The active page did not return a semantic snapshot')
        text = text[:MAX_SEMANTIC_CHARS]
        self._current = Snapshot(self._revision, url, fields.get('Page Title', '')[:240], text, _elements(text))
        return self._current

    async def snapshot(self, *, revision: int | None = None, ref: str | None = None) -> Snapshot:
        async with self._lock:
            if ref is not None:
                self._element(revision, ref)
            return await self._snapshot(ref)

    async def navigate(self, url: str) -> Snapshot:
        async with self._lock:
            target = await self._prepare(url)
            self._invalidate()
            await self._call('browser_navigate', {'url': target}, limit_seconds=25)
            self._has_page = True
            return await self._snapshot()

    def _element(self, revision: int | None, ref: str) -> Element:
        if self._current is None or revision != self._current.revision:
            raise BrowserDenied('Take a fresh semantic snapshot before using an element reference')
        found = next((element for element in self._current.elements if element.ref == ref), None)
        if found is None:
            raise BrowserDenied('The element reference is not in the current semantic snapshot')
        return found

    async def inspect(self, revision: int, ref: str) -> Element:
        async with self._lock:
            return self._element(revision, ref)

    async def click_named(self, label: str) -> Snapshot:
        label = ' '.join(label.casefold().split())
        if not label:
            raise BrowserDenied('Name the visible link to open')
        snapshot = await self.snapshot()
        exact, partial = {}, {}
        for element in snapshot.elements:
            if element.role != 'link' or not element.href or element.href == '#':
                continue
            text = ' '.join(element.text.casefold().split())
            if label not in text:
                continue
            try:
                url = self.scope.authorize(urljoin(snapshot.url, element.href))
            except BrowserDenied:
                continue
            (exact if label == text else partial).setdefault(url, element.ref)
        matches = exact or partial
        if len(matches) != 1:
            raise BrowserDenied('Choose one approved link by its visible label from the current page')
        return await self.click(snapshot.revision, next(iter(matches.values())))

    async def click(self, revision: int, ref: str) -> Snapshot:
        async with self._lock:
            element = self._element(revision, ref)
            if element.role != 'link' or not element.href or element.href == '#':
                raise BrowserDenied('Only links to approved documents or sections can be clicked')
            requested = self.scope.authorize(urljoin(self._current.url, element.href))
            if await self._prepare(requested) != requested:
                raise BrowserDenied('Open this approved redirect with a navigation operation')
            document, fragment = urldefrag(requested)
            github_anchor = None
            if fragment and self.scope.root.startswith('https://github.com/'):
                # GitHub's live scripts map README permalinks to prefixed HTML IDs.
                # In an offline page, use the actual ID when that mapping is needed.
                path = self._transport().directory / self._documents[document]
                anchors = _AnchorIds()
                anchors.feed(await asyncio.to_thread(path.read_text, encoding='utf-8', errors='replace'))
                if unquote(fragment) not in anchors.ids and 'user-content-' + unquote(fragment) in anchors.ids:
                    github_anchor = self.scope.authorize(f'{document}#user-content-{fragment}')
            self._invalidate()
            if github_anchor:
                await self._call('browser_navigate', {'url': github_anchor})
            else:
                await self._call('browser_click', {'target': ref})
            return await self._snapshot()

    async def scroll(self, direction: str, pixels: int = 560) -> int:
        if direction not in {'up', 'down'} or type(pixels) is not int or not 1 <= pixels <= 1280:
            raise BrowserDenied('Scroll up or down by 1–1280 pixels')
        async with self._lock:
            if not self._has_page:
                raise BrowserError('Open an approved page first')
            self._invalidate()
            delta = pixels if direction == 'down' else -pixels
            await self._call('browser_mouse_wheel', {'deltaX': 0, 'deltaY': delta})
            return self._revision

    async def focus_heading(self, revision: int, ref: str) -> Snapshot:
        async with self._lock:
            if self._element(revision, ref).role != 'heading':
                raise BrowserDenied('Select a heading from the current page')
            self._invalidate()
            result = await self._transport().focus_heading(ref)
            output = '\n'.join(part.text for part in result.content if part.type == 'text')
            if result.isError or _section(output, 'Result').strip().strip('"') != 'heading-in-viewport':
                raise BrowserError('The section heading could not be verified in the viewport')
            return await self._snapshot()

    async def back(self) -> Snapshot:
        async with self._lock:
            if not self._has_page:
                raise BrowserError('Open an approved page first')
            self._invalidate()
            await self._call('browser_navigate_back', {})
            return await self._snapshot()

    async def highlight(self, revision: int, ref: str, *, clear: bool = False) -> int:
        async with self._lock:
            self._element(revision, ref)
            self._invalidate()
            tool = 'browser_hide_highlight' if clear else 'browser_highlight'
            await self._call(tool, {'target': ref})
            return self._revision

    async def _tabs(self, action: str, **arguments) -> tuple[Tab, ...]:
        text = _section(await self._call('browser_tabs', {'action': action, **arguments}), 'Result')
        tabs = []
        for line in text.splitlines():
            match = TAB.fullmatch(line)
            if match:
                index, current, title, url = match.groups()
                if url != 'about:blank':
                    try:
                        url = self.scope.authorize(url)
                    except BrowserDenied:
                        url = ''
                tabs.append(Tab(int(index), bool(current), title[:240], url))
        return tuple(tabs)

    async def list_tabs(self) -> tuple[Tab, ...]:
        async with self._lock:
            return await self._tabs('list') if self._has_page else ()

    async def open_tab(self, url: str) -> Snapshot:
        async with self._lock:
            if self._has_page and len(await self._tabs('list')) >= MAX_TABS:
                raise BrowserDenied('This browser reached its tab limit')
            target = await self._prepare(url)
            self._invalidate()
            await self._tabs('new', url=target)
            self._has_page = True
            return await self._snapshot()

    async def select_tab(self, index: int) -> Snapshot:
        async with self._lock:
            await self._check_tab(index)
            self._invalidate()
            await self._tabs('select', index=index)
            return await self._snapshot()

    async def close_tab(self, index: int) -> tuple[Tab, ...]:
        async with self._lock:
            await self._check_tab(index)
            self._invalidate()
            tabs = await self._tabs('close', index=index)
            self._has_page = bool(tabs)
            return tabs

    async def _check_tab(self, index: int) -> None:
        if type(index) is not int or not self._has_page or index not in {tab.index for tab in await self._tabs('list')}:
            raise BrowserDenied('No such browser tab')

    async def capture(self) -> BrowserFrame:
        async with self._lock:
            if not self._has_page:
                raise BrowserError('Open an approved page before capturing it')
            # Check the actual current URL before providing pixels to a future display.
            await self._snapshot()
            path = self._transport().directory / 'viewport.png'
            try:
                await self._call('browser_take_screenshot', {
                    'filename': path.name, 'scale': 'css', 'type': 'png', 'fullPage': False,
                })
                with path.open('rb') as file:
                    pixels = file.read(MAX_FRAME_BYTES + 1)
                if (len(pixels) > MAX_FRAME_BYTES or not pixels.startswith(b'\x89PNG\r\n\x1a\n')
                        or len(pixels) < 24 or struct.unpack('>II', pixels[16:24]) != VIEWPORT):
                    raise BrowserError('The active viewport capture did not match the configured size')
                return BrowserFrame(self._revision, 'image/png', *VIEWPORT, pixels)
            except OSError:
                raise BrowserError('The active viewport could not be captured') from None
            finally:
                path.unlink(missing_ok=True)

    async def close(self) -> None:
        async with self._lock:
            if self.closed:
                return
            try:
                if self._mcp is not None:
                    try:
                        if self._has_page:
                            await self._call('browser_close', {}, limit_seconds=5)
                    except BrowserError:
                        pass
                    finally:
                        await self._mcp.stop()
            finally:
                self.closed = True
                self._current = None
                if self._temp is not None:
                    self._temp.cleanup()
