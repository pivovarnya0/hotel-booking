
"""Кабинет владельца отеля: управление отелями, номерами и бронированиями"""
import json
from datetime import timedelta

from flask import Blueprint, g, jsonify, request

from ..auth import auth
from ..config import Config
from ..db import INTEGRITY_ERRORS, get_db
from ..services import booking_out, generate_inventory
from ..util import ApiError, json_body, need, paging, parse_date, to_int, to_num, today, ts

bp = Blueprint("manager", __name__)
PROPERTY_TYPES = ("hotel", "hostel", "apartment", "guest_house", "resort")
DEFAULT_POLICIES = {"free_cancellation_days": 1, "allow_date_change": True,
                    "check_in_from": "14:00", "check_out_until": "12:00"}


def _own_hotel(db, hotel_id):
    h = db.one("SELECT * FROM hotels WHERE hotel_id=? AND owner_id=?", (hotel_id, g.user["user_id"]))
    if not h:
        raise ApiError(404, "NOT_FOUND", "Hotel not found")
    return h


def _own_room_type(db, rt_id):
    rt = db.one("SELECT rt.* FROM room_types rt JOIN hotels h ON h.hotel_id=rt.hotel_id "
                "WHERE rt.room_type_id=? AND h.owner_id=?", (rt_id, g.user["user_id"]))
    if not rt:
        raise ApiError(404, "NOT_FOUND", "Room type not found")
    return rt


def _hotel_fields(d, partial=False):
    if not partial:
        need(d, "name", "address", "city")
    out = {}
    for f in ("name", "description", "address", "city"):
        if f in d:
            out[f] = d[f]
    if "property_type" in d:
        if d["property_type"] not in PROPERTY_TYPES:
            raise ApiError(400, "VALIDATION_ERROR", f"property_type must be one of {PROPERTY_TYPES}")
        out["property_type"] = d["property_type"]
    if "star_rating" in d:
        out["star_rating"] = to_int(d["star_rating"], "star_rating", 0, 5)
    for f in ("lat", "lng"):
        if d.get(f) is not None:
            out[f] = to_num(d[f], f)
    if "policies" in d:
        if not isinstance(d["policies"], dict):
            raise ApiError(400, "VALIDATION_ERROR", "policies must be an object")
        out["policies"] = json.dumps({**DEFAULT_POLICIES, **d["policies"]})
    return out


@bp.post("/api/manager/hotels")
@auth("manager")
def create_hotel():
    """Добавить отель и отправить его на проверку"""
    f = _hotel_fields(json_body())
    f.setdefault("policies", json.dumps(DEFAULT_POLICIES))
    f.update(owner_id=g.user["user_id"], status="PENDING", created_at=ts())
    db = get_db()
    with db.tx():
        h = db.one(f"INSERT INTO hotels ({','.join(f)}) VALUES ({','.join('?' * len(f))}) RETURNING *",
                   list(f.values()))
    return jsonify(h), 201


@bp.get("/api/manager/hotels")
@auth("manager")
def my_hotels():
    """Показать мои отели и типы номеров"""
    db = get_db()
    hotels = db.all("SELECT * FROM hotels WHERE owner_id=? ORDER BY hotel_id", (g.user["user_id"],))
    for h in hotels:
        h["room_types"] = db.all("SELECT * FROM room_types WHERE hotel_id=? ORDER BY room_type_id", (h["hotel_id"],))
    return jsonify({"results": hotels})


@bp.put("/api/manager/hotels/<int:hotel_id>")
@auth("manager")
def update_hotel(hotel_id):
    """Изменить информацию об отеле"""
    db = get_db()
    _own_hotel(db, hotel_id)
    f = _hotel_fields(json_body(), partial=True)
    if not f:
        raise ApiError(400, "VALIDATION_ERROR", "no fields to update")
    with db.tx():
        h = db.one(f"UPDATE hotels SET {','.join(k + '=?' for k in f)} WHERE hotel_id=? RETURNING *",
                   list(f.values()) + [hotel_id])
    return jsonify(h)


