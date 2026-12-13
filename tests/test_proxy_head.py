"""HEAD support on the playback proxy routes (players probe before playing)."""

from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routers.proxy import _dash_hls as dh
from routers.proxy import _relay

MEDIA_URL = "https://media.example.com/video.mp4"
SIZE = 5000


@pytest.fixture
def client(test_db):
    app = FastAPI()
    app.include_router(_relay.router, prefix="/proxy")
    app.include_router(dh.router, prefix="/proxy")
    return TestClient(app)


@pytest.fixture
def upstream():
    """Fake media host; records the Range of every request it receives."""
    ranges = []

    def handler(request):
        start, end = request.headers["range"].removeprefix("bytes=").split("-")
        start, end = int(start), min(int(end or SIZE - 1), SIZE - 1)
        ranges.append((start, end))
        return httpx.Response(
            206,
            stream=httpx.ByteStream(b"x" * (end - start + 1)),
            headers={
                "content-type": "video/mp4",
                "content-length": str(end - start + 1),
                "content-range": f"bytes {start}-{end}/{SIZE}",
            },
        )

    real_client = httpx.AsyncClient

    def fake_client(**kwargs):
        return real_client(transport=httpx.MockTransport(handler))

    with patch.object(_relay.httpx, "AsyncClient", fake_client), patch.object(_relay, "is_safe_url", lambda u: True):
        yield ranges


def _relay_path():
    return _relay.signed_relay_url("http://testserver", MEDIA_URL, content_type="video/mp4")


class TestRelayHead:
    def test_head_returns_headers_without_downloading(self, client, upstream):
        r = client.head(_relay_path())
        assert r.status_code == 200
        assert r.headers["content-length"] == str(SIZE)
        assert r.headers["content-type"] == "video/mp4"
        assert r.headers["accept-ranges"] == "bytes"
        assert r.content == b""
        assert upstream == [(0, 0)]

    def test_head_with_range(self, client, upstream):
        r = client.head(_relay_path(), headers={"Range": "bytes=100-199"})
        assert r.status_code == 206
        assert r.headers["content-range"] == f"bytes 100-199/{SIZE}"
        assert r.headers["content-length"] == "100"
        assert upstream == [(0, 0)]

    def test_head_rejects_bad_signature(self, client, upstream):
        r = client.head(_relay_path().replace("sig=", "sig=x"))
        assert r.status_code == 403
        assert upstream == []

    def test_get_still_streams_body(self, client, upstream):
        r = client.get(_relay_path())
        assert r.status_code == 200
        assert r.content == b"x" * SIZE


class TestDashHlsHead:
    @pytest.mark.parametrize("path", ["master", "media"])
    def test_head_is_allowed(self, client, path):
        with (
            patch.object(dh, "_check", lambda *a: None),
            patch.object(dh, "is_safe_url", lambda u: True),
            patch.object(dh, "index_file", AsyncMock(return_value={})),
            patch.object(dh, "build_media", lambda *a: "#EXTM3U\n"),
            patch.object(dh, "build_master", lambda *a, **k: "#EXTM3U\n"),
            patch.object(dh, "plan_video", lambda *a, **k: []),
            patch.object(dh, "plan_audio", lambda *a, **k: [{}]),
            patch.object(dh, "pick_video", lambda *a: {}),
            patch("ytdlp_wrapper.get_video_info", AsyncMock(return_value={})),
        ):
            query = {"master": "v=abc&h=480", "media": "url=u"}[path]
            # index_file's stub has no "segments"; give the log line something to count.
            dh.index_file.return_value = {"segments": []}
            r = client.head(f"/proxy/dash-hls/{path}?{query}&sig=s&exp=1")
        assert r.status_code == 200
        assert r.headers["content-type"].startswith(dh.HLS_MIME)
