"""New-rule parallel-card identification (2026-12 rule change).

VFS now submits parallel cards with a sourceOrderId identical in shape to
a base card ("<base>_S<shipment>", no "{sep}{version}" segment), marking
them via items[].components[].attributes.packType ==
PARALLEL_CARD_PACK_TYPE ("P99" by default, environment-configurable).

Rules under test:
* detection — any component's packType equals the configured code (dict or
  Pydantic items); a custom code (environment) identifies parallel cards;
* id construction — the card is stored under the legacy shape
  "{base}-{version}_S{shipping}" with version = the base's sequential
  parallel-card count (max existing version + 1, so cancelled or
  soft-deleted predecessors never cause id reuse);
* submission validation — the id must carry the "_S<shipment>" suffix and
  reference an existing active base card in the same store; a retry of the
  same base+shipment submission is rejected as a duplicate;
* coexistence — legacy-format submissions ("{base}-2_S{ship}" with the
  version in the id) keep working, and their versions feed the new-rule
  sequence; non-P99 base-shaped ids are plain base cards;
* downstream compatibility — the stored id parses through
  parse_parallel_card_id, so parent/cascade/refund logic sees the card
  exactly like a legacy one.
"""
import uuid
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.core.auth_oneflow import verify_oneflow_auth, get_client_store_id
from app.core.config import settings
from app.core.database import get_session
from app.main import app
from app.models.order import Order, OrderStatus, OrderType
from app.schemas.order import Component, OrderItem
from app.services.order import (
    detect_parallel_card_pack_type,
    find_parallel_card_by_shipping,
    next_parallel_card_version,
    order_service,
    parse_parallel_card_id,
    resolve_packtype_parallel_card,
)

BASE_ID = "CN-TEST-PC99"
STORE_ID = "store-1"


def _sqlite_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    return Session(engine)


def _base_order(session, *, source_order_id=BASE_ID, status=OrderStatus.PROCESSING):
    order = Order(
        order_id=str(uuid.uuid4()),
        source_account="acct",
        source_order_id=source_order_id,
        order_data={"sourceOrderId": source_order_id, "items": []},
        status=status,
        store_id=STORE_ID,
        type=OrderType.BASE_CARD,
    )
    session.add(order)
    session.commit()
    return order


def _card(session, source_order_id, *, status=OrderStatus.PROCESSING, active=True):
    order = Order(
        order_id=str(uuid.uuid4()),
        source_account="acct",
        source_order_id=source_order_id,
        order_data={"sourceOrderId": source_order_id, "items": []},
        status=status,
        store_id=STORE_ID,
        type=OrderType.PARALLEL_CARD,
        is_active=active,
    )
    session.add(order)
    session.commit()
    return order


# ---------------------------------------------------------------------------
# detect_parallel_card_pack_type
# ---------------------------------------------------------------------------

class TestDetectPackType:
    def test_matches_dict_and_pydantic_items(self):
        dict_items = [{"components": [{"attributes": {"packType": "P99"}}]}]
        pydantic_items = [OrderItem(
            sku="X", quantity=1,
            components=[Component(code="text", attributes={"packType": "P99"})],
        )]
        assert detect_parallel_card_pack_type(dict_items)
        assert detect_parallel_card_pack_type(pydantic_items)

    def test_non_matching_pack_types(self):
        assert not detect_parallel_card_pack_type([])
        assert not detect_parallel_card_pack_type([{"components": []}])
        assert not detect_parallel_card_pack_type(
            [{"components": [{"attributes": {"packType": "ARTMLS-16C2S-26TN-0106"}}]}]
        )
        assert not detect_parallel_card_pack_type(
            [{"components": [{"attributes": {}}]}]
        )

    def test_any_component_any_item_matches(self):
        items = [
            {"components": [{"attributes": {"packType": "OTHER"}}]},
            {"components": [
                {"attributes": {}},
                {"attributes": {"packType": "P99"}},
            ]},
        ]
        assert detect_parallel_card_pack_type(items)

    def test_custom_code_via_settings(self, monkeypatch):
        monkeypatch.setattr(settings, "PARALLEL_CARD_PACK_TYPE", "X1")
        assert detect_parallel_card_pack_type(
            [{"components": [{"attributes": {"packType": "X1"}}]}]
        )
        assert not detect_parallel_card_pack_type(
            [{"components": [{"attributes": {"packType": "P99"}}]}]
        )

    def test_empty_setting_disables_detection(self, monkeypatch):
        monkeypatch.setattr(settings, "PARALLEL_CARD_PACK_TYPE", "")
        assert not detect_parallel_card_pack_type(
            [{"components": [{"attributes": {"packType": "P99"}}]}]
        )


