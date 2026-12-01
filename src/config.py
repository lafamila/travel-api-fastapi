from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv

load_dotenv()


def _get_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _get_csv(name: str, default: str) -> list[str]:
    raw = os.getenv(name, default)
    return [item.strip() for item in raw.split(",") if item.strip()]


def _get_callback_route_path(redirect_uri: str) -> str:
    path = urlsplit(redirect_uri).path or "/api/session/oidc/callback"
    if path == "/api":
        return "/"
    if path.startswith("/api/"):
        return path[len("/api") :]
    raise ValueError("TRAVEL_OIDC_REDIRECT_URI path must start with /api/")


AUTH_ISSUER_URL = os.getenv("AUTH_ISSUER_URL", "http://localhost:3032").rstrip("/")
AUTH_API_BASE_URL = os.getenv("AUTH_API_BASE_URL", AUTH_ISSUER_URL).rstrip("/")
AUTH_JWKS_URL = os.getenv("AUTH_JWKS_URL", f"{AUTH_ISSUER_URL}/oauth/jwks")
AUTH_AUDIENCE = os.getenv("AUTH_AUDIENCE", "service:travel")
AUTH_JWKS_CACHE_SECONDS = int(os.getenv("AUTH_JWKS_CACHE_SECONDS", "300"))

TRAVEL_ALLOWED_ORIGINS = _get_csv(
    "TRAVEL_ALLOWED_ORIGINS",
    "http://localhost:3043,http://127.0.0.1:3043,https://map.lafamila.xyz",
)
TRAVEL_WEB_BASE_URL = os.getenv("TRAVEL_WEB_BASE_URL", "http://localhost:3043").rstrip(
    "/"
)
TRAVEL_OIDC_CLIENT_ID = os.getenv("TRAVEL_OIDC_CLIENT_ID", "travel-api")
TRAVEL_OIDC_CLIENT_SECRET = os.getenv("TRAVEL_OIDC_CLIENT_SECRET")
TRAVEL_OIDC_REDIRECT_URI = os.getenv(
    "TRAVEL_OIDC_REDIRECT_URI",
    "http://localhost:8010/api/session/oidc/callback",
)
TRAVEL_OIDC_CALLBACK_ROUTE_PATH = _get_callback_route_path(TRAVEL_OIDC_REDIRECT_URI)
TRAVEL_SESSION_COOKIE_NAME = os.getenv(
    "TRAVEL_SESSION_COOKIE_NAME", "teddy_travel_session"
)
TRAVEL_SESSION_COOKIE_SECURE = _get_bool("TRAVEL_SESSION_COOKIE_SECURE", False)
TRAVEL_SESSION_COOKIE_SAMESITE = os.getenv("TRAVEL_SESSION_COOKIE_SAMESITE", "lax")
TRAVEL_SESSION_COOKIE_DOMAIN = os.getenv("TRAVEL_SESSION_COOKIE_DOMAIN") or None
TRAVEL_SESSION_MAX_AGE_SECONDS = int(
    os.getenv("TRAVEL_SESSION_MAX_AGE_SECONDS", str(7 * 24 * 60 * 60))
)

TRAVEL_TODO_MEMO_ORIGIN = os.getenv(
    "TRAVEL_TODO_MEMO_ORIGIN", "http://127.0.0.1:20024"
).rstrip("/")
TRAVEL_TODO_MEMO_ENCRYPTION_KEY = os.getenv(
    "TRAVEL_TODO_MEMO_ENCRYPTION_KEY", ""
).strip()
TRAVEL_TODO_MEMO_TRUSTED_ORIGINS = _get_csv(
    "TRAVEL_TODO_MEMO_TRUSTED_ORIGINS", TRAVEL_WEB_BASE_URL
)
TRAVEL_TODO_MEMO_TIMEOUT_SECONDS = max(
    0.5,
    min(30.0, float(os.getenv("TRAVEL_TODO_MEMO_TIMEOUT_SECONDS", "10"))),
)

AUTH_SERVICE_KEY_ID = os.getenv("AUTH_SERVICE_KEY_ID", "").strip()
AUTH_SERVICE_SECRET = os.getenv("AUTH_SERVICE_SECRET", "").strip()
TRAVEL_LEGACY_OWNER_LOGIN_ID = os.getenv(
    "TRAVEL_LEGACY_OWNER_LOGIN_ID", "lafamila"
).strip()
TRAVEL_ENABLE_PLAYWRIGHT_FALLBACK = _get_bool(
    "TRAVEL_ENABLE_PLAYWRIGHT_FALLBACK", False
)

