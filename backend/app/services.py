"""Бизнес-логика: двухфазное бронирование (HOLD -> CONFIRM), платежи, уведомления, фоновые задачи."""
import json
import logging
from datetime import timedelta

import requests

from .config import Config
from .db import DB, FOR_UPDATE, INTEGRITY_ERRORS
from .util import ApiError, now, today, ts

log = logging.getLogger("hotel")

GENIUS_DISCOUNT = {0: 0, 1: 10, 2: 15, 3: 20}      # скидки Genius-уровней, %
PAY_METHODS = ("card", "apple_pay", "google_pay", "local")
ACTIVE = ("HOLD", "CONFIRMED")


# ---------------------------------------------------------------- inventory
def lock_range(db, room_type_id, d_from, d_to):
    """Блокирует строки инвентаря [d_from, d_to) в детерминированном порядке (по дате)
    -> пессимистическая блокировка + отсутствие deadlock между конкурирующими транзакциями."""
    return db.all(
        "SELECT inventory_id, date, available_count, price, is_closed FROM room_inventory "
        "WHERE room_type_id=? AND date>=? AND date<? ORDER BY date" + FOR_UPDATE,
        (room_type_id, d_from.isoformat(), d_to.isoformat()))


def take_inventory(db, room_type_id, check_in, check_out):
    """Фаза 1: атомарно уменьшает available_count на 1 для каждой ночи. Вызывать внутри db.tx()."""
    rows = lock_range(db, room_type_id, check_in, check_out)
    nights = (check_out - check_in).days
    if len(rows) != nights or any(r["available_count"] <= 0 or r["is_closed"] for r in rows):
        raise ApiError(409, "NOT_AVAILABLE", "Room is not available for the selected dates")
    db.execute("UPDATE room_inventory SET available_count=available_count-1, version=version+1 "
               "WHERE room_type_id=? AND date>=? AND date<?",
               (room_type_id, check_in.isoformat(), check_out.isoformat()))
    return rows


def return_inventory(db, room_type_id, check_in, check_out):
    """Освобождение номера (отмена, истечение HOLD, неудачная оплата). Внутри db.tx()."""
    lock_range(db, room_type_id, check_in, check_out)
    db.execute("UPDATE room_inventory SET available_count=available_count+1, version=version+1 "
               "WHERE room_type_id=? AND date>=? AND date<?",
               (room_type_id, check_in.isoformat(), check_out.isoformat()))


def generate_inventory(db, room_type_id, total_rooms, base_price, start=None, days=None):
    """Создаёт календарь доступности. Пятница/суббота — наценка 20% (пример ценообразования по датам)."""
    start = start or today()
    rows = []
    for i in range(days or Config.INVENTORY_DAYS):
        d = start + timedelta(days=i)
        price = round(float(base_price) * (1.2 if d.weekday() in (4, 5) else 1.0), 2)
        rows.append((room_type_id, d.isoformat(), total_rooms, price))
    db.bulk_insert("room_inventory", ["room_type_id", "date", "available_count", "price"], rows,
                   conflict="ON CONFLICT (room_type_id, date) DO NOTHING")


def quote(db, rows, user, promo=None):
    """Итоговая цена: сумма по ночам минус лучшая из скидок (Genius или промокод, не суммируются)."""
    subtotal = sum(float(r["price"]) for r in rows)
    pct = GENIUS_DISCOUNT.get(int(user.get("genius_level") or 0), 0)
    if promo:
        p = db.one("SELECT discount_percent FROM promotions WHERE code=? AND is_active=1 "
                   "AND (valid_until IS NULL OR valid_until>=?)", (promo, today().isoformat()))
        if not p:
            raise ApiError(400, "INVALID_PROMO", "Promo code is invalid or expired")
        pct = max(pct, float(p["discount_percent"]))
    return round(subtotal * (1 - pct / 100), 2), pct


