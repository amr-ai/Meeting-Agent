"""Bounded visual content and a trusted HTML template rendered to the existing PNG format."""
import asyncio
import math
import os
import re
import shutil
import signal
import struct
import subprocess
import unicodedata
from html import escape
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.browser.sandbox import BrowserError
from app.browser.session import BrowserFrame
from app.config.settings import ROOT

Label = Annotated[str, StringConstraints(min_length=1, max_length=72)]
Copy = Annotated[str, StringConstraints(min_length=1, max_length=240)]
Kind = Literal['summary', 'architecture', 'table', 'chart', 'code', 'timeline', 'flowchart']
MARKUP = re.compile(r'<\s*/?\s*[a-z!][^>]*>|javascript\s*:', re.I)
NUMBER = re.compile(r'(?<![\w.])-?\d+(?:\.\d+)?(?![\w.])')


class VisualModel(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, str_strip_whitespace=True)


class Edge(VisualModel):
    source: int = Field(ge=1, le=6)
    target: int = Field(ge=1, le=6)
    label: Annotated[str, StringConstraints(max_length=32)] = ''


class Slide(VisualModel):
    kind: Kind
    title: Label
    subtitle: Annotated[str, StringConstraints(max_length=140)] = ''
    basis: Literal['factual', 'proposal', 'illustration']
    source: Literal['meeting', 'browser', 'project'] | None = None
    evidence: Annotated[str, StringConstraints(max_length=1600)] = ''
    bullets: list[Copy] = Field(default_factory=list, max_length=5)
    nodes: list[Label] = Field(default_factory=list, max_length=6)
    edges: list[Edge] = Field(default_factory=list, max_length=8)
    columns: list[Label] = Field(default_factory=list, max_length=4)
    rows: list[list[Label]] = Field(default_factory=list, max_length=6)
    labels: list[Label] = Field(default_factory=list, max_length=6)
    values: list[float] = Field(default_factory=list, max_length=6)
    code: Annotated[str, StringConstraints(max_length=1000)] = ''
    milestones: list[Label] = Field(default_factory=list, max_length=6)

    @model_validator(mode='after')
    def content_matches_kind(self):
        expected = {
            'summary': {'bullets'}, 'architecture': {'nodes', 'edges'},
            'flowchart': {'nodes', 'edges'}, 'table': {'columns', 'rows'},
            'chart': {'labels', 'values'}, 'code': {'code'}, 'timeline': {'milestones'},
        }[self.kind]
        fields = {'bullets', 'nodes', 'edges', 'columns', 'rows', 'labels', 'values', 'code', 'milestones'}
        if {field for field in fields if getattr(self, field)} != expected:
            raise ValueError('Supply only the content fields for this visual type')
        if self.basis == 'factual' and not (self.source and self.evidence):
            raise ValueError('A factual visual requires a source and a verbatim evidence excerpt')
        if self.basis != 'factual' and (self.source or self.evidence):
            raise ValueError('Use the source and evidence fields only for factual visuals')
        if self.edges:
            pairs = [(edge.source, edge.target) for edge in self.edges]
            if (len(set(pairs)) != len(pairs)
                    or any(a == b or max(a, b) > len(self.nodes) for a, b in pairs)):
                raise ValueError('Use distinct edges between valid numbered nodes')
        if any(len(row) != len(self.columns) for row in self.rows):
            raise ValueError('Each row must match the number of columns')
        if self.values and (self.basis != 'factual' or len(self.labels) != len(self.values)
                or any(not math.isfinite(v) or abs(v) > 1e12 for v in self.values)):
            raise ValueError('Charts require matched labels and finite values grounded in factual evidence')
        if self.code and (len(self.code.splitlines()) > 15 or any(len(line) > 100 for line in self.code.splitlines())):
            raise ValueError('Use at most 15 code lines of at most 100 characters each')
        for field, value in self.model_dump().items():
            if field != 'code' and MARKUP.search(str(value)):
                raise ValueError('Use plain text without markup')
        return self


class Deck(VisualModel):
    slides: list[Slide] = Field(min_length=1, max_length=5)


