"""Activity marks read what was on screen (Instagram's way): `POST /api/notifications/read-all`
with `{"before": <ISO time>}` leaves anything newer unread.

Runs without a database (`pytest tests/unit/test_mark_all_read_before.py --noconftest`): the
update is compiled for Postgres and its WHERE read back; the body is parsed in a request context.
"""
import uuid
from datetime import datetime, timezone

import pytest
from flask import Flask
from sqlalchemy.dialects import postgresql

from src.modules.notifications import notifications_controller, notifications_dao
from src.shared.utils.app_error import AppError


class _Result:
    rowcount = 3


class _Session:
    def __init__(self):
        self.statements = []

    def execute(self, statement):
        self.statements.append(statement)
        return _Result()

    def commit(self):
        pass


def _sql(statement) -> str:
    return str(statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


def test_without_before_everything_unread_is_marked():
    db = _Session()
    assert notifications_dao.mark_all_read(db, uuid.uuid4()) == 3
    sql = _sql(db.statements[0])
    assert "notifications.read IS false" in sql
    assert "created_at" not in sql


def test_before_keeps_newer_ones_unread():
    db = _Session()
    at = datetime(2026, 12, 30, 9, 15, 2, 123456, tzinfo=timezone.utc)
    notifications_dao.mark_all_read(db, uuid.uuid4(), before=at)
    sql = _sql(db.statements[0])
    assert "notifications.created_at <= '2026-12-30 09:15:02.123456+00:00'" in sql


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (None, None),
        ({}, None),
        ({"before": ""}, None),
        ({"before": "2026-12-30T09:15:02.123456Z"}, datetime(2026, 12, 30, 9, 15, 2, 123456, tzinfo=timezone.utc)),
        ({"before": "2026-12-30T09:15:02+00:00"}, datetime(2026, 12, 30, 9, 15, 2, tzinfo=timezone.utc)),
        # No zone: read as UTC, as the server stores it.
        ({"before": "2026-12-30T09:15:02"}, datetime(2026, 12, 30, 9, 15, 2, tzinfo=timezone.utc)),
    ],
)
def test_the_before_param(body, expected):
    app = Flask(__name__)
    with app.test_request_context("/api/notifications/read-all", method="POST", json=body):
        assert notifications_controller._before_param() == expected


@pytest.mark.parametrize("bad", ["yesterday", 12, ["2026-12-30"]])
def test_a_before_that_is_not_a_time_is_a_400(bad):
    app = Flask(__name__)
    with app.test_request_context("/api/notifications/read-all", method="POST", json={"before": bad}):
        with pytest.raises(AppError) as err:
            notifications_controller._before_param()
    assert err.value.status_code == 400
