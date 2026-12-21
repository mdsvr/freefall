"""Freefall's companion on Windows: a little 3D puppy in the corner of the screen.

It shows that Freefall is running and what it is doing: asleep while the model
loads, waiting, listening (the Freefall window is in front, ready for your
words), working, asking you something, done or stuck. The puppy is pre-rendered
3D (scripts/render_companion.py writes the sprite sheets next to this file),
so it needs only Pillow and ctypes at runtime.

The window never gets in Freefall's way. It never takes focus
(WS_EX_NOACTIVATE), clicks pass through it to the app below
(WS_EX_TRANSPARENT), it is left out of screen captures
(WDA_EXCLUDEFROMCAPTURE) so the model never sees it, and it has no taskbar
button (WS_EX_TOOLWINDOW). It is a per-pixel-alpha layered window, so the
puppy's soft edges blend with whatever is behind it.

    companion = Companion(lambda: "idle")  # any callable that returns a state
    companion.start()                      # a daemon thread owns the window
"""

from __future__ import annotations

import ctypes
import math
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path
from typing import Callable

from PIL import Image, ImageChops, ImageDraw, ImageFont

HERE = Path(__file__).resolve().parent
SPRITE = 160  # frame size in the sprite sheets
# State: (title, hint, accent colour). The hint is the second line of the bubble.
STATES = {
    "sleeping": ("Waking up...", "loading the model", (150, 156, 170)),
    "idle": ("Ready", "Ctrl+Space, then speak", (90, 140, 230)),
    "listening": ("I'm listening!", "say what to do", (40, 190, 110)),
    "working": ("On it", "hands off for a moment", (60, 130, 250)),
    "asking": ("Can I go ahead?", "say yes or no", (245, 165, 35)),
    "done": ("Done!", "what's next?", (40, 190, 110)),
    "failed": ("I got stuck", "see the Freefall window", (230, 80, 80)),
}
# States whose hint shows how long they have lasted, instead of STATES' hint.
TIMED = {"sleeping": "loading the model", "working": "hands off"}
FPS = 15
LINE_H = 15  # hint lines in the bubble
MAX_LINES = 4
SPRITE_FPS = 12
BUBBLE_W = 210
MARGIN_TOP = 26
MARGIN_RIGHT = 30
DOG_OVERLAP = 22  # the sprite's empty left margin, under the bubble's tail
WIDTH = BUBBLE_W - DOG_OVERLAP + SPRITE + MARGIN_RIGHT
HEIGHT = MARGIN_TOP + SPRITE
DOG_X, DOG_Y = BUBBLE_W - DOG_OVERLAP, MARGIN_TOP
HEAD = (DOG_X + 80, DOG_Y + 60)  # the puppy's head in the canvas, for the effects


def _font(names: tuple[str, ...], size: int):
    for name in names:
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default(size)


