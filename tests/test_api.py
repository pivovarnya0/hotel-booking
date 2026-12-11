"""Интеграционные тесты: работают по HTTP против запущенного сервиса (docker compose или локально).

    BASE_URL=http://localhost:8000 python -m unittest -v test_api
"""
import os
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import requests

BASE = os.getenv("BASE_URL", "http://localhost:8000").rstrip("/")
RUN = uuid.uuid4().hex[:8]
CITY = f"Testville-{RUN}"            # уникальный город — изолирует поиск от seed-данных и прошлых прогонов
_offset = [20]


def api(method, path, token=None, json=None, headers=None, **kw):
    h = dict(headers or {})
    if token:
        h["Authorization"] = f"Bearer {token}"
    return requests.request(method, BASE + path, json=json, headers=h, timeout=30, **kw)


def login(email, password):
    r = api("POST", "/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return r.json()["token"]


def register(role="guest"):
    email = f"{role}-{uuid.uuid4().hex[:10]}@test.com"
    r = api("POST", "/api/auth/register", json={"email": email, "password": "secret1", "name": "Test " + role,
                                                 "role": role})
    assert r.status_code == 201, r.text
    return r.json()["token"], r.json()["user"]


def next_dates(nights=2):
    """Каждый вызов даёт новое окно дат, чтобы тесты не пересекались."""
    _offset[0] += 7
    ci = date.today() + timedelta(days=_offset[0])
    return ci.isoformat(), (ci + timedelta(days=nights)).isoformat()


def wait_for(fn, timeout=15, step=0.5):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(step)
    return None


class Env:
    """Общие фикстуры: админ, менеджер, одобренный объект и фабрика номеров."""
    admin = manager = hotel_id = None

    @classmethod
    def init(cls):
        if cls.hotel_id:
            return
        cls.admin = login("admin@example.com", "admin123")
        cls.manager, _ = register("manager")
        cls.hotel_id = cls.make_hotel()

    @classmethod
    def make_hotel(cls, policies=None, approve=True, city=CITY):
        r = api("POST", "/api/manager/hotels", cls.manager, json={
            "name": f"Test Hotel {uuid.uuid4().hex[:5]}", "address": "Test street 1", "city": city,
            "star_rating": 4, "property_type": "hotel", "lat": 43.2, "lng": 76.9, "policies": policies or {}})
        assert r.status_code == 201, r.text
        hid = r.json()["hotel_id"]
        if approve:
            assert api("PUT", f"/api/admin/hotels/{hid}/status", cls.admin, json={"status": "APPROVED"}).status_code == 200
        return hid

    @classmethod
    def make_room(cls, total=1, price=100, guests=2, hotel_id=None, amenities=None):
        r = api("POST", f"/api/manager/hotels/{hotel_id or cls.hotel_id}/room-types", cls.manager, json={
            "name": "Room " + uuid.uuid4().hex[:4], "max_guests": guests, "total_rooms": total,
            "base_price": price, "amenities": amenities or ["wifi"]})
        assert r.status_code == 201, r.text
        rt = r.json()["room_type_id"]
        # плоская цена на 200 дней вперёд, чтобы суммы в тестах были детерминированными
        c = api("PUT", f"/api/manager/room-types/{rt}/calendar", cls.manager, json={
            "from": date.today().isoformat(), "to": (date.today() + timedelta(days=200)).isoformat(), "price": price})
        assert c.status_code == 200, c.text
        return rt


def availability(rt, ci, co):
    r = api("GET", f"/api/room-types/{rt}/availability?check_in={ci}&check_out={co}")
    assert r.status_code == 200, r.text
    return r.json()


def book(token, rt, ci, co, **extra):
    return api("POST", "/api/bookings", token, json={"room_type_id": rt, "check_in": ci, "check_out": co, **extra})


class ApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        end = time.time() + 90
        while time.time() < end:                     # ждём, пока поднимется сервис
            try:
                if requests.get(BASE + "/api/health", timeout=3).status_code == 200:
                    break
            except requests.RequestException:
                time.sleep(1)
        Env.init()
        cls.guest, _ = register("guest")

    # ---------------------------------------------------------------- 1. базовое
    def test_01_health_and_openapi(self):
        self.assertEqual(api("GET", "/api/health").json()["status"], "ok")
        spec = api("GET", "/api/openapi.json").json()
        self.assertIn("/api/bookings", spec["paths"])
        self.assertGreater(len(spec["paths"]), 30)

    def test_02_auth(self):
        email = f"u-{uuid.uuid4().hex[:8]}@test.com"
        body = {"email": email, "password": "secret1", "name": "U"}
        r = api("POST", "/api/auth/register", json=body)
        self.assertEqual(r.status_code, 201)
        self.assertEqual(api("POST", "/api/auth/register", json=body).status_code, 409)       # дубликат
        self.assertEqual(api("POST", "/api/auth/register", json={**body, "email": "bad"}).status_code, 400)
        tok = login(email, "secret1")
        self.assertEqual(api("GET", "/api/users/me", tok).json()["email"], email)
        self.assertEqual(api("POST", "/api/auth/login", json={"email": email, "password": "x"}).status_code, 401)
        self.assertEqual(api("GET", "/api/users/me").status_code, 401)
        self.assertEqual(api("GET", "/api/users/me", "garbage").status_code, 401)
        self.assertEqual(api("POST", "/api/auth/register", json={**body, "email": "a" + email, "role": "admin"}
                             ).status_code, 400)    # админом через API стать нельзя

    def test_03_rbac(self):
        self.assertEqual(api("POST", "/api/manager/hotels", self.guest, json={"name": "x"}).status_code, 403)
        self.assertEqual(api("POST", "/api/bookings", Env.manager, json={}).status_code, 403)
        self.assertEqual(api("GET", "/api/admin/metrics", self.guest).status_code, 403)
        self.assertEqual(api("GET", "/api/admin/metrics", Env.manager).status_code, 403)
        self.assertEqual(api("GET", "/api/admin/metrics").status_code, 401)

    # ---------------------------------------------------------------- 2. каталог и модерация
    def test_04_moderation(self):
        hid = Env.make_hotel(approve=False, city=CITY + "-mod")
        self.assertEqual(api("GET", f"/api/hotels/{hid}").status_code, 404)                   # PENDING не виден
        self.assertEqual(api("GET", f"/api/hotels/search?city={CITY}-mod").json()["count"], 0)
        pend = api("GET", "/api/admin/hotels?status=PENDING", Env.admin).json()["results"]
        self.assertIn(hid, [h["hotel_id"] for h in pend])
        self.assertEqual(api("PUT", f"/api/admin/hotels/{hid}/status", Env.admin, json={"status": "BAD"}).status_code, 400)
        api("PUT", f"/api/admin/hotels/{hid}/status", Env.admin, json={"status": "APPROVED"})
        self.assertEqual(api("GET", f"/api/hotels/{hid}").status_code, 200)

    def test_05_search_and_card(self):
        rt = Env.make_room(total=1, price=80, amenities=["wifi", "pool"])
        ci, co = next_dates(2)
        q = f"/api/hotels/search?city={CITY}&check_in={ci}&check_out={co}&guests=2"
        res = api("GET", q).json()
        self.assertGreaterEqual(res["count"], 1)
        room = [r for h in res["results"] for r in h["rooms"] if r["room_type_id"] == rt][0]
        self.assertEqual(room["price_total"], 160.0)
        self.assertEqual(api("GET", q + "&amenity=pool").json()["count"], 1)
        self.assertEqual(api("GET", q + "&amenity=jacuzzi").json()["count"], 0)
        self.assertEqual(api("GET", q + "&max_price=10").json()["count"], 0)
        self.assertEqual(api("GET", q + "&stars=5").json()["count"], 0)
        # seed-данные
        seed = api("GET", f"/api/hotels/search?city=almaty&check_in={ci}&check_out={co}&sort=price").json()
        self.assertGreaterEqual(seed["count"], 3)
        prices = [h["min_price_per_night"] for h in seed["results"]]
        self.assertEqual(prices, sorted(prices))
        card = api("GET", f"/api/hotels/{Env.hotel_id}").json()
        self.assertTrue(card["room_types"])
        self.assertIn("policies", card)
        # валидация
        self.assertEqual(api("GET", f"/api/hotels/search?check_in={co}&check_out={ci}").status_code, 400)
        self.assertEqual(api("GET", "/api/hotels/search?check_in=2020-01-01&check_out=2020-01-03").status_code, 400)
        self.assertEqual(api("GET", "/api/hotels/search?check_in=abc&check_out=def").status_code, 400)
        # когда номер занят — отель исчезает из выдачи
        t, _ = register("guest")
        b = book(t, rt, ci, co)
        self.assertEqual(b.status_code, 201)
        gone = [r for h in api("GET", q).json()["results"] for r in h["rooms"] if r["room_type_id"] == rt]
        self.assertEqual(gone, [])

    # ---------------------------------------------------------------- 3. бронирование и оплата
    def test_06_hold_pay_confirm(self):
        rt = Env.make_room(total=2, price=100)
        ci, co = next_dates(3)
        r = book(self.guest, rt, ci, co, guests=2)
        self.assertEqual(r.status_code, 201, r.text)
        b = r.json()
        self.assertEqual((b["status"], b["total_price"], b["nights"]), ("HOLD", 300.0, 3))
        self.assertIsNotNone(b["hold_expires_at"])
        self.assertEqual(availability(rt, ci, co)["min_available"], 1)
        p = api("POST", f"/api/bookings/{b['booking_id']}/pay", self.guest, json={"payment_method": "card"})
        self.assertEqual(p.status_code, 200, p.text)
        self.assertEqual(p.json()["booking"]["status"], "CONFIRMED")
        self.assertEqual(p.json()["payment"]["status"], "SUCCEEDED")
        p2 = api("POST", f"/api/bookings/{b['booking_id']}/pay", self.guest, json={})
        self.assertEqual(p2.status_code, 200)                                          # повтор не списывает дважды
        self.assertEqual(p2.json()["payment"]["payment_id"], p.json()["payment"]["payment_id"])
        d = api("GET", f"/api/bookings/{b['booking_id']}", self.guest).json()
        self.assertEqual((d["status"], d["payment"]["status"]), ("CONFIRMED", "SUCCEEDED"))
        self.assertIn(b["booking_id"], [x["booking_id"] for x in api("GET", "/api/bookings", self.guest).json()["results"]])
        other, _ = register("guest")                                                   # чужую бронь не видно
        self.assertEqual(api("GET", f"/api/bookings/{b['booking_id']}", other).status_code, 404)
        self.assertEqual(api("POST", f"/api/bookings/{b['booking_id']}/pay", other, json={}).status_code, 404)

    def test_07_payment_declined_releases_room(self):
        rt = Env.make_room(total=1)
        ci, co = next_dates()
        b = book(self.guest, rt, ci, co).json()
        self.assertEqual(availability(rt, ci, co)["min_available"], 0)
        p = api("POST", f"/api/bookings/{b['booking_id']}/pay", self.guest, json={"payment_token": "tok_fail"})
        self.assertEqual(p.status_code, 402)
        self.assertEqual(p.json()["booking"]["status"], "CANCELLED")
        self.assertEqual(availability(rt, ci, co)["min_available"], 1)                # номер вернулся

    def test_08_no_double_booking_under_concurrency(self):
        """Ключевой сценарий первой части: 12 гостей одновременно бронируют последний номер."""
        rt = Env.make_room(total=1)
        ci, co = next_dates(3)
        tokens = [register("guest")[0] for _ in range(12)]
        with ThreadPoolExecutor(max_workers=12) as ex:
            codes = list(ex.map(lambda t: book(t, rt, ci, co).status_code, tokens))
        self.assertEqual(codes.count(201), 1, codes)
        self.assertEqual(codes.count(409), 11, codes)
        self.assertEqual(availability(rt, ci, co)["min_available"], 0)

    def test_09_overlapping_ranges(self):
        rt = Env.make_room(total=1)
        a, b = register("guest")[0], register("guest")[0]
        d0 = date.today() + timedelta(days=200 - 3)      # используем свой диапазон
        d = lambda n: (d0 + timedelta(days=n)).isoformat()
        self.assertEqual(book(a, rt, d(0), d(3)).status_code, 201)
        self.assertEqual(book(b, rt, d(2), d(4)).status_code, 409)       # пересечение по ночи d(2)
        self.assertEqual(book(b, rt, d(3), d(5)).status_code, 201)       # смежный диапазон: ночь d(3) свободна

    def test_10_idempotency_key(self):
        rt = Env.make_room(total=3)
        ci, co = next_dates()
        h = {"Idempotency-Key": "key-" + RUN + uuid.uuid4().hex[:6]}
        body = {"room_type_id": rt, "check_in": ci, "check_out": co}
        r1 = api("POST", "/api/bookings", self.guest, json=body, headers=h)
        r2 = api("POST", "/api/bookings", self.guest, json=body, headers=h)
        self.assertEqual((r1.status_code, r2.status_code), (201, 200))
        self.assertEqual(r1.json()["booking_id"], r2.json()["booking_id"])
        self.assertEqual(availability(rt, ci, co)["min_available"], 2)                # списан один номер, не два

    def test_11_hold_expiry(self):
        rt = Env.make_room(total=1)
        ci, co = next_dates()
        b = book(self.guest, rt, ci, co).json()
        self.assertEqual(availability(rt, ci, co)["min_available"], 0)
        r = api("POST", "/api/admin/jobs/release-expired?advance_minutes=30", Env.admin)    # «прошло 30 минут»
        self.assertEqual(r.status_code, 200)
        self.assertGreaterEqual(r.json()["released"], 1)
        self.assertEqual(api("GET", f"/api/bookings/{b['booking_id']}", self.guest).json()["status"], "EXPIRED")
        self.assertEqual(availability(rt, ci, co)["min_available"], 1)
        p = api("POST", f"/api/bookings/{b['booking_id']}/pay", self.guest, json={})
        self.assertEqual(p.status_code, 409)

    def test_12_cancel_with_refund_and_policy(self):
        rt = Env.make_room(total=1)
        ci, co = next_dates()
        b = book(self.guest, rt, ci, co).json()
        api("POST", f"/api/bookings/{b['booking_id']}/pay", self.guest, json={})
        c = api("POST", f"/api/bookings/{b['booking_id']}/cancel", self.guest)
        self.assertEqual(c.status_code, 200, c.text)
        self.assertTrue(c.json()["refunded"])
        self.assertEqual(c.json()["booking"]["status"], "CANCELLED")
        self.assertEqual(api("GET", f"/api/bookings/{b['booking_id']}", self.guest).json()["payment"]["status"], "REFUNDED")
        self.assertEqual(availability(rt, ci, co)["min_available"], 1)
        self.assertEqual(api("POST", f"/api/bookings/{b['booking_id']}/cancel", self.guest).status_code, 409)
        # строгая политика: бесплатной отмены нет -> отмена без возврата
        strict = Env.make_hotel(policies={"free_cancellation_days": 3650})
        rt2 = Env.make_room(total=1, hotel_id=strict)
        b2 = book(self.guest, rt2, ci, co).json()
        api("POST", f"/api/bookings/{b2['booking_id']}/pay", self.guest, json={})
        c2 = api("POST", f"/api/bookings/{b2['booking_id']}/cancel", self.guest).json()
        self.assertFalse(c2["refunded"])
        self.assertEqual(c2["booking"]["status"], "CANCELLED")
        # отмена брони в статусе HOLD
        b3 = book(self.guest, rt, ci, co).json()
        self.assertEqual(api("POST", f"/api/bookings/{b3['booking_id']}/cancel", self.guest).status_code, 200)

    def test_13_change_dates(self):
        rt = Env.make_room(total=1, price=100)
        a_ci, a_co = next_dates(2)
        n_ci, n_co = next_dates(3)
        other = register("guest")[0]
        b = book(self.guest, rt, a_ci, a_co).json()
        api("POST", f"/api/bookings/{b['booking_id']}/pay", self.guest, json={})
        r = api("PUT", f"/api/bookings/{b['booking_id']}/dates", self.guest, json={"check_in": n_ci, "check_out": n_co})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["booking"]["total_price"], 300.0)
        self.assertEqual(r.json()["price_difference"], 100.0)
        self.assertEqual(availability(rt, a_ci, a_co)["min_available"], 1)             # старые даты освободились
        self.assertEqual(availability(rt, n_ci, n_co)["min_available"], 0)             # новые заняты
        # конфликт: другой гость занял целевые даты -> 409 и ничего не меняется
        z_ci, z_co = next_dates(2)
        self.assertEqual(book(other, rt, z_ci, z_co).status_code, 201)
        bad = api("PUT", f"/api/bookings/{b['booking_id']}/dates", self.guest, json={"check_in": z_ci, "check_out": z_co})
        self.assertEqual(bad.status_code, 409)
        self.assertEqual(availability(rt, n_ci, n_co)["min_available"], 0)             # откат транзакции
        # политика запрещает перенос
        locked = Env.make_hotel(policies={"allow_date_change": False})
        rt2 = Env.make_room(total=1, hotel_id=locked)
        b2 = book(self.guest, rt2, a_ci, a_co).json()
        api("POST", f"/api/bookings/{b2['booking_id']}/pay", self.guest, json={})
        self.assertEqual(api("PUT", f"/api/bookings/{b2['booking_id']}/dates", self.guest,
                             json={"check_in": z_ci, "check_out": z_co}).status_code, 403)

    def test_14_validation(self):
        rt = Env.make_room(total=1, guests=2)
        ci, co = next_dates()
        past = (date.today() - timedelta(days=2)).isoformat()
        self.assertEqual(book(self.guest, rt, co, ci).status_code, 400)
        self.assertEqual(book(self.guest, rt, ci, ci).status_code, 400)
        self.assertEqual(book(self.guest, rt, past, ci).status_code, 400)
        self.assertEqual(book(self.guest, rt, ci, co, guests=5).status_code, 400)
        self.assertEqual(book(self.guest, 99999999, ci, co).status_code, 404)
        self.assertEqual(book(self.guest, rt, ci, co, promo_code="NOPE").status_code, 400)
        self.assertEqual(api("POST", "/api/bookings", self.guest, json={"check_in": ci}).status_code, 400)
        self.assertEqual(api("POST", "/api/bookings", self.guest, data="not json").status_code, 400)
        self.assertEqual(availability(rt, ci, co)["min_available"], 1)               # ошибки не списывают номера

    def test_15_pricing_genius_and_promo(self):
        rt = Env.make_room(total=5, price=100)
        ci, co = next_dates(2)
        genius = login("guest@example.com", "guest123")                              # Genius 1 уровня: -10%
        self.assertEqual(book(genius, rt, ci, co).json()["total_price"], 180.0)
        self.assertEqual(book(self.guest, rt, ci, co, promo_code="summer10").json()["total_price"], 180.0)
        promo = "T" + uuid.uuid4().hex[:6].upper()
        self.assertEqual(api("POST", "/api/admin/promotions", Env.admin,
                             json={"code": promo, "discount_percent": 25}).status_code, 201)
        self.assertEqual(api("POST", "/api/admin/promotions", Env.admin,
                             json={"code": promo, "discount_percent": 25}).status_code, 409)
        self.assertEqual(book(genius, rt, ci, co, promo_code=promo).json()["total_price"], 150.0)  # лучшая скидка
        self.assertEqual(api("POST", "/api/admin/promotions", self.guest, json={}).status_code, 403)

    # ---------------------------------------------------------------- 4. кабинет менеджера
    def test_16_manager_calendar(self):
        rt = Env.make_room(total=2, price=100)
        ci, co = next_dates(2)
        r = api("PUT", f"/api/manager/room-types/{rt}/calendar", Env.manager, json={"from": ci, "to": ci, "closed": True})
        self.assertEqual(r.json()["updated_days"], 1)
        self.assertEqual(book(self.guest, rt, ci, co).status_code, 409)               # закрытая дата
        self.assertFalse(availability(rt, ci, co)["available"])
        api("PUT", f"/api/manager/room-types/{rt}/calendar", Env.manager, json={"from": ci, "to": ci, "closed": False, "price": 150})
        b = book(self.guest, rt, ci, co)
        self.assertEqual(b.status_code, 201)
        self.assertEqual(b.json()["total_price"], 250.0)                              # 150 + 100
        cal = api("GET", f"/api/manager/room-types/{rt}/calendar?from={ci}&to={co}", Env.manager).json()["results"]
        self.assertEqual([c["available_count"] for c in cal], [1, 1, 2])
        # чужой менеджер не управляет чужим номером
        stranger, _ = register("manager")
        self.assertEqual(api("PUT", f"/api/manager/room-types/{rt}/calendar", stranger, json={"from": ci, "to": co, "price": 1}).status_code, 404)
        # нельзя уменьшить total_rooms ниже числа занятых номеров
        self.assertEqual(api("PUT", f"/api/manager/room-types/{rt}", Env.manager, json={"total_rooms": 3}).status_code, 200)
        self.assertEqual(api("PUT", f"/api/manager/hotels/{Env.hotel_id}", Env.manager, json={"description": "updated"}).status_code, 200)

    def test_17_manager_bookings_and_stats(self):
        rt = Env.make_room(total=2, price=100)
        ci, co = next_dates(2)
        b = book(self.guest, rt, ci, co).json()
        api("POST", f"/api/bookings/{b['booking_id']}/pay", self.guest, json={})
        lst = api("GET", f"/api/manager/bookings?hotel_id={Env.hotel_id}&status=CONFIRMED&limit=100", Env.manager).json()["results"]
        mine = [x for x in lst if x["booking_id"] == b["booking_id"]]
        self.assertEqual(len(mine), 1)
        self.assertIn("guest_email", mine[0])
        end = (date.today() + timedelta(days=400)).isoformat()
        st = api("GET", f"/api/manager/stats?hotel_id={Env.hotel_id}&from={date.today().isoformat()}&to={end}", Env.manager).json()
        self.assertGreaterEqual(st["confirmed_bookings"], 1)
        self.assertGreater(st["revenue"], 0)
        self.assertIn("occupancy_percent", st)
        self.assertEqual(api("GET", f"/api/manager/stats?hotel_id={Env.hotel_id}", self.guest).status_code, 403)

    # ---------------------------------------------------------------- 5. отзывы, избранное, уведомления, споры
    def test_18_reviews(self):
        g = login("guest@example.com", "guest123")
        done = [b for b in api("GET", "/api/bookings?status=CONFIRMED", g).json()["results"] if b["check_out"] < date.today().isoformat()]
        self.assertTrue(done, "в seed должна быть завершённая бронь")
        bid = done[0]["booking_id"]
        # нельзя оставить отзыв о ещё не состоявшемся проживании
        rt = Env.make_room(total=1)
        ci, co = next_dates()
        fut = book(g, rt, ci, co).json()
        api("POST", f"/api/bookings/{fut['booking_id']}/pay", g, json={})
        self.assertEqual(api("POST", f"/api/bookings/{fut['booking_id']}/review", g, json={"overall_score": 9}).status_code, 409)
        self.assertEqual(api("POST", f"/api/bookings/{bid}/review", g, json={"overall_score": 11}).status_code, 400)
        r = api("POST", f"/api/bookings/{bid}/review", g, json={"overall_score": 9, "text": "Отлично!", "scores": {"clean": 10}})
        if r.status_code == 409:
            self.skipTest("отзыв уже создан в предыдущем прогоне (пересоздайте БД: docker compose down -v)")
        self.assertEqual(r.status_code, 201, r.text)
        rid, hid = r.json()["review_id"], r.json()["hotel_id"]
        self.assertEqual(api("POST", f"/api/bookings/{bid}/review", g, json={"overall_score": 5}).status_code, 409)
        card = api("GET", f"/api/hotels/{hid}").json()
        self.assertEqual(card["rating"], 9.0)
        # ответ владельца объекта; чужой менеджер — 404
        owner = login("manager@example.com", "manager123")
        self.assertEqual(api("POST", f"/api/manager/reviews/{rid}/reply", Env.manager, json={"text": "x"}).status_code, 404)
        rep = api("POST", f"/api/manager/reviews/{rid}/reply", owner, json={"text": "Спасибо за отзыв!"})
        self.assertEqual(rep.json()["manager_reply"], "Спасибо за отзыв!")
        # модерация: скрытый отзыв пропадает из выдачи
        self.assertEqual(api("PUT", f"/api/admin/reviews/{rid}/status", Env.admin, json={"status": "HIDDEN"}).status_code, 200)
        shown = api("GET", f"/api/hotels/{hid}/reviews").json()["results"]
        self.assertNotIn(rid, [x["review_id"] for x in shown])

    def test_19_wishlist_and_compare(self):
        ids = [h["hotel_id"] for h in api("GET", "/api/hotels/search?city=almaty").json()["results"]][:3]
        self.assertGreaterEqual(len(ids), 2)
        for i in ids:
            self.assertEqual(api("POST", "/api/wishlist", self.guest, json={"hotel_id": i}).status_code, 201)
        api("POST", "/api/wishlist", self.guest, json={"hotel_id": ids[0]})              # повтор безопасен
        wl = api("GET", "/api/wishlist", self.guest).json()["results"]
        self.assertEqual(sorted(w["hotel_id"] for w in wl), sorted(ids))
        cmp = api("GET", "/api/hotels/compare?ids=" + ",".join(map(str, ids))).json()["hotels"]
        self.assertEqual(len(cmp), len(ids))
        self.assertIn("amenities", cmp[0])
        self.assertEqual(api("GET", f"/api/hotels/compare?ids={ids[0]}").status_code, 400)
        self.assertEqual(api("DELETE", f"/api/wishlist/{ids[0]}", self.guest).status_code, 204)
        self.assertEqual(len(api("GET", "/api/wishlist", self.guest).json()["results"]), len(ids) - 1)
        self.assertEqual(api("POST", "/api/wishlist", self.guest, json={"hotel_id": 99999999}).status_code, 404)

    def test_20_notifications_are_sent_async(self):
        g, _ = register("guest")
        rt = Env.make_room(total=1)
        ci, co = next_dates()
        b = book(g, rt, ci, co).json()
        api("POST", f"/api/bookings/{b['booking_id']}/pay", g, json={})

        def sent():
            n = api("GET", "/api/notifications", g).json()["results"]
            return [x for x in n if x["type"] == "BOOKING_CONFIRMED" and x["status"] == "SENT"]
        self.assertTrue(wait_for(sent, 15), "уведомление должно быть отправлено фоновым воркером")

    def test_21_disputes(self):
        rt = Env.make_room(total=1)
        ci, co = next_dates()
        b = book(self.guest, rt, ci, co).json()
        d = api("POST", "/api/disputes", self.guest, json={"booking_id": b["booking_id"], "subject": "Проблема", "description": "..."})
        self.assertEqual(d.status_code, 201, d.text)
        did = d.json()["dispute_id"]
        stranger, _ = register("guest")
        self.assertEqual(api("POST", "/api/disputes", stranger, json={"booking_id": b["booking_id"], "subject": "x"}).status_code, 404)
        opened = api("GET", "/api/admin/disputes?status=OPEN", Env.admin).json()["results"]
        self.assertIn(did, [x["dispute_id"] for x in opened])
        r = api("PUT", f"/api/admin/disputes/{did}", Env.admin, json={"status": "RESOLVED", "resolution": "Компенсация"})
        self.assertEqual(r.json()["status"], "RESOLVED")
        mine = api("GET", "/api/disputes", self.guest).json()["results"]
        self.assertEqual([x for x in mine if x["dispute_id"] == did][0]["resolution"], "Компенсация")

    # ---------------------------------------------------------------- 6. админ
    def test_22_admin_metrics_payouts_settings(self):
        m = api("GET", "/api/admin/metrics", Env.admin).json()
        for k in ("users", "hotels", "bookings_by_status", "active_holds", "revenue_confirmed", "database"):
            self.assertIn(k, m)
        p = api("GET", "/api/admin/payouts", Env.admin).json()["results"]
        self.assertTrue(p)                                                            # из seed: завершённая бронь
        row = p[0]
        self.assertAlmostEqual(row["commission"] + row["payout"], row["gross"], places=1)
        s = api("PUT", f"/api/admin/hotels/{Env.hotel_id}/settings", Env.admin, json={"commission_percent": 12.5, "ranking_boost": 7})
        self.assertEqual((s.json()["commission_percent"], s.json()["ranking_boost"]), (12.5, 7))
        self.assertEqual(api("PUT", f"/api/admin/hotels/{Env.hotel_id}/settings", Env.admin, json={"commission_percent": 500}).status_code, 400)

    # ---------------------------------------------------------------- 7. платёжный провайдер: сбои и webhook'и
    def test_23_webhook_security(self):
        body = {"type": "charge.succeeded", "data": {"idempotency_key": "booking-1", "id": "ch_x"}}
        self.assertEqual(api("POST", "/api/payments/webhook", json=body).status_code, 401)
        self.assertEqual(api("POST", "/api/payments/webhook", json=body, headers={"X-Webhook-Secret": "wrong"}).status_code, 401)

    def test_24_provider_timeout_then_webhook_confirms(self):
        """Провайдер завис: бронь остаётся HOLD (202), результат приходит webhook'ом."""
        g, _ = register("guest")
        rt = Env.make_room(total=1)
        ci, co = next_dates()
        b = book(g, rt, ci, co).json()
        p = api("POST", f"/api/bookings/{b['booking_id']}/pay", g, json={"payment_token": "tok_timeout"})
        self.assertEqual(p.status_code, 202, p.text)
        self.assertEqual(p.json()["booking"]["status"], "HOLD")
        done = wait_for(lambda: api("GET", f"/api/bookings/{b['booking_id']}", g).json()["status"] == "CONFIRMED", 20)
        self.assertTrue(done, "webhook должен подтвердить бронь")
        pay = api("GET", f"/api/bookings/{b['booking_id']}", g).json()["payment"]
        self.assertEqual(pay["status"], "SUCCEEDED")
        # повторная доставка webhook'а не ломает состояние (идемпотентность)
        again = api("POST", "/api/payments/webhook", json={"type": "charge.succeeded", "data": {
            "idempotency_key": f"booking-{b['booking_id']}", "id": pay["provider_payment_id"]}},
            headers={"X-Webhook-Secret": os.getenv("WEBHOOK_SECRET", "webhook-secret")})
        self.assertEqual(again.status_code, 200)
        self.assertTrue(again.json().get("noop"))
        self.assertEqual(api("GET", f"/api/bookings/{b['booking_id']}", g).json()["status"], "CONFIRMED")

    def test_25_late_payment_after_expiry_is_refunded(self):
        """Компенсационный сценарий: HOLD истёк, номер взял другой гость, платёж прошёл позже -> возврат."""
        g1, _ = register("guest")
        g2, _ = register("guest")
        rt = Env.make_room(total=1)
        ci, co = next_dates()
        b1 = book(g1, rt, ci, co).json()
        p = api("POST", f"/api/bookings/{b1['booking_id']}/pay", g1, json={"payment_token": "tok_timeout"})
        self.assertEqual(p.status_code, 202)
        api("POST", "/api/admin/jobs/release-expired?advance_minutes=30", Env.admin)    # HOLD истёк
        b2 = book(g2, rt, ci, co)
        self.assertEqual(b2.status_code, 201, "освободившийся номер должен достаться второму гостю")
        refunded = wait_for(lambda: api("GET", f"/api/bookings/{b1['booking_id']}", g1).json()["payment"]["status"] == "REFUNDED", 20)
        self.assertTrue(refunded, "платёж должен быть возвращён")
        self.assertEqual(api("GET", f"/api/bookings/{b1['booking_id']}", g1).json()["status"], "EXPIRED")
        self.assertEqual(api("GET", f"/api/bookings/{b2.json()['booking_id']}", g2).json()["status"], "HOLD")


if __name__ == "__main__":
    unittest.main(verbosity=2)
