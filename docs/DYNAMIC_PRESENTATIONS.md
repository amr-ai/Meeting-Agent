# Dynamic presentations

The active Khaled, Mariam, Youssef, or Adam can compose and display a visual by voice. M7 uses the current meeting's browser operation queue, canonical ID, viewer, and Recall screen output. Presentation state lives in memory until the meeting ends or the service restarts.

## Enable

Install the [locked Playwright tooling](BROWSER_MCP.md). Follow the [browser and viewer setup](BROWSER_PRESENTATION.md), then set `DYNAMIC_PRESENTATIONS_ENABLED=true` in the ignored local `.env` and restart. The flag defaults to false. Outgoing Google Meet sharing continues to use the [existing M5 settings](RECALL_SCREEN_SHARING.md).

Ask naturally in Egyptian Arabic or English. Examples include “يا آدم، اعمل رسم معماري من اللي قرأته في الـREADME”، “لخّص اللي اتفقنا عليه في سلايد”، “السلايد اللي بعده”، and “ارجع للمتصفح”. Ask explicitly to share with the meeting. Saying “stop speaking” revokes the current voice turn. A separate request stops screen sharing.

## Tool contract

`present_visual` uses one action enum, the current completed `request_text`, and `user_requested`. `create_presentation` and `update_presentation` take a `slides_json` string containing a typed deck of up to five slides and an optional `project_name` for catalog evidence. A flat string keeps the native Gemini declaration compatible with its existing schema converter. The backend parses and validates the nested structure.

- `create_presentation` and `update_presentation` replace the deck and show slide one.
- `show_presentation` shows the current slide. `next_slide` and `previous_slide` move in order.
- `highlight_presentation_element` selects a one-based element. Zero clears the selection.
- `return_to_browser` switches the same viewer back to the retained browser. `close_presentation` discards the deck and returns to browser mode.

Supported kinds are summary, architecture, comparison table, numeric chart, syntax-highlighted code, timeline, and flowchart. Factual slides require an exact excerpt from recorded meeting context, inspected browser content, or a registered project. A chart requires each label and its number adjacent in the excerpt as `Label: number`. Proposals and illustrations carry a visible label. Exact quotation checks establish a source. Semantic support for paraphrases and diagram relationships still depends on the model using that source accurately.

## Rendering and lifecycle

Trusted local HTML/CSS and declarative diagram shapes render to a 1280×720 PNG in a short-lived offline Chromium process. Content is escaped, user markup is rejected outside literal code, Chromium blocks resource loading, and CSP denies scripts and external resources. Size and layout are checked before a frame is published. Overflow prompts the caller to split or shorten the visual. Rendering occurs on demand with at most two parallel renderer processes. Existing viewport acknowledgment and voice gating withhold the slide payload if the designated viewer misses the revision.

Switching the display source keeps the browser instance and the same WebSocket channel. A persona handoff uses M6 departure confirmation, cleans up the outgoing share, and keeps the deck and page when safe. The replacement can restore the presentation context, and an explicit sharing request enables its own existing Recall bot's output. Visuals and screenshots stay in process memory during production use. Supabase retains its existing four tables.

## Windows verification

After the existing Python and browser test dependencies are installed:

```powershell
New-Item -ItemType Directory -Path .\data -Force | Out-Null
.\.venv\Scripts\python.exe -m pytest -q -s tests/integration/test_dynamic_presentations.py --basetemp data/m7-tests
```

For the real Chromium viewer demo with the public Meeting Agent README and optional local evidence images:

```powershell
$env:MEETING_AGENT_M7_PUBLIC_GITHUB = '1'
$env:MEETING_AGENT_M7_ARTIFACT_DIR = (Join-Path (Get-Location) 'data/m7-evidence')
try {
    .\.venv\Scripts\python.exe -m pytest -q -s tests/integration/test_dynamic_presentations.py::test_m7_viewer_demo --basetemp data/m7-public
} finally {
    Remove-Item Env:MEETING_AGENT_M7_PUBLIC_GITHUB,Env:MEETING_AGENT_M7_ARTIFACT_DIR
}
```

The demo mocks Gemini, Recall, LiveKit, and project registration. Its public GitHub fetch, Chromium rendering, viewer transport, and render acknowledgments are real. The provider pilot still requires separate authorization.

One Windows public-README run measured deck validation at 1.06 ms and the browser-to-architecture tool call at 15.10 s end to end. The architecture render took 13.91 s including renderer startup and scheduling, PNG publication took 0.04 ms, and viewer acknowledgment followed publication by 100.74 ms. The summary render took 9.86 s. Returning to the browser took 1.29 s for capture and 117.02 ms for viewer acknowledgment. During a 1.12 s idle sample the revision count stayed fixed and child processes used 32.2% of one core and about 1,160 MiB summed RSS. Peak sampled child RSS during the architecture operation was about 1,683 MiB. Newly sampled child processes used about 131.5% of one core during that operation. These are single-run local process measurements and include Chromium overhead.

## Acceptance

- Verify the native tool declaration for all four personas and check that the flag defaults off.
- Verify presentation types, Arabic direction, overflow, size limits, factual citations, and escaped code.
- Verify a real viewer acknowledges the published revision and voice tools suppress narration for unacknowledged or cancelled revisions.
- Verify the browser survives display switching and the replacement persona can explicitly resume the same deck with its own bot. Check that leaving clears the presentation.
- Verify the live Gemini model reliably produces the structured argument and speaks after the visible frame in a separately approved Google Meet pilot. This provider acceptance check remains pending.

## Rollback

Set `DYNAMIC_PRESENTATIONS_ENABLED=false` and restart after ending active meetings. This removes the presentation tool from the agent and keeps the established browser and sharing configuration available. M7 requires no database rollback.

## Implementation files

- `app/browser/visuals.py`, `app/browser/visual.css`, and `app/browser/render_visual.cjs` define validation, grounding, layout, and one-shot rendering.
- `app/browser/voice_api.py` and `app/browser/presentation.py` reuse the meeting operation queue, display state, and acknowledgment barrier.
- `app/agent/browser_tools.py`, `app/agent/worker.py`, and `app/main.py` connect the native voice tool and restore presentation context after a handoff.
- `app/config/settings.py`, `.env.example`, and `pyproject.toml` configure the feature and package the template. `README.md` links to this guide.
- `tests/integration/test_dynamic_presentations.py` and `tests/browser/presentation_probe.cjs` verify the visual and viewer paths.
