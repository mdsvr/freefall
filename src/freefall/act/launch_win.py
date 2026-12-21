"""`open "name"` on Windows: apps, folders and links, launched by the shell.

The Windows clients had no launcher ("this client cannot open apps or folders
yet"), so a model opened an app by pressing Win, typing its name and pressing
Return: three lines, a screenshot turn each, and a Return the safety gate
asks about. Desktop agents such as Microsoft's UFO² call the system for this
instead of clicking through it, and so does this:

- a link (https, http, a mailto draft) opens in its default app;
- a known folder (Downloads, Documents, Desktop, Pictures, Music, Videos,
  Home) or an existing folder path opens in File Explorer;
- an app opens by its Start menu name, from shell:AppsFolder (desktop and
  Store apps alike): the exact name first, then the one app whose name
  starts with it or holds it as a word ("chrome" is Google Chrome), then a
  close spelling ("notpad").

A file is never opened (it could be a program). Nothing found: an error the
model reads, and nothing runs.
"""

from __future__ import annotations

import difflib
import os
import re
from pathlib import Path

from ..open_links import SCHEME, link_error

NOT_FOUND = "open_not_found: no app or folder by that name"
# Shell names of the user's known folders (they follow OneDrive and moved folders).
FOLDERS = {
    "downloads": "shell:Downloads",
    "documents": "shell:Personal",
    "my documents": "shell:Personal",
    "desktop": "shell:Desktop",
    "pictures": "shell:My Pictures",
    "photos folder": "shell:My Pictures",
    "music": "shell:My Music",
    "videos": "shell:My Video",
    "home": "shell:Profile",
    "user folder": "shell:Profile",
}
CLOSE_SPELLING = 0.8


def start_apps() -> dict[str, str]:
    """Start menu app names to their AppsFolder ids (desktop and Store apps)."""
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    try:
        items = win32com.client.Dispatch("Shell.Application").NameSpace("shell:AppsFolder").Items()
        return {item.Name: item.Path for item in items if item.Name and item.Path}
    finally:
        pythoncom.CoUninitialize()


def find_app(name: str, apps: dict[str, str]) -> str | None:
    """The Start menu name `name` means, or None. Pure, tested on any OS."""
    want = re.sub(r"\.exe$", "", name.strip().lower()).strip()
    if not want:
        return None
    by_lower = {n.lower(): n for n in apps}
    if want in by_lower:
        return by_lower[want]
    # "chrome" -> Google Chrome, "edge" -> Microsoft Edge, "visual studio" -> Visual Studio Code.
    # An uninstaller is never a guess: the safety gate saw only the name asked for.
    guessable = [n for n in by_lower if "uninstall" not in n]
    word = re.compile(rf"(?:^|\s){re.escape(want)}(?:\s|$)")
    holds = [n for n in guessable if n.startswith(want + " ") or word.search(n)]
    if holds:
        return by_lower[min(holds, key=lambda n: (len(n), n))]
    close = difflib.get_close_matches(want, guessable, n=1, cutoff=CLOSE_SPELLING)
    return by_lower[close[0]] if close else None


def resolve(name: str, apps_source=start_apps) -> tuple[str, str, str]:
    """(kind, what to start, display name) for `open "name"`; raises
    ValueError with the error the model reads."""
    text = name.strip().strip('"').strip()
    if SCHEME.match(text) and not re.match(r"^[a-zA-Z]:[\\/]", text):
        if error := link_error(text):
            raise ValueError(error)
        return "url", text, text
    key = re.sub(r"\s+folder$", "", text.lower()).strip()
    if key in FOLDERS:
        return "folder", FOLDERS[key], text
    path = Path(os.path.expandvars(os.path.expanduser(text)))
    if str(path).startswith(("\\\\", "//")):
        # A network path: even looking at it signs in to that server.
        raise ValueError("open_refused: network paths do not open")
    if path.is_absolute():
        if path.is_dir():
            return "folder", str(path), path.name or str(path)
        raise ValueError(NOT_FOUND if not path.exists() else "open_refused: only folders, apps and links open")
    try:
        apps = apps_source()
    except Exception as exc:  # a COM error is not an OSError
        raise OSError(f"open_failed: the Start menu apps could not be read ({exc})") from exc
    app = find_app(text, apps)
    if app is None:
        raise ValueError(NOT_FOUND)
    return "app", "shell:AppsFolder\\" + apps[app], app


def open_target(name: str, stopped=lambda: False) -> tuple[str, str]:
    """Open it; (kind, display name). Raises ValueError (nothing opened),
    also when `stopped()` (the kill switch) came true while it looked."""
    kind, target, shown = resolve(name)
    if stopped():
        raise ValueError("stopped by kill switch")
    os.startfile(target)  # noqa: S606 - a link, a folder or an AppsFolder id, never a file
    return kind, shown
