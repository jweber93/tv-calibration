"""Tests for calibrator/adb_control.py and the /api/adb/* endpoints."""
import subprocess
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import calibrator.adb_control as adb_mod
from server import app, _sessions
import server as server_module


# ── Fixtures ──────────────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def clear_sessions():
    _sessions.clear()
    server_module._watched_session_id = None
    yield
    _sessions.clear()
    server_module._watched_session_id = None


@pytest.fixture
def client():
    return TestClient(app)


def _completed(returncode=0, stdout="", stderr=""):
    result = MagicMock(spec=subprocess.CompletedProcess)
    result.returncode = returncode
    result.stdout = stdout
    result.stderr = stderr
    return result


# ── Unit tests: adb_control module ────────────────────────────────────────────

class TestAdbTimeoutHandling:
    """#646: _adb's TimeoutExpired handler must not assume exc.stdout is bytes.

    subprocess.run(..., text=True) yields a str exc.stdout on Windows (and can
    on POSIX too); only an untouched pipe with no text-mode decoding applied
    yields bytes/None. Both must degrade to the rc=124 sentinel, never raise.
    """

    def test_str_partial_stdout_no_raise(self):
        exc = subprocess.TimeoutExpired(cmd=["adb"], timeout=15)
        exc.stdout = "partial\n"  # set via the .stdout property, as _adb reads it
        assert isinstance(exc.stdout, str)
        with patch("subprocess.run", side_effect=exc):
            result = adb_mod._adb("shell", "echo hi")
        assert result.returncode == 124
        assert result.stdout == "partial\n"

    def test_bytes_partial_stdout_no_raise(self):
        exc = subprocess.TimeoutExpired(cmd=["adb"], timeout=15)
        exc.stdout = b"partial\n"
        with patch("subprocess.run", side_effect=exc):
            result = adb_mod._adb("shell", "echo hi")
        assert result.returncode == 124
        assert result.stdout == "partial\n"

    def test_none_stdout_no_raise(self):
        exc = subprocess.TimeoutExpired(cmd=["adb"], timeout=15)
        exc.stdout = None
        with patch("subprocess.run", side_effect=exc):
            result = adb_mod._adb("shell", "echo hi")
        assert result.returncode == 124
        assert result.stdout == ""

    def test_falls_back_to_output_when_stdout_unset(self):
        """Defensive fallback: read .output if .stdout is somehow unset."""
        exc = subprocess.TimeoutExpired(cmd=["adb"], timeout=15, output="partial\n")
        with patch("subprocess.run", side_effect=exc):
            result = adb_mod._adb("shell", "echo hi")
        assert result.returncode == 124
        assert result.stdout == "partial\n"

    def test_non_utf8_partial_stdout_does_not_raise(self):
        """A decode error on partial bytes must not turn a timeout into a crash."""
        exc = subprocess.TimeoutExpired(cmd=["adb"], timeout=15)
        exc.stdout = b"\xff\xfepartial"
        with patch("subprocess.run", side_effect=exc):
            result = adb_mod._adb("shell", "echo hi")
        assert result.returncode == 124
        assert isinstance(result.stdout, str)


class TestAdbMissingBinary:
    """#701: missing/unexecutable adb must degrade to rc=127, not raise."""

    def test_adb_returns_rc_127_on_file_not_found(self):
        exc = FileNotFoundError(2, "No such file or directory", "adb")
        with patch("subprocess.run", side_effect=exc):
            result = adb_mod._adb("devices")
        assert result.returncode == 127
        assert result.stdout == ""
        assert result.stderr == "adb not found on PATH"

    def test_adb_returns_rc_127_on_os_error(self):
        exc = PermissionError(13, "Permission denied", "adb")
        with patch("subprocess.run", side_effect=exc):
            result = adb_mod._adb("devices")
        assert result.returncode == 127
        assert result.stdout == ""
        assert "Permission denied" in result.stderr

    def test_set_cms_value_returns_ok_false_when_adb_missing(self):
        exc = FileNotFoundError(2, "No such file or directory", "adb")
        with patch("subprocess.run", side_effect=exc):
            result = adb_mod.set_cms_value("Red", "Hue", 3)
        assert result["ok"] is False
        assert result["stderr"] == "adb not found on PATH"

    def test_push_cms_tool_returns_ok_false_when_adb_missing(self):
        exc = FileNotFoundError(2, "No such file or directory", "adb")
        with patch("subprocess.run", side_effect=exc), \
             patch("pathlib.Path.exists", return_value=True):
            result = adb_mod.push_cms_tool()
        assert result["ok"] is False
        assert result["stdout"] == ""
        assert "adb" in result["stderr"]


