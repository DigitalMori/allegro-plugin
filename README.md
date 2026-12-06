# Allegro

Sales-channel connector for [Allegro](https://allegro.pl): imports paid Allegro orders as ZenShop orders and sends the tracking number back to Allegro when the order is shipped. The core is untouched; the plugin uses the core's marketplace order-import port, so imported orders deduct stock, start as *processing* and are idempotent per `(allegro, checkout form id)`.

## Setup
1. Register an application at <https://apps.developer.allegro.pl> (scopes `allegro:api:orders:read` and `allegro:api:orders:write`) and note the client ID, secret and the redirect URI you registered.
2. In the plugin settings fill *Allegro client ID*, *client secret* (stored encrypted), *redirect URI*, and tick *Use the Allegro sandbox* to test against `api.allegro.pl.allegrosandbox.pl`. Optionally restrict to one marketplace (`allegro-pl`, `allegro-cz`, `allegro-sk`, `allegro-hu`, `allegro-business-pl`).
3. Open the **Allegro** page of the back office, click *Connect account*, authorize in the window that opens and paste the `code` Allegro returns to the redirect URI. A refresh token you already own can instead be pasted in the settings.
4. Every product or variant you sell on Allegro needs the **seller's own offer id ("external id" of the offer) equal to the ZenShop SKU**. Orders with an unknown SKU are not imported and are listed on the Allegro page (and retried on every run).
5. The store currency must equal the currency of the Allegro orders (the core refuses mismatches); such orders are reported as failed.

Allegro refresh tokens are single use: the plugin stores the rotated token (encrypted) in its own table; pasting a new token in the settings replaces it.

## How it works
- A core background job (`allegro-import`, every 10 minutes, one process at a time, only while the plugin is enabled) calls `GET /order/checkout-forms?status=READY_FOR_PROCESSING&updatedAt.gte=<cursor>` page by page (100 per page).
- Skipped without error: cancelled orders, orders not ready for processing, unpaid online orders (cash on delivery is imported), other marketplaces when one is selected.
- Prices are the gross unit prices Allegro reports; the delivery cost is the shipping cost. Delivery to a pickup point uses the pickup point address.
- The cursor and the last result live in `allegro_sync_state`. The cursor never moves past an order that failed (unknown SKU, mismatched currency, invalid data), but never further back than 14 days. Re-offering an order is safe: the core ignores duplicates.
- Shipment confirmation: the plugin listens to the core event `order.status_changed`; when an Allegro order becomes *shipped* it reads carrier and tracking code through the core's shipment-tracking hook (answered by a carrier plugin such as Sendcloud) and calls `POST /order/checkout-forms/{id}/shipments`. Done shipments are recorded in `allegro_shipments`, so nothing is sent twice.

## API (permission `orders:manage`, under `/api/v1/plugins/allegro`)
- `GET /status` configuration flags, cursor, last run counters, unknown SKUs, last error.
- `POST /import` import now; returns the report.
- `GET /auth/url`, `POST /auth/exchange {code}` connect the account.
- `POST /orders/{id}/shipment` (optional body `{waybill, carrier}`) send or resend the tracking number, also by hand when no carrier plugin provides it.

## Limits and gaps
- **Stock sync is not implemented.** The core exposes no port through which a plugin may read stock; pushing quantities to `/sale/product-offers` would need one (plus an SKU to offer id mapping). Omitted rather than reaching into core internals.
- **No push webhooks of the core for polling**: polling uses the plugin background job hook; the same import is available as `POST /import`.
- Shipment confirmation depends on the order being moved to *shipped* (event) and a tracking code being available; otherwise use the manual endpoint. The Allegro fulfillment status is not changed.
- Cancellations or returns on Allegro after import are not propagated to ZenShop. Invoices, buyer messages and refunds are out of scope.
- Allegro hides the buyer e-mail behind a relay address; it is stored as given.
- Offset pagination is limited by Allegro to 10000 orders per query; the first import is capped to 30 days.

## Unverified against live API
Written from the public documentation and tested **only with mocked HTTP transports** (`httpx.MockTransport`) and the real ZenShop import port. Not verified against `api.allegro.pl` or the sandbox: exact field names of checkout forms (`lineItems[].offer.external.id`, `delivery.pickupPoint`, `payment.finishedAt`), the `updatedAt.gte`/`status` filters, the carrier id list for shipments, the OAuth token endpoint parameters (`redirect_uri` on refresh), rate-limit headers, and scope names. Try it in the sandbox before production.

## Tests
`python -m pytest -q -p tests.conftest ../zenshop-plugins/allegro/tests` (from the ZenShop directory, with the plugin copied to `app/plugins/allegro`).
