"""Per-primary measure -> correct -> apply -> re-measure orchestrator (roadmap Item 1c)."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field, replace
from typing import Callable, Dict, List, Optional

from calcore.models import CalibrationTarget, Measurement, Patch

from .autocal import CmsCorrectionController, ControllerConfig, DEFAULT_CONFIG, CorrectionResult
from .autocal_apply import ApplyResult, ApplyTarget, MeasurementSource
from .guidance import cms_hints
from .quality import QG_CMS_DE_THRESHOLD
from .session import m_to_dict

# Maps CMS control labels to the corresponding cms_hints() error key. Some TV
# profiles use "Luminance" instead of "Brightness" for the same control.
CONTROL_ERROR_KEY: Dict[str, str] = {
    "Hue": "hue",
    "Saturation": "saturation",
    "Brightness": "brightness",
    "Luminance": "brightness",
}

# Canonical control name for everything downstream of this loop: the damped
# controller's gain/deadband tables (calibrator/autocal.ControllerConfig) and
# ADB's CMS channel names only know "Brightness", not "Luminance" — a
# profile-label alias resolved here, once, rather than in each consumer.
CONTROL_CANONICAL_NAME: Dict[str, str] = {
    "Hue": "Hue",
    "Saturation": "Saturation",
    "Brightness": "Brightness",
    "Luminance": "Brightness",
}


def admit_cms_controls(
    cms_controls: List[str], config: ControllerConfig = DEFAULT_CONFIG
) -> List[str]:
    """Return profile CMS controls supported by both cms_hints() and the controller."""
    return [
        c
        for c in cms_controls
        if c in CONTROL_ERROR_KEY
        and CONTROL_CANONICAL_NAME.get(c, c) in config.error_per_step
        and CONTROL_CANONICAL_NAME.get(c, c) in config.deadband
    ]


class AutocalCancelled(Exception):
    """Raised by a measurement source when the run stops mid-measurement."""


@dataclass
class IterationEvent:
    colour: str
    control: str
    iteration: int
    error: float
    correction: CorrectionResult
    apply_result: ApplyResult
    delta_e: Optional[float] = None


@dataclass
class ColourResult:
    colour: str
    iterations: int
    converged: bool
    stopped_reason: str
    delta_e: Optional[float] = None
    history: List[IterationEvent] = field(default_factory=list)


@dataclass
class AutocalRunResult:
    colours: Dict[str, ColourResult]
    cancelled: bool


class AutocalLoop:
    """Drives the CMS autocal loop for a set of primaries.

    Depends only on `MeasurementSource` / `ApplyTarget`, never on ADB or the
    ZRO Bridge directly (roadmap design principle). `cancel()` is safe to call
    from another thread; the loop checks it between measurements so a running
    autocal run can be stopped cooperatively.
    """

    def __init__(
        self,
        measurement_source: MeasurementSource,
        apply_target: ApplyTarget,
        target: CalibrationTarget,
        cms_controls: List[str],
        *,
        signal_range: str = "auto",
        code_scale: str = "8bit",
        config: ControllerConfig = DEFAULT_CONFIG,
        max_iterations: int = 8,
        skip_stalled_controls: bool = False,
        initial_values: Optional[Dict[str, Dict[str, int]]] = None,
        on_iteration: Optional[Callable[[IterationEvent], None]] = None,
        on_waiting: Optional[Callable[[str, int], None]] = None,
        confirm_step: Optional[Callable[[], bool]] = None,
    ) -> None:
        self.measurement_source = measurement_source
        self.apply_target = apply_target
        self.target = target
        # A control must both have a cms_hints() error key *and* be sizeable by
        # the controller (canonical name present in its gain/deadband tables) to
        # be admitted — mapping to an error key alone doesn't guarantee the
        # controller can compute a step for it, and raising mid-run on an
        # unsizeable control leaves the panel half-adjusted.
        self.cms_controls = admit_cms_controls(cms_controls, config)
        self.signal_range = signal_range
        self.code_scale = code_scale
        self.config = config
        self.max_iterations = max_iterations
        # Opt-in: once a control reports stalled=True (saturated at its control
        # range with error still outside the deadband), stop spending iterations
        # on it so the remaining controls converge faster. Off by default so
        # existing callers keep iterating all controls every pass.
        self.skip_stalled_controls = skip_stalled_controls
        self.initial_values = (
            {c: dict(ctrl_map) for c, ctrl_map in initial_values.items()}
            if initial_values is not None
            else None
        )
        self.on_iteration = on_iteration
        # Called with (colour, iteration) right before the loop blocks on
        # confirm_step, so a caller can surface "apply the change, then
        # confirm" to the user (roadmap Item 1e/1f — manual apply and ADB
        # fallback both signal this the same way, via ApplyResult.requires_user_action).
        self.on_waiting = on_waiting
        # Called (with no args) whenever an iteration applied a correction that
        # requires the user to act on the TV before re-measuring makes sense.
        # Must block until the action is confirmed and return True, or return
        # False if the wait was abandoned (e.g. the run was cancelled). None
        # (the default) never blocks — matching the pre-1e/1f behaviour where
        # ManualApplyTarget's instructions were purely informational.
        self.confirm_step = confirm_step
        self._cancel = threading.Event()

    def cancel(self) -> None:
        self._cancel.set()

    @property
    def cancelled(self) -> bool:
        return self._cancel.is_set()

    def run(
        self,
        colours: List[str],
        patch_for_colour: Callable[[str], Patch],
        initial_values: Optional[Dict[str, Dict[str, int]]] = None,
    ) -> AutocalRunResult:
        if initial_values is not None:
            values = initial_values
        elif self.initial_values is not None:
            values = {c: dict(ctrl_map) for c, ctrl_map in self.initial_values.items()}
        else:
            raise ValueError(
                "initial_values is required; refusing to assume CMS sliders start at 0"
            )
        for colour in colours:
            colour_values = values.get(colour)
            if not isinstance(colour_values, dict):
                raise ValueError(
                    f"initial_values missing entry for {colour!r}; refusing to assume 0"
                )
            for control in self.cms_controls:
                val = colour_values.get(control)
                if not isinstance(val, int) or isinstance(val, bool):
                    raise ValueError(
                        f"initial_values missing integer value for {colour}/{control}; "
                        "refusing to assume 0"
                    )
                if not (self.config.control_min <= val <= self.config.control_max):
                    raise ValueError(
                        f"initial_values for {colour}/{control} ({val}) is outside "
                        f"supported range [{self.config.control_min}, {self.config.control_max}]"
                    )

        results: Dict[str, ColourResult] = {}
        for colour in colours:
            if self._cancel.is_set():
                break
            results[colour] = self._run_colour(colour, patch_for_colour(colour), values[colour])
        return AutocalRunResult(colours=results, cancelled=self._cancel.is_set())

    def _run_colour(self, colour: str, patch: Patch, values: Dict[str, int]) -> ColourResult:
        controller = CmsCorrectionController(self.config)
        history: List[IterationEvent] = []
        last_de: Optional[float] = None
        stalled_controls: set = set()

        for iteration in range(1, self.max_iterations + 1):
            if self._cancel.is_set():
                return ColourResult(colour, iteration - 1, False, "cancelled", last_de, history)

            try:
                measurement: Measurement = self.measurement_source.measure(patch)
            except AutocalCancelled:
                self._cancel.set()
                return ColourResult(colour, iteration - 1, False, "cancelled", last_de, history)
            last_de = self._delta_e(measurement, colour)
            if last_de is not None and last_de < QG_CMS_DE_THRESHOLD:
                return ColourResult(colour, iteration - 1, True, "quality gate met", last_de, history)

            hints = cms_hints(measurement, self.target, colour)
            active_controls = [c for c in self.cms_controls if c not in stalled_controls]
            if self.skip_stalled_controls and not active_controls:
                return ColourResult(colour, iteration - 1, False, "all controls stalled", last_de, history)

            pending_confirmation = False
            for control in active_controls:
                key = CONTROL_ERROR_KEY[control]
                if key not in hints:
                    continue
                error = float(hints[key]["value"])
                current_value = values[control]
                canonical_control = CONTROL_CANONICAL_NAME.get(control, control)
                result = controller.step(canonical_control, current_value, error)
                apply_result = self.apply_target.apply(result, colour=colour)
                if apply_result.ok:
                    values[control] = result.new_value
                if apply_result.requires_user_action:
                    pending_confirmation = True
                if self.skip_stalled_controls and result.stalled:
                    stalled_controls.add(control)
                event = IterationEvent(colour, control, iteration, error, result, apply_result, delta_e=last_de)
                history.append(event)
                if self.on_iteration:
                    self.on_iteration(event)

            # A manual (or ADB-fallen-back-to-manual) step needs the user to
            # actually change the TV before the next measurement means anything.
            if pending_confirmation and self.confirm_step is not None:
                if self.on_waiting:
                    self.on_waiting(colour, iteration)
                if not self.confirm_step():
                    return ColourResult(colour, iteration, False, "cancelled", last_de, history)

        # One final measurement to report the ΔE the loop actually ended on.
        try:
            final_measurement = self.measurement_source.measure(patch)
        except AutocalCancelled:
            self._cancel.set()
            return ColourResult(colour, self.max_iterations, False, "cancelled", last_de, history)
        last_de = self._delta_e(final_measurement, colour)
        converged = last_de is not None and last_de < QG_CMS_DE_THRESHOLD
        reason = "quality gate met" if converged else "max_iterations reached"
        return ColourResult(colour, self.max_iterations, converged, reason, last_de, history)

    def _delta_e(self, measurement: Measurement, colour: str) -> Optional[float]:
        # m_to_dict() only matches a measurement to its CMS target when the
        # label equals the colour name, matching quality.py's own gate logic.
        labeled = measurement if measurement.label == colour else replace(measurement, label=colour)
        return m_to_dict(labeled, self.target, self.signal_range, self.code_scale)["delta_e"]