class VisualCommand(VisualModel):
    action: Literal['create_presentation', 'update_presentation', 'show_presentation',
                    'next_slide', 'previous_slide', 'highlight_presentation_element',
                    'return_to_browser', 'close_presentation']
    slides_json: str = Field(default='', max_length=18000)
    project_name: Annotated[str, StringConstraints(max_length=160)] = ''
    element: int = Field(default=0, ge=0, le=6)

    @model_validator(mode='after')
    def arguments_match_action(self):
        if bool(self.slides_json) != (self.action in {'create_presentation', 'update_presentation'}):
            raise ValueError('Supply a deck only when creating or updating a presentation')
        if self.element and self.action != 'highlight_presentation_element':
            raise ValueError('Supply an element only when highlighting')
        if self.project_name and not self.slides_json:
            raise ValueError('Specify a project only when creating or updating a presentation')
        return self


def normalized(value):
    return ' '.join(unicodedata.normalize('NFKC', value).split())


class VisualEvidenceError(BrowserError):
    """A factual slide needs a corrected source or excerpt."""


def verify_evidence(deck, sources):
    for slide in deck.slides:
        if slide.basis != 'factual':
            continue
        evidence = normalized(slide.evidence)
        if len(evidence) < 8 or evidence not in normalized(sources.get(slide.source, '')):
            raise VisualEvidenceError('The cited text was not found in the selected meeting, browser, or project source')
        if slide.kind == 'chart':
            for label, value in zip(slide.labels, slide.values, strict=True):
                # Keep each quoted numeric value adjacent to its own label.
                pattern = rf'(?<!\w){re.escape(normalized(label))}\s*[:=]\s*({NUMBER.pattern})'
                match = re.search(pattern, evidence, flags=re.I)
                if not match or float(match[1]) != value:
                    raise VisualEvidenceError('Chart evidence must include each exact label and value as label: number')


def items(slide):
    return slide.bullets or slide.nodes or slide.rows or slide.labels or slide.milestones or [slide.code]


