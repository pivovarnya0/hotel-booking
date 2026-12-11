#!/bin/sh
set -e
echo "==> applying migrations"
python -m app.migrate
echo "==> seeding test data"
python -m app.seed
echo "==> starting API on :8000"
exec gunicorn -b 0.0.0.0:8000 -w "${WEB_CONCURRENCY:-2}" --threads 4 --timeout 30 \
     --access-logfile /dev/null "app:create_app()"
