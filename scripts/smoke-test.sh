#!/usr/bin/env bash
# Smoke test dell'endpoint System One (noul + choice + score).
set -euo pipefail

BASE_URL="${SYSTEMONE_URL:-http://127.0.0.1:11436}"
MODEL="${MODEL:-decider-2b}"
AUTH=()
[[ -n "${SYSTEM_ONE_API_KEY:-}" ]] && AUTH=(-H "Authorization: Bearer ${SYSTEM_ONE_API_KEY}")

echo "== /health =="
curl -fsS "${BASE_URL}/health"; echo

echo "== /v1/systemone (model=${MODEL}) =="
curl -fsS "${BASE_URL}/v1/systemone" "${AUTH[@]}" \
  -H 'Content-Type: application/json' \
  -d "{
    \"model\": \"${MODEL}\",
    \"state\": {\"ticket\": \"I was charged twice for order A-104. Please refund the duplicate today.\"},
    \"questions\": {
      \"refund_requested\": {\"type\": \"noul\", \"instructions\": \"Does the customer request a refund?\"},
      \"department\": {\"type\": \"choice\", \"instructions\": \"Which team should handle this?\", \"criteria\": {\"billing\": \"Charges, invoices, refunds\", \"shipping\": \"Delivery status\", \"other\": null}},
      \"urgency\": {\"type\": \"score\", \"instructions\": \"How urgent is the request?\", \"criteria\": [\"can wait\", \"this week\", \"today\"]}
    }
  }" | python3 -m json.tool

echo "== /v1/systemone (X-Service-Tier: urgent, solo presenza di usage.service_tier) =="
curl -fsS "${BASE_URL}/v1/systemone" "${AUTH[@]}" \
  -H 'Content-Type: application/json' \
  -H 'X-Service-Tier: urgent' \
  -d "{
    \"model\": \"${MODEL}\",
    \"state\": {\"ticket\": \"The parcel for order B-207 has not arrived yet.\"},
    \"questions\": {
      \"delivery_issue\": {\"type\": \"noul\", \"instructions\": \"Does the customer report a delivery problem?\"}
    }
  }" | python3 -c 'import json,sys; u=json.load(sys.stdin).get("usage",{}); assert "service_tier" in u, "usage.service_tier assente"; print("service_tier presente")'
