"""
awareness_ui.py
----------------
The two windows of the moderator call-out feature (chat_watch.py):

  CalloutAlertWindow - a small always-on-top list that opens (without taking the keyboard focus) the moment
                       someone calls the moderator out, and stays until the moderator clears it. It exists
                       because the moderator is usually looking at Command Center itself, where a tray
                       balloon would be easy to miss.
  AwarenessDialog    - settings: switch the watch on/off and link a PERSONAL Google Chat room, so every
                       call-out goes to the shared room AND to the moderator's own room.

Neither window does any network work on the UI thread: the test message is sent from a helper thread.
"""

import threading
from datetime import datetime

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QDialog, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QPushButton, QVBoxLayout,
)

import theme
from chat_feed import get_personal_webhook, mask_webhook, post_now, set_personal_webhook, webhook_ok

MAX_ALERTS_SHOWN = 50


class CalloutAlertWindow(QDialog):
    jump_requested = Signal(str)        # the moderator wants this session's window (its join_url)
    cleared_all = Signal()              # "Clear all": every call-out is dismissed

    def __init__(self, parent=None, icon=None):
        super().__init__(parent)
        self.setWindowTitle("Moderator call-out")
        if icon is not None:
            self.setWindowIcon(icon)
        self.setWindowFlag(Qt.WindowStaysOnTopHint, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)        # never steals the keyboard from what the moderator is typing
        self.setStyleSheet(theme.STYLESHEET)
        self.setMinimumSize(460, 220)
        self._placed = False

        v = QVBoxLayout(self)
        v.setContentsMargins(16, 14, 16, 14)
        v.setSpacing(10)
        head = QLabel("📣  Someone is calling the moderator")
        head.setStyleSheet(f"font-size: 13px; font-weight: 700; color: {theme.RED};")
        v.addWidget(head)
        hint = QLabel("A chat message said “moderator” or tagged this account. Newest first.")
        hint.setStyleSheet(f"font-size: 11px; color: {theme.MUTED};")
        hint.setWordWrap(True)
        v.addWidget(hint)

        self.list = QListWidget()
        self.list.setWordWrap(True)
        self.list.setStyleSheet(f"QListWidget {{ border: 1px solid {theme.LINE}; }} QListWidget::item {{ padding: 6px; }} "
                                f"QListWidget::item:selected {{ background: {theme.SURFACE_RAISED}; color: {theme.INK}; border-left: 3px solid {theme.AMBER}; }}")
        self.list.itemDoubleClicked.connect(lambda _item: self.go_to_selected())
        self.list.currentItemChanged.connect(lambda *_: self._sync_go_button())
        v.addWidget(self.list, 1)

        row = QHBoxLayout()
        self.btn_go = QPushButton("Go to session")
        self.btn_go.setObjectName("ToolBtn")
        self.btn_go.setCursor(Qt.PointingHandCursor)
        self.btn_go.setToolTip("Bring this session's window to the front (double-click an alert does the same)")
        self.btn_go.clicked.connect(self.go_to_selected)
        row.addWidget(self.btn_go)
        row.addStretch(1)
        self.btn_clear = QPushButton("Clear all")
        self.btn_clear.setObjectName("ToolBtn")
        self.btn_clear.setCursor(Qt.PointingHandCursor)
        self.btn_clear.clicked.connect(self.clear_all)
        row.addWidget(self.btn_clear)
        self.btn_hide = QPushButton("Hide")
        self.btn_hide.setObjectName("ToolBtn")
        self.btn_hide.setCursor(Qt.PointingHandCursor)
        self.btn_hide.clicked.connect(self.hide)
        row.addWidget(self.btn_hide)
        v.addLayout(row)

    def add_alert(self, text: str, url: str = ""):
        item = QListWidgetItem(f"{datetime.now().strftime('%H:%M:%S')}   {text}")
        item.setData(Qt.UserRole, url or "")
        self.list.insertItem(0, item)
        self.list.setCurrentRow(0)                  # the newest alert is the one "Go to session" targets by default
        self._sync_go_button()
        while self.list.count() > MAX_ALERTS_SHOWN:
            self.list.takeItem(self.list.count() - 1)
        if not self._placed:
            self._placed = True
            try:
                geo = QApplication.primaryScreen().availableGeometry()
                self.move(geo.right() - self.width() - 24, geo.bottom() - self.height() - 24)
            except Exception:
                pass
        self.show()
        self.raise_()
        try:
            QApplication.alert(self, 0)             # flash the taskbar until the moderator looks
        except Exception:
            pass

    def _sync_go_button(self):
        self.btn_go.setEnabled(bool(self._target_url()))

    def _target_url(self) -> str:
        """The session of the selected alert, else of the newest one."""
        item = self.list.currentItem() or (self.list.item(0) if self.list.count() else None)
        return str(item.data(Qt.UserRole) or "") if item else ""

    def go_to_selected(self):
        url = self._target_url()
        if url:
            self.jump_requested.emit(url)

    def remove_session(self, url: str):
        """Drops every alert of one session (the moderator went there); hides the window when none are left."""
        for i in range(self.list.count() - 1, -1, -1):
            if str(self.list.item(i).data(Qt.UserRole) or "") == url:
                self.list.takeItem(i)
        if self.list.count() == 0:
            self.hide()
        self._sync_go_button()

    def clear_all(self):
        self.list.clear()
        self.hide()
        self.cleared_all.emit()

    def count(self) -> int:
        return self.list.count()


