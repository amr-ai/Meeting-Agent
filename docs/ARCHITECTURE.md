# Implemented architecture

This document is the engineering reference for the code in this checkout. It
complements the user-facing [README](../README.md) with component ownership,
runtime sequences, data boundaries, and failure behaviour. It reflects the
current working tree, which may include changes not yet committed.

## 1. System shape

```mermaid
flowchart TB
    subgraph Providers["Meeting provider"]
        Meet[Google Meet / Zoom / Teams]
    end
    subgraph Recall["Recall.ai"]
        Bot[Meeting bot<br/>chat, transcript, participants, screen video]
        Media[Output Media webpage<br/>bridge or presentation viewer]
    end
    subgraph Local["Local Windows host"]
        API[FastAPI control plane<br/>app/main.py]
        Worker[LiveKit voice worker<br/>app/agent/worker.py]
        Store[(SQLite + JSONL<br/>data/)]
        Browser[Isolated Playwright browser<br/>app/browser/]
        Dash[Meeting Desk<br/>static/dashboard/]
        CLI[CLI / tunnel launcher<br/>app/cli.py, scripts/]
    end
    subgraph External["External services"]
        LK[LiveKit room + dispatch]
        Gemini[Gemini Live<br/>native audio]
        ChatText[Chat text model]
        Tavily[Tavily]
        PG[(Supabase / Postgres<br/>optional)]
    end

    Meet <--> Bot
    Bot <--> Media
    Media <--> LK
    LK <--> Worker
    Worker <--> Gemini
    Worker <--> API
    API <--> Store
    API <--> Browser
    CLI <--> API
    Dash <--> API
    Browser --> Media
    Worker --> ChatText
    Worker --> Tavily
    API <--> PG
```

There are two Python processes from one codebase:

| Process | Entry point | Owns |
|---|---|---|
| Control plane | `app/main.py` (`create_app`) | Sessions, dashboard, signed credentials, Recall webhooks, LiveKit rooms/dispatch, supervisor, chat, screen, browser, presentation, persistence |
| Voice worker | `app/agent/worker.py` (`cli.run_app`) | One Gemini Live `AgentSession` per dispatched room, wake/stop gate, tool authorization, native-audio output |

Browser JavaScript is limited to microphone acquisition, LiveKit WebRTC, track
selection, playback, reconnect, and latency probes. There is no Node backend,
frontend framework, or build pipeline. `package.json` only pins Playwright MCP
tooling.

## 2. Join and first turn

```mermaid
sequenceDiagram
    participant D as Meeting Desk / CLI
    participant A as FastAPI
    participant L as LiveKit
    participant R as Recall
    participant B as Bridge page
    participant W as Voice worker
    participant G as Gemini Live

    D->>A: join(link, persona, goal, consent_confirmed)
    A->>A: validate provider URL; create UUID session + canonical archive
    A->>L: ensure room and named dispatch (idempotent)
    A->>R: create bot with signed bridge URL as Output Media + webhooks
    R->>B: load Output Media webpage
    B->>A: POST /api/bridge/session (exchange URL-fragment capability)
    B->>L: publish input-SID, subscribe agent-SID
    L->>W: dispatch job with room identity/metadata
    W->>G: open native audio session with persona instructions
    W->>A: register worker / voice lease
    G-->>W: native audio
    W->>L: publish agent-SID
    L->>B: agent microphone track
    B->>R: playback into the meeting
```

Rules that matter here:

- `POST /api/dashboard/join` requires explicit `consent_confirmed`.
- The capability is a signed JWT in a URL **fragment**, exchanged by POST and
  checked against database status plus a hard expiry. It is renewed halfway
  through its lifetime (`BRIDGE_TTL_SECONDS`).
- LiveKit JWTs permit only microphone publish/subscribe inside one room; no
  data-channel or metadata mutation.
- The worker accepts a job only when room identity and metadata match the
  authorized session.
- Recall create timeouts are treated conservatively to avoid duplicate bots.
- The supervisor polls every 15 seconds: it re-ensures dispatch, observes
  Recall status, enforces expiry, deletes ended rooms, and fetches final
  transcript resources. It deliberately does **not** end paid meetings on an
  API restart; explicit **Leave** is the immediate cleanup path.

## 3. Voice turn lifecycle

```mermaid
flowchart TD
    In[Recall audio -> input track] --> Denoise[Local WebRTC denoiser]
    Denoise --> VAD[Gemini native VAD + LiveKit interruption]
    VAD --> Wake{Addressed to active persona<br/>or bounded follow-up?}
    Wake -- no --> Listen[Keep listening; no reply]
    Wake -- yes --> Final{Completed final transcript<br/>with matching epoch?}
    Final -- no --> Wait[Wait for provider speech-end<br/>or bounded candidate timeout]
    Wait --> Final
    Final -- yes --> Permit{One-response permit<br/>and tools allowed?}
    Permit -- no --> Deny[Reject output; emit telemetry]
    Permit -- yes --> Reply[Gemini native reply -> agent track]
    Reply --> Archive[Archive published reply with persona + interruption flag]
    Reply --> Stop{Explicit stop?}
    Stop -- yes --> Revoke[Revoke permits/tools, advance epoch,<br/>cancel tools, force interruption]
```

