"""The focused text field on Windows, read with UI Automation.

The Windows CLI sends no element table, so the safety gate never knew what had
keyboard focus. Typed text with a space then always asked, because a space
presses a focused button. Right before such a line runs, the brain now asks
this reader. It returns a gate element (`{"role": "field", "title": ...}`)
only for an editable, non-password text input of the app in front: an Edit,
an editable combo box, or an editable document (Notepad's editor). Anything
else (a button, a link, a password field, a read-only web page, the console,
a terminal) returns None, and the line asks as before.

ctypes only (no comtypes: the dependency set is pinned and hash-locked).
Slot numbers are the vtable order in the Windows SDK's UIAutomationClient.h:
IUIAutomation::ElementFromHandle 6, GetFocusedElement 8;
IUIAutomationElement::GetCurrentPropertyValue 10.

ponytail: no dialog context is read, so a focused button is never named and
always asks. Read the ancestor dialog's name and text if buttons should be
judged like the Mac client's ax_focus.
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes

# UIA_*PropertyId (UIAutomationClient.h).
PROCESS_ID = 30002
CONTROL_TYPE = 30003
NAME = 30005
IS_ENABLED = 30010
AUTOMATION_ID = 30011
CLASS_NAME = 30012
HELP_TEXT = 30013
IS_PASSWORD = 30019
IS_VALUE_PATTERN = 30043
VALUE_IS_READ_ONLY = 30046
IS_TEXT_EDIT_PATTERN = 30149
PROPS = {
    "pid": PROCESS_ID,
    "control_type": CONTROL_TYPE,
    "name": NAME,
    "enabled": IS_ENABLED,
    "automation_id": AUTOMATION_ID,
    "class_name": CLASS_NAME,
    "help": HELP_TEXT,
    "password": IS_PASSWORD,
    "value_pattern": IS_VALUE_PATTERN,
    "read_only": VALUE_IS_READ_ONLY,
    "text_edit": IS_TEXT_EDIT_PATTERN,
}
# UIA_*ControlTypeId to the roles the Rust client reports (clients/windows/src/uia.rs).
INPUT_ROLES = {50004: "field", 50003: "combobox", 50030: "document"}
# Console and terminal windows: keys there run commands. Matched on the
# foreground window's class, since a console window reports the process of
# the shell inside it, not conhost.
TERMINAL_CLASSES = frozenset(
    {"ConsoleWindowClass", "CASCADIA_HOSTING_WINDOW_CLASS", "PseudoConsoleWindow", "mintty", "VirtualConsoleClass"}
)
MAX_NAME = 200
# The Windows Start and taskbar search box: its Return opens the best match,
# like a browser's address bar. Known by its process, which an app cannot
# claim, and marked with a key no client element table can carry
# (safety/gate.py START_SEARCH).
WINDOWS_SEARCH_EXES = frozenset({"searchhost.exe", "searchapp.exe", "startmenuexperiencehost.exe"})

CLSID_CUIAutomation = "{FF48DBA4-60EF-4201-AA87-54103EEF594E}"
IID_IUIAutomation = "{30CBE57D-D9D0-452A-AB13-7AC5AC4825EE}"
ELEMENT_FROM_HANDLE, GET_FOCUSED_ELEMENT, GET_CURRENT_PROPERTY_VALUE = 6, 8, 10
VT_I4, VT_BSTR, VT_BOOL = 3, 8, 11


def as_input(info: dict, front_pid: int | None, front_class: str, exe: str | None = None) -> dict | None:
    """The gate element for a focused element's UIA properties, or None when
    the gate must keep asking. `exe`: the element's process file name, lower
    case. Pure, so it is tested on any OS."""
    from ..safety.gate import START_SEARCH, TERMINAL_LIKE

    role = INPUT_ROLES.get(info.get("control_type"))
    if role is None or info.get("password") or info.get("enabled") is False:
        return None
    if not front_pid or info.get("pid") != front_pid or front_class in TERMINAL_CLASSES:
        return None  # another process (the console after a prompt), or a terminal
    editable = info.get("text_edit") or (info.get("value_pattern") and info.get("read_only") is False)
    if not editable or (info.get("value_pattern") and info.get("read_only")):
        # A browser shows a whole web page as a read-only document; a drop-down
        # list is a combo box with nothing to type into.
        return None
    el = {"role": role}
    for key, prop in (("title", "name"), ("label", "help"), ("id", "automation_id")):
        text = "".join(ch for ch in str(info.get(prop) or "") if ch.isprintable()).strip()[:MAX_NAME]
        if text:
            el[key] = text
    if any(TERMINAL_LIKE.search(v.replace("_", " ")) for k, v in el.items() if k != "role"):
        return None  # an editor's built-in terminal ("Terminal input")
    if role == "field" and exe in WINDOWS_SEARCH_EXES:
        el[START_SEARCH] = True
    return el


class _Variant(ctypes.Structure):
    class _Value(ctypes.Union):
        _fields_ = [("lVal", ctypes.c_long), ("boolVal", ctypes.c_short), ("bstrVal", ctypes.c_void_p)]

    _fields_ = [("vt", ctypes.c_ushort), ("r1", ctypes.c_ushort), ("r2", ctypes.c_ushort), ("r3", ctypes.c_ushort),
                ("value", _Value), ("pad", ctypes.c_void_p)]  # fmt: skip


class _Uia:
    """One CUIAutomation object on the calling thread; COM is set up and torn
    down around it (the reader runs in worker threads)."""

    def __enter__(self):
        self.ole32 = ctypes.WinDLL("ole32")
        self.oleaut32 = ctypes.WinDLL("oleaut32")
        self.oleaut32.VariantClear.argtypes = [ctypes.POINTER(_Variant)]
        self.oleaut32.SysStringLen.argtypes = [ctypes.c_void_p]
        self.oleaut32.SysStringLen.restype = ctypes.c_uint
        hr = self.ole32.CoInitializeEx(None, 0)  # COINIT_MULTITHREADED
        self.uninit = hr in (0, 1)  # S_OK, S_FALSE: ours to undo; RPC_E_CHANGED_MODE: not
        self.ptr = ctypes.c_void_p()
        clsid, iid = (ctypes.create_string_buffer(16) for _ in range(2))
        self.ole32.CLSIDFromString(CLSID_CUIAutomation, clsid)
        self.ole32.CLSIDFromString(IID_IUIAutomation, iid)
        if self.ole32.CoCreateInstance(clsid, None, 1, iid, ctypes.byref(self.ptr)) != 0 or not self.ptr:
            self.__exit__(None, None, None)
            raise OSError("UI Automation is unavailable")
        return self

    def __exit__(self, *exc):
        if getattr(self, "ptr", None):
            self.release(self.ptr)
            self.ptr = None
        if self.uninit:
            self.ole32.CoUninitialize()
            self.uninit = False

    @staticmethod
    def method(ptr, slot: int, *argtypes):
        vtable = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        return ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, *argtypes)(vtable[slot])

    def release(self, ptr) -> None:
        vtable = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtable[2])(ptr)

    def element(self, hwnd=None):
        """The focused element, or the element of a window handle; None if UIA has none."""
        el = ctypes.c_void_p()
        if hwnd is None:
            hr = self.method(self.ptr, GET_FOCUSED_ELEMENT, ctypes.POINTER(ctypes.c_void_p))(self.ptr, ctypes.byref(el))
        else:
            fn = self.method(self.ptr, ELEMENT_FROM_HANDLE, wintypes.HWND, ctypes.POINTER(ctypes.c_void_p))
            hr = fn(self.ptr, hwnd, ctypes.byref(el))
        return el if hr == 0 and el else None

    def prop(self, el, prop_id: int):
        v = _Variant()
        fn = self.method(el, GET_CURRENT_PROPERTY_VALUE, ctypes.c_int, ctypes.POINTER(_Variant))
        if fn(el, prop_id, ctypes.byref(v)) != 0:
            return None
        try:
            if v.vt == VT_I4:
                return v.value.lVal
            if v.vt == VT_BOOL:
                return v.value.boolVal != 0
            if v.vt == VT_BSTR:
                if not v.value.bstrVal:
                    return ""
                return ctypes.wstring_at(v.value.bstrVal, self.oleaut32.SysStringLen(v.value.bstrVal))
            return None  # VT_EMPTY or the "not supported" sentinel
        finally:
            self.oleaut32.VariantClear(ctypes.byref(v))

    def info(self, el) -> dict:
        return {key: self.prop(el, prop_id) for key, prop_id in PROPS.items()}


def read_info(hwnd=None) -> dict | None:
    """The UIA properties of the focused element (or of `hwnd`'s element)."""
    with _Uia() as uia:
        el = uia.element(hwnd)
        if el is None:
            return None
        try:
            return uia.info(el)
        finally:
            uia.release(el)


def _foreground() -> tuple[int | None, str]:
    user32 = ctypes.WinDLL("user32")
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return None, ""
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buf, 256)
    return pid.value or None, buf.value


def focused_input() -> dict | None:
    """The focused editable text input of the app in front as a gate element,
    or None (not one, unreadable, or any error: the gate keeps asking)."""
    if sys.platform != "win32":
        return None
    try:
        front_pid, front_class = _foreground()
        info = read_info()
        # The foreground is read before and after: a window that came forward
        # meanwhile (a dialog, the console) fails the pid check.
        if not info or _foreground() != (front_pid, front_class):
            return None
        from .focus import WindowsFrontApp

        exe = WindowsFrontApp().bundle_id(info["pid"]) if info.get("pid") else None
        return as_input(info, front_pid, front_class, exe)
    except Exception:
        return None


if __name__ == "__main__":
    # Probe: what UIA reports for the focused element, 3 s after start.
    import time

    time.sleep(3)
    pid, cls = _foreground()
    info = read_info()
    print({"front_pid": pid, "front_class": cls, **(info or {})})
    print("gate element:", as_input(info, pid, cls) if info else None)
