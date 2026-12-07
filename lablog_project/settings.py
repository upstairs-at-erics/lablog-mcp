"""
LabLog settings. Everything that differs between machines comes from the environment (or `.env`),
so the same checkout runs under runserver, pytest and the Docker image unchanged.
"""

import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

# Packages the running image does not have yet (bind-mounted, so a recreate still sees them).
_vendor = BASE_DIR / ".vendor"
if _vendor.is_dir():
    import sys
    sys.path.insert(0, str(_vendor))


def env_bool(name, default=False):
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def env_list(name, default):
    raw = os.environ.get(name)
    if raw is None:
        return default
    return [item.strip() for item in raw.split(",") if item.strip()]


SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "dev-insecure-lablog-key-change-me")
DEBUG = env_bool("DJANGO_DEBUG", False)
ALLOWED_HOSTS = env_list("DJANGO_ALLOWED_HOSTS", ["*"])
CSRF_TRUSTED_ORIGINS = env_list("DJANGO_CSRF_TRUSTED_ORIGINS", [])

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "whitenoise.runserver_nostatic",
    "django.contrib.staticfiles",
    "rest_framework",
    "django_bootstrap_icons",
    "changelog",
]

MIDDLEWARE = [
    "changelog.middleware.LogIngestFastPathMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "changelog.middleware.CanonicalHostMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "lablog_project.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "OPTIONS": {
            # Uncached unless asked: the container bind-mounts the repo, so template edits show on refresh.
            "loaders": (
                [("django.template.loaders.cached.Loader", [
                    "django.template.loaders.filesystem.Loader",
                    "django.template.loaders.app_directories.Loader",
                ])]
                if env_bool("DJANGO_CACHE_TEMPLATES", False)
                else [
                    "django.template.loaders.filesystem.Loader",
                    "django.template.loaders.app_directories.Loader",
                ]
            ),
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "changelog.context_processors.navigation",
            ],
        },
    },
]

WSGI_APPLICATION = "lablog_project.wsgi.application"

DATA_DIR = Path(os.environ.get("LABLOG_DATA_DIR", BASE_DIR / "data"))
DATA_DIR.mkdir(parents=True, exist_ok=True)

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": os.environ.get("SQLITE_PATH", str(DATA_DIR / "db.sqlite3")),
        "OPTIONS": {
            "timeout": 20,
            "transaction_mode": "IMMEDIATE",
        },
    }
}

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-gb"
TIME_ZONE = "Europe/London"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"

# Same icon tags as Shakedown. SVGs are read from icons/mdi and the rendered
# copy (size and colour baked in) is cached so a page load does not fetch them again.
MD_ICONS_BASE_PATH = BASE_DIR / "icons" / "mdi"
BS_ICONS_CACHE = os.environ.get("BS_ICONS_CACHE", str(BASE_DIR / "data" / "icon_cache"))
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedStaticFilesStorage"},
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Machine logs (AppLogs) live in Redis Streams. Blank disables them; the UI and API report it instead of failing.
REDIS_URL = os.environ.get("REDIS_URL", "").strip()
# Safety cap per stream (approximate MAXLEN on every XADD), on top of time-based retention.
LABLOG_LOG_MAXLEN = int(os.environ.get("LABLOG_LOG_MAXLEN", "50000"))
# Seconds between automatic retention trims of one stream, so bursts of writes stay cheap.
LABLOG_LOG_TRIM_INTERVAL = int(os.environ.get("LABLOG_LOG_TRIM_INTERVAL", "60"))
# Prompt version text. The body is stored as given after newline normalisation; this is the only size cap.
LABLOG_PROMPT_MAX_CHARS = int(os.environ.get("LABLOG_PROMPT_MAX_CHARS", "262144"))
# Where the Performance self-test posts from inside the container: gunicorn on its own loopback.
LABLOG_SELFTEST_BASE_URL = os.environ.get("LABLOG_SELFTEST_BASE_URL", "http://127.0.0.1:8005").strip()

LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "changelog"
LOGOUT_REDIRECT_URL = "changelog"

# Browsers share cookies across ports, so another app on the same site can overwrite
# the default `sessionid` / `csrftoken` and sign this one out.
SESSION_COOKIE_NAME = os.environ.get("DJANGO_SESSION_COOKIE_NAME", "lablog_sessionid")
CSRF_COOKIE_NAME = os.environ.get("DJANGO_CSRF_COOKIE_NAME", "lablog_csrftoken")
# 30 days, renewed on every visit so an open browser does not fall off a cookie set weeks ago.
SESSION_COOKIE_AGE = 60 * 60 * 24 * 30
SESSION_SAVE_EVERY_REQUEST = True
SESSION_EXPIRE_AT_BROWSER_CLOSE = False
SESSION_COOKIE_SECURE = env_bool("DJANGO_SECURE_COOKIES", False)
CSRF_COOKIE_SECURE = SESSION_COOKIE_SECURE
# Browsers keep a separate cookie jar per hostname, so two names for this app look logged out.
# Empty disables the redirect (tests, and any host that is already the one you use).
CANONICAL_HOST = os.environ.get("LABLOG_CANONICAL_HOST", "").strip()

REST_FRAMEWORK = {
    "DEFAULT_RENDERER_CLASSES": [
        "rest_framework.renderers.JSONRenderer",
        "changelog.api.renderers.AppBrowsableAPIRenderer",
    ],
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "changelog.api.authentication.BearerTokenAuthentication",
        "changelog.api.authentication.CsrfSessionAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": ["changelog.api.permissions.TokenScopePermission"],
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.LimitOffsetPagination",
    "PAGE_SIZE": 100,
    "UNAUTHENTICATED_USER": "django.contrib.auth.models.AnonymousUser",
}

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "root": {"handlers": ["console"], "level": os.environ.get("DJANGO_LOG_LEVEL", "INFO")},
}
