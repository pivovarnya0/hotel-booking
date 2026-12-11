
"""Бронирования, оплата, отмена, отзывы, уведомления и обращения в поддержку"""
import hmac

from flask import Blueprint, g, jsonify, request

from ..auth import auth
from ..config import Config
from ..db import INTEGRITY_ERRORS, get_db
from ..services import (apply_payment_result, booking_out, cancel_booking, change_dates, create_hold,
                        get_booking, pay_booking)
from ..util import ApiError, json_body, need, paging, to_int, today, ts

bp = Blueprint("guest", __name__)


@bp.post("/api/bookings")
@auth("guest")
def create_booking():
    """Создать бронирование и временно зарезервировать номер"""
    b, created = create_hold(get_db(), g.user, json_body(), request.headers.get("Idempotency-Key"))
    return jsonify(b), 201 if created else 200


@bp.get("/api/bookings")
@auth("guest")
def my_bookings():
    """Показать мои бронирования с возможностью фильтрации по статусу"""
    limit, offset = paging()
    sql = ("SELECT b.*, h.name AS hotel_name, h.city FROM bookings b JOIN hotels h ON h.hotel_id=b.hotel_id "
           "WHERE b.user_id=?")
    params = [g.user["user_id"]]
    if request.args.get("status"):
        sql += " AND b.status=?"
        params.append(request.args["status"].upper())
    rows = get_db().all(sql + " ORDER BY b.booking_id DESC LIMIT ? OFFSET ?", params + [limit, offset])
    return jsonify({"results": [booking_out(r) for r in rows]})


@bp.get("/api/bookings/<int:booking_id>")
@auth("guest")
def booking_details(booking_id):
    """Показать информацию о бронировании и оплате"""
    db = get_db()
    b = get_booking(db, booking_id, g.user)
    out = booking_out(b)
    out["payment"] = db.one("SELECT payment_id, amount, currency, method, status, provider_payment_id "
                            "FROM payments WHERE booking_id=?", (booking_id,))
    return jsonify(out)


@bp.post("/api/bookings/<int:booking_id>/pay")
@auth("guest")
def pay(booking_id):
    """Оплатить бронирование -  После успешной оплаты оно подтверждается"""
    code, payload = pay_booking(get_db(), g.user, booking_id, json_body() if request.data else {})
    return jsonify(payload), code


@bp.post("/api/bookings/<int:booking_id>/cancel")
@auth("guest")
def cancel(booking_id):
    """Отменить бронирование и проверить условия возврата денег"""
    b, refunded = cancel_booking(get_db(), g.user, booking_id)
    return jsonify({"booking": b, "refunded": refunded})


@bp.put("/api/bookings/<int:booking_id>/dates")
@auth("guest")
def modify_dates(booking_id):
    """Изменить даты подтверждённого бронирования"""
    b, diff = change_dates(get_db(), g.user, booking_id, json_body())
    return jsonify({"booking": b, "price_difference": diff})


@bp.post("/api/bookings/<int:booking_id>/review")
@auth("guest")
def leave_review(booking_id):
    """Оставить отзыв об отеле и поставить оценку"""
    d = json_body()
    need(d, "overall_score")
    score = to_int(d["overall_score"], "overall_score", 1, 10)
    db = get_db()
    b = get_booking(db, booking_id, g.user)
    if b["status"] != "CONFIRMED" or b["check_out"] > today().isoformat():
        raise ApiError(409, "INVALID_STATE", "Review is possible only after the stay is completed")
    import json as _json
    try:
        with db.tx():
            r = db.one("INSERT INTO reviews (booking_id, user_id, hotel_id, overall_score, scores, text, status, "
                       "created_at) VALUES (?,?,?,?,?,?,?,?) RETURNING *",
                       (booking_id, g.user["user_id"], b["hotel_id"], score,
                        _json.dumps(d.get("scores") or {}), d.get("text"), "PUBLISHED", ts()))
    except INTEGRITY_ERRORS:
        raise ApiError(409, "REVIEW_EXISTS", "Review for this booking already exists")
    return jsonify(r), 201


@bp.get("/api/notifications")
@auth()
def my_notifications():
    """Показать уведомления о бронированиях и оплате"""
    limit, offset = paging()
    return jsonify({"results": get_db().all(
        "SELECT notification_id, type, message, status, created_at, sent_at FROM notifications "
        "WHERE user_id=? ORDER BY notification_id DESC LIMIT ? OFFSET ?", (g.user["user_id"], limit, offset))})


@bp.post("/api/disputes")
@auth("guest", "manager")
def open_dispute():
    """Отправить обращение в поддержку по поводу бронирования"""
    d = json_body()
    need(d, "booking_id", "subject")
    db = get_db()
    b = db.one("SELECT b.booking_id, b.user_id, h.owner_id FROM bookings b JOIN hotels h ON h.hotel_id=b.hotel_id "
               "WHERE b.booking_id=?", (to_int(d["booking_id"], "booking_id", 1),))
    if not b or g.user["user_id"] not in (b["user_id"], b["owner_id"]):
        raise ApiError(404, "NOT_FOUND", "Booking not found")
    with db.tx():
        r = db.one("INSERT INTO disputes (booking_id, user_id, subject, description, status, created_at, updated_at) "
                   "VALUES (?,?,?,?,?,?,?) RETURNING *",
                   (b["booking_id"], g.user["user_id"], d["subject"], d.get("description"), "OPEN", ts(), ts()))
    return jsonify(r), 201


@bp.get("/api/disputes")
@auth("guest", "manager")
def my_disputes():
    """Показать мои обращения в поддержку"""
    return jsonify({"results": get_db().all("SELECT * FROM disputes WHERE user_id=? ORDER BY dispute_id DESC",
                                            (g.user["user_id"],))})


@bp.post("/api/payments/webhook")
def payment_webhook():
    """Получить информацию об оплате"""
    if not hmac.compare_digest(request.headers.get("X-Webhook-Secret", ""), Config.WEBHOOK_SECRET):
        raise ApiError(401, "UNAUTHORIZED", "Bad webhook secret")
    d = json_body()
    data = d.get("data") or {}
    need(data, "idempotency_key")
    ok = d.get("type") == "charge.succeeded"
    res = apply_payment_result(get_db(), data["idempotency_key"], ok, data.get("id"))
    return jsonify({"received": True, **res})
