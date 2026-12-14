"""Unit tests for scraper/dropbox_sync.py. No real network: HTTP is faked.

Run with:  python -m pytest scraper/tests/test_dropbox_sync.py
"""
import datetime
import json
import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))
import dropbox_sync as ds  # noqa: E402

SECRET = "SUPER-SECRET-APP-SECRET"
REFRESH = "REFRESH-TOKEN-VALUE-XYZ"
ACCESS = "ACCESS-TOKEN-VALUE-ABC"
APP_KEY = "appkey123"


class FakeResponse:
    def __init__(self, status=200, body=None, content=b""):
        self.status_code = status
        self._body = body
        self.content = content

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


def token_ok(expires_in=14400):
    return FakeResponse(200, {"access_token": ACCESS, "expires_in": expires_in, "token_type": "bearer"})


def not_found(summary="path/not_found/.."):
    return FakeResponse(409, {"error_summary": summary, "error": {".tag": "path"}})


class FakeSession:
    """Records every post() and answers from a script keyed by URL suffix.

    script maps a URL suffix to a response or a list of responses (consumed in
    order, last one repeats). Unscripted URLs fail loudly.
    """

    def __init__(self, script=None):
        self.script = {k: (list(v) if isinstance(v, list) else [v]) for k, v in (script or {}).items()}
        self.calls = []

    def post(self, url, headers=None, data=None, json=None, timeout=None):
        self.calls.append({"url": url, "headers": headers or {}, "data": data, "json": json, "timeout": timeout})
        for suffix, queue in self.script.items():
            if url.endswith(suffix):
                return queue.pop(0) if len(queue) > 1 else queue[0]
        raise AssertionError(f"unscripted request to {url}")

    def to(self, suffix):
        return [c for c in self.calls if c["url"].endswith(suffix)]


def make_client(script=None, secret=None):
    script = {"/oauth2/token": token_ok(), **(script or {})}
    session = FakeSession(script)
    return ds.DropboxClient(APP_KEY, REFRESH, app_secret=secret, session=session), session


# ── token refresh ────────────────────────────────────────────────


def test_refresh_without_secret_sends_no_client_secret():
    client, session = make_client()
    assert client.access_token() == ACCESS
    form = session.to("/oauth2/token")[0]["data"]
    assert form == {"grant_type": "refresh_token", "refresh_token": REFRESH, "client_id": APP_KEY}
    assert session.calls[0]["url"] == "https://api.dropboxapi.com/oauth2/token"


def test_refresh_with_secret_sends_client_secret():
    client, session = make_client(secret=SECRET)
    client.access_token()
    assert session.to("/oauth2/token")[0]["data"]["client_secret"] == SECRET


def test_token_cached_until_near_expiry():
    client, session = make_client()
    now = [1000.0]
    client._clock = lambda: now[0]
    client.access_token()
    now[0] += 14400 - 61  # still outside the 60 s margin
    client.access_token()
    assert len(session.to("/oauth2/token")) == 1
    now[0] += 2  # inside the margin -> refresh
    client.access_token()
    assert len(session.to("/oauth2/token")) == 2


def test_401_triggers_one_refresh_and_retry():
    client, session = make_client({"/files/delete_v2": [
        FakeResponse(401, {"error_summary": "expired_access_token/"}), FakeResponse(200, {"metadata": {}})]})
    client.delete("/x.mp3")
    assert len(session.to("/oauth2/token")) == 2
    assert len(session.to("/files/delete_v2")) == 2


# ── from_env ─────────────────────────────────────────────────────


def test_from_env():
    assert ds.DropboxClient.from_env({}) is None
    assert ds.DropboxClient.from_env({"DROPBOX_APP_KEY": "k", "DROPBOX_REFRESH_TOKEN": "  "}) is None
    assert ds.DropboxClient.from_env({"DROPBOX_APP_KEY": "", "DROPBOX_REFRESH_TOKEN": "t"}) is None
    c = ds.DropboxClient.from_env({"DROPBOX_APP_KEY": "k", "DROPBOX_REFRESH_TOKEN": "t"})
    assert c is not None and c._app_secret is None
    c = ds.DropboxClient.from_env({"DROPBOX_APP_KEY": "k", "DROPBOX_REFRESH_TOKEN": "t", "DROPBOX_APP_SECRET": "s"})
    assert c._app_secret == "s"


# ── upload ───────────────────────────────────────────────────────


def test_small_upload_headers_body_and_overwrite(tmp_path):
    f = tmp_path / "a.mp3"
    f.write_bytes(b"audio-bytes")
    client, session = make_client({"/files/upload": FakeResponse(200, {})})
    client.upload(f, "/Folder/a.mp3")
    call = session.to("/files/upload")[0]
    assert call["url"] == "https://content.dropboxapi.com/2/files/upload"
    assert call["data"] == b"audio-bytes"
    assert call["headers"]["Authorization"] == f"Bearer {ACCESS}"
    assert call["headers"]["Content-Type"] == "application/octet-stream"
    arg = json.loads(call["headers"]["Dropbox-API-Arg"])
    assert arg["path"] == "/Folder/a.mp3" and arg["mode"] == "overwrite"


