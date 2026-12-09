"""Unit tests for the return/rework notification type.

Covers the new "return_rework" email channel:
1. Category rule — which transitions belong to the type (rework order
   status changes, return requests/completions; nothing else).
2. Dual dispatch — enqueue_status_change_email creates a second,
   category-tagged NotificationEmailLog row next to the level-based one.
3. Task routing — notify_order_status_email resolves type-based rows from
   notification_config.return_rework (subject tagged [RETURN]/[REWORK])
   while level-based rows keep their existing behaviour.
4. Config schema — legacy 3-key notification_config parses with the new
   key disabled by default.
"""
import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.models.address import Address, AddressType
from app.models.client import Client
from app.models.notification import (
    NotificationEmailLog,
    NotificationLevel,
    RETURN_REWORK_CATEGORY,
    return_rework_notification_category,
)
from app.models.order import Order, OrderStatus, OrderType
from app.models.webhook_log import WebhookProcessStatus
from app.schemas.client import NotificationConfig
from app.services.order_notifications import (
    enqueue_status_change_email,
    resolve_notification_recipients,
)
from app.tasks import notifications as notifications_tasks
from app.tasks.notifications import notify_order_status_email


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

def _order(*, order_type=OrderType.BASE_CARD, store_id="store-1"):
    return Order(
        order_id=str(uuid.uuid4()),
        source_account="acct",
        source_order_id="SRC-1",
        order_data={"items": []},
        status=OrderStatus.PRODUCED,
        store_id=store_id,
        type=order_type,
        is_active=True,
    )


@pytest.fixture(name="svc_env")
def svc_env_fixture(monkeypatch):
    """In-memory engine + session with the email task dispatch captured."""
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
    with Session(engine) as session:
        yield session, dispatched
    SQLModel.metadata.drop_all(engine)


@pytest.fixture(name="send_env")
def send_env_fixture(monkeypatch):
    """Engine wired into the task module + email transport captured.

    notify_order_status_email opens its own Session(engine); pointing that
    module-level engine at the shared in-memory connection keeps rows
    created here visible to the task. SendGrid is stubbed; ``sent`` captures
    (recipient, subject) tuples, ``bodies`` the text bodies.
    """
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
        yield session, sent, bodies
    SQLModel.metadata.drop_all(engine)


def _add_client(session, store_id="store-1", notification_config=None):
    client = Client(
        name="Client A",
        store_id=store_id,
        token="tok-1",
        secret="sec-1",
        notification_config=notification_config,
    )
    session.add(client)
    session.commit()
    session.refresh(client)
    return client


# ---------------------------------------------------------------------------
# Category rule
# ---------------------------------------------------------------------------

class TestCategoryRule:
    def test_rework_order_any_status_matches(self):
        order = _order(order_type=OrderType.REWORK)
        for status in (
            OrderStatus.RECEIVED, OrderStatus.VALIDATED, OrderStatus.FAILED,
            OrderStatus.PRODUCED, OrderStatus.SHIPPED, OrderStatus.CANCELLED,
        ):
            assert return_rework_notification_category(order, status) == RETURN_REWORK_CATEGORY

    def test_return_transitions_match_any_order_type(self):
        for order_type in (OrderType.BASE_CARD, OrderType.PARALLEL_CARD):
            order = _order(order_type=order_type)
            assert return_rework_notification_category(order, OrderStatus.RETURNING) == RETURN_REWORK_CATEGORY
            assert return_rework_notification_category(order, OrderStatus.RETURN_COMPLETED) == RETURN_REWORK_CATEGORY

    def test_regular_transitions_do_not_match(self):
        order = _order()
        for status in (
            OrderStatus.RECEIVED, OrderStatus.VALIDATED, OrderStatus.PRODUCED,
            OrderStatus.SHIPPED, OrderStatus.FAILED, OrderStatus.CANCELLED,
        ):
            assert return_rework_notification_category(order, status) is None


# ---------------------------------------------------------------------------
# Dual dispatch
# ---------------------------------------------------------------------------

