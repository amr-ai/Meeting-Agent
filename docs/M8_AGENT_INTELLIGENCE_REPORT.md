# M8 Agent intelligence and reliability

## Summary

M8 reduces application-generated replay, retrieves current meeting records in a bounded context, and adds an authenticated runtime capability check. The browser walkthrough follows inspected headings and requires a viewer acknowledgment for each frame. A bounded worker task waits for each speech handle's local playout before requesting the next revision. Production acceptance still requires separately authorized Gemini Live microphone and Google Meet tests.

## Repository baseline

- **M1** implements the existing owner-scoped Supabase project catalog and consent-gated meeting storage. M8 does not alter its four application tables, roles, or historical SQLite records.
- **M2** resolves registered public GitHub resources and uses a pinned Playwright MCP adapter with offline Chromium. GitHub styles and supported raster assets can be fetched through the existing bounded backend reader.
- **M3** connects scoped browser operations to Gemini Live tools through `ParallelTools`.
- **M4** publishes browser viewports to the existing viewer with exact revision acknowledgments.
- **M5** uses the active Recall bot's outgoing screen output and designated remote viewer.
- **M6** enforces departure before replacement. The new persona uses the canonical meeting and can reuse retained browser state.
- **M7** adds typed visual decks, grounded excerpts, and on-demand Chromium rendering. The M7 source and tests were already uncommitted on top of `244bd7f` when M8 began.

The observed problems were inconsistent tool availability statements, literal handling of follow-ups, ungrounded explanations, stale meeting context, static shares, and recurring speech. The code reproduced two independent ways to process the same underlying input twice. A native-call replay could execute work again. A Recall annotation could enter model history as a second user item after Gemini had heard the audio. The old transcript cache also returned stale text or participant attribution if corrections reused the row's key. The old context tail slice could drop a selected early match. A semantic browser snapshot included headings below the viewport, so a rendering acknowledgment alone did not prove the requested section was visible.

The local fixtures cannot attribute every real repeated phrase to these causes. Model repetition, genuine repetition from participants, acoustic feedback, provider reconnect behavior, and turn-detection mistakes remain separate hypotheses. Existing SDK transcript-ID, native-response, and response-gate deduplication remain in use.

## Research and constraints