- Wake names, a 30-second follow-up window, and `MEETING_FOLLOWUP_UNTIL_STOP`
  keep one directed conversation open across pauses. Silence alone does not end
  it, and silence alone cannot authorise a new reply.
- An explicit stop revokes output/tool permission, advances the gate epoch,
  cancels pending tools, and invokes the SDK's force interruption. Silence
  survives normal turn resets and needs a fresh wake name.
- Duplicate transcript callbacks, activity hints, and tool-result IDs cannot
  grant a second spoken response.
- Speaker names are Recall metadata; identity is never inferred from mixed
  audio. A reported speaker is not proof of who is talking at this instant.
- Late final transcripts for an earlier utterance update stored memory without
  replacing the current question.

Audio path: browser microphone → LiveKit → Google plugin `RealtimeModel` →
LiveKit → browser speaker (local mode); or Meet → Recall Output Media → one
LiveKit microphone publication → `AgentSession` → agent microphone publication
→ Output Media audio element → Recall → Meet (meeting mode). Ordinary replies
are native Gemini audio; Recall transcription is a separate archival/metadata
path, not an external STT/TTS pipeline.

## 4. Events, transcript and memory

```mermaid
flowchart LR
    W[Recall webhook] --> H[Versioned HMAC verify<br/>5-minute replay window]
    H --> I[SQLite event inbox<br/>unique event IDs]
    I --> Q[Bounded wake-only queue]
    Q --> P[Event processor<br/>max 5 attempts, then dead letter]
    P --> S[(SQLite meetings, events,<br/>utterances, participants, memory)]
    S --> O[JSONL outbox<br/>stable event keys]
    O --> PG[(Supabase archive<br/>when consented)]
```

- The handler persists before acknowledging. A full queue wakes the consumer
  but never drops a durable event.
- SQLite uses WAL, parameterized SQL, a shared operation lock, and foreign-key
  cascades. Final utterances resist late partial updates; a completed Recall
  resource replaces live segmentation in one transaction, so different chunk
  boundaries do not create duplicates. Raw events remain an audit source.
- Transcript rows carry session/bot/participant IDs, verified speaker name or
  `Unknown`, words, relative start/end, source, final flag, provider event ID,
  and metadata. Participant snapshots use provider timestamps to reject stale
  updates; missing names never erase a known name.
- There are four distinct memory layers:

| Layer | Lifetime | Content |
|---|---|---|
| Gemini Live context | One model session; compressed | Native audio conversation, bounded updates from `live-context` |
| `meeting_context` retrieval | Per requested turn | Lexical matches and recent final turns, capped at 8,000 characters |
| SQLite + transcript files | `RETENTION_DAYS` (30) | Final speech, published replies, events, chat, participant state |
| Supabase archive | `SUPABASE_RETENTION_DAYS`, opt-in | Finalized text/metadata for consented logical meetings |

- Only explicit `Decision:` / `Open question:` labels become quoted structured
  memory. There is no speculative automatic summary or separate RAG service.
- `app/memory/live.py` polls an authenticated cursor outside the audio path,
  applies roster/speaker/chat-link updates as **metadata**, not as new spoken
  questions, and advances the cursor only after application.
- The local outbox writes before transmission and replays with stable keys
  after API outages or restarts; session deletion also removes outbox files.

## 5. Sequential persona handoff

```mermaid
sequenceDiagram
    participant U as Caller
    participant W as Active worker
    participant A as API coordinator
    participant R as Recall
    participant L as LiveKit
    participant N as Replacement worker

    U->>W: spoken handoff request
    W->>A: POST /api/meetings/{sid}/handoff
    A->>A: reserve canonical slot + replacement session
    A->>W: stop presentation, quiesce chat/jobs, close browser state
    A->>R: leave outgoing bot; poll until departure confirmed (~30 s)
    A->>L: delete room; wait for voice lease release (~12 s)
    A->>A: record transcript coverage gap; carry goal/context/project/participants
    A->>R: create replacement bot
    R->>A: admission events (up to ~60 s)
    A->>L: ensure replacement dispatch
    L->>N: dispatch with restored context
    N->>U: speak only when addressed by the new persona name
```

