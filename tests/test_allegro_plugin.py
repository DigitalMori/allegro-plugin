import json
from datetime import datetime, timezone

import httpx
import pytest

from app.core.exceptions import DomainValidationError
from app.db.models import OrderORM, ProductORM, ProductVariantORM
from app.plugins.allegro import runtime
from app.plugins.allegro.auth import TokenProvider
from app.plugins.allegro.client import AllegroClient
from app.plugins.allegro.config import AllegroConfig
from app.plugins.allegro.errors import (
    AllegroAPIError, AllegroAuthError, AllegroNotConfiguredError, AllegroRateLimitError, InvalidOrder, SkippedOrder,
)
from app.plugins.allegro.importer import OrderImportService, format_instant
from app.plugins.allegro.mapper import CheckoutFormMapper
from app.plugins.allegro.models import AllegroSyncStateORM
from app.plugins.allegro.repository import DbRefreshTokenStore, ShipmentRepository, SyncStateRepository
from app.plugins.allegro.shipments import ShipmentNotifier, carrier_fields
from app.services.marketplace.models import ExternalBuyer, ExternalLine, ExternalOrder
from tests.conftest import admin_headers, client, customer_headers, db_session, registered_customer, setup_test_db  # noqa: F401

CONFIG = AllegroConfig(client_id="cid", client_secret="sec", refresh_token="seed")


def form(**over):
    base = {
        "id": "abc-123", "status": "READY_FOR_PROCESSING", "updatedAt": "2026-12-01T10:00:00.000Z",
        "marketplace": {"id": "allegro-pl"},
        "buyer": {"email": "b@x.pl", "firstName": "Jan", "lastName": "Kowalski", "phoneNumber": "+48123"},
        "payment": {"type": "ONLINE", "finishedAt": "2026-12-01T09:59:00Z"},
        "delivery": {"address": {"firstName": "Jan", "lastName": "Kowalski", "street": "Prosta 1", "city": "Warszawa",
                                 "zipCode": "00-001", "countryCode": "pl", "phoneNumber": "+48999"},
                     "cost": {"amount": "9.99", "currency": "EUR"}},
        "lineItems": [{"id": "li1", "quantity": 2, "price": {"amount": "12.50", "currency": "EUR"},
                       "offer": {"id": "o1", "external": {"id": "MUG-1"}}}],
    }
    base.update(over)
    return base


class Tokens:
    def __init__(self): self.store = {"t": "seed"}
    def load(self): return self.store["t"]
    def save(self, t): self.store["t"] = t


def token_handler(calls):
    def handler(request):
        calls.append(request)
        if request.url.path == "/auth/oauth/token":
            n = len([c for c in calls if c.url.path == "/auth/oauth/token"])
            return httpx.Response(200, json={"access_token": f"acc{n}", "refresh_token": f"ref{n}", "expires_in": 100})
        return httpx.Response(200, json={})
    return handler


def make_client(handler, clock=lambda: 0.0, sleeps=None, store=None):
    transport = httpx.MockTransport(handler)
    tokens = TokenProvider(CONFIG, store or Tokens(), transport=transport, clock=clock)
    sleeps = sleeps if sleeps is not None else []
    return AllegroClient(CONFIG, tokens, transport=transport, sleep=sleeps.append), tokens


# ---- config ----------------------------------------------------------------------------------

def test_config_parsing_and_defaults():
    c = AllegroConfig.from_settings({"allegro_client_id": " id ", "allegro_sandbox": "true", "allegro_marketplace": "ALLEGRO-CZ",
                                     "allegro_initial_import_days": "999"})
    assert c.client_id == "id" and c.sandbox and c.marketplace == "allegro-cz" and c.initial_import_days == 30
    assert not c.configured and c.api_base == "https://api.allegro.pl.allegrosandbox.pl"
    assert AllegroConfig.from_settings({"allegro_marketplace": "ebay"}).marketplace == ""
    assert AllegroConfig.from_settings({}).api_base == "https://api.allegro.pl"
    assert CONFIG.configured


