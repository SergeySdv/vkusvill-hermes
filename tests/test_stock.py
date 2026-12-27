from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from vv.constraints import live_report
from vv.errors import Code, VVError
from vv.mcp_provider import TOOLS
from vv.models import Request
from vv.normalize import normalize_product


def instant(seconds=0):
    return (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat()


def card(stock=2, *, identifier=101, unit="шт", **changes):
    ctx = dict(
        status="resolved",
        checked_at=instant(),
        fulfillment_type="delivery",
        slot={"type": "within", "duration_minutes": 60},
        address="private",
    )
    ctx.update(changes)
    return dict(
        id=identifier,
        name="mock",
        unit=unit,
        available_quantity=stock,
        meta=dict(personalized=True, availability_context=ctx),
    )


def basket(**constraints):
    return Request(
        schema_version=1,
        items=[dict(product_id=101, quantity="2", unit="piece")],
        constraints=constraints,
    )


def setup_cart(service, monkeypatch, data, **constraints):
    calls = []

    def dispatch(batch):
        name, args = batch[0]
        if name == TOOLS["get"]:
            return [data]
        assert name == TOOLS["link"]
        calls.append(args)
        return [{"link": "https://vkusvill.ru/?share_basket=111"}]

    service.provider.auth_context = "authenticated"
    monkeypatch.setattr(service.provider, "batch", dispatch)
    service.import_request("stock", basket(**constraints))
    return service.check("stock", refresh=True), calls


@pytest.mark.parametrize("stock", [0, "0.00", 1, 1.99])
def test_shortage_always_blocks(stock, service, monkeypatch):
    checked, calls = setup_cart(service, monkeypatch, card(stock))
    assert checked.report.insufficient_product_ids == [101]
    assert checked.report.checks["availability"].status == "fail"
    with pytest.raises(VVError) as exc:
        service.link("stock", checked.check_hash)
    assert exc.value.code == Code.CONSTRAINT_FAILED
    assert not calls


@pytest.mark.parametrize("stock", [None, -1, "not a number", True, {}, float("nan")])
def test_invalid_or_missing_stock_is_not_zero(stock, service, monkeypatch):
    checked, calls = setup_cart(service, monkeypatch, card(stock), require_availability=True)
    assert checked.report.checks["availability"].status == "unknown"
    with pytest.raises(VVError) as exc:
        service.link("stock", checked.check_hash)
    assert exc.value.code == Code.REVIEW_REQUIRED
    assert not calls


@pytest.mark.parametrize(
    "changes",
    [
        {"status": "unknow"},
        {"checked_at": instant(-1000)},
        {"checked_at": instant(500)},
        {"checked_at": None},
        {"status": None},
        {"fulfillment_type": "other"},
    ],
)
def test_unconfirmed_context(changes):
    item = normalize_product(card(0, **changes), authenticated=True)
    assert item.available_quantity is None and item.availability_context is None


def test_ignore_untrusted_availability():
    data = card()
    assert normalize_product(data).available_quantity is None
    data["meta"]["personalized"] = False
    assert normalize_product(data, authenticated=True).available_quantity is None


def test_weight_and_interval():
    request = basket()
    request.items[0].quantity = "500"
    request.items[0].unit = "g"
    item = normalize_product(
        card("0.50", unit="кг", slot=dict(type="interval", start="14:00", end="15:00")),
        authenticated=True,
    )
    report = live_report(request, [item])
    assert report.availability_context.slot.start == "14:00"
    assert report.checks["availability"].status == "pass"
    item.available_quantity = Decimal("0.49")
    assert live_report(request, [item]).checks["availability"].status == "fail"


def test_incompatible_contexts():
    request = basket()
    request.items.append(request.items[0].model_copy(update={"product_id": 102}))
    items = [
        normalize_product(c, authenticated=True)
        for c in [card(), card(identifier=102, fulfillment_type="pickup")]
    ]
    report = live_report(request, items)
    assert report.availability_context is None
    assert report.checks["fulfillment"].blocking
    assert report.checks["fulfillment"].status == "fail"


def test_block_wrong_method(service, monkeypatch):
    checked, calls = setup_cart(service, monkeypatch, card(), required_fulfillment="pickup")
    assert checked.report.checks["fulfillment"].status == "fail"
    with pytest.raises(VVError):
        service.link("stock", checked.check_hash)
    assert not calls


@pytest.mark.parametrize("change", ["stock", "slot", "method", "missing"])
def test_recheck_prevents_link_on_change(change, service, monkeypatch):
    data = card()
    checked, calls = setup_cart(service, monkeypatch, data)
    ctx = data["meta"]["availability_context"]
    if change == "stock":
        data["available_quantity"] = 0
    if change == "slot":
        ctx["slot"]["duration_minutes"] = 90
    if change == "method":
        ctx["fulfillment_type"] = "pickup"
    if change == "missing":
        data.pop("meta")
    with pytest.raises(VVError) as exc:
        service.link("stock", checked.check_hash)
    assert exc.value.code == Code.REVIEW_REQUIRED and not calls


def test_new_timestamp_only_allows_one_link(service, monkeypatch):
    data = card()
    checked, calls = setup_cart(service, monkeypatch, data, required_fulfillment="delivery")
    assert checked.report.availability_context.slot.duration_minutes == 60
    assert "private" not in checked.report.model_dump_json()
    data["meta"]["availability_context"]["checked_at"] = instant()
    for _ in range(2):
        service.link("stock", checked.check_hash)
    assert calls == [{"products": [{"id": 101, "q": 2.0}]}]


@pytest.mark.parametrize("operation", ["favorite", "search", "analogs", "barcode", "get"])
def test_context_in_adapters(service, monkeypatch, operation):
    import json

    provider = service.provider
    provider.auth_context = "test"
    data = card()
    meta = data.pop("meta")

    def dispatch(batch):
        assert batch[0][0] == TOOLS[operation]
        if operation == "get" or operation == "barcode":
            return [dict(data, meta=meta)]
        if operation == "analogs":
            return [dict(product_id=101, products=[data], meta=meta)]
        return [dict(items=[data], meta=meta)]

    monkeypatch.setattr(provider, "batch", dispatch)
    args = {
        "favorite": (),
        "search": ("test", 1),
        "analogs": (101,),
        "get": (101,),
        "barcode": ("0012345678901",),
    }
    result = getattr(provider, operation)(*args[operation])
    assert "private" not in json.dumps(result)
    item = result.get("products", result.get("items", [result]))[0]
    assert item["available_quantity"] == "2"
    assert item["availability_context"]["slot"]["duration_minutes"] == 60


@pytest.mark.parametrize(
    "data",
    [
        {},
        {"items": None, "meta": {}},
        {"items": [{}], "meta": {}},
        {"items": [], "product": None, "meta": {}},
        {"items": [], "meta": {"personalized": False}},
    ],
)
def test_favorite_not_silently_empty(service, monkeypatch, data):
    monkeypatch.setattr(service.provider, "batch", lambda calls: [data])
    with pytest.raises(VVError) as exc:
        service.provider.favorite()
    assert exc.value.code == Code.SCHEMA_CHANGED


@pytest.mark.parametrize("required_mode", ["pickup", "delivery"])
@pytest.mark.parametrize("first_stock", [0, 1, 2])
def test_basket_with_pickup_interval(service, monkeypatch, first_stock, required_mode):
    # Exact stock was not disclosed. Exercise shortages and sufficient pickup stock.
    request = basket(required_fulfillment=required_mode, require_availability=True)
    request.items.append(request.items[0].model_copy(update={"product_id": 102, "quantity": "1"}))
    interval = dict(type="interval", start="14:00", end="15:00")

    def read_cards(batch):
        assert batch == [(TOOLS["get"], {"id": pid}) for pid in (101, 102)]
        return [
            card(qty, identifier=pid, fulfillment_type="pickup", slot=interval)
            for pid, qty in [(101, first_stock), (102, 1)]
        ]

    service.provider.auth_context = "authenticated"
    monkeypatch.setattr(service.provider, "batch", read_cards)
    service.import_request("stock", request)
    checked = service.check("stock", refresh=True)
    report = checked.report
    assert report.availability_context.fulfillment_type == "pickup"
    assert report.checks["fulfillment"].status == ("pass" if required_mode == "pickup" else "fail")
    assert report.checks["fulfillment"].blocking
    assert report.checks["availability"].status == ("fail" if first_stock < 2 else "pass")
    assert report.insufficient_product_ids == ([101] if first_stock < 2 else [])
    if first_stock >= 2 and required_mode == "pickup":
        service.validate_check(checked, checked.check_hash)
        return
    with pytest.raises(VVError) as exc:
        service.link("stock", checked.check_hash)
    assert exc.value.code == Code.CONSTRAINT_FAILED
    assert service.store.show("stock").link_attempt == "none"
