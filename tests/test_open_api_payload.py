"""Unit tests for the Open API create-order payload (order_service._build_open_api_payload).

Locks the items[].externalId contract: it must carry the third-party item id
from the original order payload (order_data.items[].sourceItemId, falling
back to items[].sku), NOT the internal sku_id — storeProductId keeps the
internal id, and the top-level externalId stays the gateway order id.
"""
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

from app.models.order import Order, OrderStatus, OrderType
from app.services.order import order_service


def _build(order=None, contexts=None, presaved=None):
    """Run _build_open_api_payload with QPMN HTTP stubbed out.

    A fresh in-memory session backs the external-order-number sibling
    lookup; *presaved* orders are committed into it first (e.g. a
    cancelled sibling that already claimed the bare number at QPMN).
    """
    order = order or Order(
        order_id="ord-1", source_account="qpmn", source_order_id="SO-1",
        type=OrderType.BASE_CARD,
    )
    contexts = contexts or [{
        "item": {"sku": "PC-123", "quantity": 2},
        "sku": SimpleNamespace(sku_id="sku-internal-1", unit_price=9.5),
        "properties": {},
        "customize_project": {},
    }]
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        for saved in presaved or []:
            session.add(saved)
        session.commit()
        with patch.object(
            order_service, "_prepare_order_and_skus",
            return_value=(order, contexts, (None, None)),
        ), patch.object(
            order_service, "fetch_currency_from_qpmn", return_value="USD",
        ), patch.object(
            order_service, "fetch_shipping_method_from_qpmn",
            return_value="Standard",
        ), patch.object(
            order_service, "_address_to_open_api_payload", return_value={},
        ), patch.object(
            order_service, "_convert_customize_to_product_design_data",
            return_value={"design": "x"},
        ):
            return order_service._build_open_api_payload(session, "ord-1")


def test_item_external_id_prefers_source_item_id():
    contexts = [{
        "item": {"sku": "PC-123", "sourceItemId": 1905904, "quantity": 2},
        "sku": SimpleNamespace(sku_id="sku-internal-1", unit_price=9.5),
        "properties": {}, "customize_project": {},
    }]
    payload = _build(contexts=contexts)
    item = payload["items"][0]
    # externalId echoes the original order_data.items[].sourceItemId
    assert item["externalId"] == 1905904
    # storeProductId keeps the internal sku_id
    assert item["storeProductId"] == "sku-internal-1"


def test_item_external_id_falls_back_to_sku():
    payload = _build()
    item = payload["items"][0]
    # No sourceItemId on the item — externalId falls back to items[].sku
    assert item["externalId"] == "PC-123"
    # storeProductId keeps the internal sku_id
    assert item["storeProductId"] == "sku-internal-1"
    assert item["quantity"] == 2
    assert item["unitPrice"] == 9.5


def test_top_level_external_id_stays_order_id():
    payload = _build()
    assert payload["externalId"] == "ord-1"
    assert payload["externalOrderNumber"] == "SO-1"


def test_external_order_number_versioned_for_recreated_order():
    # Artwork-update recreations carry version > 1: QPMN keeps
    # externalOrderNumber unique even for cancelled orders, so the
    # QPMN-facing number gets a "-vN" suffix.
    order = Order(
        order_id="ord-2", source_account="qpmn", source_order_id="SO-1",
        type=OrderType.BASE_CARD, version=3,
    )
    payload = _build(order=order)
    assert payload["externalOrderNumber"] == "SO-1-v3"
    # Local id fields are untouched
    assert payload["externalId"] == "ord-2"