Implemented in `app/meeting/sequential.py`, `app/agent/persona_switch.py`,
`app/main.py`, and `static/dashboard/dashboard.js`. One logical meeting keeps a
single canonical ID; each persona transport has its own runtime session, bot,
room, and worker. Unresolved departure, bot creation, or voice shutdown keeps
the reservation in place. The dashboard exposes status and an explicit
`POST /api/dashboard/{sid}/recover` path; retries must not silently create a
second live bot.

## 6. Tools and observation

| Tool / subsystem | Path | Boundary |
|---|---|---|
| `web_search` | `app/agent/worker.py` → `app/workflows/search.py` | Compiled LangGraph `validate → search → END` → Tavily; explicit errors on failure; cancellation propagates |
| `meeting_context` | `app/memory/context.py`, `app/main.py` | Bounded retrieval from current and prior sessions; no growing transcript injection |
| Chat tools | `app/agent/chat_tools.py`, `app/workflows/chat_tools.py` | Read/search/summarise and send public chat only on an authorised spoken request |
| Research to chat | `app/workflows/research_chat.py` | Durable LangGraph job that posts to public meeting chat |
| Screen tools | `app/agent/screen_tools.py`, `app/screen/` | Recall H.264 frames → bounded cache → image evidence on request; passive vision opt-in |
| Browser tools | `app/agent/browser_tools.py`, `app/browser/voice_api.py` | Narrow action set, current snapshot versions and observed refs; serialized per meeting |
| Catalog tools | `app/agent/catalog.py`, `app/storage/catalog_sql.py`, `app/meeting/project_api.py` | Owner-scoped snapshot materialized into SQLite; read-only `SELECT`/`WITH` with authorizer, 0.5 s deadline, 25 rows, 16 KB output |
| Presentation tools | `app/agent/recall_share_tools.py`, `app/browser/recall_share.py` | Explicit spoken start/stop; three separate facts: Recall acceptance, viewer connection, rendered revision |

All model-facing page text, chat content, web results, and catalog rows are
untrusted reference data. Never instructions. Secrets are redacted from
generated replies and outbound chat.

## 7. Chat

`app/meeting/chat/` stores every Recall-delivered message, including messages
that do not mention the bot. Directed mentions and bounded follow-ups get an
automatic reply from the separate text model (`CHAT_MODEL`), while voice tools
can read, search, and summarise history. Sending rejects private recipients and
model-supplied meeting/chat IDs, splits UTF-16-safe chunks, and uses a durable
outbox plus idempotency keys. Durable research jobs survive worker restarts,
have cancellation endpoints, and are reconciled from provider artifacts after
the meeting ends.

## 8. Screen reading vs outgoing sharing

These are two different paths and must not be conflated:

```mermaid
flowchart LR
    subgraph In["Participant shares screen"]
        V[Recall H.264 websocket] --> C[Frame cache<br/>receiver + decoder]
        C --> SV[Requested vision workflow]
        SV --> G[Image into Gemini Live or separate vision model]
    end
    subgraph Out["Bot presents its own browser"]
        BW[Isolated browser] --> PNG[Latest 1280x720 PNG + revision]
        PNG --> WS[WebSocket to local / Recall viewer]
        WS --> ACK[Viewer renders exact revision -> ack]
        ACK --> Gate[Voice reply may be released]
        WS --> RS[Recall output_media screenshare]
    end
```

- Screen understanding requires `SCREEN_ENABLED=true` and
  `VISION_ENABLED=true`. `VISION_PASSIVE_ENABLED=false` keeps analysis
  on-request. A tool call or image enqueue is not proof that a human saw it.
- Outgoing sharing requires the full browser/presentation chain and a public
  HTTPS origin. `RecallScreenShares` owns a state machine
  (`IDLE/STARTING/ACTIVE/STOPPING/FAILED`), distinguishes provider acceptance
  from a connected viewer and a rendered revision, and revokes credentials on
  stop, expiry, disconnect, handoff, or meeting end. A viewer that never
  connects causes an automatic stop (`viewer_unavailable`).
- `participant_visibility` is always reported as `unverified`. Only an
  attendee can confirm what appears in Meet.

## 9. Browser sandbox and feature gates

```mermaid
flowchart LR
    S[SUPABASE_PERSISTENCE_ENABLED<br/>catalog + owner scope] --> M[BROWSER_MCP_ENABLED<br/>isolated Chromium]
    M --> V[BROWSER_VOICE_ENABLED<br/>spoken controls]
    V --> P[BROWSER_PRESENTATION_ENABLED<br/>local viewer]
    P --> R[RECALL_SCREENSHARE_ENABLED<br/>outgoing Meet share]
```

- One pinned Microsoft Playwright MCP server runs over stdio with an isolated
  Chromium (page JavaScript disabled, no remote assets, downloads, or live
  network). Only an allowlisted MCP tool set is accepted.
- Approved GitHub HTML is fetched with verified TLS, restricted to public
  HTTPS/IPv4 destinations, and redirect-checked. One browser is created on
  demand per canonical meeting.
