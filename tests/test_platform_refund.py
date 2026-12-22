"""Order refund flow: the platform refund API, the REFUNDED terminal state
and the parallel-card refund alert emails.

Rules under test:
* only shipped/returning/returncompleted orders may be refunded (409
  otherwise — including a second refund of an already-refunded order);
* the refund JSON is stored on ``orders.refund`` together with the
  gateway's audit fields (applied_by / applied_at) and echoed by the API;
* refunding a base card sends the return_rework group a refund alert
  email row for every ACTIVE parallel card (category row with
  to_status='refunded' and the PARALLEL CARD's order_id — no status
  change, no VFS/OMS postback: a human decides whether to stop the
  shipment);
* a parallel card submitted while its base card is already refunded gets
  the same alert at submission time (submit_order);
* the alert email carries the [REFUND] subject prefix, the Topps Now
  reminder and the red "Cancel Shipment" button linking to the parallel
  card's order page;
* the platform cancel API (the Cancel Shipment button's confirm target)
  drives OrderService.cancel_order — QPMN confirm, status transition and
  the standard notifications.
"""
import uuid
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.api import orders as orders_api
from app.core.auth_jwt import require_editor_or_above
from app.core.auth_oneflow import verify_oneflow_auth, get_client_store_id
from app.core.config import settings
from app.core.database import get_session
from app.main import app
from app.models.notification import (
    NotificationEmailLog,
    NotificationLevel,
    RETURN_REWORK_CATEGORY,
)
from app.models.order import Order, OrderStatus, OrderType
from app.models.user import UserRole
from app.services.order import order_service, OrderNotRefundableError
from app.services.order_notifications import enqueue_parallel_card_refund_email
from app.tasks import notifications as notifications_tasks
from app.tasks.notifications import notify_order_status_email

BASE_SOURCE_ORDER_ID = "RF-100"
STORE_ID = "store-1"


def _sqlite_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    return Session(engine)


def _order(
    *,
    order_id,
    source_order_id,
    status,
    order_type=OrderType.BASE_CARD,
    store_id=STORE_ID,
    active=True,
):
    return Order(
        order_id=order_id,
        source_account="acct",
        source_order_id=source_order_id,
        order_data={"sourceOrderId": source_order_id, "items": []},
        status=status,
        store_id=store_id,
        type=order_type,
        is_active=active,
    )


# ---------------------------------------------------------------------------
# OrderService.refund_order
# ---------------------------------------------------------------------------

