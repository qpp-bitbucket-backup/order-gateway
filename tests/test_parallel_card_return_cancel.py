"""When a base card receives a return request — full OR partial — every
active parallel card of that base card is cancelled
(``OrderService.cancel_parallel_cards_of_base``, triggered from
``return_order`` and re-triggered by the OMS return endpoint's idempotent
branch), and the same cascade runs after the OMS/VFS cancel APIs confirm a
base card's cancellation (``trigger="cancel"``).

Rules under test:
* cancellable cards go through the QPMN order-cancel / shipment-cancel API
  (NOT ``cancel_order`` — no VFS/OMS postback, no level-based email);
* the only notification is a ``return_rework``-category email row;
* cards past shipping (SHIPPED / RETURNING / RETURN_COMPLETED) are skipped
  with a Sentry alert for manual handling;
* per-card failures never break the base card's return flow.
"""
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.api.oms import order_service as oms_api_order_service
from app.core.auth_oms import verify_oms_auth
from app.core.database import get_session
from app.main import app
from app.models.client import Client
from app.models.notification import (
    NotificationEmailLog,
    NotificationLevel,
    RETURN_REWORK_CATEGORY,
)
from app.models.order import Order, OrderStatus, OrderType
from app.models.webhook_log import WebhookDirection, WebhookLog, WebhookProcessStatus
from app.services.order import order_service
from app.services.order_notifications import enqueue_return_rework_category_email

BASE_SOURCE_ORDER_ID = "TI-98-006"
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
    order_type=OrderType.PARALLEL_CARD,
    store_id=STORE_ID,
    active=True,
    store_order_id=None,
    store_order_item_ids=None,
    created_at=None,
):
    order = Order(
        order_id=order_id,
        source_account="acct",
        source_order_id=source_order_id,
        status=status,
        store_id=store_id,
        store_order_id=store_order_id,
        store_order_item_ids=store_order_item_ids,
        type=order_type,
        is_active=active,
    )
    if created_at is not None:
        order.created_at = created_at
    return order


# ---------------------------------------------------------------------------
# find_parallel_cards_for_base
# ---------------------------------------------------------------------------

class TestFindParallelCardsForBase:
    def _session_with(self, *orders):
        session = _sqlite_session()
        for order in orders:
            session.add(order)
        session.commit()
        return session

    def test_finds_active_parallel_cards_of_base(self):
        session = self._session_with(
            _order(order_id="pc-1", source_order_id="TI-98-006-1_S100", status=OrderStatus.PROCESSING),
            _order(order_id="pc-2", source_order_id="TI-98-006_2_S101", status=OrderStatus.PRODUCED),
            # Same prefix, different base family — must NOT match.
            _order(order_id="pc-x", source_order_id="TI-98-0060-1_S102", status=OrderStatus.PROCESSING),
        )
        found = order_service.find_parallel_cards_for_base(session, BASE_SOURCE_ORDER_ID)
        assert {o.order_id for o in found} == {"pc-1", "pc-2"}

    def test_cancelled_errored_and_inactive_excluded(self):
        session = self._session_with(
            _order(order_id="pc-c", source_order_id="TI-98-006-1_S100", status=OrderStatus.CANCELLED),
            _order(order_id="pc-e", source_order_id="TI-98-006-2_S101", status=OrderStatus.ERRORED),
            _order(order_id="pc-d", source_order_id="TI-98-006-3_S102", status=OrderStatus.PENDING, active=False),
            _order(order_id="pc-ok", source_order_id="TI-98-006-4_S103", status=OrderStatus.PENDING),
        )
        found = order_service.find_parallel_cards_for_base(session, BASE_SOURCE_ORDER_ID)
        assert {o.order_id for o in found} == {"pc-ok"}

    def test_non_parallel_card_types_excluded(self):
        session = self._session_with(
            # A base card of another family sharing the prefix.
            _order(order_id="base-2", source_order_id="TI-98-0060", status=OrderStatus.SHIPPED, order_type=OrderType.BASE_CARD),
        )
        found = order_service.find_parallel_cards_for_base(session, BASE_SOURCE_ORDER_ID)
        assert found == []

    def test_store_id_scopes_the_lookup(self):
        session = self._session_with(
            _order(order_id="pc-a", source_order_id="TI-98-006-1_S100", status=OrderStatus.PENDING, store_id="store-1"),
            _order(order_id="pc-b", source_order_id="TI-98-006-2_S101", status=OrderStatus.PENDING, store_id="store-2"),
        )
        found = order_service.find_parallel_cards_for_base(session, BASE_SOURCE_ORDER_ID, store_id="store-1")
        assert {o.order_id for o in found} == {"pc-a"}


