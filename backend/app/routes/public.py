
"""Регистрация, вход, поиск отелей, просмотр информации и избранное"""
import json
import re
import time

from flask import Blueprint, g, jsonify, request

from ..auth import auth, hash_password, make_token, verify_password, USER_COLS
from ..config import Config
from ..db import INTEGRITY_ERRORS, get_db
from ..util import ApiError, json_body, need, now, paging, stay_dates, to_int, to_num, ts

bp = Blueprint("public", __name__)
_cache = {}


@bp.get("/api/health")
def health():
    """Проверить работу системы"""
    get_db().val("SELECT 1")
    return jsonify({"status": "ok", "time": ts()})


# ------------------------------------------------------------------ auth
@bp.post("/api/auth/register")
def register():
    """Зарегистрировать нового пользователя"""
    d = json_body()
    need(d, "email", "password", "name")
    email = str(d["email"]).strip().lower()
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
        raise ApiError(400, "VALIDATION_ERROR", "invalid email")
    if len(str(d["password"])) < 6:
        raise ApiError(400, "VALIDATION_ERROR", "password must be at least 6 characters")
    role = d.get("role", "guest")
    if role not in ("guest", "manager"):
        raise ApiError(400, "VALIDATION_ERROR", "role must be guest or manager")
    db = get_db()
    try:
        with db.tx():
            u = db.one(f"INSERT INTO users (email, password_hash, name, phone, role, genius_level, created_at) "
                       f"VALUES (?,?,?,?,?,0,?) RETURNING {USER_COLS}",
                       (email, hash_password(str(d["password"])), d["name"], d.get("phone"), role, ts()))
    except INTEGRITY_ERRORS:
        raise ApiError(409, "EMAIL_TAKEN", "User with this email already exists")
    return jsonify({"user": u, "token": make_token(u)}), 201


@bp.post("/api/auth/login")
def login():
    """Войти в аккаунт по электронной почте и паролю"""
    d = json_body()
    need(d, "email", "password")
    row = get_db().one("SELECT * FROM users WHERE email=?", (str(d["email"]).strip().lower(),))
    if not row or not verify_password(row["password_hash"], str(d["password"])):
        raise ApiError(401, "INVALID_CREDENTIALS", "Wrong email or password")
    u = {k: row[k] for k in ("user_id", "email", "name", "phone", "role", "genius_level")}
    return jsonify({"user": u, "token": make_token(u)})


@bp.get("/api/users/me")
@auth()
def me():
    """Показать информацию о моём аккаунте"""
    return jsonify(g.user)


# ------------------------------------------------------------------ search
def _ratings(db, hotel_ids):
    if not hotel_ids:
        return {}
    ph = ",".join("?" * len(hotel_ids))
    rows = db.all(f"SELECT hotel_id, AVG(overall_score) AS avg_score, COUNT(*) AS cnt FROM reviews "
                  f"WHERE status='PUBLISHED' AND hotel_id IN ({ph}) GROUP BY hotel_id", hotel_ids)
    return {r["hotel_id"]: (round(r["avg_score"], 1), r["cnt"]) for r in rows}


