"""`freefall run --moves-ok`: plain mouse moves by the user do not pause the
agent; clicks, drags, scrolls and keys still do. Without the flag a move is a
takeover as before. A fake brain: no input monitor, no OS input."""

import asyncio
from types import SimpleNamespace

from freefall import cli

KINDS = ("mouse_move", "mouse_down", "mouse_drag", "scroll", "key_down")


def takeovers(moves_ok):
    calls = []
    brain = SimpleNamespace(takeovers=0, interrupt=lambda reason, keycode=None, at=None: calls.append(reason))

    async def go():
        hook = cli.watch_user_input(brain, SimpleNamespace(), asyncio.get_running_loop(), moves_ok=moves_ok)
        for kind in KINDS:
            hook(kind, None, 1.0)
        await asyncio.sleep(0.01)  # the hook hands each event to the loop

    asyncio.run(go())
    return calls


def test_moves_ok_lets_plain_moves_through():
    assert takeovers(True) == ["user mouse_down", "user mouse_drag", "user scroll", "user key_down"]


def test_by_default_a_move_pauses_the_agent():
    assert takeovers(False) == [f"user {k}" for k in KINDS]


def test_the_flag_parses():
    run = cli.build_parser().parse_args
    assert run(["run", "--text", "x", "--moves-ok"]).moves_ok is True
    assert run(["run", "--text", "x"]).moves_ok is False
