#!/bin/sh
# Drives the shop API. Used with: unbroken record checkout --run "sh scenario.sh"
set -e
URL="${UNBROKEN_URL:-http://127.0.0.1:8000}"
curl -s "$URL/products" > /dev/null
ORDER=$(curl -s -X POST "$URL/orders" -H 'content-type: application/json' -d '{"product_id": 1, "quantity": 2}')
ID=$(echo "$ORDER" | python3 -c 'import json,sys; print(json.load(sys.stdin)["id"])')
curl -s "$URL/orders/$ID" > /dev/null
curl -s -X POST "$URL/orders" -H 'content-type: application/json' -d '{"product_id": 2, "quantity": 5}' > /dev/null
curl -s -X POST "$URL/orders" -H 'content-type: application/json' -d '{"product_id": 9, "quantity": 1}' > /dev/null
curl -s -X POST "$URL/orders" -H 'content-type: application/json' -d '{"product_id": 1, "quantity": 0}' > /dev/null
curl -s "$URL/products" > /dev/null