class Look:
    """Draws one frame of the companion: the speech bubble, the puppy and a
    small effect per state. Pure Pillow, so it is tested on any OS."""

    def __init__(self, folder: Path = HERE):
        self.sheets = {}
        for state in STATES:
            sheet = Image.open(folder / f"{state}.png").convert("RGBA")
            n = sheet.width // SPRITE
            self.sheets[state] = [sheet.crop((i * SPRITE, 0, (i + 1) * SPRITE, SPRITE)) for i in range(n)]
        self.title_font = _font(("seguisb.ttf", "segoeuib.ttf", "arialbd.ttf"), 15)
        self.hint_font = _font(("segoeui.ttf", "arial.ttf"), 12)
        self.mark_font = _font(("seguisb.ttf", "arialbd.ttf"), 22)
        self._bubbles: dict[tuple[str, str, str], tuple[Image.Image, int]] = {}
        self._dot = (0, 0)  # the centre of the bubble's status dot in the last frame

    def bubble(self, state: str, title: str, hint: str) -> tuple[Image.Image, int]:
        """The speech bubble for a state, right-aligned to point at the puppy,
        and its left edge."""
        key = (state, title, hint)
        if key in self._bubbles:
            return self._bubbles[key]
        if len(self._bubbles) > 64:  # the clock in the hint makes a new one each second
            self._bubbles.clear()
        accent = STATES[state][2]
        img = Image.new("RGBA", (BUBBLE_W, HEIGHT))
        d = ImageDraw.Draw(img)
        lines = self.wrap(d, hint, BUBBLE_W - 52)
        text_w = max(
            [d.textlength(title, font=self.title_font)] + [d.textlength(x, font=self.hint_font) for x in lines]
        )
        w = int(min(BUBBLE_W - 8, text_w + 42))
        x0, y0, x1 = BUBBLE_W - 14 - w, MARGIN_TOP + 22, BUBBLE_W - 14
        y1 = y0 + 52 + LINE_H * (len(lines) - 1)
        # Shadow, the tail toward the puppy, the bubble, then the tail's inside
        # again over the bubble's border so the two read as one outline.
        white, edge = (255, 255, 255, 245), (*accent, 255)
        d.rounded_rectangle((x0 + 1, y0 + 3, x1 + 1, y1 + 3), 14, fill=(0, 0, 0, 45))
        d.polygon([(x1 - 4, y0 + 16), (x1 + 13, y0 + 26), (x1 - 4, y0 + 34)], fill=white, outline=edge, width=2)
        d.rounded_rectangle((x0, y0, x1, y1), 14, fill=white, outline=edge, width=2)
        d.polygon([(x1 - 3, y0 + 19), (x1 + 8, y0 + 26), (x1 - 3, y0 + 31)], fill=white)
        d.ellipse((x0 + 12, y0 + 13, x0 + 22, y0 + 23), fill=(*accent, 255))
        d.text((x0 + 30, y0 + 8), title, font=self.title_font, fill=(31, 36, 48, 255))
        for i, line in enumerate(lines):
            d.text((x0 + 30, y0 + 29 + LINE_H * i), line, font=self.hint_font, fill=(100, 106, 120, 255))
        self._bubbles[key] = img, x0
        return img, x0

    def wrap(self, d: ImageDraw.ImageDraw, text: str, width: int) -> list[str]:
        """`text` in lines of at most `width` pixels, MAX_LINES of them ("…" when cut)."""
        lines: list[str] = []
        for word in text.split():
            if lines and d.textlength(f"{lines[-1]} {word}", font=self.hint_font) <= width:
                lines[-1] += " " + word
            else:
                lines.append(word)
        if len(lines) > MAX_LINES:
            lines = lines[:MAX_LINES]
            lines[-1] = lines[-1].rstrip(".,;: ") + "…"
        return lines or [""]

    def frame(self, state: str, t: float, message: str | None = None) -> Image.Image:
        """The whole canvas `t` seconds into a state. `message` (what Freefall
        says to the user) takes the place of the state's hint."""
        if state not in STATES:
            state = "idle"
        title, hint, _ = STATES[state]
        if state == "working":
            title += "." * (1 + int(t * 3) % 3)
        if message:
            hint = message
        elif state in TIMED:
            # A running clock: the puppy is busy, not stuck.
            hint = f"{TIMED[state]} · {int(t) // 60}:{int(t) % 60:02d}"
        canvas = Image.new("RGBA", (WIDTH, HEIGHT))
        bubble, left = self.bubble(state, title, hint)
        canvas.alpha_composite(bubble)
        self._dot = (left + 17, MARGIN_TOP + 40)
        frames = self.sheets[state]
        canvas.alpha_composite(frames[int(t * SPRITE_FPS) % len(frames)], (DOG_X, DOG_Y))
        self.effect(canvas, state, t)
        return canvas

    def effect(self, canvas: Image.Image, state: str, t: float) -> None:
        d = ImageDraw.Draw(canvas)
        hx, hy = HEAD
        accent = STATES[state][2]
        if state == "listening":
            # Sound waves reaching the puppy's ear, and a pulsing "mic on" dot.
            for i in range(3):
                k = (t * 0.9 + i / 3) % 1.0
                r = 14 + 26 * k
                a = int(200 * (1 - k))
                box = (hx + 58 - r, hy - 40 - r, hx + 58 + r, hy - 40 + r)
                d.arc(box, 200, 250, fill=(*accent, a), width=3)
            self._pulse(d, accent, 0.5 + 0.5 * math.sin(t * 6))
        elif state == "sleeping":
            for i in range(3):
                k = (t * 0.35 + i / 3) % 1.0
                a = int(230 * math.sin(math.pi * k))
                size = 10 + int(10 * k)
                font = _font(("seguisb.ttf", "arialbd.ttf"), size)
                d.text((hx + 40 + 22 * k, hy - 30 - 40 * k), "z", font=font, fill=(110, 120, 150, a))
        elif state == "asking":
            bob = 3 * math.sin(t * 5)
            d.text((hx + 52, hy - 70 + bob), "?", font=self.mark_font, fill=(*accent, 255), stroke_width=2,
                   stroke_fill=(255, 255, 255, 255))  # fmt: skip
            self._pulse(d, accent, 0.5 + 0.5 * math.sin(t * 8))
        elif state == "done":
            for i, (dx, dy) in enumerate(((-58, -52), (56, -60), (66, -6), (-66, 0))):
                k = (t * 1.2 + i / 4) % 1.0
                s = 2 + 5 * math.sin(math.pi * k)
                x, y = hx + dx, hy + dy
                d.polygon(
                    [(x, y - s * 2), (x + s * 0.6, y), (x, y + s * 2), (x - s * 0.6, y)], fill=(255, 205, 60, 230)
                )
                d.polygon(
                    [(x - s * 2, y), (x, y - s * 0.6), (x + s * 2, y), (x, y + s * 0.6)], fill=(255, 205, 60, 230)
                )
        elif state == "working":
            for i in range(3):  # little motion dashes behind the hopping puppy
                k = (t * 2 + i / 3) % 1.0
                y = hy + 40 + i * 14
                d.line((hx + 62 + 18 * k, y, hx + 74 + 18 * k, y), fill=(*accent, int(160 * (1 - k))), width=3)

    def _pulse(self, d: ImageDraw.ImageDraw, accent: tuple, pulse: float) -> None:
        """The bubble's status dot breathes: a halo that grows and fades."""
        (cx, cy), r = self._dot, 5 + 4 * pulse
        d.ellipse((cx - r, cy - r, cx + r, cy + r), outline=(*accent, int(200 * (1 - pulse))), width=2)


