"""
models.py
----------
SessionModel: same fields as the Tkinter version's SessionModel — ported
1:1, this is business logic and has nothing to do with which UI framework
is drawing it.

SessionTableModel: replaces the Tkinter version's raw Treeview + hand-
maintained `vals[n]` tuples. Columns are named fields on a real
QAbstractTableModel, and updates go through `set_fields(url, **kwargs)`,
which emits `dataChanged` for exactly the cells that changed — no more
"which index is Retry again?" bugs, and no full-grid repaint on every
heartbeat tick (the actual mechanism behind the "grid refresh under 1
second at 100+ sessions" NFR).
"""

import re
import time as _time
from datetime import datetime, timedelta
from dataclasses import dataclass, field
from typing import Optional, Any

from PySide6.QtCore import Qt, QAbstractTableModel, QModelIndex, QPersistentModelIndex

import theme
from theme import DOT_COLOR_ROLE, CALLOUT_ROLE, ACTIONS_ROLE, font_mono


@dataclass
class SessionModel:
    session_type: str            # "ZOOM" | "PRISM"
    join_url: str
    program_name: str = ""
    session_name: str = ""
    moderator_name: str = ""
    start_time: str = ""
    end_time: str = ""
    meeting_code: str = ""
    host_email: str = ""
    host_password: str = ""
    status: str = "Pending"
    action: str = "▶ Launch"
    retry: str = ""
    page: Any = None

    # participant data — filled in by the heartbeat
    host_name: str = ""
    cohost_names: list = field(default_factory=list)
    participant_count: int = 0
    launched_at: str = ""

    # Prism status-push
    prism_type: str = ""                    # session | workshop-session | session-group-session
    prism_session_id: str = ""
    prism_session_group_id: str = ""
    prism_status_pushed: bool = False
    prism_sync: str = ""                    # display text for the Prism Sync column

    # Poll launch (Participants → More → Polls → <poll> → Launch)
    poll_status: str = ""                   # display text for the Poll column
    poll_action: str = ""                   # "Launch Poll" when clickable, "" / "..." otherwise
    poll_launching: bool = False            # in-flight guard — prevents overlapping launches
    poll_auto_triggered: bool = False       # one-shot guard for the Auto-Pilot near-End-Time trigger
    available_polls: list = field(default_factory=list)   # Poll-type titles found at the LIVE transition; empty = scan not run / failed
    selected_poll: str = ""                 # "" = use the default poll; else the row's chosen poll title
    ending: bool = False                    # End Session in progress: the app itself is about to close the window
    reclaim_host_pending: bool = False      # set when the window was closed by hand: the relaunch may join as co-host

    # Moderator call-out (chat_watch.py): the row is highlighted until the moderator goes to the session or clears it
    callout_pending: bool = False
    callout_sender: str = ""
    callout_at: float = 0.0                 # time.time() of the latest call-out

    def is_zoom(self) -> bool:  return self.session_type == "ZOOM"
    def is_prism(self) -> bool: return self.session_type == "PRISM"

    def zoom_meeting_id(self) -> Optional[str]:
        m = re.search(r"/j/(\d+)|/s/(\d+)|/wc/(\d+)|/w/(\d+)", self.join_url)
        return next((g for g in m.groups() if g), None) if m else None

    def lock_key(self) -> str:
        return self.zoom_meeting_id() or self.join_url

    def prism_push_ids(self) -> dict:
        if self.prism_type == "session-group-session":
            return {
                "session_group_id":         self.prism_session_group_id,
                "session_group_session_id": self.prism_session_id,
            }
        return {"session_id": self.prism_session_id}

    def display_session_id(self) -> str:
        return self.prism_session_id if self.is_prism() else (self.zoom_meeting_id() or "")


