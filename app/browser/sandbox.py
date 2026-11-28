"""Fetch approved public HTML without granting the browser network access."""
import asyncio
import ipaddress
import re
import socket
import ssl
from dataclasses import dataclass
from html.parser import HTMLParser
from urllib.parse import urldefrag, urljoin, urlsplit, urlunsplit

import aiohttp
import certifi
from aiohttp.abc import AbstractResolver, ResolveResult

MAX_DOCUMENT_BYTES = 2 * 1024 * 1024
MAX_DOCUMENT_ASSET_BYTES = 4 * 1024 * 1024
MAX_SESSION_ASSET_BYTES = 12 * 1024 * 1024
GITHUB_CDN = 'github.githubassets.com'
GITHUB_AVATARS = 'avatars.githubusercontent.com'
CDN_FILE = re.compile(r'/assets/[a-zA-Z0-9][a-zA-Z0-9_.-]*[-.][a-f0-9]{8,}(?:\.module)?\.([a-z]+)')
IMAGE_TYPES = {'png': 'image/png', 'jpg': 'image/jpeg', 'jpeg': 'image/jpeg',
               'webp': 'image/webp', 'gif': 'image/gif', 'avif': 'image/avif'}
HOSTNAME = re.compile(r'(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*', re.ASCII)
PATH = re.compile(r'/(?:[a-zA-Z0-9._~/-]*)')
REDIRECTS = {301, 302, 303, 307, 308}


class BrowserError(RuntimeError):
    pass


class BrowserDenied(BrowserError):
    pass


def public_url(value: str) -> str:
    if (not value or len(value) > 2048 or '\\' in value or not value.isascii()
            or any(ord(char) < 33 or ord(char) == 127 for char in value)):
        raise BrowserDenied('Use a public HTTPS resource URL')
    try:
        parts = urlsplit(value)
        host = parts.hostname or ''
        path = parts.path or '/'
        valid = (parts.scheme == 'https' and parts.netloc.lower() == host and HOSTNAME.fullmatch(host)
                 and not host.endswith(('.localhost', '.local', '.internal', '.test', '.invalid'))
                 and not parts.query and PATH.fullmatch(path) and '//' not in path
                 and not {'.', '..'}.intersection(path.split('/')))
    except ValueError:
        valid = False
    if not valid:
        raise BrowserDenied('Use a public HTTPS resource URL without credentials, a port or query')
    return urlunsplit(('https', host, path, '', parts.fragment))


@dataclass(frozen=True)
class ResourceScope:
    root: str

    def __post_init__(self):
        object.__setattr__(self, 'root', urldefrag(public_url(self.root)).url)

    def authorize(self, url: str) -> str:
        clean = public_url(url)
        root, target = urlsplit(self.root), urlsplit(clean)
        base, path = root.path.rstrip('/'), target.path.rstrip('/')
        if root.hostname == 'github.com':
            base, path = base.casefold(), path.casefold()
        if root.hostname != target.hostname or (path != base and not path.startswith(base + '/')):
            raise BrowserDenied('Navigation is outside the registered project resource')
        return clean


class PublicResolver(AbstractResolver):
    """Resolve once per connection and give aiohttp only numeric public IPv4 destinations."""

    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_INET) -> list[ResolveResult]:
        addresses = await asyncio.get_running_loop().getaddrinfo(
            host, port, family=socket.AF_INET, type=socket.SOCK_STREAM)
        unique = {ipaddress.IPv4Address(info[4][0]) for info in addresses}
        if not unique or any(not address.is_global or address.is_multicast or address.is_reserved
                             for address in unique):
            raise BrowserDenied('The resource resolves to a blocked network destination')
        return [ResolveResult(hostname=host, host=str(address), port=port, family=socket.AF_INET,
                              proto=socket.IPPROTO_TCP, flags=socket.AI_NUMERICHOST)
                for address in sorted(unique)]

    async def close(self) -> None:
        pass


@dataclass(frozen=True)
class PageAsset:
    url: str
    media_type: str
    body: bytes


@dataclass(frozen=True)
class Document:
    url: str
    html: bytes
    assets: tuple[PageAsset, ...] = ()


def github_asset(url, kind):
    """Only first-party GitHub stylesheets and raster images referenced by the page."""
    try:
        parts = urlsplit(url)
        base = public_url(urlunsplit((parts.scheme, parts.netloc, parts.path, '', '')))
    except (BrowserDenied, ValueError):
        return None
    if parts.fragment:
        return None
    if parts.hostname == GITHUB_CDN and not parts.query:
        match = CDN_FILE.fullmatch(parts.path)
        suffix = match[1] if match else ''
        if kind == 'stylesheet' and suffix == 'css':
            return base, 'text/css'
        if kind == 'image' and suffix in IMAGE_TYPES:
            return base, IMAGE_TYPES[suffix]
    if (kind == 'image' and parts.hostname == GITHUB_AVATARS
            and re.fullmatch(r'/u/\d{1,16}', parts.path)
            and re.fullmatch(r'(?:[sv]=\d{1,4}(?:&[sv]=\d{1,4})?)?', parts.query)):
        return (base + '?' + parts.query if parts.query else base), 'raster'
    return None


