"""Unit tests for pure helpers and status sets in app/services/order.py."""
from unittest.mock import patch

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.core.config import settings
from app.models.order import ORDER_STATE_TRANSITIONS, Order, OrderStatus, can_transition
from app.models.webhook_log import WebhookDirection, WebhookLog, WebhookProcessStatus
from app.services.order import (
    DELETABLE_STATUSES,
    NON_CANCELLABLE_STATUSES,
    REPUBLISHABLE_STATUSES,
    SHIPMENT_CANCELLABLE_STATUSES,
    UPDATABLE_STATUSES,
    OrderNotCancellableError,
    QPMNReturnError,
    _build_qpmn_return_payload,
    oms_notification_order_no,
    oms_order_no,
    order_service,
    parse_parallel_card_id,
)


class TestOmsOrderNo:
    """The OMS-facing order number: strip the VFS store prefix (everything
    through the LAST hyphen) and any parallel-card suffix — OMS only knows
    the bare, hyphen-free order number."""

    def test_strips_vfs_prefix(self):
        assert oms_order_no("CN-db98038c-UAT202612011140210001") == "UAT202612011140210001"

    def test_strips_prefix_and_parallel_suffix(self):
        assert oms_order_no("CN-db98038c-UAT202612011140210001-1_S1305593") == "UAT202612011140210001"

    def test_strips_through_last_hyphen_regardless_of_shape(self):
        # The confirmed rule is "strip through the LAST hyphen, always" —
        # multi-segment ids reduce to their final segment.
        assert oms_order_no("TEST-STAGE-AL-261103-091955") == "091955"
        assert oms_order_no("IVAN-TEST-0004_1_S10098923") == "0004"

    def test_hyphen_free_id_passes_through(self):
        assert oms_order_no("UAT202612011126220001") == "UAT202612011126220001"

    def test_none_and_empty_are_tolerated(self):
        assert oms_order_no(None) == ""
        assert oms_order_no("") == ""


class TestOmsNotificationOrderNo:
    """The OMS orderNo for STATUS notifications (API-002): the bare order
    number with a PARALLEL CARD's suffix kept — OMS tracks parallel-card
    statuses under the suffixed number, unlike address fetches which share
    the base's bare number (oms_order_no)."""

    def test_parallel_card_keeps_suffix(self):
        assert oms_notification_order_no(
            "CN-db98038c-UAT202612011140210001-2_S1305500"
        ) == "UAT202612011140210001-2_S1305500"

    def test_parallel_card_underscore_separator_kept(self):
        assert oms_notification_order_no(
            "CN-db98038c-UAT202612011140210001_3_S1305593"
        ) == "UAT202612011140210001_3_S1305593"

    def test_base_card_matches_oms_order_no(self):
        # Non-parallel ids behave exactly like oms_order_no.
        assert oms_notification_order_no(
            "CN-db98038c-UAT202612011140210001"
        ) == "UAT202612011140210001"
        assert oms_notification_order_no("UAT202612011126220001") == "UAT202612011126220001"

    def test_none_and_empty_are_tolerated(self):
        assert oms_notification_order_no(None) == ""
        assert oms_notification_order_no("") == ""


class TestParseParallelCardId:
    """Test parallel-card sourceOrderId parsing (``aaaaaaa[-_]b_Sccccc``)."""

    def test_dash_separator(self):
        assert parse_parallel_card_id("CN-TEST20260811-1_S1055552") == (
            "CN-TEST20260811",
            "1",
            "1055552",
        )

    def test_underscore_separator(self):
        assert parse_parallel_card_id("IVAN-TEST-0004_1_S10098923") == (
            "IVAN-TEST-0004",
            "1",
            "10098923",
        )

    def test_multi_digit_version(self):
        assert parse_parallel_card_id("base-12_S77") == ("base", "12", "77")

    def test_plain_order_id_is_not_parallel(self):
        assert parse_parallel_card_id("CN-TEST20260811") is None

    def test_missing_shipping_number_rejected(self):
        assert parse_parallel_card_id("base-1_S") is None

    def test_no_s_marker_rejected(self):
        assert parse_parallel_card_id("base-1X123") is None

    def test_no_version_digits_rejected(self):
        # "-v1_S123": the version part must be digits only.
        assert parse_parallel_card_id("base-v1_S123") is None


