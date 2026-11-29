"""Private, task-owned stdio connection to the pinned Microsoft MCP server."""
import asyncio
import json
import os
import re
import shutil
from contextlib import suppress
from pathlib import Path

from app.browser.sandbox import BrowserError
from app.config.settings import ROOT

TOOL_PARAMETERS = {
    'browser_navigate': {'url': 'string'},
    'browser_snapshot': {'target': 'string'},
    'browser_click': {'target': 'string'},
    'browser_navigate_back': {},
    'browser_tabs': {'action': 'string', 'url': 'string', 'index': 'number'},
    'browser_highlight': {'target': 'string'},
    'browser_hide_highlight': {'target': 'string'},
    'browser_mouse_wheel': {'deltaX': 'number', 'deltaY': 'number'},
    'browser_take_screenshot': {'filename': 'string', 'fullPage': 'boolean', 'scale': 'string', 'type': 'string'},
    'browser_close': {},
}
VIEWPORT = (1280, 720)
_FOCUS_HEADING = """element => {
  if (!/^H[1-6]$/.test(element.tagName) && element.getAttribute('role') !== 'heading')
    return 'heading-outside-viewport';
  element.scrollIntoView({block: 'start', behavior: 'instant'});
  if (!element.checkVisibility({opacityProperty: true, visibilityProperty: true}))
    return 'heading-outside-viewport';
  const rect = element.getBoundingClientRect();
  const x = Math.max(rect.left, 0) + 1;
  const y = Math.max(rect.top, 0) + 1;
  return x < Math.min(rect.right, innerWidth) && y < Math.min(rect.bottom, innerHeight)
    && (element.contains(document.elementFromPoint(x, y)))
    ? 'heading-in-viewport' : 'heading-outside-viewport';
}"""


def verified_tools(tools) -> tuple[str, ...]:
    schemas = {tool.name: tool.inputSchema for tool in tools}
    for name, arguments in TOOL_PARAMETERS.items():
        schema = schemas.get(name, {})
        properties = schema.get('properties', {})
        if (not schema or set(schema.get('required', ())) - arguments.keys()
                or any(properties.get(key, {}).get('type') != expected for key, expected in arguments.items())):
            raise BrowserError('The installed Playwright MCP tools do not match the M2 adapter')
    if not {'new', 'list', 'select', 'close'}.issubset(schemas['browser_tabs']['properties']['action']['enum']):
        raise BrowserError('The installed Playwright MCP tab actions do not match the M2 adapter')
    return tuple(TOOL_PARAMETERS)


