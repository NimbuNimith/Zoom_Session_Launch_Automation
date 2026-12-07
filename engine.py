"""
engine.py
----------
The async Playwright engine — launch/end/monitor/Prism-push. Ported from
Zoom_Ai_V54.py's business logic verbatim where it's Playwright/Prism
mechanics (selectors, timing, retry counts, the zoommtg:// protocol
blocker, URL conversion) — none of that is Tkinter-specific and none of
it changes here.

What DID change, and why:
  - Module-level globals (session_store, running_sessions,
    active_accounts, browser_instance, ...) are now instance state on an
    Engine object. Same data, no globals — makes this testable and
    removes the implicit "there is exactly one app" assumption.
  - `app.root.after(0, lambda: ...)` is gone. That existed purely to
    marshal calls from the asyncio thread back onto Tkinter's UI thread.
    With qasync, the asyncio loop and the Qt event loop are the SAME
    loop on the SAME thread — so engine code just calls
    `self.model.set_fields(...)` / `self.log(...)` directly. This is the
    concrete asyncio-native benefit PySide6 (via qasync) gives you here.
  - `session_store` (a dict) is replaced by `self.model`, a
    SessionTableModel — the Qt model IS the store, so a status update
    and a UI update are the same call, not two things kept in sync by
    hand.
"""

import asyncio
import os
import random
import re
import sys

from playwright.async_api import async_playwright

from models import SessionModel, SessionTableModel
from browser_setup import required_revision, browser_exe_path, remove_other_revisions
from zoom_start import valid_start_url, redact_secrets
from network_watch import NetworkWatch, probe_once, CHECK_EVERY as NETWORK_CHECK_EVERY
from prism_status_push import push_prism_live_status_async
from chat_watch import ChatWatchState, PAGE_READ_JS, SCROLL_CHAT_JS, match_callout, clean_name
import window_focus

MAX_SESSIONS_PER_ACCOUNT = 2

# Zoom's sign-in page sometimes can't reach reCAPTCHA ("Could not connect to the
# reCAPTCHA service") and the Sign In button then spins forever. Seen on
# 2026-10-12 with 4 and 2 Zoom sessions launching together: the whole 100 s wait
# was spent on it, 5 of 6 logins failed. So: only a couple of sign-ins at a time,
# and when the error persists, reload the sign-in page and try again.
MAX_CONCURRENT_SIGNINS = 1
BLOCK_EXTRA_TABS = True           # stop Zoom's pages opening extra tabs (see _BLOCK_POPUPS_JS)
STRAY_TAB_GRACE_SECONDS = 2.0     # a tab opened by a page is closed after this long unless it is the Zoom web client
MAX_CONCURRENT_LAUNCHES = 3       # sessions loading at the same time; the rest wait for a free slot (each headed Chrome window costs ~0.8 GB)
SIGNIN_WAIT_SECONDS = 100         # how long to wait for the password form to go away after pressing Sign in
SIGNIN_SLOW_EXTRA_SECONDS = 140   # a sign-in whose button is still spinning after 100 s is given up to this much longer
LOW_MEMORY_PERCENT = 10           # warn when less than this much RAM is free as a launch starts
NETWORK_WATCH_ENABLED = True      # warn in the Event Log when the internet turns slow or flaky while sessions are open (network_watch.py)
SHARE_ACCOUNT_SIGNIN = True       # one sign-in per Zoom account, reused by its other sessions (see _AccountAuth); False = every session signs in itself
SIGNIN_ATTEMPTS = 3
ZOOM_API_START_ENABLED = True     # use the Zoom API start link (no sign-in) when the Apps Script can give one; False = always sign in
ZOOM_API_TIMEOUT_SECONDS = 25     # the Apps Script has to wake up, get a Zoom token and look the meeting up
RECAPTCHA_ERROR_TEXT = "could not connect to the recaptcha service"
RECAPTCHA_PERSIST_SECONDS = 8            # error must stay on screen this long before it counts


class _RecaptchaUnavailable(Exception):
    pass


class PollStalled(RuntimeError):
    """A launch attempt did not finish in time (or could not get the page): retried, never fatal on its own."""
    short = "Failed: stalled"


# PollNotAvailable cases worth trying again later: the host may end the other poll or hand the host role back.
_POLL_RETRY_SHORTS = {"Failed: other poll running", "Failed: not host"}


class PollNotAvailable(RuntimeError):
    """The meeting simply doesn't have this Poll (missing, or only a Quiz). A retry
    would only open and read the same panel again, so none is made. `short` is
    what the row's Poll column shows."""
    def __init__(self, message: str, short: str):
        super().__init__(message)
        self.short = short

DEFAULT_POLL_NAME = "End Session Poll"   # fallback / default poll to pre-select
# Poll launch retries (see Engine._launch_poll_task). Until 2.8.4 a launch had 2 tries and no overall time limit, so a
# stalled page left a poll silent for 22 minutes (2026-10-31, until the meeting had already ended).
POLL_LAUNCH_MAX_ATTEMPTS = 8             # tries per launch, ...
POLL_ATTEMPT_TIMEOUT_SECONDS = 90        # ... each cut off after this long (the wait for the page lock included)
POLL_LOCK_WAIT_SECONDS = 30              # the participant scan shares the page; a launch waits at most this long for it
POLL_RETRY_PAUSE_SECONDS = 45            # between tries
POLL_MANUAL_RETRY_SECONDS = 300          # a hand-started launch keeps trying for this long (Auto-Pilot: until the session's end + the grace below)
POLL_RETRY_AFTER_END_SECONDS = 300       # Auto-Pilot's launch stops trying this long after the session's end time
AUTO_POLL_END_MINUTES = 15               # auto-launch poll(s) N minutes before End Time

# The host/co-host row-by-row scrape in get_zoom_participant_info is
# O(participant count) — the dominant cost of _participant_scan_loop
# once classes get large, and it runs for every LIVE session on every
# tick. Host rarely changes mid-session and co-host changes are rare
# and not time-critical for a monitoring dashboard, so once a host has
# been found at least once, _scan_one_participant only repeats the
# full row-by-row scrape every Nth tick — every other tick just
# refreshes the cheap participant COUNT (a single inner_text() call).
PARTICIPANT_FULL_SCAN_EVERY = 5          # every 5th tick (~60s at the current 12s interval)

# Moderator call-out watch (chat_watch.py): every live session's chat panel is read this often.
CHAT_WATCH_INTERVAL = 5                  # seconds between reads of one session's chat (all live sessions at once)
CHAT_LOCK_WAIT_SECONDS = 4               # a read skips its turn rather than queue behind a poll launch / participant scan
CHAT_READ_TIMEOUT_SECONDS = 8
CHAT_OPEN_COOLDOWN_SECONDS = 8           # the Chat button is a TOGGLE: never click it again sooner than this ...
CHAT_OPEN_MAX_CLICKS = 4                 # ... after this many clicks in a row that never produced a recognisable panel, ...
CHAT_OPEN_SLOW_COOLDOWN_SECONDS = 120    # ... only try this often (the panel may simply be unrecognisable; don't flap it)
CHAT_SCROLL_SETTLE_SECONDS = 0.4         # after scrolling the chat to its end, let Zoom draw the rows that came into view
CHAT_PROBE_AFTER_READS = 3              # reads in a row without a recognised chat before the page outline is saved
# Checked on a live Zoom web-client meeting (Dec 2026): the toolbar's Chat button is labelled "open the chat panel"
# (plus " N unread message(s)" when something is waiting) while the chat is closed and "close the chat panel" while
# it is open; next to it sits a separate "Chat Settings" arrow, and inside the chat window a "More chat options"
# button - none of those may be clicked to OPEN the chat.
_CHAT_NOT = ":not([aria-label*='settings' i]):not([aria-label*='close' i]):not([aria-label*='more chat' i])"
_CHAT_BTN_SEL = (
    "button[aria-label*='open the chat panel' i], "
    f"button[aria-label*='chat' i]{_CHAT_NOT}, [role='button'][aria-label*='chat' i]{_CHAT_NOT}, "
    f"button:has-text('Chat'){_CHAT_NOT}, [class*='footer'] [class*='chat' i]"
)
_CHAT_OPEN_BTN_SEL = "button[aria-label*='close the chat panel' i]"

_PARTICIPANTS_BTN_SEL = (
    "button:has-text('Participants'), "
    "[aria-label*='Participants'], "
    "button[aria-label*='participant']"
)
_HOST_RE   = re.compile(r"^(.*?)\s*\(\s*Host\b",    re.IGNORECASE)
_COHOST_RE = re.compile(r"^(.*?)\s*\(\s*Co-?host\b", re.IGNORECASE)

# ── Poll automation selectors ───────────────────────────────────────────
# Ported from a colleague's prism_auto_launcher.py — pure Playwright
# mechanics (drives Participants → More → Polls → <poll> → Launch on the
# Zoom web client), no app-framework dependency, so ported near-verbatim
# per this project's established porting convention (see engine.py's
# module docstring). Deliberately broad selectors with has-text()
# substring matches rather than exact-text regexes — that's what
# actually failed in earlier iterations, since the real DOM shape of
# these rows doesn't reliably match an exact-text assumption across Zoom
# web-client builds.
_MORE_BTN_SEL = (
    "button:has-text('More'):not([aria-label*='participants' i]), "
    "[aria-label='More'], [aria-label*='More button']"
)
_POLLS_MENU_ITEM_SEL = (
    "[role='menuitem']:has-text('Polls'), "
    "li:has-text('Polls'), "
    "div[role='menuitem']:has-text('Polls'), "
    "button:has-text('Polls'), "
    "a:has-text('Polls'), "
    "[class*='menu-item']:has-text('Polls'), "
    # Confirmed live 2026-09-28: the 'More' menu now sometimes renders as
    # a grid of tiles instead of a classic dropdown list — each tile is a
    # plain <div role="button" class="more-button__item-box"> (no
    # menuitem role, no button tag), which none of the selectors above
    # match, so 'Polls' item never appeared... was a real, accurate
    # error, not a false negative. This is the current known DOM for that
    # tile; kept alongside every older alternative above (not replacing
    # them) since Zoom has switched between dropdown-list and grid-tile
    # 'More' menus across different sessions in this same testing round.
    "[role='button']:has-text('Polls'), "
    ".more-button__item-box:has-text('Polls')"
)
_POLLS_PANEL_TITLE_SEL = "text=Polls/Quizzes"

LAUNCH_STATUSES = {
    "🔑 Logging in...", "🌍 Starting...",
    "🚀 Queued...", "Launching...",
    "🟣 Opening Prism...", "🟣 Detecting Layout...",
    "🟣 Setting Devices...", "🟣 Joining...",
}


def clean_url(url: str) -> str:
    url = url.strip()
    url = re.sub(r'[}]+#\w+$', '', url)
    url = re.sub(r'#\w+[}]*$', '', url)
    return url.rstrip('}').strip()


def detect_url_type(url: str) -> str:
    if re.search(r"/w/\d+", url):  return "w"
    if re.search(r"/wc/\d+", url): return "wc"
    if re.search(r"/s/\d+", url):  return "s"
    return "j"


def build_launch_url(mid: str, raw_url: str, mode: str = "start") -> str:
    """See Zoom_Ai_V54.py's version for the full rationale (zoommtg://
    handoff avoidance) — logic unchanged."""
    url_type = detect_url_type(raw_url)
    host_match = re.search(r'https?://([^/]+)/', raw_url)
    host = host_match.group(1) if host_match else "upgrad.zoom.us"
    tk  = re.search(r'tk=([^&\s}]+)',  raw_url)
    zak = re.search(r'zak=([^&\s}]+)', raw_url)
    pwd = re.search(r'pwd=([^&\s}]+)', raw_url)

    if url_type == "w":
        params = []
        if tk:  params.append(f"tk={tk.group(1)}")
        if pwd: params.append(f"pwd={pwd.group(1)}")
        params.append("prefer=1")
        return f"https://{host}/wc/{mid}/join?" + "&".join(params)

    base = f"https://{host}/wc/{mid}/{mode}"
    params = []
    if zak: params.append(f"zak={zak.group(1)}")
    if pwd: params.append(f"pwd={pwd.group(1)}")
    return base + ("?" + "&".join(params) if params else "")


def zoom_api_launch_url(mid: str, start_url: str) -> str:
    """Web-client launch address for a host start link from the Zoom API, on the same upgrad.zoom.us
    host the sign-in flow uses (the link's own host is a regional one)."""
    return re.sub(r"^https://[^/]+/", "https://upgrad.zoom.us/", build_launch_url(mid, start_url, mode="start"))


_SIGNIN_SKIP_SEL = ("button:has-text('Skip for now'), a:has-text('Skip for now'), "
                    "[role='button']:has-text('Skip for now')")


async def _skip_signin_interstitial(page) -> bool:
    """Zoom sometimes inserts a "Sign in faster with your face, fingerprint,
    or PIN" page (.../signin#/login/bind-passkey) after a correct password.
    It offers [Next] (create a passkey) and [Skip for now and sign in]; with
    no one clicking, the sign-in never finishes. Confirmed live 2026-10-09:
    the first login for each of two accounts stopped there (launch failed),
    and a manual Retry got through. Clicks "Skip for now" if it is on screen.
    Returns True if it clicked something."""
    try:
        btn = page.locator(_SIGNIN_SKIP_SEL).filter(visible=True).first
        if await btn.count() == 0:
            return False
        await btn.click(timeout=5000)
        return True
    except Exception:
        return False


async def _wait_until_signed_in(page, log, timeout: float = 60.0) -> bool:
    """After submitting the password: wait until the page has left the
    zoom.us/signin area, skipping the passkey offer if it appears. True once
    signed in, False if still stuck on a sign-in step after `timeout`."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if "/signin" not in page.url.lower():
            return True
        if await _skip_signin_interstitial(page):
            log("Zoom offered to set up a passkey — skipped it.", "info")
            await asyncio.sleep(1.5)
            continue
        await asyncio.sleep(0.5)
    return "/signin" not in page.url.lower()


async def _save_failure_screenshot(page, folder: str, label: str) -> str:
    """Screenshot of the meeting page when an automation step fails, saved in
    the app's data folder (next to the logs folder), so a failure can be diagnosed from
    what the page actually showed. Returns the path, or "" if it couldn't."""
    try:
        from applog import LOG_DIR
        d = os.path.join(os.path.dirname(LOG_DIR), folder)
        os.makedirs(d, exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9_-]+", "_", label)[:40] or "session"
        path = os.path.join(d, f"{safe}_{_now_hhmmss().replace(':', '-')}.png")
        await page.screenshot(path=path, timeout=8000)
        return path
    except Exception:
        return ""


async def _recaptcha_unavailable(page) -> bool:
    try:
        return RECAPTCHA_ERROR_TEXT in (await page.inner_text("body", timeout=3000)).lower()
    except Exception:
        return False


async def _signin_form_or_redirect(page, form_selector: str, timeout: float) -> str:
    """After opening zoom.us/signin: "form" as soon as the email form is on the page,
    "redirected" as soon as the page is no longer under /signin (Zoom sends an already
    signed-in browser straight on), "neither" if neither happens within `timeout`.

    This replaces a plain wait_for_selector on the form, which only ever returns when the form
    APPEARS - for a browser that is already signed in (a reused session) it sat out its whole
    100 s timeout before concluding it was signed in."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        try:
            if "/signin" not in page.url.lower():
                return "redirected"
            if await page.locator(form_selector).count() > 0:
                return "form"
        except Exception:
            pass
        if loop.time() >= deadline:
            return "neither"
        await asyncio.sleep(0.3)


_NAV_INTERRUPTED = "interrupted by another navigation"

# Zoom's sign-in/home page opens a blank tab (window.open) that then hops through advertising and
# analytics addresses (zoom.us -> s.company-target.com -> doubleclick.net) for ~15 s before closing
# itself (seen 2026-10-16). It is useless to us and costs memory, and Playwright cannot even see it
# while its first load hangs, so it can't be closed afterwards - it has to never open. This runs in
# every frame of every page of a session's browser context before the page's own scripts:
# window.open does nothing (and hands back a harmless stand-in, so the page's own code that sets
# `w.location = ...` afterwards doesn't throw) UNLESS it opens the Zoom web client itself
# (https://<anything>.zoom.us/wc/...), which a meeting join could need.
_BLOCK_POPUPS_JS = """
(() => {
  const real = window.open;
  const allowed = (u) => {
    try { const x = new URL(u, location.href);
          return x.protocol === 'https:' && /(^|\\.)zoom\\.us$/.test(x.hostname) && x.pathname.indexOf('/wc/') === 0; }
    catch (e) { return false; }
  };
  const stub = () => ({ closed: true, location: {}, opener: null, document: { write() {}, writeln() {}, close() {} },
                        close() {}, focus() {}, blur() {}, postMessage() {} });
  window.open = function (url, ...rest) {
    if (url && allowed(url)) return real.call(window, url, ...rest);
    return stub();
  };
})();
"""


def _meeting_id_of(url: str):
    m = re.search(r"/wc/(\d+)/", url or "")
    return m.group(1) if m else None


def _on_meeting_page(current_url: str, target_url: str) -> bool:
    """True when `current_url` is already the web-client page of the same meeting as
    `target_url` (Zoom redirects upgrad.zoom.us/wc/ID/start to app.zoom.us/wc/ID/start)."""
    mid = _meeting_id_of(target_url)
    return bool(mid) and _meeting_id_of(current_url) == mid and "zoom.us" in (current_url or "")


async def _signin_in_flight(page) -> bool:
    """The password page's Sign in button is still spinning ("Loading" in the page text) and
    Zoom has not shown its reCAPTCHA error: the request is slow, not refused."""
    try:
        text = (await page.inner_text("body", timeout=3000)).lower()
        return "loading" in text and RECAPTCHA_ERROR_TEXT not in text
    except Exception:
        return False


def _is_zoom_client_url(url: str) -> bool:
    """https://<anything>.zoom.us/wc/... - the Zoom web client, the one kind of popup that may stay open."""
    try:
        from urllib.parse import urlsplit
        p = urlsplit(url or "")
        host = (p.hostname or "").lower()
        return p.scheme == "https" and (host == "zoom.us" or host.endswith(".zoom.us")) and p.path.startswith("/wc/")
    except Exception:
        return False