def test_large_upload_uses_session_in_chunks(tmp_path, monkeypatch):
    monkeypatch.setattr(ds, "SESSION_THRESHOLD", 10)
    monkeypatch.setattr(ds, "CHUNK_SIZE", 4)
    f = tmp_path / "big.mp3"
    payload = b"0123456789ABCDEFGHIJ"  # 20 bytes -> 5 chunks of 4
    f.write_bytes(payload)
    client, session = make_client({
        "/upload_session/start": FakeResponse(200, {"session_id": "sess-1"}),
        "/upload_session/append_v2": FakeResponse(200, None),
        "/upload_session/finish": FakeResponse(200, {}),
    })
    client.upload(f, "/big.mp3")
    assert session.to("/files/upload") == []
    start = session.to("/upload_session/start")
    appends = session.to("/upload_session/append_v2")
    finish = session.to("/upload_session/finish")
    assert len(start) == 1 and len(appends) == 3 and len(finish) == 1
    assert start[0]["data"] == b"0123"
    offsets = [json.loads(c["headers"]["Dropbox-API-Arg"])["cursor"]["offset"] for c in appends]
    assert offsets == [4, 8, 12]
    fin_arg = json.loads(finish[0]["headers"]["Dropbox-API-Arg"])
    assert fin_arg["cursor"] == {"session_id": "sess-1", "offset": 16}
    assert fin_arg["commit"]["path"] == "/big.mp3" and fin_arg["commit"]["mode"] == "overwrite"
    sent = start[0]["data"] + b"".join(c["data"] for c in appends) + finish[0]["data"]
    assert sent == payload


# ── download / list / delete ─────────────────────────────────────


def test_download_returns_bytes_and_none_when_missing():
    client, session = make_client({"/files/download": FakeResponse(200, None, content=b"# hi")})
    assert client.download("/inbox/x.md") == b"# hi"
    call = session.to("/files/download")[0]
    assert json.loads(call["headers"]["Dropbox-API-Arg"]) == {"path": "/inbox/x.md"}
    client, _ = make_client({"/files/download": not_found()})
    assert client.download("/inbox/none.md") is None


def test_download_other_errors_raise():
    client, _ = make_client({"/files/download": FakeResponse(500, {"error_summary": "internal/"})})
    with pytest.raises(ds.DropboxError, match="HTTP 500 internal/"):
        client.download("/x")


def test_list_folder_pagination_and_root():
    client, session = make_client({
        "/files/list_folder": FakeResponse(200, {"entries": [{"name": "a"}], "has_more": True, "cursor": "c1"}),
        "/files/list_folder/continue": [
            FakeResponse(200, {"entries": [{"name": "b"}], "has_more": True, "cursor": "c2"}),
            FakeResponse(200, {"entries": [{"name": "c"}], "has_more": False, "cursor": "c3"}),
        ],
    })
    assert [e["name"] for e in client.list_folder("")] == ["a", "b", "c"]
    assert session.to("/files/list_folder")[0]["json"]["path"] == ""
    assert [c["json"]["cursor"] for c in session.to("/list_folder/continue")] == ["c1", "c2"]


def test_list_folder_normalises_path_and_missing_returns_empty():
    client, session = make_client({"/files/list_folder": not_found()})
    assert client.list_folder("news/") == []
    assert session.to("/files/list_folder")[0]["json"]["path"] == "/news"


def test_delete_and_missing_ok():
    client, session = make_client({"/files/delete_v2": FakeResponse(200, {"metadata": {}})})
    client.delete("/a.mp3")
    assert session.to("/files/delete_v2")[0]["json"] == {"path": "/a.mp3"}
    client, _ = make_client({"/files/delete_v2": not_found()})
    client.delete("/gone.mp3")  # no raise


def test_check_returns_display_name_without_cached_token():
    client, session = make_client({
        "/users/get_current_account": FakeResponse(200, {"name": {"display_name": "Pat K"}})})
    client.access_token()
    assert client.check() == "Pat K"
    assert len(session.to("/oauth2/token")) == 2  # forced fresh refresh
    call = session.to("/users/get_current_account")[0]
    assert call["data"] is None and call["json"] is None


# ── names and paths ──────────────────────────────────────────────


def test_names_and_paths():
    d = datetime.date(2026, 12, 14)
    assert ds.dated_name("bulletin", d, "am") == "News Bulletin 2026-12-14 am.mp3"
    assert ds.dated_name("radio", d, "pm") == "Flash Briefing 2026-12-14 pm.mp3"
    assert ds.latest_name("bulletin") == "Latest News Bulletin.mp3"
    assert ds.join_path("", "x.mp3") == "/x.mp3"
    assert ds.join_path("/", "x.mp3") == "/x.mp3"
    assert ds.join_path("news/audio/", "x.mp3") == "/news/audio/x.mp3"
    assert ds.join_path("/news", "x.mp3") == "/news/x.mp3"
    with pytest.raises(ValueError):
        ds.dated_name("nope", d, "am")
    with pytest.raises(ValueError):
        ds.dated_name("radio", d, "noon")


