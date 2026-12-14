"""
Dropbox sync for My News Station.

Why this exists: the station can drop each run's MP3s into the user's Dropbox
(for phones/cars that already sync Dropbox) and can read Labs-ingest markdown
back from it. It talks to Dropbox's plain HTTP API with `requests` so the
scraper image needs no extra SDK.

The Dropbox app is an "App folder" app, so every path here is relative to
/Apps/<app name>/ and starts with "/". Auth uses a long-lived refresh token
(DROPBOX_REFRESH_TOKEN) exchanged for short-lived access tokens on demand.

Secrets rule: tokens and the app secret only ever travel in request headers or
form bodies. They are never logged and never placed in exception text;
DropboxError messages carry the HTTP status and Dropbox's `error_summary`
only.
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import re
import time
from pathlib import Path

import requests

log = logging.getLogger("news-station")

API_HOST = "https://api.dropboxapi.com"
CONTENT_HOST = "https://content.dropboxapi.com"
TOKEN_URL = f"{API_HOST}/oauth2/token"

# files/upload accepts at most 150 MiB per request; stay well under it so
# a session is only used for the rare very long podcast.
SESSION_THRESHOLD = 140 * 1024 * 1024
# Session chunks must not exceed the per-request limit; 8 MiB is a multiple
# of the 4 MiB granularity Dropbox prefers and keeps memory use small.
CHUNK_SIZE = 8 * 1024 * 1024
# Refresh this long before the token really expires so a slow upload that
# starts just before expiry does not fail mid-way.
TOKEN_MARGIN_SECONDS = 60
DEFAULT_TOKEN_LIFETIME = 4 * 60 * 60

TRACK_LABELS = {
    "radio": "Flash Briefing",
    "podcast": "Full Podcast",
    "bulletin": "News Bulletin",
    "ingest": "Explainer",
}
SLOTS = ("am", "pm")

# Retention may only ever delete files this module itself wrote with a date.
_DATED_RE = re.compile(
    r"^(" + "|".join(re.escape(v) for v in TRACK_LABELS.values()) + r") "
    r"(\d{4}-\d{2}-\d{2}) (am|pm)\.mp3$"
)


class DropboxError(Exception):
    """Dropbox call failed. The message holds only the HTTP status and Dropbox's
    error_summary (never a token, secret or request header)."""


def _error_summary(resp) -> str:
    """Pull Dropbox's short error code out of a failed response.

    Why only this: the summary (e.g. `path/not_found/..`) is safe and useful;
    the raw body of an auth failure is not something we want in logs.
    """
    try:
        data = resp.json()
    except Exception:
        return ""
    if not isinstance(data, dict):
        return ""
    # API errors use error_summary; OAuth token errors use a short `error` code.
    summary = data.get("error_summary") or data.get("error") or ""
    return summary[:200] if isinstance(summary, str) else ""


def _is_not_found(resp) -> bool:
    return resp.status_code == 409 and _error_summary(resp).startswith("path/not_found")


class DropboxClient:
    """Minimal Dropbox HTTP client: auth, upload, download, list and delete."""

    def __init__(self, app_key, refresh_token, app_secret=None, session=None, timeout=60):
        self._app_key = app_key
        self._refresh_token = refresh_token
        self._app_secret = app_secret or None
        self._session = session if session is not None else requests.Session()
        self._timeout = timeout
        self._token: str | None = None
        self._token_expiry = 0.0
        self._clock = time.monotonic

    @classmethod
    def from_env(cls, environ=None) -> "DropboxClient | None":
        """Build a client from DROPBOX_* env vars, or None when not configured.

        Why None rather than raising: Dropbox is optional, so a missing key or
        token simply means "feature off".
        """
        env = os.environ if environ is None else environ
        key = (env.get("DROPBOX_APP_KEY") or "").strip()
        token = (env.get("DROPBOX_REFRESH_TOKEN") or "").strip()
        if not key or not token:
            return None
        secret = (env.get("DROPBOX_APP_SECRET") or "").strip() or None
        return cls(key, token, app_secret=secret)

    # ── auth ──────────────────────────────────────────────────────

    def access_token(self) -> str:
        """Return a valid access token, refreshing it when within ~60 s of expiry."""
        now = self._clock()
        if self._token and now < self._token_expiry - TOKEN_MARGIN_SECONDS:
            return self._token
        # Refresh tokens minted with PKCE need no secret; send one only if set.
        form = {
            "grant_type": "refresh_token",
            "refresh_token": self._refresh_token,
            "client_id": self._app_key,
        }
        if self._app_secret:
            form["client_secret"] = self._app_secret
        try:
            resp = self._session.post(TOKEN_URL, data=form, timeout=self._timeout)
        except requests.RequestException as exc:
            raise DropboxError(f"Dropbox token refresh failed: {type(exc).__name__}") from None
        if resp.status_code != 200:
            raise DropboxError(
                f"Dropbox token refresh failed: HTTP {resp.status_code} {_error_summary(resp)}".rstrip()
            )
        try:
            body = resp.json()
            token = body["access_token"]
            lifetime = float(body.get("expires_in", DEFAULT_TOKEN_LIFETIME))
        except (ValueError, KeyError, TypeError):
            raise DropboxError("Dropbox token refresh failed: unexpected response") from None
        self._token = token
        self._token_expiry = now + lifetime
        log.debug("Dropbox access token refreshed")
        return token

    def _invalidate_token(self) -> None:
        self._token = None
        self._token_expiry = 0.0

    # ── transport ─────────────────────────────────────────────────

    def _post(self, host, endpoint, *, arg=None, body=None, json_body=None, allow=None):
        """POST to a Dropbox endpoint and return the response.

        `arg` goes in the Dropbox-API-Arg header (content endpoints); `json_body`
        is for RPC endpoints. A 401 triggers one token refresh and retry, since
        a token can be revoked/expire between our cache check and the call.
        `allow` is a predicate; when it matches a failed response that response
        is returned instead of raising (used for not-found handling).
        """
        url = f"{host}/2/{endpoint}"
        name = endpoint
        resp = None
        for attempt in (1, 2):
            headers = {"Authorization": f"Bearer {self.access_token()}"}
            kwargs = {}
            if arg is not None:
                # ensure_ascii keeps the header ASCII-safe, as Dropbox requires.
                headers["Dropbox-API-Arg"] = json.dumps(arg, ensure_ascii=True)
            if host == CONTENT_HOST and endpoint != "files/download":
                # Upload endpoints take the raw bytes as the body.
                headers["Content-Type"] = "application/octet-stream"
                kwargs["data"] = body if body is not None else b""
            if json_body is not None:
                kwargs["json"] = json_body
            try:
                resp = self._session.post(url, headers=headers, timeout=self._timeout, **kwargs)
            except requests.RequestException as exc:
                raise DropboxError(f"Dropbox {name} request failed: {type(exc).__name__}") from None
            if resp.status_code == 401 and attempt == 1:
                self._invalidate_token()
                continue
            break
        if resp.status_code == 200:
            return resp
        if allow and allow(resp):
            return resp
        raise DropboxError(f"Dropbox {name} failed: HTTP {resp.status_code} {_error_summary(resp)}".rstrip())

    # ── operations ────────────────────────────────────────────────

    def upload(self, local_path: Path, dropbox_path: str) -> None:
        """Upload a local file, overwriting any existing file at `dropbox_path`.

        Files above SESSION_THRESHOLD go through an upload session because
        files/upload caps a single request at 150 MiB.
        """
        local_path = Path(local_path)
        dropbox_path = _norm_path(dropbox_path)
        size = local_path.stat().st_size
        commit = {"path": dropbox_path, "mode": "overwrite", "autorename": False, "mute": True}
        if size <= SESSION_THRESHOLD:
            self._post(CONTENT_HOST, "files/upload", arg=commit, body=local_path.read_bytes())
        else:
            self._upload_session(local_path, commit)
        log.info(f"Dropbox: uploaded {dropbox_path} ({size} bytes)")

    def _upload_session(self, local_path: Path, commit: dict) -> None:
        chunk_size = CHUNK_SIZE
        with local_path.open("rb") as fh:
            chunk = fh.read(chunk_size)
            resp = self._post(CONTENT_HOST, "files/upload_session/start", arg={"close": False}, body=chunk)
            try:
                session_id = resp.json()["session_id"]
            except (ValueError, KeyError, TypeError):
                raise DropboxError("Dropbox upload_session/start failed: unexpected response") from None
            offset = len(chunk)
            chunk = fh.read(chunk_size)
            while True:
                nxt = fh.read(chunk_size) if chunk else b""
                cursor = {"session_id": session_id, "offset": offset}
                if not nxt:
                    # The final chunk (possibly empty) closes the session and commits.
                    self._post(
                        CONTENT_HOST,
                        "files/upload_session/finish",
                        arg={"cursor": cursor, "commit": commit},
                        body=chunk,
                    )
                    return
                self._post(
                    CONTENT_HOST,
                    "files/upload_session/append_v2",
                    arg={"cursor": cursor, "close": False},
                    body=chunk,
                )
                offset += len(chunk)
                chunk = nxt

    def download(self, dropbox_path: str) -> bytes | None:
        """Return a file's bytes, or None if it does not exist."""
        resp = self._post(
            CONTENT_HOST,
            "files/download",
            arg={"path": _norm_path(dropbox_path)},
            allow=_is_not_found,
        )
        if resp.status_code != 200:
            return None
        return resp.content

    def list_folder(self, path: str) -> list[dict]:
        """List a folder's entries ("" is the app-folder root); [] if it is missing."""
        p = _norm_path(path) if path.strip("/ ") else ""
        resp = self._post(
            API_HOST,
            "files/list_folder",
            json_body={"path": p, "recursive": False, "limit": 2000},
            allow=_is_not_found,
        )
        if resp.status_code != 200:
            return []
        entries: list[dict] = []
        while True:
            try:
                data = resp.json()
                entries.extend(data.get("entries", []))
                has_more = bool(data.get("has_more"))
                cursor = data.get("cursor")
            except (ValueError, AttributeError):
                raise DropboxError("Dropbox files/list_folder failed: unexpected response") from None
            if not has_more or not cursor:
                return entries
            resp = self._post(API_HOST, "files/list_folder/continue", json_body={"cursor": cursor})

    def delete(self, path: str) -> None:
        """Delete a file. Already-missing counts as success (idempotent)."""
        self._post(
            API_HOST,
            "files/delete_v2",
            json_body={"path": _norm_path(path)},
            allow=_is_not_found,
        )

    def check(self) -> str:
        """Refresh a token and return the account display name ("Test connection")."""
        # Force a real refresh so a bad refresh token is caught, not masked by cache.
        self._invalidate_token()
        # users/get_current_account takes no parameters: no body, no content type.
        resp = self._post(API_HOST, "users/get_current_account")
        try:
            return resp.json()["name"]["display_name"]
        except (ValueError, KeyError, TypeError):
            raise DropboxError("Dropbox users/get_current_account failed: unexpected response") from None


