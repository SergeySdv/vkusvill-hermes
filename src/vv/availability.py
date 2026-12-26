"""Interpret only personalized stock and reviewed fulfillment fields. No addresses."""

import re
import time
from datetime import date, datetime
from decimal import Decimal

from vv.models import AvailabilityContext, IntervalSlot, WithinSlot

MAX_STOCK_AGE = 900


def timestamp(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)", value
    ):
        raise ValueError("Expected an ISO timestamp with timezone")
    return datetime.fromisoformat(value).timestamp()


def slot_info(raw):
    if not isinstance(raw, dict):
        return None
    if raw.get("type") == "within":
        minutes = raw.get("duration_minutes")
        if type(minutes) is int and minutes > 0:
            return WithinSlot(type="within", duration_minutes=minutes)
    if raw.get("type") == "interval":
        start, end = raw.get("start"), raw.get("end")

        def clock(t):
            return isinstance(t, str) and re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?", t)

        try:
            if (clock(start) and clock(end) and len(start) == len(end) and start < end) or (
                timestamp(start) < timestamp(end) and timestamp(end) > time.time()
            ):
                return IntervalSlot(type="interval", start=start, end=end)
        except (ValueError, OverflowError, OSError):
            pass
    return None


def context_info(meta):
    if not isinstance(meta, dict) or meta.get("personalized") is not True:
        return None
    raw = meta.get("availability_context")
    if not isinstance(raw, dict) or raw.get("status") != "resolved":
        return None
    try:
        checked = raw.get("checked_at")
        if not -120 <= time.time() - timestamp(checked) < MAX_STOCK_AGE:
            return None
        day = raw.get("date")
        if day is not None:
            day = date.fromisoformat(day).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return None
    mode = raw.get("fulfillment_type")
    if mode == "self_pickup":
        mode = "pickup"
    if mode not in (None, "delivery", "pickup"):
        return None
    return AvailabilityContext(
        status="resolved",
        checked_at=checked,
        fulfillment_type=mode,
        express=raw.get("express") if isinstance(raw.get("express"), bool) else None,
        date=day,
        slot=slot_info(raw.get("slot")),
    )


def stock_fields(data, meta):
    ctx = context_info(meta)
    if ctx is None:
        return {}
    fields = {"availability_context": ctx}
    raw = data.get("available_quantity")
    if type(raw) in (int, float, str) and re.fullmatch(r"[0-9]{1,16}(?:\.[0-9]{1,12})?", str(raw)):
        quantity = Decimal(str(raw))
        fields.update(
            available_quantity=quantity, availability="available" if quantity else "unavailable"
        )
    return fields


def basket_stock(products, quantities, constraints):
    from vv.models import Finding, Status

    contexts = [p.availability_context for p in products if p.availability_context]
    variants = {ctx.model_dump_json(exclude={"checked_at"}) for ctx in contexts}
    conflict = len(variants) > 1
    common = None
    if len(variants) == 1 and len(contexts) == len(products):
        common = min(contexts, key=lambda ctx: timestamp(ctx.checked_at))

    short = sorted(
        {
            p.product_id
            for p in products
            if p.available_quantity is not None
            and p.availability_context
            and p.available_quantity < quantities[p.product_id]
        }
    )
    known = common is not None and all(p.available_quantity is not None for p in products)
    availability = Finding(
        status=Status.FAIL if short else Status.PASS if known else Status.UNKNOWN,
        evidence=(
            "Insufficient stock for the requested sale quantities."
            if short
            else "Stock covered the requested quantities at check time."
            if known
            else "No complete stock evidence under common fulfillment conditions."
        ),
        blocking=bool(
            short or constraints.require_availability or constraints.required_fulfillment
        ),
    )
    requested = constraints.required_fulfillment
    mode = common.fulfillment_type if common else None
    mismatch = bool(requested and mode and mode != requested)
    fulfillment = Finding(
        status=Status.FAIL if mismatch or conflict else Status.PASS if mode else Status.UNKNOWN,
        evidence=(
            "Inconsistent fulfillment conditions between products."
            if conflict
            else "Fulfillment method differs from request."
            if mismatch
            else "Provider-reported method. Confirm address, time and fee at checkout."
            if mode
            else "Fulfillment method unconfirmed."
        ),
        blocking=bool(requested or conflict),
    )
    return common, short, {"availability": availability, "fulfillment": fulfillment}
