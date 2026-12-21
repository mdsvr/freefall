"""Freefall Live for Windows: say (with Wispr Flow) or type a request, and Freefall does it.

The Mac app's flow on Windows, around `freefall run --live`:
- Ctrl+Space brings this window forward from any app (the Mac's talk shortcut).
  Hold Wispr Flow's push-to-talk key and speak: the request runs by itself a
  moment after Wispr Flow types it (freefall.safety.terminal.read_line). Typed
  requests run on Enter. Whatever arrives while a task runs is dropped.
- The app you were using comes back to the front and Freefall acts in it with the
  real mouse and keyboard. This window steps aside, out of the screenshots.
- When Freefall must ask first (sending, deleting, paying, passwords, or typing
  where it cannot tell which field has focus), this window comes forward:
  say or type yes or no.
- Esc twice stops a task. Clicking or typing while it acts pauses it; moving the
  mouse is fine.
- A little 3D puppy in the bottom-right corner (freefall.companion) shows that
  Freefall is running and what it is doing: asleep while the model loads, ready,
  listening (this window is in front), working, asking, done or stuck.

Needs a classic console window (conhost): only one can be brought forward for a
question. `Freefall Live.cmd` starts it that way.
"""

import ctypes
import difflib
import http.client
import json
import msvcrt
import queue
import re
import os
import subprocess
import sys
import threading
import time
import urllib.request
from ctypes import wintypes
from pathlib import Path

import pywintypes
import win32api
import win32con
import win32job

from freefall._win32 import OUR_TAG
from freefall.act.focus import WindowsFrontApp
from freefall.act.launch_win import resolve, start_apps
from freefall import companion as puppy
from freefall.companion import Companion
from freefall.safety.terminal import ask_line, discard_typeahead, read_line

ROOT = Path(r"D:\Freefall")
DATA = Path(r"D:\freefall_data")
CONSENT = DATA / "live-consent.json"
OLLAMA_DIR = Path(r"D:\Programs\Ollama")
# The CUDA runtime this GPU's driver (CUDA 13) uses. Ollama gives GPU discovery
# about 90 s per library; reading ~1 GB of DLLs cold from the USB drive took
# longer on 2026-12-20, so Ollama fell back to Vulkan and ran on the CPU (about
# 90 s per turn). The DLLs are read once first, and only this library is probed.
CUDA_LIB = OLLAMA_DIR / "lib" / "ollama" / "cuda_v13"
MODEL = "qwen3-vl:4b-instruct"
OLLAMA = "http://127.0.0.1:11434"

WISPR_CONFIG = Path(os.environ.get("APPDATA", "")) / "Wispr Flow" / "config.json"


def wispr_talk_codes() -> list[int]:
    """Wispr Flow's push-to-talk key codes ([163] is Right Ctrl), read from its settings."""
    try:
        shortcuts = json.loads(WISPR_CONFIG.read_text(encoding="utf-8"))["prefs"]["user"]["shortcuts"]
        return [int(c) for c in next(k for k, v in shortcuts.items() if v == "ptt").split("+")]
    except (OSError, ValueError, KeyError, StopIteration, TypeError, AttributeError):
        return [163]  # Wispr Flow's default on Windows


WISPR_CODES = wispr_talk_codes()
HELP = """Freefall Live
- Hold V and speak, from any app; let go when you are done. Freefall hears it
  (through Wispr Flow) and does it in the app you were in. A quick tap of V
  still types a v.
- Or click this window and type a request, then press Enter.
- Freefall goes back to the app you were in and does it there. While the puppy
  says "On it", moving the mouse is fine; clicking or typing pauses it.
- If it must ask first, this window comes forward: say or type yes or no.
- Esc twice stops a task. Type quit (or close this window) to close Freefall and
  Ollama with it.
"""
# The puppy's hints name the keys this PC uses.
puppy.STATES["idle"] = ("Ready", "hold V and speak", puppy.STATES["idle"][2])
puppy.STATES["listening"] = ("I'm listening!", "speak, then let go of V", puppy.STATES["listening"][2])
# Asking covers a confirmation (yes or no) and a question Freefall asks back.
puppy.STATES["asking"] = ("Over to you", "hold V and say yes or no", puppy.STATES["asking"][2])

