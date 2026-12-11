"""Mock внешнего платёжного провайдера (имитация Stripe-подобного API).

Поведение определяется «токеном карты» (payment_token):
  tok_visa (любой другой) -> платёж успешен
  tok_fail                -> отказ (card_declined), HTTP 402
  tok_timeout             -> ответ задерживается на DELAY сек (бэкенд сдаётся по таймауту),
                             затем провайдер присылает webhook charge.succeeded
Идемпотентность: повторный запрос с тем же idempotency_key возвращает прежний результат.
Webhook'и отправляются на WEBHOOK_URL с заголовком X-Webhook-Secret.
"""
import os
import threading
import time
import uuid

import requests
from flask import Flask, jsonify, request

app = Flask(__name__)
WEBHOOK_URL = os.getenv("WEBHOOK_URL", "http://localhost:8000/api/payments/webhook")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "webhook-secret")
DELAY = float(os.getenv("TIMEOUT_DELAY_SECONDS", "4.5"))

_store, _lock = {}, threading.Lock()


def _webhook(event_type, charge, delay=0.3):
    def send():
        time.sleep(delay)
        try:
            requests.post(WEBHOOK_URL, json={"event_id": "evt_" + uuid.uuid4().hex[:12], "type": event_type,
                                             "data": charge},
                          headers={"X-Webhook-Secret": WEBHOOK_SECRET}, timeout=5)
        except requests.RequestException as e:
            print("webhook delivery failed:", e, flush=True)
    threading.Thread(target=send, daemon=True).start()


@app.get("/health")
def health():
    return jsonify({"status": "ok"})


@app.post("/v1/charges")
def charge():
    d = request.get_json(silent=True) or {}
    key = d.get("idempotency_key")
    if not key or "amount" not in d:
        return jsonify({"error": "idempotency_key and amount are required"}), 400
    with _lock:
        if key in _store:                                   # идемпотентный повтор
            code, body = _store[key]
            return jsonify(body), code
    token = d.get("token", "tok_visa")
    charge_obj = {"id": "ch_" + uuid.uuid4().hex[:14], "idempotency_key": key, "amount": d["amount"],
                  "currency": d.get("currency", "USD"), "method": d.get("method", "card")}
    if token == "tok_fail":
        charge_obj.update(status="failed", failure_reason="card_declined")
        code, event = 402, "charge.failed"
    else:
        charge_obj.update(status="succeeded")
        code, event = 200, "charge.succeeded"
    with _lock:
        _store[key] = (code, charge_obj)
    if token == "tok_timeout":
        _webhook(event, charge_obj, delay=DELAY + 0.5)       # webhook приходит уже ПОСЛЕ таймаута бэкенда
        time.sleep(DELAY)                                   # имитация зависшего провайдера
    else:
        _webhook(event, charge_obj)
    return jsonify(charge_obj), code


@app.post("/v1/refunds")
def refund():
    d = request.get_json(silent=True) or {}
    key = d.get("idempotency_key")
    if not key:
        return jsonify({"error": "idempotency_key is required"}), 400
    with _lock:
        if key not in _store:
            _store[key] = (200, {"id": "re_" + uuid.uuid4().hex[:14], "status": "succeeded",
                                 "charge_id": d.get("charge_id"), "amount": d.get("amount")})
        code, body = _store[key]
    return jsonify(body), code


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5001")), threaded=True)
