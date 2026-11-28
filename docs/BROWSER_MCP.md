# Local Playwright MCP (M2)

M2 adds a Python browser adapter to the FastAPI application's private state. It starts one isolated Chromium browser on demand per canonical meeting. It uses the existing owner-scoped project catalog and accepts public GitHub repository resources. It has no browser HTTP endpoint, dashboard controls, or voice-tool registration. `BROWSER_MCP_ENABLED` defaults to `false` and `BROWSER_HEADLESS` defaults to `true`.

[M3 browser voice controls and the optional local microphone demo](BROWSER_VOICE.md) use this same adapter.

## Windows setup

Use Python 3.13 and Node.js 22 or higher. From the repository root, with the existing virtual environment and Supabase catalog configured:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.lock -r requirements-browser.lock
npm.cmd ci --include=dev --ignore-scripts
$env:PLAYWRIGHT_SKIP_BROWSER_GC = '1'
node .\node_modules\playwright\cli.js install --no-shell chromium
```

The locks select Microsoft Playwright MCP `0.0.86`, its Playwright engine `1.66.0-alpha-2026-11-18`, and Python MCP SDK `1.30.0`. The server starts from the installed package over private stdio. Each run uses the Playwright-managed Chrome for Testing executable with an isolated, temporary context. [Microsoft Playwright MCP](https://github.com/microsoft/playwright-mcp), [Official Python MCP SDK](https://github.com/modelcontextprotocol/python-sdk)

## Demonstration

Run the fixture demo on a machine with no Supabase credentials. Its HTML is supplied in process. It makes no network request for the fixture.

```powershell
.\.venv\Scripts\python.exe -m scripts.browser_demo --fixture --benchmark --output .\data\m2-fixture.png
```

For the real project, use the existing ignored `.env` with a scoped Supabase runtime role. Set the flag for this PowerShell process and run the demo. `--headed` shows the isolated window and `--pause` controls the time between steps. Omit `--headed` for the default headless run. The demo resolves the project and its registered GitHub link through the application repository. Use `--resource-key` if the project has several GitHub links.

```powershell
$env:BROWSER_MCP_ENABLED = 'true'
.\.venv\Scripts\python.exe -m scripts.browser_demo --headed --pause 3 --output .\data\m2-github.png
Remove-Item Env:BROWSER_MCP_ENABLED
```

The demo opens the repository, reads semantic headings and a section excerpt, follows the selected README section, scrolls, saves one viewport PNG, and verifies the browser process tree exited. `--section` selects a different heading. `--benchmark` emits one timing per operation plus summed Node/Chromium RSS and CPU usage as a percentage of one logical core. Startup includes the first semantic snapshot and document fetch. Warm navigation uses the session's cached document. Idle sampling lasts 1.5 seconds. The active sample runs three snapshot, scroll, and capture cycles. Compare fixture and GitHub runs independently.

## Browser contract and security

- The adapter uses `browser_navigate`, `browser_snapshot`, `browser_click`, `browser_navigate_back`, `browser_tabs`, `browser_highlight`, `browser_hide_highlight`, `browser_mouse_wheel`, `browser_take_screenshot`, and `browser_close`. It validates schemas and uses a fixed operation allowlist. Semantic references must come from the current browser revision. Clicks are limited to links within the registered resource. One session can have up to five tabs.
- The backend fetches anonymous HTTPS HTML using verified TLS and numeric public IPv4 destinations. It validates every redirect against the registered origin and repository path. It sends no provider credentials, cookies, or proxy-environment settings. It blocks private and reserved DNS results, downloads, and oversized documents.
- Chromium is offline. The backend fetches bounded stylesheets and raster images from approved GitHub asset URLs. Trusted Playwright initialization loads the styles into the approved top-level HTML and serves the images from a per-session directory. Page scripts, service workers, forms, live network access, popups, uploads and downloads are blocked. The public repository view is static and can look different from signed-in GitHub. The process runs in the Chromium sandbox with a fail-closed proxy fallback. Windows isolation here is enforced by the application and Chromium, with neither an OS firewall policy nor a network namespace. Keep access limited to this anonymous, public, registered-resource workflow.
- Webpage titles, labels and contents are untrusted reference data. Browser tool calls never receive JavaScript, Playwright snippets, selectors from page content, arbitrary file paths, or the MCP tool catalog. The backend records no page contents or screenshot bytes in Supabase.
- `BrowserFrame` carries a revision, image MIME type, dimensions and bytes. Capture is explicit, uses a 1280×720 viewport, and returns a bounded PNG. The temporary copy is removed after capture. The demo copies the frame to the explicitly requested local output. A future display can consume `BrowserFrame` directly.
- The FastAPI supervisor closes sessions after their canonical meeting ends, and application shutdown closes the remaining browser sessions. The demo closes its browser independently. Browser operations that time out or are cancelled terminate the private MCP process tree.

## Verification and rollback

```powershell
$m2TestTemp = 'data/pytest-m2-' + [guid]::NewGuid().ToString('N')
.\.venv\Scripts\python.exe -m pytest -q --basetemp $m2TestTemp tests/integration/test_browser_mcp.py
```

Keep `BROWSER_MCP_ENABLED=false` or unset the process override to disable the feature. If you previously enabled it in the running API, restart that API with the flag disabled. There is no hosted migration or data rollback. Remove the M2 source changes as a patch scoped to this milestone so existing M1 edits in `app/main.py` and `app/meeting/project_api.py` survive.