class GitHubAssets(HTMLParser):
    def __init__(self, page):
        super().__init__()
        self.page = page
        self.styles = {}
        self.images = {}

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        if tag == 'link' and 'stylesheet' in (attrs.get('rel') or '').casefold().split():
            raw, kind, found, limit = attrs.get('href'), 'stylesheet', self.styles, 24
        elif tag == 'img':
            raw, kind, found, limit = attrs.get('src'), 'image', self.images, 12
        else:
            return
        if raw and len(raw) <= 2048 and len(found) < limit:
            try:
                candidate = github_asset(urljoin(self.page, raw), kind)
            except ValueError:
                return
            if candidate:
                url, mime = candidate
                found.setdefault(url, mime)

    handle_startendtag = handle_starttag


async def fetch_github_assets(client, url, html):
    parser = GitHubAssets(url)
    parser.feed(html.decode('utf-8', errors='replace'))

    async def fetch(url, expected):
        limit = 512 * 1024 if expected == 'text/css' else 256 * 1024
        try:
            async with client.get(url, allow_redirects=False, headers={
                'Accept': 'text/css' if expected == 'text/css' else 'image/png,image/jpeg,image/webp,image/gif',
            }, timeout=aiohttp.ClientTimeout(total=3)) as response:
                mime = response.content_type
                allowed = mime in IMAGE_TYPES.values() if expected == 'raster' else mime == expected
                if (response.status != 200 or not allowed or (response.content_length or 0) > limit
                        or response.headers.get('Content-Encoding', 'identity').lower() != 'identity'
                        or response.headers.get('Content-Disposition', '').lower().startswith('attachment')):
                    return None
                data = bytearray()
                async for chunk in response.content.iter_chunked(32 * 1024):
                    data.extend(chunk)
                    if len(data) > limit:
                        return None
                return PageAsset(url, mime, bytes(data))
        except (aiohttp.ClientError, BrowserError, OSError, TimeoutError):
            return None

    results = await asyncio.gather(*(fetch(u, mime) for u, mime in (*parser.styles.items(), *parser.images.items())))
    allowed, remaining = [], MAX_DOCUMENT_ASSET_BYTES
    for asset in results:
        if asset and len(asset.body) <= remaining:
            allowed.append(asset)
            remaining -= len(asset.body)
    return tuple(allowed)


GITHUB_PREVIEW_STYLE = b'''<style>
header.HeaderMktg, .js-cookie-consent-banner { display: none !important; }
</style>'''


async def fetch_document(scope: ResourceScope, url: str) -> Document:
    current = urldefrag(scope.authorize(url)).url
    connector = aiohttp.TCPConnector(resolver=PublicResolver(), use_dns_cache=False,
                                     family=socket.AF_INET, ssl=ssl.create_default_context(cafile=certifi.where()))
    headers = {'Accept': 'text/html', 'Accept-Encoding': 'identity', 'User-Agent': 'Meeting-Agent-ReadOnly/1.0'}
    try:
        async with asyncio.timeout(12), aiohttp.ClientSession(
            connector=connector, cookie_jar=aiohttp.DummyCookieJar(), trust_env=False,
            auto_decompress=False, headers=headers, timeout=aiohttp.ClientTimeout(total=8),
        ) as client:
            for hop in range(4):
                async with client.get(current, allow_redirects=False) as response:
                    if response.status in REDIRECTS:
                        location = response.headers.get('Location')
                        if not location or hop == 3:
                            raise BrowserDenied('The resource exceeded the redirect limit')
                        current = urldefrag(scope.authorize(urljoin(current, location))).url
                        continue
                    if response.status != 200 or response.content_type not in {'text/html', 'application/xhtml+xml'}:
                        raise BrowserError('The resource did not return a readable HTML page')
                    if (response.headers.get('Content-Disposition', '').lower().startswith('attachment')
                            or response.headers.get('Content-Encoding', 'identity').lower() != 'identity'
                            or (response.content_length or 0) > MAX_DOCUMENT_BYTES):
                        raise BrowserDenied('Downloads and oversized or encoded pages are blocked')
                    content = bytearray()
                    async for chunk in response.content.iter_chunked(32 * 1024):
                        content.extend(chunk)
                        if len(content) > MAX_DOCUMENT_BYTES:
                            raise BrowserDenied('The page exceeds the HTML byte limit')
                    html = bytes(content)
                if urlsplit(current).hostname == 'github.com':
                    assets = await fetch_github_assets(client, current, html)
                    if len(html) + len(GITHUB_PREVIEW_STYLE) <= MAX_DOCUMENT_BYTES:
                        html = html.replace(b'</head>', GITHUB_PREVIEW_STYLE + b'</head>', 1)
                    return Document(current, html, assets)
                return Document(current, html)
    except (aiohttp.ClientError, OSError, TimeoutError):
        raise BrowserError('The approved HTTPS resource could not be read') from None
    raise BrowserError('The approved HTTPS resource could not be read')
