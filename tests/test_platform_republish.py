"""POST /api/platform/orders/{order_id}/republish — duplicate-id gate.

The republish duplicate check mirrors the submission-time ``check_duplicate``
(rule: CANCELLED / ERRORED orders free their sourceOrderId for reuse) — a
cancelled predecessor must NOT block republishing the successor, while an
active sibling still does.
"""
import uuid
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.core.auth_jwt import require_editor_or_above
from app.core.database import get_session
from app.main import app
from app.models.order import Order, OrderStatus, OrderType
from app.models.user import UserRole


@pytest.fixture(name="client_session")
def client_session_fixture(monkeypatch):
    """TestClient wired to a fresh in-memory DB, editor auth stubbed,
    the publish task and email dispatch captured."""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    dispatched: list = []
    monkeypatch.setattr(
        "app.api.orders.publish_order.apply_async",
        lambda args=None, **kw: dispatched.append(args),
    )
    monkeypatch.setattr("app.api.orders.enqueue_status_change_email", lambda *a, **kw: None)
    fake_editor = type("FakeEditor", (), {
        "id": 1, "username": "editor", "role": UserRole.EDITOR,
        "store_id": "store-1",
    })()
    with Session(engine) as session:
        app.dependency_overrides[get_session] = lambda: session
        app.dependency_overrides[require_editor_or_above] = lambda: fake_editor
        with patch("app.main.create_db_and_tables", lambda: None), TestClient(app) as client:
            yield client, session, dispatched
        app.dependency_overrides.clear()


REPUBLISH_URL = "/api/platform/orders/{order_id}/republish"


def _add_order(
    session,
    *,
    source_order_id,
    status,
    store_order_id=None,
    order_id=None,
    is_active=True,
):
    order = Order(
        order_id=order_id or str(uuid.uuid4()),
        source_account="acct",
        source_order_id=source_order_id,
        destination={"name": "acct"},
        order_data={"sourceOrderId": source_order_id, "items": []},
        status=status,
        store_id="store-1",
        type=OrderType.BASE_CARD,
        store_order_id=store_order_id,
        is_active=is_active,
    )
    session.add(order)
    session.commit()
    return order


class TestRepublishDuplicateGate:
    def test_cancelled_predecessor_does_not_block(self, client_session):
        # TI: the artwork-update flow cancels an order and re-creates one
        # with the same sourceOrderId — republishing the successor must
        # not be blocked by the cancelled predecessor.
        client, session, dispatched = client_session
        _add_order(session, source_order_id="SRC-1", status=OrderStatus.CANCELLED)
        target = _add_order(session, source_order_id="SRC-1", status=OrderStatus.RECEIVED)

        resp = client.post(REPUBLISH_URL.format(order_id=target.order_id))

        assert resp.status_code == 200
        assert resp.json()["status"] == "received"
        assert dispatched  # publish task enqueued

    def test_errored_predecessor_does_not_block(self, client_session):
        client, session, dispatched = client_session
        _add_order(session, source_order_id="SRC-2", status=OrderStatus.ERRORED)
        target = _add_order(session, source_order_id="SRC-2", status=OrderStatus.FAILED)

        resp = client.post(REPUBLISH_URL.format(order_id=target.order_id))

        assert resp.status_code == 200
        assert dispatched

    def test_active_sibling_still_blocks(self, client_session):
        client, session, dispatched = client_session
        sibling = _add_order(
            session, source_order_id="SRC-3", status=OrderStatus.SHIPPED,
            store_order_id="qpmn-1",
        )
        target = _add_order(session, source_order_id="SRC-3", status=OrderStatus.RECEIVED)

        resp = client.post(REPUBLISH_URL.format(order_id=target.order_id))

        assert resp.status_code == 409
        assert "Another order with sourceOrderId" in resp.json()["detail"]
        assert sibling.order_id in resp.json()["detail"]
        assert not dispatched

    def test_soft_deleted_sibling_does_not_block(self, client_session):
        client, session, _ = client_session
        _add_order(
            session, source_order_id="SRC-4", status=OrderStatus.SHIPPED,
            store_order_id="qpmn-1", is_active=False,
        )
        target = _add_order(session, source_order_id="SRC-4", status=OrderStatus.RECEIVED)

        resp = client.post(REPUBLISH_URL.format(order_id=target.order_id))

        assert resp.status_code == 200