class TestFindParallelCardParent:
    """The parent lookup keys status/address/barcode decisions on the base
    card, so it must see the CURRENT one: soft-deleted rows are invisible,
    and in a design-change family the live version wins over the cancelled
    predecessors (all-cancelled falls back to the newest cancelled row so
    the TI-97 push-then-auto-cancel flow still detects the family)."""

    def _parent_of(self, session, parallel_id="TI-98-006-1_S100"):
        return order_service.find_parallel_card_parent(session, parallel_id)

    def test_single_base_found(self):
        session = _sqlite_session()
        session.add(_order(
            order_id="base-1", source_order_id=BASE_SOURCE_ORDER_ID,
            status=OrderStatus.PRODUCED, order_type=OrderType.BASE_CARD,
        ))
        session.commit()
        assert self._parent_of(session).order_id == "base-1"

    def test_live_version_wins_over_cancelled_predecessor(self):
        session = _sqlite_session()
        session.add(_order(
            order_id="base-old", source_order_id=BASE_SOURCE_ORDER_ID,
            status=OrderStatus.CANCELLED, order_type=OrderType.BASE_CARD,
            created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        ))
        session.add(_order(
            order_id="base-new", source_order_id=BASE_SOURCE_ORDER_ID,
            status=OrderStatus.PROCESSING, order_type=OrderType.BASE_CARD,
            created_at=datetime(2026, 12, 10, tzinfo=timezone.utc),
        ))
        session.commit()
        assert self._parent_of(session).order_id == "base-new"

    def test_falls_back_to_latest_cancelled_when_all_cancelled(self):
        session = _sqlite_session()
        session.add(_order(
            order_id="base-c1", source_order_id=BASE_SOURCE_ORDER_ID,
            status=OrderStatus.CANCELLED, order_type=OrderType.BASE_CARD,
            created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        ))
        session.add(_order(
            order_id="base-c2", source_order_id=BASE_SOURCE_ORDER_ID,
            status=OrderStatus.CANCELLED, order_type=OrderType.BASE_CARD,
            created_at=datetime(2026, 12, 10, tzinfo=timezone.utc),
        ))
        session.commit()
        assert self._parent_of(session).order_id == "base-c2"

    def test_soft_deleted_rows_are_invisible(self):
        session = _sqlite_session()
        session.add(_order(
            order_id="base-dead", source_order_id=BASE_SOURCE_ORDER_ID,
            status=OrderStatus.CANCELLED, order_type=OrderType.BASE_CARD,
            active=False,
        ))
        session.commit()
        assert self._parent_of(session) is None

    def test_store_id_scopes_the_parent_lookup(self):
        session = _sqlite_session()
        session.add(_order(
            order_id="base-s1", source_order_id=BASE_SOURCE_ORDER_ID,
            status=OrderStatus.PRODUCED, order_type=OrderType.BASE_CARD,
            store_id="store-1",
        ))
        session.add(_order(
            order_id="base-s2", source_order_id=BASE_SOURCE_ORDER_ID,
            status=OrderStatus.PRODUCED, order_type=OrderType.BASE_CARD,
            store_id="store-2",
        ))
        session.commit()
        parent = order_service.find_parallel_card_parent(
            session, "TI-98-006-1_S100", store_id="store-2",
        )
        assert parent.order_id == "base-s2"


# ---------------------------------------------------------------------------
# cancel_parallel_cards_of_base
# ---------------------------------------------------------------------------

class TestCancelParallelCardsForReturn:
    def _cancel_env(self):
        """Session with a shipped base card + one parallel card; QPMN cancel
        and the email task dispatch patched in each test; alerts captured."""
        session = _sqlite_session()
        base = _order(
            order_id="base-1", source_order_id=BASE_SOURCE_ORDER_ID,
            status=OrderStatus.SHIPPED, order_type=OrderType.BASE_CARD,
            store_order_id="qpmn-base",
        )
        parallel = _order(
            order_id="pc-1", source_order_id=f"{BASE_SOURCE_ORDER_ID}-1_S100",
            status=OrderStatus.PROCESSING, store_order_id="qpmn-pc-1",
        )
        session.add(base)
        session.add(parallel)
        session.commit()
        return session, base, parallel

    def test_cancellable_card_cancelled_with_return_rework_email_only(self):
        session, base, parallel = self._cancel_env()
        with patch.object(order_service, "cancel_qpmn_order", return_value={"success": True}) as mock_qpmn, \
             patch("app.services.order._capture_return_alert") as mock_alert, \
             patch("app.services.order.notify_oms") as mock_oms, \
             patch("app.services.order.notify_vfs") as mock_vfs, \
             patch("app.tasks.notifications.notify_order_status_email") as mock_email:
            mock_oms.delay = MagicMock()
            mock_vfs.delay = MagicMock()
            cancelled = order_service.cancel_parallel_cards_of_base(session, base)

        mock_qpmn.assert_called_once()
        assert [o.order_id for o in cancelled] == ["pc-1"]
        session.refresh(parallel)
        assert parallel.status == OrderStatus.CANCELLED
        actions = [entry["action"] for entry in (parallel.logs or [])]
        assert "parallel_card_cancelled_for_return" in actions

        # No VFS/OMS postback for the parallel card.
        outbound = session.exec(
            select(WebhookLog).where(
                WebhookLog.direction == WebhookDirection.OUTBOUND,
                WebhookLog.order_id == "pc-1",
            )
        ).all()
        assert outbound == []
        mock_oms.delay.assert_not_called()
        mock_vfs.delay.assert_not_called()

        # Only the return_rework category email row — no level-based row.
        email_rows = session.exec(
            select(NotificationEmailLog).where(NotificationEmailLog.order_id == "pc-1")
        ).all()
        assert len(email_rows) == 1
        row = email_rows[0]
        assert row.category == RETURN_REWORK_CATEGORY
        assert row.to_status == OrderStatus.CANCELLED.value
        assert row.from_status == OrderStatus.PROCESSING.value
        mock_email.delay.assert_called_once_with(log_id=row.id)
        mock_alert.assert_not_called()

    def test_shipment_cancellable_status_uses_shipment_cancel_api(self):
        session, base, parallel = self._cancel_env()
        parallel.status = OrderStatus.PRODUCED
        session.add(parallel)
        session.commit()
        with patch.object(order_service, "cancel_qpmn_shipment", return_value={"success": True}) as mock_ship, \
             patch.object(order_service, "cancel_qpmn_order") as mock_order, \
             patch("app.services.order._capture_return_alert"), \
             patch("app.services.order.enqueue_return_rework_category_email"):
            order_service.cancel_parallel_cards_of_base(session, base)

        mock_ship.assert_called_once()
        mock_order.assert_not_called()
        session.refresh(parallel)
        assert parallel.status == OrderStatus.CANCELLED

    def test_shipped_card_skipped_with_alert(self):
        session, base, parallel = self._cancel_env()
        parallel.status = OrderStatus.SHIPPED
        session.add(parallel)
        session.commit()
        with patch.object(order_service, "cancel_qpmn_order") as mock_qpmn, \
             patch("app.services.order._capture_return_alert") as mock_alert, \
             patch("app.services.order.enqueue_return_rework_category_email") as mock_email:
            cancelled = order_service.cancel_parallel_cards_of_base(session, base)

        assert cancelled == []
        mock_qpmn.assert_not_called()
        mock_email.assert_not_called()
        session.refresh(parallel)
        assert parallel.status == OrderStatus.SHIPPED
        actions = [entry["action"] for entry in (parallel.logs or [])]
        assert "parallel_card_cancel_skipped" in actions
        mock_alert.assert_called_once()
        assert mock_alert.call_args.args[0] == "PARALLEL_CARD_SKIP_SHIPPED"

    def test_qpmn_failure_is_non_blocking(self):
        session, base, parallel = self._cancel_env()
        with patch.object(
            order_service, "cancel_qpmn_order",
            return_value={"success": False, "status_code": 500, "error": "boom"},
        ), \
             patch("app.services.order._capture_return_alert") as mock_alert, \
             patch("app.services.order.enqueue_return_rework_category_email") as mock_email:
            cancelled = order_service.cancel_parallel_cards_of_base(session, base)

        assert cancelled == []
        mock_email.assert_not_called()
        session.refresh(parallel)
        assert parallel.status == OrderStatus.PROCESSING
        actions = [entry["action"] for entry in (parallel.logs or [])]
        assert "parallel_card_cancel_failed" in actions
        mock_alert.assert_called_once()
        assert mock_alert.call_args.args[0] == "PARALLEL_CARD_CANCEL_FAILED"


