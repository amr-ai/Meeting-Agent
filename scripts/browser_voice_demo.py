"""Explicitly launch the loopback-only M3 Adam microphone session."""
import argparse
import webbrowser
from urllib.parse import urlsplit

import httpx
from pydantic import SecretStr

from app.config.settings import ROOT, Settings


def create_local_app():
    from app.main import create_app

    settings = Settings()
    if not (settings.browser_voice_available and settings.browser_voice_local_demo):
        raise RuntimeError('Enable the M3 demo flags and configure the Supabase catalog first')
    settings = settings.model_copy(update={'database_path': ROOT / 'data' / 'm3-microphone.sqlite3',
                                          'recall_api_key': SecretStr('')})
    return create_app(settings, archive_writes=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--api', default='http://127.0.0.1:8012')
    parser.add_argument('--project', default='Meeting Agent')
    parser.add_argument('--viewer', action='store_true', help='Open the optional silent M4 preview')
    args = parser.parse_args()
    origin = urlsplit(args.api)
    if (origin.scheme != 'http' or origin.hostname not in {'127.0.0.1', 'localhost', '::1'}
            or origin.username is not None or origin.path not in {'', '/'} or origin.query or origin.fragment):
        parser.error('Use the local HTTP origin of the M3 demo API')
    settings = Settings()
    if args.viewer and not settings.browser_presentation_enabled:
        parser.error('Enable BROWSER_PRESENTATION_ENABLED in the demo terminals first')
    sid = None
    with httpx.Client(base_url=args.api, trust_env=False, timeout=15,
                      headers={'Authorization': 'Bearer ' + settings.admin_api_key.get_secret_value()}) as http:
        try:
            response = http.post('/api/browser-demo/session', json={'project_name': args.project})
            response.raise_for_status()
            data = response.json()
            sid = data['session_id']
            if args.viewer and not webbrowser.open_new(args.api.rstrip('/') + f'/presentation?session={sid}'):
                parser.exit(1, 'Could not open the local presentation viewer.\n')
            if not webbrowser.open(args.api.rstrip('/') + data['bridge_path']):
                parser.exit(1, 'Could not open the local microphone page.\n')
            input('In your browser, press Start microphone. Press Enter here when finished to end the session.\n')
        except (EOFError, KeyboardInterrupt):
            pass
        except httpx.HTTPError as exc:
            status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else 'network error'
            parser.exit(1, f'Microphone demo could not start ({status}).\n')
        finally:
            if sid is not None:
                try:
                    http.post(f'/api/meetings/{sid}/leave').raise_for_status()
                except httpx.HTTPError:
                    print('Session cleanup could not be confirmed. Stop the isolated demo API.')


if __name__ == '__main__':
    main()
