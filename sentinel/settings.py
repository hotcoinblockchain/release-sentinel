import json
import os
from ipaddress import ip_address
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from django.templatetags.static import static
from django.urls import reverse_lazy

from .presentation_time import load_system_timezone


def positive_setting(name, default, convert, *, allow_zero=False):
    try:
        value = convert(os.environ.get(name, default))
    except ValueError as exc:
        raise ImproperlyConfigured(f"{name} must be numeric") from exc
    if not (0 <= value < float("inf")) or (not allow_zero and value == 0):
        raise ImproperlyConfigured(f"{name} is outside the valid range")
    return value


def github_egress_ips():
    name = "SENTINEL_GITHUB_ANONYMOUS_EGRESS_IPS"
    try:
        addresses = json.loads(os.environ.get(name, "{}"))
        if not isinstance(addresses, dict) or any(
            not route or not isinstance(address, str) or "%" in address for route, address in addresses.items()
        ):
            raise ValueError
        return {route: str(ip_address(address)) for route, address in addresses.items()}
    except ValueError as exc:
        raise ImproperlyConfigured(f"{name} must map direct or proxy routes to IPv4 or IPv6 addresses") from exc


DEBUG = os.environ.get("SENTINEL_DEBUG", "1") == "1"
SECRET_KEY = os.environ.get("SENTINEL_SECRET_KEY")
if not SECRET_KEY:
    if not DEBUG:
        raise ImproperlyConfigured("SENTINEL_SECRET_KEY is required when SENTINEL_DEBUG=0")
    SECRET_KEY = "django-insecure-release-sentinel-local-development"
CREDENTIAL_KEY = os.environ.get("SENTINEL_CREDENTIAL_KEY", "")

ALLOWED_HOSTS = os.environ.get("SENTINEL_ALLOWED_HOSTS", "127.0.0.1,localhost,[::1]").split(",")
ALLOWED_HOSTS = [host.strip() for host in ALLOWED_HOSTS if host.strip()]
CSRF_TRUSTED_ORIGINS = [
    origin.strip() for origin in os.environ.get("SENTINEL_CSRF_TRUSTED_ORIGINS", "").split(",") if origin.strip()
]
INSTALLED_APPS = [
    "unfold.apps.BasicAppConfig",
    "sentinel.admin_site.ReleaseSentinelAdminConfig",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "rest_framework",
    "sentinel.management_api",
    "sentinel.monitoring",
    "sentinel.system_settings",
]
UNFOLD = {
    "SITE_TITLE": "Release Sentinel",
    "SITE_HEADER": "Release Sentinel",
    "SITE_SYMBOL": "monitor_heart",
    "STYLES": [lambda request: static("release_sentinel/admin.css")],
    "SHOW_VIEW_ON_SITE": False,
    "COLORS": {
        "primary": {
            "50": "#f0fdfa", "100": "#ccfbf1", "200": "#99f6e4", "300": "#5eead4",
            "400": "#2dd4bf", "500": "#14b8a6", "600": "#0f766e", "700": "#11635d",
            "800": "#115e59", "900": "#134e4a", "950": "#042f2e",
        },
    },
    "SIDEBAR": {
        "show_all_applications": False,
        "navigation": "sentinel.admin_site.sidebar_navigation",
    },
    "TABS": [
        {
            "models": ["auth.user", "auth.group"],
            "items": [
                {"title": "用户", "link": reverse_lazy("admin:auth_user_changelist"),
                 "permission": "sentinel.admin_site.can_list_users"},
                {"title": "权限组", "link": reverse_lazy("admin:auth_group_changelist"),
                 "permission": "sentinel.admin_site.can_list_groups"},
            ],
        },
        {
            "page": "data_maintenance",
            "items": [
                {"title": "日志清理", "link": reverse_lazy("admin:system_settings_logretentionsettings_changelist"),
                 "permission": "sentinel.system_settings.admin.can_view_log_retention_tab"},
                {"title": "备份与还原", "link": reverse_lazy("admin:system_settings_configurationbackup_changelist"),
                 "permission": "sentinel.system_settings.admin.can_view_backup_tab"},
            ],
        },
    ],
}
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "sentinel.presentation_time.SystemTimeZoneMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
ROOT_URLCONF = "sentinel.urls"
LOGIN_REDIRECT_URL = "admin:index"
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [Path(__file__).resolve().parent / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "libraries": {"sentinel_admin_actions": "sentinel.admin_actions"},
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]
WSGI_APPLICATION = "sentinel.wsgi.application"
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": Path(os.environ.get("SENTINEL_DB_PATH", "db.sqlite3")).expanduser().resolve(),
        "OPTIONS": {"timeout": 10, "transaction_mode": "IMMEDIATE"},
    }
}
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": f"django.contrib.auth.password_validation.{validator}"}
    for validator in (
        "UserAttributeSimilarityValidator",
        "MinimumLengthValidator",
        "CommonPasswordValidator",
        "NumericPasswordValidator",
    )
]
LANGUAGE_CODE = "zh-hans"
LOCALE_PATHS = [Path(__file__).resolve().parent / "locale"]
SYSTEM_TIME_ZONE = load_system_timezone()
# Django requires a named zone. The display middleware also handles copied, unnamed system zones.
_system_timezone_name = getattr(SYSTEM_TIME_ZONE, "key", None)
TIME_ZONE = "UTC" if _system_timezone_name in (None, "local") else _system_timezone_name
USE_I18N = True
USE_TZ = True
STATIC_URL = "/static/"
STATICFILES_DIRS = [Path(__file__).resolve().parent / "static"]
STATIC_ROOT = Path("staticfiles").resolve()
API_BATCH_LIMIT = positive_setting("SENTINEL_API_BATCH_LIMIT", 100, int)
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

