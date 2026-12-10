"""Unit tests for GarminPersonalApiAdapter."""

import base64
import json
import os
import stat
import tempfile
import unittest
from unittest.mock import patch

import requests

from garmindb.garmin_connect_auth_adapter import (
    GarminConnectAuthError,
    GarminConnectNotFoundError,
    GarminConnectRateLimitError,
)
from garmindb.garmin_personal_api_adapter import (
    BINARY_ACCEPT,
    GarminPersonalApiAdapter,
    has_personal_api_key,
    resolve_personal_api_key,
)


def _make_jwt(exp):
    header = base64.urlsafe_b64encode(json.dumps({"alg": "HS256"}).encode()).decode().rstrip("=")
    payload = base64.urlsafe_b64encode(json.dumps({"exp": exp, "sub": "user"}).encode()).decode().rstrip("=")
    return f"{header}.{payload}.sig_canary_secret_token"


class FakeResponse:
    def __init__(self, status_code=200, text="", json_data=None, content=None):
        self.status_code = status_code
        self.ok = 200 <= status_code < 300
        self._json = json_data
        if json_data is not None and not text:
            text = json.dumps(json_data)
        self.text = text
        self.content = content if content is not None else text.encode("utf-8")

    def json(self):
        if self._json is not None:
            return self._json
        return json.loads(self.text)


class FakeSession:
    def __init__(self, post_responses=None, get_responses=None):
        self.post_responses = list(post_responses or [])
        self.get_responses = list(get_responses or [])
        self.post_calls = []
        self.get_calls = []

    def post(self, url, **kwargs):
        self.post_calls.append((url, kwargs))
        item = self.post_responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def get(self, url, **kwargs):
        self.get_calls.append((url, kwargs))
        item = self.get_responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class FakeConfig:
    def __init__(self, config_dir, key_file=None):
        self.config_dir = config_dir
        self._key_file = key_file

    def get_personal_api_key_file(self):
        return self._key_file

    def get_personal_api_token_cache_file(self):
        return os.path.join(self.config_dir, "personal_api_bearer_token.json")