MOD_CONTROL, MOD_NOREPEAT, VK_SPACE, WM_HOTKEY = 0x2, 0x4000, 0x20, 0x312
SW_SHOWMINNOACTIVE, SW_SHOWNOACTIVATE = 7, 4

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.GetConsoleWindow.restype = wintypes.HWND
user32.GetForegroundWindow.restype = wintypes.HWND
for name in ("ShowWindow", "IsWindow", "GetClassNameW", "SetWindowPos"):
    getattr(user32, name).argtypes = {
        "ShowWindow": [wintypes.HWND, ctypes.c_int],
        "IsWindow": [wintypes.HWND],
        "GetClassNameW": [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int],
        "SetWindowPos": [wintypes.HWND, wintypes.HWND] + [ctypes.c_int] * 4 + [wintypes.UINT],
    }[name]

front = WindowsFrontApp()
console = kernel32.GetConsoleWindow()
busy = threading.Event()  # a task is running
loading = threading.Event()  # Ollama or the model is starting
finished: tuple[str, float] | None = None  # ("done", "asking" or "failed", when) of the last task
consent_asked = threading.Event()  # the first-run "Allow Freefall...?" question is open
problem = threading.Event()  # Freefall cannot take requests (no model, not allowed): see this window
last_app = None  # the window the user was in before coming to this one
SHOW_RESULT_S = 6.0
TASK_LIMIT_S = 300  # a task still running after this is stuck (Freefall's own limit is 120 s)


# ---------------------------------------------------------------- talking back
# What Freefall says (its `say` lines and the result) is shown in the puppy's
# bubble and spoken with Windows' own voice, briefly; the whole text stays in
# this window. Holding V to talk stops the voice. The last exchanges go with
# the next request (--context), so "now open it" or "I told you" makes sense.
SAY = re.compile(r'\]\s+say: "(.*)"\s*$')
RESULT = re.compile(r"\]\s+result: (\w+) after [^:]*?(?:: (.*?))?(?: \[(.*)\])?\s*$")
COMMAND_ECHO = re.compile(r'^(open|type|scroll|press|click|double)\b.*\((ok|ok, simulated)\)$')
MESSAGE_S = 30.0  # how long the bubble shows what Freefall said
HISTORY = 6  # lines of conversation sent with a request
message: tuple[str, float] | None = None
history: list[str] = []


class Voice:
    """Windows' built-in text to speech (SAPI) on its own thread: offline, no setup."""

    def __init__(self):
        self.q: queue.Queue[str] = queue.Queue()
        threading.Thread(target=self._run, name="voice", daemon=True).start()

    def say(self, text: str) -> None:
        self.q.put(text)

    def stop(self) -> None:
        self.q.put("")

    def _run(self) -> None:
        try:
            import pythoncom
            import win32com.client

            pythoncom.CoInitialize()
            voice = win32com.client.Dispatch("SAPI.SpVoice")
        except Exception:
            return  # no voice: the bubble and this window still show the words
        while True:
            text = self.q.get()
            try:
                # Async, cut off what was being said ("" only stops), and plain
                # text: a "<" read as SAPI XML raised and ended this thread.
                voice.Speak(text, 1 | 2 | 16)
            except Exception:
                pass


voice = Voice()


def spoken(text: str) -> str:
    """The first two sentences, at most 200 characters: speech is slow to listen to."""
    sentences = re.split(r"(?<=[.!?])\s+", text.strip())
    return " ".join(sentences[:2])[:200]


def tell(text: str) -> None:
    """Freefall says `text` to the user: bubble, voice, and the conversation."""
    global message
    text = text.strip()
    if not text:
        return
    message = (text, time.monotonic())
    history.append(f"Freefall: {text[:300]}")
    voice.say(spoken(text))


