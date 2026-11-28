"""Serialize transport replacement while keeping the logical meeting intact."""
import asyncio
import logging
import time
from uuid import UUID, uuid4

import httpx
from fastapi import HTTPException

from app.meeting.chat.models import ADMITTED, ENDED
from app.storage.history import ArchiveConflict

log = logging.getLogger(__name__)
DEPARTURE_SECONDS = 30
ADMISSION_SECONDS = 60
VOICE_CLOSE_SECONDS = 12
POLL_SECONDS = 0.75
DEPARTED = {'call_ended', 'done'}
NO_CREATE_RETRY = {'starting', 'creating_bot', 'join_unconfirmed'}


def participating(status):
    return status in ADMITTED


def provider_status(bot):
    changes = bot.get('status_changes') or []
    if changes and all(change.get('created_at') for change in changes):
        changes = sorted(changes, key=lambda change: change['created_at'])
    codes = [item['code'] for item in changes if item.get('code') and not item['code'].startswith('breakout_room_')]
    if any(code in DEPARTED for code in codes):
        return 'call_ended'
    if not codes:
        return None
    if codes[-1] == 'fatal' and any(map(participating, codes)):
        return 'departure_unconfirmed'
    return codes[-1]


async def poll_bot(recall, bot_id, until, budget, observe=None):
    """A leave response only acknowledges the request. Read the bot's lifecycle."""
    async with asyncio.timeout(budget):
        while True:
            try:
                status = provider_status(await recall.status(bot_id))
            except (httpx.HTTPError, TimeoutError):
                status = None
            if status:
                if observe:
                    await observe(status)
                if until(status):
                    return status
            await asyncio.sleep(POLL_SECONDS)