def premultiplied_bgra(img: Image.Image) -> bytes:
    """RGBA to the premultiplied BGRA a layered window takes."""
    r, g, b, a = img.split()
    rgb = ImageChops.multiply(Image.merge("RGB", (r, g, b)), Image.merge("RGB", (a, a, a)))
    return Image.merge("RGBA", (*rgb.split(), a)).tobytes("raw", "BGRA")


# ----------------------------------------------------------------- the window
WS_POPUP = 0x80000000
WS_EX_TOPMOST, WS_EX_TRANSPARENT, WS_EX_TOOLWINDOW = 0x8, 0x20, 0x80
WS_EX_LAYERED, WS_EX_NOACTIVATE = 0x80000, 0x08000000
SW_SHOWNOACTIVATE, SW_HIDE = 4, 0
SWP_NOSIZE, SWP_NOMOVE, SWP_NOACTIVATE, SWP_SHOWWINDOW = 0x1, 0x2, 0x10, 0x40
HWND_TOPMOST = -1
ULW_ALPHA = 2
WDA_EXCLUDEFROMCAPTURE = 0x11


class _BlendFunction(ctypes.Structure):
    _fields_ = [
        ("op", ctypes.c_ubyte),
        ("flags", ctypes.c_ubyte),
        ("alpha", ctypes.c_ubyte),
        ("format", ctypes.c_ubyte),
    ]


