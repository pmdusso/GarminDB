"""Adapter around the official Garmin Connect Personal API."""

__author__ = "Pedro Martins Dusso"
__license__ = "GPL"

import base64
import hashlib
import json
import logging
import os
import time

import requests

from .garmin_connect_auth_adapter import (
    GarminConnectAuthError,
    GarminConnectNotFoundError,
    GarminConnectRateLimitError,
)


logger = logging.getLogger(__name__)

DEFAULT_PERSONAL_API_BASE_URL = "https://personal.connectapi.garmin.com"
TOKEN_EXCHANGE_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
PROFILE_SETTINGS_PATH = "/userprofile-service/userprofile/settings"
BINARY_ACCEPT = "application/zip, application/x-zip-compressed, application/octet-stream"
TOKEN_REFRESH_WINDOW_SECONDS = 3600
DEFAULT_TIMEOUT_SECONDS = 30
API_KEY_ENV_VARS = ("GARMIN_PERSONAL_API_KEY", "GARMIN_CONNECT_API_KEY")


def _read_key_file(path):
    """Read a Personal API key from a plain-text file, returning None if missing/empty."""
    if not path:
        return None
    expanded = os.path.expanduser(path)
    if not os.path.isfile(expanded):
        return None
    try:
        with open(expanded, "r", encoding="utf-8") as fh:
            key = fh.read().strip()
        return key or None
    except OSError as exc:
        raise GarminConnectAuthError(f"Failed to read Personal API key file {expanded}: {exc}") from exc


def resolve_personal_api_key(gc_config=None, api_key=None):
    """Resolve the Personal API key in priority order without logging its value.

    Priority:
      1. Explicit api_key argument
      2. Env GARMIN_PERSONAL_API_KEY
      3. Env GARMIN_CONNECT_API_KEY
      4. credentials.personal_api_key_file from config
      5. <config_dir>/personal_api_key (default ~/.GarminDb/personal_api_key)
    """
    if api_key is not None:
        cleaned = str(api_key).strip()
        if cleaned:
            return cleaned

    for env_var in API_KEY_ENV_VARS:
        val = os.environ.get(env_var, "").strip()
        if val:
            return val

    if gc_config is not None:
        key_file_getter = getattr(gc_config, "get_personal_api_key_file", None)
        if callable(key_file_getter):
            configured_file = key_file_getter()
            if configured_file:
                key = _read_key_file(configured_file)
                if key:
                    return key
                raise GarminConnectAuthError(f"Configured Personal API key file is missing or empty: {configured_file}")
        config_dir = getattr(gc_config, "config_dir", None)
        if config_dir:
            default_key = _read_key_file(os.path.join(config_dir, "personal_api_key"))
            if default_key:
                return default_key

    return _read_key_file(os.path.expanduser("~/.GarminDb/personal_api_key"))


def has_personal_api_key(gc_config=None, api_key=None):
    """Return True if a Personal API key is discoverable."""
    try:
        return bool(resolve_personal_api_key(gc_config=gc_config, api_key=api_key))
    except GarminConnectAuthError:
        return False


def _jwt_expiration(access_token):
    """Extract the numeric exp claim from a JWT without verifying its signature."""
    try:
        parts = access_token.split(".")
        payload_b64 = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(payload_b64.encode("ascii")).decode("utf-8"))
        return float(payload["exp"])
    except (IndexError, KeyError, TypeError, ValueError, UnicodeDecodeError) as exc:
        raise GarminConnectAuthError("Personal API token endpoint did not return a valid JWT with an exp claim.") from exc


def _extract_bearer_token(response):
    """Parse raw JWT text or JSON token payload from token exchange response."""
    raw = (response.text or "").strip()
    if not raw:
        raise GarminConnectAuthError("Personal API token endpoint returned an empty response.")
    if raw.startswith(("{", '"')):
        try:
            data = response.json()
            if isinstance(data, dict):
                token = data.get("access_token") or data.get("token")
                if isinstance(token, str) and token.strip():
                    return token.strip()
            elif isinstance(data, str) and data.strip():
                return data.strip()
        except ValueError:
            pass
    return raw.strip('"')


