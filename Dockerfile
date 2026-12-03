# LabLog: self-contained image (code baked in, SQLite on the ./data bind mount).
# Rebuild after code or requirements changes:
#   docker compose up -d --build
FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HOME=/tmp \
    LABLOG_DATA_DIR=/app/data

RUN groupadd --gid 1000 app \
    && useradd --uid 1000 --gid 1000 --home-dir /tmp --shell /bin/sh --no-create-home app

COPY requirements.txt /tmp/requirements.txt
RUN pip install -r /tmp/requirements.txt && rm /tmp/requirements.txt

WORKDIR /app
COPY --chown=1000:1000 . /app
RUN DJANGO_SECRET_KEY=build-only python manage.py collectstatic --noinput \
    && mkdir -p /app/data && chown -R 1000:1000 /app/data /app/staticfiles

USER 1000:1000
EXPOSE 8005

ENTRYPOINT ["/app/docker/entrypoint.sh"]
CMD ["gunicorn", "lablog_project.wsgi:application", "--bind", "0.0.0.0:8005", "--workers", "2", "--threads", "4", "--access-logfile", "-"]
