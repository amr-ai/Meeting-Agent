# Recall.ai screen sharing

M5 uses the existing Google Meet bot, Recall camera webpage, LiveKit audio, and isolated Playwright browser. The screenshare displays the same event-driven viewport as M4. Opening the browser and starting the share are separate commands. A speech stop only stops speech. M5 is disabled by default.

## Local simulation on Windows

Run from the repository root. Install the [locked browser tooling](BROWSER_MCP.md) if needed. The simulation uses a temporary SQLite database and a temporary HTTPS listener on loopback. Recall, Gemini speech/transcription, and LiveKit are simulated. The presentation and MCP browsers are real Chromium processes. This run needs no public tunnel or provider credentials.

~~~powershell
Set-Location 'D:\meeting-voice-agent'
npm ci
.\.venv\Scripts\python.exe -m pytest -qs tests/integration/test_recall_screenshare.py --basetemp ('data/pytest-m5-' + [guid]::NewGuid().ToString('N'))
.\.venv\Scripts\python.exe -m pytest -q tests/unit/test_recall_screenshare.py --basetemp ('data/pytest-m5-unit-' + [guid]::NewGuid().ToString('N'))
node --test tests/browser/audio_continuity.cjs
~~~

To use the actual registered Meeting Agent project, run the same Chromium simulation with the opt-in below. It uses the Supabase connection from the ignored .env, reads the project using the existing runtime role, and fetches the actual public GitHub resource through the offline read-only browser. The test disables Supabase archive writes. It prints timings and frame sizes without printing page contents, credentials, or the bootstrap URL.

~~~powershell
$env:MEETING_AGENT_M5_HOSTED_PROBE = '1'
try {
    .\.venv\Scripts\python.exe -m pytest -qs tests/integration/test_recall_screenshare.py::test_real_chromium_recall_screen_share_simulation --basetemp ('data/pytest-m5-hosted-' + [guid]::NewGuid().ToString('N'))
} finally {
    Remove-Item Env:MEETING_AGENT_M5_HOSTED_PROBE
}
~~~

The simulation injects completed Egyptian Arabic and English utterances and invokes the registered native tools at the Gemini boundary. It verifies the response gate, page evidence after rendering, and an ordinary speaking turn during and after sharing. Follow the [separate M4 microphone procedure](BROWSER_PRESENTATION.md) to verify real microphone timing against a visible local viewer.

One Windows sample with the hosted catalog and public GitHub measured 67 ms from native tool invocation to the mock Recall boundary, 19 ms for redemption, and 146 ms from viewer navigation to readiness in an already-running Chromium. Cold open took 6.37 s. Scroll and highlight took 409 ms and 474 ms. The renderer acknowledged those three frames 29–37 ms after publication. The sample sent 0 image bytes/s while idle and about 90 kB/s during the two active updates. Browser child processes summed to about 1,165 MiB RSS idle and 1,204 MiB active, with CPU at 81% and 154% of one core over the short sampling intervals. Selective stop blanked the viewer in 14 ms and the test confirmed that the Chromium children exited. These measurements cover loopback image delivery and simulated provider boundaries.

## Recall and Gemini contracts

