"""`POST /routes/{route_id}/impediments` with the app's `idempotency_key`: a report re-sent after
a lost response gets the first report back — 201, as the check-in's replay — with no second
release, alert, notification or audit row. Without a key nothing changes."""

import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime

import pytest
from app.core.config import Settings
from app.core.mail import RecordingMailer
from app.core.security import hash_password
from app.domain.audit.models import AuditTrail
from app.domain.catalog.models import ContractorCompany, FieldWorker
from app.domain.identity.models import User, UserRole
from app.domain.impediments.models import Impediment
from app.domain.monitoring.models import Alert, Notification
from app.domain.routing.models import Route, RouteStatus, RouteStop, RouteStopStatus
from app.main import create_app
from fastapi.testclient import TestClient
from httpx2 import Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.support.clock import today_on_campus
from tests.support.factories import make_points, make_route, make_service_type, make_worker
from tests.support.object_store import FakeObjectStore
from tests.support.osrm import FakeOsrmClient

_PASSWORD = "senha-forte-o-suficiente"


@pytest.fixture
def client(test_settings: Settings, recording_mailer: RecordingMailer) -> Iterator[TestClient]:
    # Local override so nothing reaches a real OSRM (spec §8), as in test_impediments.py.
    app = create_app(
        settings=test_settings,
        mailer=recording_mailer,
        osrm_client=FakeOsrmClient(),
        object_store=FakeObjectStore(),
    )
    with TestClient(app, client=("127.0.0.1", 50000)) as test_client:
        yield test_client


@dataclass
class _Reporting:
    worker: FieldWorker
    email: str
    route: Route


async def _reporting(db: AsyncSession, *, rooms: int = 2) -> _Reporting:
    """A manager (who gets the alert and notification) and a worker on today's route with
    `rooms` PENDING stops."""
    db.add(
        User(
            name="Larissa",
            email="larissa@pu.ufcg.edu.br",
            password_hash=hash_password(_PASSWORD),
            role=UserRole.MANAGER,
        )
    )
    service_type = await make_service_type(db)
    points = await make_points(
        db, service_type=service_type, names=[f"Sala {i}" for i in range(rooms)]
    )
    assert service_type.contractor_company is not None
    email = "joao@empresa.com"
    worker = await make_worker(db, company=service_type.contractor_company, email=email)
    route = await make_route(db, worker=worker, day=today_on_campus(), points=points)
    await db.commit()
    return _Reporting(worker=worker, email=email, route=route)


def _report(
    client: TestClient,
    reporting: _Reporting,
    *,
    scope: str,
    route_stop_id: uuid.UUID | None = None,
    key: uuid.UUID | None = None,
) -> Response:
    login = client.post("/auth/login", json={"email": reporting.email, "password": _PASSWORD})
    body: dict[str, object] = {
        "route_stop_id": str(route_stop_id) if route_stop_id is not None else None,
        "scope": scope,
        "reason": "OTHER",
        "reported_at": datetime.now(UTC).isoformat(),
    }
    if key is not None:
        body["idempotency_key"] = str(key)
    return client.post(
        f"/routes/{reporting.route.id}/impediments",
        json=body,
        headers={"Authorization": f"Bearer {login.json()['access_token']}"},
    )


async def _count(db: AsyncSession, model: type[object]) -> int:
    return int(await db.scalar(select(func.count()).select_from(model)) or 0)


async def _side_effects(db: AsyncSession) -> tuple[int, int, int, int]:
    """(impediments, alerts, notifications, release audit rows)."""
    audits = await db.scalar(
        select(func.count()).select_from(AuditTrail).where(AuditTrail.action == "release")
    )
    return (
        await _count(db, Impediment),
        await _count(db, Alert),
        await _count(db, Notification),
        int(audits or 0),
    )


@pytest.mark.parametrize(("scope", "released"), [("STOP", 1), ("ROUTE_REMAINDER", 2)])
async def test_a_resend_with_the_same_key_returns_the_first_report_untouched(
    client: TestClient, db_session: AsyncSession, scope: str, released: int
) -> None:
    reporting = await _reporting(db_session)
    stop_id = reporting.route.stops[0].id if scope == "STOP" else None
    key = uuid.uuid4()

    first = _report(client, reporting, scope=scope, route_stop_id=stop_id, key=key)
    assert first.status_code == 201, first.text
    after_first = await _side_effects(db_session)
    # The first one released the stop / paused the route: without the key this is a 409.
    resend = _report(client, reporting, scope=scope, route_stop_id=stop_id, key=key)

    assert resend.status_code == 201, resend.text
    assert resend.json() == first.json()
    assert after_first == (1, 1, 1, released)
    assert await _side_effects(db_session) == after_first


async def test_without_a_key_a_resend_still_conflicts(
    client: TestClient, db_session: AsyncSession
) -> None:
    reporting = await _reporting(db_session)
    stop_id = reporting.route.stops[0].id

    first = _report(client, reporting, scope="STOP", route_stop_id=stop_id)
    resend = _report(client, reporting, scope="STOP", route_stop_id=stop_id)

    assert first.status_code == 201, first.text
    assert resend.status_code == 409, resend.text
    assert await _side_effects(db_session) == (1, 1, 1, 1)
    stored = await db_session.scalar(select(Impediment))
    assert stored is not None
    assert stored.idempotency_key is None


async def test_a_new_key_is_a_new_report(client: TestClient, db_session: AsyncSession) -> None:
    reporting = await _reporting(db_session)
    first_stop, second_stop = reporting.route.stops

    first = _report(client, reporting, scope="STOP", route_stop_id=first_stop.id, key=uuid.uuid4())
    second = _report(
        client, reporting, scope="STOP", route_stop_id=second_stop.id, key=uuid.uuid4()
    )

    assert (first.status_code, second.status_code) == (201, 201)
    assert first.json()["id"] != second.json()["id"]
    stops = await db_session.scalars(
        select(RouteStop)
        .where(RouteStop.route_id == reporting.route.id)
        .execution_options(populate_existing=True)
    )
    assert {stop.status for stop in stops} == {RouteStopStatus.RELEASED}
    await db_session.refresh(reporting.route)
    assert reporting.route.status is RouteStatus.IN_PROGRESS


async def test_a_key_of_another_workers_report_is_refused(
    client: TestClient, db_session: AsyncSession
) -> None:
    reporting = await _reporting(db_session)
    key = uuid.uuid4()
    assert _report(client, reporting, scope="ROUTE_REMAINDER", key=key).status_code == 201
    assert reporting.worker.contractor_company_id is not None
    company = await db_session.get(ContractorCompany, reporting.worker.contractor_company_id)
    assert company is not None
    other_email = "maria@empresa.com"
    other_worker = await make_worker(db_session, company=company, email=other_email)
    points = await make_points(db_session, service_type=None, names=["Sala 9"])
    other_route = await make_route(
        db_session, worker=other_worker, day=today_on_campus(), points=points
    )
    await db_session.commit()

    response = _report(
        client, _Reporting(other_worker, other_email, other_route), scope="ROUTE_REMAINDER", key=key
    )

    assert response.status_code == 409, response.text
    assert str(key) in response.json()["detail"]
    await db_session.refresh(other_route)
    assert other_route.status is RouteStatus.IN_PROGRESS