GITHUB_MIN_REQUEST_INTERVAL = positive_setting(
    "SENTINEL_GITHUB_MIN_REQUEST_INTERVAL", 1.0, float, allow_zero=True
)
GITHUB_ANONYMOUS_EGRESS_IPS = github_egress_ips()
GITHUB_MAX_PAGES = positive_setting("SENTINEL_GITHUB_MAX_PAGES", 100, int)
GITHUB_TIMEOUT = positive_setting("SENTINEL_GITHUB_TIMEOUT", 10.0, float)
GITLAB_MAX_PAGES = positive_setting("SENTINEL_GITLAB_MAX_PAGES", GITHUB_MAX_PAGES, int)
GITLAB_TIMEOUT = positive_setting("SENTINEL_GITLAB_TIMEOUT", 10.0, float)
GIT_TIMEOUT = positive_setting("SENTINEL_GIT_TIMEOUT", 15.0, float)
WEB_TIMEOUT = positive_setting("SENTINEL_WEB_TIMEOUT", 10.0, float)
WEB_TOTAL_TIMEOUT = positive_setting("SENTINEL_WEB_TOTAL_TIMEOUT", 20.0, float)
WEB_MAX_BYTES = positive_setting("SENTINEL_WEB_MAX_BYTES", 2 * 1024 * 1024, int)
WEB_MAX_REDIRECTS = positive_setting("SENTINEL_WEB_MAX_REDIRECTS", 5, int, allow_zero=True)
WEB_MAX_CANDIDATES = positive_setting("SENTINEL_WEB_MAX_CANDIDATES", 5000, int)
WEB_MAX_MATCHES = positive_setting("SENTINEL_WEB_MAX_MATCHES", 5000, int)
WEB_REGEX_TIMEOUT = positive_setting("SENTINEL_WEB_REGEX_TIMEOUT", 0.5, float)
REGISTRY_TIMEOUT = positive_setting("SENTINEL_REGISTRY_TIMEOUT", 15.0, float)
REGISTRY_MAX_BYTES = positive_setting("SENTINEL_REGISTRY_MAX_BYTES", 32 * 1024 * 1024, int)
REGISTRY_MAX_PAGES = positive_setting("SENTINEL_REGISTRY_MAX_PAGES", 100, int)
WEBHOOK_TIMEOUT = positive_setting("SENTINEL_WEBHOOK_TIMEOUT", 10.0, float)
WORKER_POLL_INTERVAL = positive_setting("SENTINEL_WORKER_POLL_INTERVAL", 5.0, float)
WORKER_STALE_AFTER = positive_setting("SENTINEL_WORKER_STALE_AFTER", 300.0, float)
WORKER_BATCH_SIZE = positive_setting("SENTINEL_WORKER_BATCH_SIZE", 5, int)
DELIVERY_BATCH_SIZE = positive_setting("SENTINEL_DELIVERY_BATCH_SIZE", 20, int)

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "sentinel": {
            "()": "sentinel.presentation_time.SystemTimeFormatter",
            "format": "%(asctime)s %(levelname)s %(message)s",
        },
    },
    "handlers": {"console": {"class": "logging.StreamHandler", "formatter": "sentinel"}},
    "loggers": {
        "sentinel": {"handlers": ["console"], "level": "INFO", "propagate": False},
        "httpx": {"level": "WARNING"},
        "httpcore": {"level": "WARNING"},
    },
}