class TestGetConnectedDevices:
    def test_parses_device_list(self):
        output = "List of devices attached\n192.168.1.100:5555\tdevice\n"
        with patch("subprocess.run", return_value=_completed(stdout=output)):
            assert adb_mod.get_connected_devices() == ["192.168.1.100:5555"]

    def test_empty_when_no_devices(self):
        output = "List of devices attached\n"
        with patch("subprocess.run", return_value=_completed(stdout=output)):
            assert adb_mod.get_connected_devices() == []

    def test_ignores_offline_devices(self):
        output = "List of devices attached\n192.168.1.100:5555\toffline\n"
        with patch("subprocess.run", return_value=_completed(stdout=output)):
            assert adb_mod.get_connected_devices() == []

    def test_multiple_devices(self):
        output = (
            "List of devices attached\n"
            "192.168.1.100:5555\tdevice\n"
            "192.168.1.101:5555\tdevice\n"
        )
        with patch("subprocess.run", return_value=_completed(stdout=output)):
            devices = adb_mod.get_connected_devices()
            assert devices == ["192.168.1.100:5555", "192.168.1.101:5555"]


class TestIsCmsToolDeployed:
    def test_deployed(self):
        with patch("subprocess.run", return_value=_completed(returncode=0, stdout="/data/local/tmp/cms_tool.dex\n")):
            assert adb_mod.is_cms_tool_deployed() is True

    def test_not_deployed(self):
        with patch("subprocess.run", return_value=_completed(returncode=1, stderr="No such file")):
            assert adb_mod.is_cms_tool_deployed() is False


class TestSetCmsValue:
    def test_valid_call_uses_app_process(self):
        mock = _completed(stdout="OK set_hue ch=1 val=3 ret=0")
        with patch("subprocess.run", return_value=mock) as run:
            result = adb_mod.set_cms_value("Red", "Hue", 3)
        assert result["ok"] is True
        # Verify app_process is invoked, not am start
        shell_cmd = run.call_args[0][0]
        assert "app_process" in " ".join(shell_cmd)
        assert "am start" not in " ".join(shell_cmd)
        assert "set_hue" in " ".join(shell_cmd)
        assert "1" in " ".join(shell_cmd)   # channel 1 = Red
        assert "3" in " ".join(shell_cmd)   # value

    def test_saturation_uses_correct_action(self):
        mock = _completed(stdout="OK set_saturation ch=5 val=-2 ret=0")
        with patch("subprocess.run", return_value=mock) as run:
            adb_mod.set_cms_value("Cyan", "Saturation", -2)
        shell_cmd = " ".join(run.call_args[0][0])
        assert "set_saturation" in shell_cmd
        assert "5" in shell_cmd   # channel 5 = Cyan
        assert "-2" in shell_cmd

    def test_brightness_uses_correct_action(self):
        mock = _completed(stdout="OK set_brightness ch=2 val=10 ret=0")
        with patch("subprocess.run", return_value=mock) as run:
            adb_mod.set_cms_value("Green", "Brightness", 10)
        shell_cmd = " ".join(run.call_args[0][0])
        assert "set_brightness" in shell_cmd
        assert "2" in shell_cmd   # channel 2 = Green

    def test_passes_device_serial(self):
        mock = _completed(stdout="OK set_hue ch=3 val=0 ret=0")
        with patch("subprocess.run", return_value=mock) as run:
            adb_mod.set_cms_value("Blue", "Hue", 0, device="192.168.1.5:5555")
        cmd = run.call_args[0][0]
        assert "-s" in cmd
        assert "192.168.1.5:5555" in cmd

    def test_all_six_channels_resolve(self):
        for colour, channel_id in adb_mod.CMS_CHANNELS.items():
            mock = _completed(stdout=f"OK set_hue ch={channel_id} val=0 ret=0")
            with patch("subprocess.run", return_value=mock) as run:
                adb_mod.set_cms_value(colour, "Hue", 0)
            assert str(channel_id) in " ".join(run.call_args[0][0])

    def test_raises_on_unknown_channel(self):
        with pytest.raises(ValueError, match="Unknown channel"):
            adb_mod.set_cms_value("Purple", "Hue", 0)

    def test_raises_on_unknown_control(self):
        with pytest.raises(ValueError, match="Unknown control"):
            adb_mod.set_cms_value("Red", "Tint", 0)

    def test_raises_on_out_of_range_value_high(self):
        with pytest.raises(ValueError, match="out of range"):
            adb_mod.set_cms_value("Red", "Hue", 11)

    def test_raises_on_out_of_range_value_low(self):
        with pytest.raises(ValueError, match="out of range"):
            adb_mod.set_cms_value("Red", "Hue", -11)

    def test_boundary_values_accepted(self):
        for v in (adb_mod.CMS_MIN, 0, adb_mod.CMS_MAX):
            mock = _completed(stdout=f"OK set_hue ch=1 val={v} ret=0")
            with patch("subprocess.run", return_value=mock):
                result = adb_mod.set_cms_value("Red", "Hue", v)
            assert result["ok"] is True

    def test_ok_false_if_stdout_not_ok(self):
        mock = _completed(returncode=0, stdout="ERROR: something wrong")
        with patch("subprocess.run", return_value=mock):
            result = adb_mod.set_cms_value("Red", "Hue", 0)
        assert result["ok"] is False


