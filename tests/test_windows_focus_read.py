"""The Windows CLI reads the focused text field before spaced text or Return.

The Windows CLI sends no element table, so nothing named the focused element
and every `type` with a space asked ("the focused element is unknown"): a
space presses a focused button. Right before such a line runs, the brain now
reads focus with UI Automation (act/uia_focus.py) and checks the line again
with it. Only an editable, non-password text input of the app in front
counts; anything else, a read that fails or times out, or focus that moves
between two reads, asks as before.

The brain tests use a fake reader and a fake confirmation: no model calls, no
OS input. The last test reads UI Automation properties of hidden controls this
process creates (Windows only): focus never moves.
"""

import asyncio
import os
import sys
import time
from types import SimpleNamespace

import pytest

from freefall.act.executor import Executor
from freefall.act.quartz import DryRunBackend
from freefall.act.uia_focus import as_input, read_info
from freefall.brain import Brain, BrainConfig
from freefall.brain import loop
from freefall.brain.loop import ActionTiming
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.commands import parse_line
from freefall.decide.fake import FakeDecider
from freefall.providers.fake import FakeProvider
from freefall.elements import parse_table
from freefall.safety.gate import START_SEARCH, UNKNOWN_FOCUS, SafetyGate, search_or_address_field
from freefall.safety.killswitch import KillSwitch
from freefall.types import Frame

from brain_host import as_brain_host
from test_brain import DISPLAY

SEARCH = {"role": "field", "title": "Search"}
ADDRESS = {"role": "field", "title": "Address and search bar"}


@pytest.fixture(autouse=True)
def windows_brain(monkeypatch):
    as_brain_host(monkeypatch, "windows")
    monkeypatch.setattr(loop, "FOCUS_SETTLE_S", 0.0)


class Sink(Executor):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.sent: list[str] = []

    async def execute(self, cmd, frame):
        self.sent.append(cmd.raw)
        return await super().execute(cmd, frame)