# ---------------------------------------------------------------------------
# return_order triggers the parallel-card cancel
# ---------------------------------------------------------------------------

class TestReturnOrderTriggersParallelCancel:
    def _return_env(self):
        session = _sqlite_session()
        base = _order(
            order_id="base-r", source_order_id="RET-PC-1",
            status=OrderStatus.SHIPPED, order_type=OrderType.BASE_CARD,
            store_order_id="qpmn-base-r",
        )
        parallel = _order(
            order_id="pc-r", source_order_id="RET-PC-1-1_S200",
            status=OrderStatus.PRODUCED, store_order_id="qpmn-pc-r",
        )
        session.add(base)
        session.add(parallel)
        session.commit()
        return session, base, parallel

    @staticmethod
    def _run_return(session, base, payload):
        with patch("app.services.order.notify_oms") as svc_oms, \
             patch("app.services.order.notify_vfs") as svc_vfs, \
             patch("app.services.order.enqueue_status_change_email"), \
             patch("app.services.order.enqueue_return_rework_category_email"), \
             patch.object(
                 order_service, "return_qpmn_order",
                 return_value={"success": True, "status_code": 200, "data": {}},
             ), \
             patch.object(order_service, "cancel_qpmn_shipment", return_value={"success": True}):
            svc_oms.delay = MagicMock()
            svc_vfs.delay = MagicMock()
            return order_service.return_order(session, base, return_payload=payload)

    def test_full_return_cancels_parallel_card(self):
        session, base, parallel = self._return_env()
        result = self._run_return(session, base, {"reason": "damaged", "isFullReturn": True})

        assert result.status == OrderStatus.RETURNING
        session.refresh(parallel)
        assert parallel.status == OrderStatus.CANCELLED

    def test_partial_return_also_cancels_parallel_card(self):
        session, base, parallel = self._return_env()
        result = self._run_return(session, base, {
            "reason": "damaged", "isFullReturn": False,
            "items": [{"sku": "PC-123", "quantity": 1}],
        })

        assert result.status == OrderStatus.RETURNING
        session.refresh(parallel)
        assert parallel.status == OrderStatus.CANCELLED

    def test_parallel_cancel_failure_does_not_break_the_return(self):
        session, base, parallel = self._return_env()
        with patch("app.services.order.notify_oms") as svc_oms, \
             patch("app.services.order.notify_vfs") as svc_vfs, \
             patch("app.services.order.enqueue_status_change_email"), \
             patch("app.services.order.enqueue_return_rework_category_email"), \
             patch("app.services.order._capture_return_alert"), \
             patch.object(
                 order_service, "return_qpmn_order",
                 return_value={"success": True, "status_code": 200, "data": {}},
             ), \
             patch.object(
                 order_service, "cancel_qpmn_shipment",
                 return_value={"success": False, "status_code": 500, "error": "boom"},
             ):
            svc_oms.delay = MagicMock()
            svc_vfs.delay = MagicMock()
            result = order_service.return_order(
                session, base, return_payload={"reason": "damaged"},
            )

        # The base card's return succeeded regardless of the card failure.
        assert result.status == OrderStatus.RETURNING
        session.refresh(parallel)
        assert parallel.status == OrderStatus.PRODUCED


