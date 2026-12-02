"""Send a local file into a Talk room as the agent's Nextcloud user.

Talk bots cannot upload files, so the file goes up via WebDAV into the agent
account (TALK_WEBDAV_USER) and is then shared into the room (Files Sharing OCS
API, shareType=10). It shows in the chat as a message from that user.

Hermes asks for it with a line in its reply:
    MEDIA:/absolute/path/file.png
    MEDIA:/absolute/path/file.png | optional caption

Also usable from the command line (e.g. for skills):
    python3 -m nextcloud_talk_hermes_bridge.talk_upload <room-token> <file> [caption]

Files inside the agent's local Nextcloud sync folder (TALK_UPLOAD_SYNC_ROOT) are
already on the server: they are shared directly by their Nextcloud path, no copy.

Settings (bridge .env): TALK_UPLOAD_ENABLED=1, NEXTCLOUD_URL, TALK_WEBDAV_USER,
TALK_WEBDAV_APP_PASSWORD; optional TALK_UPLOAD_DIR (default Talk-Ausgang),
TALK_UPLOAD_MAX_BYTES (default 50 MiB), TALK_UPLOAD_SYNC_ROOT (local sync folder)
and TALK_UPLOAD_SYNC_REMOTE (Nextcloud folder it mirrors, default /).
"""
from __future__ import annotations

import base64
import http.client
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

MEDIA_LINE = re.compile(r"^[ \t]*MEDIA:[ \t]*(\S[^\r\n]*?)[ \t]*(?:\r?\n|$)", re.M)
TIMEOUT = 120

# Instruction for Hermes, added to the context of every Talk turn when uploads are enabled.
HINWEIS = ("To send a file (image, PDF, audio, document) into this Talk room, put a line "
           "'MEDIA:/absolute/path/to/file' in your reply, optionally followed by ' | caption'. "
           "The bridge uploads and shares it, and removes the line from the text. One file per line.")


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def enabled() -> bool:
    return _env("TALK_UPLOAD_ENABLED").strip().lower() in {"1", "true", "yes", "on"}


def extract_media(reply: str) -> tuple[str, list[tuple[str, str]]]:
    """Remove MEDIA: lines from the reply. Returns (text, [(path, caption)])."""
    medien = []
    for m in MEDIA_LINE.finditer(reply or ""):
        pfad, _, caption = m.group(1).partition(" | ")
        medien.append((pfad.strip().strip("'\"`"), caption.strip()))
    text = MEDIA_LINE.sub("", reply or "")
    return re.sub(r"\n{3,}", "\n\n", text).strip(), medien


def check_file(pfad: str) -> tuple[Path | None, str]:
    """Plausibility only: regular file, size limit, no .env / .ssh. Returns (path, error)."""
    p = Path(os.path.expanduser(pfad))
    if not p.is_absolute():
        return None, "path must be absolute"
    try:
        p = p.resolve(strict=True)
    except (OSError, RuntimeError):
        return None, "file not found"
    if not p.is_file():
        return None, "not a regular file"
    if ".ssh" in p.parts or p.name == ".env" or p.name.endswith(".env"):
        return None, "blocked (.env / .ssh)"
    limit = int(_env("TALK_UPLOAD_MAX_BYTES", str(50 * 1024 * 1024)))
    groesse = p.stat().st_size
    if groesse <= 0:
        return None, "file is empty"
    if groesse > limit:
        return None, f"file too large ({groesse // (1024 * 1024)} MiB, limit {limit // (1024 * 1024)} MiB)"
    return p, ""


def sync_path(p: Path) -> str:
    """Nextcloud path of a file inside TALK_UPLOAD_SYNC_ROOT, else ''."""
    root = _env("TALK_UPLOAD_SYNC_ROOT").strip()
    if not root:
        return ""
    try:
        rel = p.relative_to(Path(os.path.expanduser(root)).resolve(strict=True))
    except (OSError, RuntimeError, ValueError):
        return ""
    remote = _env("TALK_UPLOAD_SYNC_REMOTE", "/").strip("/")
    return "/" + "/".join(x for x in (remote, rel.as_posix()) if x)


def _conn():
    basis = urlsplit(_env("NEXTCLOUD_URL").rstrip("/"))
    if basis.scheme not in ("http", "https") or not basis.hostname:
        raise ValueError("NEXTCLOUD_URL invalid")
    cls = http.client.HTTPSConnection if basis.scheme == "https" else http.client.HTTPConnection
    return cls(basis.hostname, basis.port, timeout=TIMEOUT), basis.path.rstrip("/")


