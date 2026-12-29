"""Offline tests for observation-based IBH runtime accounting."""

import pytest

from midealan.devices.c3.ibh_runtime import IbhRuntimeEstimate, IbhRuntimeTracker


@pytest.mark.parametrize("value", [0.0, -1.0, float("inf"), float("nan"), True])
@pytest.mark.parametrize("setting", ["gap", "power"])
def test_invalid_ibh_config(value: float, setting: str) -> None:
    """Reject invalid gaps and heater ratings."""
    gap = value if setting == "gap" else 30.0
    power = value if setting == "power" else 3.0
    with pytest.raises(ValueError, match="positive and finite"):
        IbhRuntimeTracker(gap, power)


def test_unknown_before_first_observation() -> None:
    """Do not show zero as a measurement before receiving any telemetry."""
    tracker = IbhRuntimeTracker(30, 3)
    assert tracker.snapshot(0) == IbhRuntimeEstimate()
    tracker.observe(False, 0)
    state = tracker.snapshot(0)
    assert state.total_seconds == 0
    assert state.estimated_kwh == 0
    assert state.current_seconds is None
    assert state.fresh


def test_complete_ibh_cycle() -> None:
    """Count bounded observed time and finish an OFF-ON-OFF cycle."""
    tracker = IbhRuntimeTracker(60, 3)
    tracker.observe(False, 0)
    tracker.observe(True, 10)
    tracker.observe(True, 40)
    assert tracker.snapshot(40).current_seconds == 30
    tracker.observe(False, 70)
    state = tracker.snapshot(70)
    assert state.total_seconds == 60
    assert state.last_cycle_seconds == 60
    assert state.estimated_kwh == pytest.approx(0.05)
    assert state.current_seconds is None
    tracker.observe(False, 100)
    assert tracker.snapshot(100).total_seconds == 60


def test_start_while_running_is_not_complete_cycle() -> None:
    """Count only time observed after startup."""
    tracker = IbhRuntimeTracker(30, 3)
    tracker.observe(True, 0)
    tracker.observe(True, 20)
    tracker.observe(False, 30)
    assert tracker.snapshot(30).total_seconds == 30
    assert tracker.snapshot(30).last_cycle_seconds is None


@pytest.mark.parametrize("reason", ["invalid", "gap", "clock", "reset", "timeout"])
def test_interrupted_ibh_cycle(reason: str) -> None:
    """Keep settled totals, never add an unobserved interruption."""
    tracker = IbhRuntimeTracker(30, 3)
    tracker.observe(False, 0)
    tracker.observe(True, 10)
    tracker.observe(True, 20)
    if reason == "invalid":
        tracker.observe(None, 25)
    elif reason == "gap":
        tracker.observe(True, 60)
    elif reason == "clock":
        tracker.observe(True, 19)
    elif reason == "reset":
        tracker.reset_continuity()
    else:
        assert not tracker.snapshot(51).fresh
    tracker.observe(False, 100)
    state = tracker.snapshot(100)
    assert state.total_seconds == 10
    assert state.last_cycle_seconds is None
    assert state.estimated_kwh == pytest.approx(3 * 10 / 3600)


def test_no_extrapolation_from_snapshot() -> None:
    """Reading a counter repeatedly must not manufacture runtime."""
    tracker = IbhRuntimeTracker(30, 3)
    tracker.observe(True, 0)
    tracker.observe(True, 10)
    for now in (10, 20, 40):
        assert tracker.snapshot(now).total_seconds == 10
    assert not tracker.snapshot(41).fresh
    assert tracker.snapshot(41).total_seconds == 10


def test_rating_is_optional() -> None:
    """Unknown electrical input must not create an energy number."""
    tracker = IbhRuntimeTracker(60)
    tracker.observe(True, 0)
    tracker.observe(True, 60)
    assert tracker.snapshot(60).total_seconds == 60
    assert tracker.snapshot(60).estimated_kwh is None


def test_two_independent_heater_outputs() -> None:
    """Each output has its own runtime and configured electrical power."""
    first = IbhRuntimeTracker(60, 3)
    second = IbhRuntimeTracker(60, 6)
    for now, state1, state2 in (
        (0, True, False),
        (60, True, True),
        (120, False, True),
        (180, False, False),
    ):
        first.observe(state1, now)
        second.observe(state2, now)
    assert first.snapshot(180).total_seconds == 120
    assert second.snapshot(180).total_seconds == 120
    assert first.snapshot(180).estimated_kwh == pytest.approx(0.1)
    assert second.snapshot(180).estimated_kwh == pytest.approx(0.2)


def test_last_completed_cycle_survives_disconnect() -> None:
    """Reset only the current interval, not prior completed accounting."""
    tracker = IbhRuntimeTracker(30, 3)
    tracker.observe(False, 0)
    tracker.observe(True, 10)
    tracker.observe(False, 20)
    tracker.reset_continuity()
    state = tracker.snapshot(50)
    assert state.total_seconds == 10
    assert state.last_cycle_seconds == 10
    assert state.current_seconds is None
    assert not state.fresh


def test_exact_gap_boundary() -> None:
    """Accept the configured gap, but not a larger one."""
    tracker = IbhRuntimeTracker(30, 3)
    tracker.observe(True, 0)
    tracker.observe(True, 30)
    tracker.observe(True, 60.1)
    assert tracker.snapshot(60.1).total_seconds == 30