def test_external_order_number_suffixed_when_bare_id_claimed_at_qpmn():
    # A rework order reusing its cancelled parent's sourceOrderId: the
    # bare number already exists at QPMN (the sibling reached QPMN before
    # being cancelled — QPMN keeps numbers unique forever), so the push
    # re-versions instead of colliding ("already exists" rejection).
    sibling = Order(
        order_id="ord-prev", source_account="qpmn", source_order_id="SO-1",
        store_id="store-1", type=OrderType.BASE_CARD,
        status=OrderStatus.CANCELLED, store_order_id="qpmn-prev", version=1,
    )
    payload = _build(presaved=[sibling])
    assert payload["externalOrderNumber"] == "SO-1-v2"


def test_parallel_card_supplier_stock_no_unchanged():
    order = Order(
        order_id="ord-9", source_account="qpmn", source_order_id="SO-9",
        type=OrderType.PARALLEL_CARD, barcode="BC",
    )
    contexts = [
        {"item": {"sku": f"PC-{n}", "quantity": 1},
         "sku": SimpleNamespace(sku_id=f"sku-{n}", unit_price=1.0),
         "properties": {}, "customize_project": {}}
        for n in (1, 2)
    ]
    payload = _build(order=order, contexts=contexts)
    assert [li["supplierStockNo"] for li in payload["items"]] == [
        "BC0000000000001", "BC0000000000002"]
    assert [li["externalId"] for li in payload["items"]] == ["PC-1", "PC-2"]


def test_item_meta_data_prefers_description_and_extra_data_product_name():
    contexts = [{
        "item": {
            "sku": "PC-123",
            "quantity": 1,
            "description": "MALL-SKU-1",
            "extraData": [{"productName": "Greeting Card"}],
        },
        "sku": SimpleNamespace(sku_id="sku-internal-1", unit_price=9.5),
        "properties": {}, "customize_project": {},
    }]
    payload = _build(contexts=contexts)
    assert payload["items"][0]["metadata"] == {
        "sku": "MALL-SKU-1",
        "productName": "Greeting Card",
    }


def test_item_meta_data_extra_data_object_form_product_name():
    # VFS also sends extraData as a single object (not wrapped in an array)
    # — same productName extraction as the array form.
    contexts = [{
        "item": {
            "sku": "PC-123",
            "quantity": 1,
            "description": "MALL-SKU-1",
            "extraData": {"productName": "Topps NOW® - Card 825"},
        },
        "sku": SimpleNamespace(sku_id="sku-internal-1", unit_price=9.5),
        "properties": {}, "customize_project": {},
    }]
    payload = _build(contexts=contexts)
    assert payload["items"][0]["metadata"] == {
        "sku": "MALL-SKU-1",
        "productName": "Topps NOW® - Card 825",
    }


def test_item_meta_data_falls_back_to_sku_and_placeholder_product_name():
    contexts = [{
        # No description and no extraData productName
        "item": {"sku": "PC-123", "quantity": 1, "extraData": []},
        "sku": SimpleNamespace(sku_id="sku-internal-1", unit_price=9.5),
        "properties": {}, "customize_project": {},
    }]
    payload = _build(contexts=contexts)
    assert payload["items"][0]["metadata"] == {
        "sku": "PC-123",
        "productName": "Not provided by VFS",
    }


def test_dump_payload():
    """Debug helper: print the built payload.

    Normal runs stay silent (pytest captures stdout); inspect the payload with:

        python -m pytest tests/test_open_api_payload.py -k dump -s
    """
    import json
    contexts = [{
        "item": {
            "sku": "PC-123", "sourceItemId": 1905904, "quantity": 2,
            "description": "MALL-SKU-1",
            "extraData": [{"productName": "Topps NOW® - Card 825"}],
        },
        "sku": SimpleNamespace(sku_id="sku-internal-1", unit_price=59.9),
        "properties": {"back design mode": "same", "front design mode": "same"},
        "attribute_values": [
            {"code": "P_Stock", "value": "300g藍芯纸"},
            {"code": "P_Size_of_deck", "value": 1},
        ],
        "customize_project": {},
    }]
    print("\n=== Open API payload ===")
    print(json.dumps(_build(contexts=contexts), indent=2, ensure_ascii=False))