# ---------------------------------------------------------------------------
# OMS return endpoint: idempotent branch re-triggers the parallel cancel
# ---------------------------------------------------------------------------

@pytest.fixture(name="oms_client_session")
def oms_client_session_fixture():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        app.dependency_overrides[get_session] = lambda: session
        app.dependency_overrides[verify_oms_auth] = lambda: "test-oms-key"
        with patch("app.main.create_db_and_tables", lambda: None), TestClient(app) as client:
            yield client, session
        app.dependency_overrides.clear()


RETURN_BODY = {"reason": "damaged in transit", "trackingNumber": "1Z999", "carrierName": "FedEx"}


class TestOMSReturnIdempotentRetrigger:
    def _setup(self, session, base_status):
        base = _order(
            order_id="base-i", source_order_id="RET-IDEM-1",
            status=base_status, order_type=OrderType.BASE_CARD,
            store_order_id="qpmn-base-i",
        )
        parallel = _order(
            order_id="pc-i", source_order_id="RET-IDEM-1-1_S300",
            status=OrderStatus.PROCESSING, store_order_id="qpmn-pc-i",
        )
        session.add(base)
        session.add(parallel)
        session.commit()
        return base, parallel

    def test_returning_retry_cancels_uncancelled_parallel_card(self, oms_client_session):
        client, session = oms_client_session
        self._setup(session, OrderStatus.RETURNING)

        with patch.object(oms_api_order_service, "return_order") as return_mock, \
             patch.object(oms_api_order_service, "cancel_qpmn_order", return_value={"success": True}), \
             patch("app.services.order.enqueue_return_rework_category_email"), \
             patch("app.services.order._capture_return_alert"):
            resp = client.post("/api/oms/order/RET-IDEM-1/return", json=RETURN_BODY)

        assert resp.status_code == 200
        assert resp.json()["message"] == "Order return already requested"
        # The idempotent branch never re-runs the return itself…
        return_mock.assert_not_called()
        # …but the parallel card left uncancelled by the first attempt is
        # compensated now.
        parallel = session.exec(select(Order).where(Order.order_id == "pc-i")).first()
        assert parallel.status == OrderStatus.CANCELLED

    def test_returncompleted_retry_does_not_retrigger(self, oms_client_session):
        client, session = oms_client_session
        self._setup(session, OrderStatus.RETURN_COMPLETED)

        with patch.object(oms_api_order_service, "return_order") as return_mock, \
             patch.object(oms_api_order_service, "cancel_qpmn_order") as cancel_mock:
            resp = client.post("/api/oms/order/RET-IDEM-1/return", json=RETURN_BODY)

        assert resp.status_code == 200
        return_mock.assert_not_called()
        cancel_mock.assert_not_called()
        parallel = session.exec(select(Order).where(Order.order_id == "pc-i")).first()
        assert parallel.status == OrderStatus.PROCESSING


# ---------------------------------------------------------------------------
# The return_rework category email for parallel-card cancels
# ---------------------------------------------------------------------------

class TestEnqueueReturnReworkCategoryEmail:
    def test_creates_category_row_only_and_dispatches(self):
        session = _sqlite_session()
        order = _order(
            order_id="pc-mail", source_order_id="TI-98-006-1_S100",
            status=OrderStatus.CANCELLED,
        )
        session.add(order)
        session.commit()

        with patch("app.tasks.notifications.notify_order_status_email") as mock_email:
            log_id = enqueue_return_rework_category_email(
                session, order, OrderStatus.PROCESSING, OrderStatus.CANCELLED,
                NotificationLevel.INFO, "Parallel card cancelled: base return",
            )

        rows = session.exec(
            select(NotificationEmailLog).where(NotificationEmailLog.order_id == "pc-mail")
        ).all()
        assert len(rows) == 1
        assert rows[0].id == log_id
        assert rows[0].category == RETURN_REWORK_CATEGORY
        assert rows[0].to_status == OrderStatus.CANCELLED.value
        assert rows[0].from_status == OrderStatus.PROCESSING.value
        mock_email.delay.assert_called_once_with(log_id=log_id)

    def test_muted_status_returns_none(self):
        session = _sqlite_session()
        order = _order(
            order_id="pc-muted", source_order_id="TI-98-006-2_S101",
            status=OrderStatus.PENDING,
        )
        session.add(order)
        session.commit()

        with patch("app.tasks.notifications.notify_order_status_email") as mock_email:
            result = enqueue_return_rework_category_email(
                session, order, OrderStatus.RECEIVED, OrderStatus.PENDING,
                NotificationLevel.INFO, "muted",
            )

        assert result is None
        mock_email.delay.assert_not_called()
        rows = session.exec(
            select(NotificationEmailLog).where(NotificationEmailLog.order_id == "pc-muted")
        ).all()
        assert rows == []


# ---------------------------------------------------------------------------
# Subject prefix: [RETURN] for return-triggered parallel-card cancels,
# [REWORK] stays for rework-order cancels
# ---------------------------------------------------------------------------

