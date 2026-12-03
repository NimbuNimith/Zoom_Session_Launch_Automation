"""
chat_watch.py
--------------
"Moderator call-out" awareness: while a session is live, Command Center reads the Zoom chat panel of
every session it opened and tells the moderator the moment someone calls them out - by typing the word
"moderator", or by tagging the account the session was launched with (the one Zoom labels "(Me)").

This module is the LOGIC only (no Qt, no Playwright), so it is testable on its own:
  * match_callout()  - does one chat message call the moderator out, and why;
  * ChatWatchState   - per session: which messages were already seen, what the account's own name is,
                       the first-read baseline, and a flood guard;
  * PAGE_READ_JS     - the script Engine runs inside the Zoom page to read the chat panel;
  * format_*()       - the one-line texts for the Event Log, the pop-up and Google Chat.
The page reading and the alert plumbing live in engine.py and main_window.py.

WHAT IT KEEPS (privacy)
  Only a message that CALLS THE MODERATOR OUT is ever shown, logged or posted (sender + a short
  snippet). Every other message is looked at in memory and forgotten; the "already seen" list holds
  short hashes, never text. Nothing is written to disk except the optional DOM outline described below
  (class names and text LENGTHS only, no message text).

WHAT IT DOES NOT DO
  * Messages already in the chat when the app first looks at a session (the baseline) never alert:
    they are history, not a call-out happening now.
  * Private/direct messages are only seen if Zoom shows them in the same panel; this reads what the
    moderator's own browser window shows, nothing more.
  * The Zoom web page's markup is not something we control. If its chat panel can't be recognised the
    reader says so once in the Event Log and writes an outline of the panel's structure (no text) next to
    the logs, so the page-reading script can be adjusted without guessing.
"""

import hashlib
import re
import time

# ── What counts as a call-out ───────────────────────────────────────────
_MODERATOR = re.compile(r"\bmoderators?\b", re.IGNORECASE)
_AT_UPGRAD = re.compile(r"@\s*upgrad\b", re.IGNORECASE)       # "@upgrad ..." tags (the launch accounts are named "upgrad ...")

SNIPPET_LENGTH = 160
SEEN_LIMIT = 2000               # remembered message hashes per session
BASELINE_READS = 2              # panel reads that only record what is already there (see new_messages)
FLOOD_WINDOW = 60.0             # seconds
FLOOD_MAX_ALERTS = 6            # call-outs per session per window; the rest are counted, not shown


def _norm(s: str) -> str:
    return " ".join((s or "").split()).strip().lower()


def clean_name(name: str) -> str:
    """'upgrad zoom128 (Host, me)' -> 'upgrad zoom128'."""
    return " ".join(re.sub(r"\s*\([^)]*\)\s*$", "", name or "").split()).strip()


def is_self_sender(sender: str, me_names) -> bool:
    """Zoom labels the account's own messages 'Me' (or with its own name): those never alert."""
    s = _norm(clean_name(sender))
    if not s:
        return False
    if s in ("me", "you"):
        return True
    return any(s == _norm(n) for n in me_names if n)


def match_callout(text: str, sender: str = "", me_names=()):
    """None when the message is not a call-out; otherwise a short reason ('said "moderator"',
    'tagged upgrad zoom128')."""
    if not text or not text.strip():
        return None
    if is_self_sender(sender, me_names):
        return None
    me = [clean_name(n) for n in me_names if clean_name(n)]
    low = _norm(text)
    for name in me:
        n = _norm(name)
        # the account's own display name, as a whole phrase ("@upgrad zoom128 please unmute")
        if n and re.search(r"(?<![a-z0-9])" + re.escape(n) + r"(?![a-z0-9])", low):
            return f"tagged {name}"
    if _MODERATOR.search(text):
        return 'said "moderator"'
    if _AT_UPGRAD.search(text):
        return "tagged @upgrad"
    return None


def snippet(text: str, limit: int = SNIPPET_LENGTH) -> str:
    t = " ".join((text or "").split())
    return t if len(t) <= limit else t[: limit - 1] + "…"