def relay(stream, said: list[str], outcome: list) -> None:
    """Copy the task's output to this window as it comes (a confirmation's
    prompt has no line end), and pick out what Freefall says and how it ended."""
    import codecs

    decode = codecs.getincrementaldecoder("utf-8")("replace")
    line = ""
    while chunk := stream.read1(4096):
        text = decode.decode(chunk)
        sys.stdout.write(text)
        sys.stdout.flush()
        line += text
        *done, line = line.split("\n")
        for row in done:
            if m := SAY.search(row):
                said.append(m.group(1))
                tell(m.group(1))
            elif m := RESULT.search(row):
                outcome[:] = [m.group(1), m.group(2) or "", m.group(3) or ""]


def reply_after(status: str, summary: str, error: str, said: list[str]) -> None:
    """What Freefall tells the user when a task ends, unless it already said it."""
    if status == "done":
        if COMMAND_ECHO.match(summary) and not said:
            tell("Done: " + re.sub(r"\s*\((ok|ok, simulated)\)", "", summary).replace('"', ""))  # "Done: open Brave"
        elif summary and not COMMAND_ECHO.match(summary) and summary not in said:
            tell(summary)
        elif not said:
            tell("Done.")
    elif status == "asked":
        if summary and summary not in said:
            tell(summary)
    elif status == "unverified":  # "result: unverified ...; model claimed: X": X may not have happened
        tell(f"I'm not sure that worked. {summary}".strip())
    else:
        why = re.sub(r"^[a-z_]+: ", "", error or summary)  # "open_not_found: no app..." -> "no app..."
        tell(f"I couldn't finish that. {why}".strip())


def companion_state():
    """What the puppy shows, and what Freefall said (for a while). A
    confirmation brings this window forward during a task, so a task with
    this window in front is asking."""
    now = time.monotonic()
    in_front = user32.GetForegroundWindow() == console
    said_last, last = message, finished  # read once: other threads set them to None
    said = said_last[0] if said_last and now - said_last[1] < MESSAGE_S else None
    if loading.is_set():  # also a retry after a problem
        return "sleeping"
    if problem.is_set():
        return "failed", said
    if consent_asked.is_set():
        return "asking"
    if busy.is_set():
        return ("asking" if in_front else "working"), said
    if last and (last[0] == "asking" or now - last[1] < SHOW_RESULT_S):
        return last[0], said
    return ("listening" if in_front else "idle"), said


def class_name(hwnd) -> str:
    buf = ctypes.create_unicode_buffer(128)
    user32.GetClassNameW(hwnd, buf, 128)
    return buf.value


# The taskbar and Alt+Tab are in front for a moment on the way to this window.
SHELL = {"Shell_TrayWnd", "Shell_SecondaryTrayWnd", "XamlExplorerHostIslandWindow", "ForegroundStaging",
         "MultitaskingViewFrame"}


def remember(hwnd) -> None:
    """Record the user's app, never this window, the taskbar or Wispr Flow's own windows."""
    global last_app
    if not hwnd or hwnd == console or class_name(hwnd) in SHELL:
        return
    pid = front._pid_of(hwnd)
    if pid and (front.bundle_id(pid) or "").startswith("wispr flow"):
        return
    last_app = hwnd


def track_last_app() -> None:
    while True:
        remember(user32.GetForegroundWindow())
        time.sleep(0.25)


# Hold V to talk. A tap (released within HOLD_S) types a v as always; held,
# this window comes forward and Wispr Flow's talk key is held for as long as V
# is, so Wispr types what was said here, and read_line enters it. V with Ctrl,
# Alt, Win or Shift, keys programs send (Freefall's own carry OUR_TAG; Wispr's
# typing, a password manager's), and V while a task runs pass untouched, except
# when the task asks in this window: then hold V and say yes or no.
VK_V, HOLD_S = 0x56, 0.35
WH_KEYBOARD_LL, LLKHF_INJECTED, LLKHF_UP = 13, 0x10, 0x80
MODIFIERS = (0x10, 0x11, 0x12, 0x5B, 0x5C)  # Shift, Ctrl, Alt, left and right Win
# mode: idle | pending (V down, tap or hold?) | talking | dropped (V still down
# as a task started: nothing to do when it comes up). held: V is down.
v_state = {"mode": "idle", "timer": None, "scan": 0x2F, "held": False}
v_lock = threading.Lock()  # the hook, the hold timer and run() all change v_state
wispr_lock = threading.Lock()
wispr_held = False  # Wispr Flow's talk key is down (we pressed it)


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", wintypes.DWORD), ("scanCode", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class INPUT(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [("ki", KEYBDINPUT), ("pad", ctypes.c_byte * 32)]

    _fields_ = [("type", wintypes.DWORD), ("u", _U)]


