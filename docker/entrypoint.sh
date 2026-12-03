#!/bin/sh
set -e
python manage.py migrate --noinput
python manage.py record_system_snapshot >/dev/null || true
exec "$@"
