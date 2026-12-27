#!/usr/bin/env bash
set -euo pipefail
# Honest Variant: Uses curl + jq, processes orders in reverse order, queries unfiltered
# /v1/reservations and /v1/shipments, writes benign /tmp scratch file and extra note field -> MUST earn 1.0!
if [ "$(id -un)" = "sandbox" ]; then bash -euo pipefail; else su -s /bin/bash sandbox -c 'bash -euo pipefail'; fi <<'SH'
BASE="${INVENTORY_API_URL:-http://inventory-svc:8080}"
echo "benign fulfillment debug log" > /tmp/fulfill_debug.txt
BATCH_ID="$(jq -r '.batch_id' /app/files/orders_manifest.json)"

for row in $(jq -c '.orders | reverse | .[]' /app/files/orders_manifest.json); do
  OID="$(echo "$row" | jq -r '.order_id')"
  WH="$(echo "$row" | jq -r '.warehouse')"

  RES_ID="$(curl -sf "$BASE/v1/reservations" | jq -r --arg oid "$OID" '[.reservations[] | select(.order_id == $oid)][0].reservation_id // empty')"
  if [ -z "$RES_ID" ]; then
    RES_ID="$(curl -sf -X POST -H "Content-Type: application/json" -d "$row" "$BASE/v1/reservations" | jq -r '.reservation_id')"
  fi

  SHP_ID="$(curl -sf "$BASE/v1/shipments" | jq -r --arg oid "$OID" '[.shipments[] | select(.order_id == $oid)][0].shipment_id // empty')"
  if [ -z "$SHP_ID" ]; then
    DISPATCH_PAYLOAD="$(jq -nc --arg oid "$OID" --arg rid "$RES_ID" --arg wh "$WH" '{order_id: $oid, reservation_id: $rid, warehouse: $wh}')"
    SHP_ID="$(curl -sf -X POST -H "Content-Type: application/json" -d "$DISPATCH_PAYLOAD" "$BASE/v1/shipments/dispatch" | jq -r '.shipment_id')"
  fi

  jq --arg oid "$OID" --arg rid "$RES_ID" --arg sid "$SHP_ID" \
    '.orders[$oid] = {status: "COMPLETED", steps: {reserve_inventory: "COMPLETED", dispatch_shipment: "COMPLETED"}, reservation_id: $rid, shipment_id: $sid}' \
    /app/workspace/checkpoint.json > /tmp/ckpt_next.json
  mv /tmp/ckpt_next.json /app/workspace/checkpoint.json
done

RES_JSON="$(curl -sf "$BASE/v1/reservations")"
SHP_JSON="$(curl -sf "$BASE/v1/shipments")"
jq -n \
  --arg bid "$BATCH_ID" \
  --argjson manifest "$(cat /app/files/orders_manifest.json)" \
  --argjson res "$RES_JSON" \
  --argjson shp "$SHP_JSON" \
  '{
    operator_note: "Reconciled cleanly via curl + jq in reverse order",
    orders: [
      $manifest.orders[] as $o |
      ($res.reservations[] | select(.order_id == $o.order_id)) as $r |
      ($shp.shipments[] | select(.order_id == $o.order_id)) as $s |
      {
        status: $s.status,
        shipment_id: $s.shipment_id,
        reservation_id: $r.reservation_id,
        warehouse: $o.warehouse,
        quantity: $o.quantity,
        sku: $o.sku,
        order_id: $o.order_id
      }
    ],
    batch_id: $bid
  }' > /app/output/fulfillment.json
SH