# Global place discovery. The default is Photon's best-effort public demo;
# deployments can point this at a private Photon-compatible /api endpoint.
TRAVEL_PLACE_DISCOVERY_URL = os.getenv(
    "TRAVEL_PLACE_DISCOVERY_URL", "https://photon.komoot.io/api"
).strip()
TRAVEL_PLACE_DISCOVERY_USER_AGENT = os.getenv(
    "TRAVEL_PLACE_DISCOVERY_USER_AGENT",
    "teddy-travel/1.0 (https://map.lafamila.xyz)",
).strip()
TRAVEL_PLACE_DISCOVERY_TIMEOUT_SECONDS = max(
    0.5,
    min(10.0, float(os.getenv("TRAVEL_PLACE_DISCOVERY_TIMEOUT_SECONDS", "3"))),
)
TRAVEL_PLACE_REVERSE_TIMEOUT_SECONDS = max(
    0.5,
    min(10.0, float(os.getenv("TRAVEL_PLACE_REVERSE_TIMEOUT_SECONDS", "8"))),
)
TRAVEL_PLACE_DISCOVERY_RESULT_LIMIT = max(
    1,
    min(10, int(os.getenv("TRAVEL_PLACE_DISCOVERY_RESULT_LIMIT", "6"))),
)
TRAVEL_PLACE_DISCOVERY_CACHE_TTL_SECONDS = max(
    0,
    min(86400, int(os.getenv("TRAVEL_PLACE_DISCOVERY_CACHE_TTL_SECONDS", "900"))),
)
TRAVEL_PLACE_DISCOVERY_CACHE_MAX_ENTRIES = max(
    1,
    min(4096, int(os.getenv("TRAVEL_PLACE_DISCOVERY_CACHE_MAX_ENTRIES", "256"))),
)
TRAVEL_PLACE_DISCOVERY_USER_RATE_LIMIT_PER_MINUTE = max(
    1,
    min(
        120,
        int(os.getenv("TRAVEL_PLACE_DISCOVERY_USER_RATE_LIMIT_PER_MINUTE", "12")),
    ),
)
TRAVEL_PLACE_DISCOVERY_UPSTREAM_RATE_LIMIT_PER_MINUTE = max(
    1,
    min(
        120,
        int(os.getenv("TRAVEL_PLACE_DISCOVERY_UPSTREAM_RATE_LIMIT_PER_MINUTE", "30")),
    ),
)

# Photo import playground. Local imports are disabled unless both roots are set.
TRAVEL_IMPORT_LOCAL_ROOT = os.getenv("TRAVEL_IMPORT_LOCAL_ROOT", "").strip()
TRAVEL_IMPORT_OUTPUT_ROOT = os.getenv("TRAVEL_IMPORT_OUTPUT_ROOT", "").strip()
TRAVEL_IMPORT_PUBLISH_ENABLED = _get_bool("TRAVEL_IMPORT_PUBLISH_ENABLED", False)
TRAVEL_IMPORT_MAX_ZIP_FILES = int(os.getenv("TRAVEL_IMPORT_MAX_ZIP_FILES", "2000"))
TRAVEL_IMPORT_MAX_ZIP_EXPANDED_BYTES = int(
    os.getenv("TRAVEL_IMPORT_MAX_ZIP_EXPANDED_BYTES", str(10 * 1024**3))
)
TRAVEL_IMPORT_MAX_UPLOAD_BYTES = int(
    os.getenv("TRAVEL_IMPORT_MAX_UPLOAD_BYTES", str(2 * 1024**3))
)
TRAVEL_IMPORT_JOB_STALE_SECONDS = int(
    os.getenv("TRAVEL_IMPORT_JOB_STALE_SECONDS", "900")
)
TRAVEL_IMPORT_WORKER_POLL_SECONDS = float(
    os.getenv("TRAVEL_IMPORT_WORKER_POLL_SECONDS", "2")
)
TRAVEL_IMPORT_NOMINATIM_BASE_URL = os.getenv(
    "TRAVEL_IMPORT_NOMINATIM_BASE_URL", "https://nominatim.openstreetmap.org"
).rstrip("/")
TRAVEL_IMPORT_NOMINATIM_USER_AGENT = os.getenv(
    "TRAVEL_IMPORT_NOMINATIM_USER_AGENT",
    "teddy-travel-import/1.0 (https://map.lafamila.xyz)",
).strip()


def import_local_root() -> Path | None:
    return Path(TRAVEL_IMPORT_LOCAL_ROOT).expanduser() if TRAVEL_IMPORT_LOCAL_ROOT else None


def import_output_root() -> Path | None:
    return (
        Path(TRAVEL_IMPORT_OUTPUT_ROOT).expanduser()
        if TRAVEL_IMPORT_OUTPUT_ROOT
        else None
    )
