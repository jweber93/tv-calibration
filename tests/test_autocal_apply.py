"""Tests for calibrator/autocal_apply.py (Autocal roadmap Item 1a)."""
from unittest.mock import patch


from calibrator.autocal import CorrectionResult
from calibrator.autocal_apply import (
    AdbApplyTarget,
    FallbackApplyTarget,
    ManualApplyTarget,
)


def _correction(step=1, new_value=1, control="Hue", reason="damped step"):
    return CorrectionResult(
        control=control,
        step=step,
        new_value=new_value,
        error=0.05,
        damping=0.6,
        gain=0.01,
        gain_source="assumed",
        converged=step == 0,
        oscillating=False,
        stalled=False,
        out_of_range=False,
        reason=reason,
    )


class TestManualApplyTarget:
    def test_no_change_needed_when_step_is_zero(self):
        result = ManualApplyTarget().apply(_correction(step=0, new_value=3, reason="within deadband"), colour="Red")
        assert result.ok is True
        assert result.requires_user_action is False
        assert "no change needed" in result.message.lower()

    def test_describes_raise_and_lower(self):
        up = ManualApplyTarget().apply(_correction(step=2, new_value=5), colour="Red")
        assert up.requires_user_action is True
        assert "Raise Hue to 5" in up.message

        down = ManualApplyTarget().apply(_correction(step=-2, new_value=-5), colour="Green")
        assert "Lower Hue to -5" in down.message

    def test_never_touches_the_tv(self):
        # No subprocess/adb import at all in this module's dependency graph;
        # applying never raises even without ADB present.
        result = ManualApplyTarget().apply(_correction(), colour="Blue")
        assert result.ok is True

    def test_assumed_zero_announced_once_on_first_actionable_instruction(self):
        target = ManualApplyTarget(assumed_zero=[("Red", "Saturation")])
        noop = target.apply(
            _correction(step=0, new_value=0, control="Saturation", reason="within deadband"),
            colour="Red",
        )
        assert "reset" not in noop.message.lower()

        first = target.apply(_correction(step=-1, new_value=-1, control="Saturation"), colour="Red")
        assert first.requires_user_action is True
        assert "Lower Saturation to -1" in first.message
        assert "reset" in first.message.lower()
        assert "-1" in first.message

        second = target.apply(_correction(step=-1, new_value=-2, control="Saturation"), colour="Red")
        assert "Lower Saturation to -2" in second.message
        assert "reset" not in second.message.lower()

    def test_fallback_notice_prepended_once_on_first_actionable_instruction(self):
        target = ManualApplyTarget(
            assumed_zero=[("Red", "Saturation")],
            fallback_notice="ADB CMS read-back failed (offline); falling back to manual",
        )
        noop = target.apply(
            _correction(step=0, new_value=0, control="Hue", reason="within deadband"),
            colour="Red",
        )
        assert "falling back to manual" not in noop.message.lower()

        first = target.apply(_correction(step=-1, new_value=-1, control="Saturation"), colour="Red")
        assert first.message.startswith("ADB CMS read-back failed (offline); falling back to manual")
        assert "reset" in first.message.lower()

        second = target.apply(_correction(step=-1, new_value=-2, control="Saturation"), colour="Red")
        assert "falling back to manual" not in second.message.lower()