def _without_query(url: str) -> str:
    """The address without ?query / #fragment: enough to say where a tab was, nothing that could be a secret."""
    return (url or "about:blank").split("?", 1)[0].split("#", 1)[0][:120]


async def _block_zoom_protocol(route):
    # Registered with the route pattern "zoommtg://**" (see call sites),
    # so this only ever fires for that one protocol — every normal
    # http(s) request on the page bypasses Python/CDP entirely and is
    # handled natively by Chromium. An earlier version registered this
    # against "**/*" (every request on the page), which meant every
    # single network call — JS bundles, images, XHRs, Google's
    # reCAPTCHA verification calls during Zoom sign-in — had to round-
    # trip through this async Python callback before being allowed to
    # continue. Confirmed live 2026-09-28: launching 5 Zoom sessions
    # concurrently, 4 failed sign-in with Zoom's own page showing
    # "Could not connect to the reCAPTCHA service" — not a real
    # connectivity problem, but reCAPTCHA's tight client-side timeout
    # tripping under the added latency from routing hundreds of
    # concurrent requests across 5 pages through one Python event loop.
    try:    await route.abort()
    except Exception: pass



class _AccountAuth:
    """One Zoom host account's sign-in, shared by all of that account's sessions in this app run.

    Every session used to open its own browser context and type the password again, so an
    account hosting two sessions signed in twice - and Zoom's reCAPTCHA is what refuses
    sign-ins when several arrive together. Now the first session of an account signs in
    (the others wait on `lock`), the resulting cookies are kept here, IN MEMORY ONLY (never
    written to disk), and the account's other sessions - and a Relaunch of a closed
    window - start with those cookies, so Zoom's sign-in page simply redirects them
    onward. If the cookies have expired, the sign-in form shows up and a normal login runs."""

    def __init__(self):
        self.lock = asyncio.Lock()
        self.state = None        # {"cookies": [...], "origins": []} (storage_state format) of a signed-in context