# ---- auth ------------------------------------------------------------------------------------

def test_refresh_rotates_and_caches_token():
    calls, now = [], [0.0]
    c, tokens = make_client(token_handler(calls), clock=lambda: now[0])
    assert tokens.access_token() == "acc1" and tokens.access_token() == "acc1"
    assert tokens._store.load() == "ref1"
    body = dict(p.split("=") for p in calls[0].content.decode().split("&"))
    assert body["grant_type"] == "refresh_token" and body["refresh_token"] == "seed"
    assert calls[0].headers["Authorization"].startswith("Basic ")
    now[0] = 50  # inside the safety margin: refreshed again, with the rotated token
    assert tokens.access_token() == "acc2" and b"refresh_token=ref1" in calls[1].content


def test_authorization_failures_map_to_auth_error():
    c, tokens = make_client(lambda r: httpx.Response(400, json={"error": "invalid_grant"}))
    with pytest.raises(AllegroAuthError):
        tokens.access_token()
    empty = Tokens(); empty.store["t"] = ""
    _, t2 = make_client(lambda r: httpx.Response(200), store=empty)
    with pytest.raises(AllegroAuthError):
        t2.access_token()


def test_unconfigured_client_refuses():
    t = TokenProvider(AllegroConfig(), Tokens())
    with pytest.raises(AllegroNotConfiguredError):
        t.access_token()
    with pytest.raises(AllegroNotConfiguredError):
        t.authorize_url("s")


def test_authorize_url_and_exchange_code():
    calls = []
    _, tokens = make_client(token_handler(calls))
    assert "/auth/oauth/authorize?" in tokens.authorize_url("st") and "client_id=cid" in tokens.authorize_url("st")
    tokens.exchange_code("CODE")
    assert b"grant_type=authorization_code" in calls[0].content and tokens._store.load() == "ref1"


def test_401_triggers_one_token_refresh_then_retries():
    calls = []

    def handler(request):
        if request.url.path == "/auth/oauth/token":
            return token_handler(calls)(request)
        calls.append(request)
        return httpx.Response(401) if request.headers["Authorization"] == "Bearer acc1" else httpx.Response(200, json={"id": "x"})

    c, _ = make_client(handler)
    assert c.checkout_form("x") == {"id": "x"}


# ---- client: pagination, backoff, errors -----------------------------------------------------

def test_pagination_walks_every_page_and_sends_filters():
    seen = []

    def handler(request):
        if request.url.path == "/auth/oauth/token":
            return token_handler([])(request)
        seen.append(dict(request.url.params))
        offset = int(request.url.params["offset"])
        n = 100 if offset == 0 else 5
        return httpx.Response(200, json={"checkoutForms": [{"id": str(offset + i)} for i in range(n)], "totalCount": 105})

    c, _ = make_client(handler)
    assert len(list(c.checkout_forms("2026-12-01T00:00:00.000Z"))) == 105
    assert [p["offset"] for p in seen] == ["0", "100"] and seen[0]["updatedAt.gte"] == "2026-12-01T00:00:00.000Z"
    assert seen[0]["status"] == "READY_FOR_PROCESSING"


def test_rate_limit_waits_retry_after_then_succeeds():
    attempts, sleeps = [], []

    def handler(request):
        if request.url.path == "/auth/oauth/token":
            return token_handler([])(request)
        attempts.append(1)
        return httpx.Response(429, headers={"Retry-After": "3"}) if len(attempts) < 3 else httpx.Response(200, json={"checkoutForms": []})

    c, _ = make_client(handler, sleeps=sleeps)
    assert list(c.checkout_forms()) == [] and sleeps == [3.0, 3.0]