class TestAdbApplyTarget:
    def test_unknown_colour_rejected(self):
        result = AdbApplyTarget().apply(_correction(), colour="Purple")
        assert result.ok is False
        assert "Unknown CMS colour" in result.message

    def test_no_change_needed_skips_adb_calls(self):
        with patch("calibrator.adb_control.set_cms_value") as set_mock:
            result = AdbApplyTarget().apply(_correction(step=0, new_value=0), colour="Red")
        assert result.ok is True
        set_mock.assert_not_called()

    def test_applies_and_verifies_readback(self):
        with patch("calibrator.adb_control.set_cms_value", return_value={"ok": True, "stdout": "OK", "stderr": ""}) as set_mock, \
             patch("calibrator.adb_control.get_cms_value", return_value={"ok": True, "value": 5, "stdout": "VALUE 5", "stderr": ""}) as get_mock:
            result = AdbApplyTarget(device="serial123").apply(_correction(step=2, new_value=5), colour="Red")
        assert result.ok is True
        assert "verified" in result.message
        set_mock.assert_called_once_with("Red", "Hue", 5, device="serial123")
        get_mock.assert_called_once_with("Red", "Hue", device="serial123")

    def test_set_failure_reported(self):
        with patch("calibrator.adb_control.set_cms_value", return_value={"ok": False, "stdout": "", "stderr": "device offline"}):
            result = AdbApplyTarget().apply(_correction(step=2, new_value=5), colour="Red")
        assert result.ok is False
        assert "ADB set failed" in result.message

    def test_readback_mismatch_reported(self):
        with patch("calibrator.adb_control.set_cms_value", return_value={"ok": True, "stdout": "OK", "stderr": ""}), \
             patch("calibrator.adb_control.get_cms_value", return_value={"ok": True, "value": 4, "stdout": "VALUE 4", "stderr": ""}):
            result = AdbApplyTarget().apply(_correction(step=2, new_value=5), colour="Red")
        assert result.ok is False
        assert "Read-back mismatch" in result.message

    def test_invalid_control_raises_are_caught(self):
        bad = _correction(control="NotAControl", step=1, new_value=1)
        with patch("calibrator.adb_control.set_cms_value", side_effect=ValueError("Unknown control")):
            result = AdbApplyTarget().apply(bad, colour="Red")
        assert result.ok is False
        assert "Unknown control" in result.message


class TestFallbackApplyTarget:
    def test_uses_primary_result_on_success(self):
        with patch("calibrator.adb_control.set_cms_value", return_value={"ok": True, "stdout": "OK", "stderr": ""}), \
             patch("calibrator.adb_control.get_cms_value", return_value={"ok": True, "value": 5, "stdout": "VALUE 5", "stderr": ""}):
            target = FallbackApplyTarget(AdbApplyTarget(), ManualApplyTarget())
            result = target.apply(_correction(step=2, new_value=5), colour="Red")
        assert result.ok is True
        assert result.requires_user_action is False
        assert "verified" in result.message

    def test_falls_back_to_manual_on_adb_failure(self):
        with patch("calibrator.adb_control.set_cms_value", return_value={"ok": False, "stdout": "", "stderr": "device offline"}):
            target = FallbackApplyTarget(AdbApplyTarget(), ManualApplyTarget())
            result = target.apply(_correction(step=2, new_value=5), colour="Red")
        assert result.ok is True  # manual apply always reports ok
        assert result.requires_user_action is True
        assert "falling back to manual" in result.message.lower()
        assert "Raise Hue to 5" in result.message

    def test_falls_back_to_manual_when_adb_binary_missing(self):
        exc = FileNotFoundError(2, "No such file or directory", "adb")
        with patch("subprocess.run", side_effect=exc):
            target = FallbackApplyTarget(AdbApplyTarget(), ManualApplyTarget())
            result = target.apply(_correction(step=2, new_value=5), colour="Red")
        assert result.ok is True
        assert result.requires_user_action is True
        assert "adb not found on PATH" in result.message
        assert "falling back to manual" in result.message.lower()
        assert "Raise Hue to 5" in result.message

    def test_no_change_needed_never_touches_primary(self):
        with patch("calibrator.adb_control.set_cms_value") as set_mock:
            target = FallbackApplyTarget(AdbApplyTarget(), ManualApplyTarget())
            result = target.apply(_correction(step=0, new_value=0), colour="Red")
        assert result.ok is True
        assert result.requires_user_action is False
        set_mock.assert_not_called()
