"""Confirms a shipped order to Allegro: carrier and tracking number (SRP: one use case, ports for everything else)."""

from typing import Any, Callable, Dict, List, Optional, Protocol

from app.plugins.allegro.errors import AllegroAPIError

# Allegro's carrier ids for the carriers most shops use; anything else is sent as "OTHER" with its name.
CARRIER_IDS = {
    "DHL": "DHL", "DPD": "DPD", "GLS": "GLS", "UPS": "UPS", "FEDEX": "FEDEX", "INPOST": "INPOST",
    "POCZTA POLSKA": "POCZTA_POLSKA", "POCZTEX": "POCZTEX", "ORLEN": "ORLEN_PACZKA",
}


class IShipmentClient(Protocol):
    def checkout_form(self, form_id: str) -> Dict[str, Any]: ...

    def add_shipment(self, form_id: str, body: Dict[str, Any]) -> Dict[str, Any]: ...


class IShipmentLog(Protocol):
    def for_order(self, order_id: int) -> Any: ...

    def add(self, order_id: int, waybill: str, carrier: str) -> Any: ...


def carrier_fields(name: str) -> Dict[str, str]:
    clean = " ".join((name or "").upper().replace("_", " ").split())
    for key, allegro_id in CARRIER_IDS.items():
        if clean == key or clean.startswith(key + " "):
            return {"carrierId": allegro_id}
    return {"carrierId": "OTHER", "carrierName": (name or "Other")[:30]}


class ShipmentNotifier:
    def __init__(
        self,
        client: IShipmentClient,
        log: IShipmentLog,
        reference_of: Callable[[int], Optional[str]],
        tracking_of: Callable[[int], Optional[Dict[str, str]]],
    ):
        self._client, self._log, self._reference_of, self._tracking_of = client, log, reference_of, tracking_of

    def notify(self, order_id: int, waybill: str = "", carrier: str = "") -> str:
        """``sent``, ``already_sent``, ``not_allegro`` or ``no_tracking``. Raises ``AllegroError`` when Allegro refuses."""
        reference = self._reference_of(order_id)
        if not reference:
            return "not_allegro"
        if self._log.for_order(order_id) is not None:
            return "already_sent"
        if not waybill:
            found = self._tracking_of(order_id) or {}
            waybill, carrier = str(found.get("tracking_code") or ""), carrier or str(found.get("carrier_name") or "")
        if not waybill:
            return "no_tracking"
        form = self._client.checkout_form(reference)
        lines: List[Dict[str, str]] = [{"id": str(i["id"])} for i in form.get("lineItems") or [] if isinstance(i, dict) and i.get("id")]
        if not lines:
            raise AllegroAPIError("The Allegro order has no line items to ship.")
        self._client.add_shipment(reference, {**carrier_fields(carrier), "waybill": waybill[:64], "lineItems": lines})
        self._log.add(order_id, waybill, carrier)
        return "sent"