class TestEnqueueDualDispatch:
    def test_rework_transition_creates_level_and_category_rows(self, svc_env):
        session, dispatched = svc_env
        order = _order(order_type=OrderType.REWORK)
        log_id = enqueue_status_change_email(
            session, order, OrderStatus.RECEIVED, OrderStatus.VALIDATED,
            NotificationLevel.INFO, "Order data validated",
        )
        assert log_id is not None
        rows = session.exec(
            select(NotificationEmailLog).where(NotificationEmailLog.order_id == order.order_id)
        ).all()
        assert len(rows) == 2
        level_row = next(r for r in rows if r.category is None)
        category_row = next(r for r in rows if r.category == RETURN_REWORK_CATEGORY)
        # Both rows carry the same transition, only the routing key differs.
        for row in (level_row, category_row):
            assert row.to_status == "validated"
            assert row.level == "info"
            assert row.store_id == "store-1"
        # Both were dispatched.
        assert sorted(dispatched) == sorted([level_row.id, category_row.id])

    def test_return_transition_creates_level_and_category_rows(self, svc_env):
        session, dispatched = svc_env
        order = _order()
        enqueue_status_change_email(
            session, order, OrderStatus.SHIPPED, OrderStatus.RETURNING,
            NotificationLevel.WARNING, "Order return accepted",
        )
        rows = session.exec(
            select(NotificationEmailLog).where(NotificationEmailLog.order_id == order.order_id)
        ).all()
        assert len(rows) == 2
        assert any(r.category == RETURN_REWORK_CATEGORY for r in rows)

    def test_regular_transition_creates_single_level_row(self, svc_env):
        session, dispatched = svc_env
        order = _order()
        enqueue_status_change_email(
            session, order, OrderStatus.RECEIVED, OrderStatus.VALIDATED,
            NotificationLevel.INFO, "Order data validated",
        )
        rows = session.exec(
            select(NotificationEmailLog).where(NotificationEmailLog.order_id == order.order_id)
        ).all()
        assert len(rows) == 1
        assert rows[0].category is None
        assert len(dispatched) == 1

    def test_muted_statuses_dispatch_nothing_including_category(self, svc_env):
        session, dispatched = svc_env
        order = _order(order_type=OrderType.REWORK)
        result = enqueue_status_change_email(
            session, order, OrderStatus.RECEIVED, OrderStatus.PENDING,
            NotificationLevel.INFO, "publishing started",
        )
        assert result is None
        assert not dispatched
        rows = session.exec(select(NotificationEmailLog)).all()
        assert rows == []


# ---------------------------------------------------------------------------
# Task routing
# ---------------------------------------------------------------------------

def _add_email_log(session, order, *, to_status, level, category=None):
    log = NotificationEmailLog(
        order_id=order.order_id,
        source_order_id=order.source_order_id,
        store_id=order.store_id,
        to_status=to_status.value,
        level=level.value,
        category=category,
        message="test transition",
        process_status=WebhookProcessStatus.RECEIVED,
    )
    session.add(log)
    session.commit()
    session.refresh(log)
    return log