# ---------------------------------------------------------------------------
# resolve_packtype_parallel_card / version allocation / idempotency
# ---------------------------------------------------------------------------

class TestResolvePacktypeParallelCard:
    def test_first_card_gets_version_one(self):
        session = _sqlite_session()
        base = _base_order(session)
        result = resolve_packtype_parallel_card(
            session, f"{BASE_ID}_S1055552", store_id=STORE_ID,
        )
        assert result["ok"] is True
        assert result["base_id"] == BASE_ID
        assert result["shipping"] == "1055552"
        assert result["version"] == 1
        assert result["stored_id"] == f"{BASE_ID}-1_S1055552"
        assert result["parent"].order_id == base.order_id
        # stored id must parse through the legacy regex (downstream compat)
        assert parse_parallel_card_id(result["stored_id"]) == (BASE_ID, "1", "1055552")

    def test_version_sequence_increments(self):
        session = _sqlite_session()
        _base_order(session)
        _card(session, f"{BASE_ID}-1_S100")
        _card(session, f"{BASE_ID}-2_S200")
        result = resolve_packtype_parallel_card(
            session, f"{BASE_ID}_S300", store_id=STORE_ID,
        )
        assert result["version"] == 3
        assert result["stored_id"] == f"{BASE_ID}-3_S300"

    def test_cancelled_and_deleted_cards_do_not_reuse_versions(self):
        session = _sqlite_session()
        _base_order(session)
        _card(session, f"{BASE_ID}-1_S100", status=OrderStatus.CANCELLED)
        _card(session, f"{BASE_ID}-2_S200", active=False)
        assert next_parallel_card_version(session, BASE_ID, store_id=STORE_ID) == 3

    def test_no_shipment_suffix_rejected(self):
        session = _sqlite_session()
        _base_order(session)
        result = resolve_packtype_parallel_card(session, BASE_ID, store_id=STORE_ID)
        assert result["ok"] is False
        assert result["kind"] == "no_suffix"

    def test_unknown_base_rejected(self):
        session = _sqlite_session()
        result = resolve_packtype_parallel_card(
            session, "NOPE-BASE_S100", store_id=STORE_ID,
        )
        assert result["ok"] is False
        assert result["kind"] == "no_base"

    def test_retry_of_same_shipment_is_duplicate(self):
        session = _sqlite_session()
        _base_order(session)
        _card(session, f"{BASE_ID}-1_S1055552")
        result = resolve_packtype_parallel_card(
            session, f"{BASE_ID}_S1055552", store_id=STORE_ID,
        )
        assert result["ok"] is False
        assert result["kind"] == "duplicate"
        assert result["dup_order"].source_order_id == f"{BASE_ID}-1_S1055552"

    def test_cancelled_card_same_shipment_is_not_duplicate(self):
        session = _sqlite_session()
        _base_order(session)
        _card(session, f"{BASE_ID}-1_S1055552", status=OrderStatus.CANCELLED)
        result = resolve_packtype_parallel_card(
            session, f"{BASE_ID}_S1055552", store_id=STORE_ID,
        )
        assert result["ok"] is True
        assert result["version"] == 2  # sequence moves on, id stays fresh

    def test_store_scoping(self):
        session = _sqlite_session()
        # Base exists only in another store -> not visible here.
        _base_order(session)
        result = resolve_packtype_parallel_card(
            session, f"{BASE_ID}_S100", store_id="store-2",
        )
        assert result["ok"] is False
        assert result["kind"] == "no_base"

    def test_find_parallel_card_by_shipping(self):
        session = _sqlite_session()
        _base_order(session)
        card = _card(session, f"{BASE_ID}-2_S200")
        found = find_parallel_card_by_shipping(session, BASE_ID, "200", store_id=STORE_ID)
        assert found is not None and found.order_id == card.order_id
        assert find_parallel_card_by_shipping(session, BASE_ID, "999", store_id=STORE_ID) is None


