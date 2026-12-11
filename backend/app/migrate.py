"""Простой раннер миграций: применяет migrations/*.sql по порядку, один раз каждую.

Запуск: python -m app.migrate
"""
import glob
import os
import sys

from .db import DB, IS_PG

PK = "SERIAL PRIMARY KEY" if IS_PG else "INTEGER PRIMARY KEY AUTOINCREMENT"
MIG_DIR = os.path.join(os.path.dirname(__file__), "..", "migrations")


def run():
    db = DB()
    db.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version VARCHAR(100) PRIMARY KEY)")
    db.conn.commit()
    done = {r["version"] for r in db.all("SELECT version FROM schema_migrations")}
    for path in sorted(glob.glob(os.path.join(MIG_DIR, "*.sql"))):
        version = os.path.basename(path)
        if version in done:
            continue
        sql = open(path, encoding="utf-8").read().replace("{PK}", PK)
        with db.tx():
            for stmt in [s.strip() for s in sql.split(";") if s.strip()]:
                db.execute(stmt)
            db.execute("INSERT INTO schema_migrations (version) VALUES (?)", (version,))
        print(f"applied {version}")
    db.close()
    print("migrations: OK")


if __name__ == "__main__":
    try:
        run()
    except Exception as e:  # noqa
        print("migration failed:", e, file=sys.stderr)
        sys.exit(1)