class TestStatusSets:
    """The API guard sets must match the lifecycle rules they enforce."""

    def test_updatable_statuses_pre_print_ready(self):
        # Orders may only be edited before QPMN accepts them for printing.
        assert UPDATABLE_STATUSES == {
            OrderStatus.RECEIVED,
            OrderStatus.PENDING,
            OrderStatus.VALIDATED,
            OrderStatus.COOLING_OFF,
            OrderStatus.PROCESSING,
            OrderStatus.FAILED,
            OrderStatus.ERRORED,
        }
        assert OrderStatus.PRINTREADY not in UPDATABLE_STATUSES
        assert OrderStatus.SHIPPED not in UPDATABLE_STATUSES

    def test_deletable_statuses_are_terminal_failures(self):
        assert DELETABLE_STATUSES == {OrderStatus.FAILED, OrderStatus.CANCELLED}

    def test_republishable_statuses(self):
        assert REPUBLISHABLE_STATUSES == {OrderStatus.RECEIVED, OrderStatus.FAILED}


class TestStateMachineConsistency:
    """can_transition must reflect ORDER_STATE_TRANSITIONS exactly."""

    def test_terminal_states_allow_nothing(self):
        # CANCELLED and REFUNDED are the true terminals. SHIPPED /
        # RETURNING / RETURN_COMPLETED are no longer — they may still flow
        # into the return path (RETURNING) or the refund path (REFUNDED).
        for terminal in (OrderStatus.CANCELLED, OrderStatus.REFUNDED):
            assert ORDER_STATE_TRANSITIONS[terminal] == []

    def test_shipped_flows_into_return_path(self):
        assert ORDER_STATE_TRANSITIONS[OrderStatus.SHIPPED] == [
            OrderStatus.RETURNING,
            OrderStatus.REFUNDED,
        ]
        assert ORDER_STATE_TRANSITIONS[OrderStatus.RETURNING] == [
            OrderStatus.RETURN_COMPLETED,
            OrderStatus.REFUNDED,
        ]
        assert ORDER_STATE_TRANSITIONS[OrderStatus.RETURN_COMPLETED] == [
            OrderStatus.REFUNDED,
        ]

    def test_can_transition_matches_table(self):
        for from_status, allowed in ORDER_STATE_TRANSITIONS.items():
            for to_status in OrderStatus:
                assert can_transition(from_status, to_status) == (to_status in allowed)

    def test_every_status_has_entry(self):
        assert set(ORDER_STATE_TRANSITIONS) == set(OrderStatus)


class TestShipmentCancellableStatuses:
    """TI-71/72: cancellation after 'reviewed' but before 'shipped' must
    route through QPMN's shipment-cancel API (§3.4), not the order-cancel
    API (§3.3, only valid before 'reviewed')."""

    def test_shipment_cancellable_statuses(self):
        assert SHIPMENT_CANCELLABLE_STATUSES == {
            OrderStatus.PRINTREADY,
            OrderStatus.PRINTED,
            OrderStatus.PRODUCED,
        }

    def test_non_cancellable_statuses_no_longer_include_shipment_range(self):
        assert NON_CANCELLABLE_STATUSES == {
            OrderStatus.SHIPPED,
            OrderStatus.CANCELLED,
            OrderStatus.RETURNING,
            OrderStatus.RETURN_COMPLETED,
            OrderStatus.REFUNDED,
        }
        assert SHIPMENT_CANCELLABLE_STATUSES.isdisjoint(NON_CANCELLABLE_STATUSES)

    def test_shipment_range_can_transition_to_cancelled(self):
        for status in SHIPMENT_CANCELLABLE_STATUSES:
            assert can_transition(status, OrderStatus.CANCELLED)

    @staticmethod
    def _sqlite_session():
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        SQLModel.metadata.create_all(engine)
        return Session(engine)

    @pytest.mark.parametrize("status", [OrderStatus.PRINTREADY, OrderStatus.PRINTED, OrderStatus.PRODUCED])
    def test_cancel_order_uses_shipment_cancel_api_in_shipment_range(self, status):
        session = self._sqlite_session()
        order = Order(order_id="o1", source_account="a", source_order_id="s1", status=status, store_id="store-1")
        session.add(order)
        session.commit()

        # CONTENT_CANCEL_NOTIFY defaults to true, so a confirmed cancel
        # dispatches notify_vfs/notify_oms — stub the tasks: CI pipelines
        # have no AMQP broker (kombu OperationalError otherwise).
        with patch.object(order_service, "cancel_qpmn_shipment", return_value={"success": True}) as mock_shipment, \
             patch.object(order_service, "cancel_qpmn_order") as mock_order, \
             patch("app.tasks.notifications.notify_order_status_email"), \
             patch("app.services.order.notify_vfs"), \
             patch("app.services.order.notify_oms"):
            order_service.cancel_order(session, order)

        mock_shipment.assert_called_once_with(order)
        mock_order.assert_not_called()
        assert order.status == OrderStatus.CANCELLED

    def test_cancel_order_uses_order_cancel_api_before_reviewed(self):
        session = self._sqlite_session()
        order = Order(order_id="o2", source_account="a", source_order_id="s2", status=OrderStatus.RECEIVED, store_id="store-1")
        session.add(order)
        session.commit()

        with patch.object(order_service, "cancel_qpmn_order", return_value={"success": True}) as mock_order, \
             patch.object(order_service, "cancel_qpmn_shipment") as mock_shipment, \
             patch("app.tasks.notifications.notify_order_status_email"), \
             patch("app.services.order.notify_vfs"), \
             patch("app.services.order.notify_oms"):
            order_service.cancel_order(session, order)

        mock_order.assert_called_once_with(order)
        mock_shipment.assert_not_called()
        assert order.status == OrderStatus.CANCELLED