# ---------------------------------------------------------------- notifications (outbox)
def notify(db, user_id, ntype, message):
    db.execute("INSERT INTO notifications (user_id, type, message, status, created_at) VALUES (?,?,?,?,?)",
               (user_id, ntype, message, "PENDING", ts()))


def process_notifications(db, limit=50):
    """Notification Service: «отправляет» письма из outbox. Конкурентно безопасно (claim через UPDATE)."""
    sent = 0
    pending = db.all("SELECT n.notification_id, n.type, n.message, u.email FROM notifications n "
                     "JOIN users u ON u.user_id=n.user_id WHERE n.status='PENDING' "
                     "ORDER BY n.notification_id LIMIT ?", (limit,))
    for n in pending:
        with db.tx():
            cur = db.execute("UPDATE notifications SET status='SENT', sent_at=? "
                             "WHERE notification_id=? AND status='PENDING'", (ts(), n["notification_id"]))
            claimed = cur.rowcount == 1
        if claimed:
            log.info(json.dumps({"event": "notification_sent", "channel": "email", "to": n["email"],
                                 "type": n["type"], "message": n["message"]}, ensure_ascii=False))
            sent += 1
    return sent


# ---------------------------------------------------------------- bookings
def booking_out(b):
    b = dict(b)
    b.pop("idempotency_key", None)
    b["nights"] = (_d(b["check_out"]) - _d(b["check_in"])).days
    return b


def _d(v):
    from datetime import date
    return v if hasattr(v, "year") else date.fromisoformat(str(v))


def create_hold(db, user, data, idem_key):
    """Создание бронирования в статусе HOLD. Возвращает (booking, created: bool)."""
    from .util import need, stay_dates, to_int
    need(data, "room_type_id", "check_in", "check_out")
    ci, co = stay_dates(data)
    rt_id = to_int(data["room_type_id"], "room_type_id", 1)
    guests = to_int(data.get("guests"), "guests", 1, 20, default=1)
    promo = (data.get("promo_code") or "").strip().upper() or None

    def existing():
        return db.one("SELECT * FROM bookings WHERE user_id=? AND idempotency_key=?",
                      (user["user_id"], idem_key)) if idem_key else None

    ex = existing()
    if ex:
        return booking_out(ex), False
    rt = db.one("SELECT rt.room_type_id, rt.hotel_id, rt.max_guests, h.status AS hotel_status "
                "FROM room_types rt JOIN hotels h ON h.hotel_id=rt.hotel_id WHERE rt.room_type_id=?", (rt_id,))
    if not rt or rt["hotel_status"] != "APPROVED":
        raise ApiError(404, "NOT_FOUND", "Room type not found")
    if guests > rt["max_guests"]:
        raise ApiError(400, "VALIDATION_ERROR", f"Room fits at most {rt['max_guests']} guests")
    try:
        with db.tx():
            ex = existing()
            if ex:
                return booking_out(ex), False
            rows = take_inventory(db, rt_id, ci, co)          # SELECT ... FOR UPDATE + UPDATE
            total, _ = quote(db, rows, user, promo)
            t = ts()
            b = db.one("INSERT INTO bookings (user_id, room_type_id, hotel_id, check_in, check_out, guests_count, "
                       "total_price, status, hold_expires_at, promo_code, idempotency_key, created_at, updated_at) "
                       "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) RETURNING *",
                       (user["user_id"], rt_id, rt["hotel_id"], ci.isoformat(), co.isoformat(), guests, total,
                        "HOLD", ts(now() + timedelta(minutes=Config.HOLD_TTL_MINUTES)), promo, idem_key, t, t))
    except INTEGRITY_ERRORS:
        ex = existing()
        if ex:
            return booking_out(ex), False
        raise ApiError(409, "CONFLICT", "Booking conflict, please retry")
    return booking_out(b), True


def get_booking(db, booking_id, user=None, for_update=False):
    b = db.one("SELECT * FROM bookings WHERE booking_id=?" + (FOR_UPDATE if for_update else ""), (booking_id,))
    if not b or (user and b["user_id"] != user["user_id"]):
        raise ApiError(404, "NOT_FOUND", "Booking not found")
    return b