class TestGetCmsValue:
    def test_parses_value_line(self):
        mock = _completed(stdout="VALUE 5\n")
        with patch("subprocess.run", return_value=mock):
            result = adb_mod.get_cms_value("Red", "Hue")
        assert result["ok"] is True
        assert result["value"] == 5

    def test_parses_negative_value(self):
        mock = _completed(stdout="VALUE -3\n")
        with patch("subprocess.run", return_value=mock):
            result = adb_mod.get_cms_value("Cyan", "Saturation")
        assert result["value"] == -3

    def test_raises_on_unknown_channel(self):
        with pytest.raises(ValueError, match="Unknown channel"):
            adb_mod.get_cms_value("Purple", "Hue")

    def test_raises_on_unknown_control(self):
        with pytest.raises(ValueError, match="Unknown control"):
            adb_mod.get_cms_value("Red", "Tint")


class TestGetAllCmsValues:
    def test_parses_all_channels(self):
        output = (
            "Red hue=5 sat=0 bri=0\n"
            "Green hue=0 sat=-3 bri=0\n"
            "Blue hue=0 sat=0 bri=2\n"
            "Yellow hue=0 sat=0 bri=0\n"
            "Cyan hue=0 sat=0 bri=0\n"
            "Magenta hue=0 sat=0 bri=0\n"
        )
        with patch("subprocess.run", return_value=_completed(stdout=output)):
            result = adb_mod.get_all_cms_values()
        assert result["ok"] is True
        assert result["values"]["Red"]["hue"] == 5
        assert result["values"]["Green"]["sat"] == -3
        assert result["values"]["Blue"]["bri"] == 2


class TestResetCms:
    def test_sets_all_channels_to_zero(self):
        mock = _completed(stdout="OK set_hue ch=1 val=0 ret=0")
        with patch("subprocess.run", return_value=mock) as run:
            result = adb_mod.reset_cms()
        assert result["ok"] is True
        # 6 channels × 3 controls = 18 calls
        assert run.call_count == 18

    def test_ok_false_on_any_failure(self):
        # First call succeeds, rest fail
        responses = [_completed(stdout="OK set_hue ch=1 val=0 ret=0")] + \
                    [_completed(returncode=1, stderr="error")] * 17
        with patch("subprocess.run", side_effect=responses):
            result = adb_mod.reset_cms()
        assert result["ok"] is False

    def test_non_timeout_failure_excluded_from_completed_on_later_timeout(self):
        """#647: a non-timeout failed slot must never land in `completed` —
        callers compute the retry set as all-slots minus completed, so a
        failed slot that sneaks into `completed` is silently skipped on retry.
        Slot 0 succeeds, slot 1 fails (non-timeout), slot 2 times out — the
        partial-progress `completed` list must contain only slot 0."""
        responses = [
            _completed(stdout="OK set_hue ch=1 val=0 ret=0"),  # Red/set_hue: ok
            _completed(returncode=1, stderr="bad state"),       # Red/set_saturation: fails
            _completed(returncode=124, stderr="timed out"),     # Red/set_brightness: timeout
        ]
        with patch("subprocess.run", side_effect=responses):
            result = adb_mod.reset_cms()
        assert result["partial"] is True
        assert result["completed"] == ["Red/set_hue"]
        assert "Red/set_saturation" not in result["completed"]
        assert result["failed_at"] == "Red/set_brightness"


class TestGetAdbStatus:
    def test_connected_with_tool_deployed(self):
        with patch.object(adb_mod, "get_connected_devices", return_value=["tv:5555"]), \
             patch.object(adb_mod, "is_cms_tool_deployed", return_value=True):
            st = adb_mod.get_adb_status()
        assert st["connected"] is True
        assert st["cms_tool_deployed"] is True
        assert st["devices"] == ["tv:5555"]
        assert st["device"] == "tv:5555"

    def test_not_connected(self):
        with patch.object(adb_mod, "get_connected_devices", return_value=[]), \
             patch.object(adb_mod, "is_cms_tool_deployed", return_value=False):
            st = adb_mod.get_adb_status()
        assert st["connected"] is False
        assert st["cms_tool_deployed"] is False
        assert st["device"] is None

    def test_connected_tool_not_deployed(self):
        with patch.object(adb_mod, "get_connected_devices", return_value=["tv:5555"]), \
             patch.object(adb_mod, "is_cms_tool_deployed", return_value=False):
            st = adb_mod.get_adb_status()
        assert st["connected"] is True
        assert st["cms_tool_deployed"] is False