class TestCancelCategoryEmailPrefix:
    @pytest.fixture(name="send_env")
    def send_env_fixture(self, monkeypatch):
        from app.tasks import notifications as notifications_tasks
        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        SQLModel.metadata.create_all(engine)
        monkeypatch.setattr(notifications_tasks, "engine", engine)
        sent: list = []
        bodies: list = []
        monkeypatch.setattr(notifications_tasks.email_service, "is_configured", lambda: True)
        monkeypatch.setattr(
            notifications_tasks.email_service, "send_email",
            lambda recipient, subject, html, text: (
                sent.append((recipient, subject)), bodies.append(text), True,
            )[-1],
        )
        with Session(engine) as session:
            session.add(Client(
                name="Client A", store_id=STORE_ID, token="tok-1", secret="sec-1",
                notification_config={
                    "return_rework": {"enabled": True, "emails": ["returns@team.com"]},
                },
            ))
            session.commit()
            yield session, sent, bodies
        SQLModel.metadata.drop_all(engine)

    @staticmethod
    def _add_email_log(session, order):
        log = NotificationEmailLog(
            order_id=order.order_id,
            source_order_id=order.source_order_id,
            store_id=order.store_id,
            from_status=OrderStatus.PROCESSING.value,
            to_status=OrderStatus.CANCELLED.value,
            level=NotificationLevel.INFO.value,
            category=RETURN_REWORK_CATEGORY,
            message="parallel card cancelled for base return",
            process_status=WebhookProcessStatus.RECEIVED,
        )
        session.add(log)
        session.add(order)
        session.commit()
        session.refresh(log)
        return log

    def test_parallel_card_cancel_email_gets_return_prefix(self, send_env):
        session, sent, bodies = send_env
        from app.tasks.notifications import notify_order_status_email
        order = _order(
            order_id="pc-pfx", source_order_id="TI-98-006-1_S100",
            status=OrderStatus.CANCELLED,
        )
        log = self._add_email_log(session, order)

        assert notify_order_status_email(log_id=log.id) is True
        assert len(sent) == 1
        recipient, subject = sent[0]
        assert recipient == "returns@team.com"
        assert subject.startswith("[RETURN]")
        assert "[INFO]" in subject
        # Body carries the cancel cause, the order and the transition.
        body = bodies[0]
        assert "Message: parallel card cancelled for base return" in body
        assert f"Source Order ID: {order.source_order_id}" in body
        assert "Status Change: processing -> cancelled" in body
        # ... and the Topps action reminder.
        assert "REMINDER: Please contact Topps customer service" in body
        assert "special card packages" in body

    def test_rework_order_cancel_email_keeps_rework_prefix(self, send_env):
        session, sent, bodies = send_env
        from app.tasks.notifications import notify_order_status_email
        order = _order(
            order_id="rw-pfx", source_order_id="RE-1-ROOT",
            status=OrderStatus.CANCELLED, order_type=OrderType.REWORK,
        )
        log = self._add_email_log(session, order)

        assert notify_order_status_email(log_id=log.id) is True
        _, subject = sent[0]
        assert subject.startswith("[REWORK]")
        # The Topps reminder is specific to parallel-card cancels.
        assert "REMINDER" not in bodies[0]


# ---------------------------------------------------------------------------
# Webhook: a parallel card created while its base card is already in the
# return flow (returning / returncompleted) is auto-cancelled once QPMN
# confirms receipt of the item (order_item_received) — the same pattern as
# the base-cancelled auto-cancel, extended to the return flow.
# ---------------------------------------------------------------------------

WEBHOOK_STORE_KEY = "test-store-key"
WEBHOOK_STORE_ID = "527017773"
WEBHOOK_ITEM_ID = "item-pc-w"


def _sign_webhook(body: bytes) -> str:
    import hashlib
    import hmac
    return hmac.new(WEBHOOK_STORE_KEY.encode("utf-8"), body, hashlib.sha256).hexdigest()


@pytest.fixture(name="webhook_client_session")
def webhook_client_session_fixture():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(Client(
            name="test-client", store_id=WEBHOOK_STORE_ID,
            store_key=WEBHOOK_STORE_KEY, token="t", secret="s",
        ))
        base = _order(
            order_id="base-w", source_order_id=BASE_SOURCE_ORDER_ID,
            status=OrderStatus.RETURNING, order_type=OrderType.BASE_CARD,
            store_id=WEBHOOK_STORE_ID, store_order_id="25899",
        )
        parallel = _order(
            order_id="pc-w", source_order_id=f"{BASE_SOURCE_ORDER_ID}-1_S100",
            status=OrderStatus.PROCESSING, store_id=WEBHOOK_STORE_ID,
            store_order_id="25900", store_order_item_ids=[WEBHOOK_ITEM_ID],
        )
        session.add(base)
        session.add(parallel)
        session.commit()

        app.dependency_overrides[get_session] = lambda: session
        # The webhook handler imports its own reference to the email
        # enqueue helper (app.api.webhooks.enqueue_status_change_email,
        # L701's transition notification) — patching only the
        # app.services.order copy leaves that route un-mocked, and the
        # real dispatch then tries to reach the broker (Connection refused
        # in CI where no RabbitMQ service runs). Patching the task object
        # itself is the safety net: every lazy import resolves through
        # app.tasks.notifications.
        with patch("app.main.create_db_and_tables", lambda: None), \
             patch.object(order_service, "query_qpmn_order", return_value={"success": False}), \
             patch("app.api.webhooks.notify_oms") as mock_oms, \
             patch("app.api.webhooks.notify_vfs") as mock_vfs, \
             patch("app.services.order.notify_oms") as mock_oms_internal, \
             patch("app.services.order.notify_vfs") as mock_vfs_internal, \
             patch("app.services.order.enqueue_status_change_email"), \
             patch("app.services.order.enqueue_return_rework_category_email"), \
             patch("app.api.webhooks.enqueue_status_change_email"), \
             patch("app.tasks.notifications.notify_order_status_email") as mock_email_task, \
             TestClient(app) as client:
            mock_oms.delay = MagicMock()
            mock_vfs.delay = MagicMock()
            mock_oms_internal.delay = MagicMock()
            mock_vfs_internal.delay = MagicMock()
            mock_email_task.delay = MagicMock()
            yield client, session
        app.dependency_overrides.clear()


