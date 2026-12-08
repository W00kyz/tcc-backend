import uuid

import pytest
from app.api.point_checks import add_audited_point
from app.core.security import hash_password
from app.domain.audit.models import AuditTrail
from app.domain.catalog.models import (
    Building,
    ContractorCompany,
    Floor,
    ServicePoint,
    ServiceType,
)
from app.domain.catalog.points import floor_location
from app.domain.identity.models import User, UserRole
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession


def _login(client: TestClient, email: str) -> str:
    response = client.post(
        "/auth/login", json={"email": email, "password": "senha-forte-o-suficiente"}
    )
    return str(response.json()["access_token"])


# The building outline the points take their location from (centre -35.9085, -7.2145).
OUTLINE: dict[str, object] = {
    "type": "Polygon",
    "coordinates": [
        [
            [-35.909, -7.214],
            [-35.908, -7.214],
            [-35.908, -7.215],
            [-35.909, -7.215],
            [-35.909, -7.214],
        ]
    ],
}


async def _seed_floor(
    db_session: AsyncSession, footprint: dict[str, object] | None = OUTLINE
) -> tuple[User, Floor, ServiceType]:
    manager = User(
        name="Larissa",
        email="larissa@pu.ufcg.edu.br",
        password_hash=hash_password("senha-forte-o-suficiente"),
        role=UserRole.MANAGER,
    )
    building = Building(name="Bloco CI", campus_area="CCT", footprint=footprint)
    db_session.add_all([manager, building])
    await db_session.flush()
    floor = Floor(building_id=building.id, label="Térreo")
    company = ContractorCompany(name="Limpa Tudo", cnpj="12345678000199")
    db_session.add_all([floor, company])
    await db_session.flush()
    service_type = ServiceType(
        name="Limpeza", average_duration_minutes=30, contractor_company_id=company.id
    )
    db_session.add(service_type)
    await db_session.commit()
    return manager, floor, service_type


async def _seed_point(
    db_session: AsyncSession, actor: User, floor: Floor, service_type: ServiceType
) -> str:
    """A floor point at its building's centre, inserted the way every creating endpoint does."""
    location = await floor_location(db_session, floor)
    assert location is not None
    point = await add_audited_point(
        db_session,
        actor,
        floor_id=floor.id,
        name="Sala 101",
        description="Aula",
        service_type=service_type,
        location=location,
    )
    point_id = str(point.id)
    await db_session.commit()
    return point_id


async def test_redrawing_the_outline_moves_its_points(
    client: TestClient, db_session: AsyncSession
) -> None:
    manager, floor, service_type = await _seed_floor(db_session)
    token = _login(client, manager.email)
    point_id = await _seed_point(db_session, manager, floor, service_type)
    moved = {
        "type": "Polygon",
        "coordinates": [[[-35.92, -7.22], [-35.91, -7.22], [-35.91, -7.23], [-35.92, -7.22]]],
    }

    client.put(
        f"/buildings/{floor.building_id}/footprint",
        json={"footprint": moved},
        headers={"Authorization": f"Bearer {token}"},
    )

    [point] = [
        p
        for p in client.get(
            f"/service-points?floor_id={floor.id}", headers={"Authorization": f"Bearer {token}"}
        ).json()
        if p["id"] == point_id
    ]
    centroid = (-35.913333, -7.223333)  # of that triangle
    assert point["longitude"] == pytest.approx(centroid[0], abs=1e-5)
    assert point["latitude"] == pytest.approx(centroid[1], abs=1e-5)


