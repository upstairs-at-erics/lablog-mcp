"""gunicorn.conf.py: env defaults, and webhook lines dropped from the access log."""

import importlib.util
from pathlib import Path

CONF = Path(__file__).resolve().parents[2] / "gunicorn.conf.py"


def load_conf(monkeypatch, **env):
    for name in ("GUNICORN_WORKERS", "GUNICORN_THREADS", "GUNICORN_RELOAD"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    spec = importlib.util.spec_from_file_location("lablog_gunicorn_config_under_test", CONF)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_gunicorn_defaults(monkeypatch):
    conf = load_conf(monkeypatch)
    assert conf.workers == 4
    assert conf.threads == 4
    assert conf.worker_class == "gthread"
    assert conf.keepalive == 5
    assert conf.reload is False
    assert conf.bind == "0.0.0.0:8005"
    assert conf.accesslog == "-"
    assert conf.logger_class is conf.QuietHookLogger


def test_gunicorn_env_overrides(monkeypatch):
    conf = load_conf(monkeypatch, GUNICORN_WORKERS="6", GUNICORN_THREADS="2", GUNICORN_RELOAD="true")
    assert conf.workers == 6 and conf.threads == 2 and conf.reload is True
    broken = load_conf(monkeypatch, GUNICORN_WORKERS="many", GUNICORN_THREADS="0", GUNICORN_RELOAD="no")
    assert broken.workers == 4 and broken.threads == 4 and broken.reload is False


def test_hook_access_lines_are_suppressed(monkeypatch):
    conf = load_conf(monkeypatch)
    assert conf.suppress_hook_access({"PATH_INFO": "/hooks/logs/abc123/"})
    assert conf.suppress_hook_access({"PATH_INFO": "/hooks/logs/abc123/batch/"})
    assert not conf.suppress_hook_access({"PATH_INFO": "/api/v1/logs/abc123/ingest/"})
    assert not conf.suppress_hook_access({"PATH_INFO": "/login/"})
    assert not conf.suppress_hook_access({})