def test_parse_dropbox_uri():
    assert ds.parse_dropbox_uri("dropbox://inbox/x.md") == "/inbox/x.md"
    assert ds.parse_dropbox_uri("/data/x.md") is None
    assert ds.parse_dropbox_uri("https://example.com/x") is None
    assert ds.parse_dropbox_uri("dropbox://") is None
    assert ds.parse_dropbox_uri(None) is None


# ── publish and retention ────────────────────────────────────────


class RecordingClient:
    def __init__(self, entries=None):
        self.uploads, self.deletes, self.entries = [], [], entries or []

    def upload(self, local, path):
        self.uploads.append((local, path))

    def list_folder(self, path):
        return self.entries

    def delete(self, path):
        self.deletes.append(path)


def test_publish_track_dated_then_latest(tmp_path):
    f = tmp_path / "full.mp3"
    f.write_bytes(b"x")
    c = RecordingClient()
    paths = ds.publish_track(c, f, "bulletin", datetime.date(2026, 12, 14), "am", folder="news")
    assert paths == ["/news/News Bulletin 2026-12-14 am.mp3", "/news/Latest News Bulletin.mp3"]
    assert [p for _, p in c.uploads] == paths


def test_retention_deletes_only_old_dated_files():
    names = [
        "News Bulletin 2026-12-01 am.mp3",   # old -> delete
        "Explainer 2026-11-30 pm.mp3",       # old -> delete
        "Flash Briefing 2026-12-07 am.mp3",  # exactly cutoff (today-7) -> keep
        "Full Podcast 2026-12-13 pm.mp3",    # recent -> keep
        "Latest News Bulletin.mp3",          # never touched
        "My holiday 2020-01-01 am.mp3",      # foreign
        "News Bulletin 2020-01-01 am.mp3.bak",
        "News Bulletin 2026-13-45 am.mp3",   # bad date
        "notes.txt",
    ]
    entries = [{".tag": "file", "name": n} for n in names] + [
        {".tag": "folder", "name": "News Bulletin 2020-01-01 am.mp3"}]
    c = RecordingClient(entries)
    deleted = ds.apply_retention(c, "news", 7, datetime.date(2026, 12, 14))
    expected = ["/news/News Bulletin 2026-12-01 am.mp3", "/news/Explainer 2026-11-30 pm.mp3"]
    assert deleted == expected and c.deletes == expected


def test_retention_continues_after_failed_delete():
    class Flaky(RecordingClient):
        def delete(self, path):
            if "12-01" in path:
                raise ds.DropboxError("Dropbox files/delete_v2 failed: HTTP 429 too_many_requests/")
            super().delete(path)

    c = Flaky([{".tag": "file", "name": "News Bulletin 2026-12-01 am.mp3"},
               {".tag": "file", "name": "News Bulletin 2026-12-02 am.mp3"}])
    assert ds.apply_retention(c, "", 3, datetime.date(2026, 12, 14)) == ["/News Bulletin 2026-12-02 am.mp3"]


# ── secrets never leak ───────────────────────────────────────────


def test_secrets_not_in_errors_or_logs(caplog, tmp_path):
    caplog.set_level(logging.DEBUG, logger="news-station")
    f = tmp_path / "a.mp3"
    f.write_bytes(b"x")
    bad_token = FakeResponse(400, {"error": "invalid_grant", "error_description": f"bad {REFRESH} {SECRET}"})
    client, _ = make_client({"/oauth2/token": bad_token}, secret=SECRET)
    with pytest.raises(ds.DropboxError) as e1:
        client.access_token()
    assert "HTTP 400" in str(e1.value) and "invalid_grant" in str(e1.value)

    client, _ = make_client({"/files/upload": FakeResponse(500, {"error_summary": "internal_error/"})}, secret=SECRET)
    with pytest.raises(ds.DropboxError) as e2:
        client.upload(f, "/a.mp3")
    assert "HTTP 500 internal_error/" in str(e2.value)

    class Boom(FakeSession):
        def post(self, url, **kw):
            if url.endswith("/oauth2/token"):
                return token_ok()
            raise ds.requests.ConnectionError(f"failed with Bearer {ACCESS}")

    client = ds.DropboxClient(APP_KEY, REFRESH, app_secret=SECRET, session=Boom())
    with pytest.raises(ds.DropboxError) as e3:
        client.upload(f, "/a.mp3")

    ok_client, _ = make_client({"/files/upload": FakeResponse(200, {})}, secret=SECRET)
    ok_client.upload(f, "/a.mp3")

    blob = " ".join([str(e1.value), str(e2.value), str(e3.value), caplog.text] + [r.getMessage() for r in caplog.records])
    for secret in (SECRET, REFRESH, ACCESS):
        assert secret not in blob
    assert e3.value.__cause__ is None and e3.value.__suppress_context__