async def test_editing_a_point_changes_only_its_name_and_description(
    client: TestClient, db_session: AsyncSession
) -> None:
    manager, floor, service_type = await _seed_floor(db_session)
    token = _login(client, manager.email)
    point_id = await _seed_point(db_session, manager, floor, service_type)

    response = client.patch(
        f"/service-points/{point_id}",
        json={"name": "Sala 102", "description": "Laboratório"},
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 200, response.text
    assert response.json()["name"] == "Sala 102"
    assert response.json()["latitude"] == pytest.approx(-7.2145)


async def test_a_point_can_be_switched_off_and_on_again(
    client: TestClient, db_session: AsyncSession
) -> None:
    manager, floor, service_type = await _seed_floor(db_session)
    token = _login(client, manager.email)
    headers = {"Authorization": f"Bearer {token}"}
    point_id = await _seed_point(db_session, manager, floor, service_type)
    assert client.get(f"/service-points?floor_id={floor.id}", headers=headers).json()[0]["active"]

    off = client.patch(
        f"/service-points/{point_id}",
        json={"active": False},
        headers=headers,
    )
    assert off.status_code == 200, off.text
    assert off.json()["active"] is False

    renamed = client.patch(
        f"/service-points/{point_id}",
        json={"name": "Sala 102", "description": "Aula"},
        headers=headers,
    )
    assert renamed.json()["active"] is False  # omitting `active` leaves it alone

    on = client.patch(
        f"/service-points/{point_id}",
        json={"active": True},
        headers=headers,
    )
    assert on.json()["active"] is True
    assert (on.json()["name"], on.json()["description"]) == ("Sala 102", "Aula")

    trails = list(
        await db_session.scalars(
            select(AuditTrail)
            .where(AuditTrail.entity_id == uuid.UUID(point_id), AuditTrail.action == "update")
            .order_by(AuditTrail.created_at)
        )
    )
    assert [
        (t.before_data["active"], t.after_data["active"])
        for t in trails
        if t.before_data and t.after_data
    ] == [
        (True, False),
        (False, False),
        (False, True),
    ]


async def test_switching_a_point_leaves_name_and_description_untouched(
    client: TestClient, db_session: AsyncSession
) -> None:
    manager, floor, service_type = await _seed_floor(db_session)
    token = _login(client, manager.email)
    headers = {"Authorization": f"Bearer {token}"}
    point_id = await _seed_point(db_session, manager, floor, service_type)

    off = client.patch(f"/service-points/{point_id}", json={"active": False}, headers=headers)

    assert off.status_code == 200, off.text
    assert (off.json()["name"], off.json()["description"]) == ("Sala 101", "Aula")
    assert off.json()["active"] is False
    trail = await db_session.scalar(
        select(AuditTrail).where(
            AuditTrail.entity_id == uuid.UUID(point_id), AuditTrail.action == "update"
        )
    )
    assert trail is not None
    assert trail.before_data == {**(trail.after_data or {}), "active": True}


async def test_the_events_endpoints_are_gone(client: TestClient, db_session: AsyncSession) -> None:
    manager, _floor, _service_type = await _seed_floor(db_session)
    token = _login(client, manager.email)

    response = client.get("/events", headers={"Authorization": f"Bearer {token}"})

    assert response.status_code == 404


async def test_service_points_can_be_listed_by_building(
    client: TestClient, db_session: AsyncSession
) -> None:
    """The building page lists every point of the building, across its floors."""
    manager, floor, _service_type = await _seed_floor(db_session)
    upper = Floor(building_id=floor.building_id, label="1º andar")
    other_building = Building(name="Bloco CD", campus_area="CEEI")
    db_session.add_all([upper, other_building])
    await db_session.flush()
    other_floor = Floor(building_id=other_building.id, label="Térreo")
    db_session.add(other_floor)
    await db_session.flush()
    db_session.add_all(
        [
            ServicePoint(
                floor_id=floor.id, name="Sala 101", description="", latitude=-7.2, longitude=-35.9
            ),
            ServicePoint(
                floor_id=upper.id, name="Sala 201", description="", latitude=-7.2, longitude=-35.9
            ),
            ServicePoint(
                floor_id=other_floor.id,
                name="Sala CD",
                description="",
                latitude=-7.2,
                longitude=-35.9,
            ),
        ]
    )
    await db_session.commit()
    token = _login(client, manager.email)

    response = client.get(
        f"/service-points?building_id={floor.building_id}",
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 200
    assert sorted(point["name"] for point in response.json()) == ["Sala 101", "Sala 201"]


async def test_a_point_reports_its_type_and_can_change_it(
    client: TestClient, db_session: AsyncSession
) -> None:
    manager, floor, service_type = await _seed_floor(db_session)
    token = _login(client, manager.email)
    other = ServiceType(
        name="Jardinagem",
        average_duration_minutes=45,
        contractor_company_id=service_type.contractor_company_id,
    )
    db_session.add(other)
    await db_session.commit()
    point_id = await _seed_point(db_session, manager, floor, service_type)
    listed_before = client.get("/service-points", headers={"Authorization": f"Bearer {token}"})
    assert [item["service_type_name"] for item in listed_before.json()] == ["Limpeza"]

    response = client.patch(
        f"/service-points/{point_id}",
        json={"name": "Sala 101", "description": "Aula", "service_type_id": str(other.id)},
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 200, response.text
    assert response.json()["service_type_id"] == str(other.id)
    assert response.json()["service_type_name"] == "Jardinagem"
    listed = client.get("/service-points", headers={"Authorization": f"Bearer {token}"}).json()
    assert [item["service_type_name"] for item in listed] == ["Jardinagem"]
