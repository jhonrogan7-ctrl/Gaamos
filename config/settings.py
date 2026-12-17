import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = os.environ.get("SECRET_KEY", "django-insecure-dev-only")
DEBUG = os.environ.get("DEBUG", "0") == "1"
ALLOWED_HOSTS = os.environ.get("ALLOWED_HOSTS", "*").split(",")
BASE_DOMAIN = os.environ.get("BASE_DOMAIN", "gaamos.io")
RESERVED_SUBDOMAINS = {"app", "www", "menu", "admin", "api", "static", "media", "gaamos"}
# A venue's own domain -> its tenant slug ("host=slug,host=slug"). Operator-managed.
from config.custom_domains import (  # noqa: E402
    DEFAULT_CUSTOM_DOMAINS, custom_domain_origins, parse_custom_domains, with_custom_hosts)
CUSTOM_DOMAINS = parse_custom_domains(os.environ.get("CUSTOM_DOMAINS", DEFAULT_CUSTOM_DOMAINS))
ALLOWED_HOSTS = with_custom_hosts(ALLOWED_HOSTS, CUSTOM_DOMAINS)

# Behind Cloudflare Tunnel — TLS terminated at the edge, forwarded as plain HTTP.
# Trust the forwarded proto so Django treats requests as secure and CSRF accepts
# the HTTPS origin (login/POST would otherwise 403). Locked stack decision.
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
CSRF_TRUSTED_ORIGINS = os.environ.get(
    "CSRF_TRUSTED_ORIGINS", f"https://{BASE_DOMAIN},https://*.{BASE_DOMAIN}"
).split(",")
CSRF_TRUSTED_ORIGINS += custom_domain_origins(CUSTOM_DOMAINS)

# Production-only hardening. Skipped under DEBUG (local dev over plain HTTP),
# so these never break the dev login flow. In prod, TLS is terminated at the
# Cloudflare edge and forwarded as HTTP — SECURE_PROXY_SSL_HEADER (above) makes
# request.is_secure() True, so SECURE_SSL_REDIRECT does NOT loop.
if not DEBUG:
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_SSL_REDIRECT = True
    SECURE_CONTENT_TYPE_NOSNIFF = True
    SECURE_HSTS_SECONDS = 31536000  # 1 year
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True  # all *.gaamos.io tenants are HTTPS via CF
    SECURE_HSTS_PRELOAD = False  # flip True only after submitting to hstspreload.org

INSTALLED_APPS = [
    "django.contrib.contenttypes",
    "django.contrib.auth",
    "django.contrib.admin",
    "django.contrib.messages",
    "django.contrib.sessions",
    "django.contrib.staticfiles",
    "django.contrib.postgres",     # pg_trgm lookups + GIN opclass indexes
    "core",
    "menu",
    "ops",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.locale.LocaleMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "menu.middleware.TenantMiddleware",
    "menu.middleware.MembershipMiddleware",
    "menu.middleware.RateLimitMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [{
    "BACKEND": "django.template.backends.django.DjangoTemplates",
    "DIRS": [BASE_DIR / "templates"],
    "APP_DIRS": True,
    "OPTIONS": {"context_processors": [
        "django.template.context_processors.request",
        "django.contrib.auth.context_processors.auth",
        "django.contrib.messages.context_processors.messages",
        "core.context_processors.asset_version",
        "core.context_processors.base_domain",
    ]},
}]

WSGI_APPLICATION = "config.wsgi.application"

LOGIN_URL = "/dashboard/login/"

CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
GUEST_RATE_LIMIT = int(os.environ.get("GUEST_RATE_LIMIT", "120"))
GUEST_RATE_WINDOW = int(os.environ.get("GUEST_RATE_WINDOW", "60"))

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.environ.get("POSTGRES_DB", "gaamos"),
        "USER": os.environ.get("POSTGRES_USER", "gaamos"),
        "PASSWORD": os.environ.get("POSTGRES_PASSWORD", "gaamos"),
        "HOST": os.environ.get("POSTGRES_HOST", "db"),
        "PORT": os.environ.get("POSTGRES_PORT", "5432"),
    }
}