class TestVfsCancelAfterReview:
    """Orders past QPMN review (SHIPMENT_CANCELLABLE_STATUSES:
    printready/printed/produced) are cancelled via the shipment-cancel API
    (§3.4) from BOTH the OMS and the VFS cancel entry points — TI-88's
    VFS-only restriction was lifted on request."""

    @staticmethod
    def _sqlite_session():
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        SQLModel.metadata.create_all(engine)
        return Session(engine)

    @pytest.mark.parametrize("status", [OrderStatus.PRINTREADY, OrderStatus.PRINTED, OrderStatus.PRODUCED])
    def test_vfs_initiated_cancel_uses_shipment_cancel_api(self, status):
        session = self._sqlite_session()
        order = Order(order_id="o3", source_account="a", source_order_id="s3", status=status, store_id="store-1")
        session.add(order)
        session.commit()

        with patch.object(order_service, "cancel_qpmn_shipment", return_value={"success": True}) as mock_shipment, \
             patch.object(order_service, "cancel_qpmn_order") as mock_order, \
             patch("app.tasks.notifications.notify_order_status_email"), \
             patch("app.services.order.notify_vfs"), \
             patch("app.services.order.notify_oms"):
            order_service.cancel_order(session, order, initiated_by="vfs")

        mock_shipment.assert_called_once_with(order)
        mock_order.assert_not_called()
        assert order.status == OrderStatus.CANCELLED

    def test_vfs_initiated_cancel_still_allowed_before_reviewed(self):
        session = self._sqlite_session()
        order = Order(order_id="o4", source_account="a", source_order_id="s4", status=OrderStatus.PROCESSING, store_id="store-1")
        session.add(order)
        session.commit()

        with patch.object(order_service, "cancel_qpmn_order", return_value={"success": True}) as mock_order, \
             patch("app.tasks.notifications.notify_order_status_email"), \
             patch("app.services.order.notify_vfs"), \
             patch("app.services.order.notify_oms"):
            order_service.cancel_order(session, order, initiated_by="vfs")

        mock_order.assert_called_once_with(order)
        assert order.status == OrderStatus.CANCELLED

    @pytest.mark.parametrize("status", [OrderStatus.PRINTREADY, OrderStatus.PRINTED, OrderStatus.PRODUCED])
    def test_oms_initiated_cancel_still_allowed_in_shipment_range(self, status):
        session = self._sqlite_session()
        order = Order(order_id="o5", source_account="a", source_order_id="s5", status=status, store_id="store-1")
        session.add(order)
        session.commit()

        with patch.object(order_service, "cancel_qpmn_shipment", return_value={"success": True}) as mock_shipment, \
             patch("app.tasks.notifications.notify_order_status_email"), \
             patch("app.services.order.notify_vfs"), \
             patch("app.services.order.notify_oms"):
            order_service.cancel_order(session, order, initiated_by="oms")

        mock_shipment.assert_called_once_with(order)
        assert order.status == OrderStatus.CANCELLED


