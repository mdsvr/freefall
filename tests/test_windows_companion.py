"""The Windows companion: a 3D puppy that shows Freefall is running.

The frames are drawn with Pillow from the sprite sheets
(scripts/render_companion.py), so they are checked on any OS. On Windows the
layered window is created hidden: its styles must keep it out of Freefall's
way (never focused, click-through, no taskbar button, not in captures). It is
never shown here.
"""

import sys

import pytest
from PIL import Image

from freefall.companion import DOG_X, DOG_Y, HEIGHT, SPRITE, STATES, WIDTH, Look, premultiplied_bgra


@pytest.fixture(scope="module")
def look():
    return Look()


def test_every_state_has_a_looping_sheet(look):
    for state in STATES:
        frames = look.sheets[state]
        assert len(frames) >= 12, state
        assert all(f.size == (SPRITE, SPRITE) for f in frames)
        # The puppy is in every frame, and frames differ (it moves).
        assert all(f.getchannel("A").getbbox() for f in frames)
        assert len({f.tobytes() for f in frames}) > len(frames) // 2, state


@pytest.mark.parametrize("state", list(STATES))
def test_a_frame_has_the_puppy_and_the_bubble(look, state):
    img = look.frame(state, 0.7)
    assert img.size == (WIDTH, HEIGHT) and img.mode == "RGBA"
    dog = img.crop((DOG_X, DOG_Y, DOG_X + SPRITE, DOG_Y + SPRITE)).getchannel("A")
    assert dog.getbbox() is not None
    bubble = img.crop((0, 0, DOG_X, HEIGHT)).getchannel("A")
    assert bubble.getbbox() is not None
    # The corners stay transparent: the window is no bigger than what it shows.
    assert img.getpixel((0, 0))[3] == 0 and img.getpixel((WIDTH - 1, HEIGHT - 1))[3] == 0


def test_an_unknown_state_shows_idle(look):
    assert look.frame("???", 0.0).tobytes() == look.frame("idle", 0.0).tobytes()


def test_the_puppy_moves_over_time(look):
    assert look.frame("working", 0.0).tobytes() != look.frame("working", 0.3).tobytes()


def test_premultiplied_bgra():
    img = Image.new("RGBA", (2, 1))
    img.putpixel((0, 0), (200, 100, 50, 128))
    img.putpixel((1, 0), (255, 255, 255, 0))
    b, g, r, a, *rest = premultiplied_bgra(img)
    assert (r, g, b, a) == (100, 50, 25, 128)
    assert rest == [0, 0, 0, 0]  # fully transparent is black in a layered window


@pytest.mark.skipif(sys.platform != "win32", reason="layered windows are Windows only")
def test_the_window_stays_out_of_the_way(look):
    import ctypes

    from freefall.companion import Overlay

    overlay = Overlay(WIDTH, HEIGHT)
    try:
        u = ctypes.WinDLL("user32")
        u.GetWindowLongPtrW.restype = ctypes.c_ssize_t
        ex = u.GetWindowLongPtrW(overlay.hwnd, -20)  # GWL_EXSTYLE
        for flag in (0x80000, 0x20, 0x80, 0x08000000, 0x8):  # layered, transparent, tool, no-activate, topmost
            assert ex & flag, hex(flag)
        affinity = ctypes.c_uint()
        assert u.GetWindowDisplayAffinity(overlay.hwnd, ctypes.byref(affinity))
        assert affinity.value == 0x11  # WDA_EXCLUDEFROMCAPTURE
        assert overlay.update(look.frame("listening", 0.0), -32000, -32000)
        assert not u.IsWindowVisible(overlay.hwnd)  # never shown by the test
    finally:
        overlay.close()
