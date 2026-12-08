import uuid
from datetime import UTC, datetime, timedelta

import pytest
from app.domain.execution.models import GeoValidation
from app.domain.execution.validation import (
    FLAG_CLOCK_SKEW,
    FLAG_GPS_UNAVAILABLE,
    FLAG_OUT_OF_RADIUS,
    Candidate,
    ChosenStopNotOnFloor,
    ClockSkew,
    clock_skew_flag,
    resolve_room,
    scan_time_skew,
)


def _candidate(name: str, distance_m: float | None) -> Candidate:
    return Candidate(
        route_stop_id=uuid.uuid4(),
        service_point_id=uuid.uuid4(),
        name=name,
        latitude=-7.21,
        longitude=-35.90,
        distance_m=distance_m,
    )


def test_single_candidate_in_radius_resolves_validated() -> None:
    only = _candidate("Sala 1", distance_m=12.0)
    result = resolve_room([only], radius_m=50, has_gps=True, chosen_route_stop_id=None)
    assert result.resolved is only
    assert result.ambiguous == []
    assert result.geo_validation is GeoValidation.VALIDATED
    assert result.flags == []


def test_single_candidate_out_of_radius_resolves_out_of_radius() -> None:
    only = _candidate("Sala 1", distance_m=120.0)
    result = resolve_room([only], radius_m=50, has_gps=True, chosen_route_stop_id=None)
    assert result.resolved is only
    assert result.geo_validation is GeoValidation.OUT_OF_RADIUS
    assert result.flags == [FLAG_OUT_OF_RADIUS]


def test_two_candidates_in_radius_is_ambiguous() -> None:
    near = _candidate("Sala 1", distance_m=5.0)
    far = _candidate("Sala 2", distance_m=18.0)
    result = resolve_room([far, near], radius_m=50, has_gps=True, chosen_route_stop_id=None)
    assert result.resolved is None
    assert [c.name for c in result.ambiguous] == ["Sala 1", "Sala 2"]  # nearest first
    assert result.flags == []


def test_no_gps_two_candidates_is_ambiguous_with_gps_unavailable_flag() -> None:
    b = _candidate("Sala B", distance_m=None)
    a = _candidate("Sala A", distance_m=None)
    result = resolve_room([b, a], radius_m=50, has_gps=False, chosen_route_stop_id=None)
    assert result.resolved is None
    assert [c.name for c in result.ambiguous] == ["Sala A", "Sala B"]  # sorted by name
    # flags on an ambiguous result are computed fresh on the re-submit (spec §4.4)
    assert result.flags == []


def test_no_gps_single_candidate_resolves_not_validated_with_flag() -> None:
    only = _candidate("Sala 1", distance_m=None)
    result = resolve_room([only], radius_m=50, has_gps=False, chosen_route_stop_id=None)
    assert result.resolved is only
    assert result.geo_validation is GeoValidation.NOT_VALIDATED
    assert result.flags == [FLAG_GPS_UNAVAILABLE]


def test_chosen_stop_id_bypasses_resolution() -> None:
    near = _candidate("Sala 1", distance_m=5.0)
    far = _candidate("Sala 2", distance_m=18.0)
    result = resolve_room(
        [near, far], radius_m=50, has_gps=True, chosen_route_stop_id=far.route_stop_id
    )
    assert result.resolved is far
    assert result.geo_validation is GeoValidation.VALIDATED
    # Points share their building's location: choosing a room is the normal path, not a
    # signal — flagging it sent every multi-room check-in to review.
    assert result.flags == []


def test_chosen_stop_id_that_is_the_nearest_with_gps_has_no_flag() -> None:
    near = _candidate("Sala 1", distance_m=5.0)
    far = _candidate("Sala 2", distance_m=18.0)
    result = resolve_room(
        [near, far], radius_m=50, has_gps=True, chosen_route_stop_id=near.route_stop_id
    )
    assert result.resolved is near
    assert result.flags == []


def test_chosen_stop_id_no_gps_flags_only_gps_unavailable() -> None:
    a = _candidate("Sala 1", distance_m=None)
    b = _candidate("Sala 2", distance_m=None)
    result = resolve_room([a, b], radius_m=50, has_gps=False, chosen_route_stop_id=b.route_stop_id)
    assert result.resolved is b
    assert result.geo_validation is GeoValidation.NOT_VALIDATED
    assert result.flags == [FLAG_GPS_UNAVAILABLE]