# ---------------------------------------------------------------- payment provider
class PaymentUnavailable(Exception):
    pass


def provider_post(path, payload):
    try:
        r = requests.post(Config.PAYMENT_PROVIDER_URL + path, json=payload, timeout=Config.PAYMENT_TIMEOUT)
        return r.json()
    except (requests.Timeout, requests.ConnectionError, ValueError) as e:
        raise PaymentUnavailable(str(e))


def pay_booking(db, user, booking_id, data):
    """Фаза 2: оплата -> CONFIRMED. Возвращает (http_status, payload)."""
    method = data.get("payment_method", "card")
    token = data.get("payment_token", "tok_visa")      # токен карты; сами реквизиты не хранятся (PCI-DSS)
    if method not in PAY_METHODS:
        raise ApiError(400, "VALIDATION_ERROR", f"payment_method must be one of {PAY_METHODS}")
    b = get_booking(db, booking_id, user)
    if b["status"] == "CONFIRMED":                       # идемпотентность: повтор не списывает деньги заново
        pay = db.one("SELECT * FROM payments WHERE booking_id=?", (booking_id,))
        return 200, {"booking": booking_out(b), "payment": pay}
    if b["status"] != "HOLD":
        raise ApiError(409, "INVALID_STATE", f"Booking is {b['status']}, payment is not possible")
    if b["hold_expires_at"] < ts():
        raise ApiError(409, "HOLD_EXPIRED", "Hold has expired, create a new booking")

    idem = f"booking-{booking_id}"
    with db.tx():
        pay = db.one("SELECT * FROM payments WHERE idempotency_key=?", (idem,))
        if not pay:
            pay = db.one("INSERT INTO payments (booking_id, amount, currency, method, provider, idempotency_key, "
                         "status, created_at) VALUES (?,?,?,?,?,?,?,?) RETURNING *",
                         (booking_id, b["total_price"], Config.DEFAULT_CURRENCY, method, "mock-pay", idem,
                          "PENDING", ts()))
            db.execute("UPDATE bookings SET payment_id=?, updated_at=? WHERE booking_id=?",
                       (pay["payment_id"], ts(), booking_id))
    try:                                                 # сетевой вызов — вне транзакции БД
        res = provider_post("/v1/charges", {"amount": float(b["total_price"]), "currency": Config.DEFAULT_CURRENCY,
                                            "method": method, "token": token, "idempotency_key": idem})
    except PaymentUnavailable:
        return 202, {"status": "PAYMENT_PENDING", "booking": booking_out(get_booking(db, booking_id)),
                     "message": "Provider did not answer in time; booking stays on HOLD, "
                                "result will arrive via webhook"}
    ok = res.get("status") == "succeeded"
    outcome = apply_payment_result(db, idem, ok, res.get("id"))
    booking = booking_out(get_booking(db, booking_id))
    pay = db.one("SELECT * FROM payments WHERE idempotency_key=?", (idem,))
    if ok:
        return 200, {"booking": booking, "payment": pay, "refunded": bool(outcome.get("refunded"))}
    return 402, {"error": {"code": "PAYMENT_FAILED", "message": res.get("failure_reason", "declined")},
                 "booking": booking, "payment": pay}


