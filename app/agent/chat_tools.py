import asyncio
import hashlib
import re
import time
from typing import Literal

import httpx
from livekit.agents import RunContext, function_tool
from livekit.agents.llm import ToolFlag, ToolResult

from app.agent.gating import normalize


class VoiceChatTools:
    """Only registered in meeting mode; no changes to local voice tools or audio."""
    def __init__(self, agent):
        self.agent = agent
        self.intent = None
        self.input_id = None
        self.scheduled = set()
        self.dispatches = set()
        self.functions = [self.read_meeting_chat, self.search_meeting_chat,
                          self.send_meeting_chat, self.get_chat_context, self.background_chat_tasks]

    def observe(self, event):
        if not event.transcript.strip():
            return
        self.intent = (normalize(event.transcript), self.agent.gate.epoch, time.monotonic())
        self.input_id = getattr(event, 'item_id', None) or getattr(getattr(self.agent, 'telemetry', None), 'turn', 'unknown-input')
        if getattr(event, 'is_final', False) and self.agent.gate.tools_allowed():
            parsed = self.research_request()
            key = self.research_key()
            if parsed and key not in self.scheduled:
                self.scheduled.add(key)
                self.agent.gate.commit_turn()
                epoch = self.agent.gate.epoch
                task = asyncio.create_task(self.dispatch_research(parsed, key, epoch))
                self.dispatches.add(task)
                task.add_done_callback(self.dispatches.discard)

    def research_key(self):
        return 'voice-research:' + hashlib.sha256(str(self.input_id).encode()).hexdigest()[:40]

    def research_request(self):
        if not self.research_to_chat_requested():
            return None
        text = self.intent[0]
        match = re.search(r'(?:ابحث(?:لي)?|تبحث(?:لي)?|دور|تدور|search|research|find|look up)\s*(?:عن|على|لي|for)?\s*(.+?)\s*(?:و(?:اكتب|تكتب|ابعت|تبعت|حط)|and\s+(?:send|write|post|put))', text)
        if not match:
            return None
        query = match[1].strip(' ,.!?،؟')[:500]
        generic = {'اخر', 'احدث', 'ورقة', 'ورقه', 'بحثية', 'بحثيه', 'بحث', 'the', 'latest', 'paper', 'research', 'study'}
        if not ({word for word in query.split() if len(word) > 1} - generic):
            return None
        return {'query': query, 'message': 'Post a concise verified answer with a source link.'}

    async def dispatch_research(self, arguments, key, epoch):
        # The completed addressed utterance already authorized this queued action.
        # A new conversation turn must not cancel it or replace its captured intent.
        try:
            response = await self.agent.http.post(
                self.agent.settings.api_base_url.rstrip('/') + f'/api/meetings/{self.agent.sid}/chat/tools',
                headers={'Authorization': 'Bearer ' + self.agent.settings.admin_api_key.get_secret_value()},
                json={'operation': 'research_and_send_meeting_chat', **arguments, 'idempotency_key': key}, timeout=25)
            response.raise_for_status()
            result = response.json()
            link = getattr(self.agent, 'meeting_link', None)
            if link:
                text = ('Research-to-chat queued; voice remains available.' if result.get('job_id') else
                        'Research-to-chat could not be queued; delivery was not confirmed.')
                link.record('research-queued-' + key, 'control', text)
        except asyncio.CancelledError:
            raise
        except Exception:
            self.agent.telemetry.emit('research_dispatch_failed')

    async def close(self):
        for task in self.dispatches:
            task.cancel()
        await asyncio.gather(*self.dispatches, return_exceptions=True)

    def explicit_send(self):
        if not self.intent:
            return False
        text, epoch, observed = self.intent
        if epoch != self.agent.gate.epoch or time.monotonic() - observed >= 45:
            return False
        if not re.search(r'شات|chat', text):
            return False
        text = self.agent.gate.pattern.sub('', text, count=1).strip(' ,.!?،؟')
        text = re.sub(r'^يا\s+', '', text)
        text = re.sub(r'^(?:في (?:ال)?شات|in (?:the )?chat)[\s,:،]+', '', text)
        # Ignore quoted text when deciding whether the caller requested an action.
        text = re.sub(r'["“«].*?["”»]', '', text)
        prefix = r'^(?:(?:please|can you|could you|ممكن|لو سمحت|عايزك|عاوزك)\s+){0,3}'
        direct = re.match(prefix + r'(?:ابعت|ابعث|اكتب|ارسل|تبعت|تكتب|ترسل|انشر|send|post|write)\b', text)
        compound = (re.match(prefix + r'(?:ابحث|ابحثلي|تبحث|تبحثلي|دور|تدور|search|research|find|look up)', text)
                    and re.search(r'(?:و(?:اكتب|تكتب|ابعت|تبعت|حط)|and\s+(?:send|write|post|put))', text))
        return bool(direct or compound)

    def research_to_chat_requested(self):
        return self.explicit_send() and bool(re.search(
            r'ابحث|تبحث|دور|تدور|search|research|look up|find', self.intent[0]))

    def finish(self, epoch, result):
        turns = getattr(self.agent, 'turns', None)
        if turns:
            turns.tool_completed(epoch)
        else:
            self.agent.gate.rearm_tool_reply(epoch)
        return result


    async def call(self, operation, arguments, *, native_tool=True, request_key=None, context=None):
        agent = self.agent
        if not agent.gate.tools_allowed():
            return {'error': 'No addressed voice turn is authorized'}
        if operation == 'send_meeting_chat':
            parsed = self.research_request()
            if parsed:
                operation, arguments = 'research_and_send_meeting_chat', parsed
        epoch = agent.gate.epoch
        turns = getattr(agent, 'turns', None)
        if context is None and native_tool and turns:
            turns.tool_started()
        elif context is None:
            agent.gate.commit_turn()
        finish = (lambda result: self.finish(epoch, result)) if native_tool else (lambda result: result)
        if operation in {'send_meeting_chat', 'research_and_send_meeting_chat'}:
            if not self.explicit_send():
                return finish({'error': 'The spoken transcript did not establish a send-to-chat request. Ask a brief clarification; nothing was sent.'})
            if re.search(r'(?i)\b(private|privately|dm)\b|خاص', self.intent[0]):
                return finish({'error': 'Google Meet supports public chat to everyone only; no private message was sent'})
            digest = hashlib.sha256((operation + ':' + arguments.get('query', '') + ':' + arguments.get('message', '')).encode()).hexdigest()[:32]
            if operation == 'research_and_send_meeting_chat':
                parsed = self.research_request()
                if parsed:
                    arguments = parsed
                arguments['idempotency_key'] = request_key or self.research_key()
            else:
                arguments['idempotency_key'] = 'voice:' + agent.telemetry.turn + ':' + digest
        if context is not None:
            async def request():
                try:
                    response = await agent.http.post(
                        agent.settings.api_base_url.rstrip('/') + f'/api/meetings/{agent.sid}/chat/tools',
                        headers={'Authorization': 'Bearer ' + agent.settings.admin_api_key.get_secret_value()},
                        json={'operation': operation, **arguments}, timeout=25)
                    response.raise_for_status()
                    result = response.json()
                    if operation == 'research_and_send_meeting_chat' and result.get('job_id'):
                        return ToolResult(result, reply_required=False)
                    return result
                except httpx.HTTPError:
                    return {'error': 'Chat operation unavailable or outcome unknown; do not assume delivery or resend'}
            reading = operation in {'read_meeting_chat', 'search_meeting_chat', 'get_chat_context'}
            progress = ('Retrieving the requested meeting chat in the background.' if reading else
                        'Preparing the requested chat operation independently. Briefly acknowledge; '
                        'the caller may discuss another topic while it runs. Do not claim delivery yet.')
            return await agent.parallel.run(context, operation, progress, request, silent=reading)
        epoch = agent.gate.epoch
        task = asyncio.current_task()
        agent.pending_tools.add(task)
        start = time.monotonic()
        agent.telemetry.emit('chat_tool_http_started', operation=operation)
        try:
            response = await agent.http.post(
                agent.settings.api_base_url.rstrip('/') + f'/api/meetings/{agent.sid}/chat/tools',
                headers={'Authorization': 'Bearer ' + agent.settings.admin_api_key.get_secret_value()},
                json={'operation': operation, **arguments}, timeout=25)
            response.raise_for_status()
            agent.telemetry.emit('chat_tool_http_completed', operation=operation,
                                 duration_ms=(time.monotonic() - start) * 1000)
            if epoch != agent.gate.epoch or not agent.gate.tools_allowed():
                raise asyncio.CancelledError('Chat tool superseded by stop/new speech')
            return finish(response.json())
        except httpx.HTTPError:
            return finish({'error': 'Chat operation unavailable or outcome unknown; do not claim delivery or automatically resend'})
        finally:
            agent.pending_tools.discard(task)

    @function_tool(flags=ToolFlag.CANCELLABLE, on_duplicate='reject', duplicate_scope='name_and_args')
    async def read_meeting_chat(self, context: RunContext, limit: int = 5) -> dict:
        """Read recent written meeting messages only when asked; return their actual authors."""
        return await self.call('read_meeting_chat', {'limit': min(max(limit, 1), 20)}, context=context)

    @function_tool(flags=ToolFlag.CANCELLABLE, on_duplicate='reject', duplicate_scope='name_and_args')
    async def search_meeting_chat(self, context: RunContext, query: str, participant: str = '',
                                  since: float | None = None, until: float | None = None) -> dict:
        """Find written meeting messages or links by text, participant name/ID, and optional Unix times."""
        args = {'query': query[:500], 'participant': participant[:200], 'limit': 10}
        if since is not None:
            args['since'] = since
        if until is not None:
            args['until'] = until
        return await self.call('search_meeting_chat', args, context=context)

    @function_tool(flags=ToolFlag.CANCELLABLE, on_duplicate='reject', duplicate_scope='name_and_args')
    async def get_chat_context(self, context: RunContext, query: str = '') -> dict:
        """Retrieve relevant written chat on demand. For both speech and chat use meeting_context."""
        return await self.call('get_chat_context', {'query': query[:500], 'limit': 10}, context=context)

    @function_tool
    async def send_meeting_chat(self, context: RunContext, message: str = '', research_query: str = '') -> dict:
        """Send public Meet chat after an explicit spoken request. If asked to SEARCH/RESEARCH
        and POST the result, set research_query to the public search query and message to
        the desired format. This queues background research immediately; briefly say it
        is being prepared, then keep listening. Do not first call web_search for that case.
        Without research_query, message is the text to send. Never read it aloud unless asked.
        Unknown delivery is not success and must not be automatically repeated."""
        if research_query.strip():
            return await self.call('research_and_send_meeting_chat', {'query': research_query[:500], 'message': message[:1500]}, context=context)
        return await self.call('send_meeting_chat', {'message': message}, context=context)


    @function_tool
    async def background_chat_tasks(self, context: RunContext,
                                    action: Literal['status', 'cancel'] = 'status', task_id: str = 'latest') -> dict:
        """Check queued research-to-chat tasks, or cancel one only on an explicit spoken
        cancellation request. Default latest means the latest active task in this meeting.
        A sent/in-flight message cannot be recalled; never claim cancellation in that case."""
        if not self.agent.gate.tools_allowed():
            return {'error': 'No addressed operation is authorized'}
        if action == 'cancel':
            text, epoch, observed = self.intent or ('', -1, 0)
            text = self.agent.gate.pattern.sub('', text).strip(' ,.!?،؟')
            text = re.sub(r'^يا\s+', '', text)
            if epoch != self.agent.gate.epoch or time.monotonic() - observed > 45 or not re.match(
                    r'^(?:(?:please|ممكن|لو سمحت)\s+)*(?:الغي|الغ|الغاء|وقف البحث|وقف المهم|cancel|stop (?:the )?(?:search|research|task))', text):
                return self.finish(self.agent.gate.epoch, {'error': 'An explicit spoken task cancellation is required'})
        base = self.agent.settings.api_base_url.rstrip('/') + f'/api/meetings/{self.agent.sid}/chat/jobs'
        headers = {'Authorization': 'Bearer ' + self.agent.settings.admin_api_key.get_secret_value()}

        async def request():
            try:
                response = await self.agent.http.get(base, headers=headers, timeout=3)
                response.raise_for_status()
                jobs = response.json().get('jobs', [])
                if action == 'status':
                    return {'jobs': jobs}
                active = [job for job in jobs if job['status'] in {'pending', 'running', 'waiting'}]
                job = (active[0] if active else None) if task_id == 'latest' else next((j for j in jobs if j['id'] == task_id), None)
                if not job:
                    return {'cancelled': False, 'note': 'No matching active task; completed messages are not recalled'}
                response = await self.agent.http.post(base + '/' + job['id'] + '/cancel', headers=headers, timeout=3)
                response.raise_for_status()
                return response.json()
            except httpx.HTTPError:
                return {'error': 'Task status/cancellation could not be confirmed'}
        return await self.agent.parallel.run(context, 'background_chat_tasks',
            'Checking the requested background task without blocking voice.', request, silent=True)