class Engine:
    def __init__(self, model: SessionTableModel, log_fn):
        self.model = model
        # callable(msg: str, level: str). Everything the engine logs passes through redact_secrets first: error
        # texts and "stuck at <url>" lines can contain a start link's zak= token (see zoom_start.redact_secrets).
        self.log = lambda msg, level="info": log_fn(redact_secrets(msg), level)
        self.running_locks: set[str] = set()
        self.active_accounts: dict[str, set[str]] = {}
        self.guest_pages: list = []
        self._participant_scan_ticks: dict[str, int] = {}   # url -> tick count, see PARTICIPANT_FULL_SCAN_EVERY
        self.chat_watch_enabled = True                       # moderator call-out watch (chat_watch.py), set by MainWindow
        self.on_callout = None                               # callable(model, sender, text, reason); set by MainWindow
        self._chat_state: dict[str, ChatWatchState] = {}     # join_url -> what was already seen in that session's chat
        self.participant_scraping_enabled = True            # user-facing perf toggle, see set_participant_scraping()
        self._page_locks: dict[str, asyncio.Lock] = {}       # url -> lock, see _page_lock_for()
        self.browser_ready = False
        self.browser_provider = None   # async (revision) -> chrome.exe path; set by MainWindow
        self.zoom_start_url_provider = None   # async (meeting id) -> host start link; set by MainWindow
        self._zoom_api_noted: set = set()     # problems already explained once this run
        self.downloading_browser = False   # True during the one-time browser download (start-up window steps aside)
        self._playwright = None
        self._browser = None
        self._tasks: list[asyncio.Task] = []
        self._browser_not_ready_warned = False
        self._shutting_down = False
        self._signin_gate = asyncio.Semaphore(MAX_CONCURRENT_SIGNINS)
        self._account_auth: dict[str, _AccountAuth] = {}   # host email -> its shared sign-in
        self._launch_gate = asyncio.Semaphore(MAX_CONCURRENT_LAUNCHES)
        self._last_memory_warning = 0.0
        self._network_watch = NetworkWatch()
        self.network_probe = probe_once       # blocking () -> {name: seconds or None}; replaceable in tests

    # ── Startup ──────────────────────────────────────────────────────
    async def start(self):
        """Without the try/except below, a Chromium launch failure here
        (most commonly: Playwright's browser was never actually installed
        by the installer's `--playwright-install` step) propagates out of
        this coroutine with nowhere to go — it's scheduled via a bare
        `loop.create_task(window.engine.start())` in app.py that nothing
        ever awaits, so asyncio silently discards it as an "exception was
        never retrieved" warning. In a console=False build (see the
        .spec) that warning has no console to print to anyway, so the
        failure was completely invisible: browser_ready just stays False
        forever, and every later launch_zoom()/launch_prism() call bails
        out on its own silent `if not self.browser_ready: return` —
        which is exactly the symptom of Auto-Pilot retrying forever with
        no further log lines. Catching it here and routing it through
        self.log() (same function the rest of the engine uses) puts the
        real error in front of the user immediately, in both the Event
        Log panel and the persistent file log."""
        try:
            resolved = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
            note = resolved if resolved else "<unset — expected; the app launches Chromium from its own fixed folder>"
            self.log(f"Starting browser engine — PLAYWRIGHT_BROWSERS_PATH = {note}", "info")
            self._playwright = await async_playwright().start()
            launch_args = ["--deny-permission-prompts", "--window-size=1200,800",
                           # fewer background helpers per window: each of up to ~6 sessions is its own Chrome
                           "--disable-extensions", "--disable-background-networking", "--disable-component-update",
                           "--disable-default-apps", "--no-first-run"]

            # Frozen builds only: Chromium is NOT inside the exe (it was 64% of every
            # update download). It lives in a fixed folder — the installer puts it
            # there, earlier app versions left a copy there, or it is downloaded
            # once below — so Windows Firewall also sees the same program every
            # time and asks at most once (see browser_setup.py).
            browser_exe = None
            if getattr(sys, "frozen", False):
                rev = required_revision()
                browser_exe = browser_exe_path(rev)
                if not os.path.isfile(browser_exe):
                    if self.browser_provider is None:
                        raise RuntimeError("The browser isn't installed and there's no way to "
                                           "download it. Reinstall using the latest installer.")
                    self.log("The browser isn't on this computer yet — downloading it once "
                             "(about 170 MB)...", "info")
                    self.downloading_browser = True
                    try:
                        browser_exe = await self.browser_provider(rev)
                    finally:
                        self.downloading_browser = False
                await asyncio.to_thread(remove_other_revisions, rev)   # old revisions left by earlier versions
                self.log(f"Browser runs from a fixed location (Windows Firewall will only "
                         f"ask once): {browser_exe}", "info")

            if browser_exe:
                self._browser = await self._playwright.chromium.launch(
                    headless=False, args=launch_args, executable_path=browser_exe)
            else:
                self._browser = await self._playwright.chromium.launch(
                    headless=False, args=launch_args)
        except Exception as e:
            self.log(
                f"❌ Failed to start the browser engine: {e}. Sessions cannot "
                f"launch until this is fixed — check your internet connection and "
                f"restart the app (it will offer to download the browser again), or "
                f"reinstall using the latest installer.",
                "err",
            )
            return
        await self._start_tab_watcher()
        self.browser_ready = True
        self.log("✅ Browser engine ready.", "ok")
        self._tasks.append(asyncio.create_task(self._fast_live_loop()))
        self._tasks.append(asyncio.create_task(self._status_text_loop()))
        self._tasks.append(asyncio.create_task(self._participant_scan_loop()))
        self._tasks.append(asyncio.create_task(self._chat_watch_loop()))
        self._tasks.append(asyncio.create_task(self._network_watch_loop()))

    async def _network_watch_loop(self):
        """Every CHECK_EVERY seconds. Never raises: a failing check must not take the other loops with it."""
        while True:
            await asyncio.sleep(NETWORK_CHECK_EVERY)
            try:
                await self._network_tick()
            except Exception:
                pass

    async def _network_tick(self):
        """One check, only while at least one session window is open (nothing to protect otherwise)."""
        if not NETWORK_WATCH_ENABLED or not self.browser_ready:
            return
        if not any(m.page is not None and not m.page.is_closed() for m in self.model.all_models()):
            return
        sample = await asyncio.to_thread(self.network_probe)
        for kind, text in self._network_watch.add(sample):
            self.log(text, "warn" if kind == "poor" else "info")

    async def shutdown(self):
        """Bounded, step-by-step teardown. This is called inside a 5s
        asyncio.wait_for(...) from MainWindow._shutdown_and_quit — but
        that outer bound only protects the caller, not the steps inside
        here. Without per-step timeouts, a single hung await (e.g.
        browser.close() on an unresponsive CDP connection) eats the
        entire outer budget by itself: the outer wait_for cancels this
        coroutine while it's still stuck on that first await, and
        playwright.stop() — which kills the separate Node driver
        subprocess — never runs at all. That's the same "still running
        in Task Manager" symptom as the original bug, just one process
        down. Giving each step its own short timeout guarantees every
        step at least gets attempted, in order, inside the outer budget.
        """
        self._shutting_down = True      # window-close events from here on are ours, not the user's
        # 1. Cancel the 3 heartbeat loops and actually wait for them to
        #    finish unwinding — not just fire-and-forget .cancel() — so
        #    none of them can touch a page mid-close below.
        for t in self._tasks:
            t.cancel()
        if self._tasks:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*self._tasks, return_exceptions=True), timeout=0.5)
            except asyncio.TimeoutError:
                self.log("Heartbeat loops didn't cancel within 0.5s — continuing anyway.", "warn")

        # 2. Close the browser — the step most likely to hang (a crashed
        #    renderer or stuck CDP pipe), so it gets the largest slice.
        if self._browser:
            try:
                await asyncio.wait_for(self._browser.close(), timeout=2.5)
            except asyncio.TimeoutError:
                self.log("browser.close() timed out after 2.5s — abandoning it.", "warn")
            except Exception as e:
                self.log(f"browser.close() error during shutdown: {e}", "warn")

        # 3. Stop the Playwright driver process. Runs regardless of what
        #    happened in step 2 — this is the whole point of giving it
        #    its own timeout instead of sharing one unbounded await.
        if self._playwright:
            try:
                await asyncio.wait_for(self._playwright.stop(), timeout=1.0)
            except asyncio.TimeoutError:
                self.log("playwright.stop() timed out after 1s — abandoning it.", "warn")
            except Exception as e:
                self.log(f"playwright.stop() error during shutdown: {e}", "warn")

        # 4. Belt-and-suspenders: browser.close() in step 2 is a graceful
        #    request over the CDP connection, and if it's still mid-flight
        #    when its 2.5s budget runs out, step 2 just abandons it — the
        #    Chromium process(es) it spawned can be left running as
        #    orphans. Under load (many concurrent contexts, a busy
        #    machine) this is exactly what was observed: chrome.exe
        #    processes surviving well past the app closing, accumulating
        #    across repeated launches until a full OS restart cleared
        #    them and fixed the slowness. This only ever terminates
        #    processes that are actual descendants of THIS process (never
        #    a system-wide kill by name), so it can never touch the
        #    user's own browser windows.
        survivor_count = await asyncio.to_thread(self._kill_orphaned_chromium)
        if survivor_count:
            self.log(f"Cleaned up {survivor_count} leftover Chromium process(es) after shutdown.", "warn")

    def _kill_orphaned_chromium(self) -> int:
        """Runs off the Qt/asyncio thread via asyncio.to_thread — psutil's
        process enumeration/termination is blocking. Returns the count
        killed; the caller logs it back on the main thread, since
        self.log() touches a Qt widget and isn't safe to call from a
        worker thread."""
        try:
            import psutil
            me = psutil.Process(os.getpid())
            survivors = [p for p in me.children(recursive=True)
                         if p.is_running() and "chrome" in (p.name() or "").lower()]
            for p in survivors:
                try: p.terminate()
                except Exception: pass
            if survivors:
                _, alive = psutil.wait_procs(survivors, timeout=2)
                for p in alive:
                    try: p.kill()
                    except Exception: pass
            return len(survivors)
        except Exception:
            return 0

    # ── Performance toggle ──────────────────────────────────────────────
    def set_participant_scraping(self, enabled: bool):
        """User-facing perf toggle: turns the host/co-host/participant-
        count display scrape in _scan_one_participant on or off.

        Deliberately does NOT touch the Prism status-push retry check in
        that same function — that's the only retry path for a push that
        failed on its first attempt (see _push_prism_status's "retry via
        participant-scan loop" comment), and it costs nothing extra (a
        plain state check, not a DOM scrape), so it keeps running
        regardless of this setting."""
        self.participant_scraping_enabled = enabled
        self.log(f"Live participant scraping {'enabled' if enabled else 'disabled'}.", "info")

    # ── Cleanup / locks ──────────────────────────────────────────────
    def _page_lock_for(self, url: str) -> asyncio.Lock:
        """One lock per session page, shared by everything that clicks
        around a live meeting's DOM (participant scraping, poll launch).
        Without this, the participant-scan loop (every 12s, for every
        LIVE session) and a poll launch triggered on that same session
        can run concurrently on the same Playwright page — e.g. the scan
        opening/closing the Participants panel while a poll launch has
        the 'More' menu open closes that menu out from under it, so
        Playwright's wait for the 'Polls' item times out even though the
        menu was genuinely on screen a moment earlier (confirmed live:
        the menu renders and the button is reachable in isolation, so a
        real DOM/selector break wouldn't explain an intermittent timeout
        the way two tasks clicking the same page at once would)."""
        lock = self._page_locks.get(url)
        if lock is None:
            lock = self._page_locks[url] = asyncio.Lock()
        return lock

    async def cleanup_session(self, url: str):
        m = self.model.get(url)
        if not m: return
        lock_key = m.lock_key()
        self.running_locks.discard(lock_key)
        self._participant_scan_ticks.pop(url, None)
        self._page_locks.pop(url, None)
        if m.is_zoom():
            email = m.host_email
            if len(email) > 3 and email in self.active_accounts:
                self.active_accounts[email].discard(lock_key)
                self.log(f"Released Zoom slot for {email}", "info")

    async def close_pages(self, pages: list):
        for page in pages:
            try:
                if not page.is_closed(): await page.close()
            except Exception: pass
        self.active_accounts.clear()
        self.log(f"Closed {len(pages)} page(s).", "warn")

    def _warn_browser_not_ready(self):
        """Logged once, not on every retry — Auto-Pilot re-attempts a
        pending session roughly every 10s, and repeating this on every
        tick would just bury the one useful line (and the real error
        logged by start(), if that's why we're here) under noise."""
        if self._browser_not_ready_warned:
            return
        self._browser_not_ready_warned = True
        self.log(
            "⚠️ Launch requested but the browser engine isn't ready yet — "
            "check the Event Log above for a startup error.", "warn")

    async def _goto_with_retry(self, page, url: str, label: str):
        """The meeting page sometimes takes longer than 90 s to load when many sessions open at
        once (a Prism launch failed on exactly that), so one more try is made. But Zoom
        redirects the meeting URL (upgrad.zoom.us -> app.zoom.us), and a second goto issued while
        that redirect is still running fails with "interrupted by another navigation" even though
        the page is on its way to the meeting - so a page that is already on (or reaches) the
        meeting is a success, not a failure."""
        async def settle():
            try:
                await page.wait_for_load_state("domcontentloaded", timeout=60000)
            except Exception:
                pass
            if not _on_meeting_page(page.url, url):
                raise RuntimeError(f"the meeting page did not load (stuck at {page.url})")

        try:
            await page.goto(url, timeout=90000, wait_until="domcontentloaded")
            return
        except Exception as e:
            if _NAV_INTERRUPTED in str(e):
                self.log(f"{label}: the meeting page was redirected while loading - waiting for it.", "info")
                return await settle()
            if "Timeout" not in str(e):
                raise
            if _on_meeting_page(page.url, url):
                self.log(f"{label}: the meeting page is slow but already open - carrying on.", "info")
                return
            self.log(f"{label}: the meeting page took over 90 s to load - trying once more.", "warn")
        try:
            await page.goto(url, timeout=90000, wait_until="domcontentloaded")
        except Exception as e:
            if _NAV_INTERRUPTED in str(e) or ("Timeout" in str(e) and _on_meeting_page(page.url, url)):
                return await settle()
            raise

    # ── Extra tabs opened by pages ───────────────────────────────────
    async def _start_tab_watcher(self):
        """Watch the browser itself (Chrome's DevTools 'Target' events), not the pages: Playwright does not
        report a popup tab while its first load is still hanging, which is exactly how Zoom's blank
        tracking tab behaves, so neither the init script (blocks window.open) nor a page-level handler
        can be relied on alone. Any tab that another tab opened (`openerId`) is closed after a couple of
        seconds unless it is the Zoom web client; one Event Log line says what it was."""
        self._tab_urls = {}
        try:
            self._cdp = await self._browser.new_browser_cdp_session()
            self._cdp.on("Target.targetCreated", self._on_target_created)
            self._cdp.on("Target.targetInfoChanged", self._on_target_info)
            await self._cdp.send("Target.setDiscoverTargets", {"discover": True})
        except Exception as e:
            self._cdp = None
            self.log(f"Extra-tab watcher unavailable ({type(e).__name__}); pages are still stopped from opening popups.", "info")

    def _on_target_created(self, ev):
        ti = ev.get("targetInfo", {})
        self._tab_urls[ti.get("targetId")] = ti.get("url", "")
        if BLOCK_EXTRA_TABS and ti.get("type") == "page" and ti.get("openerId"):
            asyncio.ensure_future(self._close_stray_tab(ti.get("targetId"), ti.get("url", "")))

    def _on_target_info(self, ev):
        ti = ev.get("targetInfo", {})
        if ti.get("targetId") in self._tab_urls:
            self._tab_urls[ti["targetId"]] = ti.get("url", "")

    async def _close_stray_tab(self, target_id, first_url: str):
        try:
            await asyncio.sleep(STRAY_TAB_GRACE_SECONDS)       # a real web-client popup shows its address by now
            url = self._tab_urls.get(target_id) or first_url or ""
            if _is_zoom_client_url(url):
                return
            await self._cdp.send("Target.closeTarget", {"targetId": target_id})
            self.log(f"Closed an extra browser tab that a page opened (it was at {_without_query(url)}).", "info")
        except Exception:
            pass                                                # already gone, or the browser is closing

    def _warn_if_low_memory(self):
        """One Event Log warning (at most every 2 minutes) when the PC is nearly out of RAM:
        that, more than anything in the app, is what makes sign-ins and meeting pages time out."""
        try:
            import psutil, time as _t
            vm = psutil.virtual_memory()
            free_pct = 100.0 * vm.available / vm.total
            if free_pct < LOW_MEMORY_PERCENT and _t.monotonic() - self._last_memory_warning > 120:
                self._last_memory_warning = _t.monotonic()
                self.log(f"This PC is low on memory ({free_pct:.0f}% free). Sign-ins and meeting pages will be slow "
                         f"or time out - close other apps (browsers, chat) or launch fewer sessions at once.", "warn")
        except Exception:
            pass

    def _watch_popups(self, context, page, label: str):
        """Zoom's page opens a blank popup tab while a meeting loads (seen as a second tab stuck on
        'Loading...' / about:blank, 2026-10-16). Log what it is - once, to the Event Log - and close
        it if it is still blank after a few seconds; anything with a real address is left alone."""
        def on_page(popup):
            if popup is page:
                return
            asyncio.ensure_future(self._handle_popup(popup, label))
        context.on("page", on_page)

    async def _handle_popup(self, popup, label: str):
        try:
            first = popup.url
            await asyncio.sleep(3)
            final = popup.url
            blank = final in ("", "about:blank") or final.startswith("zoommtg:")
            self.log(f"{label}: Zoom opened an extra tab (first address {first or 'blank'}, after 3 s {final or 'blank'})"
                     f"{' - closing it' if blank else ' - leaving it open'}.", "info")
            if blank and not popup.is_closed():
                await popup.close()
        except Exception:
            pass

    # ── Launch: Zoom ─────────────────────────────────────────────────
    def launch_zoom(self, url: str):
        if not self.browser_ready:
            self._warn_browser_not_ready()
            return
        m = self.model.get(url)
        if not m or not m.is_zoom(): return
        lock_key = m.lock_key()
        if lock_key in self.running_locks:
            self.log(f"Blocked duplicate Zoom launch: {lock_key}", "warn")
            return
        email = m.host_email
        if len(email) > 3:
            current = len(self.active_accounts.get(email, set()))
            if current >= MAX_SESSIONS_PER_ACCOUNT:
                msg = f"⚠️ Account Full ({current}/{MAX_SESSIONS_PER_ACCOUNT})"
                self.model.set_fields(url, status=msg, action="Retry Later")
                self.log(f"Account full for {email} — cannot launch {m.session_name}", "warn")
                return
        if m.status != "Pending": return
        self.running_locks.add(lock_key)
        if len(email) > 3:
            self.active_accounts.setdefault(email, set()).add(lock_key)
        self.model.set_fields(url, status="🚀 Queued...", action="...")
        self.model.set_fields(url, status="Launching...")
        self.log(f"Zoom launch queued: {m.session_name} [{m.moderator_name}]", "info")
        asyncio.create_task(self._launch_zoom_task(url, m, mode="HOST"))

    def join_zoom_guest(self, url: str):
        m = self.model.get(url)
        if not m: return
        self.model.set_fields(url, status="👤 Joining...", action="...")
        asyncio.create_task(self._launch_zoom_task(url, m, mode="GUEST"))

    async def _zoom_api_start_url(self, m: SessionModel) -> str:
        """The session's host start link from the Zoom API (looked up by the Apps Script, which alone
        holds the Zoom credentials), or "" to sign in the usual way. Never raises, never logs the link."""
        provider = self.zoom_start_url_provider
        mid = m.zoom_meeting_id()
        if not ZOOM_API_START_ENABLED or provider is None or not mid:
            return ""
        try:
            url = await asyncio.wait_for(provider(mid), timeout=ZOOM_API_TIMEOUT_SECONDS)
        except Exception as e:
            code = getattr(e, "code", "") or type(e).__name__
            quiet = {"ZOOM_NOT_CONFIGURED", "FORBIDDEN", "MISSING_PARAMS", "TimeoutError"}
            if code in quiet:
                if code not in self._zoom_api_noted:
                    self._zoom_api_noted.add(code)
                    self.log(f"Zoom API start links are not available here ({code}) - signing in the usual way.", "info")
            else:
                self.log(f"Zoom API: no start link for {m.session_name} ({code}) - signing in the usual way.", "warn")
            return ""
        if not valid_start_url(url):
            self.log(f"Zoom API: the start link for {m.session_name} looked wrong - signing in the usual way.", "warn")
            return ""
        return url

    async def _launch_zoom_task(self, url: str, m: SessionModel, mode: str = "HOST"):
        delay = random.uniform(2, 6)
        await asyncio.sleep(delay)
        bot_name = m.moderator_name
        email    = m.host_email
        password = m.host_password
        context = None  # tracked outside the try so a failure anywhere
                         # below (even before m.page is assigned) can
                         # still close it — see the except block
        auth = None          # this account's shared sign-in (HOST launches only)
        auth_held = False
        login_done = False
        gate_held = False

        def release_gate():
            nonlocal gate_held
            if gate_held:
                gate_held = False
                self._launch_gate.release()

        def release_auth():
            nonlocal auth_held
            if auth_held:
                auth_held = False
                auth.lock.release()

        try:
            self._warn_if_low_memory()
            if self._launch_gate.locked():
                self.model.set_fields(url, status="🚀 Queued (waiting for a free slot)...")
            await self._launch_gate.acquire()
            gate_held = True
            # HOST launches first ask for a start link from the Zoom API: with one, there is no sign-in
            # (Zoom's sign-in page refuses the automated browser's email step with a 403).
            api_start_url = await self._zoom_api_start_url(m) if mode == "HOST" else ""
            context_kwargs = {}
            if mode == "HOST" and len(email) > 3 and SHARE_ACCOUNT_SIGNIN and not api_start_url:
                auth = self._account_auth.setdefault(email, _AccountAuth())
                # One session of an account signs in at a time; the next one waits here and
                # then starts from the first one's cookies instead of signing in again.
                await auth.lock.acquire()
                auth_held = True
                if auth.state:
                    context_kwargs["storage_state"] = auth.state
                    self.log(f"Reusing the sign-in of {email} from earlier in this run.", "info")
            context = await self._browser.new_context(
                user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                permissions=["microphone", "camera"],
                ignore_https_errors=True,
                no_viewport=True,
                **context_kwargs,
            )
            page = await context.new_page()
            if mode == "HOST":
                m.page = page
                self._watch_for_window_close(m, page)
            else:
                self.guest_pages.append(page)

            await context.route("zoommtg://**", _block_zoom_protocol)   # context-wide: also covers popup tabs
            if BLOCK_EXTRA_TABS:
                await context.add_init_script(_BLOCK_POPUPS_JS)
            self._watch_popups(context, page, m.session_name)

            if mode == "HOST" and len(email) > 3 and not api_start_url:
                self.model.set_fields(url, status="🔑 Logging in...", action="...")
                self.log(f"Logging in as {email}...", "info")
                # Zoom's sign-in redirect can land on a different host
                # entirely (app.zoom.us, with tracking query params) —
                # confirmed live: two real accounts submitted email +
                # password with no error, but the OLD check here
                # (`wait_for_url("**/profile")`) timed out anyway because
                # Zoom's post-login landing page no longer matches that
                # pattern, got logged as "Login failed", and a retry then
                # did a fresh page.goto() to a blank sign-in form — which
                # is what actually looked like "bounces back to the email
                # page". Checking whether the sign-in FORM ITSELF is
                # still present is host/redirect-agnostic and directly
                # answers "what page are we actually on" instead of
                # guessing from a URL substring.
                SIGNIN_FORM_SEL = "input[name='email'], #email"
                PASSWORD_FIELD_SEL = "input[name='password'], #password"
                login_ok = True
                async with self._signin_gate:
                    for _signin_attempt in range(1, SIGNIN_ATTEMPTS + 1):
                        try:
                            await page.goto("https://zoom.us/signin", timeout=100000, wait_until="domcontentloaded")
                            # Zoom's sign-in form is rendered by client-side JS
                            # AFTER domcontentloaded fires — checking .count()
                            # instantly can find zero email inputs simply
                            # because the form hasn't mounted yet, not because
                            # we're actually logged in. Confirmed live TWICE now:
                            # first with a zero-wait check, then again with only
                            # a 5s allowance — under the load conditions seen
                            # today, page loads have taken 90-100+ seconds (see
                            # the white-screen timeouts logged earlier), so 5s
                            # was nowhere near enough margin. Matching the same
                            # 100s timeout used everywhere else in this function
                            # costs nothing in the normal case — a genuine
                            # already-logged-in redirect resolves almost
                            # instantly — and only matters for the slow case,
                            # which is exactly the one that was failing.
                            email_form_present = (await _signin_form_or_redirect(page, SIGNIN_FORM_SEL, 100.0)) == "form"

                            if email_form_present:
                                already_logged_in = False
                            elif "/signin" not in page.url.lower():
                                already_logged_in = True
                            else:
                                # Email form is gone, but we're still somewhere
                                # under zoom.us/signin — confirmed live: Zoom can
                                # redirect through OTHER sign-in sub-steps
                                # (.../signin#/login/bind-passkey — a passkey
                                # enrollment prompt) that don't show the email
                                # field at all. That's not "logged in", and it's
                                # not the plain email form either — the
                                # automation has no logic for it, so surface it
                                # explicitly rather than misreading it as either.
                                if await _wait_until_signed_in(page, self.log, timeout=30.0):
                                    already_logged_in = True
                                else:
                                    raise RuntimeError(f"stuck on an unhandled sign-in step at {page.url}")

                            if already_logged_in:
                                self.log(f"Already logged in: {email} (at {page.url})", "ok")
                                break
                            else:
                                await page.click(SIGNIN_FORM_SEL, timeout=100000)
                                await asyncio.sleep(0.5)
                                await page.fill(SIGNIN_FORM_SEL, email)
                                for _ in range(3):
                                    try:    await page.click("button:has-text('Next')", timeout=100000)
                                    except Exception: pass
                                    try:
                                        await page.wait_for_selector(
                                            PASSWORD_FIELD_SEL, state="visible", timeout=100000)
                                        break
                                    except Exception:
                                        await asyncio.sleep(2)
                                await page.wait_for_selector(
                                    PASSWORD_FIELD_SEL, state="visible", timeout=100000)
                                await page.fill(PASSWORD_FIELD_SEL, password)
                                await page.click("button:has-text('Sign In'), button:has-text('Sign in')", timeout=100000)

                                # Success = the PASSWORD form is GONE *and* we've
                                # actually left the /signin URL space. Waiting on
                                # the email selector here (SIGNIN_FORM_SEL) was a
                                # real bug: the email step is a page ago by this
                                # point — Zoom's flow is email page -> password
                                # page, and the email input is already absent the
                                # moment the password page appears, well before
                                # Sign In is even clicked. That made the wait
                                # resolve instantly, so this check was firing
                                # while Zoom's own Sign In button was still mid-
                                # submission (its loading spinner visibly still
                                # spinning in the captured screenshot), reporting
                                # a false failure on a login that just hadn't
                                # finished processing yet. Waiting on the
                                # password field — what's actually still on
                                # screen right after clicking Sign In — is the
                                # correct signal for "this specific submission is
                                # done," whether that ends in success or a real
                                # failure/passkey step.
                                # Poll instead of one long wait, so Zoom's "Could not
                                # connect to the reCAPTCHA service" can be told apart
                                # from a merely slow sign-in and retried early. (A
                                # detached-wait can also time out if Zoom merely hides
                                # the form instead of removing it — the presence check
                                # covers that too.)
                                loop_clock = asyncio.get_running_loop()
                                wait_deadline = loop_clock.time() + SIGNIN_WAIT_SECONDS
                                wait_limit = wait_deadline + SIGNIN_SLOW_EXTRA_SECONDS
                                recaptcha_since = None
                                form_gone = False
                                while loop_clock.time() < wait_deadline:
                                    if await page.locator(PASSWORD_FIELD_SEL).count() == 0:
                                        form_gone = True
                                        break
                                    if await _recaptcha_unavailable(page):
                                        recaptcha_since = recaptcha_since or loop_clock.time()
                                        if loop_clock.time() - recaptcha_since >= RECAPTCHA_PERSIST_SECONDS:
                                            raise _RecaptchaUnavailable()
                                    else:
                                        recaptcha_since = None
                                    if (loop_clock.time() >= wait_deadline - 1 and wait_deadline < wait_limit
                                            and await _signin_in_flight(page)):
                                        wait_deadline = min(wait_deadline + 10, wait_limit)   # slow, not refused
                                    await asyncio.sleep(1.0)
                                if not form_gone:
                                    raise RuntimeError(
                                        f"still on the password entry page after submitting — stuck at {page.url}")
                                if "/signin" in page.url.lower():
                                    # The passkey offer is skipped here; anything else
                                    # still counts as stuck once the wait runs out.
                                    if not await _wait_until_signed_in(page, self.log, timeout=60.0):
                                        raise RuntimeError(
                                            f"password form is gone but still stuck somewhere in Zoom's "
                                            f"sign-in flow (e.g. a verification step) at {page.url}")
                                self.log(f"Login success: {email} (landed at {page.url})", "ok")
                                break
                        except Exception as e:
                            if isinstance(e, _RecaptchaUnavailable) and _signin_attempt < SIGNIN_ATTEMPTS:
                                self.log(f"Zoom's reCAPTCHA couldn't connect for {email} — reloading the "
                                         f"sign-in page (attempt {_signin_attempt + 1} of {SIGNIN_ATTEMPTS}).", "warn")
                                await asyncio.sleep(random.uniform(2, 5))
                                continue
                            if isinstance(e, _RecaptchaUnavailable):
                                e = RuntimeError("Zoom's reCAPTCHA couldn't be reached on any of "
                                                 f"{SIGNIN_ATTEMPTS} attempts (page shows 'Could not connect to the "
                                                 f"reCAPTCHA service')")
                            # Diagnostic capture — a generic "Login failed" line
                            # alone doesn't say WHERE it got stuck (still on
                            # sign-in? bounced back after password? a CAPTCHA/
                            # verification step the selectors don't know about?).
                            # Grab the current URL, a screenshot, and any visible
                            # page text so a failure can be diagnosed from the
                            # log folder without anyone having to be watching
                            # live when it happens.
                            current_url = "<unknown>"
                            try:
                                current_url = page.url
                            except Exception:
                                pass
                            snippet = ""
                            try:
                                body_text = await page.inner_text("body")
                                snippet = " ".join(body_text.split())[:300]
                            except Exception:
                                pass
                            shot_path = ""
                            try:
                                from applog import LOG_DIR
                                shot_dir = os.path.join(os.path.dirname(LOG_DIR), "login_failures")
                                os.makedirs(shot_dir, exist_ok=True)
                                ts = _now_hhmmss().replace(":", "-")
                                safe_email = email.replace("@", "_at_").replace(".", "_")
                                shot_path = os.path.join(shot_dir, f"{safe_email}_{ts}.png")
                                await page.screenshot(path=shot_path, full_page=True)
                            except Exception:
                                pass
                            detail = f"Login failed for {email}: {e} | stuck at: {current_url}"
                            if shot_path: detail += f" | screenshot: {shot_path}"
                            if snippet: detail += f" | page text: {snippet}"
                            self.log(detail, "warn")
                            login_ok = False
                            break

                if not login_ok:
                    # Previously this fell through to page.goto(target)
                    # regardless — an unauthenticated attempt to open a
                    # HOST meeting URL just redirects straight back to a
                    # sign-in page, which is exactly what looked like
                    # "bounces back to the email page" no matter how
                    # accurate the success/failure detection above is.
                    # A confirmed login failure must stop the launch
                    # here, not continue toward a guaranteed second
                    # bounce. Raising (rather than returning) routes
                    # through the existing outer except block below,
                    # which is the only place that closes `context`,
                    # clears m.page, and calls cleanup_session() — a
                    # bare early return would skip all of that and leak
                    # the BrowserContext, same class of bug CODE_REVIEW
                    # already fixed once for the other failure paths.
                    raise RuntimeError(f"Login to {email} did not succeed — aborting this launch")

            if auth is not None:
                # Signed in: keep the cookies for this account's other sessions, and let
                # whichever of them is waiting go ahead - before the (slow) meeting page load.
                # Cookies only - NOT context.storage_state(). storage_state() also reads localStorage, and to
                # do that Playwright opens its OWN extra tab and visits every address the page ever touched
                # (zoom.us, then each advertising / analytics iframe: s.company-target.com, doubleclick.net...).
                # That was the "second tab" after sign-in, and with slow third-party hosts it held this
                # session - and every other session of the same account, which waits on this lock - for
                # many seconds before it could go on to the meeting. Zoom's sign-in is the cookies.
                try:
                    auth.state = {"cookies": await context.cookies(), "origins": []}
                except Exception:
                    auth.state = None
                login_done = True
                release_auth()

            if mode == "HOST":
                self.model.set_fields(url, status="🌍 Starting...", action="...")
            mid = m.zoom_meeting_id() or ""
            target = (f"https://upgrad.zoom.us/wc/{mid}/start"
                      if (mode == "HOST" and email) else f"https://upgrad.zoom.us/wc/{mid}/join")
            if api_start_url:
                self.log(f"Starting {m.session_name} with a Zoom API start link - no sign-in needed.", "info")
                target = zoom_api_launch_url(mid, api_start_url)
            await self._goto_with_retry(page, target, m.session_name)
            release_gate()      # the page is loaded: the next queued launch may start

            try:
                rescue = page.locator("text=Join from your browser")
                if await rescue.count() > 0: await rescue.click(force=True)
            except Exception: pass

            try:
                name_input = page.locator("input#input-for-name, input#input-name").first
                if await name_input.is_visible(timeout=8000):
                    await name_input.fill(bot_name)
                    await page.click("button.preview-join-button")
            except Exception: pass

            if mode == "HOST":
                self.model.set_fields(url, status="⏳ Connecting...", action="...")

        except Exception as e:
            if auth is not None and not login_done:
                auth.state = None      # whatever we started from didn't get us signed in
            self.log(f"Zoom launch failed: {m.session_name} — {e}", "err")
            # Without this, a context created above but never reaching
            # a clean success path is never closed by anything — it's
            # not tracked in guest_pages/m.page in every failure path,
            # and a retry overwrites m.page with a brand-new page,
            # losing the only reference to this one. Each failed launch
            # would otherwise leak one BrowserContext for the rest of
            # the app's run (only reclaimed when the whole browser
            # closes at shutdown).
            if context is not None:
                try:
                    await context.close()
                except Exception:
                    pass
            if mode == "HOST":
                m.page = None
            await self.cleanup_session(url)
            if mode == "HOST":
                self.model.set_fields(url, status="❌ Failed", action="▶ Launch")
        finally:
            release_auth()      # also covers cancellation; a no-op once released after sign-in
            release_gate()

    # ── Launch: Prism ────────────────────────────────────────────────
    def launch_prism(self, url: str):
        if not self.browser_ready:
            self._warn_browser_not_ready()
            return
        m = self.model.get(url)
        if not m or not m.is_prism(): return
        lock_key = m.lock_key()
        if lock_key in self.running_locks:
            self.log(f"Blocked duplicate Prism launch: {lock_key}", "warn")
            return
        if m.status != "Pending": return
        self.running_locks.add(lock_key)
        self.model.set_fields(url, status="🟣 Launching Prism...", action="...")
        self.model.set_fields(url, status="Launching...")
        self.log(f"Prism launch queued: {m.session_name} [{m.moderator_name}]", "info")
        asyncio.create_task(self._launch_prism_task(url, m))

    async def _launch_prism_task(self, url: str, m: SessionModel):
        delay = random.uniform(1, 4)
        await asyncio.sleep(delay)
        bot_name = m.moderator_name or "Monitor"
        context = None  # see the matching comment in _launch_zoom_task
        gate_held = False
        try:
            self._warn_if_low_memory()
            if self._launch_gate.locked():
                self.model.set_fields(url, status="🚀 Queued (waiting for a free slot)...")
            await self._launch_gate.acquire()
            gate_held = True
            context = await self._browser.new_context(
                user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                           "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                permissions=["microphone", "camera"],
                ignore_https_errors=True,
                no_viewport=True,
            )
            page = await context.new_page()
            m.page = page
            self._watch_for_window_close(m, page)
            await context.route("zoommtg://**", _block_zoom_protocol)   # context-wide: also covers popup tabs
            if BLOCK_EXTRA_TABS:
                await context.add_init_script(_BLOCK_POPUPS_JS)
            self._watch_popups(context, page, m.session_name)

            cleaned_url = clean_url(url)
            mid = m.zoom_meeting_id() or ""
            launch_url = build_launch_url(mid, cleaned_url, mode="start")

            self.model.set_fields(url, status="🟣 Opening Prism...", action="...")
            await self._goto_with_retry(page, launch_url, m.session_name)
            if gate_held:
                gate_held = False
                self._launch_gate.release()      # the page is loaded: the next queued launch may start

            try: await page.keyboard.press("Escape")
            except Exception: pass
            await asyncio.sleep(3)

            # Zoom's ZAK/host-start flow has, as of 2026-09-25, been observed
            # to skip the 'Join from browser' splash and device-preview
            # screen entirely and drop straight into the live meeting
            # (confirmed via live DOM inspection against a real session —
            # End/Leave button present within ~5s of page.goto). Zoom
            # changes this often enough that we can't assume it's
            # permanent, so this is a fast-path CHECK layered in front of
            # the original wait-for-splash flow below, not a replacement
            # for it — if a launch doesn't land directly in the meeting
            # (e.g. Zoom reverts, or a different session type still shows
            # the splash), the exact old flow still runs untouched.
            already_in_meeting = False
            for _attempt in range(8):
                try:
                    if await _check_live_buttons(page):
                        already_in_meeting = True
                        break
                except Exception:
                    pass
                await asyncio.sleep(1)

            if already_in_meeting:
                self.log(f"Prism: landed directly in the live meeting (no join splash) — {m.session_name}", "info")
            else:
                self.log(f"Prism: waiting for 'Join from browser' — {m.session_name}", "info")
                jfb_sel = (
                    "button:has-text('Join from browser'), "
                    "a:has-text('Join from browser'), "
                    "button:has-text('Join from Browser'), "
                    "span.zoom-button__label:has-text('Join from browser'), "
                    "a:has-text('join from your browser')"
                )
                jfb_clicked = False
                for attempt in range(5):
                    try: await page.keyboard.press("Escape")
                    except Exception: pass
                    try:
                        loc = page.locator(jfb_sel)
                        if await loc.count() > 0 and await loc.first.is_visible(timeout=2000):
                            await loc.first.click(force=True)
                            jfb_clicked = True
                            self.log(f"Prism: 'Join from browser' clicked — {m.session_name}", "ok")
                            await asyncio.sleep(1)
                            try: await page.keyboard.press("Escape")
                            except Exception: pass
                            await asyncio.sleep(1)
                            break
                    except Exception: pass
                    await asyncio.sleep(2)
                if not jfb_clicked:
                    self.log(f"Prism: 'Join from browser' not found — {m.session_name}", "warn")

                self.model.set_fields(url, status="🟣 Detecting Layout...", action="...")
                await asyncio.sleep(4)

                target_context = page
                mic_found = False
                for attempt in range(6):
                    try:
                        if await page.locator("#preview-audio-control-button").is_visible(timeout=500):
                            target_context = page
                            mic_found = True
                            break
                    except Exception: pass
                    for frame in page.frames:
                        try:
                            if await frame.locator("#preview-audio-control-button").is_visible(timeout=500):
                                target_context = frame
                                mic_found = True
                                break
                        except Exception: pass
                    if mic_found: break
                    await asyncio.sleep(2)

                try:
                    name_loc = target_context.locator(
                        "input#input-for-name, input#input-name, "
                        "input[placeholder*='name'], input[placeholder*='Name']"
                    ).first
                    if await name_loc.is_visible(timeout=5000):
                        await name_loc.fill(bot_name)
                except Exception: pass

                self.model.set_fields(url, status="🟣 Setting Devices...", action="...")
                mic_loc = target_context.locator("#preview-audio-control-button").first
                vid_loc = target_context.locator("#preview-video-control-button").first
                try:
                    if await mic_loc.get_attribute("aria-label", timeout=5000) == "Mute":
                        await mic_loc.click(force=True)
                except Exception: pass
                try:
                    if await vid_loc.get_attribute("aria-label", timeout=5000) == "Stop Video":
                        await vid_loc.click(force=True)
                except Exception: pass

                self.model.set_fields(url, status="🟣 Joining...", action="...")
                join_clicked = False
                for attempt in range(6):
                    try: await target_context.keyboard.press("Escape")
                    except Exception:
                        try: await page.keyboard.press("Escape")
                        except Exception: pass
                    for btn_sel in ["button.preview-join-button", "button:has-text('Join')",
                                    "button:has-text('Join Meeting')", "button[aria-label='Join']"]:
                        try:
                            b = target_context.locator(btn_sel)
                            if await b.count() > 0 and await b.first.is_visible(timeout=2000):
                                await b.first.click(force=True)
                                join_clicked = True
                                break
                        except Exception: pass
                    if join_clicked: break
                    await asyncio.sleep(2)

                if join_clicked:
                    await asyncio.sleep(1)
                    try: await page.keyboard.press("Escape")
                    except Exception: pass
                else:
                    self.log(f"Prism: Join button not found — {m.session_name}", "warn")

            self.model.set_fields(url, status="⏳ Prism Connecting...", action="...")
            self.log(f"Prism: joining session — {m.session_name} [{bot_name}]", "info")

        except Exception as e:
            self.log(f"Prism launch failed: {m.session_name} — {e}", "err")
            if context is not None:
                try:
                    await context.close()
                except Exception:
                    pass
            m.page = None
            await self.cleanup_session(url)
            self.model.set_fields(url, status="❌ Prism Failed", action="▶ Launch")
        finally:
            if gate_held:       # failed or cancelled before the page loaded
                gate_held = False
                self._launch_gate.release()

    # ── End meeting ──────────────────────────────────────────────────
    def end_session(self, url: str):
        m = self.model.get(url)
        if not m: return
        m.ending = True
        self.model.set_fields(url, status="🛑 Ending...", action="...")
        self.log(f"Ending session: {m.session_name}", "warn")
        asyncio.create_task(self._end_meeting_task(url))

    async def _end_meeting_task(self, url: str):
        m = self.model.get(url)
        if not m or not m.page: return
        try:
            page = m.page
            if not await _click_end_meeting_for_all(page):
                raise RuntimeError("'End Meeting for All' never appeared")
            await asyncio.sleep(1.0)
            await page.close()
            await self.cleanup_session(url)
            self.model.set_fields(url, status="⚫ Ended", action="Closed")
            self.log(f"Session ended: {m.session_name}", "warn")
        except Exception:
            try:
                if m.page: await m.page.close()
            except Exception: pass
            await self.cleanup_session(url)
            self.model.set_fields(url, status="❌ Force Closed", action="Closed")

    # ── Go to a session's window ─────────────────────────────────────
    async def focus_session(self, url: str) -> bool:
        """Brings this session's browser window to the front (the moderator call-out's "go to session"). False if
        the session has no open window. The page's tab is selected through Playwright; the window itself is raised
        with the Windows API, because the browser process is usually not allowed to take the foreground (see
        window_focus.py). A marker is put in the page <title> for a moment to tell sessions with identical page
        titles apart; the original title is restored right away."""
        m = self.model.get(url)
        page = getattr(m, "page", None) if m else None
        if page is None:
            return False
        try:
            if page.is_closed():
                return False
            await page.bring_to_front()
        except Exception:
            return False
        marker = "CCFOCUS" + os.urandom(4).hex()
        try:
            old_title = await page.evaluate("(mk) => { const t = document.title; document.title = mk + ' ' + t; return t; }", marker)
        except Exception:
            return True                      # the tab was selected; the window could not be marked
        try:
            hwnd = None
            for _ in range(8):               # the window title follows the page title within a moment
                hwnd = window_focus.find_window_by_title_part(marker)
                if hwnd:
                    break
                await asyncio.sleep(0.08)
        finally:
            try:
                await page.evaluate("(t) => { document.title = t; }", old_title)
            except Exception:
                pass
        if hwnd:
            window_focus.raise_window(hwnd)
        return True

    # ── Retry ────────────────────────────────────────────────────────
    def force_retry(self, url: str):
        m = self.model.get(url)
        if not m: return
        self.log(f"Retry requested: {m.session_name}", "warn")
        m.status = "Pending"
        m.prism_status_pushed = False  # retry resets ALL state, not just launch locks
        m.ending = False
        self.running_locks.discard(m.lock_key())
        self.model.set_fields(url, status="Pending", action="▶ Launch", retry="")
        if m.is_prism(): self.launch_prism(url)
        else:            self.launch_zoom(url)

    # ── Clear all ────────────────────────────────────────────────────
    def clear_all(self):
        pages = [m.page for m in self.model.all_models()
                 if m.page and not m.page.is_closed()] + \
                [p for p in self.guest_pages if not p.is_closed()]
        self.guest_pages.clear()
        asyncio.create_task(self.close_pages(pages))
        self.model.clear_all()
        self.running_locks.clear()
        self.active_accounts.clear()
        self.log("All sessions cleared.", "warn")

    # ── Participant refresh (toolbar button) ────────────────────────
    def refresh_all_participants(self):
        if not self.browser_ready:
            self.log("Engine not ready — cannot refresh participants.", "warn")
            return
        live = [m for m in self.model.all_models() if "LIVE" in m.status and m.page]
        if not live:
            self.log("No live sessions to refresh.", "warn")
            return
        self.log(f"Refreshing participants for {len(live)} live session(s)...", "info")
        for m in live:
            asyncio.create_task(self._refresh_one_session(m.join_url))

    async def _refresh_one_session(self, url: str):
        m = self.model.get(url)
        if not m: return
        page = m.page
        if not page or page.is_closed(): return
        try:
            async with self._page_lock_for(url):
                host_name, cohosts, count = await get_zoom_participant_info(page)
            self.model.set_fields(url, host_name=host_name, cohost_names=cohosts,
                                   participant_count=count)
        except Exception as e:
            self.log(f"Refresh failed [{m.session_name}]: {e}", "err")

    # ── Poll launch ──────────────────────────────────────────────────
    def _poll_preflight(self, url: str) -> tuple[bool, str]:
        """Synchronous guard shared by both the single-click (Poll
        Action cell) and bulk (toolbar 'Launch Poll (Selected)') paths.
        Runs entirely before any await, so two overlapping calls for the
        same session — a double-click racing a bulk launch, or two bulk
        launches overlapping — can never both pass the poll_launching
        check and launch twice. Reserves the lock on success."""
        m = self.model.get(url)
        if not m:
            return False, "session not found"
        if "LIVE" not in m.status:
            return False, "session is not LIVE"
        if not m.page or m.page.is_closed():
            return False, "session page not available"
        if m.poll_launching:
            return False, "poll launch already in progress"
        m.poll_launching = True
        return True, ""

    def poll_name_for(self, url: str) -> str:
        """The poll this row should launch: its dropdown selection, or the
        default ('End Session Poll') when nothing has been selected."""
        m = self.model.get(url)
        return (m.selected_poll if m else "") or DEFAULT_POLL_NAME

    def launch_poll(self, url: str, poll_name: str = None, auto: bool = False, retry_seconds: float = None):
        """Single-session poll launch — the Poll Action cell click, or (auto=True) Auto-Pilot's one automatic
        launch before the end, which must never put a poll that already ran to the learners a second time.
        retry_seconds: how long a failing launch keeps being retried (None = POLL_MANUAL_RETRY_SECONDS)."""
        poll_name = poll_name or DEFAULT_POLL_NAME
        m = self.model.get(url)
        ok, reason = self._poll_preflight(url)
        if not ok:
            if m:
                self.log(f"Poll launch skipped for '{m.session_name}' — {reason}.", "warn")
            return
        self.model.set_fields(url, poll_status="Launching...", poll_action="...")
        self.log(f"Launching poll '{poll_name}' for '{m.session_name}'...", "info")
        asyncio.create_task(self._launch_poll_task(url, poll_name, "", allow_relaunch=not auto, retry_seconds=retry_seconds))

    def _network_note(self) -> str:
        """' The internet on this PC looks slow...' while network_watch says so, else '' - added to poll stall lines."""
        try:
            return " The internet on this PC looks slow or unstable right now." if self._network_watch.poor else ""
        except Exception:
            return ""

    async def _poll_attempt(self, m, url: str, poll_name: str, allow_relaunch: bool) -> str:
        """One launch attempt under the shared page lock (the participant scan uses it too). The wait for the lock is
        bounded: a launch must not queue behind a stuck scan until the meeting is over."""
        lock = self._page_lock_for(url)
        try:
            await asyncio.wait_for(lock.acquire(), POLL_LOCK_WAIT_SECONDS)
        except asyncio.TimeoutError:
            raise PollStalled(f"the window was busy with another step for {POLL_LOCK_WAIT_SECONDS:.0f} s")
        try:
            return await _do_launch_poll_once(
                m.page, poll_name, is_prism=m.is_prism(),
                on_quiz=lambda: self.log(
                    f"'{poll_name}' is a Quiz in '{m.session_name}' (there is no Poll with "
                    f"that name) - launching it as a Quiz.", "warn"),
                allow_relaunch=allow_relaunch)
        finally:
            lock.release()

    async def _poll_cleanup(self, m, url: str):
        """After an attempt was cut off: leave no menu or Polls panel open over the meeting. Bounded; never raises."""
        async def steps():
            lock = self._page_lock_for(url)
            try:
                await asyncio.wait_for(lock.acquire(), 5)
            except asyncio.TimeoutError:
                return
            try:
                await m.page.keyboard.press("Escape")
                await _close_polls_panel(m.page)
            finally:
                lock.release()
        try:
            if m.page and not m.page.is_closed():
                await asyncio.wait_for(steps(), 12)
        except Exception:
            pass

    async def _launch_poll_task(self, url: str, poll_name: str, prefix: str, allow_relaunch: bool = True,
                                retry_seconds: float = None) -> bool:
        """Participants → More → Polls → <poll_name> → Launch, reusing the session's existing Playwright page — no new
        browser tabs or contexts. Each attempt is cut off after POLL_ATTEMPT_TIMEOUT_SECONDS; a failed one is retried
        every POLL_RETRY_PAUSE_SECONDS, at most POLL_LAUNCH_MAX_ATTEMPTS times and no longer than `retry_seconds`
        (default POLL_MANUAL_RETRY_SECONDS). Retrying stops at once when the window is closed or the session is no
        longer LIVE, or the meeting lacks the poll. 'Another poll running' and 'not the host' are retried (the host may
        end that poll or hand the role back). Returns True/False so launch_poll_for_many can report an accurate
        success count."""
        m = self.model.get(url)
        if not m:
            return False
        loop = asyncio.get_running_loop()
        give_up_at = loop.time() + (POLL_MANUAL_RETRY_SECONDS if retry_seconds is None else retry_seconds)
        last_err = None
        attempts = 0
        for attempt in range(1, POLL_LAUNCH_MAX_ATTEMPTS + 1):
            if not m.page or m.page.is_closed() or "LIVE" not in m.status:
                last_err = last_err or RuntimeError("the session window is closed or the session is no longer live")
                break
            attempts = attempt
            if attempt > 1:
                self.model.set_fields(url, poll_status=f"{prefix}Launching... (try {attempt}/{POLL_LAUNCH_MAX_ATTEMPTS})")
            try:
                kind = await asyncio.wait_for(self._poll_attempt(m, url, poll_name, allow_relaunch),
                                              POLL_ATTEMPT_TIMEOUT_SECONDS)
            except asyncio.TimeoutError:
                last_err = PollStalled(f"the launch did not finish within {POLL_ATTEMPT_TIMEOUT_SECONDS:.0f} s")
                await self._poll_cleanup(m, url)
            except Exception as e:
                last_err = e
            else:
                m.poll_launching = False
                if kind == "already_running":
                    self.model.set_fields(url, poll_status=f"{prefix}Poll Live", poll_action="Launch Poll")
                    self.log(f"{prefix}Poll '{poll_name}' is already running in '{m.session_name}' - nothing to launch.", "info")
                elif kind == "already_running_not_host":
                    self.model.set_fields(url, poll_status=f"{prefix}Poll Live", poll_action="Launch Poll")
                    self.log(f"{prefix}Poll '{poll_name}' is already open in '{m.session_name}' (started by someone else) - "
                             f"this account is not the host there, so it can't manage the poll.", "warn")
                elif kind == "already_ended":
                    self.model.set_fields(url, poll_status=f"{prefix}Poll Ended", poll_action="Launch Poll")
                    self.log(f"{prefix}Poll '{poll_name}' already ran and ended in '{m.session_name}' - not launching it again "
                             f"(use the Poll button to launch it again by hand).", "info")
                elif kind == "quiz":
                    self.model.set_fields(url, poll_status=f"{prefix}Quiz Live", poll_action="Launch Poll")
                    self.log(f"{prefix}Quiz '{poll_name}' launched for '{m.session_name}' (as a Quiz, not a Poll).", "ok")
                else:
                    self.model.set_fields(url, poll_status=f"{prefix}Poll Live", poll_action="Launch Poll")
                    self.log(f"{prefix}Poll '{poll_name}' launched successfully for '{m.session_name}'.", "ok")
                if attempt > 1:
                    self.log(f"{prefix}Poll '{poll_name}' went through on try {attempt} for '{m.session_name}'.", "info")
                return True

            self.log(f"{prefix}[POLL] attempt {attempt} failed for '{m.session_name}': {last_err}", "warn")
            final = isinstance(last_err, PollNotAvailable) and last_err.short not in _POLL_RETRY_SHORTS
            more = (not final and attempt < POLL_LAUNCH_MAX_ATTEMPTS
                    and loop.time() + POLL_RETRY_PAUSE_SECONDS < give_up_at)
            if more and attempt == 1:       # said once, not on every try
                self.log(f"{prefix}Poll '{poll_name}' did not launch in '{m.session_name}' yet ({last_err}) - "
                         f"trying again every {POLL_RETRY_PAUSE_SECONDS:.0f} s.{self._network_note()}", "warn")
            if not more:
                break
            await asyncio.sleep(POLL_RETRY_PAUSE_SECONDS)

        m.poll_launching = False
        short = getattr(last_err, "short", "Failed")
        self.model.set_fields(url, poll_status=f"{prefix}{short}", poll_action="Launch Poll")
        detail = (f"{prefix}Poll launch failed for '{m.session_name}'"
                  f"{f' after {attempts} tries' if attempts > 1 else ''}: {last_err}{self._network_note()}")
        shot = await _save_failure_screenshot(m.page, "poll_failures", m.session_name)
        if shot:
            detail += f" | screenshot: {shot}"
        self.log(detail, "err")
        # Don't leave the Polls window sitting open over the meeting after a failure
        # (it looked like the session was "stuck" on the poll list).
        await self._poll_cleanup(m, url)
        return False

    async def launch_poll_for_many(self, urls: list):
        """Bulk poll launch — toolbar 'Launch Poll (Selected)'. Reserves
        every eligible session's poll_launching lock synchronously up
        front (see _poll_preflight), then runs them concurrently — each
        session has its own Playwright page/tab, so these don't
        serialize against each other, same reasoning as the participant
        scan loop."""
        if not urls:
            return
        eligible = []
        for url in urls:
            ok, reason = self._poll_preflight(url)
            if ok:
                eligible.append(url)
            else:
                m = self.model.get(url)
                if m:
                    self.log(f"Launch Poll (Selected): skipping '{m.session_name}' — {reason}.", "warn")
        if not eligible:
            self.log("Launch Poll (Selected): no eligible LIVE sessions to launch a poll for.", "warn")
            return

        total = len(eligible)
        names = {url: self.poll_name_for(url) for url in eligible}
        distinct = set(names.values())
        label = f"'{next(iter(distinct))}'" if len(distinct) == 1 else "the selected poll(s)"
        for i, url in enumerate(eligible, start=1):
            self.model.set_fields(url, poll_status=f"[{i}/{total}] Launching...", poll_action="...")
        self.log(f"Launching {label} for {total} selected LIVE session(s)...", "info")

        results = await asyncio.gather(
            *[self._launch_poll_task(url, names[url], f"[{i}/{total}] ")
              for i, url in enumerate(eligible, start=1)],
            return_exceptions=True,
        )
        succeeded = sum(1 for r in results if r is True)
        if succeeded == total:
            self.log(f"{label} launched successfully for all {total} selected session(s).", "ok")
        else:
            self.log(f"{label} launched for {succeeded}/{total} selected session(s) — "
                      f"check individual rows for failures.", "warn")

    # ── Prism status push ────────────────────────────────────────────
    async def _push_prism_status(self, url: str, m: SessionModel):
        """See prism_status_push.py / PRISM_STATUS_PUSH_CHANGELOG.md for the
        full config-error-vs-transient-error rationale — unchanged here."""
        VALID_TYPES = ("session", "workshop-session", "session-group-session")

        def fail_permanent(reason: str):
            m.prism_status_pushed = True
            self.model.set_fields(url, prism_sync=f"❌ {reason}")
            self.log(f"Prism status push skipped ({reason}): {m.session_name}", "err")

        if not m.prism_session_id:
            fail_permanent("missing Session ID"); return
        # Since 2.9.0 the sheet's Prism Type and Session Group ID columns are optional: Prism knows both.
        if m.prism_type not in VALID_TYPES or (m.prism_type == "session-group-session" and not m.prism_session_group_id):
            try:
                from prism_data_pull import fetch_sessions_async
                found = (await fetch_sessions_async([m.prism_session_id])).get(m.prism_session_id) or {}
            except Exception as e:      # a failed lookup is transient: retried by the participant-scan loop, not final
                self.model.set_fields(url, prism_sync=f"❌ {e}")
                self.log(f"Prism: could not look up the type/group for '{m.session_name}' ({e}) - will retry in ~20s.", "warn")
                return
            if m.prism_type not in VALID_TYPES:
                got = found.get("Session Type") or found.get("Inferred Type") or ""
                if got in VALID_TYPES:
                    m.prism_type = got
                    self.log(f"Prism: '{m.session_name}' is a {got} (worked out from its Session ID).", "info")
            if m.prism_type == "session-group-session" and not m.prism_session_group_id:
                m.prism_session_group_id = found.get("Session Group ID") or ""
                if m.prism_session_group_id:
                    self.log(f"Prism: found the session group for '{m.session_name}' (looked up from its Session ID).", "info")
        if m.prism_type not in VALID_TYPES:
            fail_permanent(f"invalid Prism Type {m.prism_type!r}"); return
        if m.prism_type == "session-group-session" and not m.prism_session_group_id:
            fail_permanent("missing Session Group ID (Prism did not return one)"); return

        m.prism_status_pushed = True
        try:
            ids = m.prism_push_ids()
            await push_prism_live_status_async(m.prism_type, ids)
            self.model.set_fields(url, prism_sync="✅ Synced")
            self.log(f"Prism status pushed to 'started': {m.session_name} [{m.prism_type}]", "ok")
        except Exception as e:
            m.prism_status_pushed = False  # transient — retry via participant-scan loop
            self.model.set_fields(url, prism_sync=f"❌ {e}")
            self.log(f"Prism status push failed (will retry in ~20s): {m.session_name} — {e}", "err")

    # ── Heartbeat loops ──────────────────────────────────────────────
    # ── Session window closed by hand ───────────────────────────────
    def _watch_for_window_close(self, m: SessionModel, page):
        """Playwright fires 'close' when the window/tab goes away for ANY
        reason. Only a window closed while the row says LIVE is treated as
        "somebody shut it": the app's own closes (End Session, Clear All, a
        failed launch, shutdown) happen in other states, and Clear All has
        already removed the row by then."""
        def _on_close(*_):
            asyncio.ensure_future(self._handle_window_closed(m, page))
        page.on("close", _on_close)

    async def _handle_window_closed(self, m: SessionModel, page):
        """A LIVE session's browser window was closed by hand. The row used to
        stay "LIVE" forever (every loop skipped the closed page), the End
        Session button did nothing, and nothing offered a way back. Now the row
        says so and offers Relaunch. Safe to call twice: the first call
        detaches the page, which makes the second one a no-op."""
        if (m.page is not page or "LIVE" not in m.status or m.ending
                or self._shutting_down or self.model.get(m.join_url) is not m):
            return        # not live, or the APP is closing it (End Session / Clear All / shutdown)
        url = m.join_url
        m.page = None
        m.reclaim_host_pending = True
        self.log(f"Session window was closed: {m.session_name} — it's no longer running. "
                 f"Click Relaunch to open it again.", "warn")
        await self.cleanup_session(url)       # frees the launch lock and the Zoom host slot
        self.model.set_fields(url, status="⚠️ Window Closed", action="▶ Relaunch", poll_action="")
        try:
            await page.context.close()        # the now-empty BrowserContext would otherwise linger
        except Exception:
            pass

    async def _reclaim_host(self, m: SessionModel):
        """After a Relaunch: Zoom keeps the closed window's participant around
        for a while, so the new window joins as a CO-HOST with a "<name> is
        currently host. [Stay Co-Host] [Reclaim Host]" banner, no End button
        (End Session then fails) — seen live 2026-10-12. This account IS the
        host, so click Reclaim Host. Only runs for a relaunch after a closed
        window; a normal launch never touches that banner."""
        page = m.page
        url = m.join_url
        for _ in range(6):                       # the banner shows up a few seconds after joining
            await asyncio.sleep(2)
            if not page or page.is_closed() or m.page is not page:
                return
            try:
                if await page.locator("button[aria-label='End']").filter(visible=True).count() > 0:
                    return                       # already the host
                banner = page.locator("button:has-text('Reclaim Host')").filter(visible=True)
                if await banner.count() > 0:
                    async with self._page_lock_for(url):
                        await _hover_click(page, banner.first)
                    await asyncio.sleep(3)
                    ok = await page.locator("button[aria-label='End']").filter(visible=True).count() > 0
                    self.log(f"Reclaimed host in the relaunched window: {m.session_name}" if ok else
                             f"Clicked 'Reclaim Host' for {m.session_name} but the End button didn't appear.",
                             "ok" if ok else "warn")
                    return
            except Exception:
                continue
        self.log(f"Relaunched {m.session_name} but couldn't confirm host status "
                 f"(no End button and no 'Reclaim Host' banner).", "warn")

    async def _fast_live_loop(self):
        """Every 3s. Only End/Leave button checks — cheapest possible DOM
        query — to flip LIVE as fast as possible."""
        while True:
            await asyncio.sleep(3)
            if not self.browser_ready: continue
            for m in self.model.all_models():
                page = m.page
                if page is not None and page.is_closed() and "LIVE" in m.status:
                    await self._handle_window_closed(m, page)   # safety net for the close event
                    continue
                if not page or page.is_closed(): continue
                if m.status in LAUNCH_STATUSES or m.ending: continue
                if "LIVE" in m.status: continue
                try:
                    if await _check_live_buttons(page):
                        poll_action = "..." if m.poll_launching else "Launch Poll"
                        self.model.set_fields(m.join_url, status="🔴 LIVE", action="⏹ End Session",
                                               launched_at=_now_hhmmss(), poll_action=poll_action)
                        if m.is_prism() and not m.prism_status_pushed:
                            asyncio.create_task(self._push_prism_status(m.join_url, m))
                        asyncio.create_task(self._scan_available_polls(m.join_url))
                        if m.reclaim_host_pending:
                            m.reclaim_host_pending = False
                            asyncio.create_task(self._reclaim_host(m))
                except Exception:
                    pass

    async def _scan_available_polls(self, url: str):
        """One-shot, fire-and-forget at the LIVE transition: discover the
        Poll-type entries in this meeting so the row's dropdown has choices
        before anyone opens it. Best-effort — never raises into the caller.
        A failed scan leaves the dropdown as it was (Default only on a first
        scan); manual and Auto-Pilot launches keep working either way.

        Waits before each look (the End/Leave button that flips LIVE
        appears before the whole toolbar is necessarily interactive) and
        looks up to len(POLL_SCAN_DELAYS) times: an attempt that raises, or
        that finds NO polls at all, is retried later — a real meeting almost
        always lists at least End Session Poll, so a completely empty list
        usually means the panel hadn't finished rendering. A list that holds
        only the default poll is a real answer and is accepted straight
        away. The Polls panel is closed again after every look."""
        m = self.model.get(url)
        if not m: return
        polls = None
        last_error = None
        for delay in POLL_SCAN_DELAYS:
            await asyncio.sleep(delay)
            m = self.model.get(url)
            if not m or not m.page or m.page.is_closed():
                return
            try:
                async with self._page_lock_for(url):
                    try:
                        await _open_polls_panel(m.page)
                        found = await _list_available_polls(m.page)
                    finally:
                        await _close_polls_panel(m.page)
                last_error = None
                if found:
                    polls = found
                    break
            except Exception as e:
                last_error = e
        if polls is None:
            if last_error is not None:
                self.log(f"Poll scan failed for '{m.session_name}' — dropdown unchanged: {last_error}", "warn")
            else:
                self.log(f"Poll scan for '{m.session_name}': no polls found after "
                         f"{len(POLL_SCAN_DELAYS)} checks — dropdown unchanged.", "info")
            return
        # The "Default (End Session Poll)" dropdown entry already covers the
        # default poll, so don't list it a second time.
        names = [title for title, _ in polls
                 if title.casefold() != DEFAULT_POLL_NAME.casefold()]
        # A selection that's no longer in the meeting's poll list must not
        # linger invisibly (Auto-Pilot would still try to launch it) — drop
        # back to Default and say so.
        if m.selected_poll and m.selected_poll not in names:
            self.log(f"Selected poll '{m.selected_poll}' is no longer in '{m.session_name}' — "
                     f"reverting to {DEFAULT_POLL_NAME}.", "warn")
            self.model.set_fields(url, selected_poll="")
        self.model.set_fields(url, available_polls=names)
        self.log(f"Poll scan for '{m.session_name}': {len(polls)} poll(s) in the meeting "
                 f"({', '.join(t for t, _ in polls)}); dropdown offers {len(names)} besides the default.", "info")

    async def _status_text_loop(self):
        """Every 6s. Body-text poll for Waiting/Ended/stuck states, kept
        off the fast loop so a slow inner_text() never delays LIVE."""
        while True:
            await asyncio.sleep(6)
            if not self.browser_ready: continue
            for m in self.model.all_models():
                page = m.page
                if not page or page.is_closed(): continue
                if m.status in LAUNCH_STATUSES: continue
                if "LIVE" in m.status: continue
                try:
                    text = await page.inner_text("body")
                    t_low = text.lower()
                    status = m.status
                    if "waiting for the host" in t_low: status = "⏳ Waiting for Host"
                    elif "host has another meeting" in t_low: status = "⚠️ Host Collision"
                    elif "meeting has ended" in t_low: status = "⚫ Ended"
                    elif "this meeting has been ended" in t_low: status = "⚫ Ended"
                    elif "your meeting is protected" in t_low: status = "⏳ Waiting (Passcode)"
                    elif "join from your browser" in t_low:
                        status = "⚠️ Stuck (Popup)"
                        try:
                            await page.keyboard.press("Escape")
                            await page.click("text=Join from your browser", force=True)
                        except Exception: pass
                    elif m.is_prism():
                        if   "session has ended" in t_low: status = "⚫ Prism Ended"
                        elif "invalid meeting id" in t_low: status = "⚠️ Invalid Meeting"
                        elif "meeting is not started" in t_low: status = "⏳ Not Started Yet"
                        elif "waiting" in t_low: status = "⏳ Waiting"

                    if status != m.status:
                        if "Ended" in status:
                            self.running_locks.discard(m.lock_key())
                            self.log(f"Session ended: {m.session_name} [{m.session_type}]", "warn")
                            self.model.set_fields(m.join_url, status=status, action="...",
                                                   poll_action="", poll_status=m.poll_status or "")
                        else:
                            self.model.set_fields(m.join_url, status=status, action="...")
                except Exception:
                    pass

    async def _participant_scan_loop(self):
        """Every 12s, scan ALL currently-LIVE sessions concurrently —
        not a round-robin subset. The earlier 3-sessions-per-tick/20s
        version meant any session outside a given tick's batch could go
        a minute or more between refreshes once there were more than a
        few LIVE sessions at once; each session has its own Playwright
        page/tab, so scanning everyone every tick concurrently is both
        faster to refresh per-session AND simpler than batching. Also
        the retry cadence for any Prism push that failed or never fired.
        """
        while True:
            await asyncio.sleep(12)
            if not self.browser_ready: continue

            live = [m for m in self.model.all_models()
                    if "LIVE" in m.status and m.page and not m.page.is_closed()]
            if not live: continue

            await asyncio.gather(
                *[self._scan_one_participant(m) for m in live], return_exceptions=True
            )

    async def _scan_one_participant(self, m: SessionModel):
        page = m.page
        if not page or page.is_closed(): return
        try:
            # The Prism status-push retry must run regardless of the
            # participant-scraping toggle below — it's the only retry
            # path for a push that failed on its first attempt, and it's
            # a plain state check + a separate network call, not a DOM
            # scrape, so it costs nothing to keep running.
            if m.is_prism() and not m.prism_status_pushed:
                asyncio.create_task(self._push_prism_status(m.join_url, m))

            if not self.participant_scraping_enabled:
                return  # user opted out of the host/co-host/participant-count display refresh

            # Zoom rows never use host/co-host names (see below — the
            # values were always discarded), so they never need the
            # expensive per-row scrape. Prism rows display host/co-host,
            # but only need the full row-by-row scrape until a host is
            # first found, then periodically after that (see
            # PARTICIPANT_FULL_SCAN_EVERY) — not on every single tick.
            if m.is_zoom():
                need_full_scan = False
            else:
                tick = self._participant_scan_ticks.get(m.join_url, 0) + 1
                self._participant_scan_ticks[m.join_url] = tick
                need_full_scan = (not m.host_name) or (tick % PARTICIPANT_FULL_SCAN_EVERY == 0)

            async with self._page_lock_for(m.join_url):
                if m.is_prism():
                    host_name, cohosts, count = await get_zoom_participant_info(page, scan_names=need_full_scan)
                    kw = {}
                    if count: kw["participant_count"] = count
                    if need_full_scan and (host_name or cohosts):
                        kw["host_name"] = host_name
                        kw["cohost_names"] = cohosts
                    if kw:
                        self.model.set_fields(m.join_url, **kw)
                elif m.is_zoom():
                    # host_name/cohosts intentionally discarded — the Zoom
                    # grid never displays them, only participant_count.
                    _, _, count = await get_zoom_participant_info(page, scan_names=False)
                    if count and count != m.participant_count:
                        self.model.set_fields(m.join_url, participant_count=count)
        except Exception as e:
            self.log(f"Participant scan error [{m.session_name}]: {e}", "err")

    # ── Moderator call-out watch (chat_watch.py) ─────────────────────
    def set_chat_watch(self, enabled: bool):
        self.chat_watch_enabled = bool(enabled)
        self.log(f"Moderator call-out watch {'on' if enabled else 'off'}.", "info")

    async def _chat_watch_loop(self):
        """Every CHAT_WATCH_INTERVAL seconds read the chat of every LIVE session (all at once) and raise a
        call-out for any new message that says "moderator" or tags the launch account. Never raises."""
        while True:
            await asyncio.sleep(CHAT_WATCH_INTERVAL)
            try:
                if not self.browser_ready:
                    continue
                live = [m for m in self.model.all_models()
                        if "LIVE" in m.status and m.page and not m.page.is_closed()]
                for url in [u for u in self._chat_state if u not in {m.join_url for m in live}]:
                    self._chat_state.pop(url, None)      # a session that ended / was relaunched starts from a fresh baseline
                if not live or not self.chat_watch_enabled:
                    continue
                await asyncio.gather(*[self._scan_one_chat(m) for m in live], return_exceptions=True)
            except Exception:
                pass

    async def _scan_one_chat(self, m: SessionModel):
        page = m.page
        if not page or page.is_closed():
            return
        st = self._chat_state.setdefault(m.join_url, ChatWatchState())
        lock = self._page_lock_for(m.join_url)
        try:
            await asyncio.wait_for(lock.acquire(), CHAT_LOCK_WAIT_SECONDS)
        except asyncio.TimeoutError:
            return                                  # busy (poll launch / participant scan): the next tick will do
        try:
            ctx = await _find_meeting_context(page)
            want_probe = (not st.probe_written) and st.unrecognised_reads >= CHAT_PROBE_AFTER_READS
            data = await _read_chat(ctx, want_probe)
            if data is not None and data.get("panel"):
                st.open_clicks = 0                  # recognised: any earlier failed clicks no longer count
            elif data is not None:
                # Not open (or not recognisable). The participant scan may have switched the side panel away, so
                # reopen it - quickly at first, then rarely if it never becomes recognisable.
                now = asyncio.get_event_loop().time()
                wait = (CHAT_OPEN_COOLDOWN_SECONDS if st.open_clicks < CHAT_OPEN_MAX_CLICKS
                        else CHAT_OPEN_SLOW_COOLDOWN_SECONDS)
                if now - st.last_open_click >= wait:
                    st.open_clicks += 1
                    st.last_open_click = now
                    if await _open_chat_panel(ctx):
                        data = await _read_chat(ctx, want_probe)
        except Exception as e:
            self.log(f"Chat watch error [{m.session_name}]: {type(e).__name__}", "warn")
            return
        finally:
            lock.release()
        if data is None:
            return

        for name in data.get("me") or []:
            if name and name not in st.me_names:
                st.me_names.append(name)

        stats = data.get("stats") or {}
        if data.get("panel") and stats.get("layer") in ("zoom-dom", "classes") and stats.get("found", 0) >= 0:
            st.unrecognised_reads = 0
        else:
            st.unrecognised_reads += 1
        if data.get("panel") and not st.opened_logged:
            st.opened_logged = True
            self.log(f"Call-out watch is reading the chat of '{m.session_name}'"
                     + (" (basic text mode)." if stats.get("layer") == "panel-lines" else "."), "info")
        if st.unrecognised_reads >= CHAT_PROBE_AFTER_READS and not st.probe_written:
            st.probe_written = True
            path = _write_chat_probe(m.session_name, data.get("outline") or "(no outline)", stats)
            if not st.unrecognised_logged:
                st.unrecognised_logged = True
                what = ("its chat panel could not be found" if not data.get("panel")
                        else "its chat messages are not in the layout the reader expects (or the chat is still empty)")
                self.log(f"Call-out watch [{m.session_name}]: {what}. "
                         + (f"Page outline saved (no message text): {path}" if path else ""), "warn")

        if not data.get("panel"):
            return
        for sender, text in st.new_messages(data.get("messages") or []):
            reason = match_callout(text, sender, st.me_names)
            if not reason:
                continue
            if not st.allow_alert():
                continue
            try:
                if self.on_callout:
                    self.on_callout(m, sender, text, reason)
            except Exception as e:
                self.log(f"Call-out alert failed [{m.session_name}]: {type(e).__name__}", "warn")
        n = st.take_suppressed()
        if n:
            self.log(f"Call-out watch [{m.session_name}]: {n} more call-out(s) in the last minute were not shown separately.", "info")


