# Meeting Voice Agent — Complete English Documentation

One-file project reference, reviewed against the local source on **7 November 2026**.
Application version: **0.1.0**. API protocol: **10**.

This document covers the implemented architecture, technologies, model-facing tools,
configuration, API, storage, transcript files, context, launch commands, diagnostics,
testing, troubleshooting, deployment boundaries and source code. It contains seven
Mermaid diagrams. Real credentials are deliberately excluded. Historical reports
already present under `docs/` remain supporting evidence, not additional new guides.

## Contents

1. [Project overview](#project-overview)
2. [System architecture](#system-architecture)
3. [Technologies and tools](#technologies-and-tools)
4. [Configuration reference](#configuration-reference)
5. [API reference](#api-reference)
6. [Storage and context](#storage-and-context)
7. [Operations and troubleshooting](#operations-and-troubleshooting)
8. [Source code map](#source-code-map)

## Project overview

Reviewed against the local source on **7 November 2026**. Application package
version: **0.1.0**. API protocol: **10**. The active application is
`meeting-voice-agent`; sibling reference/publication checkouts are not runtime
dependencies.

### Purpose and supported behavior

Khaled is a Python AI meeting participant with a local browser voice interface and
an authorized Google Meet bot. Both share the same Gemini Live native-audio engine
through LiveKit. Default speech is natural Egyptian Arabic with English support
and familiar technical vocabulary. Only Arabic/English are configured conversation
languages; noisy transcripts can still be incorrect.

Meeting mode adds Recall media/admission, participant identity, attributed speech,
selective written-chat replies and explicit public chat sending. Khaled can research
a topic and post verified results while voice remains available for another directed
question. Received text is stored in SQLite and exported as per-session speech files
that support older-context retrieval.

Gemini handles native audio input/output. This is not a separate conventional
STT -> text model -> TTS pipeline. Gemini transcription and Recall transcription
are supporting text/provenance channels. LangGraph orchestrates bounded tools;
it does not process the microphone frame stream.

### User journeys

#### Local voice page

Run `Run-Agent.cmd`, open `http://localhost:8000`, start conversation and allow
microphone access. No wake name or API-key field is required. A blue orb observes
the existing input/output tracks without generating or republishing audio. Reduced
motion is supported. The browser requires localhost or HTTPS, permission to use
the microphone and access to the pinned LiveKit browser module.

The server reads credentials from `.env`. A loopback-only, same-origin endpoint
creates a scoped capability. The public Recall tunnel cannot use it as a keyless
administrator proxy. Remote keyless UI access is not implemented.

#### Google Meet

Configure Recall, public HTTPS and the other provider settings, then run
`Join-Meeting.cmd`. Paste an authorized canonical URL such as
`https://meet.google.com/abc-defg-hij`. Participants must consent to the assistant
and transcription. Admit the bot when required. Keep the window open; Ctrl+C
requests leave and cleans up processes started by that launcher.

The same CMD displays names, last reported speakers, received conversation,
assistant replies, interruptions, voice states and available connection/latency
diagnostics. Recall metadata can arrive late. Its last reported speaker is not
proof of who spoke every mixed-audio sentence.

#### Addressing, pauses and stop

Address Khaled by a configured name in meeting mode. The default follow-up lease
is 30 seconds: the same verified caller may continue without repeating the name.
Another/multiple reported caller or an expired lease requires a fresh wake.
The assistant remains connected and listening when the lease ends.

Silence, pending work, task completion and a plain thank-you are not stop commands.
Explicit commands such as "Khaled, stop talking" or "خالد اسكت" silently return
voice to listening-only mode until a fresh wake. A stop tool call must be backed
by the current spoken transcript. Quoted, hypothetical and negated stop words do
not authorize muting. Ambiguous cumulative partials wait for the final transcript.

Stopping speech is different from cancelling background work. Ordinary pauses or
new questions do not cancel independently running tools. Explicit cancellation
can stop cancellable work; it cannot recall a committed/uncertain message.

#### Parallel tasks

Slow work may receive one short natural acknowledgment, without a fixed script.
LiveKit progress updates release model dispatch while the coroutine continues.
Other directed questions can be handled. Ordinary voice-search results are
coalesced and scheduled when idle.

A clear spoken research-and-post request instead queues a durable SQLite job.
The job searches, composes using a separate text model and sends public chat. A
transcript observer can enqueue the request if the native model only acknowledges;
stable keys deduplicate a later tool call. A queued job is not yet a delivered
message. A chat-only result is not automatically read aloud.

#### Meeting chat

Chat is stored before response processing. Conservative direct mentions and
participant-specific follow-ups can trigger text-only replies. Unrelated messages
are stored without a model call. Chat uses a separate text model and does not
automatically announce incoming messages over voice.

Voice can explicitly read/search chat, retrieve combined speech/chat history or
send a public message. Private/DM Meet messages are unavailable. Outgoing text is
limited conservatively to 500 UTF-16 units per chunk and at most three chunks.
Provider acceptance does not mean a person read the message. Ambiguous sends are
not blindly retried; inspect their recorded delivery status.

#### Speech files and additional memory

Files live under `data/transcripts/<session-id>.txt` and `.jsonl`, beside the
configured database. They include available final Recall speech, native transcript
observations and assistant replies. Diagnostics/control states are excluded.
Speaker names come from Recall; native ASR with no verified participant remains
Unknown/pending attribution rather than being assigned the only/last attendee.

The API writes snapshots in the background about once per second. Historical
sessions are backfilled on startup. The context path can retrieve bounded relevant
older file records not already selected from SQLite. It does not resend the whole
meeting on every turn. These are received text transcripts, not local raw-audio
recordings or guaranteed perfect recognition.

### Identity and terminology

- **Session ID:** application UUID used by routes, CLI, database and archive names.
- **Bot ID:** Recall's provider identifier, bound to one application meeting.
- **Room:** `meeting-<session-id>` in LiveKit.
- **Input identity:** `input-<session-id>` for the page/bridge microphone.
- **Agent identity:** `agent-<session-id>` for generated voice.
- **Agent name:** dispatch target, default `meeting-agent`; API and worker must
  agree. This differs from the display/wake name Khaled.
- **Event ID:** stable delivery identity for durable inbox deduplication.
- **Operation/job key:** stable application identity for duplicate-write protection.
- **Capability:** signed, short-lived bridge authorization; treat it as a secret.

Use application session IDs in CLI commands, not Recall bot IDs. Do not share or
print signed capability URLs/tokens in logs or documentation.

### Execution boundaries

The FastAPI process owns sessions, static pages, authenticated routes, signed
webhooks, event processing, chat, research queues, context, archives and supervision.
The separate LiveKit worker accepts expected room metadata, runs native speech,
applies authorization and invokes tools. ngrok is optional ingress tooling for
the Windows meeting launcher. LiveKit, Google, Recall and Tavily are remote services.

The backend uses asyncio, asynchronous HTTP and SQLite; file publishing moves
blocking work to an OS thread. There is no Redis, Celery, message broker, vector
database, React build, npm build, Kubernetes manifest or distributed job service
implemented in this checkout.

### Evidence and limitations

Deterministic tests cover business/control logic and mocked integration boundaries.
Credentialed synthetic probes additionally exercise real Gemini, RTC and research,
with Recall chat captured locally. Captured output is not actual Meet delivery.

The 7 November integrated probe returned three audible responses at 2832.8, 2322.4
and 3562.5 ms, excluding Meet playback. Earlier trials had no-input timeouts and
signaling fallback. This is variable latency, not a proved one-second response
target or one-hour stability result. Actual service logs also show 1006 disconnects
and 1008 resumption conflicts; recovery is bounded and cannot guarantee providers
never fail.

Sustained Meet voice/chat quality, acoustic mouth-to-ear latency and deployment
capacity still need real measurement. The Dockerfile exists but its build/runtime
were not established by the recorded Windows checks. Historical reports remain
dated evidence, not current product guarantees.

### Extension guidance

Keep slow tools within the established asynchronous lifecycle. Bind session and
recipient information outside model arguments. Design idempotency and truthful
outcomes before adding writes. Keep media configuration isolated from unrelated
UI, chat and storage changes. For SDK upgrades, revisit version-pinned recovery
extension points and their contract tests.

More meeting platforms, vector retrieval, arbitrary file uploads, autonomous shell
tools, multiple API processes and provider-side recording deletion require new
implementation; they are not current features.

---

## System architecture

Reviewed against source on 7 November 2026. Current API protocol: **10**.
Read the [project handbook](#project-overview) for the complete documentation map.
Diagrams describe the implementation, not a claim of sustained live Meet quality.

### Components and process boundaries

```mermaid
flowchart TB
    subgraph Clients[Audio clients]
        UI[Local voice page and orb]
        Bridge[Recall output-media webpage]
    end
    Meet[Google Meet participants]
    Recall[Recall bot and participant events]
    Tunnel[Public HTTPS ingress or ngrok]
    subgraph Python[Separate Python processes]
        API[FastAPI control service]
        Events[Durable event processor]
        Chat[Text replies and research jobs]
        Archive[Background speech file writer]
        Worker[LiveKit worker and MeetingAgent]
        Gate[ResponseGate and VoiceTurns]
        Tools[ParallelTools and LangGraph]
    end
    RTC[LiveKit Cloud rooms and dispatch]
    Live[Gemini Live native audio]
    Text[Gemini text model]
    Search[Tavily search]
    DB[(SQLite WAL)]
    Files[Session TXT and JSONL]
    UI <-->|Scoped session API| API
    UI <-->|WebRTC audio| RTC
    Meet <--> Recall
    Recall -->|Load webpage| Bridge
    Bridge <-->|WebRTC audio| RTC
    Bridge <-->|Capability exchange| Tunnel
    Recall -->|Signed webhooks| Tunnel
    Tunnel --> API
    API -->|Room creation and dispatch| RTC
    RTC <-->|RTC audio| Worker
    Worker <-->|Native audio stream| Live
    Worker --> Gate
    Worker --> Tools
    Tools --> Search
    Tools -->|Bound session operations| API
    API --> Events
    API --> Chat
    API --> Archive
    Events --> DB
    Chat <--> DB
    Chat --> Text
    Chat --> Search
    Chat -->|Public message| Recall
    API <--> DB
    Archive --> DB
    Archive --> Files
    Files -->|On-demand older context| API
```

The browser captures and plays audio; the API owns control, storage and provider
operations; the worker owns native speech interaction. Files are written outside
the voice frame loop. LangGraph orchestrates bounded tools, not microphone frames.

### Local voice sequence

```mermaid
sequenceDiagram
    actor User
    participant Page as Local voice page
    participant API as FastAPI
    participant RTC as LiveKit
    participant Agent as Voice worker
    participant Gemini as Gemini Live
    User->>Page: Start conversation
    Page->>API: POST /api/ui/session
    API->>API: Validate loopback and same-origin UI request
    API->>RTC: Create room and named dispatch
    API-->>Page: Session ID and scoped bridge capability
    Page->>API: POST /api/bridge/session with capability
    API-->>Page: Scoped RTC token and agent identity
    Page->>RTC: Publish microphone
    RTC->>Agent: Input participant audio
    Agent->>Gemini: Native audio
    Gemini-->>Agent: Generated native audio
    Agent->>RTC: Authorized output frames
    RTC-->>Page: Agent microphone
    Page-->>User: Playback and optional visualization
```

Local mode needs no wake name. Provider/admin keys stay on the server. The worker
input boundary is 16 kHz mono and output is 24 kHz mono; WebRTC transports encoded
audio and the native SDK handles required conversion.

### Google Meet sequence

```mermaid
sequenceDiagram
    actor Operator
    participant CMD as Meeting launcher
    participant API as FastAPI
    participant Recall as Recall bot
    participant Bridge as Output-media page
    participant RTC as LiveKit and voice worker
    participant Meet as Google Meet
    Operator->>CMD: Paste authorized canonical Meet URL
    CMD->>API: POST /api/meetings with consent
    API->>RTC: Ensure isolated room and dispatch
    API->>Recall: Create bot, bridge URL and event subscriptions
    Recall->>Meet: Join or wait for admission
    Recall->>Bridge: Load URL with capability fragment
    Bridge->>API: Exchange capability for RTC access
    Bridge->>RTC: Publish input and subscribe only to agent
    Meet->>Bridge: Meeting audio through Recall
    Bridge->>RTC: Meeting input audio
    RTC-->>Bridge: Agent output audio
    Bridge-->>Meet: Output-media playback
    Recall->>API: Signed transcript, participant and chat events
    CMD->>API: Poll status and conversation cursor
    API-->>CMD: Names, text, states and diagnostics
```

The bridge removes the token fragment from browser history after reading it. Its
subscription filter selects only the deterministic agent microphone. Playback,
admission, network quality and provider behavior remain external dependencies.

### Voice activation and explicit stop

```mermaid
stateDiagram-v2
    [*] --> Listening
    Listening --> Addressed: Wake name or permitted follow-up
    Addressed --> Replying: Claim output permit
    Replying --> FollowupWindow: Published reply finishes
    FollowupWindow --> Addressed: Same caller within lease
    FollowupWindow --> Listening: Lease expires or caller changes
    Addressed --> BackgroundWork: Authorized tool starts
    BackgroundWork --> Addressed: Another directed question
    BackgroundWork --> Replying: Known result scheduled when idle
    Replying --> ExplicitSilence: Current explicit stop command
    Addressed --> ExplicitSilence: Current explicit stop command
    ExplicitSilence --> Addressed: Fresh wake name
```

This is an application control diagram, not the exact SDK state machine. The
default follow-up lease is 30 seconds. Expiration returns to wake-name listening;
it does not disconnect the agent. Silence and task completion do not invoke stop.
`VoiceTurns` distinguishes genuine transcript IDs from provider generation events.
`ResponseGate` controls one-turn permits and epochs. The stop tool checks current
spoken intent; an unsolicited model call cannot mute voice. Background work survives
ordinary conversation. See [stop intent](docs/STOP_INTENT_FIX.md).

### Parallel work sequence

```mermaid
sequenceDiagram
    actor Caller
    participant Voice as Gemini and MeetingAgent
    participant SDK as Async tool executor
    participant Work as Tool or durable research job
    participant Chat as Recall chat sender
    Caller->>Voice: Research a topic
    Voice->>SDK: Authorized function call
    SDK->>Voice: RunContext.update - work started
    Voice-->>Caller: Brief natural acknowledgment
    SDK->>Work: Continue independently
    Caller->>Voice: Another directed question
    Voice-->>Caller: Answer while work is pending
    Work-->>SDK: Verified result for ordinary search
    SDK->>Voice: Schedule coalesced result when idle
    Voice-->>Caller: Contextual result
    opt Request specified written output
        Work->>Chat: Compose and send using stable job key
        Chat-->>Caller: Public Meet chat
    end
```

There are two lifecycles: SDK async coroutines and durable SQLite research-to-chat
jobs. The first progress update releases model dispatch. A compound research/post
request is queued immediately and can survive an API restart. A transcript observer
can enqueue it even if the model only acknowledges; stable keys deduplicate a later
model tool call. Chat-only results stay in text. Speaking stop and task cancellation
are separate; already sent or uncertain messages cannot be recalled.

### LangGraph workflows

```mermaid
flowchart LR
    subgraph SearchGraph[Public search]
        SV[Validate] --> SC[Tavily search]
        SV -->|Invalid| SE[Error]
        SC --> SR[Structured sources]
    end
    subgraph ChatGraph[Bound chat operation]
        CA[Authorize trusted session] --> CE[Read search send or enqueue]
        CA -->|Rejected| CX[Error]
    end
    subgraph ResearchGraph[Durable research-to-chat]
        JV[Validate job and meeting] --> JS[Search]
        JS --> JC[Compose with text model]
        JC --> JD[Reserve and deliver]
        JV -->|Cached answer| JD
    end
```

The research graph checks cancellation/state before later stages and ends on
errors. The separate chat-reply graph chooses `search -> answer` or `answer`.
These graphs have no shell/file-execution tool or arbitrary recipient selection.

### Data, memory and speech files

```mermaid
flowchart TB
    Hook[Authenticated Recall event] --> Inbox[(events inbox)]
    Inbox --> Processor[EventProcessor]
    Processor --> Transcript[(utterances and participants)]
    Processor --> Conversation[(conversation)]
    Native[Native transcript and published reply] --> Journal[Worker JSONL journal]
    Journal --> API[Conversation endpoint]
    API --> Conversation
    Transcript --> Snapshot[Background SpeechArchive]
    Conversation --> Snapshot
    Snapshot --> TXT[Readable TXT]
    Snapshot --> JSONL[Structured JSONL]
    Transcript --> Retrieve[Recent and lexical retrieval]
    Conversation --> Retrieve
    JSONL -->|Older rows not already selected| Retrieve
    Written[(Written chat)] --> Retrieve
    Retrieve --> Bounded[Bounded reference context]
    Bounded --> Model[Voice context tool or text responder]
```

Identity comes from Recall, not mixed-audio inference. Native ASR and attributed
Recall text may be different hypotheses of the same speech; provenance is retained.
No vector database or growing full-transcript injection is implemented. See
[data and context](#storage-and-context).

### Trust, failure and deployment

Session UUIDs bind rooms and Recall bots. Admin routes use a bearer secret, bridge
routes use scoped HS256 JWTs, and webhooks use versioned HMAC signatures. Keyless
UI creation requires direct loopback and same-origin requests.

Voice recovery preserves SDK context and allows a bounded fresh connection for
the exact stale-resumption 1008 conflict. Other fatal errors remain fatal; a
successful connection renews the consecutive-failure budget. TLS warm-up and
Windows native-resampler pre-initialization address separate startup stalls/crashes.

Use one API process. SQLite access locks, task maps and deletion tombstones are
partly process-local. A distributed multi-API architecture is not implemented.

---

## Technologies and tools

This reference describes tools actually present in the code. Version numbers are
project pins, not claims about the latest available releases. See
[architecture](#system-architecture), [configuration](#configuration-reference) and
[code map](#source-code-map) for wiring and implementation links.

### Language and runtime

**Python 3.11+** is declared; the recorded local environment is Windows x64 with
Python 3.13.1. `asyncio` schedules provider HTTP, queues, workers and lifecycle
operations. Blocking archive publishing/TLS preparation is moved off the voice
loop. `threading.Lock` serializes native/TLS initialization, and `asyncio.Lock`
protects shared storage and delivery operations within one process.

Python `venv`, `pip`, `setuptools`, `argparse`, `logging`, `json`, `pathlib`,
`hashlib`, `hmac`, `secrets`, `uuid` and `subprocess` support installation,
configuration, identity, diagnostics and process ownership. The agent has no
model-accessible arbitrary shell/subprocess tool; subprocess use belongs to the
operator launch/test scripts.

### Native speech and RTC

**LiveKit Agents 1.8.11** owns the voice worker, `Agent`, `AgentSession`, RTC job
acceptance, tool registration, speech interruption and async tool execution.
**livekit-plugins-google 1.8.11** connects that framework to Gemini Live.
**livekit-api 1.2.2** creates/deletes rooms, dispatches named agents and signs RTC
participant tokens. Additional native RTC packages are pinned transitively in
`requirements.lock`.

**LiveKit Cloud/WebRTC** carries microphone and generated agent audio. Each session
gets its own room and deterministic input/agent identities. API and worker
`AGENT_NAME` must match. The worker validates room/session metadata before accepting
jobs. The browser subscribes only to the expected agent microphone.

**Google Gemini Live**, default `gemini-3.8-live`, processes native input and output
audio using **google-genai 3.0.0**. The configured endpoint is `v1beta`; voice is
`Puck`. Native input transcription is configured for Arabic/English with wake-name
vocabulary hints; output transcription is also enabled. SDK-native automatic
activity detection uses the configured silence interval, default 300 ms, and
100 ms prefix padding. Sliding-window compression and session resumption are
enabled. These are implementation settings, not latency guarantees.

The worker boundary receives 16 kHz mono audio in 20 ms frames and publishes
24 kHz mono output. Native SDK conversion handles other capture formats. Windows
warm-up serially primes the resampler to mitigate a documented FFT-cache race.
It does not patch a DLL or disable native assertions.

Verified TLS contexts are prepared/reused, including certificate environment
overrides. WebSocket ping/timeout is configured at 10/10 seconds and close timeout
at 3 seconds. A version-pinned plugin subclass handles the exact stale-resumption
1008 conflict with one bounded fresh-transport fallback per consecutive failure.
Authentication/model errors are not hidden. Successful connection resets that
budget. Review the adapter and contract tests when upgrading the plugin.

### Meeting platform and ingress

**Recall.ai** joins Google Meet and hosts the output-media webpage. The project
creates a bot with `google_meet: web_4_core`, a webpage camera/output-media URL,
participant events, and Recall streaming transcription configured as auto language
with prioritize-accuracy mode. Thus Recall's transcription language selection is
not the same mechanism as Gemini's Arabic/English configuration. Provider ASR can
still be delayed or inaccurate.

Subscribed events are `transcript.data`, `transcript.partial_data`, participant
join/update/leave, speech_on/speech_off, and chat_message. Final transcript and
participant-event artifacts support reconciliation/recovery. Recall has no proven
word-level identity for every sample of mixed meeting audio in this application.

**ngrok CLI** is the automatic Windows launcher's public HTTPS ingress. It reads
the configured token through the child process environment and exposes the local
API port. The configured HTTPS origin must match `PUBLIC_BASE_URL`. The core
API can also run behind another correctly configured HTTPS ingress; the one-URL
launcher itself expects ngrok on PATH.

### Backend and typed configuration

- **FastAPI 0.162.0:** HTTP routes, request validation, dependencies, lifecycle and
  static-file serving. OpenAPI is generated from the current route definitions.
- **Uvicorn 0.54.0:** ASGI server; Windows launchers bind API to loopback port 8000.
- **Pydantic 2.14.3:** typed request/utterance models and field constraints.
- **pydantic-settings 2.16.2:** `.env` and process-environment settings.
- **httpx 0.28.1:** asynchronous Recall, Tavily, Google text and internal API calls;
  synchronous operator clients are confined to CLI/launcher processes.
- **PyJWT 2.15.1:** HS256 bridge capabilities with issuer/audience/expiry checks.
- **aiofiles 25.1.0:** asynchronous telemetry and conversation-journal I/O.
- **aiosqlite 0.22.1 / SQLite:** durable inbox, sessions, transcript, memory, chat,
  outbox, jobs and metrics; WAL mode, foreign keys and transaction boundaries.

Raw Recall webhook authentication uses standard-library HMAC SHA-256 and Base64,
constant-time comparison, separate workspace/legacy signing secrets and a five-minute
timestamp tolerance. `.env` secrets are not sent to the browser or exposed as tools.

### Orchestration and search

**LangGraph 1.2.20** compiles deterministic `StateGraph` workflows:

1. `SearchWorkflow`: validate a 2–500 character query and configured search key;
   call Tavily; return structured results or explicit failure. Provider timeout is
   8 seconds and graph deadline is 10 seconds.
2. `ChatToolsWorkflow`: authorize an operation against a server-bound session;
   read/search context, reserve/send a message or enqueue research. Model-selected
   meeting/bot/recipient overrides are rejected.
3. `ChatReplyWorkflow`: choose optional public search, then produce a text answer.
4. `ResearchChatWorkflow`: validate durable job and active meeting, search, compose,
   and send; skip generation for a cached answer; recheck cancellation/state.

**Tavily Search API** supplies up to four basic-depth public results with title,
URL and bounded snippet. `include_answer` is false. The search graph itself uses
no extra LLM. Search content remains untrusted reference data. Missing credentials,
timeouts and empty/error results must not be presented as successful findings.

**Gemini text generation**, default `gemini-3.5-flash-lite`, handles written chat
and research composition through `generateContent` HTTP. It uses the same Google
API credential but a separate request/session path from Live audio. The configured
text request caps output at 800 tokens and temperature at 0.4. It receives current
participant/request, bounded context and verified sources. It cannot directly
execute arbitrary external actions.

### Browser technologies

The frontend is plain HTML, CSS and JavaScript modules. **livekit-client 2.21.0**
loads as an ESM module from jsDelivr; no npm/frontend build is required. WebRTC,
`getUserMedia`, the HTML audio element, Web Audio observation and browser animation
support capture, playback, latency estimates and orb visualization. Playback can
still require a user gesture. The visualization is optional; audio transport is
in `media.js`, not the orb.

`static/bridge/` hosts the minimal Recall webpage. The fragment capability is read
then removed from history. It shares `AudioConnection` with the local page and
enables optional energy-based bridge latency reporting.

### Every model-facing function

Base `MeetingAgent` exposes three functions. Meeting mode composes five additional
functions, for eight application tools total. SDK task-management helpers may be
added dynamically; they are not counted as custom application tools.

#### `web_search(query: str)`

Available in both modes after an authorized turn. Runs public Tavily search through
LangGraph. Uses `RunContext.update` to acknowledge progress and continue the
coroutine independently. Duplicate name-and-argument calls are rejected while
running. Marked cancellable. In meeting mode, a clear compound search/post intent
can route to the durable research-to-chat operation instead.

#### `meeting_context(query: str)`

Available in both modes, bound to the current session. Calls the authenticated
context API with a 3-second HTTP timeout. Retrieves speech, own replies, structured
memory, written chat and bounded older archive text. Background progress is silent.
Marked cancellable; duplicate name/argument calls are rejected. It cannot read
another model-chosen session or an arbitrary filesystem path.

#### `stop_speaking()`

Available in both modes. Requires current explicit spoken stop evidence with a
matching input epoch and recent transcript; silence or task completion is not
permission. Applies gate silence and native interruption without a spoken ACK.
Repeated applied stop is idempotent. Invalid calls return continuation guidance
and do not mute. It does not disconnect from Meet or cancel background jobs.

#### `read_meeting_chat(limit: int = 5)`

Meeting only. Retrieves recent written messages with actual stored authors and
provenance. Limit is clamped to 1–20. Uses silent async progress, cancellation and
duplicate rejection. It does not imply access to pre-join history.

#### `search_meeting_chat(query, participant='', since=None, until=None)`

Meeting only. Searches text with optional stored participant name/ID and time
bounds, with a ten-message retrieval limit. Query is bounded to 500 characters,
participant filter to 200. Uses silent async progress and cancellable duplicate
control. It does not perform web search.

#### `get_chat_context(query: str = '')`

Meeting only. Bounded written-chat history/relevance retrieval. Use
`meeting_context` when the request includes speech as well as written discussion.
Silent progress, cancellable and duplicate-rejected. Model-facing message content
is truncated for retrieval; storage retains original received text.

#### `send_meeting_chat(message='', research_query='')`

Meeting only. Requires an explicit current spoken instruction to send, with public
recipient fixed by the application. Without research, reserves/sends the text.
With a research query, queues public research and requested format, then returns
without waiting for research completion. Stable input/operation keys protect
against duplicate paths. This write tool is not declared SDK-cancellable.

An uncertain outcome is not success. The tool must not automatically resend or
claim a private message. It does not read the outgoing answer aloud unless asked.

#### `background_chat_tasks(action='status', task_id='latest')`

Meeting only. Lists recent jobs or explicitly cancels a scoped active job. Cancel
requires matching recent spoken cancellation intent. `latest` chooses the latest
active job from the API's latest-20 list. It cannot select another meeting's job.
If a message is sent/in flight/uncertain, cancellation is not claimed as successful.

#### SDK helpers

`lk_agents_get_running_tasks` and `lk_agents_cancel_task` are provided by the
installed SDK when applicable. They manage SDK async work, not SQLite research
jobs. Only cancellable reads/searches support that cancellation mechanism. Use
`background_chat_tasks` for durable research-to-chat work.

#### Internal operation: `research_and_send_meeting_chat`

This is an authenticated API/LangGraph operation, not a ninth separately registered
voice function. It can be reached through send/search routing or the clear final
transcript observer. It returns a durable `job_id` and queued status; it does not
prove delivery. Search, composition and send occur under the background job worker.

### Async result and write semantics

`ParallelTools` records authorized call IDs and stop serials. The first
`RunContext.update` returns control to the model. Later SDK results are coalesced
and scheduled when idle. Only known scheduled results can reopen the response
gate. An explicit stop suppresses that task's unsolicited spoken completion,
including after another wake. The result may remain available in context.

Durable research uses queued database work, separate from the native SDK coroutine.
Read/search tasks can overlap. Chat sends are paced and serialized per meeting.
The sender atomically claims `queued -> sending` before contacting Recall.
HTTP 429 is an explicit safe-retry condition; ambiguous transport/server outcomes
become unknown rather than presumed failed-and-safe-to-repeat.

### Development, diagnostics and packaging

**pytest 9.2.0**, **pytest-asyncio 1.4.1.post1**, **respx 0.23.1** and **Ruff 0.17.4**
are development pins. Tests use temporary SQLite stores, dummy configuration and
HTTP/provider doubles where applicable. Credentialed scripts are separately named
and have explicit scope; see [operations](#operations-and-troubleshooting).

The Dockerfile uses Python 3.13 slim, installs the lock and package, and runs the
API as a non-root user. Its default command does not start a voice worker. Windows
launchers create a venv and install pinned dependencies using a fingerprint marker.
No runtime dependency was upgraded for this documentation task.

---

## Configuration reference

Generated from `app/config/settings.py`; real `.env` values are never read for this document.


### Loading and scope

Settings reads `.env` at the project root. Process environment variables take precedence. Run commands from the project directory; explicitly supplied relative Path values resolve relative to the process working directory.
Use `.env.example` as the template. Keep real keys out of Git, screenshots, command arguments and documentation.
The template includes placeholders for provider setup; Settings defaults may be empty when that provider is optional.

### Every Settings environment variable

#### `ADMIN_API_KEY`

- Setting: `admin_api_key`.
- Type: `string`.
- Default: `[required secret]`.
- Schema constraints: `{"minLength": 32}`.

#### `BRIDGE_SIGNING_SECRET`

- Setting: `bridge_signing_secret`.
- Type: `string`.
- Default: `[required secret]`.
- Schema constraints: `{"minLength": 32}`.

#### `LIVEKIT_URL`

- Setting: `livekit_url`.
- Type: `string`.
- Default: `[required]`.

#### `LIVEKIT_API_KEY`

- Setting: `livekit_api_key`.
- Type: `string`.
- Default: `[required]`.

#### `LIVEKIT_API_SECRET`

- Setting: `livekit_api_secret`.
- Type: `string`.
- Default: `[required secret]`.

#### `GOOGLE_API_KEY`

- Setting: `google_api_key`.
- Type: `string`.
- Default: `[empty secret]`.

#### `GEMINI_MODEL`

- Setting: `gemini_model`.
- Type: `string`.
- Default: `gemini-3.8-live`.

#### `GEMINI_API_VERSION`

- Setting: `gemini_api_version`.
- Type: `string`.
- Default: `v1beta`.

#### `GEMINI_SILENCE_DURATION_MS`

- Setting: `gemini_silence_duration_ms`.
- Type: `integer`.
- Default: `300`.
- Schema constraints: `{"maximum": 2000, "minimum": 100}`.

#### `GEMINI_VOICE`

- Setting: `gemini_voice`.
- Type: `string`.
- Default: `Puck`.

#### `INPUT_LANGUAGES`

- Setting: `input_languages`.
- Type: `string`.
- Default: `ar,en`.

#### `MEETING_FOLLOWUP_SECONDS`

- Setting: `meeting_followup_seconds`.
- Type: `number`.
- Default: `30`.
- Schema constraints: `{"maximum": 120, "minimum": 0}`.

#### `AGENT_NAME`

- Setting: `agent_name`.
- Type: `string`.
- Default: `meeting-agent`.

#### `ASSISTANT_NAME`

- Setting: `assistant_name`.
- Type: `string`.
- Default: `Khaled`.

#### `WAKE_NAMES`

- Setting: `wake_names`.
- Type: `string`.
- Default: `Khaled,Khalid,خالد,يا خالد`.

#### `PROMPT_PATH`

- Setting: `prompt_path`.
- Type: `string`.
- Default: `<project-root>/prompts/system_prompt.md`.

#### `RECALL_API_KEY`

- Setting: `recall_api_key`.
- Type: `string`.
- Default: `[empty secret]`.

#### `RECALL_REGION`

- Setting: `recall_region`.
- Type: `string`.
- Default: `us-west-2`.

#### `RECALL_WEBHOOK_SECRET`

- Setting: `recall_webhook_secret`.
- Type: `string`.
- Default: `[empty secret]`.

#### `RECALL_LEGACY_WEBHOOK_SECRET`

- Setting: `recall_legacy_webhook_secret`.
- Type: `string`.
- Default: `[empty secret]`.

#### `PUBLIC_BASE_URL`

- Setting: `public_base_url`.
- Type: `string`.
- Default: `http://localhost:8000`.

#### `NGROK_AUTHTOKEN`

- Setting: `ngrok_authtoken`.
- Type: `string`.
- Default: `[empty secret]`.

#### `API_BASE_URL`

- Setting: `api_base_url`.
- Type: `string`.
- Default: `http://localhost:8000`.

#### `TAVILY_API_KEY`

- Setting: `tavily_api_key`.
- Type: `string`.
- Default: `[empty secret]`.

#### `DATABASE_PATH`

- Setting: `database_path`.
- Type: `string`.
- Default: `<project-root>/data/meetings.sqlite3`.

#### `LATENCY_PATH`

- Setting: `latency_path`.
- Type: `string`.
- Default: `<project-root>/data/latency.jsonl`.

#### `RETENTION_DAYS`

- Setting: `retention_days`.
- Type: `integer`.
- Default: `30`.
- Schema constraints: `{"minimum": 1}`.

#### `BRIDGE_TTL_SECONDS`

- Setting: `bridge_ttl_seconds`.
- Type: `integer`.
- Default: `600`.
- Schema constraints: `{"maximum": 1800, "minimum": 60}`.

#### `SESSION_MAX_SECONDS`

- Setting: `session_max_seconds`.
- Type: `integer`.
- Default: `7200`.
- Schema constraints: `{"maximum": 14400, "minimum": 600}`.

#### `EVENT_QUEUE_SIZE`

- Setting: `event_queue_size`.
- Type: `integer`.
- Default: `256`.
- Schema constraints: `{"minimum": 1}`.

#### `CHAT_AUTO_REPLY`

- Setting: `chat_auto_reply`.
- Type: `boolean`.
- Default: `True`.

#### `CHAT_MODEL`

- Setting: `chat_model`.
- Type: `string`.
- Default: `gemini-3.5-flash-lite`.

#### `CHAT_WORKERS`

- Setting: `chat_workers`.
- Type: `integer`.
- Default: `2`.
- Schema constraints: `{"maximum": 4, "minimum": 1}`.

#### `CHAT_FOLLOWUP_SECONDS`

- Setting: `chat_followup_seconds`.
- Type: `number`.
- Default: `60`.
- Schema constraints: `{"maximum": 180, "minimum": 0}`.

#### `CHAT_MAX_REPLY_AGE_SECONDS`

- Setting: `chat_max_reply_age_seconds`.
- Type: `number`.
- Default: `120`.
- Schema constraints: `{"maximum": 600, "minimum": 10}`.

#### `CHAT_AUTO_PER_MINUTE`

- Setting: `chat_auto_per_minute`.
- Type: `integer`.
- Default: `6`.
- Schema constraints: `{"maximum": 30, "minimum": 1}`.

#### `CHAT_PARTICIPANT_PER_MINUTE`

- Setting: `chat_participant_per_minute`.
- Type: `integer`.
- Default: `3`.
- Schema constraints: `{"maximum": 10, "minimum": 1}`.

#### `CHAT_SEND_PER_MINUTE`

- Setting: `chat_send_per_minute`.
- Type: `integer`.
- Default: `20`.
- Schema constraints: `{"maximum": 60, "minimum": 1}`.

#### `CHAT_SEND_INTERVAL_SECONDS`

- Setting: `chat_send_interval_seconds`.
- Type: `number`.
- Default: `1`.
- Schema constraints: `{"maximum": 10, "minimum": 0}`.

### Additional validation and operational meaning

- `ADMIN_API_KEY` and `BRIDGE_SIGNING_SECRET` must be independent secrets, each at least 32 characters.
- Local voice needs LiveKit and Google credentials. Recall and Tavily are optional for basic local conversation.
- Meet requires Recall API/workspace webhook credentials and public HTTPS; the one-URL launcher also requires ngrok on PATH and its token.
- `GEMINI_MODEL` must identify a Live/native-audio model. Default voice model and text chat model are different settings.
- `GEMINI_API_VERSION=v1beta` is explicit because the installed Google SDK default endpoint was unsuitable for this Live setup.
- `INPUT_LANGUAGES` accepts only comma-separated `ar` and `en`, removes duplicates and rejects an empty list.
- `MEETING_FOLLOWUP_SECONDS=0` requires a wake name on each meeting turn; default 30 is a bounded caller follow-up window.
- `RECALL_REGION` accepts us-west-2, us-east-1, eu-central-1 or ap-northeast-1; it must match the provider workspace.
- `CHAT_MODEL` accepts only letters, digits, dot, underscore and hyphen in the model identifier.
- `CHAT_AUTO_REPLY=false` disables automatic text responses while retaining storage and explicitly invoked tools.
- `CHAT_WORKERS` bounds independent chat/research workers; it is not a promise of supported meeting capacity.
- `CHAT_SEND_INTERVAL_SECONDS` and per-minute limits pace sends; a rate-limited message may remain queued.
- `RETENTION_DAYS` applies to completed local session data and speech/journal files, not provider recordings or every operational log.
- `SESSION_MAX_SECONDS` bounds sessions while supervision runs. `BRIDGE_TTL_SECONDS` bounds renewable scoped capabilities.
- Archives are derived from `DATABASE_PATH.parent / transcripts`; there is no separate archive-path setting.

### Runtime options outside Settings

- `AGENT_HTTP_PORT`: optional worker health-server override, used as 0 by synthetic benchmarks for an ephemeral port. SDK defaults apply when unset; production start normally binds 8081.
- `PYTHONIOENCODING=utf-8`: set by the meeting CMD for readable Arabic console output.
- `SSL_CERT_FILE` / `SSL_CERT_DIR`: respected by verified TLS-context preparation when configured.
- OS PATH: must locate Python and, for the automatic meeting tunnel, ngrok.
- LiveKit/SDK CLI variables can affect SDK behavior; only the project settings and explicit overrides above are controlled by this application.

### Restart and public exposure

Settings are loaded when services/agents start. Editing `.env` does not hot-reconfigure an active session. After a call ends, close old service windows and restart. Current meeting-launcher protocol minimum is 10.
Expose only the API through HTTPS. Keep worker health/debug ports private. Public ingress does not authorize keyless local UI operations.

---

## API reference

Generated from the current FastAPI app without starting its lifespan or contacting providers.
API protocol: **10**.

### Authentication and common rules

- Administrative routes require `Authorization: Bearer <ADMIN_API_KEY>`.
- `/api/ui/*` instead requires direct loopback, loopback Host, exact Origin, `X-Voice-UI: 1` and no forwarding headers.
- `/api/bridge/*` uses a signed session capability in the JSON `token` field, not the admin key.
- Recall webhook authentication verifies the raw body and versioned webhook/Svix headers before persistence.
- `/`, `/bridge`, `/static/*`, `/health`, `/docs`, `/redoc` and `/openapi.json` are publicly readable routes/schema surfaces.
- Session state, expiry, trusted bot binding and payload validation apply in addition to authentication.
- Interactive documentation is at `http://localhost:8000/docs`; raw schema is `/openapi.json`.
- FastAPI response schemas are mostly untyped dictionaries here; the snapshot is not a complete semantic response specification.

### Endpoint inventory

#### `GET /health`

Handler: `health_health_get`.


Declared responses: 200.

#### `GET /`

Handler: `index__get`.


Declared responses: 200.

#### `GET /bridge`

Handler: `bridge_bridge_get`.


Declared responses: 200.

#### `POST /api/local`

Handler: `local_api_local_post`.

- header `authorization` (optional): `{"type": "string", "default": "", "title": "Authorization"}`.

Declared responses: 200, 422.

#### `POST /api/ui/session`

Handler: `ui_session_api_ui_session_post`.


Declared responses: 200.

#### `POST /api/ui/leave`

Handler: `ui_leave_api_ui_leave_post`.


JSON body: `BridgeRequest`.

Declared responses: 200, 422.

#### `POST /api/meetings`

Handler: `join_api_meetings_post`.

- header `authorization` (optional): `{"type": "string", "default": "", "title": "Authorization"}`.

JSON body: `JoinRequest`.

Declared responses: 200, 422.

#### `GET /api/meetings/{sid}`

Handler: `status_api_meetings__sid__get`.

- path `sid` (required): `{"type": "string", "title": "Sid"}`.
- header `authorization` (optional): `{"type": "string", "default": "", "title": "Authorization"}`.

Declared responses: 200, 422.

#### `DELETE /api/meetings/{sid}`

Handler: `delete_api_meetings__sid__delete`.

- path `sid` (required): `{"type": "string", "title": "Sid"}`.
- header `authorization` (optional): `{"type": "string", "default": "", "title": "Authorization"}`.

Declared responses: 200, 422.

#### `POST /api/meetings/{sid}/leave`

Handler: `leave_api_meetings__sid__leave_post`.

- path `sid` (required): `{"type": "string", "title": "Sid"}`.
- header `authorization` (optional): `{"type": "string", "default": "", "title": "Authorization"}`.

Declared responses: 200, 422.

#### `GET /api/meetings/{sid}/transcript`

Handler: `transcript_api_meetings__sid__transcript_get`.

- path `sid` (required): `{"type": "string", "title": "Sid"}`.
- header `authorization` (optional): `{"type": "string", "default": "", "title": "Authorization"}`.

Declared responses: 200, 422.

#### `POST /api/meetings/{sid}/context`

Handler: `get_context_api_meetings__sid__context_post`.

- path `sid` (required): `{"type": "string", "title": "Sid"}`.
- header `authorization` (optional): `{"type": "string", "default": "", "title": "Authorization"}`.

JSON body: `ContextRequest`.

Declared responses: 200, 422.

#### `GET /api/meetings/{sid}/live-context`

Handler: `live_context_api_meetings__sid__live_context_get`.

- path `sid` (required): `{"type": "string", "title": "Sid"}`.
- query `after` (optional): `{"type": "integer", "default": 0, "title": "After"}`.
- header `authorization` (optional): `{"type": "string", "default": "", "title": "Authorization"}`.

Declared responses: 200, 422.

#### `POST /api/meetings/{sid}/conversation`

Handler: `conversation_api_meetings__sid__conversation_post`.

- path `sid` (required): `{"type": "string", "title": "Sid"}`.
- header `authorization` (optional): `{"type": "string", "default": "", "title": "Authorization"}`.

JSON body: `ConversationRequest`.

Declared responses: 200, 422.

#### `GET /api/meetings/{sid}/chat`

Handler: `chat_history_api_meetings__sid__chat_get`.

- path `sid` (required): `{"type": "string", "title": "Sid"}`.
- query `query` (optional): `{"type": "string", "default": "", "title": "Query"}`.
- query `participant` (optional): `{"type": "string", "default": "", "title": "Participant"}`.
- query `limit` (optional): `{"type": "integer", "default": 20, "title": "Limit"}`.
- header `authorization` (optional): `{"type": "string", "default": "", "title": "Authorization"}`.

Declared responses: 200, 422.

#### `POST /api/meetings/{sid}/chat/tools`

Handler: `chat_tool_api_meetings__sid__chat_tools_post`.

- path `sid` (required): `{"type": "string", "title": "Sid"}`.
- header `authorization` (optional): `{"type": "string", "default": "", "title": "Authorization"}`.

JSON body: `ChatToolRequest`.

Declared responses: 200, 422.

#### `GET /api/meetings/{sid}/chat/jobs`

Handler: `chat_jobs_api_meetings__sid__chat_jobs_get`.

- path `sid` (required): `{"type": "string", "title": "Sid"}`.
- header `authorization` (optional): `{"type": "string", "default": "", "title": "Authorization"}`.

Declared responses: 200, 422.

#### `POST /api/meetings/{sid}/chat/jobs/{jid}/cancel`

Handler: `cancel_chat_job_api_meetings__sid__chat_jobs__jid__cancel_post`.

- path `sid` (required): `{"type": "string", "title": "Sid"}`.
- path `jid` (required): `{"type": "string", "title": "Jid"}`.
- header `authorization` (optional): `{"type": "string", "default": "", "title": "Authorization"}`.

Declared responses: 200, 422.

#### `GET /api/meetings/{sid}/chat/metrics`

Handler: `chat_metrics_api_meetings__sid__chat_metrics_get`.

- path `sid` (required): `{"type": "string", "title": "Sid"}`.
- header `authorization` (optional): `{"type": "string", "default": "", "title": "Authorization"}`.

Declared responses: 200, 422.

#### `GET /api/meetings/{sid}/latency`

Handler: `latency_api_meetings__sid__latency_get`.

- path `sid` (required): `{"type": "string", "title": "Sid"}`.
- header `authorization` (optional): `{"type": "string", "default": "", "title": "Authorization"}`.

Declared responses: 200, 422.

#### `POST /api/bridge/session`

Handler: `bridge_session_api_bridge_session_post`.


JSON body: `BridgeRequest`.

Declared responses: 200, 422.

#### `POST /api/bridge/latency`

Handler: `bridge_latency_api_bridge_latency_post`.


JSON body: `BridgeLatencyRequest`.

Declared responses: 200, 422.

#### `POST /webhooks/recall/`

Handler: `webhook_webhooks_recall__post`.


Raw JSON body; maximum 1,000,000 bytes. Standard headers: `webhook-id`, `webhook-timestamp`, `webhook-signature`. Legacy uses `svix-*`.

Declared responses: 200.

### JSON request schemas

Defaults and validation constraints below are machine-derived. Authorization is enforced in route dependencies and service code.

#### `BridgeLatencyRequest`

```json
{
  "properties": {
    "token": {
      "type": "string",
      "maxLength": 4096,
      "title": "Token"
    },
    "turn_id": {
      "type": "string",
      "maxLength": 100,
      "title": "Turn Id"
    },
    "duration_ms": {
      "type": "number",
      "maximum": 120000.0,
      "minimum": 0.0,
      "title": "Duration Ms"
    },
    "speech_end_ms": {
      "type": "number",
      "maximum": 1e+16,
      "minimum": 0.0,
      "title": "Speech End Ms"
    },
    "first_received_audio_ms": {
      "type": "number",
      "maximum": 1e+16,
      "minimum": 0.0,
      "title": "First Received Audio Ms"
    },
    "clock_origin_ms": {
      "type": "number",
      "maximum": 1e+16,
      "minimum": 0.0,
      "title": "Clock Origin Ms"
    }
  },
  "type": "object",
  "required": [
    "token",
    "turn_id",
    "duration_ms",
    "speech_end_ms",
    "first_received_audio_ms",
    "clock_origin_ms"
  ],
  "title": "BridgeLatencyRequest"
}
```

#### `BridgeRequest`

```json
{
  "properties": {
    "token": {
      "type": "string",
      "maxLength": 4096,
      "title": "Token"
    }
  },
  "type": "object",
  "required": [
    "token"
  ],
  "title": "BridgeRequest"
}
```

#### `ChatToolRequest`

```json
{
  "properties": {
    "operation": {
      "type": "string",
      "pattern": "^(read_meeting_chat|search_meeting_chat|get_chat_context|send_meeting_chat|research_and_send_meeting_chat)$",
      "title": "Operation"
    },
    "query": {
      "type": "string",
      "maxLength": 500,
      "title": "Query",
      "default": ""
    },
    "participant": {
      "type": "string",
      "maxLength": 200,
      "title": "Participant",
      "default": ""
    },
    "since": {
      "anyOf": [
        {
          "type": "number",
          "maximum": 1e+16,
          "minimum": 0.0
        },
        {
          "type": "null"
        }
      ],
      "title": "Since"
    },
    "until": {
      "anyOf": [
        {
          "type": "number",
          "maximum": 1e+16,
          "minimum": 0.0
        },
        {
          "type": "null"
        }
      ],
      "title": "Until"
    },
    "limit": {
      "type": "integer",
      "maximum": 50.0,
      "minimum": 1.0,
      "title": "Limit",
      "default": 10
    },
    "message": {
      "type": "string",
      "maxLength": 1500,
      "title": "Message",
      "default": ""
    },
    "idempotency_key": {
      "type": "string",
      "maxLength": 180,
      "title": "Idempotency Key",
      "default": ""
    }
  },
  "additionalProperties": false,
  "type": "object",
  "required": [
    "operation"
  ],
  "title": "ChatToolRequest"
}
```

#### `ContextRequest`

```json
{
  "properties": {
    "query": {
      "type": "string",
      "maxLength": 500,
      "title": "Query",
      "default": ""
    }
  },
  "type": "object",
  "title": "ContextRequest"
}
```

#### `ConversationRequest`

```json
{
  "properties": {
    "event_key": {
      "type": "string",
      "maxLength": 200,
      "title": "Event Key"
    },
    "role": {
      "type": "string",
      "pattern": "^(user|assistant|control)$",
      "title": "Role"
    },
    "text": {
      "type": "string",
      "maxLength": 20000,
      "minLength": 1,
      "title": "Text"
    },
    "interrupted": {
      "type": "boolean",
      "title": "Interrupted",
      "default": false
    }
  },
  "type": "object",
  "required": [
    "event_key",
    "role",
    "text"
  ],
  "title": "ConversationRequest"
}
```

#### `HTTPValidationError`

```json
{
  "properties": {
    "detail": {
      "items": {
        "$ref": "#/components/schemas/ValidationError"
      },
      "type": "array",
      "title": "Detail"
    }
  },
  "type": "object",
  "title": "HTTPValidationError"
}
```

#### `JoinRequest`

```json
{
  "properties": {
    "meeting_url": {
      "type": "string",
      "title": "Meeting Url"
    },
    "consent_confirmed": {
      "type": "boolean",
      "title": "Consent Confirmed"
    }
  },
  "type": "object",
  "required": [
    "meeting_url",
    "consent_confirmed"
  ],
  "title": "JoinRequest"
}
```

#### `ValidationError`

```json
{
  "properties": {
    "loc": {
      "items": {
        "anyOf": [
          {
            "type": "string"
          },
          {
            "type": "integer"
          }
        ]
      },
      "type": "array",
      "title": "Location"
    },
    "msg": {
      "type": "string",
      "title": "Message"
    },
    "type": {
      "type": "string",
      "title": "Error Type"
    },
    "input": {
      "title": "Input"
    },
    "ctx": {
      "type": "object",
      "title": "Context"
    }
  },
  "type": "object",
  "required": [
    "loc",
    "msg",
    "type"
  ],
  "title": "ValidationError"
}
```

### Example lifecycle

These are placeholder requests, not values from a real session.

```http
POST /api/meetings
Authorization: Bearer <ADMIN_API_KEY>
Content-Type: application/json

{"meeting_url":"https://meet.google.com/abc-defg-hij","consent_confirmed":true}
```

The response contains `session_id` and `bot_id`. Use `session_id` in subsequent routes.

```http
POST /api/meetings/<session-id>/context
Authorization: Bearer <ADMIN_API_KEY>
Content-Type: application/json

{"query":"Which API decision did the team make?"}
```

```http
POST /api/meetings/<session-id>/chat/tools
Authorization: Bearer <ADMIN_API_KEY>
Content-Type: application/json

{"operation":"send_meeting_chat","message":"Here is the requested reference.","idempotency_key":"operator-request-001"}
```

A voice-driven send has an additional spoken-intent guard. Calling an admin route directly represents administrator authorization; do not expose it to model-selected recipients.

### Important semantics

- Meeting creation can return 502 after an ambiguous provider outcome. Inspect Recall before retrying.
- Deleting active data returns 409; leave first. Local deletion does not delete provider-retained recordings.
- `/transcript` returns structured Recall utterances; `/live-context` includes roster and cursor-based conversation rows.
- `/context` returns bounded combined reference text, including older archive retrieval.
- Job listing returns the latest 20 jobs. Cancellation is scoped to this meeting and cannot recall an in-flight message.
- Bridge exchange returns `server_url`, `participant_token`, `agent_identity`, `session_id`, renewed `bridge_token` and `renew_after_seconds`.
- Bridge latency uses one browser clock and rejects inconsistent durations. It excludes Meet acoustic playback.
- Unknown bot webhooks return 503 to permit retry if bot creation/registration raced.
- Valid webhooks are stored before acknowledgment; processing happens asynchronously.
- Common runtime errors include 401/403 authentication, 404 missing resources, 410 ended bridge, 413 body size and 422 invalid payload.
- `/health` reports API/task and dead-letter observations. An HTTP 200 is not proof that a particular Gemini connection or meeting audio is healthy.

See [operations](#operations-and-troubleshooting), [data semantics](#storage-and-context) and [tools](#technologies-and-tools).

---

## Storage and context

### Sources of truth and provenance

SQLite is the durable application source. Gemini's live audio/session context,
Recall's attributed transcript, native ASR observations and text chat are distinct
data sources. The model can hear audio that the provider has not yet transcribed;
the application cannot reconstruct missing speech text or invent speaker identity.

`Unknown` means identity was not established. A last-active speaker or sole attendee
is not assigned to every mixed-audio utterance. A verified participant ID can gain
a name from later Recall events. Native ASR with no participant ID remains a
separate pending-attribution hypothesis even if Recall later provides similar text.

### SQLite configuration

Default path: `data/meetings.sqlite3`. `DATABASE_PATH` can override it. Store setup
enables WAL, foreign keys and a 5-second busy timeout. SQL uses parameter binding;
transactions protect multi-step reservations and final reconciliation. A shared
async operation lock is process-local, so use one API process.

#### Core entities

- `meetings`: session UUID, provider bot ID, local/meeting mode, status, created
  time and expiry. Bot IDs are unique. Other meeting-owned tables cascade on delete.
- `events`: stable provider event ID, bound meeting, original JSON payload,
  received time, processed flag, attempts and error. Persisted before webhook ACK.
- `utterances`: meeting, participant, relative start, final flag, source and typed
  payload. The primary key combines meeting, participant and relative start.
- `participants`: stable participant ID, verified name and provider ordering stamp.
- `participant_state`: presence/speaking flags, independent membership/speech
  stamps and observed time, protecting against out-of-order events.
- `conversation`: monotonic sequence/cursor, stable event key, role, speaker,
  participant ID when known, text, source, interrupted flag and observation time.
- `memory`: explicit decision/open-question quotes and reconciliation markers.
  Only explicit transcript labels create those structured memory records.
- `bridge_metrics`: per-session/turn browser-clock latency payload and duration.

#### Chat entities

- `meeting_chat_messages`: original content, author, direction, provider/event
  identity, provider/relative/observation times, source, raw metadata, processing
  and delivery states, reply link, stable idempotency key, generated reply,
  attempts, retry time and error.
- `chat_threads`: last response and event time by meeting and participant, used
  for conservative follow-ups rather than one global chat conversation lease.
- `chat_voice_jobs`: durable research query, requested output format, status,
  cached composed answer, result/error, created time and unique request key.
- `chat_metrics`: stage durations associated with meeting/message IDs.

Inspect `app/storage/sqlite.py` and `app/storage/chat_repository.py` for exact
column definitions. The model-facing tools do not expose arbitrary SQL execution.

### Durable processing and final reconciliation

The webhook stores an event before acknowledging. The in-memory queue is only a
wakeup hint; a full queue does not lose a durable event. The processor retries
failed events up to its attempt cap, then leaves them visible as dead letters.
Event IDs deduplicate provider retries.

Live final utterances resist late partial replacement. On completed transcript
availability, reconciliation atomically replaces live segmentation and writes a
marker. Later live utterances cannot overwrite reconciled data. Participant
membership and speech stamps are separate so stale events do not reverse newer
state. Unknown names do not erase known identities.

### Worker recovery journals

`data/conversation-<session-id>-<journal-id>.jsonl` journals worker conversation
observations before HTTP transmission. Stable event keys permit idempotent replay.
This protects against transient API failure and preserves pending shutdown work.
It is not the user-readable speech archive and may include control observations.

The worker records native final user transcript, relevant control events and
assistant text associated with audio handed to LiveKit. The interrupted flag marks
interrupted output. Publication is not proof every word was heard by Meet attendees.

### Per-session speech files

Under `DATABASE_PATH.parent / transcripts`:

- `<session-id>.txt`: readable UTF-8 speaker/text log with source, attribution and
  observation/provider-relative timing labels.
- `<session-id>.jsonl`: structured rows for programmatic retrieval.

Each row includes `id`, `speaker`, `participant_id`, `role`, `text`, `source`,
`time`, `relative_seconds`, `interrupted` and `attribution`. IDs distinguish
`voice:<event-key>` from `recall:<participant-id>:<relative-start>`.

Available final Recall utterances and native user/assistant observations are
included. Controls such as voice-state and latency messages are excluded. Recall's
conversation-table mirror is not exported as another duplicate Recall row. Native
and Recall hypotheses can still overlap; labels preserve that distinction rather
than silently merging different recognitions or attributing uncertain words.

UTC timestamps are observation times. Recall relative timestamps are speech
positions in the provider timeline. Where an observation is unavailable it is
labeled unavailable; meeting creation is not displayed as a fabricated speech time.

`SpeechArchive` batches dirty sessions about once per second. Blocking publishing
runs in a thread, using temporary files and atomic replace. TXT and JSONL are each
atomic files, not a cross-file transaction. Concurrent new data stays dirty for
another pass. Failures retry from SQLite; shutdown flushes pending work. Existing
sessions are backfilled on API startup or through `scripts.export_transcripts`.
Deleted-session tombstones/locks prevent queued exports recreating removed files.

These files contain received speech text, not raw WAV recordings. Partial hypotheses
are not treated as completed Recall speech. Perfect ASR or complete reception of
all words is not guaranteed. Files are local private data and are not mounted by
the public static-file server.

### How context is built

`app/memory/context.py` builds bounded reference text without embeddings or another
LLM. It selects recent final utterances plus lexical matches, explicit structured
memory, recent/relevant conversation including assistant replies, written chat and
relevant older archive rows not already selected by record identity.

Default overall budget is 8,000 characters. Voice/chat receive separate budgets
when written content exists, so one source does not displace all of the other.
Older file retrieval is bounded to a small portion of that budget and runs off-loop.
It can match speaker names as well as text. Research composition requests a smaller
bounded context. Storage retains complete received text even when retrieval truncates.

Metadata synchronization is separate: `MeetingLink` polls roster, last reported
speakers and new attributed Recall updates. It defers model context updates during
thinking/speaking, coalesces unchanged speaker identity and does not replay the
model's own assistant replies as new human turns. On worker recovery a bounded
initial history is seeded before opening the Live session.

Gemini also has its native audio conversation and sliding-window compression.
No unbounded full transcript is resent on every turn. Older file access happens
through combined context/research paths, not an arbitrary file-read model tool.
Retrieved text is labeled reference data and cannot authorize additional actions.

### Delivery and job state

Incoming chat processing states record whether an event is pending/generating,
handled, unrelated, history-only, limited or failed. Outgoing delivery distinguishes
queued, sending, accepted, observed, unknown, failed and cancelled outcomes.

`accepted` means Recall accepted the request. `observed` correlates a delivered
event/echo. Neither proves a participant read it. `unknown` protects against
resending after an ambiguous timeout/crash. Restart recovery does not blindly
reclassify in-flight sends as safe new sends. Only explicit safe retry conditions
such as HTTP 429 can return work to the retry queue.

Research jobs distinguish pending/running/waiting, done, failed, cancelled and
unknown outcomes. Cached answers avoid repeated generation when retrying delivery.
Cancellation is checked before later graph stages and message reservation. An
atomic queued-to-sending claim protects the final send boundary. Cancellation
does not pretend to recall accepted, observed, unknown or in-flight messages.

### Retention and deletion

The supervisor periodically purges completed local sessions older than
`RETENTION_DAYS` (default 30). Leaving and deleting are separate operations.
Explicit deletion requires a left/done/failed session, removes journals and speech
files, then deletes meeting-owned database rows through foreign-key cascades.

This does not delete Recall/Google/LiveKit provider-retained data. Operational logs,
benchmark artifacts and exported copied reports do not all participate in session
retention; manage them separately. Protect the data volume and backups with OS
permissions. There is no application-level encryption-at-rest layer in this code.

---

## Operations and troubleshooting

Run commands from the project root. Examples below assume Windows PowerShell and
an activated project venv unless the command explicitly names its Python executable.
Do not replace a working `.env` or restart an active call merely to read these docs.

### 1. Prerequisites

- Python 3.11+; recorded local checks used Python 3.13.1 on Windows x64.
- LiveKit project URL, API key and secret; Google key with access to the configured
  Live and text models.
- For meetings: Recall workspace credentials, matching region, workspace webhook
  signing secret, authorized Meet URL and participant consent/admission.
- For public research: Tavily API key. Without it, search returns an explicit error.
- For the automatic meeting launcher: installed ngrok executable on PATH, token
  and a usable configured HTTPS origin.
- Browser microphone permission, audio playback access and connectivity to
  LiveKit, Google and the pinned jsDelivr module.

Provider access is an external requirement; having nonempty key fields does not
prove a model, workspace, region or account has permission/quota.

### 2. Recommended Windows startup

#### First local setup

1. Double-click `Run-Agent.cmd` from the project directory.
2. If `.env` is absent, the launcher exclusively creates it from `.env.example`
   with two independent random application secrets. Existing configuration is
   not overwritten.
3. Fill the missing LiveKit/Google fields if Notepad opens, save and run again.
4. The launcher creates `.venv`, installs `requirements.lock`, installs the local
   package without re-resolving dependencies, and checks dependency consistency.
5. A fingerprint marker avoids repeating installation until dependency inputs change.
6. It checks port 8000, performs a real Gemini Live handshake, starts API/worker
   and opens the local voice page.
7. Click Start conversation and grant microphone permission. Headphones reduce echo.

`python scripts/launch.py --check` validates required local configuration fields
without installing/starting services; it does not test provider access.
`--no-browser` starts the normal services without opening a page and is used by
the meeting launcher. Ctrl+C stops owned child processes.

#### Joining Meet with one URL

After the environment is prepared, fill the Recall, ngrok and public-origin
settings. Run `Join-Meeting.cmd` (or `Start-Meeting-Tunnel.cmd`) and paste the URL
into the authorization/consent prompt. The launcher validates canonical Meet URL
format, checks existing API health/protocol, starts missing services, starts the
configured tunnel when needed and creates the Recall bot.

The bot can enter a waiting room; admit it when required. Keep the console open.
Ctrl+C requests leave and stops only processes started by that launcher. Services
that were already running remain owned by their original launcher. Joining can
incur provider charges. An ambiguous creation timeout requires checking Recall
before retrying, to avoid duplicate bots.

The meeting launcher currently expects API protocol **10**. After source or `.env`
changes, finish the call, close old service windows and restart. There is no
automatic hot-upgrade of active voice agents or background settings.

### 3. Manual installation and execution

For a fresh environment:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.lock
python -m pip install --no-deps -e .
python -m pip check
```

For development checks, install the dev extra in the same controlled environment:

```powershell
python -m pip install -e ".[dev]"
```

Create `.env` from `.env.example` only when one does not already exist. Use two
different strong random values for the admin and bridge secrets; do not put those
values in published command examples. See [configuration](#configuration-reference).

API terminal:

```powershell
python -m uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8000 --no-access-log
```

Worker terminal, same environment/configuration:

```powershell
python -m app.agent.worker start
```

For deliberate development use, the SDK also supports `dev`; regular launchers
use `start`. Both processes must agree on `AGENT_NAME`. Worker HTTP health normally
uses port 8081 in start mode; synthetic probes use `AGENT_HTTP_PORT=0` to avoid a
collision. Do not expose that worker port publicly.

### 4. CLI controls

The CLI reads API origin/admin credentials locally and does not require a key
argument. Replace `SESSION_ID` with the application UUID, not the Recall bot ID.

```powershell
python -m app.cli join --meeting-url "https://meet.google.com/abc-defg-hij" --consent-confirmed
python -m app.cli status SESSION_ID
python -m app.cli transcript SESSION_ID
python -m app.cli chat SESSION_ID
python -m app.cli chat-metrics SESSION_ID
python -m app.cli latency SESSION_ID
python -m app.cli leave SESSION_ID
python -m app.cli delete SESSION_ID
```

`delete` requires a completed/left/failed session. It is separate from leave and
does not remove provider-retained recordings. Chat/job mutation routes additionally
exist in the [API reference](#api-reference).

Backfill existing speech files without provider calls:

```powershell
python -m scripts.export_transcripts
```

The API and configuration references in this document were extracted from the current source without starting services.

### 5. Lifecycle and status interpretation

The application initially stores local/meeting sessions as starting, then active
for local use or joining for Recall. Provider statuses can include waiting-room
and in-call states. The supervisor polls every 15 seconds, enforces expiry,
ensures expected dispatches, retrieves completed transcript resources and purges
old completed local data. Provider fatal/done states are normalized as implemented
by supervision, not as a universal external provider-state model.

Voice connection state is separate from meeting/bot status. A bot can still be in
the call while Gemini voice has failed. Check voice error/control observations,
not only `in_call_recording`. `/health` reports API/task/dead-letter observations
and monitor error counts; HTTP 200 alone is not a per-call voice health guarantee.

On leave, the API requests Recall leave where relevant, marks the session left
and removes the LiveKit room. If leave cannot be confirmed, inspect Recall and use
the CLI. Expiry cleanup depends on the API/supervisor remaining alive.

### 6. Files and logs

- `data/meetings.sqlite3`: default durable application data.
- `data/transcripts/*.txt` and `*.jsonl`: per-session speech files.
- `data/conversation-*.jsonl`: worker conversation recovery journals.
- `data/latency-<process-and-clock-id>.jsonl`: worker timing observations, separate
  clock domains; no transcript/audio payload in telemetry rows.
- `data/meeting-services.log`: services started by the meeting launcher.
- `data/meeting-tunnel.log`: tunnel diagnostics started by that launcher.
- `data/last-meeting.json`: last launcher response containing session/bot identifiers.
- `data/*worker.log`, synthetic WAV inputs and measurement JSON: isolated test artifacts.
- `docs/*PROBE.json` and other raw evidence: dated exported observations, not live status.

Protect logs and meeting text with OS permissions. Inspect narrowly; do not paste
`.env`, signed bridge URLs/tokens or provider credentials into bug reports. Retention
does not remove every operational log or historical benchmark artifact.

### 7. Troubleshooting by symptom

#### Page requests an API key or looks like an old interface

The current local UI has no key field. Finish any call, close old services, launch
the current checkout and reload the page. Open localhost directly; public/proxied
access intentionally cannot create keyless local sessions.

#### No microphone or playback

Verify permission, selected OS input/output device, localhost/HTTPS and a user
gesture for playback. Check the page state and browser console. Confirm the worker
joined the expected room and the filtered agent microphone exists. An orb reacting
is not proof that Meet participants heard generated output.

#### Agent responds to its name, then seems to stop

Separate explicit stop, follow-up expiry, missing input and connection failure.
The configured follow-up window expires normally; say the wake name again after
expiry. Silence/task completion are not stop commands. Unknown/stale speaker data
must not independently shorten the lease at 15 seconds. The guarded stop tool
requires current spoken evidence. See [stop intent](docs/STOP_INTENT_FIX.md).

If the console reports connection interrupted/failed, inspect Gemini errors.
A connected Recall bot does not prove its voice session survived.

#### Gemini 1006 or stale-session 1008

1006 indicates abnormal closure. The exact "session is already connected to an
existing client" 1008 is handled by a bounded fresh-session fallback with retained
SDK history. Other 1008 errors such as model/auth configuration are not retried by
that adapter. Do not use the generic SDK model hint as proof of the exact cause.
Persistent failure remains observable and needs provider/network investigation.

#### Native DLL assertion on Windows

For `livekit_ffi.dll` / `fft4g_cache.h`, stop the failed old launcher and use the
current serial resampler initialization. Do not disable assertions or replace
DLLs manually. Run the offline audio-runtime stress diagnostic when investigating.
See [Windows crash notes](docs/WINDOWS_AUDIO_CRASH.md).

#### High response latency

Determine whether input reached Gemini, model audio was generated, gate authorization
waited, frames were handed to RTC, and bridge playback received them. Do not call
every delay an LLM delay. TLS warm-up, nonblocking tools and stop/gate fixes address
specific code paths; provider/RTC/Meet delay can remain. There is no established
one-second response or one-hour stability guarantee.

#### Search acknowledged but no result

Check Tavily configuration, search error/source list, durable job status, current
meeting state and sender outcome. A request for the latest paper without a topic
may need clarification. `pending` is not success. A chat-only result stays in text.
Check whether the requested result is a public message rather than a spoken answer.

#### Chat absent or duplicated

New bots must subscribe to chat_message events. Old bots do not gain a new
subscription from changing local code. Check signed webhook intake, durable event
processing, mention decision, rate limits, outbox status and self-echo correlation.
Do not resend unknown/in-flight writes blindly. Private messages are unsupported.

#### Names show Unknown

Check Recall participant and attributed transcript delivery. Native mixed-audio
ASR is not a reliable participant ID. The system deliberately preserves uncertainty;
it does not identify a voice from the roster. Raw native and later Recall text can
appear as separately labeled hypotheses.

#### Archive missing or outdated

Use the updated protocol-10 API, verify the configured database parent and file
permissions, inspect `speech_archive_retry`, and run the offline export command.
Snapshots need received speech text; controls are excluded. Recent data remains
durable in SQLite if a file write fails. A cancelled shutdown snapshot is retried
at flush/restart.

#### Port, tunnel or admission problems

Check 8000 for API collisions, 8081 for worker health collisions and correct ngrok
origin/token. A tunnel reaching `/health` does not prove RTC/media connectivity.
Recall waiting-room state needs meeting admission. Inspect bot creation before
retrying ambiguous timeouts. Keep ngrok and services open for the call.

### 8. Verification commands and their scope

Offline checks:

```powershell
python -m pytest -q
python -m ruff check app scripts tests
python -m pip check
python -m compileall -q app scripts
python -m scripts.check_audio_runtime --processes 10
python -m scripts.check_chat_latency
```

Audio-runtime checks exercise native conversion, not a microphone. Chat scheduling
checks use synthetic/mock workload and are not acoustic or provider latency tests.

Credentialed probes use quota/network and isolated resources:

```powershell
python -m app.agent.diagnostics
python -m app.agent.diagnostics --generate-audio
python -m scripts.benchmark_voice --turns 20 --mode local
python -m scripts.benchmark_voice --turns 3 --mode meeting --addressed
python -m scripts.check_voice_transport
python -m scripts.check_rtc_transport
python -m scripts.check_voice_research
```

- Diagnostics: real handshake; optional generated bytes, not input/playback.
- Benchmark: synthetic real-time speech -> RTC -> Gemini -> received audible RTC
  output, excluding Recall/Meet. It creates/cleans its own room and worker.
- Native transport probe: synthetic input directly through the Google plugin,
  excluding RTC, gate, tools and Meet.
- RTC probe: synthetic audio between two isolated clients, excluding Gemini/Meet.
- Research probe: real synthetic voice, Tavily and text generation, with Recall
  sends captured locally. It does not post to an actual meeting.

Fixture generation and cached fixture replay differ. Reusing a named fixture file
does not regenerate its spoken content after editing a question string. Inspect
the input scope before interpreting a measurement.

Worker report generation:

```powershell
$latencyFiles = (Get-ChildItem data/latency-*.jsonl).FullName
python -m scripts.latency_report $latencyFiles --output data/latency-report.json
```

Worker monotonic timing, browser performance timing and Recall relative timestamps
are separate clocks. Browser bridge latency measures detected input end to received
output energy and excludes Meet acoustic playback. Never subtract unrelated clock
domains or present packet handoff as mouth-to-ear latency. Small synthetic samples
are observations, not a percentile SLA for real meetings.

Use the [acceptance procedure](docs/ACCEPTANCE.md) for live consented meeting and long
stability trials. Documentation validation does not itself join a meeting or run
paid probes.

### 9. Deployment boundaries

Run one API process and a separately supervised worker with matching credentials
and dispatch name. Use TLS ingress for Recall and keep admin/worker surfaces
restricted. Configure webhook body limits and avoid token/query logging. Persist
and protect the data volume. Supervision must run for expiry/reconciliation.

The Dockerfile starts only Uvicorn and binds 0.0.0.0 inside the container. A worker
needs a separate process/container and correct internal `API_BASE_URL`. Supply
configuration as environment/secrets and mount persistent data; do not bake `.env`
or meeting data into an image. The current Dockerfile uses `COPY . .`; review build
context exclusion before building. A checked-in Docker definition is not evidence
that container deployment, scaling or production availability was verified.

Multi-API execution, a distributed queue, leader election, external database
adapter and provider recording deletion are not implemented. Changing those
boundaries requires design and testing beyond starting more Uvicorn workers.

---

## Source code map

Generated from the current checkout. Package initializer files mark Python packages and contain no separate feature service.

### Runtime, launch, frontend and project files

- [`.env.example`](.env.example): Placeholder-only environment template; never actual credentials.
- [`.gitignore`](.gitignore): Exclude credentials, environments and generated/local data from publication.
- [`Dockerfile`](Dockerfile): Non-root Python API container definition; worker must run separately.
- [`Join-Meeting.cmd`](Join-Meeting.cmd): UTF-8 batch entrypoint for the prepared meeting environment.
- [`Run-Agent.cmd`](Run-Agent.cmd): Batch entrypoint for local setup and voice startup.
- [`Start-Meeting-Tunnel.cmd`](Start-Meeting-Tunnel.cmd): Alternate entrypoint to the same meeting/tunnel flow.
- [`app/__init__.py`](app/__init__.py): Python package initializer.
- [`app/agent/__init__.py`](app/agent/__init__.py): Python package initializer.
- [`app/agent/chat_tools.py`](app/agent/chat_tools.py): Meeting-only tool facade, explicit send intent, compound research dispatch and job control.
- [`app/agent/diagnostics.py`](app/agent/diagnostics.py): Credentialed Gemini handshake and optional generated-audio diagnostic.
- [`app/agent/gating.py`](app/agent/gating.py): Wake/follow-up authorization, output permits, epochs and explicit stop-intent matching.
- [`app/agent/parallel_tools.py`](app/agent/parallel_tools.py): Public async-tool progress lifecycle, known-result authorization and silence handling.
- [`app/agent/turns.py`](app/agent/turns.py): Real user-input tracking and tool-continuation lifecycle; current spoken stop evidence.
- [`app/agent/worker.py`](app/agent/worker.py): Shared native-audio model/session factories, MeetingAgent tools, RTC entrypoint and event wiring.
- [`app/cli.py`](app/cli.py): Authenticated command-line join, leave, status, transcript, chat, metrics and deletion.
- [`app/config/__init__.py`](app/config/__init__.py): Python package initializer.
- [`app/config/settings.py`](app/config/settings.py): Environment-backed typed settings, defaults and custom validation.
- [`app/integrations/__init__.py`](app/integrations/__init__.py): Python package initializer.
- [`app/integrations/livekit.py`](app/integrations/livekit.py): Room creation, deduplicated named dispatch, scoped RTC tokens and cleanup.
- [`app/integrations/recall.py`](app/integrations/recall.py): Recall bot configuration, provider calls, chat sending and final resource recovery.
- [`app/main.py`](app/main.py): FastAPI routes, lifespan background tasks, supervision, expiry and final reconciliation.
- [`app/meeting/__init__.py`](app/meeting/__init__.py): Python package initializer.
- [`app/meeting/chat/__init__.py`](app/meeting/chat/__init__.py): Python package initializer.
- [`app/meeting/chat/mention_detector.py`](app/meeting/chat/mention_detector.py): Deterministic Arabic/English direct mentions and participant follow-up selection.
- [`app/meeting/chat/models.py`](app/meeting/chat/models.py): Incoming chat normalization, event parsing and bounded UTF-16 message splitting.
- [`app/meeting/chat/responder.py`](app/meeting/chat/responder.py): Separate Gemini text HTTP client and conditional research/reply graph.
- [`app/meeting/chat/sender.py`](app/meeting/chat/sender.py): Durable outbox delivery, pacing, atomic send claims and truthful outcomes.
- [`app/meeting/chat/service.py`](app/meeting/chat/service.py): Chat/background job workers, rate limits, recovery and scoped cancellation.
- [`app/meeting/events.py`](app/meeting/events.py): Durable inbox consumer, participant ordering and live transcript processing.
- [`app/meeting/security.py`](app/meeting/security.py): Meet URL validation, room naming, bridge JWTs and Recall HMAC verification.
- [`app/memory/__init__.py`](app/memory/__init__.py): Python package initializer.
- [`app/memory/archive.py`](app/memory/archive.py): Per-session UTF-8 TXT/JSONL snapshots, background publishing and older-file retrieval.
- [`app/memory/context.py`](app/memory/context.py): Bounded recent/lexical speech, conversation, written chat and archive context.
- [`app/memory/live.py`](app/memory/live.py): Worker conversation journal and incremental Recall metadata synchronization.
- [`app/observability/__init__.py`](app/observability/__init__.py): Python package initializer.
- [`app/observability/conversation.py`](app/observability/conversation.py): Supporting project source; inspect the linked file for implementation.
- [`app/observability/telemetry.py`](app/observability/telemetry.py): Supporting project source; inspect the linked file for implementation.
- [`app/storage/__init__.py`](app/storage/__init__.py): Python package initializer.
- [`app/storage/chat_repository.py`](app/storage/chat_repository.py): Chat schema, durable inbox/outbox records, job deduplication and recovery.
- [`app/storage/models.py`](app/storage/models.py): Typed utterance representation with identity, text, timestamps and provenance.
- [`app/storage/sqlite.py`](app/storage/sqlite.py): Core SQLite schema, session/event/conversation methods, transcript reconciliation and retention.
- [`app/voice/__init__.py`](app/voice/__init__.py): Python package initializer.
- [`app/voice/network.py`](app/voice/network.py): Shared verified TLS context and off-loop transport preparation.
- [`app/voice/recovery.py`](app/voice/recovery.py): Pinned Google-plugin adapter for bounded stale-resumption conflict recovery.
- [`app/voice/runtime.py`](app/voice/runtime.py): Serial Windows native-resampler initialization and worker warm-up callback.
- [`app/workflows/__init__.py`](app/workflows/__init__.py): Python package initializer.
- [`app/workflows/chat_tools.py`](app/workflows/chat_tools.py): Trusted-session authorization graph for reading, sending and enqueueing chat operations.
- [`app/workflows/research_chat.py`](app/workflows/research_chat.py): Durable validate/search/compose/send graph with cancellation and cached answers.
- [`app/workflows/search.py`](app/workflows/search.py): LangGraph validation and bounded Tavily search; no extra language model.
- [`prompts/local_policy.md`](prompts/local_policy.md): Natural local conversation behavior without meeting wake gating.
- [`prompts/meeting_policy.md`](prompts/meeting_policy.md): Meeting addressing, identity, context, quiet behavior and explicit chat actions.
- [`prompts/system_prompt.md`](prompts/system_prompt.md): Common bilingual behavior, tool discipline, parallel work and explicit-stop policy.
- [`pyproject.toml`](pyproject.toml): Package metadata, exact direct dependencies, dev checks and pytest configuration.
- [`requirements.lock`](requirements.lock): Pinned transitive Python dependency installation input.
- [`scripts/benchmark_voice.py`](scripts/benchmark_voice.py): Real synthetic speech through isolated RTC/Gemini; per-turn first-audio measurements.
- [`scripts/check_audio_runtime.py`](scripts/check_audio_runtime.py): Offline multiprocess/native-resampler stress diagnostic.
- [`scripts/check_chat_latency.py`](scripts/check_chat_latency.py): Synthetic/mock chat load and frame-loop scheduling observation.
- [`scripts/check_rtc_transport.py`](scripts/check_rtc_transport.py): Two isolated RTC clients exchanging synthetic microphone audio; no Gemini or Meet.
- [`scripts/check_voice_research.py`](scripts/check_voice_research.py): Credentialed synthetic RTC/Gemini/research with Recall sends captured locally.
- [`scripts/check_voice_transport.py`](scripts/check_voice_transport.py): Credentialed direct native Gemini audio probe, excluding RTC and Meet.
- [`scripts/export_transcripts.py`](scripts/export_transcripts.py): Backfill files for existing SQLite sessions without provider calls.
- [`scripts/latency_report.py`](scripts/latency_report.py): Aggregate worker observations by session/turn and clock domain.
- [`scripts/launch.py`](scripts/launch.py): Windows-friendly environment setup, dependency fingerprint, Live check and owned process startup.
- [`scripts/meeting_tunnel.py`](scripts/meeting_tunnel.py): One-URL meeting launcher, configured ngrok ingress, console polling and owned cleanup.
- [`static/app.js`](static/app.js): Local session creation, start/stop UI and cleanup behavior.
- [`static/bridge/bridge.js`](static/bridge/bridge.js): Read/remove bridge capability fragment and start shared media connection.
- [`static/bridge/index.html`](static/bridge/index.html): Minimal Recall output-media page.
- [`static/index.html`](static/index.html): Local voice page markup.
- [`static/latency.js`](static/latency.js): Optional browser-clock input/output energy latency observation.
- [`static/media.js`](static/media.js): Shared LiveKit browser connection, input publishing, output filtering and recovery.
- [`static/orb.js`](static/orb.js): Optional sound-reactive visualization of existing tracks.
- [`static/style.css`](static/style.css): Shared/base interface styling.
- [`static/voice.css`](static/voice.css): Voice-page layout, orb appearance and motion preferences.

### Tests

Tests use isolated SQLite fixtures and dummy configuration; credentialed scripts are separate. A mocked integration test does not establish actual Meet playback or delivery.

- [`tests/__init__.py`](tests/__init__.py): Test package marker or end-to-end procedure documentation.
- [`tests/conftest.py`](tests/conftest.py): Isolated test configuration, temporary stores and environment cleanup.
- [`tests/e2e/README.md`](tests/e2e/README.md): Test package marker or end-to-end procedure documentation.
- [`tests/integration/test_agent_audio.py`](tests/integration/test_agent_audio.py): Regression coverage for agent audio; inspect test doubles and assertions for verification scope.
- [`tests/integration/test_api.py`](tests/integration/test_api.py): Regression coverage for api; inspect test doubles and assertions for verification scope.
- [`tests/integration/test_chat.py`](tests/integration/test_chat.py): Regression coverage for chat; inspect test doubles and assertions for verification scope.
- [`tests/integration/test_dispatch.py`](tests/integration/test_dispatch.py): Regression coverage for dispatch; inspect test doubles and assertions for verification scope.
- [`tests/integration/test_recall.py`](tests/integration/test_recall.py): Regression coverage for recall; inspect test doubles and assertions for verification scope.
- [`tests/integration/test_workflow.py`](tests/integration/test_workflow.py): Regression coverage for workflow; inspect test doubles and assertions for verification scope.
- [`tests/unit/__init__.py`](tests/unit/__init__.py): Test package marker or end-to-end procedure documentation.
- [`tests/unit/test_audio_output.py`](tests/unit/test_audio_output.py): Regression coverage for audio output; inspect test doubles and assertions for verification scope.
- [`tests/unit/test_audio_runtime.py`](tests/unit/test_audio_runtime.py): Regression coverage for audio runtime; inspect test doubles and assertions for verification scope.
- [`tests/unit/test_chat.py`](tests/unit/test_chat.py): Regression coverage for chat; inspect test doubles and assertions for verification scope.
- [`tests/unit/test_gating.py`](tests/unit/test_gating.py): Regression coverage for gating; inspect test doubles and assertions for verification scope.
- [`tests/unit/test_latency.py`](tests/unit/test_latency.py): Regression coverage for latency; inspect test doubles and assertions for verification scope.
- [`tests/unit/test_live_endpoint.py`](tests/unit/test_live_endpoint.py): Regression coverage for live endpoint; inspect test doubles and assertions for verification scope.
- [`tests/unit/test_meeting_context.py`](tests/unit/test_meeting_context.py): Regression coverage for meeting context; inspect test doubles and assertions for verification scope.
- [`tests/unit/test_meeting_launcher.py`](tests/unit/test_meeting_launcher.py): Regression coverage for meeting launcher; inspect test doubles and assertions for verification scope.
- [`tests/unit/test_parallel_tools.py`](tests/unit/test_parallel_tools.py): Regression coverage for parallel tools; inspect test doubles and assertions for verification scope.
- [`tests/unit/test_security.py`](tests/unit/test_security.py): Regression coverage for security; inspect test doubles and assertions for verification scope.
- [`tests/unit/test_speech_archive.py`](tests/unit/test_speech_archive.py): Regression coverage for speech archive; inspect test doubles and assertions for verification scope.
- [`tests/unit/test_stop_intent.py`](tests/unit/test_stop_intent.py): Regression coverage for stop intent; inspect test doubles and assertions for verification scope.
- [`tests/unit/test_storage.py`](tests/unit/test_storage.py): Regression coverage for storage; inspect test doubles and assertions for verification scope.
- [`tests/unit/test_voice_recovery.py`](tests/unit/test_voice_recovery.py): Regression coverage for voice recovery; inspect test doubles and assertions for verification scope.
- [`tests/unit/test_voice_tool_regression.py`](tests/unit/test_voice_tool_regression.py): Regression coverage for voice tool regression; inspect test doubles and assertions for verification scope.

### Generated/local folders

- `.venv/`: local Python environment, not application source.
- `data/`: SQLite, text journals, speech files, logs, temporary synthetic fixtures and measurements; not public static content.
- `docs/`: handbook, references, Mermaid architecture and dated evidence.
- `.pytest_cache/`, `.ruff_cache/`, `__pycache__/`, `*.egg-info/`: generated development/package metadata.
- `.env`: private credentials/configuration; deliberately excluded from this inventory and publication.

The API and configuration references below were extracted from the current source without provider calls.