def test_rate_limit_exhausted_and_server_errors_are_mapped():
    def limited(request):
        return token_handler([])(request) if request.url.path == "/auth/oauth/token" else httpx.Response(429)
    c, _ = make_client(limited, sleeps=[])
    with pytest.raises(AllegroRateLimitError):
        c.checkout_form("x")

    def broken(request):
        if request.url.path == "/auth/oauth/token":
            return token_handler([])(request)
        return httpx.Response(422, json={"errors": [{"userMessage": "Bad waybill"}]})
    c, _ = make_client(broken)
    with pytest.raises(AllegroAPIError, match="Bad waybill"):
        c.add_shipment("x", {})

    def forbidden(request):
        return token_handler([])(request) if request.url.path == "/auth/oauth/token" else httpx.Response(403)
    c, _ = make_client(forbidden)
    with pytest.raises(AllegroAuthError):
        c.checkout_form("x")


def test_network_failure_retries_then_maps_and_never_logs_secrets(caplog):
    def handler(request):
        if request.url.path == "/auth/oauth/token":
            return token_handler([])(request)
        raise httpx.ConnectError("boom with sec")

    sleeps = []
    c, _ = make_client(handler, sleeps=sleeps)
    with pytest.raises(AllegroAPIError):
        c.checkout_form("x")
    assert len(sleeps) == 3 and "sec" not in caplog.text and "acc1" not in caplog.text


def test_bad_order_id_is_refused_before_any_request():
    c, _ = make_client(lambda r: httpx.Response(200))
    with pytest.raises(AllegroAPIError):
        c.checkout_form("../x")


# ---- mapper ----------------------------------------------------------------------------------

def test_mapper_maps_a_complete_order():
    o = CheckoutFormMapper().map(form())
    assert (o.source, o.reference, o.currency, o.shipping_cost) == ("allegro", "abc-123", "EUR", 9.99)
    assert o.lines == (ExternalLine("MUG-1", 2, 12.5),)
    assert o.buyer == ExternalBuyer("Jan Kowalski", "Prosta 1", "Warszawa", "00-001", "PL", "b@x.pl", "+48999")


def test_mapper_missing_phone_and_multiple_lines():
    f = form()
    f["delivery"]["address"].pop("phoneNumber"); f["buyer"].pop("phoneNumber")
    f["lineItems"].append({"id": "li2", "quantity": 1, "price": {"amount": "3", "currency": "EUR"}, "offer": {"id": "o2", "external": {"id": "CAP-9"}}})
    o = CheckoutFormMapper().map(f)
    assert o.buyer.phone is None and [l.sku for l in o.lines] == ["MUG-1", "CAP-9"]


def test_mapper_skips_cancelled_unpaid_other_marketplace_and_not_ready():
    m = CheckoutFormMapper("allegro-pl")
    for bad in (form(status="CANCELLED"), form(status="BOUGHT"), form(payment={"type": "ONLINE"}),
                form(marketplace={"id": "allegro-cz"}), form(fulfillment={"status": "CANCELLED"})):
        with pytest.raises(SkippedOrder):
            m.map(bad)
    cod = form(payment={"type": "CASH_ON_DELIVERY"})
    assert m.map(cod).reference == "abc-123"


def test_mapper_invalid_payloads():
    m = CheckoutFormMapper()
    no_sku = form(); no_sku["lineItems"][0]["offer"] = {"id": "o1"}
    mixed = form(); mixed["lineItems"].append({"id": "l", "quantity": 1, "price": {"amount": "1", "currency": "PLN"}, "offer": {"external": {"id": "Z"}}})
    for bad in (form(id=""), form(lineItems=[]), no_sku, mixed):
        with pytest.raises(InvalidOrder):
            m.map(bad)