LANGUAGE_CODE = "en"
LANGUAGES = [("en", "English"), ("ne", "नेपाली"), ("ka", "ქართული")]
LOCALE_PATHS = [BASE_DIR / "locale"]
TIME_ZONE = "Asia/Kathmandu"
USE_I18N = True
USE_TZ = True

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"]
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedStaticFilesStorage"},
}

MEDIA_URL = "/media/"
MEDIA_ROOT = os.environ.get("MEDIA_ROOT", str(BASE_DIR / "media"))

# Telegram lead alerts — ping the team chat when a new landing lead is captured.
# Both live only in .env (gitignored). Unset = feature off (stage stays quiet).
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
LEAD_NOTIFY_CHAT_ID = os.environ.get("LEAD_NOTIFY_CHAT_ID", "")

# NepalOTP — SMS delivery for guest phone verification.
# All three live only in .env (gitignored); unset = feature off (fail-soft no-op).
NEPALOTP_API_KEY = os.environ.get("NEPALOTP_API_KEY", "")
NEPALOTP_SENDER_ID = os.environ.get("NEPALOTP_SENDER_ID", "")
NEPALOTP_URL = os.environ.get("NEPALOTP_URL", "")

# Google Gemini / Imagen — image generation for the menu-from-pdf pipeline.
# Key lives only in .env (gitignored); never commit it.
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_IMAGE_MODEL = os.environ.get("GEMINI_IMAGE_MODEL", "gemini-2.5-flash-image")
GEMINI_EMBED_MODEL = os.environ.get("GEMINI_EMBED_MODEL", "gemini-embedding-001")
GEMINI_VISION_MODEL = os.environ.get("GEMINI_VISION_MODEL", "gemini-2.5-flash")
LIBRARY_MATCH_THRESHOLD = float(os.environ.get("LIBRARY_MATCH_THRESHOLD", "0.75"))
ITEM_MATCH_THRESHOLD = float(os.environ.get("ITEM_MATCH_THRESHOLD", "0.85"))
# Below this extractor confidence a scanned item is flagged for human review.
SCAN_CONFIDENCE_THRESHOLD = float(os.environ.get("SCAN_CONFIDENCE_THRESHOLD", "0.7"))
# Which photo source the bulk scan image job uses when the library has no match.
SCAN_IMAGE_SOURCE = os.environ.get("SCAN_IMAGE_SOURCE", "pexels")

# NVIDIA-hosted FLUX — the working image-generation backend while Gemini image
# gen is blocked on billing. Key lives only in .env (gitignored).
NVIDIA_API_KEY = os.environ.get("NVIDIA_API_KEY", "")
NVIDIA_IMAGE_MODEL = os.environ.get("NVIDIA_IMAGE_MODEL",
                                    "black-forest-labs/flux.2-klein-4b")
NVIDIA_BASE_URL = os.environ.get(
    "NVIDIA_BASE_URL", "https://integrate.api.nvidia.com/v1")
# Probed 2026-07-30 against the live key. Do not change a model ID without
# re-running `probe_models` — listing a model is not the same as being able to
# invoke it (two embedding models are listed and 404 for this account).
NVIDIA_VISION_MODEL = os.environ.get(
    "NVIDIA_VISION_MODEL", "nvidia/nemotron-nano-12b-v2-vl")
NVIDIA_EMBED_MODEL = os.environ.get(
    "NVIDIA_EMBED_MODEL", "nvidia/nv-embedqa-e5-v5")
NVIDIA_TEXT_MODEL = os.environ.get(
    "NVIDIA_TEXT_MODEL", "meta/llama-3.3-70b-instruct")