# ── naming and paths ──────────────────────────────────────────────


def _norm_path(path: str) -> str:
    parts = [p for p in str(path).replace("\\", "/").split("/") if p]
    return "/" + "/".join(parts)


def join_path(folder: str, name: str) -> str:
    """Join an app-folder-relative folder and file name into `/folder/name`.

    "" and "/" both mean the app-folder root.
    """
    return _norm_path(f"{folder or ''}/{name}")


def _label(track: str) -> str:
    try:
        return TRACK_LABELS[track]
    except KeyError:
        raise ValueError(f"unknown track: {track!r}") from None


def dated_name(track: str, date: datetime.date, slot: str) -> str:
    """e.g. `News Bulletin 2026-12-14 am.mp3`; also the pattern retention trusts."""
    if slot not in SLOTS:
        raise ValueError(f"unknown slot: {slot!r}")
    return f"{_label(track)} {date.isoformat()} {slot}.mp3"


def latest_name(track: str) -> str:
    """Fixed name that always holds the newest episode, e.g. `Latest News Bulletin.mp3`."""
    return f"Latest {_label(track)}.mp3"


def publish_track(client, local_mp3: Path, track, date, slot, folder="") -> list[str]:
    """Upload the dated copy, then overwrite the fixed-name "Latest" copy.

    Dated first so the archive entry exists even if the second upload fails.
    Returns the Dropbox paths written.
    """
    paths = [
        join_path(folder, dated_name(track, date, slot)),
        join_path(folder, latest_name(track)),
    ]
    for p in paths:
        client.upload(local_mp3, p)
    return paths