class TestTaskRouting:
    def test_category_row_routes_to_return_rework_recipients(self, send_env):
        session, sent, _ = send_env
        order = _order(order_type=OrderType.REWORK)
        _add_client(session, notification_config={
            "return_rework": {"enabled": True, "emails": ["rework@team.com"]},
            # level routing deliberately NOT enabled: proves the category
            # row resolves its own recipients.
        })
        log = _add_email_log(
            session, order, to_status=OrderStatus.FAILED,
            level=NotificationLevel.ERROR, category=RETURN_REWORK_CATEGORY,
        )

        assert notify_order_status_email(log_id=log.id) is True
        session.refresh(log)
        assert log.process_status == WebhookProcessStatus.PROCESSED
        assert log.recipients == ["rework@team.com"]
        assert len(sent) == 1
        recipient, subject = sent[0]
        assert recipient == "rework@team.com"
        assert subject.startswith("[REWORK]")
        assert "[ERROR]" in subject  # severity token kept

    def test_return_request_renders_detailed_email(self, send_env):
        session, sent, bodies = send_env
        order = _order()
        order.order_data = {
            "items": [
                {"sku": "SKU-A", "quantity": 5, "description": "Greeting card"},
                {"sku": "SKU-B", "quantity": 3, "description": "Postcard"},
            ],
        }
        session.add(order)
        session.commit()
        from app.services.order import order_service
        order_service.append_log(
            order, "order_return_requested", "Order return requested by OMS",
            extra={"return_request": {
                "reason": "Damaged on arrival",
                "isFullReturn": False,
                # OMS vocabulary: metadata sku (the item description) with a
                # trailing -QTY<n> suffix.
                "items": [{"sku": "Greeting card-QTY2", "quantity": 2}],
                "trackingNumber": "RT123456789",
                "carrierName": "FedEx",
            }},
        )
        session.add(order)
        session.add(Address(
            order_id=order.order_id,
            type=AddressType.DELIVERY,
            country="US", state="NY", city="New York",
            address1="1 Main St", postcode="10001",
            first_name="John", last_name="Doe", email="john@x.com",
        ))
        session.commit()
        _add_client(session, notification_config={
            "return_rework": {"enabled": True, "emails": ["returns@team.com"]},
        })
        log = _add_email_log(
            session, order, to_status=OrderStatus.RETURNING,
            level=NotificationLevel.WARNING, category=RETURN_REWORK_CATEGORY,
        )

        assert notify_order_status_email(log_id=log.id) is True
        session.refresh(log)
        assert log.process_status == WebhookProcessStatus.PROCESSED
        recipient, subject = sent[0]
        assert recipient == "returns@team.com"
        assert subject == "[RETURN] Return Request - Order SRC-1"
        body = bodies[0]
        # Full customer-service context, not a bare status-change notice.
        assert "Partial return" in body
        assert "Damaged on arrival" in body
        assert "RT123456789 / FedEx" in body
        # Partial return: the items section lists ONLY the returned lines,
        # matched in the OMS metadata-sku vocabulary (suffix stripped ->
        # description), enriched with the ordered quantity.
        assert "RETURNED ITEMS (PARTIAL RETURN)" in body
        assert "Greeting card" in body              # normalized match key
        # Returned magnitude matches the QPMN reason detail: the -QTY2
        # deck count times the requested quantity 2 -> 4 (of 5 ordered).
        assert "returning 4 of 5 ordered" in body
        assert "Postcard" not in body               # SKU-B is not being returned
        assert "1 Main St" in body                  # original delivery address
        assert "New York" in body

    def test_return_request_without_payload_falls_back(self, send_env):
        session, sent, bodies = send_env
        order = _order()
        session.add(order)
        session.commit()
        _add_client(session, notification_config={
            "return_rework": {"enabled": True, "emails": ["returns@team.com"]},
        })
        log = _add_email_log(
            session, order, to_status=OrderStatus.RETURNING,
            level=NotificationLevel.WARNING, category=RETURN_REWORK_CATEGORY,
        )

        assert notify_order_status_email(log_id=log.id) is True
        assert sent[0][1] == "[RETURN] Return Request - Order SRC-1"
        assert "Not provided" in bodies[0]    # reason/tracking fallbacks

    def test_return_completed_uses_detailed_template(self, send_env):
        session, sent, bodies = send_env
        order = _order()
        session.add(order)
        session.commit()
        _add_client(session, notification_config={
            "return_rework": {"enabled": True, "emails": ["returns@team.com"]},
        })
        log = _add_email_log(
            session, order, to_status=OrderStatus.RETURN_COMPLETED,
            level=NotificationLevel.INFO, category=RETURN_REWORK_CATEGORY,
        )

        assert notify_order_status_email(log_id=log.id) is True
        _, subject = sent[0]
        # Same detailed layout as the return request, completed wording.
        assert subject == "[RETURN] Return Completed - Order SRC-1"
        body = bodies[0]
        assert "Return completed for order SRC-1" in body
        assert "RETURN REQUEST" in body            # shared detailed sections
        assert "Dongguan" not in body              # handoff notice only on requests

    def test_rework_shipped_email_includes_shipments(self, send_env):
        from app.models.shipment import OrderShipment

        session, sent, bodies = send_env
        order = _order(order_type=OrderType.REWORK)
        session.add(order)
        session.commit()
        session.add(OrderShipment(
            order_id=order.order_id,
            store_order_id=order.store_order_id,
            qpmn_shipment_id="qpmn-ship-1",
            tracking_number="RT-777",
            tracking_url="https://track.example/RT-777",
            carrier="DHL",
            ship_date=datetime(2026, 12, 7, 2, 0, tzinfo=timezone.utc),
            items=[{"itemId": "SKU-A", "quantity": 2}],
        ))
        session.commit()
        _add_client(session, notification_config={
            "return_rework": {"enabled": True, "emails": ["rework@team.com"]},
            "info": {"enabled": True, "emails": ["ops@team.com"]},
        })
        category_log = _add_email_log(
            session, order, to_status=OrderStatus.SHIPPED,
            level=NotificationLevel.INFO, category=RETURN_REWORK_CATEGORY,
        )
        level_log = _add_email_log(
            session, order, to_status=OrderStatus.SHIPPED,
            level=NotificationLevel.INFO,
        )

        assert notify_order_status_email(log_id=category_log.id) is True
        assert notify_order_status_email(log_id=level_log.id) is True
        assert sent[0][1].startswith("[REWORK]")
        # The [REWORK] row carries the logistics details; the level row
        # keeps the generic status-change notice.
        assert "SHIPMENTS" in bodies[0]
        assert "Tracking: DHL / RT-777" in bodies[0]
        assert "SKU-A x2" in bodies[0]
        assert "2026-12-07 10:00" in bodies[0]  # ship date in Beijing time
        assert "SHIPMENTS" not in bodies[1]

    def test_category_row_unconfigured_is_skipped(self, send_env):
        session, sent, _ = send_env
        order = _order(order_type=OrderType.REWORK)
        _add_client(session, notification_config={
            "error": {"enabled": True, "emails": ["oncall@team.com"]},
        })
        log = _add_email_log(
            session, order, to_status=OrderStatus.FAILED,
            level=NotificationLevel.ERROR, category=RETURN_REWORK_CATEGORY,
        )

        assert notify_order_status_email(log_id=log.id) is True
        session.refresh(log)
        # No return_rework recipients -> skipped, and the error-level
        # recipients must NOT receive the type-based row.
        assert log.process_status == WebhookProcessStatus.SKIPPED
        assert "return_rework" in (log.details or "")
        assert sent == []

    def test_level_row_behaviour_unchanged(self, send_env):
        session, sent, _ = send_env
        order = _order()
        _add_client(session, notification_config={
            "info": {"enabled": True, "emails": ["ops@team.com"]},
        })
        log = _add_email_log(
            session, order, to_status=OrderStatus.VALIDATED,
            level=NotificationLevel.INFO,  # category stays None
        )

        assert notify_order_status_email(log_id=log.id) is True
        session.refresh(log)
        assert log.process_status == WebhookProcessStatus.PROCESSED
        recipient, subject = sent[0]
        assert recipient == "ops@team.com"
        assert subject.startswith("[INFO]")
        assert not subject.startswith("[REWORK]") and not subject.startswith("[RETURN]")