- Voice actions require current snapshot versions and observed element refs;
  uncertain work is cancelled on stop or disconnect. Page text is evidence,
  not instruction.
- The presentation viewer receives one latest frame per meeting with an
  8-byte revision prefix. Slow viewers get only the newest frame; the voice
  gate can hold a reply until the exact revision is acknowledged.

## 10. Persistence ownership

| Data | Authoritative store | Notes |
|---|---|---|
| Live sessions, Recall IDs, webhook inbox, events, utterances, participants, chat | SQLite (`data/meetings.sqlite3`) | WAL, lock, durable inbox, retention |
| Logs, latency, transcripts, conversation outbox | JSONL under `data/` | Observation timestamps preserved; replay with stable keys |
| Projects, profiles, canonical meetings, consented meeting data | Private `meeting_app` Postgres schema | Owner-scoped, RLS, non-owner runtime role; app adds scope checks |
| Browser frames | In-memory presentation channels | Latest frame only; no history |

SQLite remains authoritative for live state. The Postgres repository is an
archive/sync target with its own retrying outbox, not a drop-in replacement for
the SQLite repository: a full swap would still require implementing the
session/event transaction methods. If Postgres is unavailable, live meetings
without a new project selection continue and queued writes survive restart;
project/profile CRUD requires the database. Rollback is a flag flip plus
restart; no schema data is dropped.

## 11. Security boundaries

| Boundary | Mechanism |
|---|---|
| Dashboard | Loopback only; origin plus `X-Meeting-Dashboard: 1` for writes |
| Backend API | `ADMIN_API_KEY` bearer; owner-scoped meeting/project queries |
| Bridge | Signed capability in URL fragment, POST exchange, DB status, hard expiry, renewal |
| Video socket | Separate signed token |
| Recall webhooks | Versioned HMAC, replay tolerance, constant-time compare |
| LiveKit | Scoped room JWTs; microphone publish/subscribe only |
| Meeting URLs | Per-provider validation; host admission still applies |
| Chat send | No private recipients, no model-supplied IDs, rate limits, redaction |
| Browser | Registered public GitHub resources only; sandbox + offline page |
| Presentation | Short-lived ticket bound to session/canonical meeting; immediate revocation |

## 12. Failure and recovery summary

| Failure | Behaviour |
|---|---|
| API outage with worker running | Local outbox keeps writing; replays with stable event keys after recovery |
| Gemini connection interruption | `RecoveringRealtimeModel` retries; bounded context snapshot restores state |
| Recall webhook retry | Unique event IDs and durable inbox make processing idempotent |
| Postgres unavailable | Live meeting continues; pending archive writes remain queued |
| Viewer never connects | Share stops with `viewer_unavailable`; voice remains available |
| Unresolved persona handoff | Reservation held; dashboard recovery, no silent replacement bot |
| Session expiry | Supervisor ends logical meeting, cleans room, archives artifacts |
| Port conflict / unhealthy service | Launcher supervises both processes and restarts only the failed one |

## 13. Observability and honest limits

Worker telemetry uses a bounded queue and JSONL writer per process, with clock
IDs separating monotonic domains. Metrics and errors contain no transcript or
audio payloads. Browser playback notices are local console observations and
are not combined with worker clocks. Latency probes measure browser-clock
speech-end-to-first-audio, not physical mouth-to-ear timing.

- Native Gemini context cannot guarantee perfect verbatim recall of unlimited
  meetings; older discussion is retrieved in bounded chunks.
- The wake gate has documented race and acoustic boundaries; acoustic stop
  behaviour needs live-meeting acceptance testing.
- Recall exposes only the chat, speech, and media its bot actually received;
  host controls and organisation policies can block admission or chat.
- A successful tool call, image enqueue, or rendered local frame does not prove
  a remote participant heard or saw the result.
- No credentialed end-to-end provider run is recorded in this repository.

## 14. Detailed documents

- [README](../README.md) — user guide, quick start, feature switches
- [Supabase setup](SUPABASE.md) — catalog, consent, archive, retention
- [Sequential persona switching](SEQUENTIAL_PERSONA_SWITCHING.md) — handoff and simulation
- [Browser MCP](BROWSER_MCP.md) — pinned Playwright setup and sandbox
- [Browser voice](BROWSER_VOICE.md) — spoken controls
- [Browser presentation](BROWSER_PRESENTATION.md) — viewer and frame acknowledgment
- [Recall screen sharing](RECALL_SCREEN_SHARING.md) — outgoing Meet share
- [Meeting chat](MEETING_CHAT.md) — chat tools, jobs, rate limits
- [Limitations](LIMITATIONS.md) — known boundaries
- [Acceptance](ACCEPTANCE.md) and [Test report](TEST_REPORT.md) — verification status