# ── Integration tests: /api/adb/* endpoints ───────────────────────────────────

class TestAdbStatusEndpoint:
    def test_returns_status_dict(self, client):
        with patch.object(adb_mod, "get_connected_devices", return_value=["tv:5555"]), \
             patch.object(adb_mod, "is_cms_tool_deployed", return_value=True):
            r = client.get("/api/adb/status")
        assert r.status_code == 200
        data = r.json()
        assert data["connected"] is True
        assert "devices" in data
        assert "cms_tool_deployed" in data

    def test_passes_device_query_param(self, client):
        with patch.object(adb_mod, "get_adb_status", return_value={
            "connected": True, "devices": ["tv:5555"],
            "cms_tool_deployed": True, "device": "tv:5555"
        }) as mock_status:
            r = client.get("/api/adb/status?device=tv%3A5555")
        assert r.status_code == 200
        mock_status.assert_called_once_with(device="tv:5555")


class TestAdbCallHelper:
    """server._adb_call preserves each endpoint's historical error mapping."""

    def test_ok_result_passes_through(self):
        result = {"ok": True, "stdout": "OK", "stderr": ""}
        assert server_module._adb_call(lambda: result) == result

    def test_value_error_is_400_when_mapped(self):
        def fn():
            raise ValueError("bad channel")

        with pytest.raises(HTTPException) as excinfo:
            server_module._adb_call(fn, map_value_error=True)
        assert excinfo.value.status_code == 400
        assert excinfo.value.detail == "bad channel"

    def test_value_error_is_500_when_unmapped(self):
        def fn():
            raise ValueError("bad channel")

        with pytest.raises(HTTPException) as excinfo:
            server_module._adb_call(fn)
        assert excinfo.value.status_code == 500
        assert excinfo.value.detail == "ADB error: bad channel"

    def test_other_exception_is_500(self):
        def fn():
            raise RuntimeError("boom")

        with pytest.raises(HTTPException) as excinfo:
            server_module._adb_call(fn, map_value_error=True)
        assert excinfo.value.status_code == 500
        assert excinfo.value.detail == "ADB error: boom"

    def test_not_ok_is_502_with_default_prefix(self):
        result = {"ok": False, "stdout": "", "stderr": "no devices"}
        with pytest.raises(HTTPException) as excinfo:
            server_module._adb_call(lambda: result)
        assert excinfo.value.status_code == 502
        assert excinfo.value.detail == "ADB command failed: no devices"

    def test_not_ok_falls_back_to_stdout(self):
        result = {"ok": False, "stdout": "push failed", "stderr": ""}
        with pytest.raises(HTTPException) as excinfo:
            server_module._adb_call(lambda: result, failure_prefix="Push failed")
        assert excinfo.value.detail == "Push failed: push failed"

    def test_check_ok_false_returns_not_ok_result(self):
        result = {"ok": False, "stdout": "", "stderr": ""}
        assert server_module._adb_call(lambda: result, check_ok=False) == result

    def test_exempt_ok_false_passes_through(self):
        result = {"ok": False, "stdout": "", "stderr": "adb failed to execute: adb"}
        def exempt(r):
            return (r["stderr"] or "").startswith("adb failed to execute:")
        assert server_module._adb_call(lambda: result, ok_false_exempt=exempt) == result

    def test_kwargs_forwarded(self):
        seen = {}
        server_module._adb_call(lambda **kw: seen.update(kw) or {"ok": True, "stdout": "", "stderr": ""}, device="tv:5555")
        assert seen == {"device": "tv:5555"}


class TestAdbCmsPushEndpoint:
    def test_successful_push(self, client):
        with patch.object(adb_mod, "push_cms_tool",
                          return_value={"ok": True, "stdout": "1 file pushed", "stderr": ""}):
            r = client.post("/api/adb/cms/push")
        assert r.status_code == 200

    def test_failed_push_returns_502(self, client):
        with patch.object(adb_mod, "push_cms_tool",
                          return_value={"ok": False, "stdout": "", "stderr": "no devices"}):
            r = client.post("/api/adb/cms/push")
        assert r.status_code == 502

    def test_missing_adb_returns_ok_false(self, client):
        exc = FileNotFoundError(2, "No such file or directory", "adb")
        with patch("subprocess.run", side_effect=exc), \
             patch("pathlib.Path.exists", return_value=True):
            r = client.post("/api/adb/cms/push")
        assert r.status_code == 200
        assert r.json()["ok"] is False


