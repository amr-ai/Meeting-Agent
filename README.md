# Meeting Voice Agent

Meeting Voice Agent joins **Google Meet, Zoom, and Microsoft Teams** as one of four
AI teammates. The active persona speaks Egyptian Arabic or English, answers from
live and stored meeting context, and can search the web, use meeting chat, inspect
a participant's shared screen, browse an approved GitHub repository, and present
that browser into a Google Meet — but only when a participant explicitly asks.

> **Scope of this document.** Everything below describes the implemented local
> system. Offline tests and local provider simulations exist; real provider
> meetings, acoustic stop behaviour, and what remote participants actually see
> still need a supervised pilot. See [Known limits](#known-limits).

## At a glance

| | |
|---|---|
| **Meeting platforms** | Google Meet, Zoom, Microsoft Teams (`web_4_core` Recall bots); host admission may be required |
| **Personas** | Khaled, Mariam, Youssef, Adam — distinct voices and Egyptian Arabic styles |
| **Voice** | Gemini Live native audio over LiveKit; Recall supplies meeting media and events |
| **Control** | Loopback-only dashboard, CLI, and spoken commands with a wake name |
| **Live state** | SQLite plus JSONL transcript/conversation files under `data/` |
| **Optional state** | Supabase/Postgres catalog and consented meeting archive (off by default) |
| **Optional tools** | Web search, meeting chat, screen reading, GitHub browsing, Meet presentation |

## Agent capabilities

1. **Joins different meeting platforms** — enters Google Meet, Zoom, or Microsoft
   Teams as a named bot and supplies its own audio, chat, and event stream.
2. **Multiple characters** — Khaled, Mariam, Youssef, and Adam each have a
   distinct voice, role, and conversational style; pick one when inviting.
3. **Voice-only, when addressed** — no typing required. It listens continuously
   but speaks only after a caller says its name; follow-ups from that caller
   stay open across pauses, and an explicit stop returns it to listening mode.
4. **Database control** — with Supabase enabled it answers questions about saved
   projects, profiles, and links by writing fresh **read-only, owner-scoped**
   SQL queries (25 rows, 16 KB, 0.5 s limits). It cannot write or delete records.
5. **Understands what someone points at** — on request it reads a participant's
   shared screen and follows highlighted sections of an approved project page,
   then describes what is actually visible.
6. **Shares its own screen** — broadcasts the isolated browser viewport into a
   Google Meet through Recall `output_media`; start and stop are voice-driven,
   and the viewer must acknowledge a rendered frame before narration.
7. **Switch characters mid-meeting** — ask the active teammate to hand over;
   the API waits for the old bot to leave before inviting the replacement and
   carries context, goal, project scope, and browser state across.
8. **Also available** — Tavily web research, meeting-chat reading/sending,
   bounded history retrieval, and offline browsing of registered GitHub repos.

## Quick start (Windows)

### 1. Prerequisites

| Requirement | Used for |
|---|---|
| Python 3.11+ (3.13 recommended) | API service, voice worker, tests |
| Google Gemini API access | Native realtime voice and the separate chat text model |
| LiveKit project | Audio transport between the bridge and the Python worker |
| Recall.ai account + API key | Meeting bot, chat, transcription, participant events, screen media |
| ngrok auth token | Public HTTPS origin required by Recall webhooks and the media bridge |
| Node.js + locked Playwright/Chromium | Only for optional project browsing and browser tests |
| PostgreSQL/Supabase | Only for optional persistent catalog and meeting archive |

### 2. Launch

1. Run `Start-Meeting-Tunnel.cmd`.
2. On first use it creates `.env` from [.env.example](.env.example), generates
   `ADMIN_API_KEY` and `BRIDGE_SIGNING_SECRET`, and installs the locked Python
   dependencies. Fill in the credentials and run it again.
3. Leave the command window open. It supervises the API and voice worker, starts
   an HTTPS ngrok tunnel, and opens the local dashboard at `/dashboard` on the
   port from `API_BASE_URL` (default `8000`).
4. In the dashboard: choose a persona, paste the meeting link, optionally add a
   meeting goal, and confirm participant consent before joining.
5. Admit the bot from the lobby if asked, wait for its voice connection, then
   address it **by its own name** (for example, "Youssef"). Ask it to stop
   speaking to return to listening-only mode. Use **Leave** to end the meeting.

For terminal control and a live status/conversation feed instead of the
dashboard, run `.venv\Scripts\python.exe -m scripts.meeting_tunnel`.
Session lifetime defaults to two hours (`SESSION_MAX_SECONDS=7200`).

### 3. Example spoken requests

```text
"Khaled, summarise what has been said so far."          # meeting context
"Mariam, research this and post the result in chat."     # web research + chat
"What did we decide earlier?"                            # older discussion
"Look at the screen being shared and tell me what is on it."  # participant's screen
"Adam, open the GitHub repo for the Meeting Agent project."   # project browsing
"Present this page in the meeting."                      # outgoing Meet share
"Stop sharing the screen."                               # keep the voice call open
"Youssef, let Adam take over the meeting."               # persona handoff
```

Ordinary speech never triggers a tool by itself. Tools require an addressed,
completed spoken request from the current caller; web content, chat messages,
quotes, and another agent's output are treated as untrusted reference data.

## Features and switches

All optional features are **off by default**. Flags are additive: for example,
voice browsing needs the browser backend, voice control, *and* the Supabase
catalog. Restart the services after changing `.env`.

| Feature | What it does | Required settings | Details |
|---|---|---|---|
| Voice Q&A and meeting context | Wake-name dialogue, follow-ups, explicit stop, bounded history retrieval | Core credentials | [Speech reliability](#speech-reliability-and-memory) |
| Four personas + handoff | Voice handoffs with one bot at a time and carried-over context | Core credentials | [Sequential switching](docs/SEQUENTIAL_PERSONA_SWITCHING.md) |
| Meeting chat | Store all messages, auto-reply to directed mentions, read/search/summarise, send public messages on request, durable research jobs | `CHAT_AUTO_REPLY` (default `true`) | [Meeting chat](docs/MEETING_CHAT.md) |
| Web research | Tavily search through a validated LangGraph tool | `TAVILY_API_KEY` | [Search workflow](app/workflows/search.py) |
| Project/profile catalog | Owner-scoped GitHub resources and profiles in the dashboard; archived meeting history | `SUPABASE_PERSISTENCE_ENABLED`, `SUPABASE_DB_DSN`, `SUPABASE_OWNER_ID` | [Supabase setup](docs/SUPABASE.md) |
| Catalog questions by voice | Agent writes a fresh **read-only** SQL query over an owner-scoped snapshot (25 rows, 16 KB, 0.5 s limit) | Same Supabase flags | `app/agent/catalog.py` |
| Screen understanding | Inspect a participant's shared screen on request; optional research-to-chat | `SCREEN_ENABLED`, `VISION_ENABLED`, keep `VISION_PASSIVE_ENABLED=false` | [Screen sharing notes](docs/RECALL_SCREEN_SHARING.md) |
| Isolated project browser | Offline Chromium, JavaScript disabled, registered public GitHub pages only | `BROWSER_MCP_ENABLED` | [Browser MCP](docs/BROWSER_MCP.md) |
| Voice-controlled browsing | Open/read/click/scroll/highlight/tabs and open chat links by voice | + `BROWSER_VOICE_ENABLED` | [Browser voice](docs/BROWSER_VOICE.md) |
| Local presentation viewer | Mirror the browser viewport and wait for a rendered-frame acknowledgment | + `BROWSER_PRESENTATION_ENABLED` | [Presentation](docs/BROWSER_PRESENTATION.md) |
| Outgoing Meet screen share | Broadcast that viewport into Google Meet via Recall `output_media` | + `RECALL_SCREENSHARE_ENABLED` and public HTTPS tunnel | [Recall screen sharing](docs/RECALL_SCREEN_SHARING.md) |
| Dynamic presentations | Generate slides, diagrams, tables, charts, code visuals, and timelines in the same viewer | Local viewer setup + `DYNAMIC_PRESENTATIONS_ENABLED` | [Dynamic presentations](docs/DYNAMIC_PRESENTATIONS.md) |

_Catalog SQL and chat-link opening are present in the current working tree but
have not been committed yet; the other rows are in the commit history._

## How it works

```mermaid
flowchart TB
    subgraph Meeting["Google Meet / Zoom / Teams"]
        Host[Participants and host]
    end
    subgraph Recall["Recall.ai"]
        Bot[Bot: chat, transcription, events, screen media]
        Out[Output Media webpage: bridge or presentation]
    end
    subgraph Local["Local machine (Python processes)"]
        API[FastAPI control plane<br/>app/main.py]
        Worker[LiveKit voice worker<br/>app/agent/worker.py]
        Store[(SQLite + JSONL<br/>data/)]
        Browser[Isolated Playwright browser<br/>app/browser/]
        Viewer[Presentation viewer<br/>static/presentation/]
    end
    subgraph Cloud["External services"]
        LiveKit[LiveKit room]
        Gemini[Gemini Live<br/>native audio]
        Tools[Tavily / Supabase / chat model]
    end

    Host <--> Bot
    Bot <--> Out
    Out <--> LiveKit
    LiveKit <--> Worker
    Worker <--> Gemini
    Worker <--> API
    API <--> Store
    API <--> Browser
    Browser --> Viewer
    Viewer --> Out
    API --> Tools
    Worker --> Tools
```

Two Python processes share one codebase:

1. **FastAPI control plane** (`app/main.py`) owns sessions, the dashboard,
   signed bridge credentials, Recall webhooks, LiveKit rooms/dispatch, the
   supervisor, chat, screen, browser, presentation, and persistence services.
2. **LiveKit worker** (`app/agent/worker.py`) runs one Gemini Live `AgentSession`
   per dispatched room and registers the voice tools.

Browser code is deliberately thin: microphone capture, LiveKit WebRTC, track
selection, playback, reconnects, and latency probing under `static/`. There is
no Node backend, frontend framework, or build pipeline.

**One voice turn, end to end:**

1. Recall publishes meeting audio into a LiveKit room as `input-<session-id>`.
2. Local WebRTC noise suppression runs before Gemini's native speech detector.
3. The wake/stop gate checks the current caller, completed transcript, tool
   epoch, and a one-response permit before any audio reaches LiveKit.
4. Gemini Live answers with native audio; the worker publishes `agent-<session-id>`.
5. Recall's Output Media page plays it into the meeting. Assistant turns are
   archived only after a frame is actually handed to LiveKit.
6. Late final transcripts update stored memory without replacing the current
   question; an `outbox` replays observations after an API outage.

The full component map, event pipeline, handoff sequence, and security
boundaries are in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Voice personas

| Persona | Voice | Role |
|---|---|---|
| **Khaled** | Iapetus | General assistant; default in local microphone mode |
| **Mariam** | Kore | Client representative in a role-play |
| **Youssef** | Charon | Project manager |
| **Adam** | Puck | Technical lead |

Spoken replies are attributed to the active persona. In a meeting, a voice
handoff reserves a replacement bot and waits for the outgoing bot to leave and
its voice lease to close before inviting the new persona. Context, goal,
project scope, and safe browser state carry over, and the transcript records a
coverage gap. If departure, bot creation, or voice shutdown stays unresolved,
the reservation remains and the dashboard offers a deliberate recovery.
Mariam's approvals are simulated role-play feedback, not real authorisation.

### Switch personas

Say "Youssef, let Adam take over the meeting." The host may need to admit the replacement;
address it by its own name. If you want the screen back, ask the replacement to
resume sharing. See [sequential switching and the local simulation](docs/SEQUENTIAL_PERSONA_SWITCHING.md).

## Speech reliability and memory

- Audio passes through local WebRTC noise suppression before Gemini Live's
  lower-sensitivity speech detector. Set `VOICE_NOISE_SUPPRESSION=false` to
  bypass it. It reduces background noise but cannot separate overlapping voices.
- Speaker names come from Recall metadata, not from mixed-audio inference.
- Unconfirmed speech activity ends with the provider's speech-end event or a
  bounded candidate timeout; it never silences the conversation.
- Activity hints and duplicate transcript callbacks cannot authorise a second
  reply. A fresh spoken request or an authorised tool result is required.
- All received final transcripts and published assistant replies are kept in
  SQLite and `data/transcripts/<session-id>.jsonl` / `.txt`, with persona,
  source, and interruption status. `meeting_context` retrieves older discussion;
  it does not resend the whole meeting each turn.
- Local retention follows `RETENTION_DAYS` (30 days by default). Remote archiving
  is a separate, explicit opt-in that also requires participant consent.

## Configuration

`.env` is local and ignored by Git. Use [.env.example](.env.example) as the
source of truth for every setting; the launcher generates the two secrets.

| Group | Key settings | Notes |
|---|---|---|
| Voice | `GOOGLE_API_KEY`, `GEMINI_MODEL=gemini-3.8-live`, `GEMINI_API_VERSION=v1beta`, `GEMINI_VOICE=Iapetus`, `INPUT_LANGUAGES=ar,en` | Wrong model/version/settings fail explicitly; no silent pipeline substitution |
| LiveKit | `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`, `AGENT_NAME` | Scope tokens to one room |
| Meeting + tunnel | `RECALL_API_KEY`, `RECALL_WEBHOOK_SECRET`, `RECALL_REGION`, `NGROK_AUTHTOKEN`, `PUBLIC_BASE_URL` | `PUBLIC_BASE_URL` must be your public HTTPS origin |
| Local API | `ADMIN_API_KEY`, `BRIDGE_SIGNING_SECRET`, `API_BASE_URL` | Generated on first setup; keep them private |
| Search | `TAVILY_API_KEY` | Optional web research |
| Chat | `CHAT_MODEL=gemini-3.5-flash-lite`, `CHAT_AUTO_REPLY`, rate limits | Text model is separate from the live voice model |
| Retention | `RETENTION_DAYS=30`, `SESSION_MAX_SECONDS=7200` | Local retention and session lifetime |
| Persistence / browser | See the [feature table](#features-and-switches) | Additive flags, all default to `false` |

## Security, consent and privacy

- Joining requires explicit `consent_confirmed` in the dashboard.
- The dashboard is loopback-only; writes require its origin plus
  `X-Meeting-Dashboard: 1`. Backend endpoints use a bearer credential.
- The bridge capability is a short-lived signed JWT in a URL **fragment**,
  exchanged by POST, checked against database status, and renewed periodically.
- Recall webhooks use versioned HMAC with replay tolerance and constant-time
  comparison. LiveKit JWTs permit only scoped microphone publish/subscribe.
- The project browser allows only registered **public** GitHub HTTPS resources,
  uses a pinned Playwright MCP, disables page JavaScript, and blocks private
  destinations, uploads, downloads, and live page network access.
- The private `meeting_app` schema is owner-scoped with RLS; the app verifies a
  non-owner database role. Supabase stores finalized text/metadata, not raw
  audio or images. Outbound text is redacted for secrets and credentials.
- Presentation tickets are short-lived and bound to a session and viewport.
  `stop`, expiry, disconnect, and persona handoff revoke them.

## Operations and troubleshooting

Runtime files live under `data/`: `meeting-services.log`, `meeting-tunnel.log`,
`latency-*.jsonl`, `transcripts/`, and conversation/consumer outboxes.

| Symptom | Check |
|---|---|
| No voice reply | Confirm admission and voice connection, then call the active persona by name; inspect audio diagnostics |
| No sound at all | Check meeting audio settings and the bridge/media logs |
| Screen unavailable | Confirm both screen flags, active participant share, and fresh frames |
| Share shows a waiting screen | Open a registered repository, then check the viewer acknowledged a rendered frame |
| Cannot invite another bot | Inspect the existing session and unresolved provider status in the dashboard before retrying |
| Connection interrupted | Recovery retries automatically; inspect logs if it persists |
| API port occupied | Check `API_BASE_URL` and close the previous launcher before restarting |

A successful tool call, a local image enqueue, or a rendered local frame does
**not** prove a participant heard or saw anything in the meeting. Latency logs
exclude actual playback by remote speakers and use browser clocks, not
mouth-to-ear timing. Only an attendee can confirm visibility in Meet.

## Development

```powershell
.venv\Scripts\python.exe -m pytest -q
.venv\Scripts\python.exe -m ruff check .
node --test tests/browser/audio_continuity.cjs
```

Tests are split into `tests/unit/`, `tests/integration/`, `tests/browser/`
(Node/Chromium probes), and `tests/e2e/` (see its README — no credentialed
end-to-end run is recorded). Real provider probes can incur charges and are
separate from offline tests. The local persona-handoff simulation uses real
Chromium with simulated meeting and voice providers.

### Documentation index

| Topic | Document |
|---|---|
| Implemented architecture, sequences, boundaries | [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) |
| Supabase catalog, consented archive, retention | [docs/SUPABASE.md](docs/SUPABASE.md) |
| Sequential persona switching and simulation | [docs/SEQUENTIAL_PERSONA_SWITCHING.md](docs/SEQUENTIAL_PERSONA_SWITCHING.md) |
| Isolated browser setup | [docs/BROWSER_MCP.md](docs/BROWSER_MCP.md) |
| Voice browser controls | [docs/BROWSER_VOICE.md](docs/BROWSER_VOICE.md) |
| Local presentation viewer | [docs/BROWSER_PRESENTATION.md](docs/BROWSER_PRESENTATION.md) |
| Outgoing Recall share | [docs/RECALL_SCREEN_SHARING.md](docs/RECALL_SCREEN_SHARING.md) |
| Meeting chat | [docs/MEETING_CHAT.md](docs/MEETING_CHAT.md) |
| Latency and acceptance notes | [docs/LATENCY_REPORT.md](docs/LATENCY_REPORT.md), [docs/ACCEPTANCE.md](docs/ACCEPTANCE.md) |
| Known boundaries | [docs/LIMITATIONS.md](docs/LIMITATIONS.md) |

## Known limits

- Gemini Live cannot guarantee verbatim recall of an unlimited meeting; older
  discussion is retrieved in bounded chunks.
- Wake/stop detection has acoustic and race boundaries; silent state survives
  normal turn resets until a fresh wake name.
- Recall can only expose the chat, speech, and media its bot actually received.
- Host controls and organisation policies can block admission or chat.
- Screen understanding, outgoing sharing, and remote archiving need explicit
  opt-in and participant consent.
- No credentialed end-to-end provider run is documented; treat pilot statements
  as unverified until checked in a real meeting.