- POST /api/v1/bot/{bot_id}/output_media/ with {"screenshare":{"kind":"webpage","config":{"url":"<HTTPS viewer>"}}}. An HTTP 200 means Recall accepted the request. The existing web_4_core bot keeps its configured API region. [Recall start contract](https://docs.recall.ai/reference/bot_output_media_create)
- DELETE /api/v1/bot/{bot_id}/output_media/ with {"screenshare":true}. An HTTP 204 confirms removal of that output. The camera webpage and LiveKit transport remain attached. [Recall stop contract](https://docs.recall.ai/reference/bot_output_media_destroy)
- Gemini tools are start_screen_share(request_text, user_requested), stop_screen_share(request_text, user_requested), and get_screen_share_status(). The first two require the current completed addressed utterance as evidence. Gemini interprets the request and calls the typed tool directly. ParallelTools and ResponseGate bind the native result to the original turn and suppress stale replies after interruptions.
- Recall acceptance, viewer connection, and latest frame acknowledgment are reported separately. Actual participant visibility requires confirmation from someone in Google Meet. The designated viewer alone can advance the remote render barrier.

## Viewer and lifecycle

The initial Recall URL uses a 256-bit secret in its fragment, which is removed by the viewer before redemption. HTTPS redemption is same-origin and single-use with a 75-second maximum window. It issues a separate opaque Secure, HttpOnly, SameSite=Strict cookie scoped to that meeting's presentation WebSocket. The backend stores credential hashes in memory. A reload can use the cookie and a socket path from session storage. The backend replaces the old remote connection and requires a fresh acknowledgment of the current frame. Stop, meeting expiry or end, and application shutdown revoke the viewer. The existing tunnel launcher disables local traffic inspection when it starts a new tunnel with M5 enabled.

Existing privileged API routes require a direct loopback request when M5 is enabled. The public viewer is silent and displays bounded PNG frames. The existing bridge and signed Recall callbacks still use the tunnel. The viewer has no Playwright controls or administrative credentials.

Each canonical meeting starts in IDLE. The first authorized request picks the existing Recall bot for that meeting. STARTING covers provider startup and the initial viewer connection. ACTIVE requires both provider acceptance and a connected viewer. STOPPING revokes the viewer and serializes provider cleanup after an in-flight start. FAILED distinguishes a rejected or uncertain provider response from an unavailable viewer. One provider request is sent per in-flight start or stop. An ambiguous start requires an explicit stop or meeting shutdown. An explicit stop can retry an unconfirmed DELETE. A viewer that never connects or stays disconnected for 25 seconds triggers selective cleanup. When the isolated browser closes or crashes, the viewer shows the browser-closed state. Presenter ownership stays with the same meeting session until it ends.

## Google Meet pilot after approval

Run this only after separately approved real microphone verification and the relevant M6 coordination checks. Use a consenting test meeting with one existing bot and one human observer.

1. Set the following flags in the ignored .env or the launcher process environment. Keep API_BASE_URL on the direct loopback API, and PUBLIC_BASE_URL on the existing public HTTPS origin without a path or query. End any prior pilot session, then restart the existing launcher and tunnel so the new tunnel runs without traffic inspection.

~~~powershell
Set-Location 'D:\meeting-voice-agent'
$env:BROWSER_MCP_ENABLED = 'true'
$env:BROWSER_VOICE_ENABLED = 'true'
$env:BROWSER_PRESENTATION_ENABLED = 'true'
$env:RECALL_SCREENSHARE_ENABLED = 'true'
.\Start-Meeting-Tunnel.cmd
~~~

2. From an external browser, check that the tunnel reaches the app's health and presentation shell without a warning interstitial. Check Google Meet host settings allow participants to present. Confirm the Recall workspace balance before joining.
3. Invite Adam once through the existing dashboard. Verify ordinary conversation first. Ask Adam to present the registered GitHub project. The observer should independently confirm the share and avatar camera. Ask for a README explanation, scrolling, and a highlight while checking that audio continues and follows the displayed changes.
4. Interrupt Adam mid-answer. Confirm stale narration stops and the displayed share remains. Then explicitly ask to stop sharing and verify the screen tile disappears while ordinary voice and the camera remain.
5. At 10 minutes at the latest, stop sharing and use the dashboard to end the bot session. Confirm the bot left in Meet and in the Recall dashboard, and verify the viewer disconnected. If the app cannot confirm shutdown, remove the bot from the meeting and verify its terminal status in Recall. Close the pilot launcher and the tunnel it started. Remove the pilot flag or set RECALL_SCREENSHARE_ENABLED=false before restarting.

Recall publishes $0.50/hour in its pay-as-you-go pricing and a $0.10/hour increment for the existing web_4_core variant. Ten billed minutes is about $0.10 for the bot. At the published starting transcription rate of $0.15/hour, ten transcribed minutes adds about $0.025, for roughly $0.125 total in Recall usage at those rates. Machine runtime can include time outside recording, and this estimate excludes Gemini, LiveKit, and any retained media charges. Recall documents no per-request or feature-enable fee. No published rate specific to simultaneous camera and screenshare output was found, and actual workspace billing and simultaneous output behavior remain unverified. [Recall pricing](https://www.recall.ai/pricing) [Usage and variant billing](https://docs.recall.ai/docs/calculating-usage)

## Rollback

Set RECALL_SCREENSHARE_ENABLED=false and restart the API and worker to return to the M4 viewer. If a real bot session exists, use the pilot shutdown procedure before rollback so provider output is cleaned up. M5 adds no migration or persisted presentation data.

For source rollback, keep the M4 commit, review the working tree, and revert only M5 hunks. The browser tool, worker, browser voice API, Recall integration, main API, and meeting policy files also contain unrelated local edits. The new screen-share modules, procedure, and focused test/probe files can be removed independently.
