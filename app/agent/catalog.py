"""Submit model-authored catalog SQL through the authenticated meeting API."""
import httpx


class CatalogVoice:
    def __init__(self, agent):
        self.agent = agent

    async def query(self, sql):
        agent = self.agent
        url = agent.settings.api_base_url.rstrip('/') + f'/api/meetings/{agent.sid}/catalog/sql'
        headers = {'Authorization': 'Bearer ' + agent.settings.admin_api_key.get_secret_value()}
        try:
            response = await agent.http.post(url, headers=headers, json={'sql': sql}, timeout=12)
            if response.status_code == 422:
                result = {'status': 'invalid_query'}
            else:
                response.raise_for_status()
                result = response.json()
            if not isinstance(result, dict) or result.get('status') not in (
                'ok', 'invalid_query', 'query_timeout', 'catalog_too_large',
            ):
                result = {'status': 'unavailable'}
        except (httpx.HTTPError, ValueError):
            result = {'status': 'unavailable'}
        agent.telemetry.emit('catalog_sql_completed', status=result['status'])
        return result
