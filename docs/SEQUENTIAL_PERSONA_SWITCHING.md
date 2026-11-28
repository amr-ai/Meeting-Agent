# Sequential persona switching

The meeting has one logical UUID. Each Recall bot and LiveKit room has its own runtime session ID. The local SQLite database reserves the meeting before a Recall create request. Run one backend against that database. Drain active M5 meetings before starting M6.

Khaled, Mariam, Youssef, and Adam use the same project browser and Google Meet sharing tools when enabled. The current bot owns the share. After a handoff, the replacement can inspect the retained page and start a new share on its own bot when asked.

## Run the local demonstration on Windows

Run from the repository root. The demo uses Chromium and Playwright MCP with simulated Recall, LiveKit, Gemini tool input, and presentation viewer acknowledgments. The database and the project registration use fixtures. The demo does not start a meeting or connect to a provider account.

```powershell
if (-not (Test-Path .\.venv\Scripts\python.exe)) { py -3.13 -m venv .venv }
& .\.venv\Scripts\python.exe -m pip install -r requirements.lock -r requirements-browser.lock
& .\.venv\Scripts\python.exe -m pip install -e '.[dev]'
npm.cmd ci --include=dev --ignore-scripts
$env:PLAYWRIGHT_SKIP_BROWSER_GC = '1'
node .\node_modules\playwright\cli.js install --no-shell chromium
New-Item -ItemType Directory -Path .\data -Force | Out-Null
& .\.venv\Scripts\python.exe -m pytest -q -s tests/integration/test_sequential_meetings.py --basetemp data/m6-demo
```

To use the public Meeting Agent GitHub page through the existing read-only browser boundary, run the same demo with this setting. Provider calls and the project registration remain simulated.

```powershell
$env:MEETING_AGENT_M6_PUBLIC_GITHUB = '1'
try {
    & .\.venv\Scripts\python.exe -m pytest -q -s tests/integration/test_sequential_meetings.py::test_chromium_persona_switch_demo --basetemp data/m6-demo-public
} finally {
    Remove-Item Env:MEETING_AGENT_M6_PUBLIC_GITHUB
}
```

The demo opens the registered repository as Adam, starts simulated sharing, and navigates to a section. It uses current spoken-tool evidence to request Mariam and verifies that Adam stops sharing and leaves before her bot is created. Mariam, Youssef, and Khaled each recover the conversation and browser session, inspect the page, and explicitly start and stop sharing from their own bot. The demo verifies rendered browser updates, one bot at a time, and resource cleanup.

## What the dashboard shows

The persona cards show joining, waiting for admission, switching, in-meeting and screen-sharing states. A handoff accepts a request with HTTP 202 and reports joining only after the provider confirms admission. The backend rejects independent invites to the same reserved room. The existing local dashboard can explicitly rejoin the same logical meeting with a selected persona after a failed switch and confirmed cleanup.

- If screen sharing cannot be stopped, the voice handoff is aborted. Check the old bot and use the existing stop-share tool or leave the meeting.
- If departure or voice shutdown is unconfirmed, the reservation holds and the dashboard shows the unresolved state. Confirm the status in Recall and check the LiveKit worker before trying to recover. A lost create response or a worker that never acknowledges shutdown can require operator investigation. The dashboard does not force-release these reservations.
- If a replacement is in the lobby, admit it within the 60-second handoff budget. If admission expires, the app attempts to remove that bot. Explicit recovery becomes available once cleanup is confirmed.
- A participant must explicitly ask to share after a handoff. The last safe browser revision is available to the replacement. If cancellation leaves an in-flight browser change uncertain, the isolated browser closes and the replacement can reopen the approved resource.
- The replacement has recent prior transcript and chat, participant names for reference, the meeting goal and project scope, and the current safe browser view. The browser and its action history are process-local. A restart requires reopening the project resource.

## Google Meet pilot after separate approval

