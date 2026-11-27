"""Fetch approved public HTML without granting the browser network access."""
import asyncio
import ipaddress
import re
import socket
import ssl
from dataclasses import dataclass
from urllib.parse import urldefrag, urljoin, urlsplit, urlunsplit

import aiohttp
import certifi
from aiohttp.abc import AbstractResolver, ResolveResult

MAX_DOCUMENT_BYTES = 2 * 1024 * 1024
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
class Document:
    url: str
    html: bytes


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
                    return Document(current, bytes(content))
    except (aiohttp.ClientError, OSError, TimeoutError):
        raise BrowserError('The approved HTTPS resource could not be read') from None
    raise BrowserError('The approved HTTPS resource could not be read')