class TestRefundOrder:
    def _env(self, base_status=OrderStatus.SHIPPED, *, parallel_statuses=None):
        session = _sqlite_session()
        base = _order(
            order_id="base-1", source_order_id=BASE_SOURCE_ORDER_ID,
            status=base_status,
        )
        session.add(base)
        for n, status in enumerate(parallel_statuses or [], 1):
            session.add(_order(
                order_id=f"pc-{n}",
                source_order_id=f"{BASE_SOURCE_ORDER_ID}-{n}_S10{n}",
                status=status, order_type=OrderType.PARALLEL_CARD,
            ))
        session.commit()
        return session, base

    def test_shipped_order_refunded_with_json_record(self):
        session, base = self._env()
        with patch.object(notifications_tasks.notify_order_status_email, "delay") as delay:
            order, alerted = order_service.refund_order(
                session, base,
                refund_data={"amount": 12.5, "reason": "damaged"},
                initiated_by="alice",
            )
        assert order.status == OrderStatus.REFUNDED
        assert order.refund["amount"] == 12.5
        assert order.refund["reason"] == "damaged"
        assert order.refund["applied_by"] == "alice"
        assert order.refund["applied_at"]
        assert alerted == 0
        # level-based email row for the transition (WARNING)
        rows = session.exec(select(NotificationEmailLog)).all()
        assert len(rows) == 1
        assert rows[0].to_status == "refunded"
        assert rows[0].level == "warning"
        assert rows[0].category is None
        delay.assert_called_once()
        # audit trail on the order logs
        assert any(e.get("action") == "order_refunded" for e in order.logs)

    @pytest.mark.parametrize("status", [
        OrderStatus.SHIPPED,
        OrderStatus.RETURNING,
        OrderStatus.RETURN_COMPLETED,
    ])
    def test_every_refundable_status_transitions(self, status):
        session, base = self._env(base_status=status)
        with patch.object(notifications_tasks.notify_order_status_email, "delay"):
            order, _ = order_service.refund_order(session, base)
        assert order.status == OrderStatus.REFUNDED

    @pytest.mark.parametrize("status", [
        OrderStatus.PROCESSING,
        OrderStatus.PRODUCED,
        OrderStatus.CANCELLED,
        OrderStatus.REFUNDED,  # terminal: cannot refund twice
    ])
    def test_non_refundable_status_rejected(self, status):
        session, base = self._env(base_status=status)
        with pytest.raises(OrderNotRefundableError):
            order_service.refund_order(session, base)
        assert base.status == status  # unchanged
        assert any(
            e.get("action") == "refund_rejected" for e in base.logs
        )

    def test_active_parallel_cards_alerted(self):
        session, base = self._env(parallel_statuses=[
            OrderStatus.PROCESSING,   # active -> alerted
            OrderStatus.PRODUCED,     # active -> alerted
            OrderStatus.CANCELLED,    # excluded by the lookup
            OrderStatus.ERRORED,      # excluded by the lookup
        ])
        session.add(_order(
            order_id="pc-inactive", source_order_id=f"{BASE_SOURCE_ORDER_ID}-9_S109",
            status=OrderStatus.PROCESSING, order_type=OrderType.PARALLEL_CARD,
            active=False,
        ))
        session.commit()
        with patch.object(notifications_tasks.notify_order_status_email, "delay") as delay:
            order, alerted = order_service.refund_order(session, base)
        assert alerted == 2
        alert_rows = session.exec(
            select(NotificationEmailLog).where(
                NotificationEmailLog.category == RETURN_REWORK_CATEGORY
            )
        ).all()
        assert {r.order_id for r in alert_rows} == {"pc-1", "pc-2"}
        assert all(r.to_status == "refunded" for r in alert_rows)
        assert delay.call_count == 3  # 1 level row + 2 alert rows
        # the ACTIVE parallel cards themselves are NOT cancelled — whether
        # to stop the shipment stays a human decision
        for order_id in ("pc-1", "pc-2"):
            card = session.exec(select(Order).where(Order.order_id == order_id)).one()
            assert card.status != OrderStatus.CANCELLED

    def test_alert_failure_never_rolls_back_the_refund(self):
        session, base = self._env(parallel_statuses=[OrderStatus.PROCESSING])
        with patch.object(notifications_tasks.notify_order_status_email, "delay"), \
             patch("app.services.order.enqueue_parallel_card_refund_email",
                   side_effect=RuntimeError("broker down")) as alert_mock, \
             patch("app.services.order._capture_return_alert"):
            order, alerted = order_service.refund_order(session, base)
        alert_mock.assert_called_once()
        assert order.status == OrderStatus.REFUNDED
        assert alerted == 0


# ---------------------------------------------------------------------------
# enqueue_parallel_card_refund_email
# ---------------------------------------------------------------------------