def _now_hhmmss():
    from datetime import datetime
    return datetime.now().strftime("%H:%M:%S")


async def _check_live_buttons(page) -> bool:
    async def _frame_has_live(ctx):
        try:
            if await ctx.locator("button:has-text('End')").count() > 0: return True
            if await ctx.locator("button:has-text('Leave')").count() > 0: return True
        except Exception:
            pass
        return False
    contexts = [page] + list(page.frames)
    results = await asyncio.gather(*[_frame_has_live(c) for c in contexts], return_exceptions=True)
    return any(r is True for r in results)


async def _find_meeting_context(page):
    try:
        if await page.locator(_PARTICIPANTS_BTN_SEL).count() > 0:
            return page
    except Exception:
        pass
    for frame in page.frames:
        try:
            if await frame.locator(_PARTICIPANTS_BTN_SEL).count() > 0:
                return frame
        except Exception:
            continue
    return page


async def _ensure_participants_panel_open(ctx) -> bool:
    panel_sel = "text=/Participants\\s*\\(\\d+\\)/"

    async def panel_open() -> bool:
        try:
            return (await ctx.locator(panel_sel).count() > 0
                    and await ctx.locator(panel_sel).first.is_visible(timeout=1500))
        except Exception:
            return False

    try:
        if await panel_open():
            return True
        btn = ctx.locator(_PARTICIPANTS_BTN_SEL)
        if await btn.count() > 0 and await btn.first.is_visible(timeout=2000):
            # Verified, not assumed: a lost first click (see _hover_click) used to
            # leave the panel closed while this reported success.
            for _attempt in range(2):
                await _hover_click(ctx, btn.first)
                for _ in range(6):
                    await asyncio.sleep(0.25)
                    if await panel_open():
                        return True
    except Exception:
        pass
    return False


