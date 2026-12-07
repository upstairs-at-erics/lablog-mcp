"""
Gunicorn config for LabLog. The process is started with `gunicorn -c gunicorn.conf.py lablog_project.wsgi:application`.

Environment (all optional):
  GUNICORN_WORKERS   worker processes (default 4)
  GUNICORN_THREADS   threads per worker (default 4)
  GUNICORN_RELOAD    restart workers when code changes (default false; set true for the bind-mounted dev stack)
"""

import os

from gunicorn.glogging import Logger

bind = "0.0.0.0:8005"
worker_class = "gthread"
keepalive = 5
accesslog = "-"
errorlog = "-"

_TRUE = {"1", "true", "yes", "on"}


def _int_env(name, default):
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


workers = _int_env("GUNICORN_WORKERS", 4)
threads = _int_env("GUNICORN_THREADS", 4)
reload = os.environ.get("GUNICORN_RELOAD", "false").strip().lower() in _TRUE


def suppress_hook_access(environ):
    """Webhook lines are too frequent to keep in the access log; every other path stays."""
    return (environ.get("PATH_INFO") or "").startswith("/hooks/logs/")


class QuietHookLogger(Logger):
    def access(self, resp, req, environ, request_time):
        if suppress_hook_access(environ):
            return
        super().access(resp, req, environ, request_time)


logger_class = QuietHookLogger
