"""`impediments.idempotency_key` and `worker_positions.event_at` (revision d8f2a6c4e1b3): the
backfill of the positions recorded before it and the round trip.

Plain (sync) tests on purpose, like test_workday_start_time.py: alembic's env.py calls
`asyncio.run()`. Starts from the allocation reset, goes up to the previous head and only then
applies the migration under test."""

import uuid
from datetime import UTC, datetime

import pytest
from alembic import command

from tests.support.migrations import ALLOCATION_RESET_REVISION, alembic_config, run_sql

_REVISION = "d8f2a6c4e1b3"
_PREVIOUS = "c5e8a2d4f6b1"

_COMPANY = "00000000-0000-0000-0000-0000000000c1"
_USER = "00000000-0000-0000-0000-0000000000b1"
_WORKER = "00000000-0000-0000-0000-0000000000e1"
_ROUTE = "00000000-0000-0000-0000-0000000000f1"
_AHEAD = "00000000-0000-0000-0000-0000000000a1"
_BEHIND = "00000000-0000-0000-0000-0000000000a2"


def _upgrade_to_previous(url: str) -> None:
    cfg = alembic_config(url)
    command.upgrade(cfg, ALLOCATION_RESET_REVISION)
    command.upgrade(cfg, _PREVIOUS)


def _seed_route(url: str) -> None:
    run_sql(
        url,
        f"INSERT INTO contractor_companies (id, name, cnpj) VALUES ('{_COMPANY}', 'Co', '1')",
    )
    run_sql(
        url,
        "INSERT INTO users (id, name, email, password_hash, role, is_active) "
        f"VALUES ('{_USER}', 'João', 'joao@empresa.com', 'x', 'FIELD_WORKER', true)",
    )
    run_sql(
        url,
        "INSERT INTO field_workers (id, full_name, contractor_company_id, user_id, status) "
        f"VALUES ('{_WORKER}', 'João', '{_COMPANY}', '{_USER}', 'APPROVED')",
    )
    run_sql(
        url,
        "INSERT INTO routes (id, field_worker_id, route_date, status) "
        f"VALUES ('{_ROUTE}', '{_WORKER}', '2026-12-01', 'IN_PROGRESS')",
    )


def _insert_position(url: str, position_id: str, *, reported_at: str, received_at: str) -> None:
    run_sql(
        url,
        "INSERT INTO worker_positions "
        "(id, field_worker_id, route_id, latitude, longitude, reported_at, received_at) "
        f"VALUES ('{position_id}', '{_WORKER}', '{_ROUTE}', -7.2, -35.9, "
        f"'{reported_at}', '{received_at}')",
    )


def test_upgrade_backfills_event_at_with_the_earlier_of_device_and_receipt(
    pre_reset_database_url: str,
) -> None:
    url = pre_reset_database_url
    _upgrade_to_previous(url)
    _seed_route(url)
    # A device clock an hour ahead: capped at the receipt.
    _insert_position(
        url, _AHEAD, reported_at="2026-12-01 14:00:00+00", received_at="2026-12-01 13:00:00+00"
    )
    # An offline fix synced later: its device time is kept.
    _insert_position(
        url, _BEHIND, reported_at="2026-12-01 12:30:00+00", received_at="2026-12-01 13:00:00+00"
    )

    command.upgrade(alembic_config(url), _REVISION)

    assert run_sql(url, "SELECT id, event_at FROM worker_positions ORDER BY id") == [
        (uuid.UUID(_AHEAD), datetime(2026, 12, 1, 13, 0, tzinfo=UTC)),
        (uuid.UUID(_BEHIND), datetime(2026, 12, 1, 12, 30, tzinfo=UTC)),
    ]
    assert run_sql(
        url,
        "SELECT is_nullable FROM information_schema.columns "
        "WHERE table_name = 'worker_positions' AND column_name = 'event_at'",
    ) == [("NO",)]


def test_upgrade_adds_a_unique_nullable_impediment_key(pre_reset_database_url: str) -> None:
    url = pre_reset_database_url
    _upgrade_to_previous(url)
    _seed_route(url)
    command.upgrade(alembic_config(url), _REVISION)
    key = uuid.uuid4()
    insert = (
        "INSERT INTO impediments (id, route_id, scope, reason, reported_by, reported_at, status, "
        f"idempotency_key) VALUES ('{{id}}', '{_ROUTE}', 'ROUTE_REMAINDER', 'OTHER', '{_WORKER}', "
        "now(), 'PENDING', {key})"
    )

    # Older apps send no key: any number of NULLs pass the constraint.
    run_sql(url, insert.format(id=uuid.uuid4(), key="NULL"))
    run_sql(url, insert.format(id=uuid.uuid4(), key="NULL"))
    run_sql(url, insert.format(id=uuid.uuid4(), key=f"'{key}'"))

    with pytest.raises(Exception, match="impediments_idempotency_key_key"):
        run_sql(url, insert.format(id=uuid.uuid4(), key=f"'{key}'"))


def test_downgrade_drops_both_columns(pre_reset_database_url: str) -> None:
    url = pre_reset_database_url
    _upgrade_to_previous(url)
    cfg = alembic_config(url)
    command.upgrade(cfg, _REVISION)

    command.downgrade(cfg, _PREVIOUS)

    columns = run_sql(
        url,
        "SELECT table_name, column_name FROM information_schema.columns "
        "WHERE (table_name = 'impediments' AND column_name = 'idempotency_key') "
        "OR (table_name = 'worker_positions' AND column_name = 'event_at')",
    )
    assert columns == []