- Gemini Live tool output retains the originating native call ID. Scheduling and interruption semantics depend on the pinned model and SDK. Live session resumption and provider context limits are separate mechanisms. [Gemini Live](https://ai.google.dev/gemini-api/docs/live) · [Tool use](https://ai.google.dev/gemini-api/docs/live-tools) · [Session management](https://ai.google.dev/gemini-api/docs/live-session) · [Google GenAI SDK](https://github.com/googleapis/python-genai)
- The installed LiveKit Gemini adapter at 1.8.11 can append client context with `turn_complete=False` where supported. Its `_sync_chat_ctx` logs that Gemini does not support removing messages. Replacing the local snapshot bounds local and replay state. It does not erase earlier text in an established provider session. The actual `SpeechHandle.wait_for_playout()` waits for the SDK speech turn to finish. The adapter also awaits local audio output playout. This cannot prove that a participant heard the same audio in Meet. [LiveKit audio](https://docs.livekit.io/agents/build/audio/) · [LiveKit source](https://github.com/livekit/agents)
- Existing LangGraph workflows serve tool execution. The walkthrough is a single bounded continuation in the current worker and canonical browser, so it needs no additional framework or worker service. [LangGraph memory](https://docs.langchain.com/oss/python/langgraph/add-memory)
- The installed official Playwright MCP is 0.0.86 with Playwright 1.66.0-alpha-2026-11-18. Chromium remains offline with page-owned JavaScript disabled. The adapter has one private, fixed heading operation. Its program scrolls and checks position and hit testing on a current snapshot ref. Its caller supplies the ref only. The generic operation allowlist still rejects JavaScript evaluation. [Playwright MCP](https://github.com/microsoft/playwright-mcp)

## Runtime capabilities and context

`meeting_capabilities` derives its inventory from the current LiveKit agent's registered tools. Its authenticated, active-session route returns browser state, project enrollment, archive consent, current display mode and revision, designated viewer presence and the current bot's Recall share phase. Tool registration, backend readiness, active sharing, viewer rendering, and visibility to an actual attendee are distinct facts. The worker returns a bounded unavailable state on a backend transport failure. The route excludes provider errors and credentials. The same logic is used for all four personas. The tool is registered in meetings and in the opted-in browser microphone demo. The plain local voice mode retains its earlier tool inventory.

- **Persona and current meeting.** Instructions and existing wake-name gates retain the active persona. The voice feed polls metadata without transcript rows and sends a compact roster and chat-link hint only when they change. The worker keeps one app metadata item in local history. Current platform speaker events remain in the local gate and visual events remain available to the visual tools.
- **Project information.** Scoped project and resource tools use the existing backend repository. The project URL comes from the registered resource. Missing or ambiguous names and disallowed URLs retain the existing denial behavior.
- **Recent and historical speech.** `meeting_context(query)` combines bounded recent and topic-matched final Recall rows with independently sourced conversation, durable decisions, chat, and the existing rebuildable speech file. SQLite supplies at most 40 decoded utterances. The archive scan is off the event loop. An update under the same row key is visible on the next read.
- **Selection and provenance.** Topic selection is lexical with parameterized literal matching. Recent turns and matching earlier statements can coexist. Decision records, written chat, visual references, and earlier speech use separate character allocations inside the overall limit. Live conversation records identify their source and preserve interruption markers. Assistant speech and cached visual text are reference material. A new user correction has priority in the voice instructions. There is no learned confidence score or semantic proof that every paraphrase follows from evidence.
- **Working and persistent state.** The canonical browser stores the current walkthrough section, bounded proposed sequence, relevant URL, acknowledged version, and completion status. The existing journals, SQLite storage, consent controls, and Supabase outbox still own persistent records. A browser snapshot is retrieved when needed. A replacement can recover a small browser and walkthrough reference and must be asked explicitly to resume it.
- **Budgets.** Meeting speech retrieval is hard-limited to 8,000 characters and 4,000 for the current leg when earlier legs contribute. The recovery browser excerpt is capped at 900 characters and eight headings. The current provider's native audio history, token consumption, and resumption size were not measured by these local fixture checks.

The native tool runner suppresses duplicate call IDs while active and across its 256 completed-call window. Distinct IDs with identical words remain eligible. Existing durable event and message identities still prevent repeated writes. New metadata snapshots avoid reintroducing already-heard transcript text. No answer is suppressed merely because it repeats a sentence.

## Browser walkthrough and grounding

The browser visual path still requires the existing browser and presentation settings. The addressed model resolves and opens a registered resource and requests the existing share tool only if the participant requested broadcasting. `start_tour` builds a short sequence from headings actually present in the document, preferring overview, architecture, and setup. `show_section` targets an observed heading. The selection uses recognized heading patterns and exact matching against the inspected text. It does not infer a missing section or require the participant to utter a tool phrase.

For each section, the controller resolves a current heading ref, verifies that element in the viewport, captures one PNG, and waits for the designated viewer's exact revision acknowledgment. Direct semantic reads remain labeled `semantic_snapshot`. Verified visual evidence says `heading_visible_only` because the entire supporting excerpt can extend below the viewport. If an acknowledgment is missing, superseded, or no longer current, the walkthrough cannot use the result for visual narration.

After the first native reply hands audio to LiveKit, the worker captures the current speech handle. The continuation waits up to 18 seconds for local playout and requires the worker to have observed audio for that exact handle. It checks the turn, stop serial, input state, speech interruption, and current revision before advancing. The next acknowledged heading and bounded excerpt drive one short, interruptible native Gemini reply with tools disabled. There are at most four sections. The final revision can be marked complete only after its speech has played out locally. Browser work does not wait inside audio input or output callbacks.

An interruption or new utterance prevents a stale continuation from speaking. The current position can be reopened via explicit `resume_tour`. If the browser itself has been closed, its in-memory task is unavailable. In-flight navigation failures can invalidate the isolated browser. M6 persona replacement still waits for the outgoing bot, and the replacement does not automatically restart outgoing sharing or narration.

M7's `present_visual` remains the path for a generated architecture diagram, chart, or slide. It uses the already verified source excerpt and existing presentation viewer. Chart label/number checks remain deterministic. Meaningful diagram edges and concise spoken explanations still require real-model acceptance.

## Benchmarks

Windows fixture with 241 final events spaced 15 seconds apart. Both implementations used the same disposable SQLite file and topic query. Timings include Python allocation profiling and 30 calls per implementation. This is a single-host microbenchmark for application retrieval and app-injected history.

- Prior implementation at `244bd7f`: first retrieval 142.91 ms, warm median 53.57 ms, p95 59.92 ms, peak traced Python allocations 672.3 KiB. It returned 3,000 characters and omitted the early matching fact.
- M8: first retrieval 60.66 ms, warm median 62.74 ms, p95 66.44 ms, peak traced allocations 110.9 KiB. It returned 2,992 characters and retained the early fact. The fresh bounded query traded slower warm retrieval for correct reads and lower peak allocation.
- In the same synthetic hour, app metadata changed from 241 updates, 241 history items, and 241,723 UTF-8 bytes to one update, one item, and 173 bytes. This excludes the model's own audio history and provider token usage.
- The three-section Chromium fixture captured four acknowledged frames including the resumed section. Capture was 204–571 ms, publication was 0.02–0.03 ms, and the PNG packets were 7.25–15.58 kB. These acknowledgments were sent by the test viewer boundary.
- The separate M7 viewer fixture still measured actual Chromium rendering and transport. Architecture render took 8.21 s and its viewer acknowledged it 38.61 ms after publication. That fixture measured 0 new idle revisions, 1,120.7 MiB summed child RSS during its idle sample, and a 1,620.1 MiB sampled peak across child processes. This is the existing visual-deck path, including both Chromium trees. The M8 walkthrough reuses one browser and does not start a deck renderer.

## Verification and acceptance

- **Locally verified with real components.** SQLite correction and one-hour retrieval fixtures use real SQLite. The new browser acceptance fixture uses real Chromium with deterministic isolated HTML and instrumented viewer acknowledgments. Existing M4 and M7 viewer tests exercise the actual viewer protocol.
- **Mocked provider boundaries.** Runtime tool visibility across four personas, duplicate native operation IDs, browser draft and cue validation, playout ordering and cancellation, Recall output control, and sequential M6 lifecycle. Mocked audio handles establish the cutoff and ordering contract.
- **Awaiting real-model acceptance.** Natural Egyptian Arabic/English intent, tool selection, speaking after initial native acknowledgment, correct application of late corrections, and continuous local microphone or Meet audio. The live camera and visual synchronization inside Google Meet also require separately authorized verification.
- **Out of scope.** Browsing signed-in or arbitrary sites, host/network escalation, a new architecture framework, general-purpose durable task memory across meetings, and paid-provider testing.

Focused verification returned 43 passing Python tests across the M8 agent, context, native tool, and audio output suites. The dedicated Chromium walkthrough, sequential persona sample, and M7 viewer demo returned three passes. A follow-up run of browser declaration, voice orchestration, and Chromium heading verification returned 13 passes. The Node audio continuity suite returned 12 passes. An initial combined run hit an M7 renderer timeout. The exact M7 viewer test passed in the later focused run and in the broad run.

The broad unit and integration run returned 546 passes, four skips for the optional disposable PostgreSQL suite, and two failures on exact tool-inventory expectations. The fixes separated internal walkthrough commands from the Gemini declaration and retained the plain local voice tool inventory. The meeting and browser assertions now include their intended new public tools. The full unit rerun passed all 444 tests. After adding the final observed-audio requirement, all 10 targeted tests passed, including successful completion, suppression of silent completion, and stop during narration. Ruff on the changed Python files, `pip check`, and `git diff --check` passed.

Use [the manual checklist](M8_MANUAL_CHECKLIST.md) for Windows commands and acceptance prompts. Before approving production use, validate at least one uninterrupted three-section walkthrough, one interrupted-and-resumed walkthrough, and one persona replacement with the existing bot.

## Files, privacy, and rollback

- `app/agent/browser_tools.py`, `app/agent/parallel_tools.py`, and `app/agent/worker.py` wire native capabilities, call deduplication, and the walkthrough worker.
- `app/browser/contracts.py`, `app/browser/mcp.py`, `app/browser/session.py`, and `app/browser/voice_api.py` implement revision-scoped heading verification and task state.
- `app/main.py`, `app/memory/context.py`, `app/memory/live.py`, and `app/storage/sqlite.py` serve authenticated context, bounded retrieval, and metadata synchronization.
- `tests/integration/test_browser_voice.py`, `tests/integration/test_sequential_meetings.py`, `tests/unit/test_browser_voice.py`, `tests/unit/test_chat.py`, `tests/unit/test_context_cache.py`, `tests/unit/test_meeting_context.py`, and `tests/unit/test_m8_agent.py` cover the changed boundaries. This report and the manual checklist are the new M8 documentation.

M8 has no data or migration rollback. Disable `BROWSER_PRESENTATION_ENABLED` in the existing ignored environment and restart the API and voice worker to turn off visual walkthroughs alongside the existing viewer. For a source rollback, selectively reverse the M8 hunks in the files listed above. Shared files `app/agent/browser_tools.py`, `app/agent/worker.py`, `app/browser/voice_api.py`, and `app/main.py` contain pre-existing M7 changes. Keep those hunks and the existing M7 files. The working branch is `main` at `244bd7f`, eight commits ahead of the local `origin/main` tracking ref. The index remained empty. No commit or push was made.
