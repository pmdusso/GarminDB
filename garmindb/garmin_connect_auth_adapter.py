"""Adapter around python-garminconnect authentication."""

__author__ = "Ilya Verchenko"
__copyright__ = "Copyright Ilya Verchenko"
__license__ = "GPL"

import logging
import os

import garminconnect
from garminconnect import (
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectTooManyRequestsError,
)


logger = logging.getLogger(__file__)


_NOT_FOUND_ERROR = getattr(garminconnect, "GarminConnectNotFoundError", None)
_GARMINCONNECT_ERRORS = tuple(
    e for e in (
        GarminConnectAuthenticationError,
        GarminConnectConnectionError,
        GarminConnectTooManyRequestsError,
        _NOT_FOUND_ERROR,
    )
    if e is not None
)


def _is_not_found(exc):
    """Detect HTTP 404 across garminconnect 0.3.3 (ConnectionError + .response) and >=0.3.11."""
    if _NOT_FOUND_ERROR is not None and isinstance(exc, _NOT_FOUND_ERROR):
        return True
    response = getattr(exc, "response", None)
    return getattr(response, "status_code", None) == 404


class GarminConnectAuthError(Exception):
    """Garmin Connect authentication or request failed."""


class GarminConnectNotFoundError(GarminConnectAuthError):
    """Garmin Connect has no data for the requested resource (HTTP 404)."""


class GarminConnectRateLimitError(Exception):
    """Garmin Connect rejected a request with HTTP 429 (too many requests).

    Not a subclass of GarminConnectAuthError on purpose: the download code catches that error per request and
    moves on, while further requests during a rate limit will almost certainly be rejected as well.
    """


class GarminConnectAuthAdapter:
    """Small GarminDB boundary around garminconnect.Garmin."""

    def __init__(self, gc_config, garmin_factory=None, mfa_prompt=None):
        """Create a new Garmin Connect auth adapter."""
        self.gc_config = gc_config
        self.garmin_factory = garmin_factory or self.__default_garmin_factory
        self.mfa_prompt = mfa_prompt or self.__prompt_mfa
        self.client = None
        self.profile = None
        self.display_name = None
        self.full_name = None

    @staticmethod
    def __default_garmin_factory(**kwargs):
        from garminconnect import Garmin

        return Garmin(**kwargs)

    @staticmethod
    def __prompt_mfa():
        return input("MFA code: ").strip()

    def __is_cn_domain(self):
        return self.gc_config.get_garmin_base_domain() == "garmin.cn"

    def __token_store_file(self):
        return self.gc_config.get_token_store_file()

    def login(self, allow_credential_fallback=True):
        """Authenticate using cached DI tokens first, then optionally configured credentials."""
        token_store_file = self.__token_store_file()
        if os.path.isfile(token_store_file):
            try:
                self.client = self.garmin_factory(is_cn=self.__is_cn_domain())
                self.client.login(token_store_file)
                self.__load_profile()
                return True
            except GarminConnectTooManyRequestsError as e:
                # A credential login while rate limited only adds SSO requests and is likely to be rejected as well.
                self.client = None
                raise GarminConnectAuthError(
                    f"Garmin Connect token login was rate limited, too many requests (HTTP 429): {e}; not falling back to credential login"
                ) from e
            except _GARMINCONNECT_ERRORS as e:
                self.client = None
                if not allow_credential_fallback:
                    raise GarminConnectAuthError(
                        f"Cached Garmin Connect token login failed for {token_store_file}: {e}; credential/MFA fallback disabled"
                    ) from e
                logger.warning(
                    "cached Garmin Connect token login failed for %s: %s; falling back to credential login",
                    token_store_file, e,
                )
        elif not allow_credential_fallback:
            raise GarminConnectAuthError(
                f"Cached Garmin Connect token store not found at {token_store_file}; credential/MFA fallback disabled"
            )
        username = self.gc_config.get_user()
        password = self.gc_config.get_password()
        if not username or not password:
            raise GarminConnectAuthError("Missing config: need username and password. Edit GarminConnectConfig.json.")

        try:
            self.client = self.garmin_factory(
                email=username,
                password=password,
                is_cn=self.__is_cn_domain(),
                prompt_mfa=self.mfa_prompt,
            )
            self.client.login(token_store_file)
            self.__load_profile()
            return True
        except _GARMINCONNECT_ERRORS as e:
            self.client = None
            raise GarminConnectAuthError(f"Garmin Connect login failed: {e}") from e

    def __load_profile(self):
        self.profile = self.client.connectapi("/userprofile-service/socialProfile")
        self.display_name = self.profile.get("displayName", getattr(self.client, "display_name", None))
        self.full_name = self.profile.get("fullName", getattr(self.client, "full_name", None))

    def connectapi(self, path, **kwargs):
        """Call a Garmin Connect JSON endpoint."""
        if self.client is None:
            raise GarminConnectAuthError("Garmin Connect client is not authenticated.")
        try:
            return self.client.connectapi(path, **kwargs)
        except GarminConnectTooManyRequestsError as e:
            raise GarminConnectRateLimitError(f"Garmin Connect API request rate limited, too many requests (HTTP 429): {e}") from e
        except _GARMINCONNECT_ERRORS as e:
            if _is_not_found(e):
                raise GarminConnectNotFoundError(f"Garmin Connect API request not found: {e}") from e
            raise GarminConnectAuthError(f"Garmin Connect API request failed: {e}") from e

    def download(self, path, **kwargs):
        """Download binary content from Garmin Connect."""
        if self.client is None:
            raise GarminConnectAuthError("Garmin Connect client is not authenticated.")
        try:
            return self.client.download(path, **kwargs)
        except GarminConnectTooManyRequestsError as e:
            raise GarminConnectRateLimitError(f"Garmin Connect download rate limited, too many requests (HTTP 429): {e}") from e
        except _GARMINCONNECT_ERRORS as e:
            if _is_not_found(e):
                raise GarminConnectNotFoundError(f"Garmin Connect download not found: {e}") from e
            raise GarminConnectAuthError(f"Garmin Connect download failed: {e}") from e