class AwarenessDialog(QDialog):
    test_done = Signal(bool, str)       # (ok, problem) - emitted from the helper thread, handled on the UI thread

    def __init__(self, parent, settings, watch_enabled: bool, moderator_name: str, on_watch_changed):
        super().__init__(parent)
        self._settings = settings
        self._moderator = moderator_name or "Moderator"
        self._on_watch_changed = on_watch_changed
        self.setWindowTitle("Call-out alerts")
        self.setMinimumWidth(520)
        self.setStyleSheet(theme.STYLESHEET)

        v = QVBoxLayout(self)
        v.setContentsMargins(20, 18, 20, 16)
        v.setSpacing(12)

        title = QLabel("Call-out alerts")
        title.setStyleSheet(f"font-size: 13px; font-weight: 700; color: {theme.INK};")
        v.addWidget(title)
        info = QLabel(
            "While a session is live, Command Center reads its chat. When someone says “moderator” or tags the "
            "account the session was launched with, you get a pop-up here and a message in the shared Google Chat "
            "room. Only those messages are ever shown or posted - nothing else from the chat is kept.")
        info.setWordWrap(True)
        info.setStyleSheet(f"font-size: 11px; color: {theme.MUTED};")
        v.addWidget(info)

        self.chk_watch = QCheckBox("Watch the chat of my live sessions for call-outs")
        self.chk_watch.setChecked(bool(watch_enabled))
        self.chk_watch.toggled.connect(self._watch_toggled)
        v.addWidget(self.chk_watch)

        lbl = QLabel("My personal Google Chat room (optional)")
        lbl.setStyleSheet(f"font-size: 12px; font-weight: 700; color: {theme.INK};")
        v.addWidget(lbl)
        how = QLabel(
            "Call-outs are also sent to this room, so they reach you when Command Center is not on screen. In a Google "
            "Chat space of your own (just you is fine): Space name > Apps & integrations > Webhooks > add one, then paste "
            "its URL here. The URL is a secret: it is kept only on this PC.")
        how.setWordWrap(True)
        how.setStyleSheet(f"font-size: 11px; color: {theme.MUTED};")
        v.addWidget(how)

        self.edit = QLineEdit()
        self.edit.setEchoMode(QLineEdit.PasswordEchoOnEdit)
        self.edit.setPlaceholderText("https://chat.googleapis.com/v1/spaces/…/messages?key=…&token=…")
        current = get_personal_webhook(settings)
        if current:
            self.edit.setText(current)
        v.addWidget(self.edit)

        self.status = QLabel(self._status_text(current))
        self.status.setWordWrap(True)
        self.status.setStyleSheet(f"font-size: 11px; color: {theme.MUTED};")
        v.addWidget(self.status)

        row = QHBoxLayout()
        self.btn_test = QPushButton("Send test message")
        self.btn_remove = QPushButton("Remove")
        self.btn_save = QPushButton("Save")
        self.btn_close = QPushButton("Close")
        for b in (self.btn_test, self.btn_remove, self.btn_save, self.btn_close):
            b.setObjectName("ToolBtn")
            b.setCursor(Qt.PointingHandCursor)
        row.addWidget(self.btn_test)
        row.addWidget(self.btn_remove)
        row.addStretch(1)
        row.addWidget(self.btn_save)
        row.addWidget(self.btn_close)
        v.addLayout(row)

        self.btn_test.clicked.connect(self._on_test)
        self.btn_remove.clicked.connect(self._on_remove)
        self.btn_save.clicked.connect(self._on_save)
        self.btn_close.clicked.connect(self.accept)
        self.test_done.connect(self._on_test_done)

    # ── helpers ──────────────────────────────────────────────────────
    @staticmethod
    def _status_text(url: str) -> str:
        return f"Linked: {mask_webhook(url)}." if url else "No personal room linked."

    def _set_status(self, text: str, bad: bool = False):
        self.status.setStyleSheet(f"font-size: 11px; color: {theme.RED if bad else theme.MUTED};")
        self.status.setText(text)

    def _watch_toggled(self, on: bool):
        try:
            self._settings.setValue("chatwatch/enabled", "true" if on else "false")
            self._on_watch_changed(bool(on))
        except Exception:
            pass

    # ── actions ──────────────────────────────────────────────────────
    def _on_save(self):
        url = self.edit.text().strip()
        if url and not webhook_ok(url):
            self._set_status("That is not a Google Chat webhook URL (it starts with https://chat.googleapis.com/ and contains /messages).", bad=True)
            return
        set_personal_webhook(self._settings, url)
        self._set_status(("Saved. " + self._status_text(url)) if url else "No personal room linked.")

    def _on_remove(self):
        self.edit.clear()
        set_personal_webhook(self._settings, "")
        self._set_status("Personal room removed.")

    def _on_test(self):
        url = self.edit.text().strip()
        if not webhook_ok(url):
            self._set_status("Paste a Google Chat webhook URL first.", bad=True)
            return
        self.btn_test.setEnabled(False)
        self._set_status("Sending a test message…")
        text = f"✅ Command Center — {self._moderator}: call-out alerts will arrive in this room."

        def work():
            ok, problem = post_now(url, text, sleep=lambda s: None)
            self.test_done.emit(ok, problem)
        threading.Thread(target=work, name="callout-test", daemon=True).start()

    def _on_test_done(self, ok: bool, problem: str):
        self.btn_test.setEnabled(True)
        if ok:
            self._set_status("Test message sent - check your room. Click Save to keep this link.")
        else:
            self._set_status(f"Could not post to that room ({problem}). Check the URL and that the webhook still exists.", bad=True)
