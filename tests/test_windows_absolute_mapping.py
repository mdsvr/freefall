"""SendInput absolute coordinates land on the intended pixel across the virtual desktop.

Windows reads a MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK value n on an
axis as pixel origin + n * span // 65536. Each test fakes the virtual screen
and decodes the values the backend would send. Nothing reads the real desktop
or injects input.
"""

from __future__ import annotations

import pytest

from freefall.act import windows as W
from freefall.act.windows import normalize_absolute

# (left, top, right, bottom) of each monitor in virtual-screen pixels.
LAYOUTS = {
    # A 4K monitor at 150% scaling, left of a 1:1 1920x1080 primary.
    "4k-150-left": [(-3840, 0, 0, 2160), (0, 0, 1920, 1080)],
    # A 1920x1080 monitor right of a 2560x1440 primary, offset down.
    "1440p-plus-right": [(0, 0, 2560, 1440), (2560, 180, 4480, 1260)],
    # A 1920x1080 monitor stacked above the primary.
    "stacked-above": [(0, -1080, 1920, 0), (0, 0, 1920, 1080)],
    # Three monitors with negative origins on both axes.
    "three-wide": [(-1280, -200, 0, 824), (0, 0, 1920, 1080), (1920, -540, 5760, 1620)],
}


def virtual_screen(monitors):
    left, top = min(m[0] for m in monitors), min(m[1] for m in monitors)
    right, bottom = max(m[2] for m in monitors), max(m[3] for m in monitors)
    return left, top, right - left, bottom - top


def decode(n: int, origin: int, span: int) -> int:
    assert 0 <= n <= 65535
    return origin + n * span // 65536


def monitor_of(x: int, y: int, monitors):
    return next((i for i, (l, t, r, b) in enumerate(monitors) if l <= x < r and t <= y < b), None)


def move(screen, x: float, y: float) -> tuple[int, int]:
    backend = W.WindowsBackend.__new__(W.WindowsBackend)
    backend._virtual_screen = lambda: screen
    (inp,) = backend._move_inputs(x, y)
    assert inp.mi.dwFlags == W.MOUSEEVENTF_MOVE | W.MOUSEEVENTF_ABSOLUTE | W.MOUSEEVENTF_VIRTUALDESK
    return inp.mi.dx, inp.mi.dy


@pytest.mark.parametrize("name", sorted(LAYOUTS))
def test_every_pixel_centre_decodes_to_its_pixel(name):
    left, top, width, height = virtual_screen(LAYOUTS[name])
    for p in range(left, left + width):
        nx, _ = normalize_absolute(p + 0.5, top + 0.5, left, top, width, height)
        assert decode(nx, left, width) == p, (name, "x", p)
    for p in range(top, top + height):
        _, ny = normalize_absolute(left + 0.5, p + 0.5, left, top, width, height)
        assert decode(ny, top, height) == p, (name, "y", p)


@pytest.mark.parametrize("name", sorted(LAYOUTS))
def test_points_beside_a_shared_edge_stay_on_their_monitor(name):
    monitors = LAYOUTS[name]
    screen = virtual_screen(monitors)
    left, top, width, height = screen
    checked = 0
    for i, (l, t, r, b) in enumerate(monitors):
        # Both pixels on every side of the monitor, and both corners of each side.
        xs = {l, l + 1, r - 2, r - 1}
        ys = {t, t + 1, b - 2, b - 1}
        for x in xs:
            for y in ys:
                for fx, fy in ((0.5, 0.5), (0.0, 0.0), (0.999, 0.999)):
                    nx, ny = move(screen, x + fx, y + fy)
                    got = decode(nx, left, width), decode(ny, top, height)
                    assert got == (x, y), (name, i, x + fx, y + fy, got)
                    assert monitor_of(*got, monitors) == i
                    checked += 1
    assert checked == len(monitors) * 16 * 3


def test_the_4k_monitor_edge_point_does_not_cross_to_the_primary():
    monitors = LAYOUTS["4k-150-left"]
    screen = virtual_screen(monitors)
    assert screen == (-3840, 0, 5760, 2160)
    nx, ny = move(screen, -0.5, 539.5)  # last column of the left monitor
    assert (decode(nx, -3840, 5760), decode(ny, 0, 2160)) == (-1, 539)
    assert monitor_of(-1, 539, monitors) == 0
    nx, ny = move(screen, 0.5, 539.5)  # first column of the primary
    assert (decode(nx, -3840, 5760), decode(ny, 0, 2160)) == (0, 539)
    assert monitor_of(0, 539, monitors) == 1


def test_single_screen_corners_and_clamps():
    screen = (0, 0, 1920, 1080)
    corners = {(0, 0), (1919, 0), (0, 1079), (1919, 1079), (959, 539)}
    for x, y in corners:
        nx, ny = move(screen, x + 0.5, y + 0.5)
        assert (decode(nx, 0, 1920), decode(ny, 0, 1080)) == (x, y)
    # Beyond the virtual desktop: the nearest edge pixel, never past it.
    for point, want in (
        ((-50.0, -50.0), (0, 0)),
        ((5000.0, 5000.0), (1919, 1079)),
        ((1920.0, 1080.0), (1919, 1079)),
        ((-0.001, 540.5), (0, 540)),
    ):
        nx, ny = move(screen, *point)
        assert 0 <= nx <= 65535 and 0 <= ny <= 65535
        assert (decode(nx, 0, 1920), decode(ny, 0, 1080)) == want, point


def test_matches_the_rust_client_values():
    # clients/windows/src/keys.rs: absolute(0.0, 0, 1920) == 17,
    # absolute(1919.9, 0, 1920) == 65519, absolute(-1920.0, -1920, 3840) == 9.
    assert normalize_absolute(0.0, 0.0, 0, 0, 1920, 1920)[0] == 17
    assert normalize_absolute(1919.9, 0.0, 0, 0, 1920, 1920)[0] == 65519
    assert normalize_absolute(-1920.0, 0.0, -1920, 0, 3840, 1)[0] == 9


def test_an_empty_or_one_pixel_axis_is_safe():
    assert normalize_absolute(5.0, 5.0, 0, 0, 0, 0) == (0, 0)
    nx, ny = normalize_absolute(3.0, -3.0, 0, 0, 1, 1)
    assert (decode(nx, 0, 1), decode(ny, 0, 1)) == (0, 0)