def test_chosen_stop_id_out_of_radius_flags_out_of_radius() -> None:
    near = _candidate("Sala 1", distance_m=5.0)
    far = _candidate("Sala 2", distance_m=90.0)
    result = resolve_room(
        [near, far], radius_m=50, has_gps=True, chosen_route_stop_id=far.route_stop_id
    )
    assert result.resolved is far
    assert result.geo_validation is GeoValidation.OUT_OF_RADIUS
    assert result.flags == [FLAG_OUT_OF_RADIUS]


def test_chosen_stop_id_not_a_candidate_raises() -> None:
    only = _candidate("Sala 1", distance_m=5.0)
    with pytest.raises(ChosenStopNotOnFloor):
        resolve_room([only], radius_m=50, has_gps=True, chosen_route_stop_id=uuid.uuid4())


def test_clock_skew_flag_none_is_empty() -> None:
    assert clock_skew_flag(None) == []


def test_clock_skew_flag_within_threshold_is_empty() -> None:
    assert clock_skew_flag(120.0) == []


def test_clock_skew_flag_large_positive_offset_flags() -> None:
    assert clock_skew_flag(600.0) == [FLAG_CLOCK_SKEW]


def test_clock_skew_flag_large_negative_offset_flags() -> None:
    assert clock_skew_flag(-600.0) == [FLAG_CLOCK_SKEW]


# --- scan_time_skew: plausibility limits judged by the server clock ---------------------------

_RECEIVED = datetime(2026, 10, 20, 13, 0, tzinfo=UTC)
_ALLOCATED = _RECEIVED - timedelta(hours=1)


def _skew(
    scanned_at: datetime,
    *,
    offset_seconds: float | None = None,
    checked_in_at: datetime | None = None,
) -> ClockSkew:
    return scan_time_skew(
        offset_seconds=offset_seconds,
        scanned_at=scanned_at,
        received_at=_RECEIVED,
        stop_created_at=_ALLOCATED,
        checked_in_at=checked_in_at,
    )


def test_scan_time_skew_within_limits_is_clean() -> None:
    # Up to the 300 s tolerance on either side: a few minutes of drift is not worth a review.
    assert _skew(_RECEIVED + timedelta(seconds=300)) == ClockSkew(flags=[], seconds=None)
    assert _skew(_ALLOCATED - timedelta(seconds=300)) == ClockSkew(flags=[], seconds=None)
    assert _skew(_RECEIVED - timedelta(minutes=30)) == ClockSkew(flags=[], seconds=None)


def test_scan_time_skew_flags_a_scan_in_the_future() -> None:
    # The device read 10 min after the server received the scan: its clock runs ahead.
    assert _skew(_RECEIVED + timedelta(minutes=10)) == ClockSkew([FLAG_CLOCK_SKEW], -600.0)


def test_scan_time_skew_flags_a_scan_before_the_stop_was_allocated() -> None:
    assert _skew(_ALLOCATED - timedelta(minutes=10)) == ClockSkew([FLAG_CLOCK_SKEW], 600.0)


def test_scan_time_skew_flags_a_check_out_before_its_check_in() -> None:
    checked_in_at = _RECEIVED - timedelta(minutes=5)
    skew = _skew(checked_in_at - timedelta(seconds=30), checked_in_at=checked_in_at)
    assert skew == ClockSkew([FLAG_CLOCK_SKEW], 30.0)


def test_scan_time_skew_check_out_after_its_check_in_is_clean() -> None:
    checked_in_at = _RECEIVED - timedelta(minutes=5)
    assert _skew(_RECEIVED, checked_in_at=checked_in_at).flags == []


def test_scan_time_skew_reports_the_app_offset_when_it_fires() -> None:
    # Both the offset and the future limit fire: the app's measurement is the better estimate.
    skew = _skew(_RECEIVED + timedelta(minutes=10), offset_seconds=-610.0)
    assert skew == ClockSkew([FLAG_CLOCK_SKEW], -610.0)


def test_scan_time_skew_small_offset_does_not_hide_an_implausible_scan_time() -> None:
    skew = _skew(_RECEIVED + timedelta(minutes=10), offset_seconds=5.0)
    assert skew == ClockSkew([FLAG_CLOCK_SKEW], -600.0)