class TestCancelOrderVfsNotification:
    """Whether an OMS-initiated cancellation also pushes a "cancelled"
    postback to VFS is configurable via OMS_CANCEL_NOTIFY_VFS — off by
    default, since OMS already knows it cancelled the order (see
    app/services/order.py's cancel_order())."""

    @staticmethod
    def _sqlite_session():
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        SQLModel.metadata.create_all(engine)
        return Session(engine)

    def test_vfs_not_notified_by_default(self):
        session = self._sqlite_session()
        order = Order(order_id="o3", source_account="a", source_order_id="s3", status=OrderStatus.RECEIVED, store_id="store-1")
        session.add(order)
        session.commit()

        with patch.object(order_service, "cancel_qpmn_order", return_value={"success": True}), \
             patch("app.tasks.notifications.notify_order_status_email"), \
             patch("app.services.order.notify_vfs") as mock_vfs, \
             patch("app.services.order.notify_oms"):
            order_service.cancel_order(session, order, initiated_by="oms")

        assert order.status == OrderStatus.CANCELLED
        mock_vfs.delay.assert_not_called()

    def test_vfs_notified_when_enabled(self):
        session = self._sqlite_session()
        order = Order(order_id="o4", source_account="a", source_order_id="s4", status=OrderStatus.RECEIVED, store_id="store-1")
        session.add(order)
        session.commit()

        with patch.object(settings, "OMS_CANCEL_NOTIFY_VFS", True), \
             patch.object(order_service, "cancel_qpmn_order", return_value={"success": True}), \
             patch("app.tasks.notifications.notify_order_status_email"), \
             patch("app.services.order.notify_vfs") as mock_vfs, \
             patch("app.services.order.notify_oms"):
            order_service.cancel_order(session, order, initiated_by="oms")

        assert order.status == OrderStatus.CANCELLED
        mock_vfs.delay.assert_called_once()
        kwargs = mock_vfs.delay.call_args.kwargs
        assert kwargs["order_id"] == "o4"
        assert kwargs["event_status"] == "cancelled"

    def test_vfs_initiated_cancel_not_notified_to_oms(self):
        # A VFS-initiated cancellation never pushes the cancelled event to
        # OMS — a SKIPPED marker is written instead so the QPMN
        # order_item_canceled echo does not back-fill the OMS channel.
        session = self._sqlite_session()
        order = Order(order_id="o5", source_account="a", source_order_id="s5", status=OrderStatus.RECEIVED, store_id="store-1")
        session.add(order)
        session.commit()

        with patch.object(order_service, "cancel_qpmn_order", return_value={"success": True}), \
             patch("app.services.order.enqueue_status_change_email"), \
             patch("app.services.order.notify_vfs") as mock_vfs, \
             patch("app.services.order.notify_oms") as mock_oms:
            order_service.cancel_order(session, order, initiated_by="vfs")

        assert order.status == OrderStatus.CANCELLED
        mock_vfs.delay.assert_called_once()
        mock_oms.delay.assert_not_called()
        oms_logs = session.exec(
            select(WebhookLog).where(
                WebhookLog.direction == WebhookDirection.OUTBOUND,
                WebhookLog.source == "OMS",
                WebhookLog.order_id == "o5",
            )
        ).all()
        assert len(oms_logs) == 1
        assert oms_logs[0].process_status == WebhookProcessStatus.SKIPPED


