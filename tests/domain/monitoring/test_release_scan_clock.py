"""The out-of-campus release on the server clock: a tampered or drifting device clock neither
brings the release forward nor holds it back. Positions are timed by `event_at` — `reported_at`
corrected by the offset the app measured, capped at `received_at` — and QR scans by
`least(scanned_at, received_at)`. Same frozen `_NOW` and helpers as test_release_scan.py."""

from datetime import timedelta

from app.domain.execution.models import QrScan
from app.domain.monitoring.release_scan import run_release_scan
from app.domain.routing.models import ReleaseReason, RouteStatus
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.domain.monitoring.test_release_scan import (
    _INSIDE,
    _NOW,
    _OUTSIDE,
    _assert_released,
    _position,
    _route_state,
    _working,
)
from tests.support.factories import make_check_in

_HOUR = timedelta(hours=1)


async def test_a_device_clock_behind_with_its_offset_does_not_bring_the_release_forward(
    db_session: AsyncSession,
) -> None:
    # Outside for 5 min by the server clock. Stamped an hour behind, the device times alone would
    # say 65 min — the app's measured offset puts the fixes back where they happened.
    working = await _working(db_session, allocated_minutes_ago=120)
    await _position(
        db_session, working, _INSIDE, minutes_ago=25, device_ahead=-_HOUR, measured_offset=3600.0
    )
    await _position(
        db_session, working, _OUTSIDE, minutes_ago=5, device_ahead=-_HOUR, measured_offset=3600.0
    )
    await _position(
        db_session, working, _OUTSIDE, minutes_ago=1, device_ahead=-_HOUR, measured_offset=3600.0
    )

    alerts = await run_release_scan(db_session, now=_NOW)

    route_status, _ = await _route_state(db_session, working.route)
    assert alerts == []
    assert route_status is RouteStatus.IN_PROGRESS


async def test_a_device_clock_behind_with_its_offset_still_releases_on_time(
    db_session: AsyncSession,
) -> None:
    working = await _working(db_session, allocated_minutes_ago=120)
    await _position(
        db_session, working, _INSIDE, minutes_ago=25, device_ahead=-_HOUR, measured_offset=3600.0
    )
    await _position(
        db_session, working, _OUTSIDE, minutes_ago=11, device_ahead=-_HOUR, measured_offset=3600.0
    )
    await _position(
        db_session, working, _OUTSIDE, minutes_ago=1, device_ahead=-_HOUR, measured_offset=3600.0
    )

    await run_release_scan(db_session, now=_NOW)

    route_status, stops = await _route_state(db_session, working.route)
    assert route_status is RouteStatus.PAUSED
    _assert_released(stops, ReleaseReason.LEFT_CAMPUS)


async def test_a_device_clock_ahead_with_its_offset_does_not_hold_the_release_back(
    db_session: AsyncSession,
) -> None:
    # Stamped an hour ahead, the device times would put the first outside fix 49 min in the
    # future and the release would never come; corrected, it is 11 min old.
    working = await _working(db_session)
    await _position(
        db_session, working, _INSIDE, minutes_ago=25, device_ahead=_HOUR, measured_offset=-3600.0
    )
    await _position(
        db_session, working, _OUTSIDE, minutes_ago=11, device_ahead=_HOUR, measured_offset=-3600.0
    )
    await _position(
        db_session, working, _OUTSIDE, minutes_ago=1, device_ahead=_HOUR, measured_offset=-3600.0
    )

    await run_release_scan(db_session, now=_NOW)

    route_status, stops = await _route_state(db_session, working.route)
    assert route_status is RouteStatus.PAUSED
    _assert_released(stops, ReleaseReason.LEFT_CAMPUS)


async def test_without_an_offset_a_clock_ahead_is_capped_at_the_receipt(
    db_session: AsyncSession,
) -> None:
    # An older app sends no offset: each fix is taken at the moment the server received it.
    working = await _working(db_session)
    await _position(db_session, working, _INSIDE, minutes_ago=25, device_ahead=_HOUR)
    await _position(db_session, working, _OUTSIDE, minutes_ago=11, device_ahead=_HOUR)
    await _position(db_session, working, _OUTSIDE, minutes_ago=1, device_ahead=_HOUR)

    await run_release_scan(db_session, now=_NOW)

    route_status, stops = await _route_state(db_session, working.route)
    assert route_status is RouteStatus.PAUSED
    _assert_released(stops, ReleaseReason.LEFT_CAMPUS)


async def test_a_scan_stamped_ahead_does_not_stretch_the_time_seen_on_campus(
    db_session: AsyncSession,
) -> None:
    # The check-in reached the server 25 min ago but the device stamped it 35 min in the future:
    # by `scanned_at` the worker would count as on campus until then and never be released.
    working = await _working(db_session)
    execution = await make_check_in(
        db_session,
        stop=working.route.stops[0],
        worker=working.worker,
        scanned_at=_NOW + timedelta(minutes=35),
    )
    scan = await db_session.scalar(select(QrScan).where(QrScan.execution_id == execution.id))
    assert scan is not None
    scan.received_at = _NOW - timedelta(minutes=25)
    await db_session.commit()
    await _position(db_session, working, _OUTSIDE, minutes_ago=15)
    await _position(db_session, working, _OUTSIDE, minutes_ago=1)

    await run_release_scan(db_session, now=_NOW)

    route_status, stops = await _route_state(db_session, working.route)
    assert route_status is RouteStatus.PAUSED
    _assert_released(stops, ReleaseReason.LEFT_CAMPUS)
