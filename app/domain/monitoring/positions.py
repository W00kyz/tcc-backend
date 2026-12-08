"""RF (Etapa 9, spec §2 Ruling 5) — record a field worker's periodic GPS fix.

`worker_positions` is append-only: the app posts a fix on an interval while its route is
IN_PROGRESS and the monitoring board reads the latest row per worker. A fix is accepted
only for the caller's own route and only while that route is IN_PROGRESS; otherwise the
app is told to stop reporting (`PositionNotAccepted` -> 409).

    pos = await record_position(
        db, worker=worker, route_id=route.id,
        latitude=-7.21, longitude=-35.90, reported_at=datetime.now(UTC), accuracy_m=8.0,
        client_clock_offset_seconds=-1.5,
    )

Flush-only: the endpoint owns the commit."""

import uuid
from datetime import datetime, timedelta

from sqlalchemy import DateTime, func, literal
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.domain.catalog.models import FieldWorker
from app.domain.monitoring.models import WorkerPosition
from app.domain.routing.models import Route, RouteStatus


class PositionNotAccepted(Exception):
    """The route is not this worker's, or is not IN_PROGRESS — the app should stop reporting."""


async def record_position(
    db: AsyncSession,
    *,
    worker: FieldWorker,
    route_id: uuid.UUID,
    latitude: float,
    longitude: float,
    reported_at: datetime,
    accuracy_m: float | None,
    client_clock_offset_seconds: float | None = None,
) -> WorkerPosition:
    """Store the fix with `event_at`, its capture time on the server clock (see
    `estimated_event_at`). `client_clock_offset_seconds` is server minus device, as the app
    measured it when it captured the fix; None from an app that measures none."""
    route = await db.get(Route, route_id)
    if (
        route is None
        or route.field_worker_id != worker.id
        or route.status != RouteStatus.IN_PROGRESS
    ):
        raise PositionNotAccepted(
            f'Route "{route_id}" is not an IN_PROGRESS route assigned to worker "{worker.id}"; '
            "expected the worker's own route while it is running."
        )

    pos = WorkerPosition(
        field_worker_id=worker.id,
        route_id=route_id,
        latitude=latitude,
        longitude=longitude,
        reported_at=reported_at,
        event_at=estimated_event_at(reported_at, client_clock_offset_seconds),
        accuracy_m=accuracy_m,
    )
    db.add(pos)
    await db.flush()
    # `event_at` was computed by the INSERT itself; load the value the database stored.
    await db.refresh(pos, ["event_at"])
    return pos


def estimated_event_at(
    reported_at: datetime,
    client_clock_offset_seconds: float | None,
    *,
    received_at: datetime | None = None,
) -> ColumnElement[datetime]:
    """The SQL for a fix's capture time on the server clock: `reported_at` plus the measured
    offset (none: `reported_at` as is), capped at `received_at`. Leave `received_at` out to cap
    at the INSERT's `now()` — the same instant the `received_at` server default takes — so
    `event_at <= received_at` always holds. The cap is what keeps a device clock running ahead
    from placing a fix in the future; pass `received_at` only when it is set explicitly too.

        pos.event_at = estimated_event_at(body.reported_at, body.client_clock_offset_seconds)
    """
    try:
        corrected = reported_at + timedelta(seconds=client_clock_offset_seconds or 0.0)
    except OverflowError:
        # An absurd offset pushes past datetime's range: fall back to the device time, which
        # the cap below still bounds.
        corrected = reported_at
    cap = func.now() if received_at is None else literal(received_at, DateTime(timezone=True))
    return func.least(literal(corrected, DateTime(timezone=True)), cap)