async def get_zoom_participant_info(page, scan_names: bool = True):
    """scan_names=False skips the row-by-row host/co-host scrape below
    (O(participant count) Playwright round-trips) and only refreshes
    the cheap header count (a single inner_text() call) — see
    PARTICIPANT_FULL_SCAN_EVERY for why the caller throttles this."""
    host_name, cohost_names, participant_count = "", [], 0
    if page is None or page.is_closed():
        return (host_name, cohost_names, participant_count)
    try:
        ctx = await _find_meeting_context(page)
        if not await _ensure_participants_panel_open(ctx):
            return (host_name, cohost_names, participant_count)
        try:
            header_text = await ctx.locator("text=/Participants\\s*\\(\\d+\\)/").first.inner_text(timeout=2000)
            m = re.search(r"\((\d+)\)", header_text)
            if m: participant_count = int(m.group(1))
        except Exception: pass
        if scan_names:
            try:
                rows = ctx.locator("[class*='participants-item'], [class*='participant-item'], [role='listitem']")
                for i in range(await rows.count()):
                    try:
                        text = (await rows.nth(i).inner_text(timeout=1000)).strip().replace("\n", " ")
                    except Exception:
                        continue
                    if not text: continue
                    hm = _HOST_RE.match(text)
                    if hm:
                        name = hm.group(1).strip()
                        if name: host_name = name
                        continue
                    cm = _COHOST_RE.match(text)
                    if cm:
                        name = cm.group(1).strip()
                        if name and name not in cohost_names:
                            cohost_names.append(name)
            except Exception: pass
    except Exception: pass
    return (host_name, cohost_names, participant_count)