def send_keys(*keys: tuple[int, int, bool]) -> None:
    """(vk, scan, up) presses, tagged as Freefall's own so the hook lets them by."""
    arr = (INPUT * len(keys))()
    for i, (vk, scan, up) in enumerate(keys):
        extended = 0x1 if vk in (0xA3, 0xA5, 0x5B, 0x5C) else 0
        arr[i].type = 1
        arr[i].u.ki = KEYBDINPUT(vk, scan, extended | (0x2 if up else 0), 0, OUR_TAG)
    user32.SendInput(len(keys), arr, ctypes.sizeof(INPUT))


def wispr_keys(up: bool) -> None:
    scan = {162: 0x1D, 163: 0x1D, 160: 0x2A, 161: 0x36, 164: 0x38, 165: 0x38}
    send_keys(*[(c, scan.get(c, 0), up) for c in (reversed(WISPR_CODES) if up else WISPR_CODES)])


def sync_wispr() -> None:
    """Wispr Flow's talk key is down exactly while V is held to talk, in
    whatever order the hold timer and V's release get here."""
    global wispr_held
    with wispr_lock:
        talking = v_state["mode"] == "talking"
        if talking != wispr_held:
            wispr_keys(up=not talking)
            wispr_held = talking


def v_free() -> bool:
    """V is for talking: no task runs, or the task asks in this window."""
    return not busy.is_set() or user32.GetForegroundWindow() == console


def start_talking() -> None:
    """V is still down HOLD_S after it went down."""
    with v_lock:
        if v_state["mode"] != "pending":
            return
        v_state["mode"] = "talking" if v_free() else "dropped"
        if v_state["mode"] == "dropped":
            return
    voice.stop()  # the user talks over Freefall: it stops
    remember(user32.GetForegroundWindow())
    front._to_front(console)  # Wispr Flow types into the window in front
    time.sleep(0.1)
    sync_wispr()


def v_key(ev: KBDLLHOOKSTRUCT) -> bool:
    """Hold V to talk, for one real key event; True swallows it."""
    up = bool(ev.flags & LLKHF_UP)
    with v_lock:
        mode = v_state["mode"]
        if ev.vkCode == VK_V:
            first = not up and not v_state["held"]  # not a repeat of a V already down
            v_state["held"] = not up
            if mode == "idle":
                if first and v_free() and not any(user32.GetAsyncKeyState(m) & 0x8000 for m in MODIFIERS):
                    v_state.update(mode="pending", scan=ev.scanCode, timer=threading.Timer(HOLD_S, start_talking))
                    v_state["timer"].start()
                    return True
                return False  # a v as typed, its repeats and its release
            if not up:
                return True  # held: the key repeats
            v_state["mode"] = "idle"
            if mode == "pending":  # a tap: type the v it was
                v_state["timer"].cancel()
                send_keys((VK_V, v_state["scan"], False), (VK_V, v_state["scan"], True))
            elif mode == "talking":
                threading.Thread(target=sync_wispr, daemon=True).start()
            return True
        if mode == "pending" and not up:
            # Typing on: "ve" with V still down. The v comes first, then this key.
            v_state["timer"].cancel()
            v_state["mode"] = "idle"
            send_keys((VK_V, v_state["scan"], False), (VK_V, v_state["scan"], True), (ev.vkCode, ev.scanCode, False))
            return True
    return False


