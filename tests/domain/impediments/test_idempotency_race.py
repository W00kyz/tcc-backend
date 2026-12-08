"""Two copies of the same impediment report — same `idempotency_key` — in flight at once, each in
its own transaction: neither saw the other when it looked the key up, so both insert. The UNIQUE
constraint makes the second wait for the first and then refuses it; `create_impediment` answers
the second with the first report, and nothing is released, alerted or notified twice."""

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest_asyncio
from app.core.config import Settings
from app.db.session import build_engine, build_session_factory
from app.domain.audit.models import AuditTrail
from app.domain.identity.models import User, UserRole
from app.domain.impediments.models import Impediment, ImpedimentReason, ImpedimentScope
from app.domain.impediments.service import create_impediment
from app.domain.monitoring.models import Alert, Notification
from app.domain.monitoring.push import LoggingPushSender
from app.domain.routing.models import Route
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.support.clock import today_on_campus
from tests.support.factories import make_points, make_route, make_service_type, make_worker


@pytest_asyncio.fixture
async def own_sessions(
    db_session: AsyncSession, test_settings: Settings
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """Sessions on their own engine — their own connections — so the two reports really run
    concurrently. Depends on `db_session` so its truncation runs after this engine is gone."""
    engine = build_engine(test_settings.database_url)
    yield build_session_factory(engine)
    await engine.dispose()


async def _route_with_two_stops(db: AsyncSession) -> uuid.UUID:
    db.add(
        User(
            name="Larissa", email="larissa@pu.ufcg.edu.br", password_hash="x", role=UserRole.MANAGER
        )
    )
    service_type = await make_service_type(db)
    points = await make_points(db, service_type=service_type, names=["Sala 1", "Sala 2"])
    assert service_type.contractor_company is not None
    worker = await make_worker(db, company=service_type.contractor_company)
    route = await make_route(db, worker=worker, day=today_on_campus(), points=points)
    await db.commit()
    return route.id


async def _report(session: AsyncSession, route_id: uuid.UUID, key: uuid.UUID) -> Impediment:
    route = await session.get_one(Route, route_id)
    now = datetime.now(UTC)
    return await create_impediment(
        session,
        route=route,
        route_stop=None,
        scope=ImpedimentScope.ROUTE_REMAINDER,
        reason=ImpedimentReason.OTHER,
        note=None,
        reported_by_id=route.field_worker_id,
        reported_at=now,
        now=now,
        push=LoggingPushSender(),
        idempotency_key=key,
    )


async def _wait_until_blocked_on_a_lock(db: AsyncSession) -> None:
    """Poll until some other backend waits on a lock — the second report's INSERT queued
    behind the first one's uncommitted row with the same key."""
    for _ in range(200):
        # pg_stat_activity is a per-transaction snapshot: drop it so each poll reads it afresh.
        await db.execute(text("SELECT pg_stat_clear_snapshot()"))
        waiting = await db.scalar(
            text("SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'")
        )
        if waiting:
            return
        await asyncio.sleep(0.05)
    raise AssertionError("expected the second report to wait on the first one's key; it never did")


async def test_two_concurrent_reports_with_one_key_release_once(
    db_session: AsyncSession, own_sessions: async_sessionmaker[AsyncSession]
) -> None:
    route_id = await _route_with_two_stops(db_session)
    key = uuid.uuid4()

    async with own_sessions() as first_session, own_sessions() as second_session:
        first = await _report(first_session, route_id, key)  # flushed, not committed
        second_task = asyncio.create_task(_report(second_session, route_id, key))
        await _wait_until_blocked_on_a_lock(db_session)
        await first_session.commit()
        second = await asyncio.wait_for(second_task, timeout=10)
        await second_session.commit()

    assert second.id == first.id
    counts = [
        await db_session.scalar(select(func.count()).select_from(Impediment)),
        await db_session.scalar(select(func.count()).select_from(Alert)),
        await db_session.scalar(select(func.count()).select_from(Notification)),
        await db_session.scalar(
            select(func.count()).select_from(AuditTrail).where(AuditTrail.action == "release")
        ),
    ]
    assert counts == [1, 1, 1, 2]