# Column definitions: (key, header). `key` is either a SessionModel attr
# name or a small derived-value function looked up in _DERIVED below.
COLUMNS = [
    ("session_type",   "Type"),
    ("program_name",   "Program"),
    ("session_name",   "Topic / Name"),
    ("moderator_name", "Moderator"),
    ("time",           "Time"),
    ("host_name",      "Host"),
    ("cohosts",        "Co-Host(s)"),
    ("participant_count", "Attendees"),
    ("launched_at",    "Launched"),
    ("status",         "Status"),
    ("actions",        "Actions"),          # circular buttons: launch / end / retry / poll / go to session
    ("poll_status",    "Poll"),
    ("poll_select",    "Poll Select"),
    ("prism_sync",     "Prism Sync"),
    # Detail columns: hidden by default (the toolbar's columns button shows them) to keep the table narrow.
    ("start_time",     "Start Time"),
    ("end_time",       "End Time"),
    ("prism_type",     "Prism Type"),
    ("session_id",     "Session ID"),
    ("meeting_code",   "Meeting Code"),
]
EXTRA_COLUMNS = ("start_time", "end_time", "prism_type", "session_id", "meeting_code")
COL_INDEX = {key: i for i, (key, _) in enumerate(COLUMNS)}

_MONO_COLS = {"start_time", "end_time", "time", "launched_at", "session_id", "meeting_code"}


def _parse_clock(raw: str):
    """A start/end value (ISO with or without Z / offset, or '9:30 AM' / '09:30') as a local datetime, or None.
    Same reading as the auto-pilot's: a value with Z or an offset is UTC and is shown in this PC's time zone."""
    raw = str(raw or "").strip()
    if not raw:
        return None
    is_utc = raw.endswith("Z") or bool(re.search(r"[+-]\d{2}:\d{2}$", raw))
    iso = re.sub(r"(Z|[+-]\d{2}:\d{2})$", "", re.sub(r"\.\d+", "", raw))
    dt = None
    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            dt = datetime.strptime(iso, fmt)
            break
        except ValueError:
            continue
    if dt is None:
        t = raw.lower()
        t = re.sub(r"(\d)(am|pm)", r"\1 \2", t)
        for fmt in ("%I:%M %p", "%H:%M:%S", "%H:%M"):
            try:
                dt = datetime.strptime(t, fmt)
                break
            except ValueError:
                continue
    if dt is None:
        return None
    if is_utc:
        offset = -(_time.altzone if _time.daylight and _time.localtime().tm_isdst > 0 else _time.timezone)
        dt = dt + timedelta(seconds=offset)
    return dt


def format_time_range(start: str, end: str) -> str:
    """'09:30 - 11:00' for the merged Time column (the raw text if a value can't be read)."""
    a, b = _parse_clock(start), _parse_clock(end)
    fa = a.strftime("%H:%M") if a else str(start or "").strip()
    fb = b.strftime("%H:%M") if b else str(end or "").strip()
    if fa and fb:
        return f"{fa} \u2013 {fb}"
    return fa or fb


def _window_open(page) -> bool:
    if page is None:
        return False
    try:
        return not page.is_closed()
    except Exception:
        return True


def row_actions(m: "SessionModel") -> list:
    """The circular buttons a row shows, left to right: its main action, retry, poll, and go-to-session.
    Each is {"id", "icon", "tip", "tone"}; the tip (the old text label) shows on hover."""
    out = []
    action = m.action or ""
    if "Relaunch" in action:
        out.append({"id": "action", "icon": "refresh", "tip": "Relaunch - the session window was closed", "tone": "primary"})
    elif "Launch" in action:
        out.append({"id": "action", "icon": "play", "tip": "Launch session", "tone": "primary"})
    elif "End" in action:
        out.append({"id": "action", "icon": "stop", "tip": "End session", "tone": "danger"})
    elif "JOIN" in action:
        out.append({"id": "action", "icon": "join", "tip": "Join as guest", "tone": "primary"})
    if "RETRY" in (m.retry or ""):
        out.append({"id": "retry", "icon": "retry", "tip": "Retry", "tone": "warn"})
    if "Launch Poll" in (m.poll_action or ""):
        out.append({"id": "poll", "icon": "poll", "tip": "Launch poll: " + (m.selected_poll or "default poll"), "tone": "primary"})
    if _window_open(m.page):
        if m.callout_pending:
            out.append({"id": "jump", "icon": "jump", "tip": "Someone called the moderator here - go to this session's window", "tone": "alert"})
        else:
            out.append({"id": "jump", "icon": "jump", "tip": "Go to this session's window", "tone": ""})
    return out


