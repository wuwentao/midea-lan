"""Observation-based auxiliary heater runtime and estimated energy."""

from dataclasses import dataclass
from math import isfinite

SECONDS_PER_HOUR = 3600.0


@dataclass(frozen=True)
class IbhRuntimeEstimate:
    """Session totals and observed cycle durations, not meter readings."""

    total_seconds: float | None = None
    estimated_kwh: float | None = None
    current_seconds: float | None = None
    last_cycle_seconds: float | None = None
    fresh: bool = False


class IbhRuntimeTracker:
    """Accumulate bounded, observed ON intervals for one heater output.

    The preceding valid command is assumed to hold until the next sample.
    Transitions between samples can be missed; energy is only an estimate.
    Never count an interval ending in an invalid sample or excessive gap.
    The configured power is the electrical input attributable to this output,
    not the combined heater rating. Without a rating, report runtime only.
    """

    def __init__(
        self,
        max_gap_seconds: float,
        power_kw: float | None = None,
    ) -> None:
        """Initialize independent session accounting with explicit timing."""
        if not self._valid_positive(max_gap_seconds):
            raise ValueError("IBH telemetry gap must be positive and finite")
        if power_kw is not None and not self._valid_positive(power_kw):
            raise ValueError("IBH power must be positive and finite")
        self._max_gap_seconds = max_gap_seconds
        self._power_kw = power_kw
        self._total_seconds = 0.0
        self._last_cycle_seconds: float | None = None
        self._has_observation = False
        self.reset_continuity()

    @staticmethod
    def _valid_positive(value: float) -> bool:
        """Reject booleans, nonpositive values and nonfinite numbers."""
        return not isinstance(value, bool) and isfinite(value) and value > 0

    def reset_continuity(self) -> None:
        """Drop incomplete intervals without deleting settled session totals."""
        self._state: bool | None = None
        self._observed_at: float | None = None
        self._started_at: float | None = None
        self._complete_cycle = False

    def _fresh_at(self, now: float) -> bool:
        """Check whether a timestamp lies within a trusted observation gap."""
        observed = self._observed_at
        return (
            observed is not None
            and isfinite(now)
            and 0 <= now - observed <= self._max_gap_seconds
        )

    def observe(self, state: bool | None, now: float) -> None:
        """Apply a valid output observation or break continuity."""
        if state is None or not isfinite(now):
            self.reset_continuity()
            return
        if not self._fresh_at(now):
            self.reset_continuity()

        previous = self._state
        observed = self._observed_at
        started = self._started_at
        if previous is True and observed is not None:
            self._total_seconds += now - observed
            if state is False and self._complete_cycle and started is not None:
                self._last_cycle_seconds = now - started

        if state is True and previous is not True:
            self._started_at = now
            self._complete_cycle = previous is False
        elif state is False:
            self._started_at = None
            self._complete_cycle = False
        self._state = state
        self._observed_at = now
        self._has_observation = True

    def snapshot(self, now: float) -> IbhRuntimeEstimate:
        """Read settled counters without extrapolating beyond valid samples."""
        fresh = self._fresh_at(now)
        if not fresh:
            self.reset_continuity()
        total = self._total_seconds if self._has_observation else None
        energy = (
            total / SECONDS_PER_HOUR * self._power_kw
            if total is not None and self._power_kw is not None
            else None
        )
        observed = self._observed_at
        started = self._started_at
        return IbhRuntimeEstimate(
            total_seconds=total,
            estimated_kwh=energy,
            current_seconds=(
                observed - started
                if observed is not None and started is not None
                else None
            ),
            last_cycle_seconds=self._last_cycle_seconds,
            fresh=fresh,
        )