@bp.post("/api/manager/hotels/<int:hotel_id>/room-types")
@auth("manager")
def create_room_type(hotel_id):
    """Добавить тип номера и указать его параметры"""
    d = json_body()
    need(d, "name", "max_guests", "total_rooms", "base_price")
    db = get_db()
    _own_hotel(db, hotel_id)
    total = to_int(d["total_rooms"], "total_rooms", 1, 10000)
    price = to_num(d["base_price"], "base_price", 0)
    with db.tx():
        rt = db.one("INSERT INTO room_types (hotel_id, name, max_guests, amenities, total_rooms, base_price) "
                    "VALUES (?,?,?,?,?,?) RETURNING *",
                    (hotel_id, d["name"], to_int(d["max_guests"], "max_guests", 1, 20),
                     json.dumps(d.get("amenities") or []), total, price))
        generate_inventory(db, rt["room_type_id"], total, price)
    return jsonify(rt), 201


@bp.put("/api/manager/room-types/<int:rt_id>")
@auth("manager")
def update_room_type(rt_id):
    """Изменить параметры и цену номера"""
    d = json_body()
    db = get_db()
    rt = _own_room_type(db, rt_id)
    sets, params = [], []
    for f in ("name",):
        if f in d:
            sets.append(f + "=?")
            params.append(d[f])
    if "max_guests" in d:
        sets.append("max_guests=?")
        params.append(to_int(d["max_guests"], "max_guests", 1, 20))
    if "amenities" in d:
        sets.append("amenities=?")
        params.append(json.dumps(d["amenities"]))
    if "base_price" in d:
        sets.append("base_price=?")
        params.append(to_num(d["base_price"], "base_price", 0))
    delta = 0
    if "total_rooms" in d:
        new_total = to_int(d["total_rooms"], "total_rooms", 1, 10000)
        delta = new_total - rt["total_rooms"]
        sets.append("total_rooms=?")
        params.append(new_total)
    if not sets:
        raise ApiError(400, "VALIDATION_ERROR", "no fields to update")
    try:
        with db.tx():
            out = db.one(f"UPDATE room_types SET {','.join(sets)} WHERE room_type_id=? RETURNING *",
                         params + [rt_id])
            if delta:
                db.execute("UPDATE room_inventory SET available_count=available_count+?, version=version+1 "
                           "WHERE room_type_id=? AND date>=?", (delta, rt_id, today().isoformat()))
    except INTEGRITY_ERRORS:
        raise ApiError(409, "CONFLICT", "Cannot reduce total_rooms below the number of booked rooms")
    return jsonify(out)


@bp.put("/api/manager/room-types/<int:rt_id>/calendar")
@auth("manager")
def update_calendar(rt_id):
    """Изменить цены или закрыть даты для бронирования"""
    d = json_body()
    need(d, "from", "to")
    d1, d2 = parse_date(d["from"], "from"), parse_date(d["to"], "to")
    if d2 < d1 or (d2 - d1).days > 730:
        raise ApiError(400, "VALIDATION_ERROR", "invalid date range")
    sets, params = [], []
    if d.get("price") is not None:
        sets.append("price=?")
        params.append(to_num(d["price"], "price", 0))
    if "closed" in d:
        sets.append("is_closed=?")
        params.append(1 if d["closed"] else 0)
    if not sets:
        raise ApiError(400, "VALIDATION_ERROR", "provide price and/or closed")
    db = get_db()
    _own_room_type(db, rt_id)
    with db.tx():
        cur = db.execute(f"UPDATE room_inventory SET {','.join(sets)}, version=version+1 "
                         f"WHERE room_type_id=? AND date>=? AND date<=?",
                         params + [rt_id, d1.isoformat(), d2.isoformat()])
    return jsonify({"updated_days": cur.rowcount})