class TestCreateOrderAutoVersion:
    """create_order auto-increments version from same-source_order_id
    predecessors (design change: the old order was cancelled, the
    re-submission reuses the id) so the QPMN-facing externalOrderNumber
    keeps its -vN suffix and stays unique; an explicit version wins."""

    @staticmethod
    def _sqlite_session():
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        SQLModel.metadata.create_all(engine)
        return Session(engine)

    def _create(self, session, source_order_id="SO-V", version=None, store_id=None):
        # enqueue_status_change_email / publish_order dispatch would hit
        # SendGrid / the broker — stub both at the services.order import site.
        with patch("app.services.order.enqueue_status_change_email"), \
             patch("app.services.order.publish_order"):
            return order_service.create_order(
                session,
                source_account="qpmn",
                source_order_id=source_order_id,
                destination={"name": "qpmn"},
                order_data={"sourceOrderId": source_order_id},
                store_id=store_id,
                version=version,
            )

    def _add_predecessor(self, session, source_order_id, version,
                         status=OrderStatus.CANCELLED, store_id=None):
        session.add(Order(
            order_id=f"old-{source_order_id}-v{version}-{store_id or 'nostore'}",
            source_account="qpmn", source_order_id=source_order_id,
            status=status, version=version, store_id=store_id,
        ))
        session.commit()

    def test_first_submission_is_version_one(self):
        session = self._sqlite_session()
        assert self._create(session).version == 1

    def test_resubmission_after_cancel_increments(self):
        session = self._sqlite_session()
        self._add_predecessor(session, "SO-V", 1)
        assert self._create(session).version == 2

    def test_highest_predecessor_version_wins(self):
        # Predecessors may be CANCELLED or ERRORED (both free the id for
        # re-submission) — the highest version counts.
        session = self._sqlite_session()
        self._add_predecessor(session, "SO-V", 1)
        self._add_predecessor(session, "SO-V", 3, status=OrderStatus.ERRORED)
        assert self._create(session).version == 4

    def test_explicit_version_wins(self):
        session = self._sqlite_session()
        self._add_predecessor(session, "SO-V", 1)
        assert self._create(session, version=5).version == 5

    def test_version_counting_is_store_scoped(self):
        session = self._sqlite_session()
        self._add_predecessor(session, "SO-S", 2, store_id="store-a")
        assert self._create(session, source_order_id="SO-S", store_id="store-a").version == 3
        assert self._create(session, source_order_id="SO-S", store_id="store-b").version == 1


