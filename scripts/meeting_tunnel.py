"""Join a consenting meeting from one URL, using local .env credentials."""
import argparse
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import webbrowser
from contextlib import ExitStack
from urllib.parse import urlparse

import httpx

from app.config.settings import ROOT, Settings
from app.meeting.security import validate_meeting_url
from app.observability.conversation import ConversationConsole


def read_health(client: httpx.Client, origin: str) -> tuple[dict | None, str | None]:
    try:
        response = client.get(origin.rstrip('/') + '/health', timeout=3)
        if response.status_code != 200:
            ngrok_error = response.headers.get('ngrok-error-code', '')
            detail = f' ({ngrok_error})' if ngrok_error.startswith('ERR_NGROK_') and ngrok_error[10:].isdigit() else ''
            return None, f'HTTP {response.status_code}{detail}'
        health = response.json()
        if health.get('status') in {'ok', 'degraded'}:
            return health, None
    except httpx.HTTPError as exc:
        return None, type(exc).__name__
    except (ValueError, AttributeError):
        pass
    return None, 'unexpected health response'


def wait_ready(client: httpx.Client, origin: str, process: subprocess.Popen, seconds: int, log_name: str) -> dict:
    deadline = time.monotonic() + seconds
    error = None
    while time.monotonic() < deadline:
        health, error = read_health(client, origin)
        if health is not None:
            return health
        exit_code = process.poll()
        if exit_code is not None:
            raise RuntimeError(f'Startup process exited with code {exit_code}. See data/{log_name}.')
        time.sleep(1)
    raise RuntimeError(f'Startup timed out. Last health check returned {error}. See data/{log_name}.')


