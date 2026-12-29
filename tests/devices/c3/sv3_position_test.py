"""Offline tests for the SV3 position estimator."""

import pytest

from midealan.devices.c3.sv3_position import Sv3Estimate, Sv3PositionEstimator


@pytest.mark.parametrize("value", [0.0, -1.0, float("inf"), float("nan"), True])
@pytest.mark.parametrize("setting", ["travel", "gap"])
def test_invalid_timing(value: float, setting: str) -> None:
    """Reject invalid actuator configuration."""
    travel = value if setting == "travel" else 80.0
    gap = value if setting == "gap" else 30.0
    with pytest.raises(ValueError, match="positive and finite"):
        Sv3PositionEstimator(travel, gap)


@pytest.mark.parametrize(
    ("command", "angle", "percent"),
    [(False, 90, 0), (True, 0, 100)],
)
def test_calibration(command: bool, angle: int, percent: int) -> None:
    """Require repeated valid observations covering the full travel."""
    estimator = Sv3PositionEstimator(80, 30)
    assert estimator.snapshot(0) == Sv3Estimate()
    for now in (0, 20, 40, 60, 79):
        estimator.observe(command, now)
        state = estimator.snapshot(now)
        assert not state.calibrated
        assert state.angle_degrees is None
        assert state.opening_percent is None
    estimator.observe(command, 80)
    state = estimator.snapshot(80)
    assert state.calibrated
    assert state.angle_degrees == angle
    assert state.opening_percent == percent


def test_partial_movement_and_command_durations() -> None:
    """Track partial movements and distinguish command duration from travel."""
    estimator = Sv3PositionEstimator(80, 30)
    for now in (0, 20, 40, 60, 80):
        estimator.observe(False, now)
    estimator.observe(True, 90)
    estimator.observe(True, 110)
    assert estimator.snapshot(110).opening_percent == 25
    assert estimator.snapshot(110).angle_degrees == 67.5
    estimator.observe(False, 130)
    state = estimator.snapshot(130)
    assert state.opening_percent == 50
    assert state.last_opening_command_seconds == 40
    assert state.last_closing_command_seconds == 90
    estimator.observe(False, 150)
    assert estimator.snapshot(150).opening_percent == 25
    estimator.observe(False, 170)
    estimator.observe(False, 180)
    assert estimator.snapshot(180).opening_percent == 0
    assert estimator.snapshot(180).current_command_seconds == 50


def test_no_extrapolation_without_observation() -> None:
    """A timer alone must not create position or movement."""
    estimator = Sv3PositionEstimator(80, 100)
    estimator.observe(False, 0)
    assert not estimator.snapshot(80).calibrated
    estimator.observe(False, 80)
    estimator.observe(True, 81)
    assert estimator.snapshot(101).opening_percent == 0
    estimator.observe(True, 101)
    assert estimator.snapshot(101).opening_percent == 25


@pytest.mark.parametrize("reason", ["invalid", "gap", "clock", "reset"])
def test_loss_of_trust(reason: str) -> None:
    """Require a new calibration after invalid or missing telemetry."""
    estimator = Sv3PositionEstimator(40, 25)
    for now in (0, 20, 40):
        estimator.observe(True, now)
    assert estimator.snapshot(40).calibrated
    if reason == "invalid":
        estimator.observe(None, 41)
        assert estimator.snapshot(41) == Sv3Estimate()
    elif reason == "gap":
        assert estimator.snapshot(66) == Sv3Estimate()
    elif reason == "clock":
        estimator.observe(False, 39)
        assert not estimator.snapshot(39).calibrated
    else:
        estimator.reset()
        assert estimator.snapshot(41) == Sv3Estimate()
    estimator.observe(False, 70)
    assert estimator.snapshot(70).opening_percent is None


def test_gap_detected_on_next_observation() -> None:
    """Even a matching state cannot bridge an excessive reporting gap."""
    estimator = Sv3PositionEstimator(40, 25)
    estimator.observe(True, 0)
    estimator.observe(True, 40)
    assert not estimator.snapshot(40).calibrated


def test_edge_does_not_calibrate_unknown_endpoint() -> None:
    """An edge cannot prove where the actuator was before it changed."""
    estimator = Sv3PositionEstimator(40, 60)
    estimator.observe(False, 0)
    estimator.observe(True, 40)
    assert not estimator.snapshot(40).calibrated


def test_travel_time_is_configurable() -> None:
    """A different actuator can have a different full stroke time."""
    estimator = Sv3PositionEstimator(120, 40)
    for now in (0, 40, 80, 120):
        estimator.observe(False, now)
    estimator.observe(True, 121)
    estimator.observe(True, 151)
    assert estimator.snapshot(151).opening_percent == 25
