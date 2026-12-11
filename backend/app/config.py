"""Конфигурация сервиса — только через переменные окружения (NFR: конфигурируемость)."""
import os


def _b(v):
    return str(v).lower() in ("1", "true", "yes", "on")


class Config:
    DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./hotel.db")
    JWT_SECRET = os.getenv("JWT_SECRET", "dev-secret-change-me")
    JWT_TTL_HOURS = int(os.getenv("JWT_TTL_HOURS", "12"))

    # Двухфазное бронирование: HOLD живёт HOLD_TTL_MINUTES минут
    HOLD_TTL_MINUTES = int(os.getenv("HOLD_TTL_MINUTES", "15"))
    HOLD_SWEEP_INTERVAL = int(os.getenv("HOLD_SWEEP_INTERVAL", "30"))   # сек
    NOTIFY_INTERVAL = int(os.getenv("NOTIFY_INTERVAL", "3"))            # сек
    INVENTORY_DAYS = int(os.getenv("INVENTORY_DAYS", "400"))            # горизонт календаря

    # Внешний платёжный провайдер (в проекте — mock-сервис)
    PAYMENT_PROVIDER_URL = os.getenv("PAYMENT_PROVIDER_URL", "http://localhost:5001")
    PAYMENT_TIMEOUT = float(os.getenv("PAYMENT_TIMEOUT_SECONDS", "3"))  # SLA оплаты < 3 сек
    WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "webhook-secret")
    DEFAULT_CURRENCY = os.getenv("DEFAULT_CURRENCY", "USD")

    SEARCH_CACHE_TTL = int(os.getenv("SEARCH_CACHE_TTL", "0"))          # сек, 0 = выкл
    RATE_LIMIT_PER_MIN = int(os.getenv("RATE_LIMIT_PER_MIN", "1200"))   # на один IP
    RUN_WORKERS = _b(os.getenv("RUN_WORKERS", "true"))
    LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")
