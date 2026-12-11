"""Тонкий слой доступа к БД.

Основная СУБД — PostgreSQL (psycopg2). Для быстрых локальных прогонов без Docker
поддерживается SQLite: SQL пишется с плейсхолдерами `?`, для PostgreSQL они
заменяются на `%s`. Блокировки строк (SELECT ... FOR UPDATE) используются в PostgreSQL;
в SQLite запись сериализуется через BEGIN IMMEDIATE.
"""
import json
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal

from flask import g

from .config import Config

IS_PG = Config.DATABASE_URL.startswith("postgres")
FOR_UPDATE = " FOR UPDATE" if IS_PG else ""

if IS_PG:
    import psycopg2
    import psycopg2.extras
    INTEGRITY_ERRORS = (psycopg2.IntegrityError,)
else:
    INTEGRITY_ERRORS = (sqlite3.IntegrityError,)

JSON_COLS = {"policies", "amenities", "scores"}


def clean(row):
    for k, v in list(row.items()):
        if isinstance(v, datetime):
            row[k] = v.strftime("%Y-%m-%d %H:%M:%S")
        elif isinstance(v, date):
            row[k] = v.isoformat()
        elif isinstance(v, Decimal):
            row[k] = float(v)
        elif k in JSON_COLS and isinstance(v, str):
            row[k] = json.loads(v)
    return row


class DB:
    def __init__(self):
        if IS_PG:
            self.conn = psycopg2.connect(Config.DATABASE_URL,
                                         cursor_factory=psycopg2.extras.RealDictCursor)
        else:
            path = Config.DATABASE_URL.replace("sqlite:///", "")
            self.conn = sqlite3.connect(path, timeout=30, isolation_level=None,
                                        check_same_thread=False)
            self.conn.row_factory = lambda cur, row: {d[0]: row[i] for i, d in enumerate(cur.description)}
            self.conn.execute("PRAGMA foreign_keys=ON")
            self.conn.execute("PRAGMA journal_mode=WAL")

    @staticmethod
    def _sql(sql):
        return sql.replace("?", "%s") if IS_PG else sql

    def execute(self, sql, params=()):
        cur = self.conn.cursor()
        cur.execute(self._sql(sql), tuple(params))
        return cur

    def all(self, sql, params=()):
        cur = self.execute(sql, params)
        rows = cur.fetchall() if cur.description else []
        return [clean(dict(r)) for r in rows]

    def one(self, sql, params=()):
        rows = self.all(sql, params)
        return rows[0] if rows else None

    def val(self, sql, params=()):
        row = self.one(sql, params)
        return next(iter(row.values())) if row else None

    def bulk_insert(self, table, cols, rows, conflict=""):
        """Многострочный INSERT чанками (быстрее, чем executemany по сети)."""
        for i in range(0, len(rows), 100):
            chunk = rows[i:i + 100]
            ph = ",".join("(" + ",".join("?" * len(cols)) + ")" for _ in chunk)
            flat = [v for r in chunk for v in r]
            self.execute(f"INSERT INTO {table} ({','.join(cols)}) VALUES {ph} {conflict}", flat)

    @contextmanager
    def tx(self):
        """Транзакция. Внутри — ACID: при исключении выполняется ROLLBACK."""
        if IS_PG:
            self.conn.commit()          # закрыть неявную транзакцию от предыдущих чтений
        else:
            self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield self
            self.conn.commit()
        except BaseException:
            self.conn.rollback()
            raise

    def close(self):
        try:
            if IS_PG:
                self.conn.rollback()
            self.conn.close()
        except Exception:
            pass


def get_db():
    if "db" not in g:
        g.db = DB()
    return g.db


def close_db(_exc=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()