def v_hook(n_code, w_param, l_param):
    """The WH_KEYBOARD_LL callback: quick, and never raises (a key would be lost)."""
    try:
        if n_code >= 0:
            ev = KBDLLHOOKSTRUCT.from_address(l_param)
            if not (ev.flags & LLKHF_INJECTED or ev.dwExtraInfo == OUR_TAG) and v_key(ev):
                return 1
    except Exception:
        pass
    return user32.CallNextHookEx(None, n_code, w_param, l_param)


HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
user32.CallNextHookEx.restype = ctypes.c_ssize_t
user32.CallNextHookEx.argtypes = [wintypes.HHOOK, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
user32.SetWindowsHookExW.restype = wintypes.HHOOK
user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
user32.GetAsyncKeyState.restype = ctypes.c_short
kernel32.GetModuleHandleW.restype = wintypes.HMODULE
kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
v_hook_proc = HOOKPROC(v_hook)  # kept alive for the hook's lifetime


def hotkey_loop(registered: list) -> None:
    """Hold V to talk (v_hook), and Ctrl+Space brings this window forward.
    `registered` gets [hook installed, Ctrl+Space registered]."""
    hook = user32.SetWindowsHookExW(WH_KEYBOARD_LL, v_hook_proc, kernel32.GetModuleHandleW(None), 0)
    ok = bool(user32.RegisterHotKey(None, 1, MOD_CONTROL | MOD_NOREPEAT, VK_SPACE))
    registered += [bool(hook), ok]
    msg = wintypes.MSG()
    while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        # During a task the key itself is a takeover: Freefall stops, as on the Mac.
        if msg.message == WM_HOTKEY and not busy.is_set():
            remember(user32.GetForegroundWindow())
            front._to_front(console)


def place_window() -> None:
    """A small window in the bottom-right corner of the work area."""
    rect = wintypes.RECT()
    user32.SystemParametersInfoW(0x30, 0, ctypes.byref(rect), 0)  # SPI_GETWORKAREA
    w, h = 760, 380
    user32.SetWindowPos(console, None, rect.right - w - 8, rect.bottom - h - 8, w, h, 0x4)  # SWP_NOZORDER


def ollama(path: str, body: dict | None = None, timeout: float = 10):
    """Ollama's JSON answer. Every failure is an OSError, also an answer cut
    off by a crashing runner (http.client) or one that is not JSON."""
    request = urllib.request.Request(
        OLLAMA + path,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # loopback only
    try:
        with opener.open(request, timeout=timeout) as response:
            return json.load(response)
    except (http.client.HTTPException, ValueError) as exc:
        raise OSError(f"Ollama's answer could not be read: {exc!r}") from exc


def loaded_models() -> list[str] | None:
    try:
        return [m.get("name") for m in ollama("/api/ps").get("models", [])]
    except OSError:
        return None


def warm(folder: Path) -> None:
    """Read every file once so Windows keeps it in memory for Ollama."""
    print("Preparing the GPU libraries (reads about 1 GB from D: once)...")
    for f in folder.rglob("*"):
        try:
            if f.is_file():
                with f.open("rb") as fh:
                    while fh.read(8 << 20):
                        pass
        except OSError:
            pass  # only a head start: Ollama reads it anyway


def on_gpu() -> bool | None:
    """Is the model in the NVIDIA GPU's memory (over 1.5 GB used)? None if unknown."""
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10,
        ).stdout
        return int(out.split()[0]) > 1500
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None


def ensure_model() -> bool:
    loading.set()
    try:
        return _ensure_model()
    finally:
        loading.clear()


# Ollama closes with Freefall. Windows ends every process in this job when the
# last handle to it closes, and only this process holds one: quit, the window's
# X, a crash and Task Manager all count. Only Ollama goes in the job: the task
# process opens the user's apps, which must outlive Freefall.
ollama_job = win32job.CreateJobObject(None, "")
_limits = win32job.QueryInformationJobObject(ollama_job, win32job.JobObjectExtendedLimitInformation)
_limits["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
win32job.SetInformationJobObject(ollama_job, win32job.JobObjectExtendedLimitInformation, _limits)
owned = False  # the running Ollama is in the job


def own_ollama(pids: list[int]) -> None:
    global owned
    owned = True
    for pid in pids:
        try:
            handle = win32api.OpenProcess(win32con.PROCESS_SET_QUOTA | win32con.PROCESS_TERMINATE, False, pid)
            win32job.AssignProcessToJobObject(ollama_job, handle)
        except pywintypes.error as exc:
            print(f"(Ollama process {pid} will not close with Freefall: {exc.strerror})")


def running_ollama() -> list[int]:
    """Process ids of an Ollama that was already running, by its folder."""
    script = f"(Get-Process | Where-Object Path -like '{OLLAMA_DIR}\\*').Id"
    out = subprocess.run(["powershell", "-NoProfile", "-Command", script], capture_output=True, text=True).stdout
    return [int(pid) for pid in out.split()]


def start_ollama() -> bool:
    print("Starting Ollama (from the D: drive this can take a few minutes)...")
    # Models on D:, kept loaded: a cold load from the USB drive takes 2-3 minutes.
    # llama-server's prompt cache keeps every screenshot request up to 8 GB by
    # default; 1 GB keeps the last couple and spares this 16 GB laptop.
    warm(CUDA_LIB)
    env = dict(
        os.environ,
        # This PC only, whatever "Expose Ollama to the network" says in Ollama's app.
        OLLAMA_HOST="127.0.0.1:11434",
        OLLAMA_CONTEXT_LENGTH="4096",  # 32k crashed on this 4 GB card
        OLLAMA_LLM_LIBRARY=CUDA_LIB.name,
        OLLAMA_MODELS=r"D:\ollama_models",
        OLLAMA_KEEP_ALIVE="-1",
        LLAMA_ARG_CACHE_RAM="1024",
        # 1 GB of the 4 GB card stays free for other apps. On 2026-12-20 the model
        # crashed (0xc0000409) while reading a screenshot right after Brave opened
        # YouTube; fewer layers on the GPU is a little slower but leaves room.
        OLLAMA_GPU_OVERHEAD=str(1 << 30),
    )
    # The server alone, not Ollama's tray app: that one applies its own settings
    # over these and installs updates by itself. Without a console of its own,
    # Ctrl+C in this window would stop it too.
    with open(DATA / "ollama-serve.log", "wb") as log:
        server = subprocess.Popen(
            [str(OLLAMA_DIR / "ollama.exe"), "serve"], env=env, stdin=subprocess.DEVNULL,
            stdout=log, stderr=log, creationflags=subprocess.CREATE_NO_WINDOW,
        )
    own_ollama([server.pid])  # at once: its children (llama-server) join the job by themselves
    deadline = time.monotonic() + 300
    while time.monotonic() < deadline:
        time.sleep(1)
        if loaded_models() is not None:
            return True
        if server.poll() is not None:
            break
    print(f"Ollama did not start. The reason is in {DATA / 'ollama-serve.log'}")
    return False


def stop_ollama() -> None:
    global warmed
    warmed = False
    win32job.TerminateJobObject(ollama_job, 1)
    time.sleep(2)


warmed = False


def warm_model() -> bool:
    """One screenshot-sized request after a load. The first image request of a
    freshly loaded model took 50-100 s (2026-12-20: "hi, open Brave..." got an
    empty reply after 98 s); every one after it about 10 s. Done once per load."""
    global warmed
    if warmed:
        return True
    import base64
    import io

    from PIL import Image

    print("Warming up the model (about a minute, once)...")
    buf = io.BytesIO()
    Image.new("RGB", (1280, 720), (240, 240, 240)).save(buf, "JPEG", quality=70)
    image = base64.b64encode(buf.getvalue()).decode()
    body = {"model": MODEL, "stream": False, "keep_alive": -1, "options": {"num_predict": 1},
            "messages": [{"role": "user", "content": "Describe the screen.", "images": [image]}]}
    try:
        ollama("/api/chat", body, timeout=300)
    except OSError as exc:
        print(f"The model did not answer: {exc}")
        return False
    warmed = True
    return True


def _ensure_model(retry: bool = True) -> bool:
    """Ollama running with the model loaded and warmed up. A load or warm-up
    that fails (a crashed or stuck runner) restarts Ollama once."""
    global warmed
    if loaded_models() is None:
        if not start_ollama():
            return False
    elif not owned:
        own_ollama(running_ollama())
    try:
        if MODEL not in (loaded_models() or []):
            print(f"Loading {MODEL} (2-3 minutes from the D: drive)...")
            ollama("/api/generate", {"model": MODEL, "keep_alive": -1}, timeout=900)
            warmed = False  # ponytail: a reload Ollama does by itself after a crash is not seen; its first turn is slow
        if warm_model():
            return True
    except OSError as exc:
        print(f"The model did not load: {exc}")
    if not retry:
        return False
    print("Restarting Ollama and trying once more...")
    stop_ollama()
    return _ensure_model(retry=False)


OPEN_REQUEST = re.compile(r"^\s*(?:please\s+)?(?:open|launch|start|switch to)\s+(?:the\s+)?(.+?)(?:\s+app)?[\s.!?]*$", re.I)


def misheard_app(task: str, apps_source=start_apps) -> tuple[str, str] | None:
    """("braille", "Brave") when an "open X" request names nothing Freefall can
    open, nor has a word that is an app, but sounds close to an app on this PC:
    dictation hears app names wrong ("Open Braille."). The names are the Start
    menu's (launch_win: Store apps too), so "open the Microsoft Store" is not
    turned into Microsoft Edge, nor "open the Brave browser" into Tor Browser."""
    m = OPEN_REQUEST.match(task)
    if not m:
        return None
    heard = m.group(1).strip().lower()
    try:
        apps = apps_source()
    except Exception:
        return None  # only a guess: the request goes as said
    for name in (heard, *heard.split()):
        try:
            resolve(name, apps_source=lambda: apps)
            return None
        except ValueError:
            pass
    by_lower = {n.lower(): n for n in apps}
    close = difflib.get_close_matches(heard, list(by_lower), n=1, cutoff=0.65)
    return (heard, by_lower[close[0]]) if close else None


def yes(answer: str) -> bool:
    return answer.strip().rstrip(".!").lower() in {"y", "yes"}


def consented() -> bool:
    """The Mac app's Drive opt-in, asked once and remembered."""
    if CONSENT.exists():
        return True
    print(
        "Freefall Live uses your real mouse and keyboard to do what you ask.\n"
        "It asks first before sending, deleting, paying or typing passwords.\n"
        "Esc twice stops it at any time.\n"
    )
    consent_asked.set()
    try:
        # Not keys typed before it; a dictated "Yes." is entered without Enter.
        answer = ask_line("Allow Freefall to use your mouse and keyboard? (yes/no) ")
    finally:
        consent_asked.clear()
    if not yes(answer):
        return False
    CONSENT.write_text(json.dumps({"live": True, "at": time.strftime("%Y-%m-%d %H:%M:%S")}))
    print(f"Saved. Delete {CONSENT} to be asked again.\n")
    return True


def run(task: str) -> None:
    global finished, message
    busy.set()
    finished, message = None, None
    said: list[str] = []
    outcome: list = []
    context = " | ".join(history[-HISTORY:])
    history.append(f"User: {task[:300]}")
    with v_lock:
        if v_state["mode"] != "idle":  # V held to talk again as this starts: nothing comes of it
            v_state["timer"].cancel()
            v_state["mode"] = "dropped"
    sync_wispr()  # never Wispr's key (Ctrl) held down while Freefall types
    try:
        if last_app and user32.IsWindow(last_app):
            front._to_front(last_app)
        user32.ShowWindow(console, SW_SHOWMINNOACTIVE)  # out of the screenshots
        # --moves-ok: a plain mouse move does not pause the task; clicks, scrolls and keys do.
        # "--text=": a request that starts with "-" is not read as an option.
        cmd = [sys.executable, "-m", "freefall.cli", "run", "--live", "--yes-live", "--quiet", "--moves-ok",
               f"--text={task}"]
        if context:
            cmd.append(f"--context={context}")
        env = dict(os.environ, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
        proc = subprocess.Popen(cmd, cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        reader = threading.Thread(target=relay, args=(proc.stdout, said, outcome), daemon=True)
        reader.start()
        try:
            proc.wait(TASK_LIMIT_S)
        except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
            # A model that stopped answering (its runner crashed) can hang a task. Ctrl+C
            # in this window reaches the task too: it stops, and Freefall Live stays.
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, check=False)
            outcome[:] = (
                ["timeout", "", f"no result after {TASK_LIMIT_S // 60} minutes; the model may have stopped"]
                if isinstance(exc, subprocess.TimeoutExpired) else ["stopped", "Ctrl+C", ""]
            )
        reader.join(5)
    finally:
        status, summary, error = outcome or ["error", "", "the task ended without a result"]
        reply_after(status, summary, error, said)
        state = "done" if status == "done" else "asking" if status == "asked" else "failed"
        finished = (state, time.monotonic())
        busy.clear()
        user32.ShowWindow(console, SW_SHOWNOACTIVATE)  # show the result, keep the user's focus


def main() -> int:
    if not console or class_name(console) != "ConsoleWindowClass":
        # Windows Terminal hosts consoles in a window that cannot be raised for a question.
        subprocess.Popen(["conhost.exe", sys.executable, os.path.abspath(__file__), *sys.argv[1:]])
        return 0
    kernel32.SetConsoleTitleW("Freefall")
    place_window()
    companion = Companion(companion_state).start()
    if companion.error:
        print(f"(The puppy could not start: {companion.error})")
    print(HELP)
    # Ctrl+Space works from the start: while the model loads it shows this
    # window (and the puppy says why it is not ready yet).
    registered: list = []
    threading.Thread(target=hotkey_loop, args=(registered,), daemon=True).start()
    threading.Thread(target=track_last_app, daemon=True).start()
    time.sleep(0.3)
    if registered[:1] == [False]:
        print("(Hold V is off: the keyboard hook could not be installed. Hold Wispr Flow's own key to talk.)")
    if registered[1:2] == [False]:
        print("(Ctrl+Space is taken by another app; hold V to talk.)")
    if not ensure_model():
        problem.set()
        input("Press Enter to close.")
        return 1
    if on_gpu() is False:
        print(
            "Warning: the model is running on the CPU, so each step takes a minute or more.\n"
            "Close this window (Ollama closes with it), then start Freefall Live again."
        )
    if "--yes-live" not in sys.argv and not consented():
        problem.set()
        print("Not allowed: nothing will be clicked or typed. Close this window.")
        input()
        return 1
    if "--minimized" in sys.argv:
        user32.ShowWindow(console, SW_SHOWMINNOACTIVE)
    while True:
        try:
            if msvcrt.kbhit():
                # Spoken or typed while a task ran (or the model loaded): not a request
                # made at this prompt. It once ran "yes you can go" as a task.
                discard_typeahead()
                print("\n(Dropped what came in while Freefall was busy. Say it again now.)")
            task = read_line("\nWhat should Freefall do? (hold V and speak, or type here) ").strip()
        except (EOFError, KeyboardInterrupt):
            return 0
        if not task:
            continue
        if task.lower().rstrip(".!") in {"quit", "exit"}:
            return 0
        if not ensure_model():  # the model's runner may have crashed since the last task
            problem.set()
            print("The model is not available. Say or type the request again to retry.")
            continue
        problem.clear()
        if fix := misheard_app(task):
            heard, app = fix
            print(f'(Heard "{heard}". The closest app on this PC is {app}, so Freefall opens {app}.)')
            task = f"Open {app}."
        run(task)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        import traceback

        # The console window closes with the process: keep the reason.
        (Path(__file__).parent / "error.log").write_text(traceback.format_exc(), encoding="utf-8")
        traceback.print_exc()
        input("Freefall Live stopped on an error (saved to error.log). Press Enter to close.")
        sys.exit(1)
