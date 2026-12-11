from datetime import date, datetime, timezone

from flask import request


class ApiError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def ts(dt=None):
    return (dt or now()).strftime("%Y-%m-%d %H:%M:%S")


def today():
    return now().date()


def parse_date(v, field):
    try:
        return date.fromisoformat(str(v))
    except (ValueError, TypeError):
        raise ApiError(400, "VALIDATION_ERROR", f"{field} must be a date in YYYY-MM-DD format")


def stay_dates(data_or_args, require_future=True):
    """Разбор check_in / check_out с проверкой диапазона [check_in, check_out)."""
    ci = parse_date(data_or_args.get("check_in"), "check_in")
    co = parse_date(data_or_args.get("check_out"), "check_out")
    if co <= ci:
        raise ApiError(400, "VALIDATION_ERROR", "check_out must be later than check_in")
    if require_future and ci < today():
        raise ApiError(400, "VALIDATION_ERROR", "check_in must not be in the past")
    if (co - ci).days > 60:
        raise ApiError(400, "VALIDATION_ERROR", "stay must not exceed 60 nights")
    return ci, co


def json_body():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ApiError(400, "VALIDATION_ERROR", "JSON object expected in request body")
    return data


def need(data, *fields):
    missing = [f for f in fields if data.get(f) in (None, "")]
    if missing:
        raise ApiError(400, "VALIDATION_ERROR", "missing fields: " + ", ".join(missing))


def to_int(v, field, lo=None, hi=None, default=None):
    if v in (None, ""):
        if default is not None:
            return default
        raise ApiError(400, "VALIDATION_ERROR", f"{field} is required")
    try:
        n = int(v)
    except (ValueError, TypeError):
        raise ApiError(400, "VALIDATION_ERROR", f"{field} must be an integer")
    if (lo is not None and n < lo) or (hi is not None and n > hi):
        raise ApiError(400, "VALIDATION_ERROR", f"{field} must be between {lo} and {hi}")
    return n


def to_num(v, field, lo=None):
    try:
        n = float(v)
    except (ValueError, TypeError):
        raise ApiError(400, "VALIDATION_ERROR", f"{field} must be a number")
    if lo is not None and n < lo:
        raise ApiError(400, "VALIDATION_ERROR", f"{field} must be >= {lo}")
    return n


def paging():
    return (to_int(request.args.get("limit"), "limit", 1, 100, default=20),
            to_int(request.args.get("offset"), "offset", 0, 10**7, default=0))
