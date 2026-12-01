# openoutreach/settings.py
"""Django settings for the local OpenOutreach dashboard and CLI host."""
from __future__ import annotations

import os
from pathlib import Path

from openoutfind import defaults as find_defaults

find_defaults.allow_async_unsafe()

ROOT_DIR = Path(__file__).resolve().parent.parent
BASE_DIR = ROOT_DIR


def state_dir(root: Path) -> Path:
    return root if (root / "manage.py").exists() else Path.home() / ".openoutreach"


STATE_DIR = state_dir(ROOT_DIR)
DATABASE_PATH = Path(os.environ.get("OPENOUTREACH_DB") or STATE_DIR / "data" / "db.sqlite3").expanduser()
DATABASE_PATH.parent.mkdir(parents=True, exist_ok=True)
os.environ.setdefault("OUTSEND_HOME", str(STATE_DIR))

from openoutsend import defaults as send_defaults  # noqa: E402

INSTALLED_APPS = [
    "django.contrib.sites",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "openoutreach.config.apps.ConfigAppConfig",
    "openoutfind.crm.apps.CrmConfig",
    "openoutfind.core.apps.CoreConfig",
    "agentic_fsm.backends.django",
    "openoutsend.core",
    "openoutsend.leads",
    "openoutsend.emails",
    "openoutreach.intelligence.apps.IntelligenceConfig",
]

SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY") or "local-dashboard-change-this-secret-key"
DEBUG = False
ROOT_URLCONF = "openoutreach.urls"
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
]
TEMPLATES = [{
    "BACKEND": "django.template.backends.django.DjangoTemplates",
    "DIRS": [],
    "APP_DIRS": True,
    "OPTIONS": {"context_processors": ["django.template.context_processors.request"]},
}]
DATABASES = {"default": {
    "ENGINE": "django.db.backends.sqlite3",
    "NAME": str(DATABASE_PATH),
    "OPTIONS": {"init_command": "PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;", "transaction_mode": "IMMEDIATE"},
}}
globals().update(find_defaults.app_settings(STATE_DIR, DATABASE_PATH))
globals().update(send_defaults.app_settings())
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
SITE_ID = 1
USE_TZ = True
TIME_ZONE = "UTC"
ALLOWED_HOSTS = list(dict.fromkeys(list(globals().get("ALLOWED_HOSTS", [])) + ["localhost", "127.0.0.1", "[::1]"]))