def _post_order_item_received(client: TestClient, event_id: str = "evt-rw-1"):
    import json
    payload = {
        "id": WEBHOOK_ITEM_ID, "orderId": 25900,
        "status": "order_item_received",
    }
    body = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "x-qpmn-event-type": "order_item_received",
        "x-qpmn-event-id": event_id,
        "x-qpmn-hmac-sha256": _sign_webhook(body),
    }
    return client.post("/api/webhook/qpmn/order-status", content=body, headers=headers)


class TestWebhookAutoCancelForReturnFlow:
    def test_parallel_card_cancelled_when_base_returning(self, webhook_client_session):
        client, session = webhook_client_session

        with patch.object(order_service, "cancel_qpmn_order", return_value={"success": True}) as mock_qpmn:
            resp = _post_order_item_received(client)

        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert "return flow" in body["message"]
        mock_qpmn.assert_called_once()

        session.expire_all()
        parallel = session.exec(select(Order).where(Order.order_id == "pc-w")).first()
        assert parallel.status == OrderStatus.CANCELLED

    def test_parallel_card_cancelled_when_base_return_completed(self, webhook_client_session):
        client, session = webhook_client_session
        base = session.exec(select(Order).where(Order.order_id == "base-w")).first()
        base.status = OrderStatus.RETURN_COMPLETED
        session.add(base)
        session.commit()

        with patch.object(order_service, "cancel_qpmn_order", return_value={"success": True}):
            resp = _post_order_item_received(client, event_id="evt-rw-2")

        assert resp.status_code == 200
        assert "return flow" in resp.json()["message"]
        session.expire_all()
        parallel = session.exec(select(Order).where(Order.order_id == "pc-w")).first()
        assert parallel.status == OrderStatus.CANCELLED

    def test_parallel_card_not_cancelled_when_base_shipped(self, webhook_client_session):
        client, session = webhook_client_session
        base = session.exec(select(Order).where(Order.order_id == "base-w")).first()
        base.status = OrderStatus.SHIPPED
        session.add(base)
        session.commit()

        with patch.object(order_service, "cancel_qpmn_order") as mock_qpmn:
            resp = _post_order_item_received(client, event_id="evt-rw-3")

        assert resp.status_code == 200
        mock_qpmn.assert_not_called()
        session.expire_all()
        parallel = session.exec(select(Order).where(Order.order_id == "pc-w")).first()
        assert parallel.status == OrderStatus.PROCESSING

    def test_live_base_wins_over_cancelled_predecessor(self, webhook_client_session):
        """Design-change family: an old CANCELLED base row + the new live
        (PROCESSING) base. The auto-cancel must key on the CURRENT base —
        an indeterminate .first() previously risked matching the old
        cancelled row and killing the parallel card wrongly."""
        client, session = webhook_client_session
        base = session.exec(select(Order).where(Order.order_id == "base-w")).first()
        base.status = OrderStatus.PROCESSING
        base.created_at = datetime(2026, 12, 10, tzinfo=timezone.utc)
        session.add(base)
        session.add(_order(
            order_id="base-w-old", source_order_id=BASE_SOURCE_ORDER_ID,
            status=OrderStatus.CANCELLED, order_type=OrderType.BASE_CARD,
            store_id=WEBHOOK_STORE_ID,
            created_at=datetime(2026, 12, 1, tzinfo=timezone.utc),
        ))
        session.commit()

        with patch.object(order_service, "cancel_order") as mock_cancel, \
             patch.object(order_service, "cancel_qpmn_order") as mock_qpmn:
            resp = _post_order_item_received(client, event_id="evt-rw-5")

        assert resp.status_code == 200
        mock_cancel.assert_not_called()
        mock_qpmn.assert_not_called()
        session.expire_all()
        parallel = session.exec(select(Order).where(Order.order_id == "pc-w")).first()
        assert parallel.status == OrderStatus.PROCESSING

    def test_cancel_failure_falls_through_to_normal_handling(self, webhook_client_session):
        client, session = webhook_client_session

        with patch.object(
            order_service, "cancel_qpmn_order",
            return_value={"success": False, "status_code": 500, "error": "boom"},
        ), patch("app.services.order._capture_return_alert") as mock_alert:
            resp = _post_order_item_received(client, event_id="evt-rw-4")

        assert resp.status_code == 200
        assert resp.json()["success"] is True
        # The per-card failure was alerted (PARALLEL_CARD_CANCEL_FAILED).
        assert mock_alert.call_args.args[0] == "PARALLEL_CARD_CANCEL_FAILED"
        session.expire_all()
        parallel = session.exec(select(Order).where(Order.order_id == "pc-w")).first()
        assert parallel.status != OrderStatus.CANCELLED

    def test_qpmn_initiated_base_cancel_cascades_to_parallel_card(self, webhook_client_session):
        """QPMN itself cancels the base card (order_item_canceled with no
        prior local cancel) — the webhook transition path cascades to the
        base's parallel cards; the OMS/VFS-initiated echo takes the
        "already cancelled" short-circuit instead (endpoint cascaded)."""
        import json
        client, session = webhook_client_session
        base = session.exec(select(Order).where(Order.order_id == "base-w")).first()
        base.status = OrderStatus.PRODUCED
        base.store_order_item_ids = ["item-base-w"]
        session.add(base)
        session.commit()

        payload = {
            "id": "item-base-w", "orderId": 25899,
            "status": "order_item_canceled",
        }
        body = json.dumps(payload).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "x-qpmn-event-type": "order_item_canceled",
            "x-qpmn-event-id": "evt-base-cancel-1",
            "x-qpmn-hmac-sha256": _sign_webhook(body),
        }

        with patch.object(order_service, "cancel_qpmn_order", return_value={"success": True}) as mock_qpmn:
            resp = client.post(
                "/api/webhook/qpmn/order-status", content=body, headers=headers,
            )

        assert resp.status_code == 200
        assert "cancelled" in resp.json()["message"]
        mock_qpmn.assert_called_once()

        session.expire_all()
        base = session.exec(select(Order).where(Order.order_id == "base-w")).first()
        parallel = session.exec(select(Order).where(Order.order_id == "pc-w")).first()
        assert base.status == OrderStatus.CANCELLED
        assert parallel.status == OrderStatus.CANCELLED


