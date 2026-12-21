"""`open "name"` on Windows, and instant commands in the Windows CLI.

The Windows CLI could not open anything ("open needs the Freefall app
client"), so "open brave" took a model turn per step (win, type, Return) and
the Return asked. Now the shell opens apps, folders and links
(act/launch_win.py), and a request that is an instant command (open, type,
scroll, press, browser shortcuts) runs without the model, through the safety
gate. No app is started here: the shell call is replaced.
"""

import asyncio
import sys

import pytest

from freefall import cli, instant
from freefall.act import launch_win
from freefall.act.executor import Executor
from freefall.act.launch_win import FOLDERS, NOT_FOUND, find_app, resolve
from freefall.act.quartz import DryRunBackend
from freefall.brain import Brain, BrainConfig
from freefall.brain.prompt import system_prompt
from freefall.capture.ring import FrameRing
from freefall.clock import SessionClock
from freefall.commands import parse_line
from freefall.decide.fake import FakeDecider
from freefall.open_links import REFUSED
from freefall.providers.fake import FakeProvider
from freefall.safety.gate import SafetyGate
from freefall.safety.killswitch import KillSwitch
from freefall.types import Frame

from brain_host import as_brain_host
from test_brain import DISPLAY

APPS = {
    "Brave": "Brave",
    "Google Chrome": "Chrome",
    "Google Chrome Canary": "ChromeCanary",
    "Microsoft Edge": "MSEdge",
    "Notepad": "Microsoft.WindowsNotepad_8wekyb3d8bbwe!App",
    "Visual Studio Code": "Microsoft.VisualStudioCode",
    "Sticky Notes": "Microsoft.MicrosoftStickyNotes!App",
}


@pytest.mark.parametrize(
    "name, app",
    [
        ("Brave", "Brave"),
        ("brave.exe", "Brave"),
        ("NOTEPAD", "Notepad"),
        ("chrome", "Google Chrome"),  # the shortest of the names that hold it
        ("edge", "Microsoft Edge"),
        ("visual studio", "Visual Studio Code"),
        ("notpad", "Notepad"),  # a close spelling
        ("notes", "Sticky Notes"),
        ("spotify", None),
        ("", None),
        ("bra", None),  # a fragment is not a name
    ],
)
def test_find_app(name, app):
    assert find_app(name, APPS) == app


def test_resolve_links_folders_and_apps(tmp_path):
    apps = lambda: APPS  # noqa: E731
    assert resolve("https://www.youtube.com", apps) == ("url", "https://www.youtube.com", "https://www.youtube.com")
    assert resolve("Downloads", apps)[:2] == ("folder", FOLDERS["downloads"])
    assert resolve("documents folder", apps)[:2] == ("folder", FOLDERS["documents"])
    assert resolve(str(tmp_path), apps)[:2] == ("folder", str(tmp_path))
    assert resolve("brave", apps) == ("app", "shell:AppsFolder\\Brave", "Brave")
    for bad, error in (("file:///C:/x", REFUSED), ("spotify", NOT_FOUND)):
        with pytest.raises(ValueError, match=error.split(":")[0]):
            resolve(bad, apps)
    exe = tmp_path / "run.exe"
    exe.write_bytes(b"MZ")
    with pytest.raises(ValueError, match="open_refused"):
        resolve(str(exe), apps)  # a file could be a program: never opened
    for share in ("\\\\server\\share", "//server/share"):
        with pytest.raises(ValueError, match="open_refused"):
            resolve(share, apps)  # refused before anything looks at it (no sign-in to that server)


def test_an_uninstaller_is_never_a_guess():
    apps = {"Uninstall Foo": "u", "Foo Help": "h"}
    assert find_app("foo", apps) == "Foo Help"
    assert find_app("foo", {"Uninstall Foo": "u"}) is None
    assert find_app("uninstall fooo", {"Uninstall Foo": "u"}) is None  # not by a close spelling either
    assert find_app("Uninstall Foo", apps) == "Uninstall Foo"  # named exactly, the gate saw that name


def test_a_stop_while_it_looks_opens_nothing(monkeypatch):
    started = []
    monkeypatch.setattr(launch_win, "resolve", lambda name: ("app", "shell:AppsFolder\\Brave", "Brave"))
    monkeypatch.setattr(launch_win.os, "startfile", started.append, raising=False)
    with pytest.raises(ValueError, match="stopped"):
        launch_win.open_target("brave", stopped=lambda: True)  # Esc twice while the Start menu was read
    assert started == []
    assert launch_win.open_target("brave") == ("app", "Brave") and started == ["shell:AppsFolder\\Brave"]


def test_an_unreadable_start_menu_is_an_os_error():
    def broken():
        raise RuntimeError("a COM error")  # pywintypes.com_error is no OSError

    with pytest.raises(OSError, match="open_failed"):
        resolve("brave", broken)