class TestAdbCmsSetEndpoint:
    def test_valid_request_returns_ok(self, client):
        with patch.object(adb_mod, "set_cms_value",
                          return_value={"ok": True, "stdout": "OK set_hue ch=1 val=3 ret=0", "stderr": ""}):
            r = client.post("/api/adb/cms/set",
                            json={"channel": "Red", "control": "Hue", "value": 3})
        assert r.status_code == 200
        assert r.json()["ok"] is True

    def test_invalid_channel_returns_400(self, client):
        r = client.post("/api/adb/cms/set",
                        json={"channel": "Purple", "control": "Hue", "value": 0})
        assert r.status_code == 400

    def test_invalid_control_returns_400(self, client):
        r = client.post("/api/adb/cms/set",
                        json={"channel": "Red", "control": "Tint", "value": 0})
        assert r.status_code == 400

    def test_out_of_range_value_returns_400(self, client):
        r = client.post("/api/adb/cms/set",
                        json={"channel": "Red", "control": "Hue", "value": 99})
        assert r.status_code == 400

    def test_adb_failure_returns_502(self, client):
        with patch.object(adb_mod, "set_cms_value",
                          return_value={"ok": False, "stdout": "", "stderr": "error: no devices"}):
            r = client.post("/api/adb/cms/set",
                            json={"channel": "Red", "control": "Hue", "value": 0})
        assert r.status_code == 502

    def test_all_channels_accepted(self, client):
        for ch in adb_mod.CMS_CHANNELS:
            with patch.object(adb_mod, "set_cms_value",
                              return_value={"ok": True, "stdout": "OK", "stderr": ""}):
                r = client.post("/api/adb/cms/set",
                                json={"channel": ch, "control": "Hue", "value": 0})
            assert r.status_code == 200, f"Failed for channel {ch}"

    def test_all_controls_accepted(self, client):
        for ctrl in adb_mod.CMS_SET_ACTIONS:
            with patch.object(adb_mod, "set_cms_value",
                              return_value={"ok": True, "stdout": "OK", "stderr": ""}):
                r = client.post("/api/adb/cms/set",
                                json={"channel": "Red", "control": ctrl, "value": 0})
            assert r.status_code == 200, f"Failed for control {ctrl}"


class TestAdbCmsGetEndpoint:
    def test_valid_get_returns_value(self, client):
        with patch.object(adb_mod, "get_cms_value",
                          return_value={"ok": True, "value": 5, "stdout": "VALUE 5", "stderr": ""}):
            r = client.post("/api/adb/cms/get",
                            json={"channel": "Red", "control": "Hue"})
        assert r.status_code == 200
        assert r.json()["value"] == 5

    def test_invalid_channel_returns_400(self, client):
        r = client.post("/api/adb/cms/get",
                        json={"channel": "Purple", "control": "Hue"})
        assert r.status_code == 400


class TestAdbCmsGetAllEndpoint:
    def test_returns_all_values(self, client):
        values = {c: {"hue": 0, "sat": 0, "bri": 0} for c in adb_mod.CMS_CHANNELS}
        with patch.object(adb_mod, "get_all_cms_values",
                          return_value={"ok": True, "values": values, "stdout": "", "stderr": ""}):
            r = client.get("/api/adb/cms/all")
        assert r.status_code == 200
        assert len(r.json()["values"]) == 6