# ---------------------------------------------------------------------------
# Base-card CANCEL cascade (trigger="cancel"): once QPMN confirms the base
# card's cancellation, its not-yet-shipped parallel cards are cancelled too
# (same rules as the return flow).
# ---------------------------------------------------------------------------

class TestCancelTriggerSemantics:
    def test_cancel_trigger_uses_dedicated_log_action(self):
        session = _sqlite_session()
        base = _order(
            order_id="base-cx", source_order_id=BASE_SOURCE_ORDER_ID,
            status=OrderStatus.CANCELLED, order_type=OrderType.BASE_CARD,
            store_order_id="qpmn-base-cx",
        )
        parallel = _order(
            order_id="pc-cx", source_order_id=f"{BASE_SOURCE_ORDER_ID}-1_S100",
            status=OrderStatus.PROCESSING, store_order_id="qpmn-pc-cx",
        )
        session.add(base)
        session.add(parallel)
        session.commit()

        with patch.object(order_service, "cancel_qpmn_order", return_value={"success": True}), \
             patch("app.services.order._capture_return_alert"), \
             patch("app.services.order.enqueue_return_rework_category_email") as mock_email:
            cancelled = order_service.cancel_parallel_cards_of_base(
                session, base, trigger="cancel",
            )

        assert [o.order_id for o in cancelled] == ["pc-cx"]
        session.refresh(parallel)
        assert parallel.status == OrderStatus.CANCELLED
        entries = [e for e in (parallel.logs or []) if e["action"] == "parallel_card_cancelled_for_base_cancel"]
        assert len(entries) == 1
        assert "was cancelled" in entries[0]["message"]
        mock_email.assert_called_once()
        # The email body carries the cancel cause.
        assert "was cancelled" in mock_email.call_args.args[5]

    def test_unknown_trigger_rejected(self):
        session = _sqlite_session()
        base = _order(
            order_id="base-bad", source_order_id=BASE_SOURCE_ORDER_ID,
            status=OrderStatus.CANCELLED, order_type=OrderType.BASE_CARD,
        )
        session.add(base)
        session.commit()

        with pytest.raises(ValueError, match="Unknown parallel-card cancel trigger"):
            order_service.cancel_parallel_cards_of_base(session, base, trigger="bogus")