def test_the_windows_prompt_offers_open_when_the_cli_can_run_it():
    plain = system_prompt("norm1000", platform="windows")
    can = system_prompt("norm1000", platform="windows", can_open=True)
    assert 'open "Name"' not in plain and "Press win to open Start" in plain
    assert 'open "Name"' in can and "Press win to open Start" not in can
    assert system_prompt("pixels", platform="macos", can_open=True) == system_prompt("pixels", platform="macos")


@pytest.mark.skipif(sys.platform != "win32", reason="the shell launcher is Windows only")
def test_a_live_open_goes_to_the_shell(monkeypatch):
    opened = []
    monkeypatch.setattr(launch_win, "open_target", lambda name, stopped: opened.append(name) or ("app", "Brave"))
    ex = Executor(DryRunBackend(), SessionClock(), KillSwitch(), live=True)
    res = asyncio.run(ex.execute(parse_line('open "brave"'), None))
    assert opened == ["brave"] and res.error is None and (res.opened_kind, res.opened_app) == ("app", "Brave")

    def missing(name, stopped):
        raise ValueError(NOT_FOUND)

    monkeypatch.setattr(launch_win, "open_target", missing)
    res = asyncio.run(ex.execute(parse_line('open "nope"'), None))
    assert res.error == NOT_FOUND

    monkeypatch.setattr(launch_win, "open_target", lambda name, stopped: opened.append(name) or ("app", "Brave"))
    ex.killswitch.trigger("Esc twice")
    res = asyncio.run(ex.execute(parse_line('open "brave"'), None))
    assert opened == ["brave"] and res.error == "stopped by kill switch"  # nothing opened after the stop


# ------------------------------------------------ instant commands in the CLI
class Sink(Executor):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.sent: list[str] = []

    async def execute(self, cmd, frame):
        self.sent.append(cmd.raw)
        return await super().execute(cmd, frame)


def build(provider_calls):
    clock = SessionClock()
    ring = FrameRing()
    ring.push(Frame(b"\xff\xd8jpeg", 1280, 720, clock.now(), display=DISPLAY))
    decider = FakeDecider({"risk": 0, "step_done": 0.9})
    gate = SafetyGate(decider, platform="windows")
    sink = Sink(DryRunBackend(), clock, KillSwitch())
    provider = FakeProvider(script='done "x"\n')
    provider_calls.append(provider)
    brain = Brain(
        provider=provider,
        decider=decider,
        ring=ring,
        executor=sink,
        gate=gate,
        clock=clock,
        config=BrainConfig(max_turns=1, platform="windows", can_open=True),
        printer=lambda msg: None,
    )
    return brain, ring, sink


@pytest.fixture(autouse=True)
def windows_brain(monkeypatch):
    as_brain_host(monkeypatch, "windows")


@pytest.mark.parametrize(
    "text, line",
    [
        ("Scroll down.", "scroll 640 360 0 360"),
        ("new tab", None),  # browser only: no browser in front here
        ("press ctrl+t", "press control+t"),
        ('type "hello world"', 'type "hello world"'),
    ],
)
def test_instant_lines_run_without_the_model(text, line):
    calls = []
    brain, ring, sink = build(calls)
    intent = instant.match(text, platform="windows")
    if line is None:
        assert intent is None
        return
    result = asyncio.run(cli._run_instant(brain, ring, intent, lambda msg: None))
    assert sink.sent == [line] and result.status == "done"
    assert calls[0].calls == []  # no model call


def test_input_before_an_instant_command_waits_for_idle_then_runs():
    brain, ring, sink = build([])
    brain.interrupted.set()  # the user let go of the talk keys after the monitor started
    brain.user_idle = lambda: 5.0
    result = asyncio.run(cli._run_instant(brain, ring, instant.match("press ctrl+t", platform="windows"), print))
    assert sink.sent == ["press control+t"] and result.status == "done"


def test_a_stop_before_an_instant_command_is_a_stop_not_a_crash():
    brain, ring, sink = build([])
    brain.killswitch.trigger("Esc twice")
    result = asyncio.run(cli._run_instant(brain, ring, instant.match("press ctrl+t", platform="windows"), print))
    assert sink.sent == [] and result.status == "stopped"


def test_an_instant_command_that_cannot_be_planned_is_an_error():
    brain, ring, sink = build([])
    intent = instant.Intent("open", text="https://example.com/" + "a" * 10_000)
    result = asyncio.run(cli._run_instant(brain, ring, intent, print))
    assert result.status == "error" and "exceeds" in result.error and sink.sent == []


@pytest.mark.skipif(sys.platform != "win32", reason="reads the Windows foreground app")
def test_an_open_the_shell_does_not_know_goes_to_the_model(monkeypatch):
    def missing(name):
        raise ValueError(NOT_FOUND)

    monkeypatch.setattr(launch_win, "resolve", missing)
    assert asyncio.run(cli._instant_intent("open youtube")) is None
    monkeypatch.setattr(launch_win, "resolve", lambda name: ("app", "x", "Brave"))
    assert asyncio.run(cli._instant_intent("Open Brave.")).text == "Brave"
    assert asyncio.run(cli._instant_intent("open brave and search for cats")) is None  # a task, not a command
