"""администратор: модерация, комиссии, промо, споры, мониторинг, выплаты"""
from flask import Blueprint, jsonify, request

from ..auth import auth
from ..db import INTEGRITY_ERRORS, get_db
from ..services import process_notifications, release_expired
from ..util import ApiError, json_body, need, now, paging, to_int, to_num, today, ts
from datetime import timedelta

bp = Blueprint("admin", __name__)


@bp.get("/api/admin/hotels")
@auth("admin")
def list_hotels():
    """Показать все отели с возможностью фильтрации по статусу"""
    limit, offset = paging()
    sql, params = "SELECT * FROM hotels", []
    if request.args.get("status"):
        sql += " WHERE status=?"
        params.append(request.args["status"].upper())
    return jsonify({"results": get_db().all(sql + " ORDER BY hotel_id DESC LIMIT ? OFFSET ?",
                                            params + [limit, offset])})


@bp.put("/api/admin/hotels/<int:hotel_id>/status")
@auth("admin")
def moderate_hotel(hotel_id):
    """Одобрить отель или отклонить его"""
    d = json_body()
    if d.get("status") not in ("APPROVED", "REJECTED"):
        raise ApiError(400, "VALIDATION_ERROR", "status must be APPROVED or REJECTED")
    db = get_db()
    with db.tx():
        h = db.one("UPDATE hotels SET status=? WHERE hotel_id=? RETURNING *", (d["status"], hotel_id))
    if not h:
        raise ApiError(404, "NOT_FOUND", "Hotel not found")
    return jsonify(h)


@bp.put("/api/admin/hotels/<int:hotel_id>/settings")
@auth("admin")
def hotel_settings(hotel_id):
    """Изменить комиссию платформы и настройки отеля в поиске"""
    d = json_body()
    sets, params = [], []
    if "commission_percent" in d:
        v = to_num(d["commission_percent"], "commission_percent", 0)
        if v > 100:
            raise ApiError(400, "VALIDATION_ERROR", "commission_percent must be <= 100")
        sets.append("commission_percent=?")
        params.append(v)
    if "ranking_boost" in d:
        sets.append("ranking_boost=?")
        params.append(to_int(d["ranking_boost"], "ranking_boost", 0, 100))
    if not sets:
        raise ApiError(400, "VALIDATION_ERROR", "nothing to update")
    db = get_db()
    with db.tx():
        h = db.one(f"UPDATE hotels SET {','.join(sets)} WHERE hotel_id=? RETURNING *", params + [hotel_id])
    if not h:
        raise ApiError(404, "NOT_FOUND", "Hotel not found")
    return jsonify(h)


@bp.put("/api/admin/reviews/<int:review_id>/status")
@auth("admin")
def moderate_review(review_id):
    """Опубликовать отзыв или скрыть его"""
    d = json_body()
    if d.get("status") not in ("PUBLISHED", "HIDDEN"):
        raise ApiError(400, "VALIDATION_ERROR", "status must be PUBLISHED or HIDDEN")
    db = get_db()
    with db.tx():
        r = db.one("UPDATE reviews SET status=? WHERE review_id=? RETURNING *", (d["status"], review_id))
    if not r:
        raise ApiError(404, "NOT_FOUND", "Review not found")
    return jsonify(r)


@bp.post("/api/admin/promotions")
@auth("admin")
def create_promo():
    """Создать промокод со скидкой"""
    d = json_body()
    need(d, "code", "discount_percent")
    pct = to_num(d["discount_percent"], "discount_percent", 0)
    if pct > 90:
        raise ApiError(400, "VALIDATION_ERROR", "discount_percent must be <= 90")
    db = get_db()
    try:
        with db.tx():
            p = db.one("INSERT INTO promotions (code, discount_percent, valid_until, is_active) VALUES (?,?,?,1) "
                       "RETURNING *", (str(d["code"]).strip().upper(), pct, d.get("valid_until")))
    except INTEGRITY_ERRORS:
        raise ApiError(409, "CONFLICT", "Promo code already exists")
    return jsonify(p), 201