class TestEnqueueParallelCardRefundEmail:
    def test_creates_alert_row_on_the_parallel_card(self):
        session = _sqlite_session()
        base = _order(
            order_id="base-1", source_order_id=BASE_SOURCE_ORDER_ID,
            status=OrderStatus.REFUNDED,
        )
        parallel = _order(
            order_id="pc-1", source_order_id=f"{BASE_SOURCE_ORDER_ID}-1_S101",
            status=OrderStatus.PROCESSING, order_type=OrderType.PARALLEL_CARD,
        )
        session.add(base)
        session.add(parallel)
        session.commit()

        with patch.object(notifications_tasks.notify_order_status_email, "delay") as delay:
            log_id = enqueue_parallel_card_refund_email(session, parallel, base)

        assert log_id is not None
        log = session.get(NotificationEmailLog, log_id)
        assert log.order_id == "pc-1"                      # the PARALLEL card
        assert log.source_order_id == parallel.source_order_id
        assert log.from_status == "processing"             # card's status at alert time
        assert log.to_status == "refunded"
        assert log.level == "warning"
        assert log.category == RETURN_REWORK_CATEGORY
        assert BASE_SOURCE_ORDER_ID in log.message
        assert "Topps Now" in log.message
        delay.assert_called_once_with(log_id=log.id)


# ---------------------------------------------------------------------------
# notify_order_status_email rendering of refund alert rows
# ---------------------------------------------------------------------------

class TestRefundAlertEmailRendering:
    @pytest.fixture(name="send_env")
    def send_env_fixture(self, monkeypatch):
        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        SQLModel.metadata.create_all(engine)
        monkeypatch.setattr(notifications_tasks, "engine", engine)
        monkeypatch.setattr(settings, "ADMIN_BASE_URL", "https://admin.example.com")
        sent, texts, htmls = [], [], []
        monkeypatch.setattr(
            notifications_tasks.email_service, "is_configured", lambda: True
        )
        monkeypatch.setattr(
            notifications_tasks.email_service, "send_email",
            lambda recipient, subject, html, text: (
                sent.append((recipient, subject)),
                texts.append(text),
                htmls.append(html),
                True,
            )[-1],
        )
        with Session(engine) as session:
            yield session, sent, texts, htmls
        SQLModel.metadata.drop_all(engine)

    def _alert_log(self, session, *, order_type=OrderType.PARALLEL_CARD):
        order = _order(
            order_id="pc-1", source_order_id=f"{BASE_SOURCE_ORDER_ID}-1_S101",
            status=OrderStatus.PROCESSING, order_type=order_type,
        )
        session.add(order)
        from app.models.client import Client
        session.add(Client(
            store_id=STORE_ID, name="Test Store", token="tok-1", secret="sec-1",
            notification_config={
                "return_rework": {"enabled": True, "emails": ["after@sales.com"]},
            },
        ))
        session.commit()
        log = NotificationEmailLog(
            order_id=order.order_id,
            source_order_id=order.source_order_id,
            store_id=order.store_id,
            from_status="processing",
            to_status="refunded",
            level="warning",
            category=RETURN_REWORK_CATEGORY,
            message="Base card order RF-100 has been refunded.",
            process_status="received",
        )
        session.add(log)
        session.commit()
        session.refresh(log)
        return log

    def test_refund_alert_renders_refund_prefix_reminder_and_button(self, send_env):
        session, sent, texts, htmls = send_env
        log = self._alert_log(session)

        assert notify_order_status_email(log_id=log.id) is True
        session.refresh(log)
        assert log.process_status.value == "processed"
        assert log.recipients == ["after@sales.com"]

        recipient, subject = sent[0]
        assert recipient == "after@sales.com"
        # dedicated wording naming the parallel card and its refunded parent
        assert subject == (
            "[REFUND] Parallel Card Order [RF-100-1_S101] "
            "Parent Order has been refunded."
        )

        text = texts[0]
        assert "REMINDER" in text
        assert "Topps Now" in text
        assert "Cancel Shipment" in text
        assert "https://admin.example.com/admin/orders/show/pc-1" in text
        # the alert row is metadata, not a transition of the parallel card
        # itself — no "Status Change" row in the details table
        assert "Status Change" not in text
        assert "processing -> refunded" not in text

        html = htmls[0]
        # red action button linking to the PARALLEL CARD's order page
        assert "Cancel Shipment" in html
        assert "background-color:#c10d0d" in html
        assert "https://admin.example.com/admin/orders/show/pc-1" in html
        # the same link must not be rendered twice (no View Details button)
        assert "View Details" not in html

    def test_non_parallel_card_refund_row_has_no_action_button(self, send_env):
        session, sent, texts, htmls = send_env
        log = self._alert_log(session, order_type=OrderType.BASE_CARD)

        assert notify_order_status_email(log_id=log.id) is True
        html = htmls[0]
        assert "Cancel Shipment" not in html
        # level email keeps the standard View Details button instead
        assert "View Details" in html
        # a real transition (e.g. the base card's own refund) keeps its
        # Status Change row
        assert "Status Change" in texts[0]