class TestAdjustCmsValue:
    """Unit tests for adb_control.adjust_cms_value()."""

    def test_adds_delta_to_current(self):
        """current=5, delta=-2 → set_cms_value called with 3."""
        get_result = {"ok": True, "value": 5, "stdout": "VALUE 5", "stderr": ""}
        set_result = {"ok": True, "stdout": "OK", "stderr": ""}
        with patch.object(adb_mod, "get_cms_value", return_value=get_result), \
             patch.object(adb_mod, "set_cms_value", return_value=set_result) as mock_set:
            result = adb_mod.adjust_cms_value("Red", "Hue", -2)
        assert result["ok"] is True
        assert result["old_value"] == 5
        assert result["new_value"] == 3
        mock_set.assert_called_once_with("Red", "Hue", 3, device=None)

    def test_clamps_to_minimum(self):
        """current=-8, delta=-5 → clamped to -10, not -13."""
        get_result = {"ok": True, "value": -8, "stdout": "VALUE -8", "stderr": ""}
        set_result = {"ok": True, "stdout": "OK", "stderr": ""}
        with patch.object(adb_mod, "get_cms_value", return_value=get_result), \
             patch.object(adb_mod, "set_cms_value", return_value=set_result) as mock_set:
            result = adb_mod.adjust_cms_value("Red", "Hue", -5)
        assert result["ok"] is True
        assert result["new_value"] == -10
        mock_set.assert_called_once_with("Red", "Hue", -10, device=None)

    def test_clamps_to_maximum(self):
        """current=9, delta=5 → clamped to 10, not 14."""
        get_result = {"ok": True, "value": 9, "stdout": "VALUE 9", "stderr": ""}
        set_result = {"ok": True, "stdout": "OK", "stderr": ""}
        with patch.object(adb_mod, "get_cms_value", return_value=get_result), \
             patch.object(adb_mod, "set_cms_value", return_value=set_result) as mock_set:
            result = adb_mod.adjust_cms_value("Green", "Saturation", 5)
        assert result["ok"] is True
        assert result["new_value"] == 10
        mock_set.assert_called_once_with("Green", "Saturation", 10, device=None)

    def test_no_set_when_value_unchanged(self):
        """current=3, delta=0 → no set call, returns ok with new_value=old_value."""
        get_result = {"ok": True, "value": 3, "stdout": "VALUE 3", "stderr": ""}
        with patch.object(adb_mod, "get_cms_value", return_value=get_result), \
             patch.object(adb_mod, "set_cms_value") as mock_set:
            result = adb_mod.adjust_cms_value("Blue", "Brightness", 0)
        assert result["ok"] is True
        assert result["old_value"] == 3
        assert result["new_value"] == 3
        mock_set.assert_not_called()

    def test_returns_error_when_get_fails(self):
        """get_cms_value failure → adjust returns ok=False without calling set."""
        get_result = {"ok": False, "value": None, "stdout": "", "stderr": "no devices"}
        with patch.object(adb_mod, "get_cms_value", return_value=get_result), \
             patch.object(adb_mod, "set_cms_value") as mock_set:
            result = adb_mod.adjust_cms_value("Red", "Hue", 1)
        assert result["ok"] is False
        mock_set.assert_not_called()

    def test_returns_error_when_set_fails(self):
        """get succeeds, set fails → adjust returns ok=False with old_value."""
        get_result = {"ok": True, "value": 2, "stdout": "VALUE 2", "stderr": ""}
        set_result = {"ok": False, "stdout": "", "stderr": "timeout"}
        with patch.object(adb_mod, "get_cms_value", return_value=get_result), \
             patch.object(adb_mod, "set_cms_value", return_value=set_result):
            result = adb_mod.adjust_cms_value("Red", "Hue", 1)
        assert result["ok"] is False
        assert result["old_value"] == 2
        assert result["new_value"] is None

    def test_invalid_channel_raises(self):
        with pytest.raises(ValueError, match="Unknown channel"):
            adb_mod.adjust_cms_value("Purple", "Hue", 1)

    def test_invalid_control_raises(self):
        with pytest.raises(ValueError, match="Unknown control"):
            adb_mod.adjust_cms_value("Red", "Tint", 1)

    def test_passes_device_serial(self):
        get_result = {"ok": True, "value": 0, "stdout": "VALUE 0", "stderr": ""}
        set_result = {"ok": True, "stdout": "OK", "stderr": ""}
        with patch.object(adb_mod, "get_cms_value", return_value=get_result), \
             patch.object(adb_mod, "set_cms_value", return_value=set_result) as mock_set:
            adb_mod.adjust_cms_value("Red", "Hue", 1, device="ABC123")
        mock_set.assert_called_once_with("Red", "Hue", 1, device="ABC123")


