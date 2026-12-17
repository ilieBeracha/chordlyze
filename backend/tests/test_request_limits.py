"""Bodies are bounded, and uploads authenticated, before anything reads them."""
import json

import anyio
import pytest
from pydantic import ValidationError

from chordlyze_backend import auth, main
from chordlyze_backend.request_limits import DEFAULT_LIMIT, MEGABYTE


@pytest.fixture(autouse=True)
def signed_in(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "CACHE_DIR", tmp_path)

    def lookup(token):
        if token == "bad":
            raise auth.HTTPException(401, "the Spotify session is no longer valid; sign in again")
        return token
    monkeypatch.setattr(auth, "lookup", lookup)
    auth.forget_all()
    yield
    auth.forget_all()


def send(method, path, headers, chunks):
    """Drive the app as a server would; report the response and how much of
    the body it asked for."""
    pulled, response = [], {}

    async def receive():
        chunk = chunks[len(pulled)] if len(pulled) < len(chunks) else b""
        pulled.append(chunk)
        return {"type": "http.request", "body": chunk, "more_body": len(pulled) < len(chunks)}

    async def reply(message):
        if message["type"] == "http.response.start":
            response["status"] = message["status"]
        elif message["type"] == "http.response.body":
            response["body"] = response.get("body", b"") + message.get("body", b"")

    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
             "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"",
             "root_path": "", "server": ("test", 80), "client": ("test", 1),
             "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()]}
    anyio.run(main.app, scope, receive, reply)
    return response["status"], json.loads(response["body"]), sum(map(len, pulled))


MULTIPART = {"content-type": "multipart/form-data; boundary=x"}


@pytest.mark.parametrize("path", ["/practice_take", "/library/song/synchronize"])
@pytest.mark.parametrize("credentials", [{}, {"authorization": "Bearer bad"}])
def test_an_upload_is_not_read_until_its_sender_is_verified(path, credentials):
    status, _, read = send("POST", path, {**MULTIPART, **credentials}, [b"a" * MEGABYTE] * 4)
    assert status == 401 and read == 0


@pytest.mark.parametrize("path,megabytes", [("/practice_take", 65), ("/library/song/synchronize", 25),
                                            ("/song/request", 8)])
def test_a_declared_oversize_body_is_refused_unread(path, megabytes):
    headers = {"authorization": "Bearer listener", "content-length": str(megabytes * MEGABYTE + 1)}
    status, body, read = send("POST", path, headers, [b"a" * MEGABYTE])
    assert status == 413 and body == {"detail": f"request exceeds {megabytes} MB"} and read == 0


FILE_PART = (b'--x\r\nContent-Disposition: form-data; name="file"; filename="take.m4a"\r\n'
             b'Content-Type: audio/mp4\r\n\r\n')


@pytest.mark.parametrize("path,headers,opening,megabytes", [
    ("/practice_take", MULTIPART, FILE_PART, 65),
    ("/song/request", {"content-type": "application/json"}, b"", 8),
])
def test_an_undeclared_body_is_cut_off_at_the_limit(path, headers, opening, megabytes):
    chunks = [opening] + [b"a" * MEGABYTE] * (megabytes + 20)
    status, body, read = send("POST", path, {"authorization": "Bearer listener", **headers}, chunks)
    assert status == 413 and body == {"detail": f"request exceeds {megabytes} MB"}
    assert megabytes * MEGABYTE < read <= (megabytes + 1) * MEGABYTE


def test_an_ordinary_request_is_unaffected():
    song = json.dumps({"track_id": "song", "title": "Song", "duration": 200}).encode()
    assert len(song) < DEFAULT_LIMIT
    status, body, read = send("POST", "/song/request", {
        "authorization": "Bearer listener", "content-type": "application/json",
        "content-length": str(len(song))}, [song])
    assert status == 200 and body["job"]["state"] == "queued" and read == len(song)


@pytest.mark.parametrize("field,value", [
    ("track_id", "song/../other"), ("track_id", "song-"), ("track_id", ""),
    ("isrc", "US/../track-song"), ("isrc", "USABC1234567890X"),
])
def test_identifiers_that_become_file_names_are_checked(field, value):
    with pytest.raises(ValidationError):
        main.SongRequest(**{"track_id": "song", "title": "Song", field: value})


@pytest.mark.parametrize("isrc", ["USABC1234567", "us-abc-12-34567"])
def test_real_isrc_spellings_are_accepted(isrc):
    assert main.SongRequest(track_id="4uLU6hMCjMI75M1A2tKUQC", title="Song", isrc=isrc).isrc == isrc