def test_mapper_pickup_point_replaces_address_and_free_delivery_is_zero():
    f = form()
    f["delivery"]["pickupPoint"] = {"id": "WAW01", "name": "Paczkomat WAW01", "address": {"street": "Lockerowa 5", "city": "Warszawa", "zipCode": "00-002", "countryCode": "PL"}}
    f["delivery"].pop("cost")
    o = CheckoutFormMapper().map(f)
    assert o.buyer.address == "Lockerowa 5 (Paczkomat WAW01)" and o.buyer.postal_code == "00-002" and o.shipping_cost == 0.0


# ---- importer against the real core port -----------------------------------------------------

class Source:
    def __init__(self, forms): self.forms = forms; self.since = []
    def checkout_forms(self, updated_since=None):
        self.since.append(updated_since)
        return iter(self.forms)


@pytest.fixture
def catalog(db_session):
    product = ProductORM(name="Mug", price=10.0, is_active=True)
    db_session.add(product); db_session.flush()
    db_session.add(ProductVariantORM(product_id=product.id, name="Std", stock=10, sku="MUG-1"))
    db_session.commit()
    return product


def service(db_session, forms, **kw):
    from app.core.collaborators import external_order_importer_for
    source = Source(forms)
    svc = OrderImportService(source, CheckoutFormMapper(), external_order_importer_for(db_session),
                             _State(SyncStateRepository(db_session)), clock=lambda: datetime(2026, 12, 2, tzinfo=timezone.utc), **kw)
    return svc, source


class _State:
    def __init__(self, repo): self.repo = repo
    def cursor(self): return self.repo.get().cursor
    def record(self, cursor, summary, error): self.repo.record(cursor, summary, error)


def store_currency(db_session):
    from app.core.collaborators import store_currency_for
    return store_currency_for(db_session)


def test_import_is_idempotent_and_stores_cursor(db_session, catalog):
    cur = store_currency(db_session)
    forms = [form(), form(id="x-2", updatedAt="2026-12-01T11:00:00Z"), form(id="x-3", status="CANCELLED")]
    for f in forms:
        for item in f["lineItems"]:
            item["price"]["currency"] = cur
        f["delivery"]["cost"]["currency"] = cur
    svc, source = service(db_session, forms)
    first = svc.run()
    assert (first.imported, first.duplicates, first.skipped, first.failed) == (2, 0, 1, 0)
    assert db_session.query(OrderORM).filter(OrderORM.external_source == "allegro").count() == 2
    assert first.cursor == "2026-12-01T11:00:00.000Z" and source.since[0].startswith("2026-11-25")
    second, source2 = service(db_session, forms)
    again = second.run()
    assert (again.imported, again.duplicates) == (0, 2)
    assert source2.since[0] == "2026-12-01T11:00:00.000Z"
    assert db_session.query(OrderORM).filter(OrderORM.external_source == "allegro").count() == 2
    state = db_session.query(AllegroSyncStateORM).one()
    assert state.last_ok == 1 and state.imported == 0 and state.duplicates == 2


def test_unknown_sku_is_reported_holds_cursor_and_does_not_stop_the_batch(db_session, catalog):
    cur = store_currency(db_session)
    bad = form(id="bad-1", updatedAt="2026-12-01T08:00:00Z")
    bad["lineItems"][0]["offer"]["external"]["id"] = "NOPE"
    good = form(id="good-1", updatedAt="2026-12-01T12:00:00Z")
    for f in (bad, good):
        f["lineItems"][0]["price"]["currency"] = cur
        f["delivery"]["cost"]["currency"] = cur
    r, _ = service(db_session, [bad, good])
    report = r.run()
    assert (report.imported, report.failed, report.unmatched_skus) == (1, 1, ["NOPE"])
    assert report.cursor == "2026-12-01T08:00:00.000Z"
    row = db_session.query(AllegroSyncStateORM).one()
    assert row.last_ok == 0 and row.unmatched_skus == ["NOPE"]


