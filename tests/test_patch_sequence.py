"""Long patch sequences: batching, partial results, timeouts and cancellation (#727)."""

import asyncio
import sys
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

import server as srv

sys.path.insert(0, str(Path(__file__).parent.parent / "tools" / "zro-bridge"))

import bridge  # noqa: E402
from backends import argyll_backend  # noqa: E402

_URL = "http://bridge:7070"


class FakeBridge:
    """Stands in for server.httpx.post; each patch takes ``delay`` virtual seconds."""

    def __init__(self, delay=0.0, fail_on=None, error=None):
        self.delay, self.fail_on, self.error = delay, fail_on, error
        self.calls = []

    def __call__(self, url, json, timeout):
        batch = json["patches"]
        self.calls.append((batch, timeout))
        request = httpx.Request("POST", url)
        if len(self.calls) == self.fail_on:
            raise self.error
        if self.delay * len(batch) > timeout.read:
            raise httpx.ReadTimeout("timed out", request=request)
        results = [{"index": i, "label": p["label"], "ok": True} for i, p in enumerate(batch)]
        return httpx.Response(200, json={"results": results}, request=request)


@pytest.fixture
def client():
    srv._sessions.clear()
    srv._zro_bridge.set(_URL)
    yield TestClient(srv.app)
    srv._sessions.clear()
    srv._zro_bridge.set("")


def _run(client, count, fake):
    sid = client.post("/api/session", json={"tv_key": "u8g"}).json()["id"]
    patches = [
        {"nits": 100, "r": i, "g": i, "b": i, "priority": "high", "label": f"p{i}"}
        for i in range(count)
    ]
    with patch("server.httpx.post", side_effect=fake):
        return client.post(f"/api/session/{sid}/suggested-patches/run", json={"patches": patches})


def test_sequence_longer_than_old_limit_succeeds(client):
    fake = FakeBridge(delay=2.0)  # 30 patches = 60 s, twice the old fixed timeout
    r = _run(client, 30, fake)
    assert r.status_code == 200
    body = r.json()
    assert (body["accepted"], body["succeeded"], body["complete"]) == (30, 30, True)
    assert body["error"] is None
    assert [x["index"] for x in body["results"]] == list(range(30))
    assert [x["label"] for x in body["results"]] == [f"p{i}" for i in range(30)]
    assert all(t.connect == srv._ZRO_CONNECT_TIMEOUT_S for _, t in fake.calls)


def test_read_timeout_follows_batch_size_and_allowance(client, monkeypatch):
    monkeypatch.setattr(srv, "_ZRO_PATCH_ALLOWANCE_S", 3.0)
    fake = FakeBridge()
    _run(client, 7, fake)
    assert [(len(b), t.read) for b, t in fake.calls] == [(5, 15.0), (2, 6.0)]


def test_failure_on_third_batch_keeps_first_two(client):
    fake = FakeBridge(fail_on=3, error=httpx.ReadTimeout("timed out"))
    r = _run(client, 20, fake)
    assert r.status_code == 200
    body = r.json()
    assert (body["accepted"], body["succeeded"], body["complete"]) == (20, 10, False)
    assert [x["label"] for x in body["results"]] == [f"p{i}" for i in range(10)]
    assert "timed out" in body["error"]
    assert len(fake.calls) == 3


@pytest.mark.parametrize("error, status", [
    (httpx.ReadTimeout("t"), 504),
    (httpx.ConnectTimeout("t"), 502),
    (httpx.ConnectError("refused"), 502),
    (RuntimeError("boom"), 500),
])
def test_failure_with_nothing_measured_is_an_http_error(client, error, status):
    r = _run(client, 8, FakeBridge(fail_on=1, error=error))
    assert r.status_code == status


@pytest.mark.parametrize("payload", [b"not json", b"[]", b'{"accepted": 1}'])
def test_junk_bridge_reply_is_a_500(client, payload):
    def junk(url, json, timeout):
        return httpx.Response(200, content=payload, request=httpx.Request("POST", url))

    assert _run(client, 3, junk).status_code == 500


@pytest.mark.parametrize("index", [None, "3"])
def test_unusable_bridge_index_falls_back_to_position(client, index):
    def post(url, json, timeout):
        results = [{"index": index, "ok": True} for _ in json["patches"]]
        return httpx.Response(200, json={"results": results}, request=httpx.Request("POST", url))

    r = _run(client, 7, post)
    assert r.status_code == 200
    assert [x["index"] for x in r.json()["results"]] == list(range(7))


def test_repass_batches_and_reports_partial_dispatch(client):
    sid = client.post("/api/session", json={"tv_key": "u8g"}).json()["id"]
    client.post(f"/api/session/{sid}/mode", json={"mode": "SDR"})
    labels = [f"White {p}%" for p in range(10, 71, 10)]
    for fake, dispatched in (
        (FakeBridge(), True),
        (FakeBridge(fail_on=2, error=httpx.ReadTimeout("t")), False),
    ):
        with patch("server.httpx.post", side_effect=fake):
            r = client.post(
                f"/api/session/{sid}/repass", json={"action": "repatch", "patches": labels},
            )
        assert r.status_code == 200
        assert r.json()["decision"]["dogegen_dispatched"] is dispatched
        assert [len(b) for b, _ in fake.calls] == [5, 2]


def _post_patch(client, sid, rgb, fake):
    patches = [{
        "nits": 100, "r": rgb[0], "g": rgb[1], "b": rgb[2],
        "priority": "high", "label": "probe",
    }]
    with patch("server.httpx.post", side_effect=fake):
        return client.post(f"/api/session/{sid}/suggested-patches/run", json={"patches": patches})


def test_10bit_codes_reach_the_bridge_unchanged(client):
    sid = client.post("/api/session", json={"tv_key": "u8g"}).json()["id"]
    client.post(f"/api/session/{sid}/code-scale", json={"code_scale": "10bit"})
    fake = FakeBridge()
    r = _post_patch(client, sid, (512, 512, 512), fake)
    assert r.status_code == 200
    sent = fake.calls[0][0][0]
    assert (sent["r"], sent["g"], sent["b"]) == (512, 512, 512)


def test_8bit_code_above_max_is_rejected(client):
    sid = client.post("/api/session", json={"tv_key": "u8g"}).json()["id"]
    fake = FakeBridge()
    r = _post_patch(client, sid, (512, 0, 0), fake)
    assert r.status_code == 400
    assert fake.calls == []


def test_batching_stops_when_caller_is_gone():
    fake = FakeBridge()
    patches = [{"label": str(i)} for i in range(20)]
    with patch("server.httpx.post", side_effect=fake):
        results, failure = srv._send_patch_sequence(
            _URL, patches, cancelled=lambda: len(fake.calls) >= 2,
        )
    assert (len(results), failure) == (10, None)


def test_bridge_stops_measuring_after_client_disconnects(monkeypatch):
    reads = []

    async def fake_read(*args, **kwargs):
        reads.append(1)
        return {"ok": True}

    class Request:
        async def is_disconnected(self):
            return len(reads) >= 2

    monkeypatch.setitem(bridge._config, "backend", "argyll")
    monkeypatch.setattr(argyll_backend, "read_xyz_async", fake_read)
    body = {"patches": [{"r": i} for i in range(10)]}
    out = asyncio.run(bridge.trigger_measure_sequence(body, Request()))
    assert len(reads) == 2
    assert len(out["results"]) == 2