# ── Moderator call-out watch: page helpers (see chat_watch.py) ───────────
async def _read_chat(ctx, probe: bool = False):
    """One read of the chat panel inside the meeting page (chat_watch.PAGE_READ_JS), or None when the page
    can't be read right now."""
    try:
        try:
            # a list scrolled away from its end doesn't draw the newest rows: bring them into view first
            if await asyncio.wait_for(ctx.evaluate(SCROLL_CHAT_JS), 3):
                await asyncio.sleep(CHAT_SCROLL_SETTLE_SECONDS)
                await asyncio.wait_for(ctx.evaluate(SCROLL_CHAT_JS), 3)     # rows that just appeared push the end further down
        except Exception:
            pass
        return await asyncio.wait_for(ctx.evaluate(PAGE_READ_JS, probe), CHAT_READ_TIMEOUT_SECONDS)
    except Exception:
        return None


_CHAT_LABEL_RE = re.compile(r"^\s*Chat\s*$", re.IGNORECASE)
_CHAT_MENU_ITEM_SELS = (
    "[role='menuitem']", "li", "button", "[role='button']", ".more-button__item-box",
)


async def _visible_chat_menu_item(ctx):
    """A VISIBLE 'Chat' entry of the toolbar's More menu (list row or tile), or None. Only an entry whose whole
    text is 'Chat' counts, so 'Group chat'-style neighbours and big containers are never clicked."""
    for sel in _CHAT_MENU_ITEM_SELS:
        try:
            loc = ctx.locator(sel).filter(has_text=_CHAT_LABEL_RE).filter(visible=True)
            if await loc.count() > 0:
                return loc.first
        except Exception:
            continue
    try:                                            # unknown markup: any 'Chat' label INSIDE the More popup
        loc = ctx.locator(".more-button__pop-menu").get_by_text(_CHAT_LABEL_RE).filter(visible=True)
        if await loc.count() > 0:
            return loc.first
    except Exception:
        pass
    return None


async def _more_popup_visible(ctx) -> bool:
    try:
        return await ctx.locator(".more-button__pop-menu").filter(visible=True).count() > 0
    except Exception:
        return False


async def _close_more_menu(ctx):
    """Close the More menu with Escape (it is a toggle, so clicking More again could just as well reopen it)."""
    try:
        kb = getattr(ctx, "keyboard", None) or ctx.page.keyboard
        await kb.press("Escape")
        await asyncio.sleep(0.4)
    except Exception:
        pass


async def _open_chat_via_more(ctx) -> bool:
    """The toolbar has no Chat button of its own (Zoom moves it into 'More' when the window is narrow or side
    panels are open): open More and click its Chat entry. More is a toggle, so it is only clicked when its menu
    isn't showing, and a menu without a Chat entry is closed again. Returns True if the Chat entry was clicked."""
    more_btn = ctx.locator(_MORE_BTN_SEL).filter(visible=True)
    if await more_btn.count() == 0:
        return False
    item = None
    for _attempt in range(3):
        item = await _visible_chat_menu_item(ctx)
        if item is None and not await _more_popup_visible(ctx):
            await _hover_click(ctx, more_btn.first)
        for _ in range(8):                          # up to 2 s: the menu animates in
            await asyncio.sleep(0.25)
            item = await _visible_chat_menu_item(ctx)
            if item is not None:
                break
        if item is not None or await _more_popup_visible(ctx):
            break                                   # found it, or the menu is open and really has no Chat entry
    if item is None:
        if await _more_popup_visible(ctx):
            await _close_more_menu(ctx)
        return False
    await _bbox_settled(item)                       # a tile that is still sliding in can be missed
    await _hover_click(ctx, item)
    await asyncio.sleep(1.0)
    return True


