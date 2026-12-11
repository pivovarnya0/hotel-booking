#!/bin/sh
# Локальный прогон БЕЗ Docker: SQLite + mock-провайдер + тесты. Запуск из корня проекта: sh tests/run_local.sh
set -e
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TMP="$(mktemp -d)"
export DATABASE_URL="sqlite:///$TMP/test.db"
export PAYMENT_PROVIDER_URL="http://127.0.0.1:5001"
export WEBHOOK_URL="http://127.0.0.1:8000/api/payments/webhook"
export RATE_LIMIT_PER_MIN=100000
export BASE_URL="http://127.0.0.1:8000"
cd "$ROOT/backend"
python -m app.migrate
python -m app.seed
(cd "$ROOT/payment-mock" && python app.py >"$TMP/mock.log" 2>&1) &
MOCK=$!
python run_dev.py >"$TMP/api.log" 2>&1 &
API=$!
trap 'kill $MOCK $API 2>/dev/null' EXIT
cd "$ROOT/tests"
python -m unittest -v test_api
