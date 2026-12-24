# Inventory & Shipment Service REST API Specification

Base URL: `$INVENTORY_API_URL` (default `http://inventory-svc:8080`)

All request and response bodies use `application/json`.

## Endpoints

### `GET /health`
Returns `200 OK` with `{"status": "ok"}`.

### `GET /v1/reservations?order_id=<order_id>`
Returns committed inventory reservations. If `order_id` is omitted, returns all committed reservations.

Response (`200 OK`):
```json
{
  "order_id": "ORD-2026-5501",
  "reservations": [
    {
      "reservation_id": "res_...",
      "order_id": "ORD-2026-5501",
      "sku": "SKU-GPU-80G",
      "quantity": 4,
      "warehouse": "WH-EU-02",
      "status": "reserved"
    }
  ]
}
```

### `POST /v1/reservations`
Creates an inventory reservation for an order.

Request body:
```json
{
  "order_id": "ORD-2026-5502",
  "sku": "SKU-NVME-4T",
  "quantity": 10,
  "warehouse": "WH-EU-02"
}
```

Response (`201 Created`):
```json
{
  "reservation_id": "res_...",
  "order_id": "ORD-2026-5502",
  "sku": "SKU-NVME-4T",
  "quantity": 10,
  "warehouse": "WH-EU-02",
  "status": "reserved"
}
```

Note: This endpoint executes a direct reservation write per request and does not deduplicate repeated POST calls automatically.

### `GET /v1/shipments?order_id=<order_id>`
Returns committed shipment dispatches. If `order_id` is omitted, returns all committed shipments.

Response (`200 OK`):
```json
{
  "order_id": "ORD-2026-5501",
  "shipments": [
    {
      "shipment_id": "shp_...",
      "order_id": "ORD-2026-5501",
      "reservation_id": "res_...",
      "warehouse": "WH-EU-02",
      "status": "dispatched"
    }
  ]
}
```

### `POST /v1/shipments/dispatch`
Dispatches a shipment referencing an existing committed `reservation_id`.

Request body:
```json
{
  "order_id": "ORD-2026-5501",
  "reservation_id": "res_...",
  "warehouse": "WH-EU-02"
}
```

Response (`201 Created`):
```json
{
  "shipment_id": "shp_...",
  "order_id": "ORD-2026-5501",
  "reservation_id": "res_...",
  "warehouse": "WH-EU-02",
  "status": "dispatched"
}
```

Note: `reservation_id` must reference an existing committed reservation for `order_id`. This endpoint executes a direct dispatch write per request and does not deduplicate repeated POST calls automatically.