class _BitmapInfoHeader(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", ctypes.c_long), ("biHeight", ctypes.c_long),
                ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", ctypes.c_long),
                ("biYPelsPerMeter", ctypes.c_long), ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD)]  # fmt: skip


class Overlay:
    """A click-through, never-focused, capture-excluded layered window of a
    fixed size, created hidden on the calling thread (which must pump its
    messages: `pump`)."""

    def __init__(self, width: int, height: int):
        self.width, self.height = width, height
        u = self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        g = self.gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
        H = wintypes.HANDLE
        u.CreateWindowExW.restype = wintypes.HWND
        u.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                      ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND,
                                      wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]  # fmt: skip
        u.GetDC.restype, u.GetDC.argtypes = H, [wintypes.HWND]
        u.ReleaseDC.argtypes = [wintypes.HWND, H]
        u.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        u.DestroyWindow.argtypes = [wintypes.HWND]
        u.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                   ctypes.c_int, wintypes.UINT]  # fmt: skip
        u.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
        u.UpdateLayeredWindow.argtypes = [wintypes.HWND, H, ctypes.POINTER(wintypes.POINT),
                                          ctypes.POINTER(wintypes.SIZE), H, ctypes.POINTER(wintypes.POINT),
                                          wintypes.DWORD, ctypes.POINTER(_BlendFunction), wintypes.DWORD]  # fmt: skip
        u.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT,
                                   wintypes.UINT]  # fmt: skip
        u.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
        u.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
        g.CreateCompatibleDC.restype, g.CreateCompatibleDC.argtypes = H, [H]
        g.CreateDIBSection.restype = H
        g.CreateDIBSection.argtypes = [H, ctypes.c_void_p, wintypes.UINT, ctypes.POINTER(ctypes.c_void_p), H,
                                       wintypes.DWORD]  # fmt: skip
        g.SelectObject.restype, g.SelectObject.argtypes = H, [H, H]
        g.DeleteObject.argtypes = [H]
        g.DeleteDC.argtypes = [H]
        ex = WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TOPMOST
        # A system class: a layered window draws only what UpdateLayeredWindow gives it.
        self.hwnd = u.CreateWindowExW(ex, "STATIC", "Freefall companion", WS_POPUP, 0, 0, width, height,
                                      None, None, None, None)  # fmt: skip
        if not self.hwnd:
            raise OSError(f"companion window: error {ctypes.get_last_error()}")
        u.SetWindowDisplayAffinity(self.hwnd, WDA_EXCLUDEFROMCAPTURE)  # Windows 10 2004+; else it shows in captures
        self.screen_dc = u.GetDC(None)
        self.mem_dc = g.CreateCompatibleDC(self.screen_dc)
        header = _BitmapInfoHeader(ctypes.sizeof(_BitmapInfoHeader), width, -height, 1, 32, 0, 0, 0, 0, 0, 0)
        self.bits = ctypes.c_void_p()
        self.bitmap = g.CreateDIBSection(self.mem_dc, ctypes.byref(header), 0, ctypes.byref(self.bits), None, 0)
        if not self.bitmap:
            self.close()
            raise OSError("companion bitmap")
        self.old = g.SelectObject(self.mem_dc, self.bitmap)
        self.x = self.y = 0

    def update(self, img: Image.Image, x: int, y: int) -> bool:
        data = premultiplied_bgra(img)
        ctypes.memmove(self.bits, data, len(data))
        self.x, self.y = x, y
        blend = _BlendFunction(0, 0, 255, 1)  # AC_SRC_OVER, AC_SRC_ALPHA
        ok = self.user32.UpdateLayeredWindow(
            self.hwnd, self.screen_dc, ctypes.byref(wintypes.POINT(x, y)),
            ctypes.byref(wintypes.SIZE(self.width, self.height)), self.mem_dc, ctypes.byref(wintypes.POINT(0, 0)),
            0, ctypes.byref(blend), ULW_ALPHA,
        )  # fmt: skip
        return bool(ok)

    def show(self) -> None:
        self.user32.ShowWindow(self.hwnd, SW_SHOWNOACTIVATE)
        self.keep_on_top()

    def keep_on_top(self) -> None:
        self.user32.SetWindowPos(self.hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)

    def pump(self) -> None:
        msg = wintypes.MSG()
        while self.user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):  # PM_REMOVE
            self.user32.TranslateMessage(ctypes.byref(msg))
            self.user32.DispatchMessageW(ctypes.byref(msg))

    def close(self) -> None:
        g, u = self.gdi32, self.user32
        if getattr(self, "old", None):
            g.SelectObject(self.mem_dc, self.old)
            self.old = None
        if getattr(self, "bitmap", None):
            g.DeleteObject(self.bitmap)
            self.bitmap = None
        if getattr(self, "mem_dc", None):
            g.DeleteDC(self.mem_dc)
            self.mem_dc = None
        if getattr(self, "screen_dc", None):
            u.ReleaseDC(None, self.screen_dc)
            self.screen_dc = None
        if self.hwnd:
            u.DestroyWindow(self.hwnd)
            self.hwnd = None