class TestBuildQpmnReturnPayload:
    """TI-71/72: translate OMS's return request shape into QPMN §3.5's body."""

    def test_full_return_omits_items(self):
        payload = _build_qpmn_return_payload({
            "reason": "damaged", "isFullReturn": True,
            "trackingNumber": "1Z1", "carrierName": "FedEx",
        })
        assert "items" not in payload
        assert payload["reason"] == "damaged"
        assert payload["returnShipments"] == [{"trackingNumber": "1Z1", "carrierName": "FedEx"}]

    def test_full_return_without_tracking_omits_return_shipments(self):
        payload = _build_qpmn_return_payload({"reason": "damaged", "isFullReturn": True})
        assert "returnShipments" not in payload
        assert payload == {"reason": "damaged"}

    def test_defaults_to_full_return_when_unspecified(self):
        # isFullReturn defaults to True on the OMS side too.
        assert _build_qpmn_return_payload({"reason": "damaged"}) == {"reason": "damaged"}

    def test_partial_return_maps_skus_to_qpmn_item_ids(self):
        # Mapping contract: store_order_item_ids is positional over the
        # pushed lines (order_data items that carry a sku, in order).
        order = Order(
            order_id="ord-1",
            source_account="acct",
            source_order_id="RET-1",
            order_data={"items": [
                {"sku": "PC-123", "quantity": 5},
                {"sku": "PC-456", "quantity": 2},
            ]},
            store_order_item_ids=["qpmn-item-1", "qpmn-item-2"],
        )
        payload = _build_qpmn_return_payload(
            {
                "reason": "damaged", "isFullReturn": False,
                "items": [{"sku": "PC-123", "quantity": 2}],
            },
            order=order,
        )
        # qty is always 1: QPMN configurable products use Deck of Size
        # instead of quantity, so a line can only be returned whole — the
        # request's quantity is validated (1..ordered) but not mapped.
        assert payload["items"] == [{"id": "qpmn-item-1", "qty": 1}]
        # The reason carries the returned detail: no -QTY suffix -> the
        # plain requested quantity.
        assert payload["reason"] == "damaged；部分退貨 PC-123 * 2"

    def test_partial_return_strips_qty_suffix_and_matches_description(self):
        # OMS reports SKUs in the QPMN metadata-sku vocabulary (the line's
        # description, falling back to its sku) with a trailing -QTY<n>
        # suffix: "Hero Card-QTY2" -> line described "Hero Card".
        order = Order(
            order_id="ord-1b",
            source_account="acct",
            source_order_id="RET-1B",
            order_data={"items": [
                {"sku": "S-INTERNAL-1", "quantity": 5, "description": "Hero Card"},
                {"sku": "S-INTERNAL-2", "quantity": 3, "description": "Villain Card"},
            ]},
            store_order_item_ids=["qpmn-item-1", "qpmn-item-2"],
        )
        payload = _build_qpmn_return_payload(
            {
                "reason": "damaged", "isFullReturn": False,
                "items": [{"sku": "Hero Card-QTY2", "quantity": 2}],
            },
            order=order,
        )
        # Whole-item return: the -QTY suffix is stripped for matching but
        # the mapped line always carries qty 1. The reason detail keeps the
        # deck count: 2 (QTY suffix) x 2 (quantity) = 4.
        assert payload["items"] == [{"id": "qpmn-item-1", "qty": 1}]
        assert payload["reason"] == "damaged；部分退貨 Hero Card * 4"

    def test_partial_return_reason_detail_multiple_lines(self):
        order = Order(
            order_id="ord-6",
            source_account="acct",
            source_order_id="RET-6",
            order_data={"items": [
                {"sku": "S-INTERNAL-1", "quantity": 5, "description": "Hero Card"},
                {"sku": "S-INTERNAL-2", "quantity": 3, "description": "Villain Card"},
            ]},
            store_order_item_ids=["qpmn-item-1", "qpmn-item-2"],
        )
        payload = _build_qpmn_return_payload(
            {
                "reason": "damaged", "isFullReturn": False,
                "items": [
                    {"sku": "Hero Card-QTY2", "quantity": 2},
                    {"sku": "Villain Card-QTY3", "quantity": 1},
                ],
            },
            order=order,
        )
        # Each line's segment is "；"-joined after the original reason.
        assert payload["reason"] == (
            "damaged；部分退貨 Hero Card * 4；部分退貨 Villain Card * 3"
        )

    def test_partial_return_without_reason_leads_with_detail(self):
        order = Order(
            order_id="ord-7",
            source_account="acct",
            source_order_id="RET-7",
            order_data={"items": [{"sku": "PC-123", "quantity": 5}]},
            store_order_item_ids=["qpmn-item-1"],
        )
        payload = _build_qpmn_return_payload(
            {"isFullReturn": False, "items": [{"sku": "PC-123", "quantity": 2}]},
            order=order,
        )
        # No original reason: no leading "；" separator.
        assert payload["reason"] == "部分退貨 PC-123 * 2"

    def test_partial_return_falls_back_to_sku_when_no_description(self):
        order = Order(
            order_id="ord-1c",
            source_account="acct",
            source_order_id="RET-1C",
            order_data={"items": [{"sku": "PC-123", "quantity": 5}]},
            store_order_item_ids=["qpmn-item-1"],
        )
        # No -QTY suffix, item has no description -> raw sku matches.
        payload = _build_qpmn_return_payload(
            {
                "reason": "damaged", "isFullReturn": False,
                "items": [{"sku": "PC-123", "quantity": 1}],
            },
            order=order,
        )
        assert payload["items"] == [{"id": "qpmn-item-1", "qty": 1}]

    def test_partial_return_same_sku_request_maps_first_line(self):
        # Same-product request maps to the FIRST matching pushed line with
        # qty 1 — whole-item returns never span several lines.
        order = Order(
            order_id="ord-2",
            source_account="acct",
            source_order_id="RET-2",
            order_data={"items": [
                {"sku": "PC-123", "quantity": 2},
                {"sku": "PC-123", "quantity": 5},
            ]},
            store_order_item_ids=["qpmn-item-1", "qpmn-item-2"],
        )
        payload = _build_qpmn_return_payload(
            {
                "reason": "damaged", "isFullReturn": False,
                "items": [{"sku": "PC-123", "quantity": 3}],
            },
            order=order,
        )
        assert payload["items"] == [{"id": "qpmn-item-1", "qty": 1}]

    def test_partial_return_unknown_sku_rejected(self):
        order = Order(
            order_id="ord-3",
            source_account="acct",
            source_order_id="RET-3",
            order_data={"items": [{"sku": "PC-123", "quantity": 5}]},
            store_order_item_ids=["qpmn-item-1"],
        )
        with pytest.raises(ValueError, match="does not match any item"):
            _build_qpmn_return_payload(
                {
                    "reason": "damaged", "isFullReturn": False,
                    "items": [{"sku": "NOPE", "quantity": 1}],
                },
                order=order,
            )

    def test_partial_return_quantity_above_ordered_rejected(self):
        # The requested quantity must lie within 1..ordered — an impossible
        # request is rejected before anything reaches QPMN.
        order = Order(
            order_id="ord-4",
            source_account="acct",
            source_order_id="RET-4",
            order_data={"items": [{"sku": "PC-123", "quantity": 5}]},
            store_order_item_ids=["qpmn-item-1"],
        )
        with pytest.raises(ValueError, match="between 1 and the ordered quantity"):
            _build_qpmn_return_payload(
                {
                    "reason": "damaged", "isFullReturn": False,
                    "items": [{"sku": "PC-123", "quantity": 6}],
                },
                order=order,
            )

    def test_partial_return_suffixed_quantity_validated_multiplied(self):
        # Validation uses the returned magnitude (QTY suffix x quantity),
        # same as the QPMN reason detail — not the raw requested quantity.
        order = Order(
            order_id="ord-4b",
            source_account="acct",
            source_order_id="RET-4B",
            order_data={"items": [
                {"sku": "S-INT-1", "quantity": 5, "description": "Hero Card"},
            ]},
            store_order_item_ids=["qpmn-item-1"],
        )
        # -QTY2 x 3 = 6 > 5 ordered -> rejected even though quantity 3
        # alone would fit.
        with pytest.raises(ValueError, match="Partial return quantity 6"):
            _build_qpmn_return_payload(
                {
                    "reason": "damaged", "isFullReturn": False,
                    "items": [{"sku": "Hero Card-QTY2", "quantity": 3}],
                },
                order=order,
            )
        # -QTY2 x 2 = 4 <= 5 -> accepted, whole line (qty 1).
        payload = _build_qpmn_return_payload(
            {
                "reason": "damaged", "isFullReturn": False,
                "items": [{"sku": "Hero Card-QTY2", "quantity": 2}],
            },
            order=order,
        )
        assert payload["items"] == [{"id": "qpmn-item-1", "qty": 1}]
        assert payload["reason"] == "damaged；部分退貨 Hero Card * 4"