# ---------------------------------------------------------------------------
# Recipient resolution + config schema
# ---------------------------------------------------------------------------

class TestReturnRequestTemplate:
    def test_partial_return_lists_only_returned_items(self):
        from app.services.email_templates import render_return_request_email
        subject, text, html = render_return_request_email(
            source_order_id="SRC-1",
            store_order_id="qpmn-1",
            store_name="Store A",
            order_items=[
                {"sku": "SKU-A", "quantity": 2, "description": "Card"},
                {"sku": "SKU-B", "quantity": 7, "description": "Poster"},
            ],
            return_request={
                "reason": "Damaged",
                "isFullReturn": False,
                # OMS vocabulary: metadata sku (description) + -QTY suffix.
                "items": [{"sku": "Card-QTY1", "quantity": 1}],
                "trackingNumber": "RT1",
                "carrierName": "UPS",
                "trackingUrl": "https://track.example/RT1",
            },
            delivery_address={
                "name": "John Doe", "address1": "1 Main St", "city": "New York",
                "state": "NY", "country": "US", "postcode": "10001",
            },
            order_status="returning",
            occurred_at="2026-12-07T00:00:00+00:00",
            view_url="https://admin.example/orders/1",
            subject_prefix="[RETURN] ",
        )
        assert subject == "[RETURN] Return Request - Order SRC-1"
        assert "Partial return" in text and "Damaged" in text
        assert "RT1 / UPS" in text
        # Partial: only the OMS-returned line, with matched description and
        # the ordered quantity for context.
        assert "RETURNED ITEMS (PARTIAL RETURN)" in text
        assert "returning 1 of 2 ordered" in text
        assert "Card" in text
        assert "Poster" not in text      # SKU-B not part of the return
        assert "Full return" not in text
        assert "Damaged" in html and "https://track.example/RT1" in html
        assert "Returned Items (Partial Return)" in html
        assert "View Order Details" in html

    def test_completed_email_items_use_returned_tense_and_multiplied_qty(self):
        from app.services.email_templates import render_return_request_email
        subject, text, html = render_return_request_email(
            source_order_id="SRC-1",
            store_order_id="qpmn-1",
            store_name="Store A",
            order_items=[{"sku": "S-INTERNAL-1", "quantity": 5, "description": "Hero Card"}],
            return_request={
                "reason": "Damaged", "isFullReturn": False,
                "items": [{"sku": "Hero Card-QTY2", "quantity": 2}],
            },
            delivery_address=None,
            completed=True,
        )
        assert subject == "Return Completed - Order SRC-1"
        # Same multiplied magnitude as the request email (-QTY2 x 2 = 4),
        # reported in past tense on the completed notice.
        assert "RETURNED ITEMS (PARTIAL RETURN)" in text
        assert "returned 4 of 5 ordered" in text
        assert "returning" not in text
        assert "Hero Card (returned 4 of 5 ordered)" in html
        assert "returning" not in html
        # No logistics handoff notice on completions.
        assert "Dongguan" not in text and "Dongguan" not in html

    def test_partial_return_falls_back_to_sku_without_description(self):
        from app.services.email_templates import render_return_request_email
        subject, text, _ = render_return_request_email(
            source_order_id="SRC-9", store_order_id="", store_name="",
            order_items=[{"sku": "RAW-SKU", "quantity": 3}],  # no description
            return_request={
                "reason": "Damaged",
                "isFullReturn": False,
                # -QTY2 deck count x requested quantity 1 -> 2 returned.
                "items": [{"sku": "RAW-SKU-QTY2", "quantity": 1}],
            },
            delivery_address=None,
        )
        assert "RETURNED ITEMS (PARTIAL RETURN)" in text
        assert "RAW-SKU" in text          # normalized key (suffix stripped)
        assert "returning 2 of 3 ordered" in text

    def test_full_return_lists_whole_order(self):
        from app.services.email_templates import render_return_request_email
        subject, text, html = render_return_request_email(
            source_order_id="SRC-1",
            store_order_id="qpmn-1",
            store_name="Store A",
            order_items=[
                {"sku": "SKU-A", "quantity": 2, "description": "Card"},
                {"sku": "SKU-B", "quantity": 7, "description": "Poster"},
            ],
            return_request={
                "reason": "Wrong address",
                "isFullReturn": True,
            },
            delivery_address=None,
        )
        assert "Full return" in text
        assert "ORDER ITEMS (FULL RETURN)" in text
        assert "qty 2" in text and "qty 7" in text
        assert "Card" in text and "Poster" in text
        assert "Order Items (Full Return)" in html

    def test_full_return_defaults_and_missing_values(self):
        from app.services.email_templates import render_return_request_email
        subject, text, _ = render_return_request_email(
            source_order_id="SRC-2", store_order_id="", store_name="",
            order_items=[], return_request=None, delivery_address=None,
        )
        assert subject == "Return Request - Order SRC-2"
        assert "Full return" in text  # isFullReturn defaults to true
        assert "Not provided" in text
        assert "RETURN REQUEST" in text
        assert "ORDER ITEMS (FULL RETURN)" in text

    def test_values_are_escaped(self):
        from app.services.email_templates import render_return_request_email
        _, _, html = render_return_request_email(
            source_order_id="X", store_order_id="", store_name="",
            order_items=[{"sku": "SKU", "quantity": 1, "description": "<script>alert(1)</script>"}],
            return_request={"reason": "<img src=x>"},
            delivery_address=None,
        )
        assert "<script>" not in html
        assert "&lt;script&gt;" in html
        assert "<img src=x>" not in html


