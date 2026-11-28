# M3 browser voice controls

M3 registers `control_project_browser` with the existing Gemini Live agent when `BROWSER_MCP_ENABLED`, `BROWSER_VOICE_ENABLED`, and `SUPABASE_PERSISTENCE_ENABLED` are true. Both browser feature flags default to false. The worker uses the existing authenticated API, catalog connection, wake gate, and `ParallelTools` lifecycle. The backend resolves the canonical meeting and owner independently of tool arguments. It serializes browser actions for that meeting and opens Chromium only when requested.

## Tool contract

- `open` accepts an optional `project_name` and `resource_key`. Without a name it uses the meeting's bound project or the only registered project. An ambiguous project or GitHub link requires clarification.
- `read` accepts an optional observed `section` heading. It returns the approved page URL, title, bounded semantic excerpt, headings, in-scope links, and `version`. The section flag reports whether a matching heading was found.
- `click`, `highlight`, and `clear_highlight` accept the latest `version` and an observed `ref`. Click is limited to approved links. Use `back` for the previous history entry.
- `scroll` accepts the latest `version`, `direction`, and 1–1280 `pixels`. `navigate` and `open_tab` accept the latest `version` and an in-scope URL. `open_tab` defaults to the approved resource root.
- `list_tabs` returns the current `version` and tab indexes. `select_tab` and `close_tab` use that `version` and `tab_index`. `close` ends the browser session and leaves the voice connection active.
- Results carry `status` and, for completed requests, `action` and backend `duration_ms`. The worker suppresses outdated speech. An explicit stop or tool cancellation aborts an in-flight browser action and discards browser state if its outcome may be uncertain. A completed action can remain applied even when a newer turn suppresses its narration.

Browser content remains untrusted. The adapter continues to fetch approved anonymous HTML and render it in offline Chromium. Page JavaScript, forms, private network destinations, unrelated websites, downloads, and credentials remain outside the browser contract. Each open browser has a distinct version namespace. The voice API returns semantic evidence and action confirmations.

## Windows microphone demo

Install the locked browser dependencies using [the M2 Windows setup](BROWSER_MCP.md). Use the existing ignored `.env` with the scoped Supabase connection and Gemini Live and LiveKit credentials. These commands are for an explicitly authorized real microphone run. The test uses Gemini Live and LiveKit traffic. The dedicated loopback API uses `data/m3-microphone.sqlite3`, disables the archive writer, and starts no Recall bot for the demo.

**Terminal 1 — loopback API and visible Chromium**

```powershell
Set-Location 'D:\meeting-voice-agent'
$env:BROWSER_MCP_ENABLED = 'true'
$env:BROWSER_VOICE_ENABLED = 'true'
$env:BROWSER_VOICE_LOCAL_DEMO = 'true'
$env:BROWSER_HEADLESS = 'false'
$env:SUPABASE_PERSISTENCE_ENABLED = 'true'
$env:AGENT_NAME = 'meeting-agent-m3-local'
.\.venv\Scripts\python.exe -m uvicorn scripts.browser_voice_demo:create_local_app --factory --host 127.0.0.1 --port 8012
```

**Terminal 2 — isolated Adam voice worker**

```powershell
Set-Location 'D:\meeting-voice-agent'
$env:BROWSER_MCP_ENABLED = 'true'
$env:BROWSER_VOICE_ENABLED = 'true'
$env:BROWSER_VOICE_LOCAL_DEMO = 'true'
$env:SUPABASE_PERSISTENCE_ENABLED = 'true'
$env:MEETING_FOLLOWUP_UNTIL_STOP = 'true'
$env:AGENT_NAME = 'meeting-agent-m3-local'
$env:AGENT_HTTP_PORT = '8082'
$env:API_BASE_URL = 'http://127.0.0.1:8012'
$env:LATENCY_PATH = 'data/m3-voice-latency.jsonl'
.\.venv\Scripts\python.exe -m app.agent.worker start
```

**Terminal 3 — start and end the local session**

```powershell
Set-Location 'D:\meeting-voice-agent'
.\.venv\Scripts\python.exe -m scripts.browser_voice_demo --api 'http://127.0.0.1:8012' --project 'Meeting Agent'
```

Press **Start microphone** and grant microphone access. Speak the following in order, waiting for each confirmed action before continuing.

1. يا آدم، افتح GitHub بتاع المشروع.
2. اشرحلي الـ README.
3. روح للجزء الخاص بالتشغيل.
4. انزل شوية تحت.
5. حدد الجزء المهم في الصفحة.
6. ارجع للصفحة اللي فاتت.
7. خلاص يا آدم.
8. يا آدم، اقفل المتصفح.

On a separate cold open, ask an ordinary question before Chromium finishes. Check that Adam can take the newer question and that the old result does not restart narration. The headed window shows browser actions on this computer. Press Enter in Terminal 3 to end the local room and close the browser, then stop terminals 2 and 1 with Ctrl+C.

## Verification and rollback

```powershell
$m3TestTemp = 'data/pytest-m3-' + [guid]::NewGuid().ToString('N')
.\.venv\Scripts\python.exe -m pytest -q --basetemp $m3TestTemp tests/unit/test_browser_voice.py tests/unit/test_native_tool_replies.py tests/integration/test_browser_voice.py tests/integration/test_browser_mcp.py
```

The integration suite uses real local Chromium with a deterministic HTML fixture. The native transport tests use the pinned Google adapter with its network loop mocked. Browser durations exclude speech recognition and playback. A separate authorized microphone run is required to verify the actual spoken experience.

One recorded Windows run against the hosted catalog and the registered public GitHub repository measured 1.52 s for catalog verification, 6.39 s for cold browser open, 149 ms for README read, 495 ms for the setup anchor, 197 ms for scroll, 255 ms for highlight, 188 ms for back, and 325 ms for close. A mocked ordinary turn obtained a response permit in 0.36 ms while the cold open was still running. That figure measures gate acceptance only. Cold timings vary with the catalog and document network requests. The fixture suite also exercised tab operations, revision rejection, blocked navigation, and cancellation cleanup.

For operational rollback, end the microphone demo and set `BROWSER_VOICE_ENABLED=false` and `BROWSER_VOICE_LOCAL_DEMO=false` before restarting the API and voice worker. Set `BROWSER_MCP_ENABLED=false` to turn off the M2 browser backend as well. This requires no database migration. To remove source changes, reverse only the M3 changes. Review `app/main.py` and `app/agent/worker.py` at hunk level because those files also contain earlier local work.