class GarminPersonalApiAdapter:
    """GarminDB auth/request adapter for the official Garmin Connect Personal API."""

    is_personal_api = True

    def __init__(
        self,
        gc_config=None,
        api_key=None,
        base_url=None,
        session=None,
        token_cache_file=None,
        timeout=DEFAULT_TIMEOUT_SECONDS,
        clock=None,
        sleep_fn=None,
    ):
        self.gc_config = gc_config
        self._explicit_api_key = api_key
        resolved_base = base_url or os.environ.get("GARMIN_PERSONAL_API_BASE_URL") or DEFAULT_PERSONAL_API_BASE_URL
        self.base_url = resolved_base.rstrip("/")
        self._session = session or requests.Session()
        self._timeout = timeout
        self._clock = clock or time.time
        self._sleep = sleep_fn or time.sleep
        self._token_cache_file = self._resolve_cache_file(token_cache_file)
        self._access_token = None
        self._expires_at = 0.0
        self.profile = None
        self.display_name = None
        self.full_name = None

    def __repr__(self):
        return f"{type(self).__name__}(base_url={self.base_url!r})"

    def _resolve_cache_file(self, explicit_path):
        if explicit_path:
            return os.path.expanduser(str(explicit_path))
        if self.gc_config is not None:
            getter = getattr(self.gc_config, "get_personal_api_token_cache_file", None)
            if callable(getter):
                cache_path = getter()
                if cache_path:
                    return str(cache_path)
            config_dir = getattr(self.gc_config, "config_dir", None)
            if config_dir:
                return os.path.join(str(config_dir), "personal_api_bearer_token.json")
        return os.path.expanduser("~/.GarminDb/personal_api_bearer_token.json")

    def _get_api_key(self):
        key = resolve_personal_api_key(self.gc_config, api_key=self._explicit_api_key)
        if not key:
            raise GarminConnectAuthError(
                "Missing Garmin Personal API key. Set GARMIN_PERSONAL_API_KEY or GARMIN_CONNECT_API_KEY, "
                "or create a key at https://connect.garmin.com/app/settings/personalApiToken."
            )
        return key

    def _fingerprint(self, api_key):
        return hashlib.sha256(f"{self.base_url}\0{api_key}".encode()).hexdigest()

    def _read_cached_token(self, fingerprint):
        path = self._token_cache_file
        if not path or not os.path.isfile(path):
            return None
        try:
            with open(path, "r", encoding="utf-8") as fh:
                cache = json.load(fh)
            if cache.get("fingerprint") != fingerprint:
                return None
            token = cache.get("access_token")
            expires_at = float(cache.get("expires_at", 0.0))
            if not isinstance(token, str) or not token:
                return None
            if expires_at - self._clock() <= TOKEN_REFRESH_WINDOW_SECONDS:
                return None
            return token, expires_at
        except (OSError, ValueError, TypeError, KeyError):
            logger.warning("Ignoring invalid Personal API bearer token cache at %s", path)
            return None

    def _write_cached_token(self, fingerprint, access_token, expires_at):
        path = self._token_cache_file
        if not path:
            return
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "fingerprint": fingerprint,
                        "access_token": access_token,
                        "expires_at": float(expires_at),
                    },
                    fh,
                )
        finally:
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass

    def obtain_token(self, force_refresh=False):
        """Return a valid bearer token, using the 0600 disk cache when fresh."""
        api_key = self._get_api_key()
        fingerprint = self._fingerprint(api_key)

        if not force_refresh:
            if self._access_token and self._expires_at - self._clock() > TOKEN_REFRESH_WINDOW_SECONDS:
                return self._access_token
            cached = self._read_cached_token(fingerprint)
            if cached is not None:
                self._access_token, self._expires_at = cached
                return self._access_token

        url = f"{self.base_url}{TOKEN_EXCHANGE_PATH}"
        response = None
        for attempt in range(1, 4):
            try:
                response = self._session.post(
                    url,
                    headers={"Authorization": f"ApiKey {api_key}", "Accept": "*/*"},
                    timeout=self._timeout,
                )
            except requests.RequestException as exc:
                raise GarminConnectAuthError(
                    f"Garmin Personal API token exchange network error: {type(exc).__name__}"
                ) from exc
            if response.status_code not in (502, 503, 504) or attempt == 3:
                break
            self._sleep(attempt * 2)
        if response is None:
            raise GarminConnectAuthError("Garmin Personal API token exchange did not produce a response.")
        if response.status_code == 429:
            raise GarminConnectRateLimitError("Garmin Personal API token exchange rate limited (HTTP 429).")
        if response.status_code in (401, 403):
            raise GarminConnectAuthError(
                f"Garmin Personal API key rejected (HTTP {response.status_code}). "
                "Verify or regenerate your key at https://connect.garmin.com/app/settings/personalApiToken."
            )
        if not response.ok:
            raise GarminConnectAuthError(
                f"Garmin Personal API token exchange failed (HTTP {response.status_code})."
            )

        access_token = _extract_bearer_token(response)
        expires_at = _jwt_expiration(access_token)
        self._access_token = access_token
        self._expires_at = expires_at
        self._write_cached_token(fingerprint, access_token, expires_at)
        return access_token

    def login(self):
        """Authenticate with Personal API and fetch user profile settings."""
        self.obtain_token()
        profile = self.connectapi(PROFILE_SETTINGS_PATH)
        self.profile = profile if isinstance(profile, dict) else {}
        self.display_name = self.profile.get("displayName")
        self.full_name = self.profile.get("fullName") or self.display_name
        return True

    def _request(self, path, params=None, accept="application/json"):
        if not self._access_token:
            raise GarminConnectAuthError("Garmin Personal API client is not authenticated.")

        normalized_path = path if path.startswith("/") else f"/{path}"
        url = f"{self.base_url}{normalized_path}"

        for attempt in range(2):
            if self._expires_at and self._expires_at - self._clock() <= TOKEN_REFRESH_WINDOW_SECONDS:
                self.obtain_token(force_refresh=True)
            try:
                response = self._session.get(
                    url,
                    params=params,
                    headers={"Authorization": f"Bearer {self._access_token}", "Accept": accept},
                    timeout=self._timeout,
                )
            except requests.RequestException as exc:
                raise GarminConnectAuthError(
                    f"Garmin Personal API request failed for {normalized_path}: {type(exc).__name__}"
                ) from exc

            if response.status_code == 401 and attempt == 0:
                self.obtain_token(force_refresh=True)
                continue
            if response.status_code == 404:
                raise GarminConnectNotFoundError(
                    f"Garmin Personal API resource not found (HTTP 404): {normalized_path}"
                )
            if response.status_code == 429:
                raise GarminConnectRateLimitError(
                    f"Garmin Personal API request rate limited, too many requests (HTTP 429): {normalized_path}"
                )
            if response.status_code in (401, 403):
                raise GarminConnectAuthError(
                    f"Garmin Personal API unauthorized (HTTP {response.status_code}) for {normalized_path}. "
                    "Verify or regenerate your key at https://connect.garmin.com/app/settings/personalApiToken."
                )
            if not response.ok:
                raise GarminConnectAuthError(
                    f"Garmin Personal API request failed (HTTP {response.status_code}) for {normalized_path}"
                )
            return response

        raise GarminConnectAuthError(f"Garmin Personal API request failed after retry for {normalized_path}")

    def connectapi(self, path, **kwargs):
        """Call a Garmin Personal API JSON endpoint."""
        response = self._request(path, params=kwargs.get("params"), accept="application/json")
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError as exc:
            raise GarminConnectAuthError(f"Invalid JSON from Garmin Personal API for {path}") from exc

    def download(self, path, **kwargs):
        """Download binary content (ZIP/FIT) from Garmin Personal API."""
        response = self._request(path, params=kwargs.get("params"), accept=BINARY_ACCEPT)
        return response.content
