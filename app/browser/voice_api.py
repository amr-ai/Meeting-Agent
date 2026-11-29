"""Authenticated, revision-bound voice operations over the M2 browser adapter."""
import asyncio
import logging
import re
import time
from collections import OrderedDict
from dataclasses import asdict, dataclass
from typing import Literal
from urllib.parse import urljoin, urlsplit
from uuid import UUID, uuid4
from weakref import WeakValueDictionary

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.browser.contracts import BrowserCommandAction
from app.browser.sandbox import BrowserDenied, BrowserError
from app.browser.service import chat_link_state
from app.browser.session import SNAPSHOT_REF
from app.browser.visuals import (
    Deck,
    VisualCommand,
    VisualEvidenceError,
    items,
    render_slide,
    slide_html,
    verify_evidence,
)
from app.meeting.chat.models import ADMITTED
from app.meeting.project_api import database_request, resolve_named_project
from app.memory.context import context

log = logging.getLogger(__name__)
HEAD = re.compile(r'^\s*- heading\b')
LEVEL = re.compile(r'\[level=(\d+)\]')
ARTICLE = re.compile(r'^(\s*)- article\b')
README_LABEL = re.compile(r'^\s*- (?:heading|tab|button|generic|link) ["\']?README\b', re.IGNORECASE)
VISUAL_ACTIONS = frozenset({'open', 'click', 'scroll', 'highlight', 'clear_highlight', 'navigate', 'back',
                            'open_tab', 'select_tab', 'close_tab', 'close',
                            'show_section', 'start_tour', 'next_section', 'resume_tour'})


@dataclass
class PageTour:
    url: str
    sections: tuple[str, ...]
    index: int = 0
    paused: bool = False
    acknowledged_version: str = ''
    finished: bool = False