def test_currency_mismatch_and_invalid_orders_count_as_failures(db_session, catalog):
    cur = store_currency(db_session)
    other = "USD" if cur != "USD" else "EUR"
    wrong = form(id="w-1")
    wrong["lineItems"][0]["price"]["currency"] = other
    wrong["delivery"]["cost"]["currency"] = other
    broken = form(id="b-1", lineItems=[])
    r, _ = service(db_session, [wrong, broken])
    report = r.run()
    assert report.failed == 2 and report.imported == 0 and len(report.problems) == 2


def test_api_failure_keeps_cursor_and_records_error(db_session):
    class Boom:
        def checkout_forms(self, since=None):
            raise AllegroAuthError("Allegro refused")
            yield
    repo = SyncStateRepository(db_session)
    repo.record("2026-11-30T00:00:00.000Z", {}, None)
    svc = OrderImportService(Boom(), CheckoutFormMapper(), object(), _State(repo))
    report = svc.run()
    assert report.error == "Allegro refused"
    row = repo.get()
    assert row.cursor == "2026-11-30T00:00:00.000Z" and row.last_error == "Allegro refused" and row.last_ok == 0


def test_cursor_never_older_than_lookback(db_session):
    class Bad:
        def map(self, f): raise InvalidOrder("x")
    svc = OrderImportService(Source([form(updatedAt="2026-01-01T00:00:00Z")]), Bad(), object(), _State(SyncStateRepository(db_session)),
                             clock=lambda: datetime(2026, 12, 2, tzinfo=timezone.utc))
    assert svc.run().cursor == format_instant(datetime(2026, 11, 18, tzinfo=timezone.utc))


# ---- refresh token store / shipments ---------------------------------------------------------

def test_refresh_token_store_encrypts_and_follows_seed(db_session):
    repo = SyncStateRepository(db_session)
    store = DbRefreshTokenStore(repo, "seed")
    assert store.load() == "seed"
    store.save("rotated")
    assert repo.get().refresh_token != "rotated" and store.load() == "rotated"
    assert DbRefreshTokenStore(repo, "new-seed").load() == "new-seed"  # staff pasted a new token: it wins


class FakeShipClient:
    def __init__(self): self.sent = []
    def checkout_form(self, fid): return {"lineItems": [{"id": "li1"}, {"id": "li2"}]}
    def add_shipment(self, fid, body): self.sent.append((fid, body)); return {}


class Log:
    def __init__(self): self.rows = {}
    def for_order(self, oid): return self.rows.get(oid)
    def add(self, oid, w, c): self.rows[oid] = (w, c)


def test_shipment_notifier_flow():
    c, log = FakeShipClient(), Log()
    n = ShipmentNotifier(c, log, lambda oid: "abc" if oid == 1 else None, lambda oid: {"tracking_code": "TRK", "carrier_name": "DHL EXPRESS"})
    assert n.notify(2) == "not_allegro"
    assert n.notify(1) == "sent"
    assert c.sent == [("abc", {"carrierId": "DHL", "waybill": "TRK", "lineItems": [{"id": "li1"}, {"id": "li2"}]})]
    assert n.notify(1) == "already_sent" and len(c.sent) == 1
    none = ShipmentNotifier(c, Log(), lambda o: "abc", lambda o: None)
    assert none.notify(1) == "no_tracking"
    assert none.notify(1, "W1", "Acme") == "sent" and c.sent[-1][1]["carrierId"] == "OTHER" and c.sent[-1][1]["carrierName"] == "Acme"
    assert carrier_fields("Poczta Polska")["carrierId"] == "POCZTA_POLSKA"


def test_shipment_log_repository(db_session, catalog):
    order = OrderORM(order_number="Z-1", user_id=1, status="shipped", total_amount=1.0, shipping_cost=0.0, total_weight=0.0, total_volume=0.0)
    db_session.add(order); db_session.commit()
    repo = ShipmentRepository(db_session)
    repo.add(order.id, "TRK", "dhl")
    assert repo.for_order(order.id).waybill == "TRK"