def apply_payment_result(db, idem_key, ok, provider_payment_id):
    """Общая точка для синхронного ответа и webhook'а. Идемпотентна по состоянию платежа."""
    needs_refund = None
    with db.tx():
        pay = db.one("SELECT * FROM payments WHERE idempotency_key=?" + FOR_UPDATE, (idem_key,))
        if not pay:
            raise ApiError(404, "NOT_FOUND", "Payment not found")
        if pay["status"] != "PENDING":
            return {"noop": True}
        b = get_booking(db, pay["booking_id"], for_update=True)
        ci, co = _d(b["check_in"]), _d(b["check_out"])
        if ok:
            if b["status"] == "HOLD":
                pass
            elif b["status"] == "EXPIRED":
                try:                                     # платёж пришёл после истечения HOLD — пробуем взять номер заново
                    take_inventory(db, b["room_type_id"], ci, co)
                except ApiError:
                    needs_refund = pay
            else:                                        # CANCELLED / CONFIRMED-без-платежа и т.п.
                needs_refund = pay
            db.execute("UPDATE payments SET status='SUCCEEDED', provider_payment_id=? WHERE payment_id=?",
                       (provider_payment_id, pay["payment_id"]))
            if not needs_refund:
                db.execute("UPDATE bookings SET status='CONFIRMED', hold_expires_at=NULL, updated_at=? "
                           "WHERE booking_id=?", (ts(), b["booking_id"]))
                notify(db, b["user_id"], "BOOKING_CONFIRMED", f"Бронирование #{b['booking_id']} подтверждено")
        else:
            db.execute("UPDATE payments SET status='FAILED' WHERE payment_id=?", (pay["payment_id"],))
            if b["status"] == "HOLD":
                return_inventory(db, b["room_type_id"], ci, co)
                db.execute("UPDATE bookings SET status='CANCELLED', updated_at=? WHERE booking_id=?",
                           (ts(), b["booking_id"]))
                notify(db, b["user_id"], "PAYMENT_FAILED",
                       f"Оплата бронирования #{b['booking_id']} не прошла, номер освобождён")
    if needs_refund:                                     # компенсационный сценарий: возврат платежа
        refunded = refund_payment(db, needs_refund["payment_id"], provider_payment_id)
        return {"refunded": refunded}
    return {}


def refund_payment(db, payment_id, provider_payment_id=None):
    pay = db.one("SELECT * FROM payments WHERE payment_id=?", (payment_id,))
    try:
        provider_post("/v1/refunds", {"idempotency_key": f"refund-{pay['booking_id']}",
                                      "charge_id": provider_payment_id or pay["provider_payment_id"],
                                      "amount": float(pay["amount"])})
    except PaymentUnavailable:
        log.error(json.dumps({"event": "refund_failed", "payment_id": payment_id}))
        return False
    with db.tx():
        db.execute("UPDATE payments SET status='REFUNDED' WHERE payment_id=?", (payment_id,))
        b = get_booking(db, pay["booking_id"])
        notify(db, b["user_id"], "PAYMENT_REFUNDED", f"Платёж по бронированию #{b['booking_id']} возвращён")
    return True


def cancel_booking(db, user, booking_id):
    b = get_booking(db, booking_id, user)
    if b["status"] not in ACTIVE:
        raise ApiError(409, "INVALID_STATE", f"Booking is already {b['status']}")
    refund, refunded = False, False
    pay = db.one("SELECT * FROM payments WHERE booking_id=?", (booking_id,))
    if b["status"] == "CONFIRMED" and pay and pay["status"] == "SUCCEEDED":
        hotel = db.one("SELECT policies FROM hotels WHERE hotel_id=?", (b["hotel_id"],))
        days = int((hotel["policies"] or {}).get("free_cancellation_days", 1))
        refund = (_d(b["check_in"]) - today()).days >= days    # бесплатная отмена по политике отеля
        if refund:
            try:
                provider_post("/v1/refunds", {"idempotency_key": f"refund-{booking_id}",
                                              "charge_id": pay["provider_payment_id"],
                                              "amount": float(pay["amount"])})
            except PaymentUnavailable:
                raise ApiError(502, "PAYMENT_PROVIDER_ERROR", "Refund failed, booking was not cancelled")
            refunded = True
    with db.tx():
        b = get_booking(db, booking_id, user, for_update=True)
        if b["status"] not in ACTIVE:
            raise ApiError(409, "INVALID_STATE", f"Booking is already {b['status']}")
        return_inventory(db, b["room_type_id"], _d(b["check_in"]), _d(b["check_out"]))
        db.execute("UPDATE bookings SET status='CANCELLED', updated_at=? WHERE booking_id=?", (ts(), booking_id))
        if refunded:
            db.execute("UPDATE payments SET status='REFUNDED' WHERE booking_id=?", (booking_id,))
        notify(db, b["user_id"], "BOOKING_CANCELLED", f"Бронирование #{booking_id} отменено"
               + (", средства возвращены" if refunded else ""))
    return booking_out(get_booking(db, booking_id)), refunded