# ---------------------------------------------------------------------------
# POST /api/platform/orders/{order_id}/refund
# ---------------------------------------------------------------------------

@pytest.fixture(name="platform_client")
def platform_client_fixture(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    dispatched: list = []
    monkeypatch.setattr(
        notifications_tasks.notify_order_status_email, "delay",
        lambda **kw: dispatched.append(kw["log_id"]),
    )
    fake_editor = type("FakeEditor", (), {
        "id": 1, "username": "editor", "role": UserRole.EDITOR,
        "store_id": STORE_ID,
    })()
    with Session(engine) as session:
        app.dependency_overrides[get_session] = lambda: session
        app.dependency_overrides[require_editor_or_above] = lambda: fake_editor
        with patch("app.main.create_db_and_tables", lambda: None), TestClient(app) as client:
            yield client, session, dispatched
        app.dependency_overrides.clear()


REFUND_URL = "/api/platform/orders/{order_id}/refund"
CANCEL_URL = "/api/platform/orders/{order_id}/cancel"


class TestPlatformRefundAPI:
    def test_refund_shipped_order(self, platform_client):
        client, session, dispatched = platform_client
        base = _order(
            order_id="base-1", source_order_id=BASE_SOURCE_ORDER_ID,
            status=OrderStatus.SHIPPED,
        )
        session.add(base)
        session.commit()

        resp = client.post(REFUND_URL.format(order_id="base-1"), json={
            "refundData": {"amount": 99.0, "reason": "customer request"},
        })

        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert body["status"] == "refunded"
        assert body["refund"]["amount"] == 99.0
        assert body["refund"]["applied_by"] == "editor"
        assert body["parallelCardsAlerted"] == 0
        session.refresh(base)
        assert base.status == OrderStatus.REFUNDED
        assert dispatched  # level email dispatched

    def test_refund_accepts_flat_body_without_refund_data_wrapper(self, platform_client):
        """The platform frontend sends the refund details object directly
        as the body (isFullRefund / items / ...) instead of wrapping it in
        refundData — the extra fields must land in orders.refund."""
        client, session, dispatched = platform_client
        base = _order(
            order_id="base-flat", source_order_id="RF-500",
            status=OrderStatus.SHIPPED,
        )
        session.add(base)
        session.commit()

        resp = client.post(REFUND_URL.format(order_id="base-flat"), json={
            "isFullRefund": False,
            "items": [
                {"quantity": 1, "sku": 1, "sourceItemId": 1},
                {"quantity": 1, "sku": 2, "sourceItemId": 2},
            ],
        })

        assert resp.status_code == 200
        body = resp.json()
        assert body["refund"]["isFullRefund"] is False
        assert body["refund"]["items"] == [
            {"quantity": 1, "sku": 1, "sourceItemId": 1},
            {"quantity": 1, "sku": 2, "sourceItemId": 2},
        ]
        assert body["refund"]["applied_by"] == "editor"
        session.refresh(base)
        assert base.refund["isFullRefund"] is False
        assert len(base.refund["items"]) == 2

    def test_refund_rejects_wrong_status(self, platform_client):
        client, session, dispatched = platform_client
        base = _order(
            order_id="base-2", source_order_id="RF-200",
            status=OrderStatus.PROCESSING,
        )
        session.add(base)
        session.commit()

        resp = client.post(REFUND_URL.format(order_id="base-2"), json={})

        assert resp.status_code == 409
        assert "cannot refund" in resp.json()["detail"].lower()
        assert not dispatched

    def test_refund_rejects_already_refunded(self, platform_client):
        client, session, _ = platform_client
        base = _order(
            order_id="base-3", source_order_id="RF-300",
            status=OrderStatus.REFUNDED, active=True,
        )
        session.add(base)
        session.commit()

        resp = client.post(REFUND_URL.format(order_id="base-3"), json={})

        assert resp.status_code == 409

    def test_refund_404_unknown_order(self, platform_client):
        client, _, _ = platform_client
        resp = client.post(REFUND_URL.format(order_id="nope"), json={})
        assert resp.status_code == 404

    def test_refund_alerts_existing_parallel_cards(self, platform_client):
        client, session, dispatched = platform_client
        base = _order(
            order_id="base-4", source_order_id="RF-400",
            status=OrderStatus.RETURN_COMPLETED,
        )
        parallel = _order(
            order_id="pc-4", source_order_id="RF-400-1_S401",
            status=OrderStatus.PRODUCED, order_type=OrderType.PARALLEL_CARD,
        )
        session.add(base)
        session.add(parallel)
        session.commit()

        resp = client.post(REFUND_URL.format(order_id="base-4"), json={"refundData": {}})

        assert resp.status_code == 200
        assert resp.json()["parallelCardsAlerted"] == 1
        alert_rows = session.exec(
            select(NotificationEmailLog).where(
                NotificationEmailLog.category == RETURN_REWORK_CATEGORY
            )
        ).all()
        assert [r.order_id for r in alert_rows] == ["pc-4"]
        assert len(dispatched) == 2  # level row + alert row


# ---------------------------------------------------------------------------
# submit_order: parallel card arriving for an already-refunded base card
# ---------------------------------------------------------------------------

@pytest.fixture(name="submit_client")
def submit_client_fixture():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        app.dependency_overrides[get_session] = lambda: session
        app.dependency_overrides[verify_oneflow_auth] = lambda: None
        app.dependency_overrides[get_client_store_id] = lambda: None
        with patch("app.main.create_db_and_tables", lambda: None), TestClient(app) as client:
            yield client, session
        app.dependency_overrides.clear()


def _submit_payload(source_order_id):
    return {
        "destination": {"name": "qpmn"},
        "orderData": {
            "sourceOrderId": source_order_id,
            "items": [{"sku": "ANY"}],
        },
    }


class TestSubmitParallelCardForRefundedBase:
    def test_alert_email_sent_when_base_is_refunded(self, submit_client):
        client, session = submit_client
        base = _order(
            order_id="base-r", source_order_id=BASE_SOURCE_ORDER_ID,
            status=OrderStatus.REFUNDED,
        )
        session.add(base)
        session.commit()
        # Version 1: no version-chain gate (that check only applies to v >= 2).
        created = _order(
            order_id="pc-new", source_order_id=f"{BASE_SOURCE_ORDER_ID}-1_S101",
            status=OrderStatus.RECEIVED, order_type=OrderType.PARALLEL_CARD,
        )

        with patch.object(orders_api.order_service, "create_order", return_value=created), \
             patch.object(orders_api.oss_service, "upload_json_and_get_url",
                          return_value="https://oss/url"), \
             patch.object(orders_api, "enqueue_parallel_card_refund_email") as alert_mock:
            resp = client.post(
                "/api/order", json=_submit_payload(f"{BASE_SOURCE_ORDER_ID}-1_S101")
            )

        assert resp.status_code == 200
        alert_mock.assert_called_once()
        # enqueue_parallel_card_refund_email(session, parallel_card, base_order)
        _, parallel_arg, base_arg = alert_mock.call_args.args
        assert parallel_arg.order_id == "pc-new"
        assert base_arg.order_id == "base-r"

    def test_no_alert_when_base_not_refunded(self, submit_client):
        client, session = submit_client
        base = _order(
            order_id="base-ok", source_order_id=BASE_SOURCE_ORDER_ID,
            status=OrderStatus.PROCESSING,
        )
        session.add(base)
        session.commit()
        created = _order(
            order_id="pc-new2", source_order_id=f"{BASE_SOURCE_ORDER_ID}-1_S103",
            status=OrderStatus.RECEIVED, order_type=OrderType.PARALLEL_CARD,
        )

        with patch.object(orders_api.order_service, "create_order", return_value=created), \
             patch.object(orders_api.oss_service, "upload_json_and_get_url",
                          return_value="https://oss/url"), \
             patch.object(orders_api, "enqueue_parallel_card_refund_email") as alert_mock:
            resp = client.post(
                "/api/order", json=_submit_payload(f"{BASE_SOURCE_ORDER_ID}-1_S103")
            )

        assert resp.status_code == 200
        alert_mock.assert_not_called()

    def test_alert_failure_does_not_fail_the_submission(self, submit_client):
        client, session = submit_client
        base = _order(
            order_id="base-r2", source_order_id=BASE_SOURCE_ORDER_ID,
            status=OrderStatus.REFUNDED,
        )
        session.add(base)
        session.commit()
        created = _order(
            order_id="pc-new3", source_order_id=f"{BASE_SOURCE_ORDER_ID}-1_S104",
            status=OrderStatus.RECEIVED, order_type=OrderType.PARALLEL_CARD,
        )

        with patch.object(orders_api.order_service, "create_order", return_value=created), \
             patch.object(orders_api.oss_service, "upload_json_and_get_url",
                          return_value="https://oss/url"), \
             patch.object(orders_api, "enqueue_parallel_card_refund_email",
                          side_effect=RuntimeError("boom")):
            resp = client.post(
                "/api/order", json=_submit_payload(f"{BASE_SOURCE_ORDER_ID}-1_S104")
            )

        assert resp.status_code == 200


# ---------------------------------------------------------------------------
# POST /api/platform/orders/{order_id}/cancel
# ---------------------------------------------------------------------------

class TestPlatformCancelAPI:
    def test_cancel_confirmed_order(self, platform_client):
        client, session, dispatched = platform_client
        base = _order(
            order_id="pc-cancel", source_order_id=f"{BASE_SOURCE_ORDER_ID}-1_S101",
            status=OrderStatus.PROCESSING, order_type=OrderType.PARALLEL_CARD,
        )
        session.add(base)
        session.commit()

        with patch.object(order_service, "cancel_qpmn_order",
                          return_value={"success": True}) as qpmn_mock, \
             patch("app.services.order.notify_oms") as mock_oms, \
             patch("app.services.order.notify_vfs") as mock_vfs:
            mock_oms.delay = MagicMock()
            mock_vfs.delay = MagicMock()
            resp = client.post(CANCEL_URL.format(order_id="pc-cancel"))

        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert body["status"] == "cancelled"
        qpmn_mock.assert_called_once()
        session.refresh(base)
        assert base.status == OrderStatus.CANCELLED
        assert dispatched  # status-change email dispatched

    def test_cancel_rejects_non_cancellable_order(self, platform_client):
        client, session, _ = platform_client
        base = _order(
            order_id="pc-shipped", source_order_id=f"{BASE_SOURCE_ORDER_ID}-2_S102",
            status=OrderStatus.SHIPPED, order_type=OrderType.PARALLEL_CARD,
        )
        session.add(base)
        session.commit()

        resp = client.post(CANCEL_URL.format(order_id="pc-shipped"))

        assert resp.status_code == 409

    def test_cancel_404_unknown_order(self, platform_client):
        client, _, _ = platform_client
        resp = client.post(CANCEL_URL.format(order_id="nope"))
        assert resp.status_code == 404
