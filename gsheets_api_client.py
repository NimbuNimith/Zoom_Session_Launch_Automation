"""
gsheets_api_client.py
---------------------
Python client for the Google Sheets Apps Script API.
Fetches sessions for a moderator/date and returns CSV-compatible dicts.
"""

import requests
from datetime import date, datetime
from typing import Optional, List, Dict, Any
from dataclasses import dataclass

from prism_config import GSHEETS_APPS_SCRIPT_URL


@dataclass
class GSheetsError(Exception):
    """Custom error for GSheets API failures."""
    code: str
    message: str
    status_code: int


class GSheetsAPIClient:
    """
    Client for the Apps Script Web App deployed on the master Google Sheet.
    
    Usage:
        client = GSheetsAPIClient("https://script.google.com/macros/s/SCRIPT_ID/exec")
        sessions = client.fetch_sessions("Nimith Shetty", date(2026, 1, 9))
    """
    
    def __init__(self, apps_script_url: str, timeout: int = 30):
        """
        Args:
            apps_script_url: Full URL of deployed Apps Script Web App
                           (e.g., https://script.google.com/macros/s/ABC123/exec)
            timeout: Request timeout in seconds
        """
        self.base_url = apps_script_url.rstrip('/')
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({
            'User-Agent': 'Zoom-Prism-CommandCenter/1.0',
            'Accept': 'application/json'
        })
    
    def fetch_sessions(self, moderator: str, target_date: Optional[date] = None, fresh: bool = False) -> List[Dict[str, Any]]:
        """
        Fetch sessions for a moderator on a specific date.

        Args:
            moderator: Exact moderator name as appears in Combined!Moderator column
            target_date: Date to fetch (defaults to today)
            fresh: ask the sheet to re-read its data now instead of answering from the copy it
                   refreshes every hour (older script versions ignore this)

        Returns:
            List of session dicts with exact CSV_FORMAT.md column keys
            
        Raises:
            GSheetsError: On API failure, empty results, or malformed response
        """
        if target_date is None:
            target_date = date.today()
        
        params = {
            'moderator': moderator,
            'date': target_date.isoformat()  # YYYY-MM-DD
        }
        if fresh:
            params['fresh'] = '1'

        try:
            resp = self.session.get(self.base_url, params=params, timeout=self.timeout)
        except requests.Timeout:
            raise GSheetsError('TIMEOUT', f'Request timed out after {self.timeout}s', 408)
        except requests.RequestException as e:
            raise GSheetsError('NETWORK_ERROR', f'Network error: {e}', 0)
        
        if resp.status_code != 200:
            raise GSheetsError(
                'HTTP_ERROR',
                f'Apps Script returned {resp.status_code}: {resp.text[:200]}',
                resp.status_code
            )
        
        try:
            data = resp.json()
        except ValueError:
            raise GSheetsError('INVALID_JSON', 'Response is not valid JSON', resp.status_code)
        
        if not data.get('success'):
            error_code = data.get('error', 'UNKNOWN')
            message = data.get('message', 'Unknown error')
            raise GSheetsError(error_code, message, resp.status_code)
        
        sessions = data.get('sessions', [])
        if not sessions:
            raise GSheetsError(
                'NO_SESSIONS',
                f'No sessions found for "{moderator}" on {target_date.isoformat()}',
                200
            )
        
        # Validate and normalize each session
        validated = []
        for s in sessions:
            if not s.get('Meeting Link') and s.get('Type') == 'PRISM':
                # PRISM sessions have empty Meeting Link - will be fetched later via Prism API
                pass
            elif not s.get('Meeting Link'):
                # Skip rows with no link at all
                continue
            validated.append(self._normalize_session(s))
        
        return validated
    
    def fetch_moderators(self, target_date: Optional[date] = None, fresh: bool = False) -> List[str]:
        """
        Fetch list of moderators who have sessions on a given date.
        Used to populate the moderator dropdown in the sync dialog.

        Args:
            target_date: Date to check (defaults to today)
            fresh: ask the sheet to re-read its data now (see fetch_sessions)

        Returns:
            Sorted list of moderator names (non-empty, deduplicated)
        """
        if target_date is None:
            target_date = date.today()
        
        params = {
            'action': 'moderators',
            'date': target_date.isoformat()
        }
        if fresh:
            params['fresh'] = '1'

        try:
            resp = self.session.get(self.base_url, params=params, timeout=self.timeout)
        except requests.RequestException as e:
            raise GSheetsError('NETWORK_ERROR', f'Network error: {e}', 0)
        
        if resp.status_code != 200:
            raise GSheetsError('HTTP_ERROR', f'Status {resp.status_code}', resp.status_code)
        
        try:
            data = resp.json()
        except ValueError:
            raise GSheetsError('INVALID_JSON', 'Response is not valid JSON', resp.status_code)
        
        if not data.get('success'):
            raise GSheetsError(data.get('error', 'UNKNOWN'), data.get('message', ''), resp.status_code)
        
        return data.get('moderators', [])

    def fetch_token(self) -> str:
        """
        Fetch the Prism API bearer token from the sheet's Config tab, via
        the Apps Script's `action=token` branch, so the token doesn't have
        to live in the app's code.

        Returns:
            The token string (never empty)

        Raises:
            GSheetsError: network/HTTP failure, non-JSON reply, the script
            reporting failure (e.g. Config tab missing or the cell empty),
            or a script that hasn't been updated with the token branch yet
            (it then falls through to the default session lookup and
            answers MISSING_PARAMS).
        """
        try:
            resp = self.session.get(self.base_url, params={'action': 'token'}, timeout=self.timeout)
        except requests.Timeout:
            raise GSheetsError('TIMEOUT', f'Request timed out after {self.timeout}s', 408)
        except requests.RequestException as e:
            raise GSheetsError('NETWORK_ERROR', f'Network error: {e}', 0)

        if resp.status_code != 200:
            raise GSheetsError('HTTP_ERROR', f'Status {resp.status_code}', resp.status_code)

        try:
            data = resp.json()
        except ValueError:
            raise GSheetsError('INVALID_JSON', 'Response is not valid JSON', resp.status_code)

        if not data.get('success'):
            raise GSheetsError(data.get('error', 'UNKNOWN'), data.get('message', ''), resp.status_code)

        token = str(data.get('token') or '').strip()
        if not token:
            raise GSheetsError('EMPTY_TOKEN', 'The script returned success but no token', resp.status_code)
        return token

    def fetch_chat_webhook(self) -> str:
        """The shared Google Chat room's webhook URL, from the Apps Script's Script Properties
        (`action=chat_webhook`; set via the sheet menu Command Center > Set Chat webhook). It is a
        secret, so it is fetched like the Prism token instead of living in the app.
        Raises GSheetsError like fetch_token (an older script without the action answers
        MISSING_PARAMS; nothing configured yet answers EMPTY_WEBHOOK)."""
        try:
            resp = self.session.get(self.base_url, params={'action': 'chat_webhook'}, timeout=self.timeout)
        except requests.Timeout:
            raise GSheetsError('TIMEOUT', f'Request timed out after {self.timeout}s', 408)
        except requests.RequestException as e:
            raise GSheetsError('NETWORK_ERROR', f'Network error: {e}', 0)
        if resp.status_code != 200:
            raise GSheetsError('HTTP_ERROR', f'Status {resp.status_code}', resp.status_code)
        try:
            data = resp.json()
        except ValueError:
            raise GSheetsError('INVALID_JSON', 'Response is not valid JSON', resp.status_code)
        if not data.get('success'):
            raise GSheetsError(data.get('error', 'UNKNOWN'), data.get('message', ''), resp.status_code)
        url = str(data.get('url') or '').strip()
        if not url:
            raise GSheetsError('EMPTY_WEBHOOK', 'The script returned success but no webhook URL', resp.status_code)
        return url

    def fetch_zoom_start_url(self, meeting_id: str) -> str:
        """One meeting's host START link, looked up by the Apps Script with the Zoom credentials it
        holds (`action=zoom_start_url`; the credentials never reach this app). Needs this build's app
        key (zoom_start.app_key). Raises GSheetsError like fetch_token; the script's own refusals come
        back as codes such as FORBIDDEN, NOT_DUE, RATE_LIMITED, ZOOM_NOT_CONFIGURED, ZOOM_API_ERROR."""
        from zoom_start import app_key
        key = app_key()
        if not key:
            raise GSheetsError('ZOOM_NOT_CONFIGURED', 'This build has no Zoom app key', 0)
        try:
            resp = self.session.get(self.base_url, timeout=self.timeout,
                                    params={'action': 'zoom_start_url', 'meeting_id': meeting_id, 'key': key})
        except requests.Timeout:
            raise GSheetsError('TIMEOUT', f'Request timed out after {self.timeout}s', 408)
        except requests.RequestException as e:
            raise GSheetsError('NETWORK_ERROR', f'Network error: {type(e).__name__}', 0)
        if resp.status_code != 200:
            raise GSheetsError('HTTP_ERROR', f'Status {resp.status_code}', resp.status_code)
        try:
            data = resp.json()
        except ValueError:
            raise GSheetsError('INVALID_JSON', 'Response is not valid JSON', resp.status_code)
        if not data.get('success'):
            raise GSheetsError(data.get('error', 'UNKNOWN'), data.get('message', ''), resp.status_code)
        url = str(data.get('start_url') or '').strip()
        if not url:
            raise GSheetsError('ZOOM_NO_START_URL', 'The script returned success but no start link', resp.status_code)
        return url

    def prism_relay(self, action: str, **params) -> Dict[str, Any]:
        """Asks the Apps Script to make a fixed Prism call from Google's servers (`action=prism_lookup` or
        `prism_status`), for when Cloudflare refuses the request from this PC. Returns the script's reply
        (its `data` is Prism's GraphQL `data`). Needs this build's app key (zoom_start.app_key). Raises
        GSheetsError like fetch_token; PRISM_HTTP / PRISM_ERROR carry Prism's own answer in the message."""
        from zoom_start import app_key
        key = app_key()
        if not key:
            raise GSheetsError('NO_APP_KEY', 'This build has no app key for the Google-side Prism relay', 0)
        query = {'action': action, 'key': key}
        query.update({k: v for k, v in params.items() if v not in (None, '')})
        try:
            resp = self.session.get(self.base_url, timeout=max(self.timeout, 45), params=query)
        except requests.Timeout:
            raise GSheetsError('TIMEOUT', 'The Google-side Prism relay timed out', 408)
        except requests.RequestException as e:
            raise GSheetsError('NETWORK_ERROR', f'Network error: {type(e).__name__}', 0)
        if resp.status_code != 200:
            raise GSheetsError('HTTP_ERROR', f'Status {resp.status_code}', resp.status_code)
        try:
            data = resp.json()
        except ValueError:
            raise GSheetsError('INVALID_JSON', 'Response is not valid JSON', resp.status_code)
        if not data.get('success'):
            msg = data.get('message', '')
            if data.get('http'):
                msg = f"HTTP {data['http']}: {msg}"
            # An Apps Script deployment that predates the relay treats the call as a roster lookup.
            if data.get('error') == 'MISSING_PARAMS':
                msg = 'The Apps Script has no Prism relay yet (needs the new deployment version)'
            raise GSheetsError(data.get('error', 'UNKNOWN'), msg, resp.status_code)
        return data

    def _normalize_session(self, raw: Dict[str, Any]) -> Dict[str, str]:
        """Ensure all CSV_FORMAT.md columns exist with string values."""
        csv_columns = [
            'Type', 'Meeting Link', 'Program Name', 'Session Topic / Name',
            'Moderator Name', 'Session Start Time', 'Session End Time',
            'Meeting Code', 'Host Email', 'Host Password',
            'Prism Type', 'Prism Session ID', 'Prism Session Group ID'
        ]
        
        normalized = {}
        for col in csv_columns:
            val = raw.get(col, '')
            # Ensure we return a string, even if None
            normalized[col] = str(val).strip() if val is not None else ''
        
        return normalized


def create_client_from_settings() -> Optional[GSheetsAPIClient]:
    """
    Factory: create client from app settings.
    Falls back to the default URL from prism_config if not configured in settings.
    """
    from app_settings import get_settings
    settings = get_settings()
    url = settings.value('gsheets/apps_script_url', '')
    if not url:
        url = GSHEETS_APPS_SCRIPT_URL  # Use the default from prism_config
    return GSheetsAPIClient(url)