@bp.get("/api/hotels/search")
def search():
    """Найти отели по городу, датам и цене"""
    a = request.args
    key = request.query_string.decode()
    if Config.SEARCH_CACHE_TTL:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < Config.SEARCH_CACHE_TTL:
            return jsonify(hit[1])
    db = get_db()
    guests = to_int(a.get("guests"), "guests", 1, 20, default=1)
    limit, offset = paging()
    has_dates = bool(a.get("check_in") or a.get("check_out"))
    if has_dates:
        ci, co = stay_dates(a)
        nights = (co - ci).days

    sql = ("SELECT h.hotel_id, h.name AS hotel_name, h.city, h.address, h.lat, h.lng, h.star_rating, "
           "h.property_type, h.ranking_boost, rt.room_type_id, rt.name AS room_name, rt.max_guests, "
           "rt.amenities, rt.base_price FROM hotels h JOIN room_types rt ON rt.hotel_id=h.hotel_id "
           "WHERE h.status='APPROVED' AND rt.max_guests>=?")
    params = [guests]
    if a.get("city"):
        sql += " AND LOWER(h.city)=?"
        params.append(a["city"].strip().lower())
    if a.get("q"):
        sql += " AND (LOWER(h.name) LIKE ? OR LOWER(h.address) LIKE ? OR LOWER(h.city) LIKE ?)"
        params += ["%" + a["q"].strip().lower() + "%"] * 3
    if a.get("stars"):
        sql += " AND h.star_rating>=?"
        params.append(to_int(a["stars"], "stars", 1, 5))
    if a.get("property_type"):
        sql += " AND h.property_type=?"
        params.append(a["property_type"])
    rows = db.all(sql, params)

    avail = {}
    if has_dates and rows:
        ids = sorted({r["room_type_id"] for r in rows})
        ph = ",".join("?" * len(ids))
        for r in db.all(f"SELECT room_type_id, COUNT(*) AS n, MIN(available_count) AS min_av, "
                        f"MAX(is_closed) AS closed, SUM(price) AS total FROM room_inventory "
                        f"WHERE date>=? AND date<? AND room_type_id IN ({ph}) GROUP BY room_type_id",
                        [ci.isoformat(), co.isoformat()] + ids):
            if r["n"] == nights and r["min_av"] > 0 and not r["closed"]:
                avail[r["room_type_id"]] = r["total"]

    min_p = to_num(a["min_price"], "min_price", 0) if a.get("min_price") else None
    max_p = to_num(a["max_price"], "max_price", 0) if a.get("max_price") else None
    wanted = a.getlist("amenity")
    hotels = {}
    for r in rows:
        if has_dates:
            if r["room_type_id"] not in avail:
                continue
            total = round(float(avail[r["room_type_id"]]), 2)
            per_night = round(total / nights, 2)
        else:
            total, per_night = None, float(r["base_price"])
        if (min_p is not None and per_night < min_p) or (max_p is not None and per_night > max_p):
            continue
        if any(w not in (r["amenities"] or []) for w in wanted):
            continue
        h = hotels.setdefault(r["hotel_id"], {
            "hotel_id": r["hotel_id"], "name": r["hotel_name"], "city": r["city"], "address": r["address"],
            "lat": r["lat"], "lng": r["lng"], "star_rating": r["star_rating"],
            "property_type": r["property_type"], "_boost": r["ranking_boost"], "rooms": []})
        h["rooms"].append({"room_type_id": r["room_type_id"], "name": r["room_name"], "max_guests": r["max_guests"],
                           "amenities": r["amenities"], "price_per_night": per_night, "price_total": total})
    ratings = _ratings(db, list(hotels))
    out = []
    for h in hotels.values():
        h["min_price_per_night"] = min(x["price_per_night"] for x in h["rooms"])
        h["rating"], h["reviews_count"] = ratings.get(h["hotel_id"], (None, 0))
        out.append(h)
    sort = a.get("sort", "recommended")
    if sort == "price":
        out.sort(key=lambda h: h["min_price_per_night"])
    elif sort == "rating":
        out.sort(key=lambda h: -(h["rating"] or 0))
    else:
        out.sort(key=lambda h: (-h["_boost"], -(h["rating"] or 0), h["min_price_per_night"]))
    for h in out:
        h.pop("_boost")
    result = {"count": len(out), "results": out[offset:offset + limit]}
    if Config.SEARCH_CACHE_TTL:
        _cache[key] = (time.time(), result)
    return jsonify(result)


# ------------------------------------------------------------------ hotel card
@bp.get("/api/hotels/compare")
def compare():
    """Сравнить отели по цене, рейтингу и удобствам"""
    try:
        ids = [int(x) for x in request.args.get("ids", "").split(",") if x]
    except ValueError:
        raise ApiError(400, "VALIDATION_ERROR", "ids must be a comma-separated list of integers")
    if not 2 <= len(ids) <= 5:
        raise ApiError(400, "VALIDATION_ERROR", "provide from 2 to 5 hotel ids")
    db = get_db()
    ph = ",".join("?" * len(ids))
    hotels = db.all(f"SELECT hotel_id, name, city, star_rating, property_type, policies FROM hotels "
                    f"WHERE status='APPROVED' AND hotel_id IN ({ph})", ids)
    ratings = _ratings(db, ids)
    rts = db.all(f"SELECT hotel_id, amenities, base_price, max_guests FROM room_types WHERE hotel_id IN ({ph})", ids)
    for h in hotels:
        mine = [r for r in rts if r["hotel_id"] == h["hotel_id"]]
        h["min_price_per_night"] = min((r["base_price"] for r in mine), default=None)
        h["max_guests"] = max((r["max_guests"] for r in mine), default=None)
        h["amenities"] = sorted({x for r in mine for x in (r["amenities"] or [])})
        h["rating"], h["reviews_count"] = ratings.get(h["hotel_id"], (None, 0))
    return jsonify({"hotels": hotels})


