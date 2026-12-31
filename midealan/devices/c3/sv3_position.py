"""Read-only, observation-based SV3 quarter-turn position estimator."""

from dataclasses import dataclass
from math import isfinite

FULL_TRAVEL_DEGREES = 90.0


@dataclass(frozen=True)
class Sv3Estimate:
    """Estimated position and observed command durations, not feedback."""

    angle_degrees: float | None = None
    opening_percent: float | None = None
    calibrated: bool = False
    current_command_seconds: float | None = None
    last_opening_command_seconds: float | None = None
    last_closing_command_seconds: float | None = None


class Sv3PositionEstimator:
    """Estimate a powered open/close actuator from fresh SV3 observations.

    ON opens towards zero degrees; OFF closes towards ninety degrees.
    Only enable for an installation where this mapping has been verified.
    The estimate assumes no unobserved command transitions between reports.
    It never extrapolates position beyond the last valid observation.
    """

    def __init__(self, travel_seconds: float, max_gap_seconds: float) -> None:
        """Require explicit actuator travel and telemetry gap settings."""
        for value in (travel_seconds, max_gap_seconds):
            if isinstance(value, bool) or not isfinite(value) or value <= 0:
                raise ValueError("SV3 timing must be positive and finite")
        self._travel_seconds = travel_seconds
        self._max_gap_seconds = max_gap_seconds
        self.reset()

    def reset(self) -> None:
        """Discard position and incomplete command periods on loss of trust."""
        self._command: bool | None = None
        self._observed_at: float | None = None
        self._started_at: float | None = None
        self._opening: float | None = None
        self._last_opening: float | None = None
        self._last_closing: float | None = None

    def observe(self, command: bool | None, now: float) -> None:
        """Apply one decoded SV3 observation at a monotonic timestamp."""
        if command is None or not isfinite(now):
            self.reset()
            return
        previous = self._observed_at
        if previous is not None and (
            now < previous or now - previous > self._max_gap_seconds
        ):
            self.reset()
            previous = None
        if previous is None or self._started_at is None:
            self._command = command
            self._observed_at = now
            self._started_at = now
            return

        if self._opening is not None:
            delta = (now - previous) / self._travel_seconds
            if not self._command:
                delta = -delta
            self._opening = max(0.0, min(1.0, self._opening + delta))

        duration = now - self._started_at
        if command != self._command:
            # The edge occurred sometime since the preceding sample. Do not
            # establish initial calibration from an unobserved endpoint.
            if self._command:
                self._last_opening = duration
            else:
                self._last_closing = duration
            self._command = command
            self._started_at = now
        elif duration >= self._travel_seconds:
            self._opening = float(command)
        self._observed_at = now

    def snapshot(self, now: float) -> Sv3Estimate:
        """Return the last observed estimate, or unknown after telemetry loss."""
        observed = self._observed_at
        started = self._started_at
        if (
            observed is None
            or started is None
            or not isfinite(now)
            or now < observed
            or now - observed > self._max_gap_seconds
        ):
            self.reset()
            return Sv3Estimate()
        opening = self._opening
        return Sv3Estimate(
            angle_degrees=(
                round(FULL_TRAVEL_DEGREES * (1 - opening), 2)
                if opening is not None
                else None
            ),
            opening_percent=round(opening * 100, 2) if opening is not None else None,
            calibrated=opening is not None,
            current_command_seconds=round(observed - started, 2),
            last_opening_command_seconds=self._last_opening,
            last_closing_command_seconds=self._last_closing,
        )