def _auth() -> dict:
    user, pw = _env("TALK_WEBDAV_USER"), _env("TALK_WEBDAV_APP_PASSWORD")
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()}


def upload_and_share(pfad: str, token: str, caption: str = "", reply_to: int = 0) -> tuple[bool, str]:
    """Upload the file and share it into room `token`. Returns (ok, message). Never raises."""
    if not enabled():
        return False, "uploads disabled (TALK_UPLOAD_ENABLED)"
    user = _env("TALK_WEBDAV_USER")
    if not (user and _env("TALK_WEBDAV_APP_PASSWORD") and _env("NEXTCLOUD_URL")):
        return False, "not configured (NEXTCLOUD_URL / TALK_WEBDAV_USER / TALK_WEBDAV_APP_PASSWORD)"
    if not re.fullmatch(r"[A-Za-z0-9]{4,64}", token or ""):
        return False, "invalid room token"
    p, fehler = check_file(pfad)
    if not p:
        return False, fehler
    ziel = sync_path(p)
    conn = None
    try:
        conn, basis = _conn()
        if not ziel:
            ordner = _env("TALK_UPLOAD_DIR", "Talk-Ausgang").strip("/") or "Talk-Ausgang"
            ziel = f"/{ordner}/{time.strftime('%Y%m%d-%H%M%S')}-{os.urandom(2).hex()}-{p.name}"
            dav = f"{basis}/remote.php/dav/files/{quote(user, safe='')}"
            # 1. Folder (405 = exists)
            conn.request("MKCOL", f"{dav}/{quote(ordner)}", headers=_auth())
            r = conn.getresponse(); r.read()
            if r.status not in (201, 405):
                return False, f"MKCOL HTTP {r.status}"
            # 2. Upload
            with open(p, "rb") as f:
                conn.request("PUT", f"{dav}{quote(ziel)}", body=f,
                             headers={**_auth(), "Content-Length": str(p.stat().st_size),
                                      "Content-Type": "application/octet-stream"})
                r = conn.getresponse(); r.read()
            if r.status not in (201, 204):
                return False, f"upload HTTP {r.status}"
        # 3. Share into the room
        meta = {}
        if caption:
            meta["caption"] = caption
        if reply_to:
            meta["replyTo"] = int(reply_to)
        felder = {"shareType": "10", "shareWith": token, "path": ziel}
        if meta:
            felder["talkMetaData"] = json.dumps(meta, ensure_ascii=False)
        conn.request("POST", f"{basis}/ocs/v2.php/apps/files_sharing/api/v1/shares",
                     body=urlencode(felder).encode(),
                     headers={**_auth(), "OCS-APIRequest": "true", "Accept": "application/json",
                              "Content-Type": "application/x-www-form-urlencoded"})
        r = conn.getresponse(); antwort = r.read(65536)
        if r.status != 200:
            try:
                grund = json.loads(antwort)["ocs"]["meta"].get("message", "")
            except Exception:
                grund = ""
            return False, f"share HTTP {r.status} {grund}".strip()
        return True, f"sent {p.name} ({p.stat().st_size // 1024} KiB)"
    except Exception as e:
        # No credentials or response bodies in messages.
        return False, f"{type(e).__name__}"
    finally:
        if conn:
            try:
                conn.close()
            except OSError:
                pass


def _lade_bridge_env() -> None:
    """For CLI use: read the bridge .env next to the package (environment wins)."""
    pfad = Path(__file__).resolve().parent.parent / ".env"
    try:
        zeilen = pfad.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for zeile in zeilen:
        zeile = zeile.strip()
        if zeile and not zeile.startswith("#") and "=" in zeile:
            k, _, v = zeile.partition("=")
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


if __name__ == "__main__":
    if len(sys.argv) not in (3, 4):
        sys.exit("usage: python3 -m nextcloud_talk_hermes_bridge.talk_upload <room-token> <file> [caption]")
    _lade_bridge_env()
    ok, meldung = upload_and_share(sys.argv[2], sys.argv[1], sys.argv[3] if len(sys.argv) == 4 else "")
    print(("OK: " if ok else "ERROR: ") + meldung)
    sys.exit(0 if ok else 1)