# Requests per minute and a floor between consecutive calls, per model ID.
# `default` applies to any model not named here. Image generation keeps its
# ~10 s pacing; text and embed run at whatever the tier allows.
NVIDIA_RATE_LIMITS = {
    "default": {"rpm": 40, "min_interval": 0.0},
    NVIDIA_IMAGE_MODEL: {"rpm": 6, "min_interval": 10.0},
    NVIDIA_VISION_MODEL: {"rpm": 6, "min_interval": 2.0},
    NVIDIA_EMBED_MODEL: {"rpm": 60, "min_interval": 0.0},
    NVIDIA_TEXT_MODEL: {"rpm": 20, "min_interval": 0.0},
}

# Which vision backend `extract_menu_scan` uses: "nvidia" or "gemini".
MENU_EXTRACT_BACKEND = os.environ.get("MENU_EXTRACT_BACKEND", "nvidia")

# Second-look price verification in `extract_nv` (rule 6). OFF by default: it
# has only ever run against a stub verifier, so the number that matters — how
# many TRUE printed prices it nulls as collateral — does not exist yet. Turning
# it on doubles the vision calls per page. Measure on a real card first.
MENU_PRICE_VERIFY = os.environ.get("MENU_PRICE_VERIFY", "") == "1"

# --- Matcher thresholds (menu/matching.py) ---------------------------------
# Untuned by choice, not by neglect. `match_report --holdout` measures false
# matches against a truth set derived from the same key function layer 1
# (exact) uses -- so a fuzzy (trigram/vector) true positive is structurally
# impossible in that harness, and its false-match count for layers 2-3 does
# not measure what it appears to. Task 8 (phase-3 plan) evaluated this and
# explicitly declined to tune against it.
#
# What actually bounds the risk here is `AUTO_LAYERS` in menu/matching.py:
# layers 2-3 can only ever produce `suggested`, never `auto`, so a wrong fuzzy
# match costs one human click at the review gate, not a wrong photo reaching a
# paying guest. Do NOT tune `MENU_MATCH_HIGH` / `MENU_MATCH_MID` against
# `match_report`'s false-match number -- that requires human-judged ground
# truth on the rows layer 1 misses, which does not exist yet.
MENU_MATCH_HIGH = float(os.environ.get("MENU_MATCH_HIGH", "0.90"))
MENU_MATCH_MID = float(os.environ.get("MENU_MATCH_MID", "0.55"))
# Below this a trigram candidate is not worth a database row, let alone a
# human's attention. Spec §4 layer 2.
MENU_MATCH_TRIGRAM_FLOOR = float(os.environ.get("MENU_MATCH_TRIGRAM_FLOOR", "0.35"))

# Free stock-photo APIs for the image 'find' path (all from .env, never committed).
PEXELS_API_KEY = os.environ.get("PEXELS_API_KEY", "")
OPENVERSE_CLIENT_ID = os.environ.get("OPENVERSE_CLIENT_ID", "")
OPENVERSE_CLIENT_SECRET = os.environ.get("OPENVERSE_CLIENT_SECRET", "")

# Web Push (VAPID) — new-order notifications to dashboard staff. Absent keys
# disable push entirely rather than erroring: a venue must still be able to take
# orders on a deployment where push was never configured.
VAPID_PUBLIC_KEY = os.environ.get("VAPID_PUBLIC_KEY", "")
VAPID_PRIVATE_KEY = os.environ.get("VAPID_PRIVATE_KEY", "")
VAPID_ADMIN_EMAIL = os.environ.get("VAPID_ADMIN_EMAIL", "admin@gaamos.io")

# Celery + Redis — background-job foundation.
CELERY_BROKER_URL = os.environ.get("CELERY_BROKER_URL", "redis://redis:6379/0")
CELERY_RESULT_BACKEND = os.environ.get("CELERY_RESULT_BACKEND", "redis://redis:6379/1")
CELERY_TASK_ALWAYS_EAGER = os.environ.get("CELERY_TASK_ALWAYS_EAGER", "0") == "1"

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
