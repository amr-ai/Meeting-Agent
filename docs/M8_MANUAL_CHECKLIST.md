# M8 manual acceptance

Run paid voice or meeting checks only after separate authorization. Use the existing ignored environment for credentials. Keep the local viewer visible during the microphone check. Keep production records and real audio logs out of Git and shared evidence.

## Local tests without provider calls

```powershell
Set-Location 'D:\meeting-voice-agent'
$m8Tests = 'data/pytest-m8-' + [guid]::NewGuid().ToString('N')
.\.venv\Scripts\python.exe -m pytest -q --basetemp $m8Tests tests/unit/test_m8_agent.py tests/unit/test_context_cache.py tests/unit/test_meeting_context.py tests/unit/test_native_tool_replies.py tests/integration/test_browser_voice.py tests/integration/test_sequential_meetings.py tests/integration/test_dynamic_presentations.py
```

## Separately authorized microphone check

Run the following environment setup in two separate PowerShell windows.

```powershell
Set-Location 'D:\meeting-voice-agent'
$env:SUPABASE_PERSISTENCE_ENABLED = 'true'
$env:BROWSER_MCP_ENABLED = 'true'
$env:BROWSER_VOICE_ENABLED = 'true'
$env:BROWSER_VOICE_LOCAL_DEMO = 'true'
$env:BROWSER_PRESENTATION_ENABLED = 'true'
$env:DYNAMIC_PRESENTATIONS_ENABLED = 'true'
$env:RECALL_SCREENSHARE_ENABLED = 'false'
$env:MEETING_FOLLOWUP_UNTIL_STOP = 'true'
$env:AGENT_NAME = 'meeting-agent-m8-local'
```

In the first window, start the loopback API.

```powershell
.\.venv\Scripts\python.exe -m uvicorn scripts.browser_voice_demo:create_local_app --factory --host 127.0.0.1 --port 8012
```

In the second window, start the matching worker.

```powershell
$env:AGENT_HTTP_PORT = '8082'
$env:API_BASE_URL = 'http://127.0.0.1:8012'
$env:LATENCY_PATH = 'data/m8-microphone-latency.jsonl'
.\.venv\Scripts\python.exe -m app.agent.worker start
```

In a third PowerShell window, start the local session.

```powershell
Set-Location 'D:\meeting-voice-agent'
$env:BROWSER_PRESENTATION_ENABLED = 'true'
.\.venv\Scripts\python.exe -m scripts.browser_voice_demo --api 'http://127.0.0.1:8012' --project 'Meeting Agent' --viewer
```

Press **Start microphone** and grant microphone access. Press Enter in the third window to end the room. Then stop the worker and API with Ctrl+C.

## Prompts and observable results

- **Capabilities.** «يا آدم، تقدر تعرض إيه هنا دلوقتي؟» / “Adam, what can you show me right now?” Expect a distinction between the local display, browser access, and outgoing Meet sharing.
- **Walkthrough.** «يا آدم، افتح مشروع Meeting Agent وورّيني فكرته وطريقة تشغيله.» / “Adam, open Meeting Agent and walk me through its design and setup.” Expect each available heading to enter the viewport before its explanation and observe whether the page advances after speech.
- **Grounded follow-up.** «الجزء اللي بعد المعمار ده بيقول إيه؟» / “What does the section after Architecture say?” Expect an answer supported by the inspected page or a short clarification.
- **Correction.** «تعديل صغير، هنشغل النسخة المحلية الأول. إيه اللي اتفقنا عليه؟» / “Correction, we’ll start the local version first. What did we agree on?” Expect the latest decision, with uncertainty if the record is incomplete.
- **Diagram.** «ممكن ترسملي المعمار من اللي قريته؟» / “Can you draw the architecture from what you just read?” Expect a displayed visual with source-backed facts and suggestions labeled.
- **Pause and resume.** «يا آدم، خلاص» ثم «يا آدم، كمّل من الحتة اللي وقفنا عندها.» / “Adam, stop talking.” Then “Adam, continue from where we left off.” Expect silence after stop and explicit resumption from the saved position if the browser stayed open.
- **Distinct repeat and fallback.** Ask the same question in two separate turns, then close the viewer during navigation. Expect a first answer to each legitimate request. The agent should report the missing display confirmation and pause visual narration.

## Separately authorized Google Meet check

The microphone demo does not start Recall. For Meet, use the existing public HTTPS and Recall setup in [the outgoing share guide](RECALL_SCREEN_SHARING.md). Explicitly request sharing during the walkthrough and confirm each frame and its audio as an attendee. Ask to switch personas mid-presentation. Verify the outgoing bot leaves before the replacement joins, then ask the replacement to resume the existing page and share it. Repeat with Khaled, Mariam, Youssef, and Adam. Record timing and outcomes without storing private content in shared logs.

```powershell
Set-Location 'D:\meeting-voice-agent'
$env:SUPABASE_PERSISTENCE_ENABLED = 'true'
$env:BROWSER_MCP_ENABLED = 'true'
$env:BROWSER_VOICE_ENABLED = 'true'
$env:BROWSER_PRESENTATION_ENABLED = 'true'
$env:DYNAMIC_PRESENTATIONS_ENABLED = 'true'
$env:RECALL_SCREENSHARE_ENABLED = 'true'
.\Start-Meeting-Tunnel.cmd
```
