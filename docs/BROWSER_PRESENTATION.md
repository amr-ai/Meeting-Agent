# M4 browser presentation

The silent viewer displays the viewport of the existing isolated Playwright browser. It can run beside the microphone bridge on the same Windows computer. `BROWSER_PRESENTATION_ENABLED` defaults to `false`. Enable it alongside the M3 flags for a preview.

## Windows microphone demonstration

Use the [locked M2 setup](BROWSER_MCP.md) and the existing ignored `.env` for Supabase, LiveKit, and Gemini credentials. Run these commands only for a separately authorized microphone session. The demo binds to loopback, uses its own SQLite file, and uses the existing catalog connection without enabling the archive writer. Keep the presentation window visible when testing narration.

**Terminal 1 — API**

```powershell
Set-Location 'D:\meeting-voice-agent'
$env:SUPABASE_PERSISTENCE_ENABLED = 'true'
$env:BROWSER_MCP_ENABLED = 'true'
$env:BROWSER_VOICE_ENABLED = 'true'
$env:BROWSER_VOICE_LOCAL_DEMO = 'true'
$env:BROWSER_PRESENTATION_ENABLED = 'true'
$env:BROWSER_HEADLESS = 'true'
$env:AGENT_NAME = 'meeting-agent-m4-local'
.\.venv\Scripts\python.exe -m uvicorn scripts.browser_voice_demo:create_local_app --factory --host 127.0.0.1 --port 8012
```

**Terminal 2 — voice worker**

```powershell
Set-Location 'D:\meeting-voice-agent'
$env:SUPABASE_PERSISTENCE_ENABLED = 'true'
$env:BROWSER_MCP_ENABLED = 'true'
$env:BROWSER_VOICE_ENABLED = 'true'
$env:BROWSER_VOICE_LOCAL_DEMO = 'true'
$env:BROWSER_PRESENTATION_ENABLED = 'true'
$env:MEETING_FOLLOWUP_UNTIL_STOP = 'true'
$env:AGENT_NAME = 'meeting-agent-m4-local'
$env:AGENT_HTTP_PORT = '8082'
$env:API_BASE_URL = 'http://127.0.0.1:8012'
$env:LATENCY_PATH = 'data/m4-voice-latency.jsonl'
.\.venv\Scripts\python.exe -m app.agent.worker start
```

**Terminal 3 — local session and viewer**

```powershell
Set-Location 'D:\meeting-voice-agent'
$env:BROWSER_PRESENTATION_ENABLED = 'true'
.\.venv\Scripts\python.exe -m scripts.browser_voice_demo --api 'http://127.0.0.1:8012' --project 'Meeting Agent' --viewer
```

Press **Start microphone** in Adam's microphone page, grant permission, and place the presentation window where it stays visible. Say «يا آدم افتح GitHub بتاع المشروع»، «روح للجزء الخاص بالتشغيل»، «انزل شوية تحت»، then ask to highlight the current section. Interrupt a pending action, close the browser, and ask a regular question. Press Enter in Terminal 3 to end the room, then Ctrl+C in Terminals 2 and 1.

The local preview also opens directly at `http://127.0.0.1:8012/presentation` when there is one active presentation scope. Use `?session=<session UUID>` to select a particular session. The session UUID identifies the session. A separate short-lived ticket authorizes image delivery.

## Protocol and synchronization

- `POST /api/presentation/ticket` uses the existing loopback dashboard guard and accepts `{sid}` or an empty body for a single active scope. The backend can also issue a ticket through the admin-authenticated `POST /api/meetings/{sid}/presentation/ticket`.
- `WS /ws/presentation/{canonical}` validates the loopback Origin and authenticates the first JSON message `{type: "auth", token}`. Tickets expire within 120 seconds or at session expiry, whichever is earlier, and are bound to both the originating voice session and canonical meeting. The viewer obtains a fresh ticket on reconnect. Ticket values travel only in the response body and WebSocket message.
- A binary frame contains an 8-byte unsigned big-endian presentation revision followed by a PNG of the 1280×720 viewport. JSON control messages carry `ready`, `waiting`, `closed`, or `unavailable`. The viewer replaces the image only after decode. For acknowledgment it mounts the image in a visible document, waits across two animation frames, and sends `{type: "rendered", revision, render_ms}`.
- A committed viewport change captures one frame. Semantic reads reuse the current frame. The server keeps one latest frame per canonical meeting, up to one unacknowledged delivery per viewer, and no frame history. Backpressure drops intermediate revisions for a slow viewer. Reconnect receives the latest frame. Closing clears its bytes and ending the session revokes its viewers.
- The first connected viewer is the designated renderer. The browser lock is released once capture and publication finish. The addressed voice turn waits up to two seconds for that viewer to acknowledge the exact revision. The synchronous response gate withholds audio for that turn while the operation is pending. New addressed turns proceed normally. Missing viewers retain voice-only browsing. A late, disconnected, or superseded view suppresses the page evidence for visual narration. Stop or a newer turn invalidates the old native reply through the existing gate.

## Verification and rollback

```powershell
$m4TestTemp = 'data/pytest-m4-' + [guid]::NewGuid().ToString('N')
.\.venv\Scripts\python.exe -m pytest -q -s --basetemp $m4TestTemp tests/unit/test_browser_presentation.py tests/integration/test_browser_presentation.py tests/unit/test_native_tool_replies.py tests/integration/test_browser_voice.py tests/integration/test_browser_mcp.py
```

The rendering test opens a real Chromium viewer on loopback and a separate real Playwright browser with deterministic offline HTML. The browser state and ack timings exclude speech recognition and playback. The voice gate and provider transport tests use mocked providers. The optional microphone demo is the separate real-voice verification.

In one Windows fixture run, M3 cold open took 1.84 s and M4 cold open through render acknowledgment took 2.71 s. Three consecutive M4 scrolls took 173–211 ms through acknowledgment. Their captures took 97–147 ms, publication took 0.01 ms per frame, and publication to acknowledgment took 27–37 ms. The opening PNG packet was 20.7 kB. Scroll packets totaled 21.9 kB, or about 37 kB/s during that short burst. Summed Node and Chromium RSS was 1,106 MiB idle and 1,132 MiB active, with 34% and 87% of one logical core over roughly one second and 0.6 seconds respectively. Idle produced no additional frames. These are short samples of a local fixture, including both Chromium process trees, so CPU and RSS vary with the page and host.

A separate read-only run used the hosted Supabase catalog and the registered public GitHub repository with the real local viewer. Cold open through acknowledgment took 5.91 s, setup navigation took 809 ms, scroll took 426 ms, and highlight took 527 ms. Capture took 232–346 ms. PNG packets were 38–85 kB, publication took 0.02–0.11 ms, and publication to acknowledgment took 38–45 ms. A semantic README read reused the opening frame. No live voice provider participated in this run.

Set `BROWSER_PRESENTATION_ENABLED=false` and restart the API and voice worker to return to M3. There are no database migrations or persisted frames to restore. For source rollback, keep the M3 commit and reverse M4 hunks only. `app/main.py` and `app/agent/worker.py` also contain unrelated local work.