@bp.get("/api/manager/room-types/<int:rt_id>/calendar")
@auth("manager")
def get_calendar(rt_id):
    """Показать доступность номеров и цены"""
    db = get_db()
    _own_room_type(db, rt_id)
    d1 = parse_date(request.args.get("from", today().isoformat()), "from")
    d2 = parse_date(request.args.get("to", (d1 + timedelta(days=30)).isoformat()), "to")
    return jsonify({"results": db.all("SELECT date, available_count, price, is_closed FROM room_inventory "
                                      "WHERE room_type_id=? AND date>=? AND date<=? ORDER BY date",
                                      (rt_id, d1.isoformat(), d2.isoformat()))})


@bp.get("/api/manager/bookings")
@auth("manager")
def incoming_bookings():
    """Показать бронирования и информацию о гостях"""
    limit, offset = paging()
    sql = ("SELECT b.*, h.name AS hotel_name, rt.name AS room_name, u.name AS guest_name, u.email AS guest_email, "
           "u.phone AS guest_phone FROM bookings b JOIN hotels h ON h.hotel_id=b.hotel_id "
           "JOIN room_types rt ON rt.room_type_id=b.room_type_id JOIN users u ON u.user_id=b.user_id "
           "WHERE h.owner_id=?")
    params = [g.user["user_id"]]
    if request.args.get("hotel_id"):
        sql += " AND b.hotel_id=?"
        params.append(to_int(request.args["hotel_id"], "hotel_id"))
    if request.args.get("status"):
        sql += " AND b.status=?"
        params.append(request.args["status"].upper())
    rows = get_db().all(sql + " ORDER BY b.check_in DESC LIMIT ? OFFSET ?", params + [limit, offset])
    return jsonify({"results": [booking_out(r) for r in rows]})


@bp.get("/api/manager/stats")
@auth("manager")
def stats():
    """Показать статистику отеля и доходы"""
    db = get_db()
    hid = to_int(request.args.get("hotel_id"), "hotel_id")
    _own_hotel(db, hid)
    d2 = parse_date(request.args.get("to", today().isoformat()), "to")
    d1 = parse_date(request.args.get("from", (d2 - timedelta(days=30)).isoformat()), "from")
    if d2 < d1:
        raise ApiError(400, "VALIDATION_ERROR", "invalid period")
    rows = db.all("SELECT status, check_in, check_out, total_price FROM bookings WHERE hotel_id=? "
                  "AND check_in>=? AND check_in<=? AND status IN ('CONFIRMED','CANCELLED')",
                  (hid, d1.isoformat(), d2.isoformat()))
    conf = [r for r in rows if r["status"] == "CONFIRMED"]
    canc = [r for r in rows if r["status"] == "CANCELLED"]
    days = (d2 - d1).days + 1
    capacity = (db.val("SELECT COALESCE(SUM(total_rooms),0) FROM room_types WHERE hotel_id=?", (hid,)) or 0) * days
    sold = 0
    for r in conf:
        ci, co = parse_date(r["check_in"], "ci"), parse_date(r["check_out"], "co")
        sold += max(0, (min(co, d2 + timedelta(days=1)) - max(ci, d1)).days)
    return jsonify({"hotel_id": hid, "from": d1.isoformat(), "to": d2.isoformat(),
                    "confirmed_bookings": len(conf), "cancelled_bookings": len(canc),
                    "revenue": round(sum(float(r["total_price"]) for r in conf), 2),
                    "occupancy_percent": round(100 * sold / capacity, 1) if capacity else 0,
                    "cancellation_rate_percent": round(100 * len(canc) / len(rows), 1) if rows else 0})


@bp.post("/api/manager/reviews/<int:review_id>/reply")
@auth("manager")
def reply_review(review_id):
    """Ответить на отзыв гостя"""
    d = json_body()
    need(d, "text")
    db = get_db()
    r = db.one("SELECT r.review_id FROM reviews r JOIN hotels h ON h.hotel_id=r.hotel_id "
               "WHERE r.review_id=? AND h.owner_id=?", (review_id, g.user["user_id"]))
    if not r:
        raise ApiError(404, "NOT_FOUND", "Review not found")
    with db.tx():
        out = db.one("UPDATE reviews SET manager_reply=? WHERE review_id=? RETURNING *", (d["text"], review_id))
    return jsonify(out)
