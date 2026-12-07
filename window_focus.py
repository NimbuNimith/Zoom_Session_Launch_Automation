"""
window_focus.py
----------------
Bring one session's browser window to the front (the "go to session" button of a moderator call-out).

Every session runs in its own Chromium window. Playwright's page.bring_to_front() selects the right tab inside
that window, but Windows often refuses to let a background process (the browser) take the foreground, so the
window may only flash in the taskbar. The app itself holds the foreground when the moderator clicks, so the app
raises the window with the Windows API:

  1. find_window_by_title_part(marker): the top-level window whose title contains a marker the caller has put
     in the page's <title> for a moment (several sessions can have identical page titles, a marker is unique);
  2. raise_window(hwnd): restore it if minimised and make it the foreground window.

Windows only; elsewhere both functions say "not found" and the caller falls back on bring_to_front().
"""

import sys

_IS_WINDOWS = sys.platform == "win32"

if _IS_WINDOWS:
    import ctypes
    from ctypes import wintypes

    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    _user32.EnumWindows.argtypes = [_EnumProc, wintypes.LPARAM]
    _user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    _user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.IsWindowVisible.argtypes = [wintypes.HWND]
    _user32.IsIconic.argtypes = [wintypes.HWND]
    _user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    _user32.GetForegroundWindow.restype = wintypes.HWND
    _user32.BringWindowToTop.argtypes = [wintypes.HWND]
    _user32.keybd_event.argtypes = [wintypes.BYTE, wintypes.BYTE, wintypes.DWORD, ctypes.c_size_t]

    SW_RESTORE = 9
    VK_MENU = 0x12
    KEYEVENTF_KEYUP = 0x0002


def find_window_by_title_part(part: str):
    """The handle of a visible top-level window whose title contains `part`, or None."""
    if not _IS_WINDOWS or not part:
        return None
    found = []

    def _each(hwnd, _lparam):
        if not _user32.IsWindowVisible(hwnd):
            return True
        n = _user32.GetWindowTextLengthW(hwnd)
        if n <= 0:
            return True
        buf = ctypes.create_unicode_buffer(n + 1)
        _user32.GetWindowTextW(hwnd, buf, n + 1)
        if part in buf.value:
            found.append(hwnd)
            return False
        return True

    _user32.EnumWindows(_EnumProc(_each), 0)
    return found[0] if found else None


def raise_window(hwnd) -> bool:
    """Restores the window if minimised and makes it the foreground window. True if it ended up in front."""
    if not _IS_WINDOWS or not hwnd:
        return False
    if _user32.IsIconic(hwnd):
        _user32.ShowWindow(hwnd, SW_RESTORE)
    _user32.BringWindowToTop(hwnd)
    if not _user32.SetForegroundWindow(hwnd):
        # Windows refuses a foreground change from a process that has not just had input; a synthetic Alt key
        # press counts as that input (the well-known workaround), then the request is repeated.
        _user32.keybd_event(VK_MENU, 0, 0, 0)
        _user32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
        _user32.SetForegroundWindow(hwnd)
    return _user32.GetForegroundWindow() == hwnd


def foreground_window():
    return _user32.GetForegroundWindow() if _IS_WINDOWS else None
