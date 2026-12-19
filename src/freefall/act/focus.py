"""Bring the target app back to the front before keyboard input (issue #236).

The CLI posts keys to whichever app has focus. To answer a terminal
confirmation the user brings the terminal forward (cmd-tab or a click), so
after the prompt an approved `type` or `press` would land in the terminal.
The brain records the app in front when a prompt opens and, before the next
keyboard line, activates it again and checks it is frontmost
(`bring_to_front`); if it cannot, the line is refused and nothing is typed.
Activation is asked of AppKit first; `activateWithOptions_` is deprecated
from macOS 14 and may be declined for a process that is not an app with a
main run loop (the CLI), so when the target is not read back in front the
app is opened by its bundle id (`/usr/bin/open -b`) and read back again.

On macOS the frontmost app is read from LaunchServices (`lsappinfo`),
which is always current: NSWorkspace's frontmostApplication is refreshed on
the main run loop, which the CLI does not run, so it can be stale. On Windows
it is the process that owns the foreground window, and a confirmation brings
the console forward itself, so the answer (typed or dictated) reaches the
prompt without a click, which would count as a takeover. Other platforms have
no reader (`make_front_app` returns None): no target is recorded and keyboard
lines go to whichever app has focus, as before.
"""

from __future__ import annotations

import re
import subprocess
import sys
import time
from typing import Callable, Protocol

LSAPPINFO = "/usr/bin/lsappinfo"
OPEN = "/usr/bin/open"
# NSApplicationActivateIgnoringOtherApps
ACTIVATE_IGNORING_OTHER_APPS = 1 << 1
# How long the target app has to become frontmost after it is activated.
REFOCUS_TIMEOUT_S = 1.0
REFOCUS_POLL_S = 0.05
_PID = re.compile(r'"pid"\s*=\s*(\d+)')
# A bundle id as `open -b` takes it; anything else (NULL, an option-like
# string) is not passed on.
_BUNDLE = re.compile(r'"CFBundleIdentifier"\s*=\s*"([A-Za-z0-9][A-Za-z0-9.\-]*)"')
_NAME = re.compile(r'"LSDisplayName"\s*=\s*"(.*)"\s*$', re.M)


class FrontApp(Protocol):
    def front_pid(self) -> int | None:
        """The frontmost app's process id, None if it cannot be read."""

    def activate(self, pid: int) -> bool:
        """Ask for the app with this pid to come to the front."""

    def open_app(self, pid: int) -> bool:
        """Fallback: open the app with this pid by its bundle id."""

    def bundle_id(self, pid: int) -> str | None:
        """The app's bundle id, None if it cannot be read."""

    def app_name(self, pid: int) -> str | None:
        """The app's display name, None if it cannot be read."""


class MacFrontApp:
    def _run(self, *args: str) -> str:
        return subprocess.run([LSAPPINFO, *args], capture_output=True, text=True, timeout=2, check=False).stdout.strip()

    def front_pid(self) -> int | None:
        try:
            asn = self._run("front")
            if not asn:
                return None
            m = _PID.search(self._run("info", "-only", "pid", asn))
        except Exception:
            return None
        return int(m.group(1)) if m else None

    def activate(self, pid: int) -> bool:
        try:
            from AppKit import NSRunningApplication

            app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
            return bool(app is not None and app.activateWithOptions_(ACTIVATE_IGNORING_OTHER_APPS))
        except Exception:
            return False

    def bundle_id(self, pid: int) -> str | None:
        try:
            m = _BUNDLE.search(self._run("info", "-only", "bundleid", f"#{pid}"))
        except Exception:
            return None
        return m.group(1) if m else None

    def app_name(self, pid: int) -> str | None:
        """The display name for a prompt: control characters dropped, at
        most 60 characters."""
        try:
            m = _NAME.search(self._run("info", "-only", "name", f"#{pid}"))
        except Exception:
            return None
        if not m:
            return None
        name = "".join(ch for ch in m.group(1) if ch.isprintable())[:60].strip()
        return name or None

    def open_app(self, pid: int) -> bool:
        """`/usr/bin/open -b <bundle id>`: a fixed argv, no shell. If several
        instances share the bundle id, another may come forward; the caller
        reads the front app back by pid, so that fails closed."""
        bundle = self.bundle_id(pid)
        if bundle is None:
            return False
        try:
            done = subprocess.run([OPEN, "-b", bundle], capture_output=True, text=True, timeout=5, check=False)
        except Exception:
            return False
        return done.returncode == 0


def bring_to_front(
    front: FrontApp,
    pid: int,
    timeout_s: float = REFOCUS_TIMEOUT_S,
    poll_s: float = REFOCUS_POLL_S,
    sleep: Callable[[float], None] = time.sleep,
) -> str | None:
    """Bring `pid` to the front and wait until it is frontmost. Returns how it
    got there ("already", "activate", "open") only once the frontmost app has
    been read back as `pid`; None if it never was (activation declined or not
    obeyed, and the `open -b` fallback did not bring it either)."""
    if front.front_pid() == pid:
        return "already"

    def read_back() -> bool:
        for _ in range(max(1, round(timeout_s / poll_s))):
            sleep(poll_s)
            if front.front_pid() == pid:
                return True
        return False

    if front.activate(pid) and read_back():
        return "activate"
    if front.open_app(pid) and read_back():
        return "open"
    return None


