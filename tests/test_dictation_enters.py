"""Dictated text is entered without Enter in the Windows console.

Wispr Flow pastes the whole dictation into the Freefall window at once, and
nothing pressed Enter, so a spoken request sat there unsent. `read_line`
(and so every confirmation, through `ask_line`) now enters text that arrived
as a paste SUBMIT_AFTER_S after the last of it; typed text still waits for
Enter. A fake console and clock: no real keys.
"""

import pytest

from freefall.safety import terminal
from freefall.safety.terminal import PASTE_GAP_S, SUBMIT_AFTER_S, read_line


class Console:
    """msvcrt's kbhit/getwch over (time, char) events, with a fake clock that
    `sleep` advances."""

    def __init__(self, events):
        self.events = sorted(events, key=lambda e: e[0])  # stable: same-time keys keep their order
        self.now = 0.0

    def clock(self):
        return self.now

    def sleep(self, s):
        if not self.events and self.now > 60:
            raise AssertionError("the reader never returned")
        self.now += s

    def kbhit(self):
        return bool(self.events) and self.events[0][0] <= self.now

    def getwch(self):
        t, ch = self.events.pop(0)
        self.now = max(self.now, t)
        return ch


def pasted(text, at=1.0):
    return [(at + i * 0.001, ch) for i, ch in enumerate(text)]


def typed(text, at=1.0, gap=0.2):
    return [(at + i * gap, ch) for i, ch in enumerate(text)]


def read(events, capsys=None):
    c = Console(events)
    return read_line("> ", console=c, clock=c.clock, sleep=c.sleep), c.now


def test_dictated_text_is_entered_by_itself():
    text, at = read(pasted("open brave"))
    assert text == "open brave"
    assert 1.009 + SUBMIT_AFTER_S <= at < 1.009 + SUBMIT_AFTER_S + 0.1


def test_typed_text_waits_for_enter():
    text, at = read(typed("hi") + [(10.0, "\r")])
    assert text == "hi" and at >= 10.0


def test_enter_right_after_dictating_enters_at_once():
    text, at = read(pasted("yes") + [(1.5, "\r")])
    assert text == "yes" and at == pytest.approx(1.5)


def test_a_fast_typist_is_not_taken_for_dictation():
    # Two keys rolled together once (gap under PASTE_GAP_S), then a pause.
    events = [(1.0, "o"), (1.0 + PASTE_GAP_S / 2, "k"), (1.4, " "), (5.0, "\r")]
    text, at = read(events)
    assert text == "ok " and at == pytest.approx(5.0, abs=0.05)


def test_backspace_and_arrow_keys_while_typing():
    events = typed("cax") + [(2.0, "\x08"), (2.2, "t"), (2.4, "\xe0"), (2.4, "K"), (3.0, "\r")]
    assert read(events)[0] == "cat"


def test_a_pasted_a_grave_is_text_not_an_arrow_key():
    assert read(pasted("voilà tout"))[0] == "voilà tout"


def test_ctrl_c_stops():
    with pytest.raises(KeyboardInterrupt):
        read(typed("ab") + [(2.0, "\x03")])


def test_without_a_console_it_is_input(monkeypatch):
    monkeypatch.setattr("builtins.input", lambda prompt="": "typed")
    monkeypatch.setattr(terminal.sys, "platform", "linux")
    assert read_line("> ") == "typed"