class TestReturnLocalRejectWording:
    """OG's own validation rejects (unknown SKU / over-quantity) happen
    BEFORE any QPMN call — the error wording must not blame a "QPMN return
    API" failure (previously "QPMN return API failed (HTTP None): ...")."""

    @staticmethod
    def _sqlite_session():
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        SQLModel.metadata.create_all(engine)
        return Session(engine)

    def _shipped_order(self, session):
        order = Order(
            order_id="ord-r",
            source_account="acct",
            source_order_id="RET-R",
            status=OrderStatus.SHIPPED,
            store_id="store-1",
            order_data={"items": [{"sku": "PC-123", "quantity": 5}]},
            store_order_item_ids=["qpmn-item-1"],
        )
        session.add(order)
        session.commit()
        return order

    def test_unknown_sku_reject_wording(self):
        session = self._sqlite_session()
        order = self._shipped_order(session)

        with pytest.raises(QPMNReturnError, match="Return request rejected: Partial return SKU 'NOPE'"):
            order_service.return_order(session, order, return_payload={
                "reason": "damaged", "isFullReturn": False,
                "items": [{"sku": "NOPE", "quantity": 1}],
            })

        entry = (order.logs or [])[-1]
        assert entry["action"] == "return_rejected"
        assert "QPMN return API" not in entry["message"]
        # Nothing moved — still shipped, no return request recorded.
        session.refresh(order)
        assert order.status == OrderStatus.SHIPPED

    def test_over_quantity_reject_wording(self):
        session = self._sqlite_session()
        order = self._shipped_order(session)

        with pytest.raises(QPMNReturnError, match="Return request rejected: Partial return quantity 6"):
            order_service.return_order(session, order, return_payload={
                "reason": "damaged", "isFullReturn": False,
                "items": [{"sku": "PC-123", "quantity": 6}],
            })

        entry = (order.logs or [])[-1]
        assert entry["action"] == "return_rejected"
        assert "HTTP None" not in entry["message"]

    def test_partial_return_without_item_ids_rejected(self):
        # Orders pushed before the item-id capture (or misaligned captures)
        # cannot be mapped — the error says so instead of guessing.
        order = Order(
            order_id="ord-5",
            source_account="acct",
            source_order_id="RET-5",
            order_data={"items": [{"sku": "PC-123", "quantity": 5}]},
            store_order_item_ids=None,
        )
        with pytest.raises(ValueError, match="do not line up"):
            _build_qpmn_return_payload(
                {
                    "reason": "damaged", "isFullReturn": False,
                    "items": [{"sku": "PC-123", "quantity": 1}],
                },
                order=order,
            )

    def test_partial_return_without_order_rejected(self):
        with pytest.raises(ValueError, match="without the order"):
            _build_qpmn_return_payload({
                "reason": "damaged", "isFullReturn": False,
                "items": [{"sku": "PC-123", "quantity": 1}],
            })