1. Pick one private Google Meet with a host who can admit or remove bots. Explain recording and screen sharing to the test participants and confirm consent. Use a 10-minute test window. Set `SESSION_MAX_SECONDS=600` for the pilot backend or track a 10-minute stopwatch, and keep the Recall Bot Explorer open for cleanup.
2. Start the existing Windows launcher and open the local dashboard. Select Adam and send one invite. Admit Adam if needed, speak to him by name, and confirm the reply is audible from another participant's device.
3. Ask Adam to open the registered Meeting Agent GitHub resource. Ask to share the screen and navigate to a section. Confirm that a participant sees the styled page and the changed viewport.
4. Say «يا آدم، اطلع من الميتنج ودخل مريم مكانك». Record when Adam's screen disappears, when Recall reports his departure, when Mariam is requested, when she is admitted, and when her audio becomes audible. Watch the Meet roster for overlap.
5. Address Mariam by name. Ask about the previous topic and the open page. Ask her to resume sharing and verify the participant's view. Switch to Youssef once, then leave from the dashboard.
6. Check all three bot IDs in Recall, confirm that sharing is gone, and confirm that the LiveKit room and Chromium process are gone. Record the transcript gap. Stop early for overlap, an unexplained bot, missing audio, or continued output after leave. Use the host controls to remove any bot that remains while the backend reports an unresolved state.

Recall documents `call_ended` as departure and `in_call_recording` or `in_call_not_recording` as admission. During a switch the app allows up to 30 seconds to confirm departure, 12 seconds for outgoing voice shutdown, and 60 seconds for replacement admission. Recall requests and Gemini initialization add time. An initial join can wait for the next supervisor check, up to about 15 seconds before provider latency. Time spent waiting for admission and time between bots can be visible and audible to participants. [Recall bot states](https://docs.recall.ai/docs/bot-status-change-events)

The current app requests `web_4_core` and Recall streaming transcription. At public pay-as-you-go rates, 10 total billed bot minutes are about $0.10 for bot time. Ten transcript minutes at the starting rate are about $0.025. This estimate excludes Gemini usage, storage, and account-specific rates. Recall calculates each bot's active time separately, includes lobby time, and publishes per-second billing. Check workspace terms for any minimum or credits specific to the account. The 10-minute pilot window cannot cap server-side charges if removal is delayed. [Recall pricing](https://www.recall.ai/pricing), [Recall usage calculation](https://docs.recall.ai/docs/calculating-usage)

## Rollback

End the logical meeting and verify all its Recall bots have left before changing versions. Stop the backend and worker. Run M5 from a separate working tree to retain the M6 changes and existing working tree. Use a separate local configuration for the rollback so the two applications cannot operate the same meeting. M5 does not enforce the sequential handoff protocol.

```powershell
git worktree add --detach ..\meeting-agent-m5 c3d21859aeea824436498afddfaa36dcf53c3f74
```

## M6 changed files

- Meeting orchestration and storage in `app/main.py`, `app/meeting/sequential.py`, `app/storage/sqlite.py`, and `app/storage/history.py`.
- Persona request handling and worker teardown in `app/agent/persona_switch.py`, `app/agent/personas.py`, and `app/agent/worker.py`.
- Browser continuity and sharing in `app/browser/presentation.py`, `app/browser/recall_share.py`, `app/browser/service.py`, `app/browser/session.py`, and `app/browser/voice_api.py`.
- Outgoing tool cancellation in `app/meeting/chat/models.py`, `app/meeting/chat/sender.py`, and `app/meeting/chat/service.py`.
- Dashboard status and explicit recovery in `static/dashboard/dashboard.js` and `static/dashboard/index.html`.
- Tests in `tests/integration/test_api.py`, `tests/integration/test_persistent_meetings.py`, `tests/integration/test_recall_screenshare.py`, `tests/integration/test_sequential_meetings.py`, and `tests/unit/test_personas.py`.
- Usage and rollback in `README.md` and this guide.
