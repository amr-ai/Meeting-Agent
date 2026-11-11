# Meeting Voice Agent

Khaled is a realtime AI assistant for Google Meet and browser voice conversations.
He speaks Arabic and English, answers questions, searches the web, uses meeting
chat and understands shared screens when asked.

## Quick start (Windows)

Requirements: Python 3.11+ (3.13 recommended), Google Gemini API access and a
LiveKit project. Google Meet additionally needs Recall.ai and ngrok.

1. Run `Run-Agent.cmd`. On first use it creates `.env` and prompts you to fill in credentials.
2. Configure Google and LiveKit values in `.env`, then run the command again.
   Dependencies are installed automatically on the first configured run.
3. Open **http://localhost:8000**, start a conversation and allow microphone access.
   Headphones are recommended.

Keep the command window open while using the assistant.

## Configuration

Use [.env.example](.env.example) for available settings. Keep your real `.env` local.

- **Browser voice:** `GOOGLE_API_KEY`, `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`.
  The launcher generates `ADMIN_API_KEY` and `BRIDGE_SIGNING_SECRET` on first setup.
- **Google Meet:** `RECALL_API_KEY`, `RECALL_WEBHOOK_SECRET`, `RECALL_REGION`,
  `NGROK_AUTHTOKEN` and `PUBLIC_BASE_URL` (your ngrok HTTPS origin).
- **Web search:** `TAVILY_API_KEY`.
- **Screen understanding:** set `SCREEN_ENABLED=true`, `VISION_ENABLED=true` and
  `VISION_PASSIVE_ENABLED=false` for analysis only when requested. Provider charges apply.

Defaults: Gemini Live `gemini-3.8-live`, API `v1beta`, voice `Zubenelgenubi`,
languages `ar,en`. Restart services after changing configuration.

## Join a meeting

1. Run `Join-Meeting.cmd` and paste the Google Meet URL.
2. Admit Khaled if the meeting asks. Participants must consent to the assistant and transcription.
3. Call **Khaled / خالد** to start talking to him. He keeps listening for follow-up
   questions from the activated caller across pauses. Ask him to be quiet to return
   to listening-only mode; call his name again when needed.
4. Press **Ctrl+C** in the meeting window to leave.

The window displays conversation, participant names, tool activity and available
latency diagnostics. Examples:

- “يا خالد، ابحث عن الموضوع ده وابعت النتيجة في الشات.”
- “What did we decide earlier?”
- “بص على الشاشة اللي مشاركها وقولي إيه الموجود.”

Research and chat tasks run in the background while voice remains available.
Screen images are sent for requested analysis; receiving a share does not trigger
continuous analysis. Silence does not itself end the conversation; the configured
session lifetime still applies (`SESSION_MAX_SECONDS`, default two hours).

## How it works

```mermaid
flowchart LR
    Meet[Google Meet] <--> Recall[Recall bot / media bridge]
    Browser[Browser voice page] <--> LiveKit
    Recall <--> LiveKit
    LiveKit <--> Worker[Python voice worker]
    Worker <--> Gemini[Gemini Live]
    Worker <--> API[FastAPI]
    Recall --> API
    API --> Store[(SQLite / transcript files)]
    API --> Tools[Chat, search and screen workflows]
```

Gemini Live handles native audio. LiveKit transports it. Recall connects the bot
to Meet and supplies meeting events/media. LangGraph orchestrates tools, outside
the audio stream.

## Project files

- `app/agent/` — voice worker, wake/stop handling and tool coordination.
- `app/voice/` — realtime transport, recovery and audio diagnostics.
- `app/workflows/` — LangGraph search, chat operations and research-to-chat.
- `app/screen/` — screen capture, frame cache and visual workflows.
- `app/meeting/` — meeting events and chat handling.
- `app/memory/` and `app/storage/` — context, transcripts and SQLite.
- `app/main.py` — FastAPI endpoints and background services.
- `prompts/` — conversational persona and local/meeting policies.
- `static/` — voice page and Recall browser bridge.
- `scripts/` — launchers and diagnostics; `tests/` — regression tests.

## Logs and troubleshooting

Runtime files are under `data/`: `meeting-services.log`, `meeting-tunnel.log`,
`latency-*.jsonl` and per-session transcripts in `transcripts/`.

- **No sound:** check microphone permission, browser playback and service logs.
- **No meeting response:** call Khaled by name and check that input audio reaches the worker.
- **Screen unavailable:** confirm both screen switches, active sharing and fresh frames.
- **Connection interrupted:** recovery retries automatically; inspect logs if it persists.
- **Port 8000 occupied:** close the previous launcher before starting another instance.

Latency logs exclude actual Google Meet speaker playback. A successful tool call
or local image enqueue does not prove the participant heard or saw the result.

## Development

From the project directory after setup:

```powershell
.venv\Scripts\python.exe -m pytest -q
.venv\Scripts\python.exe -m ruff check .
node --test tests/browser/audio_continuity.cjs
```

Node.js is needed only for browser regression tests. Provider probes are separate
from offline tests and can incur charges. Historical investigations are in `docs/`.