def _hash(sender: str, text: str, ordinal: int) -> str:
    return hashlib.sha1(f"{sender}\x1f{text}\x1f{ordinal}".encode("utf-8", "replace")).hexdigest()[:16]


class ChatWatchState:
    """Everything remembered about ONE session's chat (kept in Engine, keyed by the session's join_url)."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self.baselined = False          # True after the first BASELINE_READS successful reads of the panel
        self.baseline_reads = 0
        self.seen = {}                  # hash -> True (insertion ordered; capped)
        self.me_names = []              # the launch account's display name(s), once Zoom shows them
        self.me_tries = 0
        self.empty_reads = 0            # consecutive reads where the panel was open but no message was recognised
        self.probe_written = False
        self.unrecognised_logged = False
        self.opened_logged = False
        self.open_clicks = 0            # times the Chat button was clicked to open the panel
        self.last_open_click = -1e9
        self.unrecognised_reads = 0     # consecutive reads where the panel was not found / only its text lines were usable
        self._alert_times = []
        self.suppressed = 0

    # ── new messages ─────────────────────────────────────────────────
    def new_messages(self, messages):
        """messages: [{'sender', 'text'}] in panel order. Returns only the ones not seen before, as
        [(sender, text)]. The first BASELINE_READS calls are the baseline: everything on screen is marked seen
        and nothing is returned (history is not a call-out). Two reads, not one, because Zoom fills a freshly
        opened chat with its history a moment AFTER the panel appears (seen live: 0 rows, then the 4 earlier
        messages ~2 s later) - a single read could baseline an empty list and then report all that history
        as new call-outs."""
        counts = {}
        fresh = []
        for m in messages:
            sender, text = m.get("sender", "") or "", m.get("text", "") or ""
            mid = m.get("id", "") or ""
            if mid:
                # Zoom's own unique id for the message: stays the same however the visible window of rows shifts
                h = hashlib.sha1(("id\x1f" + mid).encode("utf-8", "replace")).hexdigest()[:16]
            else:
                key = (sender, text)
                k = counts.get(key, 0)
                counts[key] = k + 1
                h = _hash(sender, text, k)
            if h in self.seen:
                continue
            self.seen[h] = True
            fresh.append((sender, text))
        while len(self.seen) > SEEN_LIMIT:
            self.seen.pop(next(iter(self.seen)))
        if not self.baselined:
            self.baseline_reads += 1
            if self.baseline_reads >= BASELINE_READS:
                self.baselined = True
            return []
        return fresh

    # ── flood guard ──────────────────────────────────────────────────
    def allow_alert(self) -> bool:
        """At most FLOOD_MAX_ALERTS per FLOOD_WINDOW for this session; the rest only increase `suppressed`."""
        now = self._clock()
        self._alert_times = [t for t in self._alert_times if now - t < FLOOD_WINDOW]
        if len(self._alert_times) >= FLOOD_MAX_ALERTS:
            self.suppressed += 1
            return False
        self._alert_times.append(now)
        return True

    def take_suppressed(self) -> int:
        n, self.suppressed = self.suppressed, 0
        return n


# ── Texts ───────────────────────────────────────────────────────────────
def format_alert(session_label: str, sender: str, text: str, reason: str) -> str:
    who = clean_name(sender) or "Someone"
    return f"{session_label} — {who} ({reason}): “{snippet(text)}”"


def format_chat_line(session_label: str, sender: str, text: str, reason: str) -> str:
    """The Google Chat text (shared room and personal room)."""
    return "📣 CALL-OUT — " + format_alert(session_label, sender, text, reason)


# ── Keep the chat scrolled to its newest message ─────────────────────────
# Zoom's chat list only draws the rows that are in view. When the list is scrolled up (a person scrolled, or a
# window too short to show it all), a message that arrives below the visible part is NOT in the page, so a
# read cannot see it until someone scrolls down (found in the first live test). Before every read this scrolls
# the chat list's scrolling element to its end. Returns True if it moved anything. It only ever touches the
# chat list's own scroll position.
SCROLL_CHAT_JS = r"""
() => {
  const list = document.querySelector('.chat-container__chat-list');
  if (!list) return false;
  let moved = false;
  for (const e of [list, ...list.querySelectorAll('*')]) {
    if (!/(auto|scroll)/.test(getComputedStyle(e).overflowY)) continue;
    if (e.scrollHeight <= e.clientHeight + 4) continue;
    if (e.scrollTop + e.clientHeight < e.scrollHeight - 4) { e.scrollTop = e.scrollHeight; moved = true; }
  }
  return moved;
}
"""

# ── The script that runs INSIDE the Zoom meeting page ────────────────────
# Returns {panel: bool, messages: [{sender, text}], me: [names], stats: {...}, outline: str|None}.
#
# Zoom's web client marks chat rows with classes like chat-item__sender / chat-message__text-content. Those
# names are not a contract, so the reader works in layers and says which one it used (stats.layer):
#   1. 'classes' - walk the page in order; a node whose class contains "sender" sets the current sender, a
#      node whose class looks like message text emits a message. (Consecutive messages from one person
#      share one sender header, hence "current sender".)
#   2. 'panel-lines' - if layer 1 finds nothing but a chat panel is open (a message box exists), take the
#      panel's visible text lines. No sender is known then ("?"), but a call-out is still caught.
# The panel counts as open when a message box (textarea / contenteditable whose placeholder or label says
# "message") is on screen. `outline` is only filled when asked for (probe=true): the structure of the panel
# with class names and text LENGTHS, never text.
PAGE_READ_JS = r"""
(probe) => {
  const vis = e => { const r = e.getBoundingClientRect(); const s = getComputedStyle(e);
                     return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const cls = e => (e.getAttribute && (e.getAttribute('class') || '')) || '';
  const all = Array.from(document.querySelectorAll('*'));
  // own display name: Zoom's participants row keeps the name and "(Host, me)" in two separate elements
  // (checked on a live web-client meeting, Dec 2026), so read them from the row, then fall back to text lines.
  const me = [];
  const addMe = n => { n = (n || '').trim(); if (n && !me.includes(n) && me.length < 3) me.push(n); };
  for (const sec of document.querySelectorAll('.participants-item__name-section')) {
    const lab = sec.querySelector('.participants-item__name-label');
    if (lab && /\bme\)/i.test(lab.textContent || '')) {
      const nm = sec.querySelector('.participants-item__display-name');
      if (nm) addMe(nm.textContent);
    }
  }
  for (const el of document.querySelectorAll('[id^="participants-list-"][aria-label]')) {
    const m = (el.getAttribute('aria-label') || '').match(/^(.{1,80}?)\s*\((?:[^)]*,\s*)?me\)/i);
    if (m) addMe(m[1]);
  }
  for (const line of (document.body.innerText || '').split('\n')) {
    const t = line.trim();
    const m = t.match(/^(.{1,80}?)\s*\((?:[^)]*,\s*)?me\)$/i);
    if (m && m[1]) addMe(m[1]);
    if (me.length >= 3) break;
  }
  const messages = [];
  let layer = 'classes';
  // layer 0 'zoom-dom': Zoom's own chat markup. The chat is either DOCKED on the right (wide windows) or a
  // FLOATING window (narrow ones); both hold a .chat-container with a .chat-container__chat-list inside.
  // Every message row carries aria-label "<sender> to <everyone|name>, <time>, <text>", so the sender is
  // known even for the 2nd, 3rd... message of one person (which have no name header of their own).
  const zRoot = Array.from(document.querySelectorAll('.chat-container')).find(vis) || null;
  const zList = zRoot ? zRoot.querySelector('.chat-container__chat-list') : null;
  let zoomDom = false;
  let mode = '';
  if (zList) {
    zoomDom = true;
    layer = 'zoom-dom';
    mode = zRoot.closest('.common-window') ? 'floating' : 'docked';
    const ariaRe = /^(.+?) to (.+?), (\d{1,2}:\d{2}(?:\s?[AP]M)?), ([\s\S]*)$/i;
    let cur = '';
    for (const item of zList.querySelectorAll('.chat-item-container')) {
      const hdr = item.querySelector('.chat-item__sender');
      if (hdr) cur = ((hdr.getAttribute('title') || hdr.textContent || '').trim()) || cur;
      for (const row of item.querySelectorAll('.new-chat-message__container')) {
        const aria = row.getAttribute('aria-label') || '';
        const pa = aria.match(ariaRe);
        const tb = row.querySelector('.new-chat-message__text-content') || row;
        const ed = tb.querySelector('[class*="_rtfEditor"]') || tb;
        let text = (ed.innerText || ed.textContent || '').trim();
        if (!text && pa) text = pa[4].trim();
        const sender = (cur && aria.startsWith(cur + ' to ')) ? cur : ((pa && pa[1].trim()) || cur);
        // Zoom gives every message text box a unique id ("5-{guid}"): a stable key even when the list only
        // draws the rows in view and the rows around it change.
        if (text) messages.push({sender, text, id: ((tb.id || '').match(/\{[0-9a-f-]{36}\}/i) || [''])[0]});
      }
    }
  }
  // is a chat message box on screen? (older / unknown markup)
  const boxes = Array.from(document.querySelectorAll('textarea, [contenteditable="true"], [role="textbox"], input[type="text"]'))
    .filter(e => vis(e) && /message|chat/i.test((e.getAttribute('placeholder') || '') + ' ' + (e.getAttribute('aria-label') || '') + ' ' + (e.getAttribute('data-placeholder') || '') + ' ' + cls(e)));
  const panelOpen = zoomDom || boxes.length > 0;
  const senderRe = /(^|[\s_-])(sender|chat-item__sender|user-name|username)([\s_-]|$)/i;
  const textRe = /chat-message__text-content|chat-message__text-box|message-text|chat-msg-text|message__content|chat-item__text/i;
  let sender = '';
  if (!zoomDom) for (const e of all) {
    const c = cls(e);
    if (!c) continue;
    if (/chat/i.test(c) && senderRe.test(c) && e.children.length === 0 && vis(e)) {
      sender = (e.innerText || e.textContent || '').trim() || sender;
    } else if (textRe.test(c) && vis(e)) {
      // the innermost node that carries the text (avoid a wrapper and its child both reporting it)
      if (Array.from(e.children).some(ch => textRe.test(cls(ch)))) continue;
      const text = (e.innerText || e.textContent || '').trim();
      if (text) messages.push({sender, text});
    }
  }
  let panelRoot = zoomDom ? zRoot : null;
  if (!panelRoot && boxes.length) {
    let p = boxes[0];
    for (let i = 0; i < 8 && p.parentElement; i++) {
      p = p.parentElement;
      if (/chat/i.test(cls(p)) || /chat/i.test(p.getAttribute('aria-label') || '')) { panelRoot = p; if (i > 1) break; }
    }
  }
  if (!zoomDom && !messages.length && panelOpen) {
    layer = 'panel-lines';
    const root = panelRoot || document.body;
    const lines = (root.innerText || '').split('\n').map(s => s.trim()).filter(s => s.length > 0);
    for (const l of lines) messages.push({sender: '?', text: l});
  }
  let outline = null;
  if (probe) {
    const out = [];
    const walk = (e, d) => {
      if (d > 6 || out.length > 220) return;
      const own = Array.from(e.childNodes).filter(n => n.nodeType === 3).map(n => n.textContent.trim()).join('').length;
      out.push('  '.repeat(d) + e.tagName.toLowerCase() + (cls(e) ? '.' + cls(e).trim().split(/\s+/).slice(0, 4).join('.') : '') +
               (e.getAttribute('aria-label') ? ' [aria=' + e.getAttribute('aria-label').slice(0, 30) + ']' : '') +
               (own ? ' (text:' + own + ')' : ''));
      for (const ch of e.children) walk(ch, d + 1);
    };
    walk(panelRoot || boxes[0] || document.body, 0);
    outline = out.join('\n');
  }
  return {panel: panelOpen, messages, me, stats: {layer, mode, nodes: all.length, boxes: boxes.length, found: messages.length}, outline};
}
"""
