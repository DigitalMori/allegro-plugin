"""Allegro checkout form -> core ``ExternalOrder`` (pure, no I/O)."""

from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Optional

from app.plugins.allegro.errors import InvalidOrder, SkippedOrder
from app.services.marketplace.models import ExternalBuyer, ExternalLine, ExternalOrder

SOURCE = "allegro"
READY_STATUS = "READY_FOR_PROCESSING"
# Cash on delivery is paid to the courier: the order is shippable although nothing was paid yet.
COD_TYPES = ("CASH_ON_DELIVERY",)


def _dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _text(value: Any) -> str:
    return " ".join(str(value or "").split())


def _amount(node: Any, what: str) -> float:
    raw = _dict(node).get("amount")
    try:
        value = Decimal(str(raw))
    except (InvalidOperation, ValueError):
        raise InvalidOrder(f"Missing or invalid {what}.")
    if not value.is_finite() or value < 0:
        raise InvalidOrder(f"Missing or invalid {what}.")
    return float(value)


def _is_paid(form: Dict[str, Any]) -> bool:
    payment = _dict(form.get("payment"))
    if str(payment.get("type") or "").upper() in COD_TYPES:
        return True
    return bool(payment.get("finishedAt"))


class CheckoutFormMapper:
    def __init__(self, marketplace: str = ""):
        self._marketplace = marketplace

    def map(self, form: Dict[str, Any]) -> ExternalOrder:
        reference = _text(form.get("id"))
        if not reference:
            raise InvalidOrder("The Allegro order has no id.")
        status = str(form.get("status") or "").upper()
        if status == "CANCELLED" or str(_dict(form.get("fulfillment")).get("status") or "").upper() == "CANCELLED":
            raise SkippedOrder(f"{reference}: cancelled")
        if status != READY_STATUS:
            raise SkippedOrder(f"{reference}: not ready for processing ({status or 'unknown'})")
        if not _is_paid(form):
            raise SkippedOrder(f"{reference}: not paid")
        market = _text(_dict(form.get("marketplace")).get("id")).lower()
        if self._marketplace and market and market != self._marketplace:
            raise SkippedOrder(f"{reference}: other marketplace ({market})")
        lines, currency = self._lines(form, reference)
        delivery = _dict(form.get("delivery"))
        cost = delivery.get("cost")
        shipping = _amount(cost, "delivery cost") if isinstance(cost, dict) and cost.get("amount") is not None else 0.0
        shipping_currency = _text(_dict(cost).get("currency")).upper()
        if shipping_currency and shipping_currency != currency:
            raise InvalidOrder("The order mixes currencies.")
        return ExternalOrder(SOURCE, reference, self._buyer(form, reference), lines, shipping, currency)

    def _lines(self, form: Dict[str, Any], reference: str):
        lines, currency = [], ""
        for item in form.get("lineItems") or []:
            item = _dict(item)
            offer = _dict(item.get("offer"))
            sku = _text(_dict(offer.get("external")).get("id"))
            if not sku:
                raise InvalidOrder(f"{reference}: offer '{_text(offer.get('id'))}' has no seller SKU (external id).")
            price = item.get("price")
            code = _text(_dict(price).get("currency")).upper()
            if currency and code != currency:
                raise InvalidOrder("The order mixes currencies.")
            currency = code or currency
            try:
                quantity = int(item.get("quantity"))
            except (TypeError, ValueError):
                raise InvalidOrder(f"{reference}: invalid quantity.")
            lines.append(ExternalLine(sku, quantity, _amount(price, "price")))
        if not lines:
            raise InvalidOrder(f"{reference}: no line items.")
        return tuple(lines), currency or "PLN"

    def _buyer(self, form: Dict[str, Any], reference: str) -> ExternalBuyer:
        buyer, delivery = _dict(form.get("buyer")), _dict(form.get("delivery"))
        address, pickup = _dict(delivery.get("address")), _dict(delivery.get("pickupPoint"))
        name = _text(f"{_text(address.get('firstName'))} {_text(address.get('lastName'))}") or _text(address.get("companyName")) \
            or _text(f"{_text(buyer.get('firstName'))} {_text(buyer.get('lastName'))}") or _text(buyer.get("login"))
        pickup_address = _dict(pickup.get("address"))
        if pickup_address:
            street, city, postal = pickup_address.get("street"), pickup_address.get("city"), pickup_address.get("zipCode")
            country = pickup_address.get("countryCode") or address.get("countryCode")
            label = _text(pickup.get("name") or pickup.get("id"))
            if label:
                street = f"{_text(street)} ({label})"
        else:
            street, city, postal, country = address.get("street"), address.get("city"), address.get("zipCode"), address.get("countryCode")
        phone: Optional[str] = _text(address.get("phoneNumber") or buyer.get("phoneNumber")) or None
        email: Optional[str] = _text(buyer.get("email")) or None
        return ExternalBuyer(
            name=name, address=_text(street), city=_text(city), postal_code=_text(postal),
            country=_text(country).upper(), email=email, phone=phone,
        )