async def _open_chat_panel(ctx) -> bool:
    """Open the chat panel with ONE click on the toolbar's Chat button - or, when the toolbar doesn't show one,
    through More -> Chat - and give the panel a moment to appear. The button is a toggle, so the caller limits
    how often and how many times this runs (CHAT_OPEN_COOLDOWN_SECONDS / CHAT_OPEN_MAX_CLICKS).
    Returns True if a click was made."""
    try:
        if await ctx.locator(_CHAT_OPEN_BTN_SEL).filter(visible=True).count() > 0:
            return False                            # Zoom says the chat is already open: clicking would CLOSE it
        btn = ctx.locator(_CHAT_BTN_SEL).filter(visible=True)
        if await btn.count() > 0:
            await _hover_click(ctx, btn.first)
            await asyncio.sleep(1.0)
            return True
        return await _open_chat_via_more(ctx)
    except Exception:
        return False


def _write_chat_probe(session_name: str, outline: str, stats: dict) -> str:
    """Save what the chat panel's structure looks like (class names and text LENGTHS only - never message
    text) so the page-reading script can be adjusted when Zoom's markup isn't what it expects."""
    try:
        from applog import LOG_DIR
        d = os.path.join(os.path.dirname(LOG_DIR), "chat_probes")
        os.makedirs(d, exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9_-]+", "_", session_name or "session")[:40] or "session"
        path = os.path.join(d, f"{safe}_{_now_hhmmss().replace(':', '-')}.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"reader stats: {stats}\n\n{outline}\n")
        return path
    except Exception:
        return ""


# ── Poll automation mechanics ───────────────────────────────────────────
# Ported near-verbatim from a colleague's prism_auto_launcher.py — see
# the selector docstring near _MORE_BTN_SEL for why these selectors are
# deliberately broad. All functions below reuse the *existing* Playwright
# page for a session; no new browser tabs or contexts are ever opened for
# polls, and nothing here touches session launch / participant
# monitoring / end-session logic.

_POLLS_LABEL_RE = re.compile(r"^\s*Polls\s*$")

# Poll scan timing (Engine._scan_available_polls / _list_available_polls).
POLL_SCAN_DELAYS = (3, 10, 20)      # seconds to wait before each of up to 3 looks
POLL_ROWS_WAIT_SECONDS = 6.0        # how long one look waits for poll rows to render


async def _close_polls_panel(page) -> bool:
    """Close the floating Polls/Quizzes window. Best-effort — never raises;
    returns True if it's gone (or wasn't open) afterwards.

    Confirmed live 2026-10-06: the panel is a ReactModal window,
    <div aria-label="Polls/Quizzes"> holding exactly one
    <button class="window-close common-window-close" aria-label="Close">.
    Closing it and reopening it through Polls afterwards both work."""
    try:
        close_btn = page.locator(
            "[aria-label='Polls/Quizzes'] button.common-window-close").filter(visible=True)
        if await close_btn.count() == 0:
            return True
        await close_btn.first.click(force=True)
        for _ in range(8):
            await asyncio.sleep(0.25)
            if await page.locator("[aria-label='Polls/Quizzes']").filter(visible=True).count() == 0:
                return True
        return False
    except Exception:
        return False


async def _visible_polls_control(page):
    """A VISIBLE control that opens the Polls panel, or None.

    Zoom shows Polls either as a direct toolbar button or as a tile inside
    the 'More' menu, depending on window width and which side panels are
    open — and the same page can flip between the two. Taking '.first' of a
    plain selector match can land on an invisible copy (a collapsed
    toolbar item) and then wait forever for something that will never show,
    so only visible matches are considered: the structured selectors first,
    then any visible element whose whole text is exactly 'Polls' (clicking
    that label bubbles up to its button/tile)."""
    for loc in (page.locator(_POLLS_MENU_ITEM_SEL), page.get_by_text(_POLLS_LABEL_RE)):
        try:
            visible = loc.filter(visible=True)
            if await visible.count() > 0:
                return visible.first
        except Exception:
            continue
    return None


async def _polls_panel_visible(page) -> bool:
    """Is the Polls/Quizzes panel actually on screen? Only VISIBLE matches
    count. The old check took `.first` of a plain text match, and Zoom can
    keep an invisible copy of the same text earlier in the page; then an
    open panel was treated as closed, 'Polls' was clicked again (it is a
    toggle, so that CLOSED the panel) and the wait for it to appear failed:
    "Polls/Quizzes panel did not open after clicking 'Polls'"."""
    for sel in ("[aria-label='Polls/Quizzes']", _POLLS_PANEL_TITLE_SEL):
        try:
            if await page.locator(sel).filter(visible=True).count() > 0:
                return True
        except Exception:
            continue
    return False


async def _polls_debug(page) -> str:
    """One line describing what the page looks like, appended to poll errors
    so a failure explains itself."""
    try:
        info = await page.evaluate("""() => ({
            vis: document.visibilityState,
            size: innerWidth + 'x' + innerHeight,
            dialogs: Array.from(document.querySelectorAll('[role=dialog],[aria-modal=true],.ReactModal__Content'))
                .map(e => (e.getAttribute('aria-label') || e.className || e.tagName).toString().slice(0, 40)).slice(0, 6),
        })""")
        attached = await page.locator(_POLLS_PANEL_TITLE_SEL).count()
        visible = await page.locator(_POLLS_PANEL_TITLE_SEL).filter(visible=True).count()
        return (f"page {info.get('size')}, visibility={info.get('vis')}, "
                f"'Polls/Quizzes' text matches: {attached} attached / {visible} visible, "
                f"dialogs on page: {info.get('dialogs') or 'none'}")
    except Exception as ex:
        return f"(could not inspect the page: {type(ex).__name__})"


async def _click_end_meeting_for_all(page) -> bool:
    """End → End Meeting for All. The first click on End is lost like any other
    first toolbar click (see _hover_click) and used to be skipped with `except:
    pass`, after which the missing 'End Meeting for All' button made the whole
    thing fall through to 'Force Closed' with the meeting still running.
    Returns True once 'End Meeting for All' has been clicked.

    The floating Polls/Quizzes window (open right after Auto-Pilot launches a
    poll) sits over the toolbar, and with it open clicking End opened nothing
    at all (verified live 2026-10-12, three tries) — so it is closed first."""
    if await _polls_panel_visible(page):
        await _close_polls_panel(page)
        await asyncio.sleep(0.6)
    for _attempt in range(3):
        # The toolbar's End button is aria-label="End". Matching on text alone
        # also catches "End Poll" (visible whenever a poll is running or its
        # panel is open) and, being earlier in the page, got clicked instead.
        end = page.locator("button[aria-label='End']").filter(visible=True)
        if await end.count() == 0:
            end = page.get_by_role("button", name=re.compile(r"^\s*End\s*$")).filter(visible=True)
        if await end.count() == 0:
            end = page.locator("button:has-text('End')").filter(visible=True).filter(has_not_text="Poll")
        if await end.count() == 0:
            return False
        await _hover_click(page, end.first)
        target = page.get_by_text("End Meeting for All", exact=False).filter(visible=True)
        for _ in range(8):
            await asyncio.sleep(0.25)
            if await target.count() > 0:
                await _hover_click(page, target.first, settle=0.3)
                return True
    return False


async def _hover_click(page, locator, settle: float = 0.45):
    """Click a control in Zoom's meeting toolbar the way a person does: put the
    pointer on it, give the toolbar a moment to react, then click.

    Zoom's footer buttons (More, End, Participants...) ignore a click that
    arrives together with the pointer's first move onto them — the hover
    re-renders the button, the press and release land on different nodes, and
    no click fires. Playwright's click (forced or not) does exactly that, so
    the FIRST click on a toolbar button was silently lost whenever the pointer
    wasn't already over the toolbar. Reproduced live on 2026-10-12 against a
    real Prism meeting: a forced first click on 'More' opened nothing (5 of 5
    other approaches did), which is the 'Polls item never appeared in the More
    menu' failure — and why a retry usually worked."""
    try:
        await locator.hover(force=True, timeout=3000)
    except Exception:
        pass
    await asyncio.sleep(settle)
    try:
        await locator.click(force=True, timeout=5000)
    except Exception as e:
        # Playwright reports a click as failed when the page is still "waiting for
        # scheduled navigations to finish" afterwards — on a busy page that wait
        # overran 5 s and failed poll launches whose click had in fact gone through
        # ("click action done" is in the error). The result is checked by the callers.
        if "click action done" in str(e):
            return
        raise


async def _bbox_settled(locator, tries: int = 8) -> bool:
    """True once the element's position has stopped changing (menus animate in;
    clicking a tile mid-animation hit its neighbour — a Whiteboard dashboard
    opened instead of Polls). Plain position polling: Playwright's own
    'stable' check waits for animation frames, which can stall."""
    last = None
    for _ in range(tries):
        try:
            box = await locator.bounding_box()
        except Exception:
            box = None
        if box and last and abs(box["x"] - last["x"]) < 1 and abs(box["y"] - last["y"]) < 1:
            return True
        last = box
        await asyncio.sleep(0.15)
    return False


async def _more_menu_open(page) -> bool:
    try:
        if await page.locator(".more-button__pop-menu").filter(visible=True).count() > 0:
            return True
    except Exception:
        pass
    return await _visible_polls_control(page) is not None


async def _open_more_menu(page):
    """Click 'More' until its popup is actually showing. A click can be lost
    (see _hover_click), so success is checked, never assumed — and the button
    is only clicked again when nothing opened, because More is a toggle."""
    more_btn = page.locator(_MORE_BTN_SEL).filter(visible=True)
    if await more_btn.count() == 0:
        raise RuntimeError("'More' button not found or not visible")
    for _attempt in range(3):
        if await _more_menu_open(page):
            return
        await _hover_click(page, more_btn.first)
        for _ in range(8):                      # up to 2 s: the popup animates in
            await asyncio.sleep(0.25)
            if await _more_menu_open(page):
                return
    raise RuntimeError("clicking 'More' did not open its menu after 3 tries — "
                       + await _polls_debug(page))


async def _open_polls_panel(page):
    """Drive Participants → More → Polls to reveal the Polls/Quizzes
    panel. Idempotent — if the panel is already open, returns
    immediately without re-clicking anything.

    Every click is verified and retried (up to 3 rounds): the More menu must
    actually show, the Polls tile is clicked only once it has stopped moving,
    and the panel must actually appear. Raises RuntimeError with a *specific*
    reason (plus a description of the page) if it can't, so failures are
    actionable in the Event Log instead of one generic message."""
    if await _polls_panel_visible(page):
        return

    # Participants first (also puts the meeting toolbar / side panel in a
    # known state).
    await _ensure_participants_panel_open(page)

    problem = "the Polls item wasn't in the More menu"
    for _round in range(3):
        if await _polls_panel_visible(page):
            return
        await _open_more_menu(page)        # raises if it can't be opened

        polls_item = None
        for _ in range(6):
            polls_item = await _visible_polls_control(page)
            if polls_item is not None:
                break
            await asyncio.sleep(0.5)
        if polls_item is None:
            problem = "the Polls item wasn't in the More menu"
            continue

        await _bbox_settled(polls_item)
        await _hover_click(page, polls_item)
        for _ in range(24):                # up to 6 s for the panel
            if await _polls_panel_visible(page):
                return
            await asyncio.sleep(0.25)

        # Not open: the click was lost, or it landed on another tile and a
        # different dialog opened. Clear whatever is on screen and go again.
        problem = "clicked Polls but the panel didn't open"
        try:
            await page.keyboard.press("Escape")
        except Exception:
            pass
        await asyncio.sleep(0.6)

    raise RuntimeError(f"Polls/Quizzes panel did not open after 3 tries ({problem}) — "
                       + await _polls_debug(page))


async def _is_quiz_entry(title_loc) -> bool:
    """Best-effort check: does this Polls/Quizzes list entry carry a
    'Quiz' type label near its title? Zoom lists Polls and Quizzes
    together in the same panel, and a Quiz can carry the *exact same
    title* as a Poll (confirmed live: 'END SESSION POLL' the Poll vs.
    'End Session Poll' the Quiz, in the same meeting) — Auto-Pilot must
    only ever launch a Poll, never a Quiz that happens to share its
    name.

    Verified live against the actual DOM: the type label is NOT its
    own isolated element — it's a bare text node sharing a container
    with a divider and the question count, e.g.
        <div class="poll-list-item__detail">Poll<div class="common-ui-component__vertical-divider"></div>5 questions</div>
    So there is no element anywhere whose own text is exactly "Poll"/
    "Quiz" for an exact-match check to find (confirmed: that approach
    matched nothing at all, silently). This checks the specific
    container's text with a prefix match instead. Falls back to the
    generic ancestor-scoped 'Poll'/'Quiz' prefix on nearby text if
    that specific class isn't present (Zoom markup can change), and
    defaults to NOT excluding the entry if neither is found — the
    exact-title + row-scoped-button checks elsewhere still guard
    against a wrong click even if this can't classify the type."""
    try:
        row4 = title_loc.locator("xpath=ancestor::*[4]")
        detail = row4.locator(".poll-list-item__detail")
        if await detail.count() > 0:
            detail_text = (await detail.first.inner_text()).strip()
            if re.match(r"^\s*Quiz\b", detail_text, re.IGNORECASE):
                return True
            if re.match(r"^\s*Poll\b", detail_text, re.IGNORECASE):
                return False
    except Exception:
        pass

    for levels in range(2, 6):
        try:
            row = title_loc.locator(f"xpath=ancestor::*[{levels}]")
            if await row.get_by_text(re.compile(r"^\s*Quiz\b", re.IGNORECASE)).count() > 0:
                return True
            if await row.get_by_text(re.compile(r"^\s*Poll\b", re.IGNORECASE)).count() > 0:
                return False
        except Exception:
            continue
    return False


async def _get_question_count(title_loc) -> int | None:
    """Reads the question count off the same '.poll-list-item__detail'
    container _is_quiz_entry uses (e.g. 'Poll<divider>5 questions' ->
    5). Returns None if it can't be determined — callers must treat
    that as 'unknown', never as 0."""
    try:
        row4 = title_loc.locator("xpath=ancestor::*[4]")
        detail = row4.locator(".poll-list-item__detail")
        if await detail.count() > 0:
            detail_text = (await detail.first.inner_text()).strip()
            m = re.search(r"(\d+)\s*questions?", detail_text, re.IGNORECASE)
            if m:
                return int(m.group(1))
    except Exception:
        pass
    return None


async def _wait_for_poll_rows(page) -> int:
    """Wait for the Polls/Quizzes list to finish rendering; returns how many
    rows are there (0 if none appeared within POLL_ROWS_WAIT_SECONDS).

    Rows render a moment AFTER the panel's own title does (~0.25 s on a quiet
    machine, measured live; noticeably longer when many browser windows are
    busy), so reading the list the instant the title is visible sees it
    empty. That was behind both an empty dropdown scan and a poll launch
    that failed on attempt 1 and only succeeded on the retry. "Done" means
    at least one row and the same count on two consecutive checks."""
    titles = page.locator(".poll-list-item__topic-name")
    loop = asyncio.get_event_loop()
    deadline = loop.time() + POLL_ROWS_WAIT_SECONDS
    n = prev = await titles.count()
    while loop.time() < deadline:
        await asyncio.sleep(0.4)
        n = await titles.count()
        if n > 0 and n == prev:
            break
        prev = n
    return n


async def _list_available_polls(page) -> list[tuple[str, int | None]]:
    """Every Poll-type (never Quiz-type) entry in the already-open
    Polls/Quizzes panel, as [(title, question_count_or_None), ...] in panel
    order, de-duplicated case-insensitively (same matching rule
    _find_poll_row launches by). The caller opens the panel first.

    Confirmed live 2026-10-06 against a real Zoom web-client panel: each
    entry's title is <div class="poll-list-item__topic-name"> and sits
    exactly 4 levels below its <div class="poll-list-item"> row — the same
    "ancestor::*[4]" depth _is_quiz_entry/_get_question_count already rely
    on, so those two are reused untouched rather than re-implemented here.
    Best-effort: any failure returns what was found so far, never raises."""
    found: list[tuple[str, int | None]] = []
    seen: set[str] = set()
    try:
        titles = page.locator(".poll-list-item__topic-name")
        n = await _wait_for_poll_rows(page)
    except Exception:
        return found
    for i in range(n):
        t = titles.nth(i)
        try:
            title = (await t.inner_text(timeout=1500)).strip()
            if not title or await _is_quiz_entry(t):
                continue
            key = title.casefold()
            if key in seen:
                continue
            seen.add(key)
            found.append((title, await _get_question_count(t)))
        except Exception:
            continue
    return found


async def _find_poll_row(page, poll_name: str, is_prism: bool = False):
    """Return a locator for the poll's title text — an EXACT (case-
    insensitive, whitespace-trimmed) match, not a substring. The old
    substring match (`exact=False`, `.first`) would match any title
    merely *containing* poll_name, unscoped to the Polls/Quizzes panel,
    and silently take whichever came first in DOM order.

    Also filters out Quiz-type entries (see _is_quiz_entry) — 'End
    Session Poll' must never resolve to a same-named Quiz.

    If more than one Poll-type entry still matches after that, tries
    one further, explicit tie-break: Prism sessions' real poll always
    carries '6 questions', Zoom sessions' real poll always carries '5
    questions' (confirmed against real duplicate-poll setups) — so
    is_prism picks the candidate with that question count instead of
    refusing outright. Only applies when the count resolves to exactly
    ONE candidate. If the count doesn't settle it, a final rule picks the
    one entry whose title is written in CAPITALS ('END SESSION POLL' over
    'End Session Poll'), again only when exactly one is. If neither rule
    resolves it, this still raises RuntimeError rather than guess further —
    ambiguity should surface as an actionable failure in the Event Log,
    not a silent guess (a silent guess picking the wrong entry is
    exactly what caused a past mis-launch)."""
    pattern = re.compile(rf"^\s*{re.escape(poll_name)}\s*$", re.IGNORECASE)
    try:
        # The list renders after the panel's title; matching before it has
        # finished makes the first attempt see "no such poll".
        await _wait_for_poll_rows(page)
        candidates = page.get_by_text(pattern)
        n = await candidates.count()
    except Exception:
        return None

    polls = []
    for i in range(n):
        cand = candidates.nth(i)
        try:
            if await _is_quiz_entry(cand):
                continue
        except Exception:
            pass
        polls.append(cand)

    if not polls:
        return None
    if len(polls) > 1:
        target_count = 6 if is_prism else 5
        by_count = []
        for cand in polls:
            count = await _get_question_count(cand)
            if count == target_count:
                by_count.append(cand)
        if len(by_count) == 1:
            return by_count[0]
        # One more rule (2026-10-21): the name matches several Polls and the question count
        # didn't single one out - launch the one whose title is written in CAPITALS
        # ("END SESSION POLL" over "End Session Poll"). Looked at among the candidates with
        # the expected question count when there are several of those, else among all of them.
        # Still ambiguous (none or more than one all-caps title) -> refuse, as before.
        pool = by_count if len(by_count) > 1 else polls
        capitals = []
        for cand in pool:
            try:
                title = (await cand.inner_text()).strip()
            except Exception:
                continue
            if any(ch.isalpha() for ch in title) and title == title.upper():
                capitals.append(cand)
        if len(capitals) == 1:
            return capitals[0]
        raise RuntimeError(
            f"Poll name '{poll_name}' matches {len(polls)} Poll-type entries in this "
            f"meeting — ambiguous, refusing to guess which one to launch "
            f"(expected exactly one with {target_count} questions for "
            f"{'a Prism' if is_prism else 'a Zoom'} session, found {len(by_count)}; "
            f"and exactly one title in capitals, found {len(capitals)})."
        )
    return polls[0]


async def _find_quiz_row(page, name: str):
    """Locator for the title of the ONE Quiz-type entry named `name` (exact, case-insensitive),
    or None when there is no such Quiz or several (ambiguous - the caller refuses then).
    Only used as a fallback when the meeting has no Poll with that name (see
    _do_launch_poll_once); a same-named Poll always wins."""
    pattern = re.compile(rf"^\s*{re.escape(name)}\s*$", re.IGNORECASE)
    try:
        candidates = page.get_by_text(pattern)
        n = await candidates.count()
    except Exception:
        return None
    quizzes = []
    for i in range(n):
        cand = candidates.nth(i)
        try:
            if await _is_quiz_entry(cand):
                quizzes.append(cand)
        except Exception:
            continue
    return quizzes[0] if len(quizzes) == 1 else None


async def _click_launch_on_row(page, title_loc) -> bool:
    """Hover the poll's title (which cascades :hover to its row) then
    click THAT row's own Launch button — and only that row's button.

    Walks ancestor levels looking for the smallest ancestor that
    contains EXACTLY one Launch button (requires count() == 1, not
    just count() > 0). If a level is reached where more than one
    Launch button is already in scope before any level produced
    exactly one, the row boundary can't be reliably isolated from its
    neighbors — raises rather than guessing.

    This replaces the old two-part logic (loosest ancestor level with
    ANY match, then a page-wide "any visible Launch button" fallback)
    that caused a real incident: the scoped search escaped past its
    own row into a container spanning multiple rows, and the fallback
    then clicked an unrelated poll's Launch button ('Academic writing
    session' launched instead of 'End Session Poll')."""
    try:
        await title_loc.scroll_into_view_if_needed(timeout=2000)
    except Exception:
        # Playwright waits for the element to hold still between two frames;
        # a row that keeps re-rendering (or a page that is slow to paint)
        # never does, and a poll launch failed with "waiting for element to be
        # stable" even though the row was right there. Scrolling it into view
        # directly needs no such wait, and the hover/click below are forced.
        try:
            await title_loc.evaluate("el => el.scrollIntoView({block: 'center', inline: 'nearest'})")
        except Exception:
            pass
    await title_loc.hover(force=True)
    await asyncio.sleep(0.5)

    for levels in range(2, 9):
        try:
            row = title_loc.locator(f"xpath=ancestor::*[{levels}]")
            btn = row.locator("button:has-text('Launch')")
            count = await btn.count()
        except Exception:
            continue

        if count == 1:
            if await btn.first.is_visible(timeout=700):
                await btn.first.click(force=True)
                return True
            continue

        if count > 1:
            raise RuntimeError(
                f"Could not isolate a single Launch button for this poll — "
                f"{count} Launch buttons are already in scope at ancestor level "
                f"{levels}; row boundary unclear, refusing to guess."
            )

    raise RuntimeError("Launch button not found within this poll's own row")


# What the Polls/Quizzes panel is showing. Mapped live on 2026-11-04 (old test meeting): the panel is NOT always
# the list of polls. "Launch button not found within this poll's own row" was this panel showing one of the
# other three views, not a missing button.
#   list    - the poll rows (Launch appears on the hovered row)
#   running - "< Back", the poll's title, a timer, "End Poll"      (a host / co-host view of a running poll)
#   ended   - "< Back", the poll's title, "Ended", "Share Result"   (needs "< Back" to reach the list again)
#   voter   - the poll as a form to fill in: "n of m answered" + "Submit" (this account is not the host)
_POLL_PANEL_STATE_JS = """() => {
  let best = null;
  for (const el of document.querySelectorAll('div, section, aside')) {
    const t = el.innerText || '';
    if (t.includes('Polls/Quizzes') && /available for this meeting/i.test(t)) {
      const r = el.getBoundingClientRect();
      if (r.width > 200 && r.height > 120 && (!best || r.width * r.height < best.area)) best = {el, area: r.width * r.height};
    }
  }
  if (!best) return null;
  const el = best.el;
  const lines = (el.innerText || '').split('\\n').map(s => s.trim()).filter(Boolean);
  const btn = [...el.querySelectorAll('button, [role=button]')].filter(b => { const q = b.getBoundingClientRect(); return q.width > 3 && q.height > 3; })
    .map(b => (b.innerText || '').trim());
  const has = rx => btn.some(t => rx.test(t));
  const rows = [...el.querySelectorAll('.poll-list-item__topic-name')].filter(b => { const q = b.getBoundingClientRect(); return q.width > 3 && q.height > 3; }).length;
  let title = '';
  const back = lines.findIndex(l => /^<\\s*back$/i.test(l));
  if (back >= 0) title = lines[back + 1] || '';
  else { const i = lines.findIndex(l => /available for this meeting/i.test(l)); if (i >= 0) title = lines[i + 1] || ''; }
  let kind = 'unknown';
  if (rows > 0) kind = 'list';
  else if (has(/^end poll$/i) || has(/^end quiz$/i)) kind = 'running';
  else if (has(/^share result/i)) kind = 'ended';
  else if (has(/^submit$/i) && lines.some(l => /\\d+\\s+of\\s+\\d+\\s+answered/i.test(l))) kind = 'voter';
  return {kind, title};
}"""


async def _polls_panel_state(page) -> tuple[str, str]:
    """(kind, title) - see _POLL_PANEL_STATE_JS. ("closed", "") when the panel is not on screen, ("unknown", "")
    when it is open but none of the known views; never raises."""
    try:
        got = await page.evaluate(_POLL_PANEL_STATE_JS)
    except Exception:
        return "unknown", ""
    if not got:
        return "closed", ""
    return got.get("kind", "unknown"), (got.get("title") or "").strip()


async def _polls_back_to_list(page):
    """From a running/ended poll's own view back to the list of polls ('< Back')."""
    back = page.get_by_role("button", name=re.compile(r"^\s*<?\s*back\s*$", re.IGNORECASE)).filter(visible=True)
    if await back.count() == 0:
        back = page.get_by_text(re.compile(r"^\s*<\s*Back\s*$")).filter(visible=True)
    if await back.count() == 0:
        raise RuntimeError("the Polls panel is showing a poll's own view and its '< Back' button was not found")
    await _hover_click(page, back.first)
    for _ in range(16):                            # up to 4 s for the list to come back
        await asyncio.sleep(0.25)
        if (await _polls_panel_state(page))[0] == "list":
            return
    raise RuntimeError("clicked '< Back' in the Polls panel but the list of polls did not come back")


async def _poll_row_container(row):
    """The whole row of this poll: the largest ancestor of its title that still holds only that one poll title."""
    best = None
    for levels in range(1, 10):
        try:
            cont = row.locator(f"xpath=ancestor::*[{levels}]")
            n = await cont.locator(".poll-list-item__topic-name").count()
        except Exception:
            continue
        if n == 1:
            best = cont
        elif n > 1:
            break
    return best


async def _poll_row_results_button(row):
    """The row's 'View Results' button when the poll already ran (its row then reads 'Ended' and has no Launch
    button), else None. The label renders with the title, the button a moment later, so once the row says
    'Ended' it is given up to 3 s to show."""
    cont = await _poll_row_container(row)
    if cont is None:
        return None
    # The row's details ("Ended", "Poll", "5 questions") can render a moment after its title: wait for the
    # question count before judging, or an ended poll is mistaken for one that was simply never launched.
    text = ""
    try:
        for _ in range(10):
            text = await cont.inner_text(timeout=2000)
            if re.search(r"\d+\s*questions?", text, re.IGNORECASE):
                break
            await asyncio.sleep(0.2)
    except Exception:
        return None
    if not re.search(r"\bEnded\b", text):
        return None
    for _ in range(12):
        btn = cont.get_by_role("button", name=re.compile(r"view results", re.IGNORECASE)).filter(visible=True)
        if await btn.count() > 0:
            return btn.first
        await asyncio.sleep(0.25)
    return None


async def _relaunch_from_results(page):
    """From a finished poll's results view: options menu -> 'Re-launch Poll' (a poll that already ran has no
    Launch button in the list, only 'View Results'; this menu is where Zoom keeps the way to run it again)."""
    opt = page.locator(".poll-footer-right__option-button").filter(visible=True)
    if await opt.count() == 0:
        raise RuntimeError("the poll's results view has no options button, so it cannot be re-launched")
    await _hover_click(page, opt.first)
    item = page.get_by_text(re.compile(r"^\s*Re-?launch Poll\s*$", re.IGNORECASE)).filter(visible=True)
    for _ in range(8):
        if await item.count() > 0:
            break
        await asyncio.sleep(0.25)
    if await item.count() == 0:
        raise RuntimeError("'Re-launch Poll' was not in the results view's options menu")
    await _bbox_settled(item.first)
    await _hover_click(page, item.first)
    if not await _wait_poll_started(page, 9.0):
        raise RuntimeError("clicked 'Re-launch Poll' but the poll never started - " + await _polls_debug(page))


async def _do_launch_poll_once(page, poll_name: str, is_prism: bool = False, on_quiz=None,
                               allow_relaunch: bool = True) -> str:
    """Single attempt: Participants → More → Polls → <poll_name> →
    Launch. Raises on failure so the caller (Engine._launch_poll_task)
    can retry / mark as Failed. Returns "poll", or "quiz" when the meeting had no Poll
    with that name but exactly one Quiz did and that was launched instead (on_quiz() is
    called just before it is, so the caller can log the warning).

    Also returns, without launching anything, when the panel shows that there is nothing to launch:
    "already_running" (this poll is already running - someone started it, or an earlier attempt did),
    "already_running_not_host" (same, but seen as the voter form: this account is not the host) and
    "already_ended" (this poll already ran and ended, and `allow_relaunch` is False - Auto-Pilot must
    not put the same poll to the learners twice). Another poll running raises PollNotAvailable."""
    await _open_polls_panel(page)   # raises a specific RuntimeError on failure

    pkind, ptitle = await _polls_panel_state(page)
    same = bool(ptitle) and ptitle.casefold() == poll_name.casefold()
    if pkind == "voter":
        if same:
            return "already_running_not_host"
        raise PollNotAvailable(
            f"Another poll ('{ptitle or 'unknown'}') is open in this meeting and this account is not the host, so it "
            f"cannot launch '{poll_name}'.", "Failed: not host")
    if pkind == "running":
        if same:
            return "already_running"
        raise PollNotAvailable(
            f"Another poll ('{ptitle or 'unknown'}') is running in this meeting - it has to be ended before "
            f"'{poll_name}' can be launched.", "Failed: other poll running")
    if pkind == "ended":
        if same:
            if not allow_relaunch:
                return "already_ended"
            await _relaunch_from_results(page)
            return "poll"
        await _polls_back_to_list(page)

    row = await _find_poll_row(page, poll_name, is_prism=is_prism)
    kind = "poll"
    if row is None:
        polls, quizzes = await _poll_and_quiz_titles(page)
        same_name_quizzes = [q for q in quizzes if q.casefold() == poll_name.casefold()]
        if len(same_name_quizzes) == 1:
            row = await _find_quiz_row(page, poll_name)
            if row is not None:
                kind = "quiz"
                if on_quiz:
                    on_quiz()
    if row is None:
        listing = (f"Polls in this meeting: {polls if polls else 'none'}"
                   + (f"; Quizzes: {quizzes}" if quizzes else ""))
        if poll_name.casefold() in {q.casefold() for q in quizzes}:
            # Seen 2026-10-12: 'End Session Poll' was a Quiz in a real meeting, and
            # "was not found in the list" sent people looking for a missing poll.
            raise PollNotAvailable(
                f"'{poll_name}' exists in this meeting only as a Quiz, and Command Center "
                f"launches Polls only. {listing}. Pick one of the Polls in this row's "
                f"Poll Select dropdown, or recreate '{poll_name}' as a Poll.", "Failed: is a quiz")
        raise PollNotAvailable(
            f"There is no Poll named '{poll_name}' in this meeting. {listing}. "
            f"Pick one of those in this row's Poll Select dropdown if one fits.", "Failed: not found")

    # A poll that already ran shows "Ended" and a "View Results" button in the list - and no Launch button.
    results_btn = await _poll_row_results_button(row)
    if results_btn is not None:
        if not allow_relaunch:
            return "already_ended"
        await _hover_click(page, results_btn)
        for _ in range(16):
            await asyncio.sleep(0.25)
            if (await _polls_panel_state(page))[0] == "ended":
                break
        await _relaunch_from_results(page)
        return kind

    await _click_launch_on_row(page, row)  # raises on failure/ambiguity

    # Verify it actually started: after Launch the panel turns into a poll
    # view that says "Polling in progress" with an [End Poll] button
    # (observed live 2026-10-12; for a moment before that it reads "Polling
    # Closed"). This used to be a blind 2 s sleep, so a lost click was
    # reported as success.
    if await _wait_poll_started(page, 9.0):
        return kind
    # Nothing started. If the list is still on screen the click was lost —
    # click Launch once more; if not, the panel is in some other state.
    row2 = (await _find_poll_row(page, poll_name, is_prism=is_prism) if kind == "poll"
            else await _find_quiz_row(page, poll_name))
    try:
        still_listed = row2 is not None and await row2.is_visible()
    except Exception:
        still_listed = False
    if still_listed:
        await _click_launch_on_row(page, row2)
        if await _wait_poll_started(page, 9.0):
            return kind
    what = "poll" if kind == "poll" else "quiz"
    raise RuntimeError(f"Clicked Launch for '{poll_name}' but the {what} never started "
                       f"(no 'Polling in progress' / 'End {what.title()}' appeared) — " + await _polls_debug(page))


async def _poll_and_quiz_titles(page):
    """(poll titles, quiz titles) currently listed in the open Polls/Quizzes panel."""
    try:
        rows = await page.evaluate("""() => Array.from(document.querySelectorAll('.poll-list-item')).map(r => ({
            n: ((r.querySelector('.poll-list-item__topic-name') || {}).innerText || '').trim(),
            d: ((r.querySelector('.poll-list-item__detail') || {}).innerText || '').trim()}))""")
    except Exception:
        return [], []
    polls = [r["n"] for r in rows if r["n"] and re.match(r"^\s*Poll\b", r["d"], re.IGNORECASE)]
    quizzes = [r["n"] for r in rows if r["n"] and re.match(r"^\s*Quiz\b", r["d"], re.IGNORECASE)]
    return polls, quizzes


async def _poll_started(page) -> bool:
    # The Quiz wording below is a best guess (Zoom's Poll view was observed live; a running
    # Quiz has not been) - see the 2.6.0 notes. A wrong guess fails safe: "never started".
    for sel in ("button:has-text('End Poll')", "text=/Polling in progress/i",
                "button:has-text('End Quiz')", "text=/Quiz(zing)? in progress/i"):
        try:
            if await page.locator(sel).filter(visible=True).count() > 0:
                return True
        except Exception:
            continue
    return False


async def _wait_poll_started(page, timeout: float) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if await _poll_started(page):
            return True
        await asyncio.sleep(0.4)
    return False