def test_status_event_ignores_other_statuses_and_never_raises(monkeypatch):
    monkeypatch.setattr(runtime.core, "unit_of_work", lambda: (_ for _ in ()).throw(RuntimeError("db down")))
    runtime.on_status_changed(order_id=1, new_status="processing")  # ignored without touching anything
    runtime.on_status_changed(order_id=1, new_status="shipped")      # swallowed and logged


# ---- router / plugin -------------------------------------------------------------------------

BASE = "/api/v1/plugins/allegro"


def test_routes_require_staff(client, customer_headers):
    assert client.get(f"{BASE}/status").status_code in (401, 403)
    assert client.get(f"{BASE}/status", headers=customer_headers).status_code == 403
    assert client.post(f"{BASE}/import", headers=customer_headers).status_code == 403
    assert client.get(f"{BASE}/auth/url", headers=customer_headers).status_code == 403
    assert client.post(f"{BASE}/auth/exchange", json={"code": "x"}, headers=customer_headers).status_code == 403
    assert client.post(f"{BASE}/orders/1/shipment", headers=customer_headers).status_code == 403


def test_staff_status_and_unconfigured_import(client, admin_headers):
    r = client.get(f"{BASE}/status", headers=admin_headers)
    assert r.status_code == 200 and r.json()["configured"] is False and r.json()["last_run_at"] is None
    assert client.post(f"{BASE}/import", headers=admin_headers).status_code == 409
    assert client.get(f"{BASE}/auth/url", headers=admin_headers).status_code == 409


def test_staff_import_endpoint_runs_the_service(client, admin_headers):
    from app.main import app
    from app.plugins.allegro import router as r

    class Fake:
        def run(self):
            from app.plugins.allegro.importer import SyncReport
            return SyncReport(imported=3)

    app.dependency_overrides[r.get_config] = lambda: CONFIG
    app.dependency_overrides[r.get_import_service] = lambda: Fake()
    try:
        res = client.post(f"{BASE}/import", headers=admin_headers)
    finally:
        app.dependency_overrides.pop(r.get_config, None)
        app.dependency_overrides.pop(r.get_import_service, None)
    assert res.status_code == 200 and res.json()["imported"] == 3


def test_shipment_endpoint_maps_outcomes(client, admin_headers):
    from app.main import app
    from app.plugins.allegro import router as r

    class Fake:
        def __init__(self, outcome): self.outcome = outcome
        def notify(self, oid, w="", c=""):
            if isinstance(self.outcome, Exception):
                raise self.outcome
            return self.outcome

    def call(outcome):
        app.dependency_overrides[r.get_notifier] = lambda: Fake(outcome)
        try:
            return client.post(f"{BASE}/orders/5/shipment", headers=admin_headers, json={"waybill": "W"})
        finally:
            app.dependency_overrides.pop(r.get_notifier, None)

    assert call("sent").json() == {"result": "sent"}
    assert call("not_allegro").status_code == 404
    assert call(AllegroAPIError("nope")).status_code == 502
    assert call(AllegroAuthError("auth")).status_code == 409


def test_plugin_metadata_and_settings_schema():
    from app.plugins.allegro.plugin import AllegroPlugin
    p = AllegroPlugin()
    assert (p.id, p.version, p.author) == ("allegro", "1.0.0", "ZenShop Team")
    keys = [s["key"] for s in p.get_extra_settings_schema()]
    assert all(k.startswith("allegro_") for k in keys) and "allegro_client_secret" in keys
    assert p.get_background_jobs()[0].name == "allegro-import"


def test_secret_settings_are_password_fields_the_core_encrypts():
    from app.core.security import is_sensitive_key
    from app.plugins.allegro.plugin import AllegroPlugin

    for item in AllegroPlugin().get_extra_settings_schema():
        if item["key"].endswith(("_secret", "_refresh_token")):
            assert item["type"] == "password" and is_sensitive_key(item["key"]), item["key"]