class TestOMSCancelOrderCascadesToParallelCards:
    def _setup(self, session, parallel_status=OrderStatus.PROCESSING):
        base = _order(
            order_id="base-cc", source_order_id="CASC-1",
            status=OrderStatus.PENDING, order_type=OrderType.BASE_CARD,
            store_order_id="qpmn-base-cc",
        )
        parallel = _order(
            order_id="pc-cc", source_order_id="CASC-1-1_S400",
            status=parallel_status, store_order_id="qpmn-pc-cc",
        )
        session.add(base)
        session.add(parallel)
        session.commit()
        return base, parallel

    @staticmethod
    def _fake_cancel(session_arg, order, initiated_by=None):
        order.status = OrderStatus.CANCELLED
        return order

    def test_base_cancel_cascades_to_parallel_card(self, oms_client_session):
        client, session = oms_client_session
        self._setup(session)

        with patch.object(oms_api_order_service, "cancel_order", side_effect=self._fake_cancel), \
             patch.object(oms_api_order_service, "cancel_qpmn_order", return_value={"success": True}), \
             patch("app.services.order._capture_return_alert"), \
             patch("app.services.order.notify_oms"), \
             patch("app.services.order.notify_vfs"), \
             patch("app.services.order.enqueue_return_rework_category_email") as mock_email:
            resp = client.post("/api/oms/order/CASC-1/cancel", json={"reason": "customer request"})

        assert resp.status_code == 200
        assert resp.json()["success"] is True
        session.expire_all()
        base = session.exec(select(Order).where(Order.order_id == "base-cc")).first()
        parallel = session.exec(select(Order).where(Order.order_id == "pc-cc")).first()
        assert base.status == OrderStatus.CANCELLED
        assert parallel.status == OrderStatus.CANCELLED
        # Return-flow notification rules: return_rework email only, no
        # VFS/OMS postback for the parallel card.
        mock_email.assert_called_once()
        assert mock_email.call_args.args[2] is OrderStatus.PROCESSING
        outbound = session.exec(
            select(WebhookLog).where(
                WebhookLog.direction == WebhookDirection.OUTBOUND,
                WebhookLog.order_id == "pc-cc",
            )
        ).all()
        assert outbound == []

    def test_shipped_parallel_card_skipped_with_alert(self, oms_client_session):
        client, session = oms_client_session
        self._setup(session, parallel_status=OrderStatus.SHIPPED)

        with patch.object(oms_api_order_service, "cancel_order", side_effect=self._fake_cancel), \
             patch.object(oms_api_order_service, "cancel_qpmn_order") as mock_qpmn, \
             patch("app.services.order._capture_return_alert") as mock_alert, \
             patch("app.services.order.enqueue_return_rework_category_email") as mock_email:
            resp = client.post("/api/oms/order/CASC-1/cancel", json={"reason": "customer request"})

        assert resp.status_code == 200
        mock_qpmn.assert_not_called()
        mock_email.assert_not_called()
        assert mock_alert.call_args.args[0] == "PARALLEL_CARD_SKIP_SHIPPED"
        session.expire_all()
        base = session.exec(select(Order).where(Order.order_id == "base-cc")).first()
        parallel = session.exec(select(Order).where(Order.order_id == "pc-cc")).first()
        assert base.status == OrderStatus.CANCELLED
        assert parallel.status == OrderStatus.SHIPPED

    def test_non_base_card_cancel_does_not_cascade(self, oms_client_session):
        client, session = oms_client_session
        # A rework order sharing the id space with a parallel card family —
        # cancelling it must not touch the parallel card.
        rework = _order(
            order_id="rw-cc", source_order_id="CASC-2",
            status=OrderStatus.PENDING, order_type=OrderType.REWORK,
            store_order_id="qpmn-rw-cc",
        )
        parallel = _order(
            order_id="pc-rw", source_order_id="CASC-2-1_S500",
            status=OrderStatus.PROCESSING, store_order_id="qpmn-pc-rw",
        )
        session.add(rework)
        session.add(parallel)
        session.commit()

        with patch.object(oms_api_order_service, "cancel_order", side_effect=self._fake_cancel), \
             patch.object(oms_api_order_service, "cancel_qpmn_order") as mock_qpmn:
            resp = client.post("/api/oms/order/CASC-2/cancel", json={"reason": "redo"})

        assert resp.status_code == 200
        mock_qpmn.assert_not_called()
        session.expire_all()
        parallel = session.exec(select(Order).where(Order.order_id == "pc-rw")).first()
        assert parallel.status == OrderStatus.PROCESSING


@pytest.fixture(name="vfs_client_session")
def vfs_client_session_fixture():
    from app.core.auth_oneflow import get_client_store_id, verify_oneflow_auth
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


class TestVFSCancelOrderCascadesToParallelCards:
    def test_base_cancel_cascades_to_parallel_card(self, vfs_client_session):
        client, session = vfs_client_session
        base = _order(
            order_id="base-vc", source_order_id="VFS-CASC-1",
            status=OrderStatus.PENDING, order_type=OrderType.BASE_CARD,
            store_order_id="qpmn-base-vc",
        )
        base.order_data = {"sourceOrderId": "VFS-CASC-1"}
        parallel = _order(
            order_id="pc-vc", source_order_id="VFS-CASC-1-1_S600",
            status=OrderStatus.PROCESSING, store_order_id="qpmn-pc-vc",
        )
        session.add(base)
        session.add(parallel)
        session.commit()

        def _fake_cancel(session_arg, order, initiated_by=None):
            order.status = OrderStatus.CANCELLED
            return order

        with patch.object(order_service, "cancel_order", side_effect=_fake_cancel), \
             patch.object(order_service, "cancel_qpmn_order", return_value={"success": True}), \
             patch("app.services.order._capture_return_alert"), \
             patch("app.services.order.notify_oms"), \
             patch("app.services.order.notify_vfs"), \
             patch("app.services.order.enqueue_return_rework_category_email"):
            resp = client.put("/api/order/acct/VFS-CASC-1/cancel")

        assert resp.status_code == 200
        # SiteFlow-style cancel body (VfsOrderCancelByIdResponse): the
        # destination/orderData objects, no top-level success field.
        body = resp.json()
        assert body["destination"]["id"] == "base-vc"
        assert body["orderData"] == {"sourceOrderId": "VFS-CASC-1", "status": "cancelled"}
        session.expire_all()
        base = session.exec(select(Order).where(Order.order_id == "base-vc")).first()
        parallel = session.exec(select(Order).where(Order.order_id == "pc-vc")).first()
        assert base.status == OrderStatus.CANCELLED
        assert parallel.status == OrderStatus.CANCELLED