class BrowserCommand(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    action: BrowserCommandAction
    project_name: str = Field(default='', max_length=160)
    source: Literal['project', 'chat'] = 'project'
    resource_key: str = Field(default='', max_length=64)
    version: str = Field(default='', pattern=r'^(?:[a-f0-9]{32}:\d+)?$', max_length=48)
    ref: str = Field(default='', pattern=r'^(?:(?:f\d+)*e\d+)?$', max_length=40)
    section: str = Field(default='', max_length=160)
    link_text: str = Field(default='', max_length=240)
    url: str = Field(default='', max_length=2048)
    direction: Literal['up', 'down'] = 'down'
    pixels: int = Field(default=280, ge=1, le=1280, strict=True)
    tab_index: int = Field(default=-1, ge=-1, le=4, strict=True)


def page_evidence(browser, snapshot, section=''):
    # Untrusted page text is carried as data. Only M2-parsed, in-scope links get action refs.
    headings = [item for item in snapshot.elements if item.role == 'heading' and item.text]
    terms = re.findall(r'\w+', section.casefold())
    chosen = next((item for item in headings if item.text.casefold() == section.casefold()), None)
    if not chosen and terms:
        candidates = [item for item in headings if all(word in item.text.casefold() for word in terms)]
        if len(candidates) == 1:
            chosen = candidates[0]
    overview = next((item for item in headings if item.text.casefold() == 'readme'), None)
    lines = snapshot.semantic_text.splitlines()
    # GitHub labels README as a tab and exposes its Markdown as an article, without a README heading.
    readme_at = next((i for i, line in enumerate(lines) if README_LABEL.match(line)), None)
    article = next(((i, match) for i, line in enumerate(lines) if (match := ARTICLE.match(line))
                    and (readme_at is not None and i > readme_at or readme_at is None
                         and browser.scope.root.startswith('https://github.com/'))), None)
    use_article = article is not None and not chosen and not overview
    target = chosen or overview
    start = next((i for i, line in enumerate(lines) if target and (match := SNAPSHOT_REF.match(line))
                  and match[4] == target.ref), 0)
    end = len(lines)
    if use_article:
        start, article_match = article
        indent = len(article_match[1])
        end = next((i for i in range(start + 1, len(lines)) if lines[i].strip()
                    and len(lines[i]) - len(lines[i].lstrip()) <= indent), end)
    elif chosen and chosen != overview:
        level = LEVEL.search(lines[start])
        if level:
            end = next((i for i in range(start + 1, len(lines)) if HEAD.match(lines[i])
                        and (next_level := LEVEL.search(lines[i])) and int(next_level[1]) <= int(level[1])), end)
    evidence = '\n'.join(lines[start:end])
    links = []
    for item in snapshot.elements:
        if not item.href or item.href == '#' or item.role != 'link':
            continue
        try:
            url = browser.scope.authorize(urljoin(snapshot.url, item.href))
        except BrowserDenied:
            continue
        links.append({'ref': item.ref, 'text': item.text, 'url': url})
    links.sort(key=lambda item: not bool(urlsplit(item['url']).fragment))
    found = chosen.text if chosen else 'README' if use_article and terms == ['readme'] else None
    return {'version': browser.version, 'url': snapshot.url, 'title': snapshot.title,
            'section': found, 'requested_section_found': bool(found) if section else None,
            'headings': [{'ref': item.ref, 'text': item.text} for item in headings[:40]],
            'links': links[:36], 'excerpt': evidence[:7500], 'excerpt_truncated': len(evidence) > 7500,
            'evidence_scope': 'semantic_snapshot'}


def tour_sections(snapshot, requested):
    lines = snapshot.semantic_text.splitlines()
    refs = None
    article = next(((index, len(match[1])) for index, line in enumerate(lines)
                    if (match := ARTICLE.match(line))), None)
    if article is not None:
        index, indent = article
        end = next((i for i in range(index + 1, len(lines)) if lines[i].strip()
                    and len(lines[i]) - len(lines[i].lstrip()) <= indent), len(lines))
        refs = {match[4] for line in lines[index + 1:end] if (match := SNAPSHOT_REF.match(line))}
    headings = list(dict.fromkeys(item.text for item in snapshot.elements if item.role == 'heading'
                                  and item.text and (refs is None or item.ref in refs)))
    preferred = []
    for pattern in (r'overview|introduction|readme|مقدمة|نبذة',
                    r'architecture|design|structure|معمار|بنية',
                    r'install|set[ -]?up|getting started|quick[ -]?start|usage|تشغيل|تثبيت'):
        heading = next((name for name in headings if re.search(pattern, name, re.I)), None)
        if heading:
            preferred.append(heading)
    if headings and len(preferred) < 3 and headings[0] not in preferred:
        preferred.insert(0, headings[0])
    if requested:
        first = next((name for name in headings if name.casefold() == requested.casefold()), None)
        if first is None:
            return ()
        preferred.insert(0, first)
    return tuple(dict.fromkeys(preferred or headings[:3]))[:4]


class BrowserVoiceController:
    def __init__(self, sessions, store, repository, presentations=None, *, dynamic_visuals=False):
        self.sessions, self.store, self.repository = sessions, store, repository
        self.presentations = presentations
        self.recall_shares = None
        self.locks = WeakValueDictionary()
        self.pending = {}
        self.cancelled = OrderedDict()
        self.closed = False
        self.dynamic_visuals = dynamic_visuals
        self.render_slots = asyncio.Semaphore(2)

    async def chat_link_context(self, sid):
        try:
            await self.sessions.voice_scope(self.store, self.repository, sid)
        except BrowserDenied:
            return None
        return await chat_link_state(self.store, sid)

    async def execute(self, sid, request_id, command):
        key = (sid, request_id)
        if self.closed or self.cancelled.get(key, 0) > time.monotonic():
            return {'status': 'cancelled'}
        if key in self.pending:
            return {'status': 'busy'}
        pending = [task for (owner, _), task in self.pending.items() if owner == sid]
        if pending:
            if command.action != 'close':
                return {'status': 'busy', 'error': 'Another browser action is still running'}
            for task in pending:
                if not task.done() and not task.cancelling():
                    task.cancel()
        started = time.perf_counter()
        task = self.pending[key] = asyncio.create_task(self.perform(sid, command), name='browser-voice-action')
        try:
            result = await asyncio.shield(task)
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise
            result = {'status': 'cancelled'}
        finally:
            self.pending.pop(key, None)
        return {**result, 'action': command.action, 'duration_ms': round((time.perf_counter() - started) * 1000, 1)}

    async def perform(self, sid, command):
        if isinstance(command, VisualCommand):
            return await self.perform_visual(sid, command)
        try:
            canonical, _, _ = await self.sessions.voice_scope(self.store, self.repository, sid)
            lock = self.locks.setdefault(canonical, asyncio.Lock())
            async with lock:
                # A meeting may have ended while this request waited for another persona's action.
                current, project_id, demo = await self.sessions.voice_scope(self.store, self.repository, sid)
                if current != canonical:
                    raise BrowserDenied('The browser meeting scope changed')
                visual = command.action in VISUAL_ACTIONS
                visible = self.presentations.channels.get(canonical) if self.presentations else None
                if visible and visible.mode == 'presentation':
                    raise BrowserDenied('Return to the browser before using its controls')
                if self.recall_shares is not None and not self.recall_shares.browser_allowed(canonical, sid):
                    raise BrowserDenied('The authorized presenter controls the shared browser')
                display = (self.presentations.channel(canonical) if self.presentations is not None
                           and (visual or command.action == 'read') else None)
                if command.action in {'start_tour', 'next_section', 'resume_tour'} and display is None:
                    raise BrowserDenied('An enabled presentation viewer is required for a visual walkthrough')
                if display is not None and visual:
                    display.begin()
                try:
                    async with asyncio.timeout(48), database_request():
                        result = await self.action(sid, canonical, project_id, demo, command)
                        if result.get('status') == 'denied' or result.get('unchanged'):
                            return result
                        if visual and not result.get('closed') and result.get('tabs') != []:
                            browser = self.sessions.current(canonical)
                            browser.recent_actions.append({'action': command.action, 'version': browser.version,
                                'url': result.get('page', {}).get('url')})
                            del browser.recent_actions[:-8]
                        if display is not None and visual:
                            await self.capture(canonical, display, result)
                        elif result.pop('viewport', None):
                            result['instruction'] = 'The heading was inspected. There is no presentation viewer.'
                except (asyncio.CancelledError, TimeoutError):
                    # An aborted MCP call may have changed Chromium before losing its completion.
                    await self.sessions.close_meeting(canonical)
                    if display is not None:
                        display.clear('closed')
                    raise
                finally:
                    if display is not None and visual and display.changing:
                        try:
                            version = self.sessions.current(canonical).version
                        except BrowserDenied:
                            version = None
                        if (version or '') == display.latest.version:
                            display.unchanged()
                        else:
                            display.clear('unavailable')
            # Rendering waits release the browser lock. Other audio and browser operations remain available.
            if display is not None:
                if result.get('closed') or result.get('tabs') == []:
                    result['presentation'] = {'status': 'closed'}
                else:
                    version = result.get('version') or result.get('page', {}).get('version')
                    ack = await display.wait_rendered(version)
                    result['presentation'] = ack
                    if result.get('tour') or result.get('viewport'):
                        async with lock:
                            try:
                                browser = self.sessions.current(canonical)
                            except BrowserDenied:
                                browser = None
                            viewer = next((v for v in display.viewers if v.remote == display.remote_required), None)
                            rendered = (ack['status'] == 'rendered' and browser is not None
                                        and browser.version == version and not display.changing
                                        and display.latest.version == version
                                        and viewer is not None and viewer.rendered == display.latest.revision)
                            if result.get('tour') and browser and browser.tour and browser.version == version:
                                browser.tour.acknowledged_version = version if rendered else ''
                                browser.tour.paused = not rendered
                                result['tour']['paused'] = browser.tour.paused
                            if not rendered:
                                result.pop('viewport', None)
                                if ack['status'] == 'rendered':
                                    result['presentation'] = {'status': 'superseded'}
                                    result.pop('page', None)
                                result['instruction'] = 'The target is not confirmed visible. Pause the visual explanation.'
                    if ack['status'] not in {'rendered', 'no_viewer'}:
                        if command.action != 'read':
                            result.pop('page', None)
                        result['instruction'] = 'The viewer did not confirm this revision. Do not describe it as visible.'
            return {'status': 'ok', **result}
        except BrowserDenied as exc:
            return {'status': 'denied', 'error': str(exc)}
        except BrowserError as exc:
            return {'status': 'unavailable', 'error': str(exc)}
        except TimeoutError:
            return {'status': 'unavailable', 'error': 'The browser operation timed out'}
        except Exception as exc:
            log.warning('browser_voice_failed', extra={'error_type': type(exc).__name__})
            return {'status': 'unavailable', 'error': 'The browser or project catalog is temporarily unavailable'}

    async def perform_visual(self, sid, command):
        if not self.dynamic_visuals or self.presentations is None:
            return {'status': 'denied', 'code': 'visuals_disabled', 'error': 'Dynamic presentations are disabled'}
        try:
            canonical, _, _ = await self.sessions.voice_scope(self.store, self.repository, sid)
            async with self.locks.setdefault(canonical, asyncio.Lock()):
                current, project_id, _ = await self.sessions.voice_scope(self.store, self.repository, sid)
                if current != canonical or (self.recall_shares and not self.recall_shares.browser_allowed(canonical, sid)):
                    raise BrowserDenied('The active presenter controls this display')
                row = await self.store.get(str(sid))
                if row is None or (row['mode'] == 'meeting' and row['status'] not in ADMITTED):
                    return {'status': 'denied', 'code': 'bot_not_admitted',
                            'error': 'The presentation requires an admitted meeting bot'}
                display = self.presentations.channel(canonical)
                if display is None:
                    raise BrowserDenied('The presentation service is at capacity')
                result, version = await self.visual_action(sid, canonical, project_id, display, command)
            if version:
                result['presentation'] = await display.wait_rendered(version)
                if result['presentation']['status'] != 'rendered':
                    result.pop('slide', None)
                    result['instruction'] = 'The viewer did not acknowledge this revision. Keep any reply to display status.'
            return {'status': 'ok', **result}
        except ValidationError as exc:
            issue = exc.errors()[0]
            return {'status': 'denied', 'code': 'invalid_deck', 'error': issue['msg'],
                    'field': '.'.join(str(part) for part in issue['loc']),
                    'instruction': 'Correct the indicated deck field and retry once on the same request.'}
        except VisualEvidenceError as exc:
            return {'status': 'denied', 'code': 'visual_evidence_missing', 'error': str(exc),
                    'instruction': 'Inspect the source and retry once with a short exact excerpt and supported claims.'}
        except BrowserDenied as exc:
            return {'status': 'denied', 'code': 'visual_scope_denied', 'error': str(exc)}
        except BrowserError as exc:
            return {'status': 'unavailable', 'error': str(exc)}
        except TimeoutError:
            return {'status': 'unavailable', 'error': 'Presentation rendering timed out'}
        except Exception as exc:
            log.warning('dynamic_presentation_failed', extra={'error_type': type(exc).__name__})
            return {'status': 'unavailable', 'error': 'The presentation could not be updated'}

    async def visual_action(self, sid, canonical, project_id, display, command):
        action = command.action
        if action in {'return_to_browser', 'close_presentation'}:
            if display.mode == 'presentation':
                display.begin()
                try:
                    await self.capture(canonical, display, {})
                finally:
                    if display.changing:
                        display.unchanged()
                display.mode = 'browser'
            if action == 'close_presentation':
                display.deck = None
                display.slide_index = display.highlighted = 0
            return {'mode': display.mode, 'closed': action == 'close_presentation'}, display.latest.version
        deck, index, selected = display.deck, display.slide_index, display.highlighted
        validation_ms = 0
        if command.slides_json:
            if action == 'update_presentation' and deck is None:
                raise BrowserDenied('Create a presentation first')
            validation_start = time.perf_counter()
            deck = Deck.model_validate_json(command.slides_json)
            validation_ms = (time.perf_counter() - validation_start) * 1000
            async with asyncio.timeout(8), database_request():
                verify_evidence(deck, await self.visual_sources(sid, canonical, project_id, command.project_name, deck))
            index, selected = 0, 0
        if deck is None:
            raise BrowserDenied('Create a presentation first')
        if action == 'next_slide':
            index, selected = index + 1, 0
        elif action == 'previous_slide':
            index, selected = index - 1, 0
        if not 0 <= index < len(deck.slides):
            raise BrowserDenied('There is no slide in that direction')
        slide = deck.slides[index]
        if action == 'highlight_presentation_element':
            selected = command.element
            if selected > len(items(slide)):
                raise BrowserDenied('Choose an existing numbered element')
        started = time.perf_counter()
        display.begin()
        try:
            async with asyncio.timeout(28), self.render_slots:
                frame = await render_slide(slide_html(slide, index, len(deck.slides), selected))
            await self.sessions.voice_scope(self.store, self.repository, sid)
            version = 'visual:' + uuid4().hex
            display.deck, display.slide_index, display.highlighted = deck, index, selected
            display.mode = 'presentation'
            display.publish(version, frame, (time.perf_counter() - started) * 1000)
        finally:
            if display.changing:
                display.unchanged()
        return {'mode': display.mode, 'slide_index': index + 1, 'slide_count': len(deck.slides),
                'validation_ms': round(validation_ms, 2), 'slide': slide.model_dump(exclude={'evidence'})}, version

    async def visual_sources(self, sid, canonical, project_id, project_name, deck):
        required = {slide.source for slide in deck.slides if slide.basis == 'factual'}
        sources = {}
        if 'meeting' in required:
            group = await self.store.logical_group(str(sid))
            sources['meeting'] = '\n'.join([await context(self.store, row['id'], limit=6000)
                                             for row in group[-4:]])
        if 'browser' in required:
            browser = self.sessions.current(canonical)
            snapshot = await browser.snapshot()
            sources['browser'] = snapshot.title + '\n' + snapshot.semantic_text
        if 'project' in required:
            if project_name:
                project = resolve_named_project(await self.repository.search_projects(project_name)).get('project')
            else:
                project = await self.repository.project(project_id) if project_id else None
            if project:
                sources['project'] = project['name'] + '\n' + (project.get('description') or '')
        return sources

    async def capture(self, canonical, display, result):
        if result.get('closed') or result.get('tabs') == []:
            display.clear('closed')
            return
        started = time.perf_counter()
        try:
            browser = self.sessions.current(canonical)
            async with asyncio.timeout(8):
                frame = await browser.capture()
            if frame.revision != browser.revision:
                raise BrowserError('Viewport revision changed during capture')
            display.publish(browser.version, frame, (time.perf_counter() - started) * 1000)
        except (BrowserError, TimeoutError):
            display.clear('unavailable')

    async def action(self, sid, canonical, project_id, demo, command):
        action = command.action
        if action == 'open':
            if command.source == 'chat':
                browser, url = await self.sessions.open_chat(self.store, self.repository, sid, canonical,
                                                             project_id, command.url)
            else:
                browser = await self.sessions.open_voice(self.repository, canonical, project_id, demo,
                                                         command.project_name, command.resource_key or None, command.url)
                url = command.url or browser.scope.root
            return {'page': page_evidence(browser, await browser.navigate(url))}
        if action == 'close':
            await self.sessions.close_meeting(canonical)
            return {'closed': True}
        browser = self.sessions.current(canonical)
        if action in {'show_section', 'start_tour', 'next_section', 'resume_tour', 'pause_tour', 'finish_tour'}:
            return await self.focus_section(browser, command)
        if action == 'read':
            return {'page': page_evidence(browser, await browser.snapshot(), command.section)}
        if action == 'list_tabs':
            return {'version': browser.version, 'tabs': [asdict(tab) for tab in await browser.list_tabs()]}
        named_click = action == 'click' and bool(command.link_text) and not command.ref
        current_view = action in {'scroll', 'back'} or named_click
        if command.version != browser.version and (command.version or not current_view):
            return {'status': 'denied', 'code': 'stale_view', 'version': browser.version,
                    'error': 'The browser view changed. Read the current page or tabs before using a reference.'}
        if action in {'click', 'highlight', 'clear_highlight'} and not command.ref:
            if not named_click:
                return {'status': 'denied', 'code': 'missing_reference',
                        'error': 'Choose a current reference or name a visible link to click.'}
        if named_click:
            snapshot = await browser.click_named(command.link_text)
        elif action == 'click':
            snapshot = await browser.click(browser.revision, command.ref)
        elif action in {'highlight', 'clear_highlight'}:
            await browser.highlight(browser.revision, command.ref, clear=action == 'clear_highlight')
            snapshot = await browser.snapshot()
        elif action == 'scroll':
            await browser.scroll(command.direction, command.pixels)
            snapshot = await browser.snapshot()
        elif action == 'back':
            snapshot = await browser.back()
        elif action == 'navigate':
            snapshot = await browser.navigate(command.url)
        elif action == 'open_tab':
            snapshot = await browser.open_tab(command.url or browser.scope.root)
        elif action == 'select_tab':
            snapshot = await browser.select_tab(command.tab_index)
        else:  # close_tab
            tabs = await browser.close_tab(command.tab_index)
            return {'version': browser.version, 'tabs': [asdict(tab) for tab in tabs]}
        return {'page': page_evidence(browser, snapshot, command.section)}

    async def focus_section(self, browser, command):
        action = command.action
        tour = browser.tour
        if action == 'pause_tour':
            if tour:
                tour.paused = True
                tour.acknowledged_version = ''
            return {'status': 'ok', 'unchanged': True, 'paused': bool(tour)}
        if action == 'finish_tour':
            if (tour and tour.index + 1 == len(tour.sections)
                    and command.version == browser.version == tour.acknowledged_version):
                tour.finished = True
                return {'status': 'ok', 'unchanged': True, 'tour_complete': True}
            return {'status': 'denied', 'error': 'The final section is no longer current'}
        snapshot = await browser.snapshot()
        if action == 'start_tour':
            sections = tour_sections(snapshot, command.section)
            if not sections:
                return {'status': 'denied', 'error': 'No matching presentation heading was found'}
            tour = PageTour(snapshot.url, sections)
        elif action in {'next_section', 'resume_tour'}:
            if not tour or tour.url != snapshot.url:
                return {'status': 'denied', 'error': 'Open the page for the saved explanation first'}
            if tour.finished:
                return {'status': 'ok', 'unchanged': True, 'tour_complete': True}
            if action == 'next_section':
                if tour.paused or tour.acknowledged_version != browser.version or command.version != browser.version:
                    return {'status': 'denied', 'error': 'Resume the current section before advancing'}
                if tour.index + 1 == len(tour.sections):
                    return {'status': 'ok', 'unchanged': True, 'tour_complete': True}
                tour = PageTour(tour.url, tour.sections, tour.index + 1)
        target = command.section if action == 'show_section' else tour.sections[tour.index]
        headings = [item for item in snapshot.elements if item.role == 'heading'
                    and item.text.casefold() == target.casefold()]
        if not headings:
            return {'status': 'denied', 'error': 'The requested heading is absent from the inspected page'}
        if len(headings) > 1:
            return {'status': 'denied', 'error': 'Several headings have this name. Specify a different heading.'}
        heading = headings[0]
        latest = await browser.focus_heading(snapshot.revision, heading.ref)
        result = {'page': page_evidence(browser, latest, target),
                  'viewport': {'heading': heading.text, 'version': browser.version,
                               'evidence_scope': 'heading_visible_only'}}
        if action != 'show_section':
            tour.paused = True
            tour.acknowledged_version = ''
            browser.tour = tour
            result['tour'] = {'section': target, 'index': tour.index + 1,
                              'count': len(tour.sections), 'paused': True}
        return result

    async def cancel(self, sid, request_id):
        key = (sid, request_id)
        self.cancelled[key] = time.monotonic() + 60
        self.cancelled.move_to_end(key)
        while len(self.cancelled) > 256:
            self.cancelled.popitem(last=False)
        if task := self.pending.get(key):
            if not task.done() and not task.cancelling():
                task.cancel()
        return {'status': 'cancelled'}

    async def close(self):
        self.closed = True
        tasks = tuple(self.pending.values())
        for task in tasks:
            if not task.done() and not task.cancelling():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


    async def end_session(self, sid):
        tasks = [task for (owner, _), task in self.pending.items() if owner == sid]
        for task in tasks:
            if not task.done() and not task.cancelling():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if sid in self.sessions.demos:
            self.sessions.demos.pop(sid, None)
            await self.sessions.close_meeting(sid)


def register_browser_voice_routes(app, authorized):
    router = APIRouter(prefix='/api/meetings/{sid}/browser', dependencies=[Depends(authorized)])

    @router.post('/{request_id}')
    async def browser_command(sid: UUID, request_id: UUID, body: BrowserCommand | VisualCommand, request: Request):
        controller = app.state.browser_voice

        async def cancel_if_disconnected():
            while True:
                if (await request.receive())['type'] == 'http.disconnect':
                    await controller.cancel(sid, request_id)
                    return

        watcher = asyncio.create_task(cancel_if_disconnected(), name='browser-voice-disconnect')
        try:
            return await controller.execute(sid, request_id, body)
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)

    @router.delete('/{request_id}')
    async def cancel_browser_command(sid: UUID, request_id: UUID):
        return await app.state.browser_voice.cancel(sid, request_id)

    app.include_router(router)
