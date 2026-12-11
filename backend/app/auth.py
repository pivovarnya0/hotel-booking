from datetime import datetime, timedelta, timezone
from functools import wraps

import jwt
from flask import g, request
from werkzeug.security import check_password_hash, generate_password_hash

from .config import Config
from .db import get_db
from .util import ApiError

USER_COLS = "user_id, email, name, phone, role, genius_level"


def hash_password(p):
    return generate_password_hash(p, method="pbkdf2:sha256")


def verify_password(h, p):
    return check_password_hash(h, p)


def make_token(user):
    payload = {"sub": str(user["user_id"]), "role": user["role"],
               "exp": datetime.now(timezone.utc) + timedelta(hours=Config.JWT_TTL_HOURS)}
    return jwt.encode(payload, Config.JWT_SECRET, algorithm="HS256")


def current_user(optional=False):
    header = request.headers.get("Authorization", "")
    if not header.startswith("Bearer "):
        if optional:
            return None
        raise ApiError(401, "UNAUTHORIZED", "Bearer token required")
    try:
        payload = jwt.decode(header[7:], Config.JWT_SECRET, algorithms=["HS256"])
        uid = int(payload["sub"])
    except (jwt.PyJWTError, KeyError, ValueError):
        raise ApiError(401, "UNAUTHORIZED", "Invalid or expired token")
    user = get_db().one(f"SELECT {USER_COLS} FROM users WHERE user_id=?", (uid,))
    if not user:
        raise ApiError(401, "UNAUTHORIZED", "User no longer exists")
    return user


def auth(*roles):
    """Декоратор: требует JWT и (опционально) одну из ролей: guest / manager / admin."""
    def deco(fn):
        @wraps(fn)
        def wrapper(*a, **kw):
            user = current_user()
            if roles and user["role"] not in roles:
                raise ApiError(403, "FORBIDDEN", f"Requires role: {', '.join(roles)}")
            g.user = user
            return fn(*a, **kw)
        return wrapper
    return deco
