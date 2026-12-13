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