class TestGarminPersonalApiAdapter(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.config = FakeConfig(self.temp_dir.name)
        self.now = 1_700_000_000.0

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_key_resolution_priority(self):
        default_key_file = os.path.join(self.temp_dir.name, "personal_api_key")
        with open(default_key_file, "w", encoding="utf-8") as fh:
            fh.write("default-file-key\n")
        custom_key_file = os.path.join(self.temp_dir.name, "custom.key")
        with open(custom_key_file, "w", encoding="utf-8") as fh:
            fh.write("custom-file-key\n")
        cfg = FakeConfig(self.temp_dir.name, key_file=custom_key_file)

        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(resolve_personal_api_key(cfg, api_key="explicit-key"), "explicit-key")
            self.assertEqual(resolve_personal_api_key(cfg), "custom-file-key")
            self.assertEqual(resolve_personal_api_key(self.config), "default-file-key")
            self.assertTrue(has_personal_api_key(cfg))

        with patch.dict(os.environ, {"GARMIN_CONNECT_API_KEY": "connect-env-key"}, clear=True):
            self.assertEqual(resolve_personal_api_key(cfg), "connect-env-key")

        with patch.dict(
            os.environ,
            {"GARMIN_PERSONAL_API_KEY": "personal-env-key", "GARMIN_CONNECT_API_KEY": "connect-env-key"},
            clear=True,
        ):
            self.assertEqual(resolve_personal_api_key(cfg), "personal-env-key")

    def test_token_exchange_caches_0600_and_reuses_until_refresh_window(self):
        jwt1 = _make_jwt(self.now + 86400)
        jwt2 = _make_jwt(self.now + 172800)
        session = FakeSession(
            post_responses=[FakeResponse(200, text=jwt1), FakeResponse(200, text=jwt2)],
            get_responses=[FakeResponse(200, json_data={"displayName": "test_user"})],
        )
        now_box = [self.now]
        adapter = GarminPersonalApiAdapter(
            self.config,
            api_key="my-secret-api-key-canary",
            session=session,
            clock=lambda: now_box[0],
            sleep_fn=lambda _s: None,
        )

        self.assertTrue(adapter.login())
        self.assertEqual(adapter.display_name, "test_user")
        self.assertEqual(len(session.post_calls), 1)
        _url, post_kwargs = session.post_calls[0]
        self.assertEqual(post_kwargs["headers"]["Accept"], "*/*")
        self.assertEqual(post_kwargs["headers"]["Authorization"], "ApiKey my-secret-api-key-canary")

        cache_path = self.config.get_personal_api_token_cache_file()
        self.assertTrue(os.path.isfile(cache_path))
        mode = stat.S_IMODE(os.stat(cache_path).st_mode)
        self.assertEqual(mode, 0o600)

        # Fresh adapter instance reuses disk cache without another POST
        adapter2 = GarminPersonalApiAdapter(
            self.config,
            api_key="my-secret-api-key-canary",
            session=session,
            clock=lambda: now_box[0] + 3600,
            sleep_fn=lambda _s: None,
        )
        self.assertEqual(adapter2.obtain_token(), jwt1)
        self.assertEqual(len(session.post_calls), 1)

        # Within 1h of expiry, refreshes automatically
        now_box[0] = self.now + 86400 - 1800
        self.assertEqual(adapter2.obtain_token(), jwt2)
        self.assertEqual(len(session.post_calls), 2)

    def test_token_exchange_retries_transient_504(self):
        jwt1 = _make_jwt(self.now + 86400)
        slept = []
        session = FakeSession(
            post_responses=[FakeResponse(504, text="gateway timeout"), FakeResponse(200, text=jwt1)],
        )
        adapter = GarminPersonalApiAdapter(
            self.config,
            api_key="k1",
            session=session,
            clock=lambda: self.now,
            sleep_fn=slept.append,
        )
        self.assertEqual(adapter.obtain_token(), jwt1)
        self.assertEqual(len(session.post_calls), 2)
        self.assertEqual(slept, [2])

    def test_connectapi_refreshes_once_on_401_and_download_uses_binary_accept(self):
        jwt1 = _make_jwt(self.now + 86400)
        jwt2 = _make_jwt(self.now + 172800)
        session = FakeSession(
            post_responses=[FakeResponse(200, text=jwt1), FakeResponse(200, text=jwt2)],
            get_responses=[
                FakeResponse(200, json_data={"displayName": "test_user"}),
                FakeResponse(401, text="expired"),
                FakeResponse(200, json_data={"ok": True}),
                FakeResponse(200, content=b"PK\x03\x04zipbytes"),
            ],
        )
        adapter = GarminPersonalApiAdapter(
            self.config,
            api_key="k1",
            session=session,
            clock=lambda: self.now,
            sleep_fn=lambda _s: None,
        )
        adapter.login()
        self.assertEqual(adapter.connectapi("/hrv-service/hrv/2026-12-07"), {"ok": True})
        self.assertEqual(len(session.post_calls), 2)
        self.assertEqual(adapter.download("/download-service/files/activity/123"), b"PK\x03\x04zipbytes")
        self.assertEqual(session.get_calls[-1][1]["headers"]["Accept"], BINARY_ACCEPT)

    def test_error_translation_and_no_secret_leakage(self):
        secret_key = "CANARY_API_KEY_999888777"
        jwt1 = _make_jwt(self.now + 86400)
        session = FakeSession(
            post_responses=[FakeResponse(200, text=jwt1), FakeResponse(403, text=f"forbidden {secret_key}")],
            get_responses=[
                FakeResponse(200, json_data={"displayName": "test_user"}),
                FakeResponse(404, text="not found"),
                FakeResponse(429, text="rate limited"),
                FakeResponse(500, text=f"err {jwt1}"),
                requests.ConnectionError(f"conn failed {secret_key}"),
            ],
        )
        adapter = GarminPersonalApiAdapter(
            self.config,
            api_key=secret_key,
            session=session,
            clock=lambda: self.now,
            sleep_fn=lambda _s: None,
        )
        adapter.login()
        self.assertNotIn(secret_key, repr(adapter))
        self.assertNotIn(jwt1, repr(adapter))

        with self.assertRaises(GarminConnectNotFoundError) as ctx_404:
            adapter.connectapi("/missing")
        self.assertNotIn(secret_key, str(ctx_404.exception))
        self.assertNotIn(jwt1, str(ctx_404.exception))

        with self.assertRaises(GarminConnectRateLimitError) as ctx_429:
            adapter.connectapi("/limited")
        self.assertFalse(isinstance(ctx_429.exception, GarminConnectAuthError))

        with self.assertRaises(GarminConnectAuthError) as ctx_500:
            adapter.connectapi("/boom")
        self.assertNotIn(jwt1, str(ctx_500.exception))

        with self.assertRaises(GarminConnectAuthError) as ctx_net:
            adapter.connectapi("/neterr")
        self.assertNotIn(secret_key, str(ctx_net.exception))

        with self.assertRaises(GarminConnectAuthError) as ctx_403:
            adapter.obtain_token(force_refresh=True)
        self.assertNotIn(secret_key, str(ctx_403.exception))


if __name__ == "__main__":
    unittest.main(verbosity=2)
