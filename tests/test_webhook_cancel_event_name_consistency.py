"""TI-92: when QPMN's own order_item_canceled event cancels an order that
wasn't already cancelled (e.g. 客户在 QPMN 端直接取消), the outbound OMS/VFS
WebhookLog rows must be labelled "order_cancelled" (order level, double L),
same as the VFS/OMS-initiated cancel paths — not "order_item_canceled"
(QPMN's inbound vocabulary, item level, single L) — so Webhook History shows
one consistent name per status regardless of who triggered the cancel. The
cancelled->cancelled echo path already normalizes to "order_cancelled" (see
test_webhook_cancel_redelivery.py); this covers the first-time transition.
"""
import hashlib
import hmac
import json
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.core.database import get_session
from app.main import app
from app.models.client import Client
from app.models.order import Order, OrderStatus
from app.models.webhook_log import WebhookLog, WebhookDirection

STORE_KEY = "test-store-key"
STORE_ORDER_ID = "527392662"
ITEM_ID = "527392663"


def _sign(body: bytes) -> str:
    return hmac.new(STORE_KEY.encode("utf-8"), body, hashlib.sha256).hexdigest()


@pytest.fixture(name="client_session")
def client_session_fixture():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(Client(
            name="test-client", store_id="527017773", store_key=STORE_KEY,
            token="test-token", secret="test-secret",
        ))
        order = Order(
            order_id="order-1", source_account="test", source_order_id="SRC-1",
            status=OrderStatus.PROCESSING, store_id="527017773",
            store_order_id=STORE_ORDER_ID, store_order_item_ids=[ITEM_ID],
        )
        session.add(order)
        session.commit()

        app.dependency_overrides[get_session] = lambda: session
        with patch("app.main.create_db_and_tables", lambda: None), \
             patch("app.api.webhooks.notify_oms") as mock_oms, \
             patch("app.api.webhooks.notify_vfs") as mock_vfs, \
             patch("app.tasks.notifications.notify_order_status_email") as mock_email, \
             TestClient(app) as client:
            mock_oms.delay = MagicMock()
            mock_vfs.delay = MagicMock()
            mock_email.delay = MagicMock()
            yield client, session, mock_oms, mock_vfs
        app.dependency_overrides.clear()


def _post_order_item_canceled(client: TestClient) -> "object":
    payload = {
        "id": ITEM_ID,
        "orderId": int(STORE_ORDER_ID),
        "status": "canceled",
        "shipments": [],
    }
    body = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "x-qpmn-event-type": "order_item_canceled",
        "x-qpmn-event-id": "evt-cancel-first",
        "x-qpmn-hmac-sha256": _sign(body),
    }
    return client.post("/api/webhook/qpmn/order-status", content=body, headers=headers)


class TestQpmnInitiatedCancelEventName:
    def test_outbound_logs_use_order_cancelled_not_order_item_canceled(self, client_session):
        client, session, mock_oms, mock_vfs = client_session

        resp = _post_order_item_canceled(client)

        assert resp.status_code == 200
        assert resp.json()["success"] is True

        session.expire_all()
        order = session.exec(select(Order).where(Order.order_id == "order-1")).first()
        assert order.status == OrderStatus.CANCELLED

        oms_log = session.exec(
            select(WebhookLog).where(
                WebhookLog.direction == WebhookDirection.OUTBOUND,
                WebhookLog.source == "OMS",
                WebhookLog.order_id == "order-1",
            )
        ).first()
        vfs_log = session.exec(
            select(WebhookLog).where(
                WebhookLog.direction == WebhookDirection.OUTBOUND,
                WebhookLog.source == "VFS",
                WebhookLog.order_id == "order-1",
            )
        ).first()
        assert oms_log.event_status == "order_cancelled"
        assert vfs_log.event_status == "order_cancelled"

        mock_oms.delay.assert_called_once()
        mock_vfs.delay.assert_called_once()

    def test_non_cancel_event_name_is_unaffected(self, client_session):
        """Sanity check the normalization only touches CANCELLED — a normal
        order_item_produced-style status keeps its own event name."""
        client, session, mock_oms, mock_vfs = client_session
        order = session.exec(select(Order).where(Order.order_id == "order-1")).first()
        order.status = OrderStatus.PRINTREADY
        session.add(order)
        session.commit()

        payload = {"id": ITEM_ID, "orderId": int(STORE_ORDER_ID), "status": "produced"}
        body = json.dumps(payload).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "x-qpmn-event-type": "order_item_produced",
            "x-qpmn-event-id": "evt-produced-1",
            "x-qpmn-hmac-sha256": _sign(body),
        }
        resp = client.post("/api/webhook/qpmn/order-status", content=body, headers=headers)

        assert resp.status_code == 200
        oms_log = session.exec(
            select(WebhookLog).where(
                WebhookLog.direction == WebhookDirection.OUTBOUND,
                WebhookLog.source == "OMS",
                WebhookLog.order_id == "order-1",
            )
        ).first()
        assert oms_log.event_status == "order_item_produced"