def _derived(model: SessionModel, key: str):
    if key == "cohosts":
        return ", ".join(model.cohost_names)
    if key == "session_id":
        return model.display_session_id()
    if key == "poll_select":
        return model.selected_poll or "Default"
    if key == "time":
        return format_time_range(model.start_time, model.end_time)
    if key == "actions":
        return ""                                    # painted as circular buttons (ACTIONS_ROLE)
    return getattr(model, key, "")


def _dot_color_for(model: SessionModel, key: str):
    """Returns a QColor for the tally-dot delegate, or None for plain text."""
    if key == "status":
        s = model.status
        if "LIVE" in s: return theme.QC_RED
        if any(x in s for x in ("⚠️", "❌", "Failed", "Full", "Error")): return theme.QC_RED
        if "Waiting" in s: return theme.QC_AMBER
        if "Ended" in s: return theme.QC_MUTED
        return None
    if key == "prism_sync":
        if model.prism_sync.startswith("✅"): return theme.QC_GREEN
        if model.prism_sync.startswith("❌"): return theme.QC_RED
        return None
    if key == "poll_status":
        s = model.poll_status
        if "Live" in s: return theme.QC_GREEN
        if "Failed" in s: return theme.QC_RED
        if "Launching" in s: return theme.QC_AMBER
        return None
    if key == "session_type":
        return theme.QC_RED if model.session_type == "ZOOM" else theme.QC_AMBER
    return None