class PlaywrightMcp:
    def __init__(self, directory: Path, headless: bool):
        self.directory = directory
        self.headless = headless
        self._queue = asyncio.Queue(maxsize=1)
        self._task = None
        self._active = None
        self._ready = False
        self._stopping = False

    async def call(self, name: str, arguments: dict, *, limit_seconds: float = 12):
        if name not in TOOL_PARAMETERS or arguments.keys() - TOOL_PARAMETERS[name].keys():
            raise BrowserError('This MCP operation is outside the browser adapter')
        return await self._request(name, arguments, limit_seconds)

    async def discover(self):
        return await self._request(None, {}, 20)

    async def focus_heading(self, ref: str):
        # This is deliberately outside call() and its generic operation allowlist.
        if not re.fullmatch(r'(?:f\d+)*e\d+', ref):
            raise BrowserError('A snapshot heading reference is required')
        return await self._request('browser_evaluate', {'target': ref, 'function': _FOCUS_HEADING}, 12)

    @property
    def stopped(self) -> bool:
        return self._task is not None and self._task.done()

    async def _request(self, name, arguments, limit_seconds):
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name='playwright-mcp-stdio')
        elif self._task.done():
            raise BrowserError('The browser process has closed')
        future = asyncio.get_running_loop().create_future()
        self._queue.put_nowait((name, arguments, future))
        try:
            async with asyncio.timeout(limit_seconds):
                return await asyncio.shield(future)
        except TimeoutError:
            future.cancel()
            await self.stop()
            raise BrowserError('The browser operation timed out and the process was closed') from None
        except asyncio.CancelledError:
            future.cancel()
            await self.stop()
            raise

    async def stop(self):
        if self._task is not None:
            if not self._task.done():
                self._stopping = True
                if self._active is not None:
                    self._active.cancel()
                elif self._ready and self._queue.empty():
                    self._queue.put_nowait(None)
                elif not self._ready:
                    self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    def _config(self):
        width, height = VIEWPORT
        return {
            'browser': {
                'browserName': 'chromium', 'isolated': True,
                'launchOptions': {
                    'channel': 'chrome-for-testing', 'headless': self.headless,
                    'chromiumSandbox': True,
                    'args': ['--disable-background-networking', '--disable-quic',
                             '--host-resolver-rules=MAP * ~NOTFOUND', '--proxy-server=http://127.0.0.1:9',
                             '--proxy-bypass-list=<-loopback>',
                             '--force-webrtc-ip-handling-policy=disable_non_proxied_udp'],
                },
                'contextOptions': {'viewport': {'width': width, 'height': height}, 'offline': True,
                                   'javaScriptEnabled': False, 'acceptDownloads': False,
                                   'serviceWorkers': 'block', 'ignoreHTTPSErrors': False},
                'initPage': [str(Path(__file__).with_name('offline-page.cjs').resolve())],
            },
            'capabilities': ['vision', 'devtools'],
            'outputDir': str(self.directory), 'allowUnrestrictedFileAccess': False,
            'codegen': 'none', 'imageResponses': 'omit', 'saveSession': False,
            'snapshot': {'mode': 'none'},
            'timeouts': {'action': 4000, 'navigation': 7000, 'settle': 100},
        }

    async def _run(self):
        future = None
        try:
            from mcp import ClientSession, StdioServerParameters
            from mcp.client.stdio import stdio_client

            name, arguments, future = await self._queue.get()
            node = shutil.which('node')
            cli = ROOT / 'node_modules' / '@playwright' / 'mcp' / 'cli.js'
            if not node or not cli.is_file():
                raise BrowserError('Install Node.js and the locked Playwright MCP dependencies first')
            config = self.directory / 'mcp.json'
            config.write_text(json.dumps(self._config()), encoding='utf-8')
            params = StdioServerParameters(command=node, cwd=self.directory,
                                           args=[str(cli), '--config', str(config), '--ignore-roots'],
                                           env={'MEETING_BROWSER_DOCUMENTS': str(self.directory / 'documents.json')})
            # The official transport only inherits a basic OS environment. Application
            # credentials and webpage-controlled MCP output are never written to logs.
            quiet = await asyncio.to_thread(open, os.devnull, 'w', encoding='utf-8')
            with quiet:
                async with stdio_client(params, errlog=quiet) as (reader, writer), ClientSession(reader, writer) as session:
                    await session.initialize()
                    catalog = verified_tools((await session.list_tools()).tools)
                    self._ready = True
                    while not self._stopping:
                        if name is None:
                            answer = catalog
                        else:
                            self._active = asyncio.create_task(session.call_tool(name, arguments))
                            try:
                                answer = await self._active
                            except asyncio.CancelledError:
                                if not self._stopping:
                                    raise
                                # Close through MCP before stdio shuts down. Abrupt pipe
                                # cancellation can leave Chromium tearing down asynchronously.
                                with suppress(Exception):
                                    async with asyncio.timeout(5):
                                        await session.call_tool('browser_close', {})
                                break
                            finally:
                                self._active = None
                        if not future.done():
                            future.set_result(answer)
                        if self._stopping:
                            break
                        command = await self._queue.get()
                        if command is None:
                            break
                        name, arguments, future = command
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if isinstance(exc, BrowserError):
                error = exc
            elif isinstance(exc, ImportError):
                error = BrowserError('Install the pinned Python MCP dependencies first')
            else:
                error = BrowserError('The isolated Playwright MCP connection failed')
            if future is None or future.done():
                if not self._queue.empty():
                    pending = self._queue.get_nowait()
                    if pending is not None:
                        _, _, future = pending
            if future is not None and not future.done():
                future.set_exception(error)