def slide_html(slide, index, total, selected):
    esc = escape
    title_direction = next((unicodedata.bidirectional(char) for char in slide.title
                            if unicodedata.bidirectional(char) in {'R', 'AL', 'L'}), 'L')

    def direction(text):
        return 'rtl' if title_direction in {'R', 'AL'} and any(
            unicodedata.bidirectional(char) in {'R', 'AL'} for char in text) else 'auto'

    def item(text, n, extra='', first=''):
        return (f'<div class="item{(" selected" if n == selected else "")}" {extra}>'
                f'<b class="number">{n:02d}</b>{first}<span dir="{direction(text)}">{esc(text)}</span></div>')

    if slide.nodes:
        positions = ((188, 60), (565, 60), (942, 60), (188, 178), (565, 178), (942, 178))
        arrows = []
        for edge in slide.edges:
            ax, ay = positions[edge.source - 1]
            bx, by = positions[edge.target - 1]
            d = math.hypot(bx - ax, by - ay)
            ux, uy = (bx - ax) / d, (by - ay) / d
            offset = min(145 / abs(ux) if ux else 1e4, 35 / abs(uy) if uy else 1e4)
            arrows.append(f'<line x1="{ax+ux*offset:.0f}" y1="{ay+uy*offset:.0f}" '
                          f'x2="{bx-ux*offset:.0f}" y2="{by-uy*offset:.0f}" marker-end="url(#arrow)"/>')
        body = ('<div class="diagram"><svg viewBox="0 0 1130 240"><defs>'
                '<marker id="arrow" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto">'
                '<path d="M0 0 L8 4 L0 8Z" fill="#4473ca"/></marker></defs>' + ''.join(arrows) + '</svg>')
        body += ''.join(item(node, n, f'style="left:{x-145}px;top:{y-35}px"')
                        for n, (node, (x, y)) in enumerate(zip(slide.nodes, positions), 1))
        body += '</div><div class="edges">' + ''.join(
            f'<span dir="auto">{edge.source} → {edge.target} {esc(edge.label)}</span>' for edge in slide.edges
        ) + '</div>'
    elif slide.columns:
        body = '<table><thead><tr>' + ''.join(f'<th dir="{direction(c)}">{esc(c)}</th>' for c in slide.columns)
        body += '</tr></thead><tbody>' + ''.join(
            ('<tr class="selected">' if n == selected else '<tr>')
            + ''.join(f'<td dir="{direction(c)}">{esc(c)}</td>' for c in row) + '</tr>'
            for n, row in enumerate(slide.rows, 1)) + '</tbody></table>'
    elif slide.values:
        scale = max(map(abs, slide.values)) or 1
        bars = []
        for n, (label, value) in enumerate(zip(slide.labels, slide.values), 1):
            width = abs(value) / scale * 50
            left = 50 - width if value < 0 else 50
            graphic = f'<div class="scale"><i style="left:{left:.1f}%;width:{width:.1f}%"></i></div>'
            bars.append(item(f'{label} · {value:g}', n, first=graphic))
        body = ''.join(bars)
    elif slide.code:
        tokens = re.split(r'(\b(?:def|return|async|await|const|function|class|if|else|import|from|for|in|SELECT|FROM)\b)',
                          slide.code)
        body = '<pre class="' + ('selected' if selected else '') + '">' + ''.join(
            f'<strong>{esc(token)}</strong>' if n % 2 else esc(token) for n, token in enumerate(tokens)) + '</pre>'
    else:
        body = ''.join(item(text, n) for n, text in enumerate(slide.bullets or slide.milestones, 1))
    css = (ROOT / 'app/browser/visual.css').read_text(encoding='utf-8')
    badge = {'factual': 'Source cited', 'proposal': 'Proposal · مقترح',
             'illustration': 'Illustration · مثال توضيحي'}[slide.basis]
    return ('''<!doctype html><html><head><meta charset="utf-8"><meta http-equiv="Content-Security-Policy"
content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'">'''
            f'<style>{css}</style></head><body><main><header><span>{badge}</span><span>{index+1:02d} / {total:02d}</span></header>'
            f'<h1 dir="auto">{esc(slide.title)}</h1><p class="subtitle" dir="auto">{esc(slide.subtitle)}</p>'
            f'<section>{body}</section></main></body></html>')


async def render_slide(html):
    node = shutil.which('node')
    if not node:
        raise BrowserError('Install the locked local browser tooling to render presentations')
    keys = {'PATH', 'SYSTEMROOT', 'WINDIR', 'SYSTEMDRIVE', 'TEMP', 'TMP', 'HOME', 'USERPROFILE',
            'LOCALAPPDATA', 'APPDATA', 'PLAYWRIGHT_BROWSERS_PATH', 'XDG_CACHE_HOME'}
    env = {key: value for key, value in os.environ.items() if key.upper() in keys}
    process = await asyncio.create_subprocess_exec(
        node, str(ROOT / 'app/browser/render_visual.cjs'), cwd=ROOT, env=env,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        **({'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {'start_new_session': True}))
    try:
        async with asyncio.timeout(25):
            png, error = await process.communicate(html.encode())
    finally:
        await stop_renderer(process)
    if process.returncode or len(png) < 24 or len(png) > 4 * 1024 * 1024 or (
            png[:8] != b'\x89PNG\r\n\x1a\n' or struct.unpack('>II', png[16:24]) != (1280, 720)):
        if error.strip() == b'overflow':
            raise BrowserError('The visual does not fit. Shorten the text or split it into slides.')
        raise BrowserError('The local presentation renderer is unavailable')
    return BrowserFrame(0, 'image/png', 1280, 720, png)


async def stop_renderer(process):
    if process.returncode is not None:
        return
    if os.name == 'nt':
        # Windows child Chromium processes must leave with their temporary renderer.
        killer = await asyncio.create_subprocess_exec(
            'taskkill', '/PID', str(process.pid), '/T', '/F', creationflags=subprocess.CREATE_NO_WINDOW,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        await killer.wait()
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    if process.returncode is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass
    await process.wait()