class TestResolveRecipients:
    def test_accepts_level_enum_and_category_string(self):
        config = {
            "error": {"enabled": True, "emails": ["a@x.com"]},
            "return_rework": {"enabled": True, "emails": ["b@x.com"]},
        }
        assert resolve_notification_recipients(config, NotificationLevel.ERROR) == ["a@x.com"]
        assert resolve_notification_recipients(config, RETURN_REWORK_CATEGORY) == ["b@x.com"]

    def test_disabled_or_missing_key_yields_no_recipients(self):
        assert resolve_notification_recipients({"return_rework": {"enabled": False, "emails": ["b@x.com"]}}, RETURN_REWORK_CATEGORY) == []
        assert resolve_notification_recipients({}, RETURN_REWORK_CATEGORY) == []
        assert resolve_notification_recipients(None, RETURN_REWORK_CATEGORY) == []


class TestConfigSchema:
    def test_legacy_config_parses_with_type_disabled(self):
        config = NotificationConfig.model_validate({
            "info": {"enabled": True, "emails": ["a@x.com"]},
            "warning": {"enabled": False, "emails": []},
            "error": {"enabled": True, "emails": ["oncall@x.com"]},
        })
        assert config.return_rework.enabled is False
        assert config.return_rework.emails == []

    def test_config_roundtrips_new_key(self):
        config = NotificationConfig.model_validate({
            "return_rework": {"enabled": True, "emails": ["team@x.com"]},
        })
        dumped = config.model_dump()
        assert dumped["return_rework"] == {"enabled": True, "emails": ["team@x.com"]}
        assert resolve_notification_recipients(dumped, RETURN_REWORK_CATEGORY) == ["team@x.com"]