def stop_owned(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    try:
        process.send_signal(signal.CTRL_BREAK_EVENT if os.name == 'nt' else signal.SIGINT)
        process.wait(timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()


def main(*, dashboard: bool = False) -> int:
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    settings = Settings()
    if not dashboard:
        print('Only use meetings whose participants consent to the assistant and transcription.')
        meeting_url = input('Authorized, consenting Google Meet / Zoom / Teams URL: ').strip()
        try:
            validate_meeting_url(meeting_url)
        except ValueError as exc:
            print(str(exc))
            return 1
    public = urlparse(settings.public_base_url)
    if public.scheme != 'https' or not public.hostname or public.path not in {'', '/'}:
        print('Set PUBLIC_BASE_URL to your ngrok HTTPS origin in .env first.')
        return 1
    executable = shutil.which('ngrok')
    if not executable or not settings.ngrok_authtoken.get_secret_value():
        print('Install ngrok and set NGROK_AUTHTOKEN in .env first.')
        return 1
    if not settings.recall_api_key.get_secret_value() or not settings.recall_webhook_secret.get_secret_value():
        print('Set Recall API and workspace signing keys in .env first.')
        return 1
    environment = os.environ.copy()
    environment['NGROK_AUTHTOKEN'] = settings.ngrok_authtoken.get_secret_value()
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == 'nt' else 0
    owned = []
    session_id = None
    join_pending = False
    cleanup = False
    exit_code = 0
    with ExitStack() as stack:
        client = stack.enter_context(httpx.Client(timeout=45, follow_redirects=False))
        auth = {'Authorization': 'Bearer ' + settings.admin_api_key.get_secret_value()}
        try:
            api_port = urlparse(settings.api_base_url).port or 80
            (ROOT / 'data').mkdir(exist_ok=True)
            runtime_health, _ = read_health(client, settings.api_base_url)
            if runtime_health is None:
                print('Starting API and voice worker...', flush=True)
                log = stack.enter_context((ROOT / 'data/meeting-services.log').open('w', encoding='utf-8'))
                process = subprocess.Popen([sys.executable, str(ROOT / 'scripts/launch.py')],
                    cwd=ROOT, env=environment, stdout=log, stderr=subprocess.STDOUT, creationflags=flags)
                owned.append(process)
                runtime_health = wait_ready(client, settings.api_base_url, process, 180, 'meeting-services.log')
            instance_id = runtime_health.get('instance_id')
            if not instance_id or runtime_health.get('protocol_version', 0) < (12 if settings.screen_enabled else 10):
                raise RuntimeError('An older API is still running. Close the previous launcher, then run Start-Meeting-Tunnel.cmd again.')
            if dashboard and not (runtime_health.get('dashboard') and runtime_health.get('persona_handoff')):
                raise RuntimeError('Restart the existing meeting services to load the latest dashboard features.')
            public_health, _ = read_health(client, settings.public_base_url)
            if public_health is None:
                print('Starting public audio tunnel...', flush=True)
                log = stack.enter_context((ROOT / 'data/meeting-tunnel.log').open('w', encoding='utf-8'))
                inspection = ['--inspect=false'] if settings.recall_screenshare_available else []
                process = subprocess.Popen([executable, 'http', f'http://127.0.0.1:{api_port}', '--url', settings.public_base_url,
                    '--log', 'stdout', '--log-format', 'json', '--log-level', 'info', *inspection],
                    cwd=ROOT, env=environment, stdout=log, stderr=subprocess.STDOUT, creationflags=flags)
                owned.append(process)
                public_health = wait_ready(client, settings.public_base_url, process, 45, 'meeting-tunnel.log')
            if public_health.get('instance_id') != instance_id:
                raise RuntimeError(f'The public tunnel reaches a different API. Point it to port {api_port} '
                                   'and run Start-Meeting-Tunnel.cmd again.')
            if dashboard:
                dashboard_url = f'http://127.0.0.1:{api_port}/dashboard'
                print(f'Meeting dashboard: {dashboard_url}', flush=True)
                print('Keep this window open while using the meeting dashboard.', flush=True)
                try:
                    webbrowser.open(dashboard_url, new=2)
                except (webbrowser.Error, OSError):
                    print('Open the dashboard address above in your browser.', flush=True)
                while True:
                    time.sleep(1)
            runtime_screen = runtime_health.get('screen_features')
            if runtime_screen is not None:
                screen_message = ('available on request; voice input runs independently' if runtime_screen.get('capture') and runtime_screen.get('vision') else
                                  'capture enabled, vision disabled' if runtime_screen.get('capture') else
                                  'disabled; the agent will not receive shared-screen images')
                print('[Screen] ' + screen_message, flush=True)
            else:
                print('[Screen] Runtime capability status unavailable; restart services to load screen diagnostics.', flush=True)
            print('Sending the assistant to the meeting. Admit it if the platform asks...', flush=True)
            join_pending = True
            response = client.post(settings.api_base_url.rstrip('/') + '/api/meetings', headers=auth,
                json={'meeting_url': meeting_url, 'consent_confirmed': True})
            response.raise_for_status()
            result = response.json()
            session_id = result['session_id']
            (ROOT / 'data/last-meeting.json').write_text(json.dumps(result, indent=2), encoding='utf-8')
            print('Meeting session: ' + session_id, flush=True)
            print('Keep this window open. Press Ctrl+C to leave.', flush=True)
            last_status = None
            console = ConversationConsole(lambda text: print(text, flush=True))
            conversation_api_available = True
            failures = 0
            while True:
                try:
                    response = client.get(settings.api_base_url.rstrip('/') + f'/api/meetings/{session_id}', headers=auth)
                    response.raise_for_status()
                    status = response.json()['status']
                    if status in {'done', 'left', 'failed'}:
                        print('Meeting status: ' + status, flush=True)
                        cleanup = True
                        break
                    feed = client.get(settings.api_base_url.rstrip('/') + f'/api/meetings/{session_id}/live-context',
                                      headers=auth, params={'after': console.cursor})
                    feed.raise_for_status()
                    payload = feed.json()
                except (httpx.HTTPError, ValueError, KeyError) as exc:
                    failures += 1
                    if failures == 1:
                        print(f'Meeting monitoring interrupted ({type(exc).__name__}); retrying. '
                              'The meeting has not been left. Press Ctrl+C to leave.', flush=True)
                    time.sleep(min(10, .5 * 2 ** min(failures, 5)))
                    continue
                if failures:
                    print('Meeting monitoring reconnected.', flush=True)
                    failures = 0
                if status != last_status:
                    print('Meeting status: ' + status, flush=True)
                    last_status = status
                if 'messages' in payload:
                    try:
                        console.display(payload)
                    except (KeyError, TypeError, ValueError):
                        if conversation_api_available:
                            print('Conversation display received incomplete data; meeting retained.', flush=True)
                            conversation_api_available = False
                elif conversation_api_available:
                    print('Live conversation display unavailable. Restart the API to load the updated endpoints.', flush=True)
                    conversation_api_available = False
                time.sleep(.5)
        except KeyboardInterrupt:
            cleanup = True
            print('\nStopping the dashboard...' if dashboard else '\nLeaving the meeting...', flush=True)
        except (httpx.HTTPError, RuntimeError, OSError, ValueError) as exc:
            code = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__
            print(f'Meeting startup or monitoring failed ({code}). Check data/meeting-*.log and the server logs.')
            if isinstance(exc, RuntimeError):
                print(str(exc))
            if join_pending and session_id is None:
                print('For an ambiguous join timeout, inspect Recall before retrying to avoid duplicate bots.')
            exit_code = 1
        finally:
            if session_id and cleanup:
                try:
                    response = client.post(settings.api_base_url.rstrip('/') + f'/api/meetings/{session_id}/leave',
                                           headers=auth)
                    response.raise_for_status()
                except httpx.HTTPError:
                    print('Leave could not be confirmed. Check Recall or the leave CLI for session ' + session_id)
                    exit_code = 1
            if cleanup or session_id is None:
                for process in reversed(owned):
                    stop_owned(process)
            else:
                print('Services retained for the active meeting. Use the leave CLI or Recall to leave session ' + session_id)
    return exit_code


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--dashboard', action='store_true', help='Open the meeting dashboard')
    raise SystemExit(main(dashboard=parser.parse_args().dashboard))
