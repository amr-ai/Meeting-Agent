"""Run the M2 read-only browser demonstration and optionally measure it."""
import argparse
import asyncio
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import unquote, urlsplit

import psutil

from app.browser.sandbox import BrowserError, Document, ResourceScope
from app.browser.service import resolve_project_github
from app.browser.session import BrowserSession
from app.config.settings import ROOT, Settings
from app.storage.postgres import PostgresRepository

FIXTURE_URL = 'https://browser-fixture.example/repository'
FIXTURE_HTML = b'''<!doctype html><meta charset="utf-8"><title>Local project fixture</title>
<style>body{font:20px system-ui;max-width:900px;margin:30px auto;color:#1b2738}
section{min-height:980px}a{color:#1559a0}</style><main><h1>Local project fixture</h1>
<a href="#quick-start-windows">Quick start (Windows)</a>
<section><h2>Overview</h2><p>Deterministic local browser fixture.</p></section>
<section id="quick-start-windows"><h2>Quick start (Windows)</h2><p>Read-only setup steps.</p></section></main>'''


async def fixture_reader(scope: ResourceScope, url: str) -> Document:
    return Document(scope.authorize(url), FIXTURE_HTML)


def section_link(snapshot, section):
    slug = re.sub(r'[^\w -]', '', section.casefold()).replace(' ', '-')
    link = next((element for element in snapshot.elements
                 if element.role == 'link' and (element.href or '').startswith('#')
                 and unquote(element.href[1:]).casefold() == slug), None)
    if link is None:
        raise BrowserError('The requested README section was absent from the semantic snapshot')
    return link


def process_sample():
    sample = {}
    for child in psutil.Process().children(recursive=True):
        try:
            cpu = child.cpu_times()
            sample[(child.pid, child.create_time())] = (cpu.user + cpu.system, child.memory_info().rss)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return sample


def usage(before, after, elapsed):
    common = before.keys() & after.keys()
    cpu = sum(after[key][0] - before[key][0] for key in common)
    rss = sum(row[1] for row in after.values())
    return {'cpu_percent_one_core': round(cpu / elapsed * 100, 1),
            'rss_mib_sum': round(rss / (1024 * 1024), 1), 'processes': len(after),
            'sample_seconds': round(elapsed, 2)}


def live_processes(identities):
    remaining = set()
    for pid, created in identities:
        try:
            if psutil.Process(pid).create_time() == created:
                remaining.add((pid, created))
        except psutil.NoSuchProcess:
            pass
    return remaining


async def resource(args):
    if args.fixture:
        scope = ResourceScope(FIXTURE_URL)
        return scope, BrowserSession(scope, headless=not args.headed, reader=fixture_reader)
    settings = Settings()
    if not settings.browser_mcp_enabled:
        raise BrowserError('Enable BROWSER_MCP_ENABLED for this demo process')
    if not settings.supabase_persistence_enabled:
        raise BrowserError('Configure the Supabase project catalog before running the hosted demo')
    repository = PostgresRepository(settings.supabase_db_dsn.get_secret_value(), settings.supabase_owner_id)
    await repository.open()
    try:
        scope = await resolve_project_github(repository, args.project, args.resource_key)
    finally:
        await repository.close()
    return scope, BrowserSession(scope, headless=settings.browser_headless and not args.headed)


async def run(args):
    timings = {}

    async def timed(name, work):
        start = time.perf_counter()
        result = await work
        timings[name] = round((time.perf_counter() - start) * 1000, 1)
        return result

    scope, browser = await timed('resource_resolution', resource(args))
    baseline = set(process_sample())

    def sample():
        return {key: value for key, value in process_sample().items() if key not in baseline}

    processes = set()
    report = {'source': 'deterministic fixture' if args.fixture else 'Supabase and public GitHub',
              'resource_url': scope.root}
    output = args.output or ROOT / 'data' / ('m2-fixture.png' if args.fixture else 'm2-github.png')
    pause = args.pause if args.pause is not None else (1.5 if args.headed else 0)
    try:
        opened = await timed('cold_open_with_snapshot', browser.navigate(scope.root))
        processes.update(sample())
        print(f'Opened {opened.url}', file=sys.stderr, flush=True)
        if pause:
            await asyncio.sleep(pause)
        if args.benchmark:
            await timed('warm_cached_navigation_with_snapshot', browser.navigate(scope.root))
        snapshot = await timed('semantic_snapshot', browser.snapshot())
        link = section_link(snapshot, args.section)
        report['selected_section'] = args.section
        report['headings'] = [element.text for element in snapshot.elements if element.role == 'heading'][:24]
        report['semantic_chars'] = len(snapshot.semantic_text)
        index = next((i for i, line in enumerate(snapshot.semantic_text.splitlines())
                      if 'heading' in line and args.section.casefold() in line.casefold()), None)
        if index is not None:
            report['section_semantic_excerpt'] = '\n'.join(snapshot.semantic_text.splitlines()[index:index + 5])
        selected = await timed('section_click_with_snapshot', browser.click(snapshot.revision, link.ref))
        report['section_url'] = selected.url
        anchor = urlsplit(link.href).fragment
        if urlsplit(selected.url).fragment not in {anchor, 'user-content-' + anchor}:
            raise BrowserError('The active page did not reach the selected README section')
        print(f'Navigated to {args.section}', file=sys.stderr, flush=True)
        if pause:
            await asyncio.sleep(pause)
        await timed('scroll', browser.scroll('up', 120))
        frame = await timed('capture_verified_viewport', browser.capture())
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(frame.data)
        report['screenshot'] = {'path': str(output.resolve()), 'bytes': len(frame.data),
                                'width': frame.width, 'height': frame.height, 'revision': frame.revision}
        if args.benchmark:
            start, before = time.perf_counter(), sample()
            await asyncio.sleep(1.5)
            report['idle'] = usage(before, sample(), time.perf_counter() - start)
            start, before = time.perf_counter(), sample()
            for _ in range(3):
                await browser.snapshot()
                await browser.scroll('up', 120)
                await browser.scroll('down', 120)
                await browser.capture()
            report['active'] = usage(before, sample(), time.perf_counter() - start)
        processes.update(sample())
        if pause:
            await asyncio.sleep(pause)
    finally:
        processes.update(sample())
        await timed('close', browser.close())
        if live_processes(processes):
            await asyncio.sleep(1)
        report['cleanup'] = {'observed_processes': len(processes), 'remaining': len(live_processes(processes))}
    report['latency_ms'] = timings
    print(json.dumps(report, indent=2))
    if report['cleanup']['remaining']:
        raise BrowserError('Browser subprocesses did not exit within the cleanup verification window')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', default='Meeting Agent')
    parser.add_argument('--resource-key')
    parser.add_argument('--section', default='Quick start (Windows)')
    parser.add_argument('--headed', action='store_true')
    parser.add_argument('--pause', type=float, help='Seconds to pause between visible demo steps (0–30)')
    parser.add_argument('--fixture', action='store_true')
    parser.add_argument('--benchmark', action='store_true')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    if args.pause is not None and not 0 <= args.pause <= 30:
        parser.error('--pause must be between 0 and 30 seconds')
    try:
        asyncio.run(run(args))
    except BrowserError as exc:
        parser.exit(1, f'{exc}\n')
    except (OSError, TimeoutError) as exc:
        parser.exit(1, f'Browser demo could not complete ({type(exc).__name__}).\n')


if __name__ == '__main__':
    main()