@bp.get("/api/hotels/<int:hotel_id>")
def hotel_card(hotel_id):
    """Показать информацию об отеле, номерах и отзывах"""
    db = get_db()
    h = db.one("SELECT hotel_id, name, description, address, city, property_type, lat, lng, star_rating, policies "
               "FROM hotels WHERE hotel_id=? AND status='APPROVED'", (hotel_id,))
    if not h:
        raise ApiError(404, "NOT_FOUND", "Hotel not found")
    h["room_types"] = db.all("SELECT room_type_id, name, max_guests, amenities, base_price FROM room_types "
                             "WHERE hotel_id=? ORDER BY room_type_id", (hotel_id,))
    h["rating"], h["reviews_count"] = _ratings(db, [hotel_id]).get(hotel_id, (None, 0))
    h["recent_reviews"] = db.all("SELECT review_id, overall_score, text, manager_reply, created_at FROM reviews "
                                 "WHERE hotel_id=? AND status='PUBLISHED' ORDER BY review_id DESC LIMIT 5",
                                 (hotel_id,))
    return jsonify(h)


@bp.get("/api/hotels/<int:hotel_id>/reviews")
def hotel_reviews(hotel_id):
    """Показать отзывы гостей об отеле"""
    limit, offset = paging()
    rows = get_db().all("SELECT review_id, overall_score, scores, text, manager_reply, created_at FROM reviews "
                        "WHERE hotel_id=? AND status='PUBLISHED' ORDER BY review_id DESC LIMIT ? OFFSET ?",
                        (hotel_id, limit, offset))
    return jsonify({"results": rows})


@bp.get("/api/room-types/<int:rt_id>/availability")
def availability(rt_id):
    """Проверить наличие свободных номеров"""
    ci, co = stay_dates(request.args)
    db = get_db()
    rt = db.one("SELECT rt.room_type_id FROM room_types rt JOIN hotels h ON h.hotel_id=rt.hotel_id "
                "WHERE rt.room_type_id=? AND h.status='APPROVED'", (rt_id,))
    if not rt:
        raise ApiError(404, "NOT_FOUND", "Room type not found")
    rows = db.all("SELECT date, available_count, price, is_closed FROM room_inventory "
                  "WHERE room_type_id=? AND date>=? AND date<? ORDER BY date",
                  (rt_id, ci.isoformat(), co.isoformat()))
    nights = (co - ci).days
    ok = len(rows) == nights and all(r["available_count"] > 0 and not r["is_closed"] for r in rows)
    return jsonify({"room_type_id": rt_id, "available": ok, "nights": rows,
                    "min_available": min((r["available_count"] for r in rows), default=0)})


# ------------------------------------------------------------------ wishlist
@bp.get("/api/wishlist")
@auth("guest")
def wishlist_list():
    """Показать мои избранные отели"""
    return jsonify({"results": get_db().all(
        "SELECT h.hotel_id, h.name, h.city, h.star_rating, w.created_at FROM wishlist w "
        "JOIN hotels h ON h.hotel_id=w.hotel_id WHERE w.user_id=? ORDER BY w.created_at DESC", (g.user["user_id"],))})


@bp.post("/api/wishlist")
@auth("guest")
def wishlist_add():
    """Добавить отель в избранное"""
    d = json_body()
    need(d, "hotel_id")
    db = get_db()
    hid = to_int(d["hotel_id"], "hotel_id", 1)
    if not db.one("SELECT 1 FROM hotels WHERE hotel_id=? AND status='APPROVED'", (hid,)):
        raise ApiError(404, "NOT_FOUND", "Hotel not found")
    with db.tx():
        db.execute("INSERT INTO wishlist (user_id, hotel_id, created_at) VALUES (?,?,?) "
                   "ON CONFLICT (user_id, hotel_id) DO NOTHING", (g.user["user_id"], hid, ts()))
    return jsonify({"hotel_id": hid, "in_wishlist": True}), 201


@bp.delete("/api/wishlist/<int:hotel_id>")
@auth("guest")
def wishlist_remove(hotel_id):
    """Убрать отель из избранного"""
    db = get_db()
    with db.tx():
        db.execute("DELETE FROM wishlist WHERE user_id=? AND hotel_id=?", (g.user["user_id"], hotel_id))
    return "", 204