class TestAdbCmsAdjustEndpoint:
    """Integration tests for POST /api/adb/cms/adjust."""

    def test_valid_adjust_returns_ok(self, client):
        get_result = {"ok": True, "value": 5, "stdout": "VALUE 5", "stderr": ""}
        set_result = {"ok": True, "stdout": "OK", "stderr": ""}
        with patch.object(adb_mod, "get_cms_value", return_value=get_result), \
             patch.object(adb_mod, "set_cms_value", return_value=set_result):
            r = client.post("/api/adb/cms/adjust",
                            json={"channel": "Red", "control": "Hue", "delta": -2})
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["old_value"] == 5
        assert body["new_value"] == 3

    def test_invalid_channel_returns_400(self, client):
        r = client.post("/api/adb/cms/adjust",
                        json={"channel": "Purple", "control": "Hue", "delta": 1})
        assert r.status_code == 400

    def test_invalid_control_returns_400(self, client):
        r = client.post("/api/adb/cms/adjust",
                        json={"channel": "Red", "control": "Tint", "delta": 1})
        assert r.status_code == 400

    def test_get_failure_returns_502(self, client):
        get_result = {"ok": False, "value": None, "stdout": "", "stderr": "no devices"}
        with patch.object(adb_mod, "get_cms_value", return_value=get_result):
            r = client.post("/api/adb/cms/adjust",
                            json={"channel": "Red", "control": "Hue", "delta": 1})
        assert r.status_code == 502

    def test_set_failure_returns_502(self, client):
        get_result = {"ok": True, "value": 3, "stdout": "VALUE 3", "stderr": ""}
        set_result = {"ok": False, "stdout": "", "stderr": "timeout"}
        with patch.object(adb_mod, "get_cms_value", return_value=get_result), \
             patch.object(adb_mod, "set_cms_value", return_value=set_result):
            r = client.post("/api/adb/cms/adjust",
                            json={"channel": "Red", "control": "Hue", "delta": 1})
        assert r.status_code == 502

    def test_all_channels_accepted(self, client):
        get_result = {"ok": True, "value": 0, "stdout": "VALUE 0", "stderr": ""}
        set_result = {"ok": True, "stdout": "OK", "stderr": ""}
        for ch in adb_mod.CMS_CHANNELS:
            with patch.object(adb_mod, "get_cms_value", return_value=get_result), \
                 patch.object(adb_mod, "set_cms_value", return_value=set_result):
                r = client.post("/api/adb/cms/adjust",
                                json={"channel": ch, "control": "Hue", "delta": 0})
            assert r.status_code == 200, f"Failed for channel {ch}"

    def test_all_controls_accepted(self, client):
        get_result = {"ok": True, "value": 0, "stdout": "VALUE 0", "stderr": ""}
        set_result = {"ok": True, "stdout": "OK", "stderr": ""}
        for ctrl in adb_mod.CMS_SET_ACTIONS:
            with patch.object(adb_mod, "get_cms_value", return_value=get_result), \
                 patch.object(adb_mod, "set_cms_value", return_value=set_result):
                r = client.post("/api/adb/cms/adjust",
                                json={"channel": "Red", "control": ctrl, "delta": 0})
            assert r.status_code == 200, f"Failed for control {ctrl}"

    def test_clamps_response_to_range(self, client):
        """current=9, delta=5 → server clamps to 10 in response."""
        get_result = {"ok": True, "value": 9, "stdout": "VALUE 9", "stderr": ""}
        set_result = {"ok": True, "stdout": "OK", "stderr": ""}
        with patch.object(adb_mod, "get_cms_value", return_value=get_result), \
             patch.object(adb_mod, "set_cms_value", return_value=set_result):
            r = client.post("/api/adb/cms/adjust",
                            json={"channel": "Red", "control": "Hue", "delta": 5})
        assert r.status_code == 200
        assert r.json()["new_value"] == 10

    def test_no_change_response(self, client):
        """delta=0 and value unchanged → ok=true with no set call."""
        get_result = {"ok": True, "value": 0, "stdout": "VALUE 0", "stderr": ""}
        with patch.object(adb_mod, "get_cms_value", return_value=get_result), \
             patch.object(adb_mod, "set_cms_value") as mock_set:
            r = client.post("/api/adb/cms/adjust",
                            json={"channel": "Red", "control": "Hue", "delta": 0})
        assert r.status_code == 200
        assert r.json()["old_value"] == 0
        assert r.json()["new_value"] == 0
        mock_set.assert_not_called()

    def test_negative_delta_decreases_value(self, client):
        get_result = {"ok": True, "value": 5, "stdout": "VALUE 5", "stderr": ""}
        set_result = {"ok": True, "stdout": "OK", "stderr": ""}
        with patch.object(adb_mod, "get_cms_value", return_value=get_result), \
             patch.object(adb_mod, "set_cms_value", return_value=set_result):
            r = client.post("/api/adb/cms/adjust",
                            json={"channel": "Red", "control": "Hue", "delta": -3})
        assert r.status_code == 200
        assert r.json()["new_value"] == 2

    def test_device_serial_forwarded(self, client):
        get_result = {"ok": True, "value": 0, "stdout": "VALUE 0", "stderr": ""}
        set_result = {"ok": True, "stdout": "OK", "stderr": ""}
        with patch.object(adb_mod, "get_cms_value", return_value=get_result), \
             patch.object(adb_mod, "set_cms_value", return_value=set_result) as mock_set:
            r = client.post("/api/adb/cms/adjust",
                            json={"channel": "Red", "control": "Hue", "delta": 1,
                                  "device": "SERIAL42"})
        assert r.status_code == 200
        mock_set.assert_called_once_with("Red", "Hue", 1, device="SERIAL42")


class TestAdbCmsResetEndpoint:
    def test_valid_reset(self, client):
        with patch.object(adb_mod, "reset_cms",
                          return_value={"ok": True, "stdout": "", "stderr": ""}):
            r = client.post("/api/adb/cms/reset")
        assert r.status_code == 200
        assert r.json()["ok"] is True

    def test_adb_failure_returns_502(self, client):
        with patch.object(adb_mod, "reset_cms",
                          return_value={"ok": False, "stdout": "", "stderr": "no devices"}):
            r = client.post("/api/adb/cms/reset")
        assert r.status_code == 502


# ── Unit tests: set/get_picture_control ───────────────────────────────────────

