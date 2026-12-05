"""
prism_relay.py
----------------
Prism's API (lxp-api.upgrad.com) sits behind Cloudflare, which started answering HTTP 403 "Attention
Required! | Cloudflare" to requests that come straight from a PC (seen 2026-12-05: every morning session
failed with "Prism Link Fetch Failed"), while the same call made from Google's servers still passes.

So when Prism answers a Cloudflare block, prism_data_pull / prism_status_push hand the SAME fixed call to
the Apps Script (APPS_SCRIPT_TEMPLATE.js, actions prism_lookup / prism_status), which makes it from
Google's side with the Prism token it already holds. The app only sends ids; the script only runs two
fixed operations (a lookup, and the status change to "started"). Nothing here changes what is asked of
Prism - only where the call is made from.

After one block the relay is used straight away for a while (RELAY_STICKY_SECONDS), so a blocked PC does
not pay for a failed direct call on every lookup; the direct path is tried again afterwards.
"""

import threading
import time

RELAY_STICKY_SECONDS = 600

_lock = threading.Lock()
_use_relay_until = 0.0


def is_cloudflare_block(status_code, text) -> bool:
    """True for Cloudflare's own refusal page (HTTP 403 with its interstitial), as opposed to Prism
    itself refusing a request (those come back as JSON, e.g. an expired token)."""
    if status_code != 403:
        return False
    low = (text or "")[:4000].lower()
    return ("cloudflare" in low or "attention required" in low or "cf-ray" in low) and "<html" in low


def relay_preferred() -> bool:
    with _lock:
        return time.monotonic() < _use_relay_until


def note_blocked() -> None:
    global _use_relay_until
    with _lock:
        _use_relay_until = time.monotonic() + RELAY_STICKY_SECONDS


def reset() -> None:
    """For tests."""
    global _use_relay_until
    with _lock:
        _use_relay_until = 0.0


def _client():
    from gsheets_api_client import create_client_from_settings
    return create_client_from_settings()


def _fail(e) -> RuntimeError:
    return RuntimeError(
        "Prism refused this PC's request (Cloudflare HTTP 403) and the Google-side relay could not do it "
        f"either: [{getattr(e, 'code', 'ERROR')}] {getattr(e, 'message', e)}"
    )


def lookup(session_ids, with_group=True) -> dict:
    """Prism's liveSessions `data` for these session ids, fetched through the Apps Script."""
    from gsheets_api_client import GSheetsError
    try:
        reply = _client().prism_relay("prism_lookup", ids=",".join(session_ids), nogroup=None if with_group else "1")
    except GSheetsError as e:
        raise _fail(e) from e
    return reply.get("data") or {}


def push_status(prism_type, session_id, group_id=None) -> dict:
    """Sets one session to "started" through the Apps Script; returns Prism's mutation `data`."""
    from gsheets_api_client import GSheetsError
    try:
        reply = _client().prism_relay("prism_status", type=prism_type, id=session_id, group_id=group_id)
    except GSheetsError as e:
        raise _fail(e) from e
    return reply.get("data") or {}
