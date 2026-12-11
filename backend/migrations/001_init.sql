-- Физическая модель из первой части (ER-диаграмма). {PK} подставляется миграционным скриптом.
CREATE TABLE users (
    user_id        {PK},
    email          VARCHAR(255) NOT NULL UNIQUE,
    password_hash  VARCHAR(255) NOT NULL,
    name           VARCHAR(255) NOT NULL,
    phone          VARCHAR(50),
    role           VARCHAR(20)  NOT NULL DEFAULT 'guest',
    genius_level   INTEGER      NOT NULL DEFAULT 0,
    created_at     TIMESTAMP    NOT NULL
);

CREATE TABLE hotels (
    hotel_id           {PK},
    owner_id           INTEGER      NOT NULL REFERENCES users(user_id),
    name               VARCHAR(255) NOT NULL,
    description        TEXT,
    address            VARCHAR(500) NOT NULL,
    city               VARCHAR(120) NOT NULL,
    property_type      VARCHAR(40)  NOT NULL DEFAULT 'hotel',
    lat                NUMERIC(9,6),
    lng                NUMERIC(9,6),
    star_rating        INTEGER,
    policies           JSON,
    status             VARCHAR(20)  NOT NULL DEFAULT 'PENDING',
    commission_percent NUMERIC(5,2) NOT NULL DEFAULT 15,
    ranking_boost      INTEGER      NOT NULL DEFAULT 0,
    created_at         TIMESTAMP    NOT NULL
);

CREATE TABLE room_types (
    room_type_id {PK},
    hotel_id     INTEGER      NOT NULL REFERENCES hotels(hotel_id),
    name         VARCHAR(255) NOT NULL,
    max_guests   INTEGER      NOT NULL,
    amenities    JSON,
    total_rooms  INTEGER      NOT NULL,
    base_price   NUMERIC(12,2) NOT NULL
);

-- Одна строка = одна ночь одного типа номера. Source of truth доступности.
CREATE TABLE room_inventory (
    inventory_id    {PK},
    room_type_id    INTEGER NOT NULL REFERENCES room_types(room_type_id),
    date            DATE    NOT NULL,
    available_count INTEGER NOT NULL CHECK (available_count >= 0),
    price           NUMERIC(12,2) NOT NULL,
    version         INTEGER NOT NULL DEFAULT 1,
    is_closed       INTEGER NOT NULL DEFAULT 0,
    UNIQUE (room_type_id, date)
);

CREATE TABLE promotions (
    promo_id         {PK},
    code             VARCHAR(40) NOT NULL UNIQUE,
    discount_percent NUMERIC(5,2) NOT NULL,
    valid_until      DATE,
    is_active        INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE bookings (
    booking_id      {PK},
    user_id         INTEGER NOT NULL REFERENCES users(user_id),
    room_type_id    INTEGER NOT NULL REFERENCES room_types(room_type_id),
    hotel_id        INTEGER NOT NULL REFERENCES hotels(hotel_id),
    check_in        DATE    NOT NULL,
    check_out       DATE    NOT NULL,
    guests_count    INTEGER NOT NULL DEFAULT 1,
    total_price     NUMERIC(12,2) NOT NULL,
    status          VARCHAR(20) NOT NULL,          -- HOLD / CONFIRMED / CANCELLED / EXPIRED
    hold_expires_at TIMESTAMP,
    payment_id      INTEGER,
    promo_code      VARCHAR(40),
    idempotency_key VARCHAR(100),
    created_at      TIMESTAMP NOT NULL,
    updated_at      TIMESTAMP NOT NULL,
    UNIQUE (user_id, idempotency_key)
);

CREATE TABLE payments (
    payment_id          {PK},
    booking_id          INTEGER NOT NULL REFERENCES bookings(booking_id),
    amount              NUMERIC(12,2) NOT NULL,
    currency            VARCHAR(3) NOT NULL,
    method              VARCHAR(30) NOT NULL,
    provider            VARCHAR(40) NOT NULL,
    provider_payment_id VARCHAR(100),
    idempotency_key     VARCHAR(100) NOT NULL UNIQUE,
    status              VARCHAR(20) NOT NULL,      -- PENDING / SUCCEEDED / FAILED / REFUNDED
    created_at          TIMESTAMP NOT NULL
);

CREATE TABLE reviews (
    review_id     {PK},
    booking_id    INTEGER NOT NULL UNIQUE REFERENCES bookings(booking_id),
    user_id       INTEGER NOT NULL REFERENCES users(user_id),
    hotel_id      INTEGER NOT NULL REFERENCES hotels(hotel_id),
    overall_score INTEGER NOT NULL CHECK (overall_score BETWEEN 1 AND 10),
    scores        JSON,
    text          TEXT,
    manager_reply TEXT,
    status        VARCHAR(20) NOT NULL DEFAULT 'PUBLISHED',
    created_at    TIMESTAMP NOT NULL
);

CREATE TABLE wishlist (
    user_id    INTEGER NOT NULL REFERENCES users(user_id),
    hotel_id   INTEGER NOT NULL REFERENCES hotels(hotel_id),
    created_at TIMESTAMP NOT NULL,
    PRIMARY KEY (user_id, hotel_id)
);

-- Outbox для асинхронных уведомлений (аналог очереди Kafka → Notification Service)
CREATE TABLE notifications (
    notification_id {PK},
    user_id         INTEGER NOT NULL REFERENCES users(user_id),
    type            VARCHAR(40) NOT NULL,
    message         TEXT NOT NULL,
    status          VARCHAR(20) NOT NULL DEFAULT 'PENDING',
    created_at      TIMESTAMP NOT NULL,
    sent_at         TIMESTAMP
);

CREATE TABLE disputes (
    dispute_id  {PK},
    booking_id  INTEGER NOT NULL REFERENCES bookings(booking_id),
    user_id     INTEGER NOT NULL REFERENCES users(user_id),
    subject     VARCHAR(255) NOT NULL,
    description TEXT,
    status      VARCHAR(20) NOT NULL DEFAULT 'OPEN',
    resolution  TEXT,
    created_at  TIMESTAMP NOT NULL,
    updated_at  TIMESTAMP NOT NULL
);

CREATE INDEX idx_hotels_city_status   ON hotels (city, status);
CREATE INDEX idx_hotels_owner         ON hotels (owner_id);
CREATE INDEX idx_room_types_hotel     ON room_types (hotel_id);
CREATE INDEX idx_inventory_date       ON room_inventory (date);
CREATE INDEX idx_bookings_user        ON bookings (user_id);
CREATE INDEX idx_bookings_hotel       ON bookings (hotel_id, status);
CREATE INDEX idx_bookings_hold_expiry ON bookings (status, hold_expires_at);
CREATE INDEX idx_payments_booking     ON payments (booking_id);
CREATE INDEX idx_reviews_hotel        ON reviews (hotel_id, status);
CREATE INDEX idx_notifications_status ON notifications (status);