# ---------------------------------------------------------------------------
# submit_order integration (new rule + legacy coexistence)
# ---------------------------------------------------------------------------

@pytest.fixture(name="submit_client")
def submit_client_fixture(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    dispatched: list = []
    monkeypatch.setattr(
        "app.services.order.publish_order.apply_async",
        lambda args=None, **kw: dispatched.append(args),
    )
    # create_order also dispatches the RECEIVED status email (no Celery
    # worker in CI — patch the task dispatch, keep the publish signal).
    monkeypatch.setattr(
        "app.tasks.notifications.notify_order_status_email.delay",
        lambda **kw: None,
    )
    with Session(engine) as session:
        # Base-card submissions run the SKU check — seed one active SKU
        # matching the payload's item sku ("ANY").
        from app.models.product import Sku
        session.add(Sku(
            sku_id="sku-ANY", code="ANY", product_id="prod-1",
            source_sku="ANY", active=True, store_id=STORE_ID,
        ))
        session.commit()
        app.dependency_overrides[get_session] = lambda: session
        app.dependency_overrides[verify_oneflow_auth] = lambda: None
        app.dependency_overrides[get_client_store_id] = lambda: STORE_ID
        with patch("app.main.create_db_and_tables", lambda: None), \
             patch("app.api.orders.oss_service.upload_json_and_get_url",
                   return_value="https://oss/url"), \
             patch("app.api.orders.is_file_accessible", return_value=True):
            with TestClient(app) as client:
                yield client, session, dispatched
        app.dependency_overrides.clear()


def _payload(source_order_id, *, pack_type="P99", description="pack"):
    component = {"code": "text", "path": "https://x/file.pdf", "fetch": True, "localFile": False}
    if pack_type is not None:
        component["attributes"] = {"packType": pack_type}
    return {
        "destination": {"name": "qpmn"},
        "orderData": {
            "sourceOrderId": source_order_id,
            "items": [{
                "sku": "ANY", "quantity": 1,
                "description": description, "sourceItemId": 1,
                "components": [component],
            }],
        },
    }


class TestStripDescriptionSuffix:
    def test_trailing_suffix_removed(self):
        from app.services.order import strip_parallel_card_description_suffix
        assert strip_parallel_card_description_suffix(
            "ARTBB-16C2S-26TN-0791-P99"
        ) == "ARTBB-16C2S-26TN-0791"

    def test_no_suffix_unchanged(self):
        from app.services.order import strip_parallel_card_description_suffix
        assert strip_parallel_card_description_suffix("ARTBB-16C2S-26TN-0791") == "ARTBB-16C2S-26TN-0791"
        assert strip_parallel_card_description_suffix("") == ""

    def test_only_trailing_suffix_removed(self):
        from app.services.order import strip_parallel_card_description_suffix
        # an infix -P99- is part of the ref, not a mark
        assert strip_parallel_card_description_suffix("A-P99-B") == "A-P99-B"

    def test_suffix_follows_custom_code(self, monkeypatch):
        from app.services.order import strip_parallel_card_description_suffix
        monkeypatch.setattr(settings, "PARALLEL_CARD_PACK_TYPE", "X9")
        assert strip_parallel_card_description_suffix("REF-X9") == "REF"
        assert strip_parallel_card_description_suffix("REF-P99") == "REF-P99"

    def test_empty_setting_disables_stripping(self, monkeypatch):
        from app.services.order import strip_parallel_card_description_suffix
        monkeypatch.setattr(settings, "PARALLEL_CARD_PACK_TYPE", "")
        assert strip_parallel_card_description_suffix("REF-P99") == "REF-P99"


class TestSubmitPackTypeParallelCard:
    def test_new_rule_creates_parallel_card_with_tailed_id(self, submit_client):
        client, session, _ = submit_client
        _base_order(session)

        resp = client.post("/api/order", json=_payload(f"{BASE_ID}_S1055552"))

        assert resp.status_code == 200, resp.text
        order = session.exec(
            select(Order).where(Order.type == OrderType.PARALLEL_CARD)
        ).first()
        assert order is not None
        assert order.source_order_id == f"{BASE_ID}-1_S1055552"
        # raw submission id preserved in order_data
        assert order.order_data["sourceOrderId"] == f"{BASE_ID}_S1055552"
        # parallel-card link recorded on the logs (parsed from the STORED id)
        assert any(e.get("action") == "parallel_card_detected" for e in order.logs)
        # parent lookup / cascade / refund-alert logic sees it via the stored id
        parent = order_service.find_parallel_card_parent(
            session, order.source_order_id, store_id=STORE_ID,
        )
        assert parent is not None and parent.type == OrderType.BASE_CARD

    def test_second_card_gets_next_version(self, submit_client):
        client, session, _ = submit_client
        _base_order(session)
        _card(session, f"{BASE_ID}-1_S100")

        resp = client.post("/api/order", json=_payload(f"{BASE_ID}_S200"))

        assert resp.status_code == 200, resp.text
        new_card = session.exec(
            select(Order).where(Order.source_order_id == f"{BASE_ID}-2_S200")
        ).first()
        assert new_card is not None
        # Order.version must match the version No in the stored id
        assert new_card.version == 2

    def test_order_version_matches_id_version_segment(self, submit_client):
        """The 2nd (3rd, ...) parallel card of a base order carries its
        sequential version No in the stored sourceOrderId — Order.version
        must equal that segment (not the same-id-predecessor derivation,
        which would always yield 1 since every card id is unique)."""
        client, session, _ = submit_client
        _base_order(session)

        for n, ship in ((1, "S300"), (2, "S400"), (3, "S500")):
            resp = client.post("/api/order", json=_payload(f"{BASE_ID}_{ship}"))
            assert resp.status_code == 200, resp.text

        for n, ship in ((1, "S300"), (2, "S400"), (3, "S500")):
            card = session.exec(
                select(Order).where(Order.source_order_id == f"{BASE_ID}-{n}_{ship}")
            ).first()
            assert card is not None
            assert card.version == n, card.source_order_id

    def test_legacy_format_card_version_matches_id_segment(self, submit_client):
        client, session, _ = submit_client
        _base_order(session)

        # legacy id with version 3 in it (version chain: create cancelled
        # predecessors 1 and 2 first)
        _card(session, f"{BASE_ID}-1_S600", status=OrderStatus.CANCELLED)
        _card(session, f"{BASE_ID}-2_S600", status=OrderStatus.CANCELLED)
        resp = client.post("/api/order", json=_payload(f"{BASE_ID}-3_S600"))
        assert resp.status_code == 200, resp.text
        card = session.exec(
            select(Order).where(Order.source_order_id == f"{BASE_ID}-3_S600")
        ).first()
        assert card is not None
        assert card.version == 3

    def test_description_p99_suffix_stripped_on_parallel_card_intake(self, submit_client):
        """VFS marks parallel-card items with a trailing -P99 on the
        description — the stored order_data keeps the plain product ref so
        packing labels / return emails / QPMN payloads show it clean."""
        client, session, _ = submit_client
        _base_order(session)

        resp = client.post("/api/order", json=_payload(
            f"{BASE_ID}_S1055552", description="ARTBB-16C2S-26TN-0791-P99",
        ))

        assert resp.status_code == 200, resp.text
        card = session.exec(
            select(Order).where(Order.source_order_id == f"{BASE_ID}-1_S1055552")
        ).first()
        assert card is not None
        assert card.order_data["items"][0]["description"] == "ARTBB-16C2S-26TN-0791"

    def test_description_without_suffix_unchanged(self, submit_client):
        client, session, _ = submit_client
        _base_order(session)

        resp = client.post("/api/order", json=_payload(
            f"{BASE_ID}_S200", description="ARTBB-16C2S-26TN-0791",
        ))

        assert resp.status_code == 200, resp.text
        card = session.exec(
            select(Order).where(Order.source_order_id == f"{BASE_ID}-1_S200")
        ).first()
        assert card is not None
        assert card.order_data["items"][0]["description"] == "ARTBB-16C2S-26TN-0791"

    def test_base_card_description_suffix_not_stripped(self, submit_client):
        """Only parallel-card intake strips the mark — a base-card payload
        (no P99 packType) keeps its description verbatim."""
        client, session, _ = submit_client

        resp = client.post("/api/order", json=_payload(
            "PLAIN-BASE_S1", pack_type="ARTMLS-16C2S-26TN-0106",
            description="ARTMLS-16C2S-26TN-0106-P99",
        ))

        assert resp.status_code == 200, resp.text
        order = session.exec(
            select(Order).where(Order.source_order_id == "PLAIN-BASE")
        ).first()
        assert order is not None and order.type == OrderType.BASE_CARD
        assert order.order_data["items"][0]["description"] == "ARTMLS-16C2S-26TN-0106-P99"

    def test_retry_same_shipment_rejected_as_duplicate(self, submit_client):
        client, session, _ = submit_client
        _base_order(session)
        _card(session, f"{BASE_ID}-1_S1055552")

        resp = client.post("/api/order", json=_payload(f"{BASE_ID}_S1055552"))

        assert resp.status_code == 400
        body = resp.json()
        assert body["error"]["code"] == 208
        assert "Order already exists" in body["error"]["validations"][0]["message"]
        assert f"base order number '{BASE_ID}'" in body["error"]["validations"][0]["message"]
        assert "shipment number '1055552'" in body["error"]["validations"][0]["message"]

    def test_no_base_card_rejected(self, submit_client):
        client, session, _ = submit_client

        resp = client.post("/api/order", json=_payload(f"{BASE_ID}_S100"))

        assert resp.status_code == 400
        message = resp.json()["error"]["validations"][0]["message"]
        assert "unknown base card order" in message

    def test_missing_shipment_suffix_rejected(self, submit_client):
        client, session, _ = submit_client
        _base_order(session)

        resp = client.post("/api/order", json=_payload(BASE_ID))

        assert resp.status_code == 400
        message = resp.json()["error"]["validations"][0]["message"]
        assert "missing the '_S" in message

    def test_non_p99_base_shaped_id_is_a_base_card(self, submit_client):
        client, session, _ = submit_client

        resp = client.post("/api/order", json=_payload(
            f"{BASE_ID}_S100", pack_type="ARTMLS-16C2S-26TN-0106",
        ))

        assert resp.status_code == 200, resp.text
        # stored under the stripped main part, typed as a base card
        order = session.exec(
            select(Order).where(Order.source_order_id == BASE_ID)
        ).first()
        assert order is not None and order.type == OrderType.BASE_CARD

    def test_legacy_format_still_supported(self, submit_client):
        """Legacy ids (version segment in the id) keep their own path —
        including the version-chain gate — regardless of packType."""
        client, session, _ = submit_client
        _base_order(session)

        # Version 1 in the id: no chain requirement, accepted.
        resp = client.post("/api/order", json=_payload(f"{BASE_ID}-1_S1055552"))
        assert resp.status_code == 200, resp.text
        order = session.exec(
            select(Order).where(Order.source_order_id == f"{BASE_ID}-1_S1055552")
        ).first()
        assert order is not None and order.type == OrderType.PARALLEL_CARD

        # Version 2 without a cancelled version 1: chain gate rejects.
        resp = client.post("/api/order", json=_payload(f"{BASE_ID}-2_S1055552"))
        assert resp.status_code == 400
        message = resp.json()["error"]["validations"][0]["message"]
        assert "still being processed" in message

    def test_new_rule_sequence_feeds_off_legacy_cards(self, submit_client):
        client, session, _ = submit_client
        _base_order(session)
        _card(session, f"{BASE_ID}-1_S1055552")  # legacy-format predecessor

        resp = client.post("/api/order", json=_payload(f"{BASE_ID}_S77777"))

        assert resp.status_code == 200, resp.text
        new_card = session.exec(
            select(Order).where(Order.source_order_id == f"{BASE_ID}-2_S77777")
        ).first()
        assert new_card is not None

    def test_custom_code_from_settings(self, submit_client, monkeypatch):
        client, session, _ = submit_client
        monkeypatch.setattr(settings, "PARALLEL_CARD_PACK_TYPE", "X9")
        _base_order(session)

        resp = client.post("/api/order", json=_payload(f"{BASE_ID}_S100", pack_type="X9"))
        assert resp.status_code == 200, resp.text
        card = session.exec(
            select(Order).where(Order.source_order_id == f"{BASE_ID}-1_S100")
        ).first()
        assert card is not None and card.type == OrderType.PARALLEL_CARD
        # With the custom code active, P99 no longer identifies a parallel
        # card — the submission is a plain base card (fresh base id, no
        # duplicate collision with the existing base).
        resp = client.post("/api/order", json=_payload("OTHER-BASE_S200", pack_type="P99"))
        assert resp.status_code == 200, resp.text
        order = session.exec(
            select(Order).where(Order.source_order_id == "OTHER-BASE")
        ).first()
        assert order is not None and order.type == OrderType.BASE_CARD


# ---------------------------------------------------------------------------
# POST /api/order/validate — same detection, so validation predicts the
# submit outcome (a packType parallel card must NOT fail on SKU validation)
# ---------------------------------------------------------------------------

VALIDATE_URL = "/api/order/validate"


class TestValidatePackTypeParallelCard:
    def test_packtype_card_skips_sku_validation(self, submit_client):
        """The reported defect: a base-shaped id + P99 payload failed
        'Invalid or inactive SKU' because validate treated it as a base
        card and ran the SKU check — parallel-card submissions skip
        items/shipments validation exactly like submit_order does."""
        client, session, _ = submit_client
        _base_order(session)

        resp = client.post(VALIDATE_URL, json=_payload(f"{BASE_ID}_S1055552"))

        assert resp.status_code == 200, resp.text
        assert resp.json()["orderData"]["sourceOrderId"] == f"{BASE_ID}_S1055552"

    def test_packtype_card_without_base_reports_source_order_id_error(self, submit_client):
        client, session, _ = submit_client

        resp = client.post(VALIDATE_URL, json=_payload(f"{BASE_ID}_S100"))

        assert resp.status_code == 422
        body = resp.json()
        message = body["error"]["message"]
        assert "unknown base card order" in message
        # items validation is skipped for the parallel-card submission —
        # no misleading SKU errors alongside the actionable one
        assert "Invalid or inactive SKU" not in message

    def test_packtype_card_retry_reports_duplicate(self, submit_client):
        client, session, _ = submit_client
        _base_order(session)
        _card(session, f"{BASE_ID}-1_S1055552")

        resp = client.post(VALIDATE_URL, json=_payload(f"{BASE_ID}_S1055552"))

        assert resp.status_code == 422
        message = resp.json()["error"]["message"]
        # idempotency error (same base + shipment) names the existing
        # order — and ONLY that (no misleading second duplicate hit
        # against the base card's stored id)
        assert "Order already exists" in message
        assert "base order number 'CN-TEST-PC99'" in message
        assert "shipment number '1055552'" in message
        assert message.count("already exists") == 1

    def test_non_p99_base_card_still_runs_sku_validation(self, submit_client):
        client, session, _ = submit_client

        # A base-shaped id without P99: base card path — SKU must resolve
        # (the seeded SKU "ANY" does; "BAD" doesn't).
        resp = client.post(VALIDATE_URL, json=_payload("FRESH-BASE_S1", pack_type=None))
        assert resp.status_code == 200, resp.text

        bad = _payload("FRESH-BASE2_S2", pack_type=None)
        bad["orderData"]["items"][0]["sku"] = "BAD-SKU"
        resp = client.post(VALIDATE_URL, json=bad)
        assert resp.status_code == 422
        assert "Invalid or inactive SKU" in resp.json()["error"]["message"]