class TestSetPictureControl:
    def test_valid_brightness_call(self):
        mock = _completed(stdout="OK set_brightness_main val=50 ret=0")
        with patch("subprocess.run", return_value=mock) as run:
            result = adb_mod.set_picture_control("Brightness", 50)
        assert result["ok"] is True
        shell_cmd = " ".join(run.call_args[0][0])
        assert "set_brightness_main" in shell_cmd
        assert "50" in shell_cmd

    def test_valid_contrast_call(self):
        mock = _completed(stdout="OK set_contrast val=75 ret=0")
        with patch("subprocess.run", return_value=mock) as run:
            adb_mod.set_picture_control("Contrast", 75)
        assert "set_contrast" in " ".join(run.call_args[0][0])

    def test_picture_mode_unconstrained(self):
        """PictureMode accepts values outside 0–100."""
        mock = _completed(stdout="OK set_picture_mode val=3 ret=0")
        with patch("subprocess.run", return_value=mock):
            result = adb_mod.set_picture_control("PictureMode", 3)
        assert result["ok"] is True

    def test_raises_on_out_of_range_for_brightness(self):
        with pytest.raises(ValueError, match="out of range"):
            adb_mod.set_picture_control("Brightness", 101)

    def test_raises_on_unknown_control(self):
        with pytest.raises(ValueError, match="Unknown control"):
            adb_mod.set_picture_control("Tint", 50)

    def test_boundary_values_accepted(self):
        for v in (0, 50, 100):
            mock = _completed(stdout=f"OK set_contrast val={v} ret=0")
            with patch("subprocess.run", return_value=mock):
                result = adb_mod.set_picture_control("Contrast", v)
            assert result["ok"] is True


class TestGetPictureControl:
    def test_parses_value_line(self):
        mock = _completed(stdout="VALUE 42\n")
        with patch("subprocess.run", return_value=mock):
            result = adb_mod.get_picture_control("Brightness")
        assert result["ok"] is True
        assert result["value"] == 42

    def test_raises_on_unknown_control(self):
        with pytest.raises(ValueError, match="Unknown control"):
            adb_mod.get_picture_control("Tint")

    def test_ok_false_when_no_value_line(self):
        mock = _completed(returncode=0, stdout="ERROR something\n")
        with patch("subprocess.run", return_value=mock):
            result = adb_mod.get_picture_control("Contrast")
        assert result["ok"] is False
        assert result["value"] is None


# ── Integration tests: /api/adb/picture/* endpoints ───────────────────────────

class TestAdbPictureSetEndpoint:
    def test_valid_set(self, client):
        with patch.object(adb_mod, "set_picture_control",
                          return_value={"ok": True, "stdout": "OK set_brightness_main val=50 ret=0", "stderr": ""}):
            r = client.post("/api/adb/picture/set", json={"control": "Brightness", "value": 50})
        assert r.status_code == 200
        assert r.json()["ok"] is True

    def test_unknown_control_returns_400(self, client):
        r = client.post("/api/adb/picture/set", json={"control": "Tint", "value": 50})
        assert r.status_code == 400

    def test_out_of_range_returns_400(self, client):
        r = client.post("/api/adb/picture/set", json={"control": "Brightness", "value": 200})
        assert r.status_code == 400

    def test_adb_failure_returns_502(self, client):
        with patch.object(adb_mod, "set_picture_control",
                          return_value={"ok": False, "stdout": "", "stderr": "no devices"}):
            r = client.post("/api/adb/picture/set", json={"control": "Contrast", "value": 50})
        assert r.status_code == 502

    def test_all_controls_accepted(self, client):
        for ctrl in adb_mod.PICTURE_SET_ACTIONS:
            with patch.object(adb_mod, "set_picture_control",
                              return_value={"ok": True, "stdout": "OK", "stderr": ""}):
                r = client.post("/api/adb/picture/set", json={"control": ctrl, "value": 50})
            assert r.status_code == 200, f"Failed for control {ctrl}"


class TestAdbPictureGetEndpoint:
    def test_valid_get(self, client):
        with patch.object(adb_mod, "get_picture_control",
                          return_value={"ok": True, "value": 42, "stdout": "VALUE 42", "stderr": ""}):
            r = client.post("/api/adb/picture/get", json={"control": "Brightness"})
        assert r.status_code == 200
        assert r.json()["value"] == 42

    def test_unknown_control_returns_400(self, client):
        r = client.post("/api/adb/picture/get", json={"control": "Tint"})
        assert r.status_code == 400

    def test_adb_failure_returns_502(self, client):
        with patch.object(adb_mod, "get_picture_control",
                          return_value={"ok": False, "value": None, "stdout": "", "stderr": "no devices"}):
            r = client.post("/api/adb/picture/get", json={"control": "Contrast"})
        assert r.status_code == 502
