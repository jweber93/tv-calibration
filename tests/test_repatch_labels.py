"""Regression tests for #733: repatch label -> RGB conversion.

Labels like "Red 75%" and "Black" must scale the colour's channels between
the signal range's black and white codes, bare r,g,b triplets must pass
through, and unparseable labels must be reported and skipped instead of
dispatched as near-white.
"""
import pytest
from fastapi.testclient import TestClient

import server as srv
from server import app


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def session_id(client):
    resp = client.post("/api/session", json={"tv_key": "u8g"})
    assert resp.status_code == 200
    return resp.json()["id"]


# The four rows from issue #733 plus Black/White, over the three ranges.
LABEL_CASES = [
    ("Red 75%", "limited", "8bit", [180, 16, 16]),
    ("Red 100%", "limited", "8bit", [235, 16, 16]),
    ("Black", "limited", "8bit", [16, 16, 16]),
    ("White", "limited", "8bit", [235, 235, 235]),
    ("235,16,16", "limited", "8bit", [235, 16, 16]),
    ("Red 75%", "full", "8bit", [191, 0, 0]),
    ("Red 100%", "full", "8bit", [255, 0, 0]),
    ("Black", "full", "8bit", [0, 0, 0]),
    ("White", "full", "8bit", [255, 255, 255]),
    ("235,16,16", "full", "8bit", [235, 16, 16]),
    ("Red 75%", "full", "10bit", [767, 0, 0]),
    ("Red 100%", "full", "10bit", [1023, 0, 0]),
    ("Black", "full", "10bit", [0, 0, 0]),
    ("White", "full", "10bit", [1023, 1023, 1023]),
    ("235,16,16", "full", "10bit", [235, 16, 16]),
    ("Red", "limited", "10bit", [235, 16, 16]),
]


@pytest.mark.parametrize(
    "label,signal_range,code_scale",
    [
        ("999,0,0", "full", "8bit"),
        ("0,256,0", "limited", "8bit"),
        ("1024,0,0", "full", "10bit"),
    ],
)
def test_out_of_range_triplet_returns_none(label, signal_range, code_scale):
    assert srv._label_to_rgb(label, signal_range, code_scale) is None


@pytest.mark.parametrize("label,signal_range,code_scale,expected", LABEL_CASES)
def test_label_to_rgb_issue_rows(label, signal_range, code_scale, expected):
    assert srv._label_to_rgb(label, signal_range, code_scale) == expected


@pytest.mark.parametrize("label", ["mystery label", "42", "", "patch"])
def test_unparseable_label_returns_none(label):
    assert srv._label_to_rgb(label, "full", "8bit") is None


def test_repatch_skips_unparseable_labels(client, session_id, monkeypatch):
    srv._sessions[session_id]["signal_range"] = "full"
    srv._sessions[session_id]["code_scale"] = "8bit"
    srv._zro_bridge.set("http://bridge.invalid")
    dispatched = []

    def fake_send(url, patches, on_batch=None):
        dispatched.extend(p["label"] for p in patches)
        return len(patches), None

    monkeypatch.setattr(srv, "_send_patch_sequence", fake_send)
    resp = client.post(f"/api/session/{session_id}/repass", json={
        "action": "repatch",
        "patches": ["Red 75%", "mystery label"],
    })
    assert resp.status_code == 200
    decision = resp.json()["decision"]
    assert decision["skipped_labels"] == ["mystery label"]
    assert decision["dogegen_dispatched"] is True
    assert dispatched == ["Red 75%"]