class WindowsFrontApp:
    """The foreground window's process, and activation by process id.

    ponytail: a process is activated through its topmost visible unowned
    window. Store apps share ApplicationFrameHost, so with two of them open
    the other one may come forward; `bring_to_front` reads the front process
    back, and a different window of the same host process is not detected.
    Record window handles instead if that matters."""

    def __init__(self):
        import ctypes
        from ctypes import wintypes

        self._ct, self._wt = ctypes, wintypes
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        u = self._user32
        u.GetForegroundWindow.restype = wintypes.HWND
        u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        u.GetWindowThreadProcessId.restype = wintypes.DWORD
        u.IsWindowVisible.argtypes = [wintypes.HWND]
        u.IsIconic.argtypes = [wintypes.HWND]
        u.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
        u.GetWindow.restype = wintypes.HWND
        u.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        u.BringWindowToTop.argtypes = [wintypes.HWND]
        u.SetForegroundWindow.argtypes = [wintypes.HWND]
        u.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
        u.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        k = self._kernel32
        k.GetConsoleWindow.restype = wintypes.HWND
        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.OpenProcess.restype = wintypes.HANDLE
        k.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        k.CloseHandle.argtypes = [wintypes.HANDLE]

    def _pid_of(self, hwnd) -> int | None:
        pid = self._wt.DWORD()
        self._user32.GetWindowThreadProcessId(hwnd, self._ct.byref(pid))
        return pid.value or None

    def _window_of(self, pid: int):
        """The topmost visible top-level window without an owner (EnumWindows
        lists top-level windows in z-order)."""
        found = []
        proc_t = self._ct.WINFUNCTYPE(self._wt.BOOL, self._wt.HWND, self._wt.LPARAM)

        def visit(hwnd, _):
            if (
                self._user32.IsWindowVisible(hwnd)
                and not self._user32.GetWindow(hwnd, 4)  # GW_OWNER
                and self._pid_of(hwnd) == pid
            ):
                found.append(hwnd)
                return False
            return True

        self._user32.EnumWindows(proc_t(visit), 0)
        return found[0] if found else None

    def _to_front(self, hwnd) -> bool:
        """SetForegroundWindow is refused to a background process unless it
        shares input with the foreground thread, so attach to it first."""
        u = self._user32
        if u.IsIconic(hwnd):
            u.ShowWindow(hwnd, 9)  # SW_RESTORE
        front = u.GetForegroundWindow()
        theirs = u.GetWindowThreadProcessId(front, None) if front else 0
        ours = self._kernel32.GetCurrentThreadId()
        attached = bool(theirs and theirs != ours and u.AttachThreadInput(ours, theirs, True))
        try:
            u.BringWindowToTop(hwnd)
            return bool(u.SetForegroundWindow(hwnd))
        finally:
            if attached:
                u.AttachThreadInput(ours, theirs, False)

    def front_pid(self) -> int | None:
        try:
            hwnd = self._user32.GetForegroundWindow()
            return self._pid_of(hwnd) if hwnd else None
        except Exception:
            return None

    def activate(self, pid: int) -> bool:
        try:
            hwnd = self._window_of(pid)
            return hwnd is not None and self._to_front(hwnd)
        except Exception:
            return False

    def open_app(self, pid: int) -> bool:
        return False

    def bundle_id(self, pid: int) -> str | None:
        """The executable's file name, lower case (`notepad.exe`)."""
        try:
            k = self._kernel32
            handle = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                return None
            try:
                size = self._wt.DWORD(32768)
                buf = self._ct.create_unicode_buffer(size.value)
                if not k.QueryFullProcessImageNameW(handle, 0, buf, self._ct.byref(size)):
                    return None
            finally:
                k.CloseHandle(handle)
            return buf.value.rsplit("\\", 1)[-1].lower() or None
        except Exception:
            return None

    def app_name(self, pid: int) -> str | None:
        """The window title for a prompt: control characters dropped, at
        most 60 characters; the executable name when it has no title."""
        try:
            hwnd = self._window_of(pid)
            title = ""
            if hwnd is not None:
                buf = self._ct.create_unicode_buffer(256)
                self._user32.GetWindowTextW(hwnd, buf, 256)
                title = "".join(ch for ch in buf.value if ch.isprintable())[:60].strip()
            return title or self.bundle_id(pid)
        except Exception:
            return None

    def raise_terminal(self) -> bool:
        """Bring this process's console window forward for a confirmation.
        Windows Terminal hosts consoles in its own window, which this cannot
        raise: run the CLI in a console window (conhost) for that."""
        try:
            hwnd = self._kernel32.GetConsoleWindow()
            return bool(hwnd) and self._to_front(hwnd)
        except Exception:
            return False


def make_front_app() -> FrontApp | None:
    if sys.platform == "darwin":
        return MacFrontApp()
    if sys.platform == "win32":
        return WindowsFrontApp()
    return None