class SequentialMeetings:
    def __init__(self, app, dispatch):
        self.app, self.dispatch = app, dispatch
        self.active = {}
        self.closed = False

    @property
    def store(self):
        return self.app.state.store

    def owns(self, sid):
        return any(sid in (source, target) for source, target, _, _ in self.active.values())

    async def begin(self, source, target):
        sid = source['id']
        invite = await self.store.invitation(sid)
        if self.closed or not invite or not invite['canonical_id']:
            raise HTTPException(409, 'Use a meeting started with sequential persona switching')
        canonical = invite['canonical_id']
        if source['persona'] == target or (not source['persona'] and target == 'khaled'):
            raise HTTPException(409, 'This persona is already active')
        if invite['replacement_id']:
            current = await self.store.get(invite['replacement_id'])
            if current and current['persona'] == target:
                result = self.accepted(current['id'], canonical, target)
                if self.owns(current['id']):
                    return result
                if source['status'] in ENDED and participating(current['status']):
                    return dict(result, state='active', departed=True, joined=True)
            raise HTTPException(409, 'A handoff already exists for this bot session')
        if canonical in self.active or not participating(source['status']) or not source['bot_id']:
            raise HTTPException(409, 'Wait for the current persona to join before switching')
        remaining = source['expires'] - time.time()
        if remaining <= 0:
            raise HTTPException(409, 'This meeting has expired')
        try:
            candidate = await self.store.create(str(uuid4()), 'meeting', remaining,
                persona=target, meeting_url=invite['url'], replaces=sid, managed=True, switching=True,
                meeting_goal=await self.store.meeting_goal(sid))
        except ArchiveConflict as exc:
            raise HTTPException(409, str(exc)) from None
        self.start(canonical, source, candidate, invite['url'])
        return self.accepted(candidate['id'], canonical, target)

    @staticmethod
    def accepted(sid, canonical, target):
        return {'state': 'switching', 'replacement_id': sid, 'meeting_id': canonical,
                'persona': target, 'departed': False, 'joined': False}

    def start(self, canonical, source, candidate, url):
        cancel = asyncio.Event()
        task = asyncio.create_task(self.replace(source, candidate, url, cancel), name='sequential-persona-switch')
        self.active[canonical] = (source['id'] if source else None, candidate['id'], cancel, task)
        task.add_done_callback(lambda _: self.active.pop(canonical, None))

    async def recover(self, source, target):
        sid = source['id']
        invite = await self.store.invitation(sid)
        if (self.closed or source['status'] != 'failed' or not invite or not invite['canonical_id']
                or invite['replacement_id'] or invite['canonical_id'] in self.active):
            raise HTTPException(409, 'This meeting has no safely recoverable failed switch')
        if not await self.store.rows("SELECT 1 FROM memory WHERE meeting_id=? AND kind='switch_failure'", (sid,)):
            raise HTTPException(409, 'This session is not a failed persona switch')
        lifetime = source['expires'] - time.time()
        if lifetime <= 0:
            raise HTTPException(409, 'This logical meeting has expired')
        try:
            candidate = await self.store.create(str(uuid4()), 'meeting', lifetime, persona=target,
                meeting_url=invite['url'], replaces=sid, managed=True, meeting_goal=await self.store.meeting_goal(sid))
        except ArchiveConflict as exc:
            raise HTTPException(409, str(exc)) from None
        self.start(invite['canonical_id'], None, candidate, invite['url'])
        return self.accepted(candidate['id'], invite['canonical_id'], target)

    async def stop_share(self, sid):
        shares = self.app.state.recall_shares
        if shares is None:
            return
        # Invalidate viewer credentials immediately. Await the selective DELETE.
        for canonical, share in tuple(shares.shares.items()):
            if str(share.sid) == sid:
                await shares.stop(share)
                if share.possible:
                    raise HTTPException(409, 'Screen-sharing shutdown is unconfirmed. The bot has not been replaced.')
                shares.shares.pop(canonical, None)

    async def depart(self, session, *, switching=False, confirmed=False):
        sid, bot = session['id'], session.get('bot_id')
        state = self.app.state
        if session['status'] in ENDED:
            return
        if session['status'] == 'join_unconfirmed' or (not bot and session['status'] == 'creating_bot'):
            raise HTTPException(409, 'Bot creation is unconfirmed. Check Recall before retrying.')
        transport = UUID(sid)
        shares = state.recall_shares
        if shares is not None:
            shares.ending.add(transport)
        try:
            await self.store.update(sid, 'switch_departing')
            state.vision.cancel_session(sid)
            state.screens.invalidate(sid)
            await state.chat.quiesce(sid)
            if state.browser_voice is not None:
                await state.browser_voice.end_session(transport)
            try:
                await self.stop_share(sid)
            except HTTPException:
                if switching and not confirmed:
                    await self.store.update(sid, session['status'])
                    raise
                # An explicit meeting end still needs to remove the bot.
        finally:
            if shares is not None:
                shares.ending.discard(transport)
        if bot and not confirmed:
            try:
                async with asyncio.timeout(DEPARTURE_SECONDS):
                    try:
                        await state.recall.leave(bot)
                    except (httpx.HTTPError, TimeoutError):
                        pass
                    await poll_bot(state.recall, bot, lambda s: s in {'call_ended', 'fatal'}, DEPARTURE_SECONDS)
            except TimeoutError:
                await self.store.update(sid, 'departure_unconfirmed')
                raise HTTPException(409, 'Recall has not confirmed departure. No replacement was requested.') from None
        departed_at = time.time()
        if bot:
            departed_at = await self.store.mark_departed(sid, departed_at)
        try:
            async with asyncio.timeout(VOICE_CLOSE_SECONDS):
                await state.lk.cleanup(sid)
                # A departing worker acknowledges through a separate HTTP request and SQLite transaction.
                while await self.store.rows("SELECT 1 FROM memory WHERE meeting_id=? AND kind='voice_lease'", (sid,)):  # noqa: ASYNC110
                    await asyncio.sleep(POLL_SECONDS)
        except Exception as error:
            await self.store.update(sid, 'voice_shutdown_unconfirmed')
            raise HTTPException(409, 'Outgoing voice shutdown is unconfirmed. No replacement was requested.') from error
        await self.store.update(sid, 'left')
        if state.presentations is not None:
            state.presentations.disconnect_session(UUID(sid))
        if state.recall_shares is not None:
            for canonical, share in tuple(state.recall_shares.shares.items()):
                if str(share.sid) == sid:
                    state.recall_shares.shares.pop(canonical, None)
        if not switching:
            await self.close_browser(sid)
        return departed_at

    async def close_browser(self, sid):
        state = self.app.state
        if state.browser_sessions is None:
            return
        invite = await self.store.invitation(sid)
        archive = await self.store.archive_info(sid)
        canonical = UUID((invite or {}).get('canonical_id') or (archive or {}).get('id') or sid)
        await state.browser_sessions.close_meeting(canonical)
        if state.presentations is not None:
            display = state.presentations.channels.pop(canonical, None)
            if display:
                display.end()

    async def replace(self, source, candidate, url, cancel):
        sid = candidate['id']
        phase = 'outgoing'
        try:
            gap_started = await self.depart(source, switching=True) if source else None
            if not gap_started:
                for prior in reversed(await self.store.logical_group(sid)):
                    if prior['id'] == sid:
                        continue
                    rows = await self.store.rows("""SELECT kind,text FROM memory WHERE meeting_id=?
                        AND kind IN ('switch_gap_start','switch_gap_end','provider_departed_at')""", (prior['id'],))
                    bounds = {row['kind']: float(row['text']) for row in rows}
                    gap_started = (bounds.get('switch_gap_start') if 'switch_gap_end' not in bounds else None)
                    if gap_started := gap_started or bounds.get('provider_departed_at'):
                        break
            if gap_started:
                await self.store.execute("INSERT INTO memory VALUES (?,'switch_gap_start',?)", (sid, str(gap_started)))
            if cancel.is_set() or self.closed:
                await self.store.update(sid, 'failed')
                return
            phase = 'create'
            result = await self.dispatch(candidate, url)
            phase = 'admission'

            async def observe(status):
                if cancel.is_set() or self.closed:
                    raise InterruptedError
                if status not in ENDED:
                    await self.store.update(sid, status)

            status = await poll_bot(self.app.state.recall, result['bot_id'],
                lambda value: participating(value) or value in {'call_ended', 'fatal', 'departure_unconfirmed'},
                ADMISSION_SECONDS, observe)
            if not participating(status):
                if status in ENDED:
                    await self.depart(await self.store.get(sid), switching=True, confirmed=True)
                raise HTTPException(409, 'Replacement did not join the meeting')
            gap_ended = max(time.time(), gap_started or 0)
            await self.store.execute("INSERT INTO memory VALUES (?,'switch_gap_end',?)", (sid, str(gap_ended)))
            if gap_started:
                await self.store.archive_event(sid, 'decision', 'handoff-gap:' + sid,
                    {'event': 'capture_gap', 'reason': 'sequential_persona_switch',
                     'started_at': gap_started, 'ended_at': gap_ended,
                     'duration_seconds': gap_ended - gap_started})
            phase = 'voice'
            await self.app.state.lk.ensure(await self.store.get(sid))
        except asyncio.CancelledError:
            # Reservation survives a shutdown or an ambiguous provider mutation.
            raise
        except Exception as exc:
            current = await self.store.get(sid)
            if current and current['bot_id'] and current['status'] not in ENDED and phase in {'admission', 'voice'}:
                try:
                    if current['status'] not in {'departure_unconfirmed', 'voice_shutdown_unconfirmed'}:
                        await self.depart(current, switching=True)
                except HTTPException:
                    pass  # Unresolved provider/voice state must hold the room reservation.
                current = await self.store.get(sid)
            if current and (current['status'] in ENDED or current['status'] == 'switch_pending'):
                await self.store.update(sid, 'failed')
            reason = exc.detail if isinstance(exc, HTTPException) else (
                'The meeting was ended during the switch.' if isinstance(exc, InterruptedError) else
                'The replacement was not admitted before the timeout.' if phase == 'admission' else
                'The replacement voice could not initialize.' if phase == 'voice' else 'The switch could not complete.')
            await self.store.execute("INSERT OR IGNORE INTO memory VALUES (?,'switch_failure',?)", (sid, reason))
            log.warning('persona_switch_failed', extra={'session_id': sid, 'error_type': type(exc).__name__})

    async def end(self, sid):
        while True:
            async with self.app.state.meeting_changes:
                invite = await self.store.invitation(sid)
                operation = self.active.get(invite['canonical_id']) if invite else None
                if operation is None:
                    group = await self.store.logical_group(sid)
                    for row in reversed(group):
                        if row['status'] not in ENDED:
                            await self.depart(row)
                        await self.store.execute("DELETE FROM memory WHERE meeting_id=? AND kind='switch_failure'", (row['id'],))
                    await self.close_browser(sid)
                    return
                operation[2].set()
            await asyncio.shield(operation[3])

    async def close(self):
        self.closed = True
        tasks = [operation[3] for operation in self.active.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
