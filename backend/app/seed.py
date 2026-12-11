"""Seed: тестовые пользователи, объекты, номера, календарь на 400 дней, промокод, прошедшее бронирование.
Идемпотентен: повторный запуск ничего не дублирует. Запуск: python -m app.seed
"""
import json
from datetime import timedelta

from .auth import hash_password
from .db import DB
from .services import generate_inventory
from .util import today, ts

PASSWORDS = {"admin@example.com": "admin123", "manager@example.com": "manager123",
             "guest@example.com": "guest123", "guest2@example.com": "guest123"}

HOTELS = [
    ("Almaty Grand Hotel", "Almaty", "Dostyk Ave 100", 43.2380, 76.9450, 5, "hotel", "APPROVED", 10,
     "Пятизвёздочный отель в центре Алматы", 1.6),
    ("Medeo Boutique", "Almaty", "Gornaya St 12", 43.1570, 77.0590, 4, "guest_house", "APPROVED", 0,
     "Небольшой бутик-отель у подножия гор", 1.0),
    ("Astana Skyline", "Astana", "Kabanbay Batyr Ave 8", 51.1280, 71.4300, 5, "hotel", "APPROVED", 5,
     "Панорамные номера в деловом центре Астаны", 1.4),
    ("Shymbulak Lodge", "Almaty", "Shymbulak Resort 1", 43.1280, 77.0800, 3, "apartment", "APPROVED", 0,
     "Апартаменты рядом с горнолыжным курортом", 0.8),
    ("Pending Inn", "Astana", "Test St 1", 51.1, 71.4, 2, "hostel", "PENDING", 0,
     "Объект ожидает модерации", 0.5),
]
ROOMS = [("Standard", 2, 5, 50, ["wifi", "tv"]), ("Deluxe", 3, 3, 90, ["wifi", "tv", "breakfast", "minibar"]),
         ("Suite", 4, 2, 160, ["wifi", "tv", "breakfast", "minibar", "pool"])]


def run():
    db = DB()
    if db.val("SELECT COUNT(*) FROM users"):
        print("seed: already applied, skipping")
        db.close()
        return
    with db.tx():
        ids = {}
        for email, pwd in PASSWORDS.items():
            role = email.split("@")[0].rstrip("2")
            ids[email] = db.val("INSERT INTO users (email, password_hash, name, phone, role, genius_level, created_at) "
                                "VALUES (?,?,?,?,?,?,?) RETURNING user_id",
                                (email, hash_password(pwd), role.capitalize() + " Demo", "+77010000000", role,
                                 1 if email == "guest@example.com" else 0, ts()))
        owner = ids["manager@example.com"]
        first_rt = None
        for (name, city, addr, lat, lng, stars, ptype, status, boost, descr, k) in HOTELS:
            hid = db.val("INSERT INTO hotels (owner_id, name, description, address, city, property_type, lat, lng, "
                         "star_rating, policies, status, ranking_boost, created_at) "
                         "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) RETURNING hotel_id",
                         (owner, name, descr, addr, city, ptype, lat, lng, stars,
                          json.dumps({"free_cancellation_days": 3, "allow_date_change": True,
                                      "check_in_from": "14:00", "check_out_until": "12:00"}),
                          status, boost, ts()))
            for (rname, guests, total, price, amen) in ROOMS:
                price = round(price * k, 2)
                rt = db.val("INSERT INTO room_types (hotel_id, name, max_guests, amenities, total_rooms, base_price) "
                            "VALUES (?,?,?,?,?,?) RETURNING room_type_id",
                            (hid, rname, guests, json.dumps(amen), total, price))
                generate_inventory(db, rt, total, price)
                first_rt = first_rt or (rt, hid, price)
        db.execute("INSERT INTO promotions (code, discount_percent, valid_until, is_active) VALUES (?,?,?,1)",
                   ("SUMMER10", 10, "2030-12-31"))
        # Завершённое проживание — чтобы можно было проверить отзыв и выплаты
        rt, hid, price = first_rt
        ci, co = today() - timedelta(days=10), today() - timedelta(days=7)
        bid = db.val("INSERT INTO bookings (user_id, room_type_id, hotel_id, check_in, check_out, guests_count, "
                     "total_price, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?) RETURNING booking_id",
                     (ids["guest@example.com"], rt, hid, ci.isoformat(), co.isoformat(), 2, round(price * 3, 2),
                      "CONFIRMED", ts(), ts()))
        pid = db.val("INSERT INTO payments (booking_id, amount, currency, method, provider, provider_payment_id, "
                     "idempotency_key, status, created_at) VALUES (?,?,?,?,?,?,?,?,?) RETURNING payment_id",
                     (bid, round(price * 3, 2), "USD", "card", "mock-pay", "ch_seed", f"booking-{bid}",
                      "SUCCEEDED", ts()))
        db.execute("UPDATE bookings SET payment_id=? WHERE booking_id=?", (pid, bid))
    db.close()
    print("seed: OK  (admin@example.com/admin123, manager@example.com/manager123, guest@example.com/guest123)")


if __name__ == "__main__":
    run()