@bp.get("/api/admin/promotions")
@auth("admin")
def list_promos():
    """Показать все промокоды"""
    return jsonify({"results": get_db().all("SELECT * FROM promotions ORDER BY promo_id DESC")})


@bp.get("/api/admin/disputes")
@auth("admin")
def list_disputes():
    """Показать все обращения и споры пользователей"""
    sql, params = "SELECT * FROM disputes", []
    if request.args.get("status"):
        sql += " WHERE status=?"
        params.append(request.args["status"].upper())
    return jsonify({"results": get_db().all(sql + " ORDER BY dispute_id DESC", params)})


@bp.put("/api/admin/disputes/<int:dispute_id>")
@auth("admin")
def resolve_dispute(dispute_id):
    """Изменить статус обращения и добавить решение"""
    d = json_body()
    if d.get("status") not in ("IN_PROGRESS", "RESOLVED"):
        raise ApiError(400, "VALIDATION_ERROR", "status must be IN_PROGRESS or RESOLVED")
    db = get_db()
    with db.tx():
        r = db.one("UPDATE disputes SET status=?, resolution=?, updated_at=? WHERE dispute_id=? RETURNING *",
                   (d["status"], d.get("resolution"), ts(), dispute_id))
    if not r:
        raise ApiError(404, "NOT_FOUND", "Dispute not found")
    return jsonify(r)


@bp.get("/api/admin/metrics")
@auth("admin")
def metrics():
    """Показать статистику системы и платежей"""
    db = get_db()
    by_status = {r["status"]: r["n"] for r in db.all("SELECT status, COUNT(*) AS n FROM bookings GROUP BY status")}
    return jsonify({
        "users": db.val("SELECT COUNT(*) FROM users"),
        "hotels": db.val("SELECT COUNT(*) FROM hotels"),
        "hotels_pending_moderation": db.val("SELECT COUNT(*) FROM hotels WHERE status='PENDING'"),
        "bookings_by_status": by_status,
        "active_holds": by_status.get("HOLD", 0),
        "revenue_confirmed": float(db.val("SELECT COALESCE(SUM(total_price),0) FROM bookings "
                                          "WHERE status='CONFIRMED'") or 0),
        "payments_pending": db.val("SELECT COUNT(*) FROM payments WHERE status='PENDING'"),
        "notifications_backlog": db.val("SELECT COUNT(*) FROM notifications WHERE status='PENDING'"),
        "open_disputes": db.val("SELECT COUNT(*) FROM disputes WHERE status IN ('OPEN','IN_PROGRESS')"),
        "database": "ok", "time": ts()})


@bp.get("/api/admin/payouts")
@auth("admin")
def payouts():
    """Показать доходы отелей, комиссию и выплаты"""
    rows = get_db().all(
        "SELECT h.hotel_id, h.name, h.commission_percent, COUNT(b.booking_id) AS bookings, "
        "COALESCE(SUM(b.total_price),0) AS gross FROM hotels h JOIN bookings b ON b.hotel_id=h.hotel_id "
        "WHERE b.status='CONFIRMED' AND b.check_out<=? GROUP BY h.hotel_id, h.name, h.commission_percent "
        "ORDER BY h.hotel_id", (today().isoformat(),))
    for r in rows:
        r["commission"] = round(r["gross"] * r["commission_percent"] / 100, 2)
        r["payout"] = round(r["gross"] - r["commission"], 2)
    return jsonify({"results": rows})


@bp.post("/api/admin/jobs/release-expired")
@auth("admin")
def run_release_job():
    """Освободить номера с истёкшим временем бронирования"""
    adv = to_int(request.args.get("advance_minutes"), "advance_minutes", 0, 100000, default=0)
    db = get_db()
    n = release_expired(db, now() + timedelta(minutes=adv))
    sent = process_notifications(db)
    return jsonify({"released": n, "notifications_sent": sent})