def corner(above: int = 388) -> tuple[int, int]:
    """Bottom-right of the work area, `above` pixels up (the Freefall Live
    window sits below it)."""
    rect = wintypes.RECT()
    ctypes.WinDLL("user32").SystemParametersInfoW(0x30, 0, ctypes.byref(rect), 0)  # SPI_GETWORKAREA
    return rect.right - WIDTH - 4, max(rect.top, rect.bottom - above - HEIGHT)


class Companion:
    """The companion window on its own daemon thread. `state` is called about
    FPS times a second and returns a key of STATES (anything else shows idle),
    or (key, message): what Freefall says to the user, shown in the bubble."""

    def __init__(self, state: Callable[[], str], position: Callable[[], tuple[int, int]] = corner):
        self.state = state
        self.position = position
        self.ready = threading.Event()
        self.error: Exception | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> Companion:
        if sys.platform == "win32":
            self._thread = threading.Thread(target=self._run, name="freefall-companion", daemon=True)
            self._thread.start()
            self.ready.wait(5)
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(2)

    def _run(self) -> None:
        overlay = None
        try:
            # Physical pixels on any display scale, so the sprite is never blurred.
            ctypes.WinDLL("user32").SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
            look = Look()
            overlay = Overlay(WIDTH, HEIGHT)
            shown, since, last_top = None, time.monotonic(), 0.0
            while not self._stop.is_set():
                tick = time.monotonic()
                try:
                    state = self.state()
                except Exception:
                    state = "idle"
                state, message = state if isinstance(state, tuple) else (state, None)
                if state != shown:
                    shown, since = state, tick
                overlay.update(look.frame(state, tick - since, message), *self.position())
                if not self.ready.is_set():
                    overlay.show()
                    self.ready.set()
                if tick - last_top > 2.0:  # another topmost window may have covered it
                    overlay.keep_on_top()
                    last_top = tick
                overlay.pump()
                time.sleep(max(0.0, 1 / FPS - (time.monotonic() - tick)))
        except Exception as exc:  # the companion is a nicety: Freefall runs without it
            self.error = exc
        finally:
            self.ready.set()
            if overlay is not None:
                overlay.close()


if __name__ == "__main__":
    # Preview: cycle through every state, 4 s each.
    order = list(STATES)
    t0 = time.monotonic()
    c = Companion(lambda: order[int((time.monotonic() - t0) / 4) % len(order)]).start()
    print("companion:", c.error or "on screen; Ctrl+C to quit")
    try:
        while c.error is None:
            time.sleep(0.5)
    except KeyboardInterrupt:
        c.stop()