def apply_retention(client, folder, max_age_days: int, today: datetime.date) -> list[str]:
    """Delete dated episode files older than `today - max_age_days`.

    Why so strict: the folder may hold the user's own files, so only names
    matching our exact dated pattern are candidates; "Latest ..." files and
    anything else are never touched. One failed delete does not stop the rest.
    """
    if max_age_days < 0:
        raise ValueError("max_age_days must be >= 0")
    cutoff = today - datetime.timedelta(days=max_age_days)
    deleted: list[str] = []
    for entry in client.list_folder(folder or ""):
        if entry.get(".tag", "file") != "file":
            continue
        name = entry.get("name") or ""
        m = _DATED_RE.match(name)
        if not m:
            continue
        try:
            file_date = datetime.date.fromisoformat(m.group(2))
        except ValueError:
            continue
        if file_date >= cutoff:
            continue
        path = join_path(folder, name)
        try:
            client.delete(path)
        except DropboxError as exc:
            log.warning(f"Dropbox retention: could not delete {path}: {exc}")
            continue
        deleted.append(path)
    if deleted:
        log.info(f"Dropbox retention: deleted {len(deleted)} old file(s)")
    return deleted


def parse_dropbox_uri(uri) -> str | None:
    """`dropbox://inbox/x.md` -> `/inbox/x.md`; anything else -> None."""
    if not isinstance(uri, str):
        return None
    uri = uri.strip()
    if not uri.lower().startswith("dropbox://"):
        return None
    rest = uri[len("dropbox://"):].strip("/")
    return "/" + rest if rest else None