class SessionTableModel(QAbstractTableModel):
    """Single source of truth for every session row. This replaces the
    module-level `session_store` dict + hand-synced Treeview values from
    the Tkinter version — the model IS the store."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._urls: list[str] = []
        self._rows: dict[str, SessionModel] = {}
        self._mono_font = font_mono(9)

    # ── Qt model protocol ────────────────────────────────────────────
    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self._urls)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(COLUMNS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            # Uppercased here, not via QSS text-transform — that CSS
            # property's support is inconsistent enough across Qt
            # versions/platforms that it's safer to guarantee the case
            # at the data layer than to trust the stylesheet for it.
            return COLUMNS[section][1].upper()
        return None

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        model = self._rows[self._urls[index.row()]]
        key = COLUMNS[index.column()][0]

        if role == Qt.DisplayRole:
            return str(_derived(model, key))
        if role == DOT_COLOR_ROLE:
            return _dot_color_for(model, key)
        if role == CALLOUT_ROLE:
            return model.callout_pending
        if role == ACTIONS_ROLE:
            return row_actions(model) if key == "actions" else None
        if role == Qt.FontRole and key in _MONO_COLS:
            return self._mono_font
        if role == Qt.TextAlignmentRole and key in ("participant_count", "start_time", "end_time", "time", "launched_at"):
            return Qt.AlignCenter
        return None

    # ── Store operations ─────────────────────────────────────────────
    def get(self, url: str) -> Optional[SessionModel]:
        return self._rows.get(url)

    def all_models(self):
        return list(self._rows.values())

    def add_session(self, model: SessionModel) -> bool:
        if model.join_url in self._rows:
            return False
        row = len(self._urls)
        self.beginInsertRows(QModelIndex(), row, row)
        self._urls.append(model.join_url)
        self._rows[model.join_url] = model
        self.endInsertRows()
        return True

    def rekey(self, old_url: str, new_url: str) -> bool:
        """Swap a row's identity key. Used when a placeholder key (a
        Prism row registered before its real link exists — see
        PRISM_PENDING_PREFIX in main_window.py) is replaced by the real
        join_url once fetched. Every other piece of state on the row
        (status, retry, page, everything) carries over untouched —
        only the dict key and model.join_url change.

        Returns False (and changes nothing) if new_url is already taken
        by a different row, so a bad fetch can't silently clobber an
        existing session."""
        if old_url not in self._rows or old_url == new_url:
            return old_url == new_url
        if new_url in self._rows:
            return False
        row = self._urls.index(old_url)
        model = self._rows.pop(old_url)
        model.join_url = new_url
        self._rows[new_url] = model
        self._urls[row] = new_url
        left = self.index(row, 0)
        right = self.index(row, self.columnCount() - 1)
        self.dataChanged.emit(left, right)
        return True

    def clear_all(self):
        self.beginResetModel()
        self._urls.clear()
        self._rows.clear()
        self.endResetModel()

    def set_fields(self, url: str, **kwargs):
        """Update one or more attributes on a row's SessionModel and emit
        dataChanged for exactly the affected columns — not the whole grid.

        If `status` changes and `retry` isn't explicitly given, the Retry
        button is auto-derived from the status text (same rule the old
        Tkinter update_status used) — a single source of truth, so no
        launch/failure call site can forget to show the Retry button."""
        if url not in self._rows:
            return
        if "status" in kwargs and "retry" not in kwargs:
            s = kwargs["status"]
            kwargs["retry"] = "↺ RETRY" if any(
                x in s for x in ("⚠️", "❌", "Failed", "Full", "Error")) else ""

        row = self._urls.index(url)
        model = self._rows[url]
        # A finished session has nothing left to jump to: its call-out highlight goes with it.
        if "status" in kwargs and ("Ended" in str(kwargs["status"]) or "Closed" in str(kwargs["status"])) and model.callout_pending and "callout_pending" not in kwargs:
            kwargs["callout_pending"] = False
        cols_touched = set()
        actions_col = COL_INDEX["actions"]
        for k, v in kwargs.items():
            setattr(model, k, v)
            if k == "cohost_names":
                cols_touched.add(COL_INDEX["cohosts"])
            elif k in ("available_polls", "selected_poll"):
                cols_touched.update((COL_INDEX["poll_select"], actions_col))
            elif k in ("action", "retry", "poll_action", "page", "status"):
                cols_touched.add(actions_col)
                if k in COL_INDEX:
                    cols_touched.add(COL_INDEX[k])
            elif k in ("start_time", "end_time"):
                cols_touched.update((COL_INDEX[k], COL_INDEX["time"]))
            elif k == "callout_pending":
                cols_touched.add(actions_col)
            elif k in COL_INDEX:
                cols_touched.add(COL_INDEX[k])
            elif k in ("prism_session_id",):
                cols_touched.add(COL_INDEX["session_id"])
        if "callout_pending" in kwargs:
            # The whole row's look changes (tint + bar), not just one cell.
            self.dataChanged.emit(self.index(row, 0), self.index(row, self.columnCount() - 1),
                                  [Qt.DisplayRole, DOT_COLOR_ROLE, CALLOUT_ROLE, ACTIONS_ROLE])
        # status/prism_sync changes also affect the dot (same cell, no extra column)
        for c in sorted(cols_touched):
            idx = self.index(row, c)
            self.dataChanged.emit(idx, idx, [Qt.DisplayRole, DOT_COLOR_ROLE, ACTIONS_ROLE])

    def row_of(self, url: str) -> Optional[int]:
        try:
            return self._urls.index(url)
        except ValueError:
            return None

    def url_at_row(self, row: int) -> Optional[str]:
        if 0 <= row < len(self._urls):
            return self._urls[row]
        return None

    def summary(self):
        total = len(self._urls)
        live = sum(1 for m in self._rows.values() if "LIVE" in m.status)
        return total, live