def change_dates(db, user, booking_id, data):
    """Изменение дат подтверждённой брони (если политика отеля позволяет)."""
    from .util import need, stay_dates
    need(data, "check_in", "check_out")
    ci, co = stay_dates(data)
    b = get_booking(db, booking_id, user)
    if b["status"] != "CONFIRMED":
        raise ApiError(409, "INVALID_STATE", "Only CONFIRMED bookings can change dates")
    hotel = db.one("SELECT policies FROM hotels WHERE hotel_id=?", (b["hotel_id"],))
    if not (hotel["policies"] or {}).get("allow_date_change", True):
        raise ApiError(403, "POLICY_VIOLATION", "Hotel policy does not allow changing dates")
    with db.tx():
        b = get_booking(db, booking_id, user, for_update=True)
        if b["status"] != "CONFIRMED":
            raise ApiError(409, "INVALID_STATE", "Only CONFIRMED bookings can change dates")
        old_ci, old_co = _d(b["check_in"]), _d(b["check_out"])
        lock_range(db, b["room_type_id"], min(ci, old_ci), max(co, old_co))
        return_inventory(db, b["room_type_id"], old_ci, old_co)
        rows = take_inventory(db, b["room_type_id"], ci, co)    # при нехватке -> ROLLBACK всей операции
        total, _ = quote(db, rows, user, b["promo_code"])
        db.execute("UPDATE bookings SET check_in=?, check_out=?, total_price=?, updated_at=? WHERE booking_id=?",
                   (ci.isoformat(), co.isoformat(), total, ts(), booking_id))
        notify(db, b["user_id"], "BOOKING_CHANGED", f"Даты бронирования #{booking_id} изменены")
        diff = round(total - float(b["total_price"]), 2)
    return booking_out(get_booking(db, booking_id)), diff


# ---------------------------------------------------------------- background jobs
def release_expired(db, ref_time=None):
    """Фоновый job: HOLD с истёкшим TTL -> EXPIRED и возврат номера в инвентарь."""
    ref = ts(ref_time or now())
    ids = [r["booking_id"] for r in db.all("SELECT booking_id FROM bookings WHERE status='HOLD' "
                                           "AND hold_expires_at < ? ORDER BY booking_id", (ref,))]
    released = 0
    for bid in ids:
        with db.tx():
            b = get_booking(db, bid, for_update=True)
            if b["status"] != "HOLD" or b["hold_expires_at"] >= ref:
                continue
            return_inventory(db, b["room_type_id"], _d(b["check_in"]), _d(b["check_out"]))
            db.execute("UPDATE bookings SET status='EXPIRED', updated_at=? WHERE booking_id=?", (ts(), bid))
            notify(db, b["user_id"], "HOLD_EXPIRED", f"Время удержания бронирования #{bid} истекло")
            released += 1
    return released


def start_workers():
    import threading
    import time

    def loop():
        db, last_sweep = None, 0.0
        while True:
            try:
                db = db or DB()
                process_notifications(db)
                if time.time() - last_sweep >= Config.HOLD_SWEEP_INTERVAL:
                    n = release_expired(db)
                    last_sweep = time.time()
                    if n:
                        log.info(json.dumps({"event": "holds_released", "count": n}))
                db.conn.commit()        # не держать открытую транзакцию между итерациями (PostgreSQL)
            except Exception as e:      # noqa
                log.error(json.dumps({"event": "worker_error", "error": str(e)}))
                if db:
                    db.close()
                db = None
            time.sleep(Config.NOTIFY_INTERVAL)

    threading.Thread(target=loop, daemon=True, name="background-worker").start()