class Reader:
    """Answers each read from `answers` in turn (the last one repeats); an
    Exception instance is raised."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls: list[float] = []

    def __call__(self):
        self.calls.append(time.monotonic())
        a = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(a, Exception):
            raise a
        return a


def build(reader=None, risk=0.0):
    clock = SessionClock()
    ring = FrameRing()
    ring.push(Frame(b"\xff\xd8jpeg", 1280, 831, clock.now(), display=DISPLAY))
    ks = KillSwitch()
    decider = FakeDecider({"risk": risk, "step_done": 0.9})
    asked: list[str] = []

    async def confirm(cmd, verdict):
        asked.append(f"{cmd.raw} ({verdict.reason})")
        return False

    gate = SafetyGate(decider, platform="windows", confirm=confirm, live=True)
    sink = Sink(DryRunBackend(), clock, ks)
    brain = Brain(
        provider=FakeProvider(script='done "x"\n'),
        decider=decider,
        ring=ring,
        executor=sink,
        gate=gate,
        clock=clock,
        killswitch=ks,
        config=BrainConfig(max_turns=1, platform="windows"),
        printer=lambda msg: None,
        focus_reader=reader,
    )
    brain.task = "Search for cats"
    return brain, sink, asked


def dispatch(brain, line):
    cmd = parse_line(line)
    frame = brain.ring.newest()
    t = ActionTiming(1, 1, cmd.raw, frame.t, frame.t, frame.t, frame.t, frame.t)
    asyncio.run(brain._dispatch(cmd, t, frame))
    return t


# ------------------------------------------------ spaced text
def test_spaced_text_into_a_focused_field_runs_without_asking():
    reader = Reader(SEARCH)
    brain, sink, asked = build(reader)
    dispatch(brain, 'type "hello world"')
    assert asked == [] and sink.sent == ['type "hello world"']
    assert len(reader.calls) == 2  # two reads that agree


def test_without_a_reader_spaced_text_still_asks():
    # macOS, Linux, dry-run: no reader, nothing changes.
    brain, sink, asked = build(None)
    dispatch(brain, 'type "hello world"')
    assert asked == [f'type "hello world" ({UNKNOWN_FOCUS})'] and sink.sent == []


@pytest.mark.parametrize(
    "answers",
    [
        (None,),  # not an editable text input (a button, the console, a web page)
        (OSError("UI Automation is unavailable"),),
        (SEARCH, {"role": "field", "title": "Message"}),  # focus moved between the reads
    ],
    ids=["not-a-text-input", "reader-raises", "focus-moved"],
)
def test_no_trusted_focus_still_asks(answers):
    brain, sink, asked = build(Reader(*answers))
    dispatch(brain, 'type "hello world"')
    assert asked == [f'type "hello world" ({UNKNOWN_FOCUS})'] and sink.sent == []


def test_a_read_that_hangs_counts_as_unknown(monkeypatch):
    monkeypatch.setattr(loop, "FOCUS_READ_TIMEOUT_S", 0.05)
    brain, sink, asked = build(lambda: time.sleep(0.5) or SEARCH)
    dispatch(brain, 'type "hello world"')
    assert asked == [f'type "hello world" ({UNKNOWN_FOCUS})'] and sink.sent == []


def test_a_tab_in_the_text_asks_without_reading():
    # The space after the Tab presses whatever took focus: no read helps.
    reader = Reader(SEARCH)
    brain, sink, asked = build(reader)
    dispatch(brain, 'type "cats\\tand dogs"')
    assert len(asked) == 1 and UNKNOWN_FOCUS in asked[0] and reader.calls == []


def test_a_field_named_like_send_still_asks():
    brain, sink, asked = build(Reader({"role": "field", "title": "Send message"}))
    dispatch(brain, 'type "hello world"')
    assert asked == ['type "hello world" (target is field "Send message")'] and sink.sent == []


def test_a_risky_score_with_a_known_field_still_asks():
    brain, sink, asked = build(Reader(SEARCH), risk=4)
    dispatch(brain, 'type "hello world"')
    assert len(asked) == 1 and asked[0].startswith('type "hello world" (risk') and sink.sent == []


def test_the_read_waits_for_a_focus_move_to_land(monkeypatch):
    monkeypatch.setattr(loop, "FOCUS_SETTLE_S", 0.05)
    reader = Reader(SEARCH)
    brain, sink, asked = build(reader)
    moved = time.monotonic()
    brain._focus_moved_t = moved  # a click just ran
    dispatch(brain, 'type "hello world"')
    assert reader.calls[0] >= moved + 0.05 and reader.calls[1] >= reader.calls[0] + 0.05
    assert asked == []


def test_text_without_a_space_never_reads():
    reader = Reader(SEARCH)
    brain, sink, asked = build(reader)
    dispatch(brain, 'type "cats"')
    assert asked == [] and reader.calls == [] and sink.sent == ['type "cats"']


# ------------------------------------------------ Return
def test_return_in_an_ordinary_field_still_asks_and_names_it():
    brain, sink, asked = build(Reader(SEARCH))
    dispatch(brain, "press return")
    assert asked == ['press return (the focused element is field "Search", where Return may send)']


def test_return_in_the_address_bar_runs():
    brain, sink, asked = build(Reader(ADDRESS))
    dispatch(brain, "press return")
    assert asked == [] and sink.sent == ["press return"]


# ------------------------------------------------ which UIA elements count
def info(**kw):
    base = dict(pid=42, control_type=50004, name="Search", enabled=True, automation_id="", help="",
                password=False, value_pattern=True, read_only=False, text_edit=False)  # fmt: skip
    return {**base, **kw}


@pytest.mark.parametrize(
    "props, front, expected",
    [
        ({}, (42, "Chrome_WidgetWin_1"), {"role": "field", "title": "Search"}),
        ({"control_type": 50003}, (42, "X"), {"role": "combobox", "title": "Search"}),
        (
            {"control_type": 50030, "name": "Text editor", "text_edit": True},
            (42, "Notepad"),
            {"role": "document", "title": "Text editor"},
        ),
        ({"control_type": 50030, "read_only": True}, (42, "Chrome_WidgetWin_1"), None),  # a web page
        ({"control_type": 50003, "value_pattern": False}, (42, "X"), None),  # a drop-down list
        ({"value_pattern": False, "read_only": None}, (42, "X"), None),  # no way to tell it is editable
        ({"control_type": 50000, "name": "OK"}, (42, "X"), None),  # a button: Space presses it
        ({"password": True}, (42, "X"), None),
        ({"read_only": True}, (42, "X"), None),
        ({"enabled": False}, (42, "X"), None),
        ({}, (7, "X"), None),  # another process is in front
        ({}, (None, ""), None),
        ({}, (42, "ConsoleWindowClass"), None),
        ({}, (42, "CASCADIA_HOSTING_WINDOW_CLASS"), None),
        ({"name": "Terminal input"}, (42, "Chrome_WidgetWin_1"), None),  # an editor's terminal
        ({"automation_id": "terminal_input"}, (42, "X"), None),
    ],
)
def test_as_input(props, front, expected):
    assert as_input(info(**props), *front) == expected


def test_the_start_search_box_is_known_by_its_process():
    search = as_input(info(name="Search box"), 42, "Windows.UI.Core.CoreWindow", "searchhost.exe")
    assert search == {"role": "field", "title": "Search box", START_SEARCH: True}
    # An app cannot claim it for its own field, by its name or its id.
    assert START_SEARCH not in as_input(info(automation_id=START_SEARCH), 42, "X", "evil.exe")


def test_return_in_the_start_search_box_runs():
    brain, sink, asked = build(Reader({"role": "field", "title": "Search box", START_SEARCH: True}))
    dispatch(brain, "press return")
    assert asked == [] and sink.sent == ["press return"]


def test_no_client_table_can_mark_the_start_search_box():
    # The server path is unchanged: a client element is cleaned to text keys,
    # so neither the key nor an id of that name makes a search field.
    table = parse_table(
        {
            "table": "t",
            "frame_seq": 1,
            "frame": [100, 100],
            "elements": [
                {"n": 1, "role": "field", "x": 0, "y": 0, "w": 50, "h": 20, START_SEARCH: True},
                {"n": 2, "role": "field", "x": 0, "y": 30, "w": 50, "h": 20, "id": "windows-start-search"},
            ],
        }
    )
    assert [search_or_address_field(el) for el in table.elements.values()] == [False, False]


def test_a_keyboard_line_after_a_confirmation_does_not_read_the_console():
    # The console is in front until `_refocus` brings the target back, after
    # the gate: a read now would judge a window the keys do not go to.
    reader = Reader(SEARCH)
    brain, sink, asked = build(reader)
    brain.front_app = SimpleNamespace(front_pid=lambda: 1)  # the console
    brain._refocus_due = True
    dispatch(brain, 'type "hello world"')
    assert reader.calls == [] and asked == [f'type "hello world" ({UNKNOWN_FOCUS})']


def test_as_input_keeps_names_printable_and_short():
    el = as_input(info(name="Se\x00arch\u200b " + "x" * 300, help="Find\nthings", automation_id="q"), 42, "X")
    assert el["title"].startswith("Search") and len(el["title"]) == 200
    assert el["label"] == "Findthings" and el["id"] == "q"


@pytest.mark.skipif(sys.platform != "win32", reason="UI Automation is Windows only")
def test_real_uia_reads_hidden_controls_of_this_process():
    import ctypes
    from ctypes import wintypes

    u = ctypes.WinDLL("user32", use_last_error=True)
    u.CreateWindowExW.restype = wintypes.HWND
    u.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                  ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                  wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]  # fmt: skip
    u.DestroyWindow.argtypes = [wintypes.HWND]
    ctypes.WinDLL("msftedit")
    child, popup = 0x40000000 | 0x10000000, 0x80000000  # WS_CHILD | WS_VISIBLE, WS_POPUP (never shown)
    parent = u.CreateWindowExW(0x80, "STATIC", "Freefall test", popup, -32000, -32000, 300, 300, None, None, None, None)
    try:

        def read(cls, style, text=""):
            hwnd = u.CreateWindowExW(0, cls, text, child | style, 0, 0, 200, 30, parent, None, None, None)
            assert hwnd, ctypes.get_last_error()
            got = read_info(hwnd)
            return as_input(got, os.getpid(), "Test")

        assert read("EDIT", 0) == {"role": "field"}
        assert read("EDIT", 0x20) is None  # ES_PASSWORD
        assert read("EDIT", 0x800) is None  # ES_READONLY
        assert read("RICHEDIT50W", 0x4)["role"] == "document"  # ES_MULTILINE, like Notepad's editor
        assert read("BUTTON", 0, "Send") is None
    finally:
        u.DestroyWindow(parent)
