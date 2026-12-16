"""Checks GitHub for a newer MacBridge release, for the viewer, the launcher
and the Mac menu-bar app. Standard library only; every failure (no internet,
no releases yet) simply means "nothing to report"."""
import json
import os
import ssl
import subprocess
import sys
import tempfile
import urllib.request
import webbrowser

from protocol import APP_VERSION

REPO = "PoisonousMarkers/macbridge"
API = f"https://api.github.com/repos/{REPO}/releases/latest"
DOWNLOADS = f"https://github.com/{REPO}/releases/download/"
PAGES = f"https://github.com/{REPO}/releases/"
WINDOWS_ASSET, MAC_ASSET = "MacBridge-Setup.exe", "MacBridge.dmg"
AGENT = {"User-Agent": "MacBridge-update-check", "Accept": "application/vnd.github+json"}


def fetch(url, headers, timeout):
    """Open an https address. The packaged Mac app has no system certificate
    file to go by, so it brings certifi's."""
    try:
        import certifi
        context = ssl.create_default_context(cafile=certifi.where())
    except Exception:
        context = ssl.create_default_context()
    request = urllib.request.Request(url, headers=headers)
    return urllib.request.urlopen(request, timeout=timeout,
                                  context=context if url.startswith("https:") else None)


def numbers(version):
    """'v1.2.3' -> (1, 2, 3); anything unreadable -> ()."""
    parts = []
    for piece in str(version).lstrip("vV").split("."):
        digits = "".join(ch for ch in piece if ch.isdigit())
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts)


def check(current=APP_VERSION, timeout=6):
    """The latest release if it is newer than this copy, else None:
    {"version": "1.2.3", "page": url, "assets": {file name: url}}."""
    try:
        with fetch(API, AGENT, timeout) as answer:
            release = json.loads(answer.read(2_000_000))
        if release.get("draft") or release.get("prerelease"):
            return None
        tag = str(release.get("tag_name", ""))
        if not numbers(tag) or numbers(tag) <= numbers(current):
            return None
        page = str(release.get("html_url", ""))
        assets = {str(a.get("name")): str(a.get("browser_download_url"))
                  for a in release.get("assets") or []
                  if str(a.get("browser_download_url", "")).startswith(DOWNLOADS)}
        return {"version": ".".join(map(str, numbers(tag))),
                "page": page if page.startswith(PAGES) else PAGES + "latest", "assets": assets}
    except Exception:
        return None


def can_install(update):
    """True if this copy can install the update itself: only the packaged
    Windows app, and only when the release carries its installer."""
    return bool(sys.platform == "win32" and getattr(sys, "frozen", False)
                and update and WINDOWS_ASSET in update["assets"])


def open_page(update, asset=None):
    """Open the release (or one of its downloads) in the browser."""
    webbrowser.open(update["assets"].get(asset) or update["page"])


def install(update, timeout=30):
    """Download the Windows installer and start it. The caller should close
    MacBridge afterwards; the installer reopens it when it is done.
    Returns None, or a sentence saying what went wrong."""
    url = update["assets"].get(WINDOWS_ASSET, "")
    if not url.startswith(DOWNLOADS):
        return "this release has no Windows installer"
    try:
        folder = tempfile.mkdtemp(prefix="MacBridge-update-")
        target = os.path.join(folder, WINDOWS_ASSET)
        with fetch(url, {"User-Agent": AGENT["User-Agent"]}, timeout) as answer, \
                open(target, "wb") as out:
            while True:
                piece = answer.read(1 << 16)
                if not piece:
                    break
                out.write(piece)
        if os.path.getsize(target) < 1_000_000:
            return "the download was incomplete"
        subprocess.Popen([target, "/SILENT", "/SP-"], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
        return None
    except Exception as e:
        return f"the download failed ({e.__class__.__name__})"
