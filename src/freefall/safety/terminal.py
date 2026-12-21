"""Read an answer from the terminal without the keys typed before it.

Keys that reached the terminal before a prompt opened (the agent typing
while the terminal was in front, or the user typing ahead) wait in the
terminal's input buffer. Read as they are, a waiting `y` and Return would
answer the next confirmation without the user ever seeing it. Every
terminal prompt reads through `ask_line`, which discards them first.
"""

from __future__ import annotations

import sys
import time

# A held key repeats; never spin forever draining the Windows console.
_MAX_DRAIN = 65536
# Dictation apps (Wispr Flow) paste the whole text into the console at once;
# people type a key at a time. PASTE_RUN keys in a row, each within
# PASTE_GAP_S of the last, are dictated text, and it is entered by itself
# SUBMIT_AFTER_S after the last of it arrives: speaking needs no Enter.
PASTE_GAP_S = 0.015
PASTE_RUN = 3
SUBMIT_AFTER_S = 1.2


def discard_typeahead(stream=None) -> None:
    """Discard the keys waiting in the terminal input buffer of `stream`
    (stdin by default). Does nothing when it is not a terminal: piped input
    is read as before. Raises when the flush fails, so the caller can refuse
    instead of reading keys that may have been typed before the prompt."""
    stream = sys.stdin if stream is None else stream
    if stream is None or not stream.isatty():
        return
    if sys.platform == "win32":
        import msvcrt

        for _ in range(_MAX_DRAIN):
            if not msvcrt.kbhit():
                return
            msvcrt.getwch()
        raise OSError("console input kept arriving while discarding it")
    import termios

    termios.tcflush(stream.fileno(), termios.TCIFLUSH)


def read_line(prompt: str, console=None, clock=time.monotonic, sleep=time.sleep) -> str:
    """`input(prompt)`, except that in a Windows console dictated text is
    entered without Enter (see PASTE_RUN). Typed text still needs Enter.
    Elsewhere, or when stdin is not a console, it is `input(prompt)`.
    `console`: an object with msvcrt's kbhit() and getwch() (tests).

    ponytail: no line editing but Backspace (no arrows, no history)."""
    if console is None:
        if sys.platform != "win32" or sys.stdin is None or not sys.stdin.isatty():
            return input(prompt)
        import msvcrt as console
    out = sys.stdout
    out.write(prompt)
    out.flush()
    text: list[str] = []
    last, run, dictated = clock(), 0, False
    while True:
        if console.kbhit():
            ch, now = console.getwch(), clock()
            if ch == "\x00" or (ch == "\xe0" and now - last >= PASTE_GAP_S):
                # An arrow or function key: two codes. Inside pasted text \xe0 is "à".
                console.getwch()
                continue
            if ch in "\r\n":
                break
            if ch == "\x03":
                raise KeyboardInterrupt
            if ch == "\x1a":
                raise EOFError
            if ch == "\x08":
                if text:
                    text.pop()
                    out.write("\b \b")
                    out.flush()
                continue
            run = run + 1 if now - last < PASTE_GAP_S else 0
            dictated = dictated or run >= PASTE_RUN
            last = now
            text.append(ch)
            out.write(ch)
            out.flush()
        elif dictated and clock() - last >= SUBMIT_AFTER_S:
            break
        else:
            sleep(0.02)
    out.write("\n")
    out.flush()
    return "".join(text)


def ask_line(prompt: str) -> str:
    """`read_line(prompt)` that never reads keys typed before the prompt
    opened. A failed flush raises, never returns an answer."""
    discard_typeahead()
    return read_line(prompt)
