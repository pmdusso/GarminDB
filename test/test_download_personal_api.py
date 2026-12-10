"""Unit tests for Download Personal API/hybrid modes and dual-schema imports."""

import datetime
import json
import os
import tempfile
import unittest
from unittest.mock import patch

import fitfile
from idbutils import DbParams

from garmindb.download import Download
from garmindb.garmin_connect_auth_adapter import GarminConnectAuthError, GarminConnectRateLimitError
from garmindb.garmindb import Attributes, DailySummary, GarminDb, RestingHeartRate, Sleep, Weight
from garmindb.import_monitoring import (
    GarminHydrationData,
    GarminPersonalApiSettings,
    GarminRhrData,
    GarminSleepData,
    GarminSummaryData,
    GarminWeightData,
)


class FakeConfig:
    def __init__(self, fit_files_dir, source="garth", token_store_file=None):
        self.fit_files_dir = fit_files_dir
        self._source = source
        self._token_store_file = token_store_file

    def get_fit_files_dir(self):
        return self.fit_files_dir

    def get_download_source(self):
        return self._source

    def get_token_store_file(self):
        return self._token_store_file


class FakePersonalAdapter:
    is_personal_api = True
    instances = []

    def __init__(self, _gc_config):
        self.profile = {"displayName": "test_user", "measurementSystem": "metric"}
        self.display_name = "test_user"
        self.full_name = "test_user"
        self.connectapi_calls = []
        self.download_calls = []
        self.fail_with = None
        FakePersonalAdapter.instances.append(self)

    def login(self):
        return True

    def connectapi(self, path, **kwargs):
        self.connectapi_calls.append((path, kwargs))
        if self.fail_with is not None:
            raise self.fail_with
        return {"path": path, "kwargs": kwargs}

    def download(self, path, **kwargs):
        self.download_calls.append((path, kwargs))
        return b"PK\x03\x04"


class FakeLegacyAdapter:
    is_personal_api = False
    instances = []

    def __init__(self, _gc_config):
        self.profile = {"displayName": "test_user", "fullName": "Test User"}
        self.display_name = "test_user"
        self.full_name = "Test User"
        self.login_calls = []
        self.connectapi_calls = []
        self.download_calls = []
        FakeLegacyAdapter.instances.append(self)

    def login(self, allow_credential_fallback=True):
        self.login_calls.append(allow_credential_fallback)
        return True

    def connectapi(self, path, **kwargs):
        self.connectapi_calls.append((path, kwargs))
        return {"legacy_path": path, "kwargs": kwargs}

    def download(self, path, **kwargs):
        self.download_calls.append((path, kwargs))
        return b"legacy-zip"


class TestDownloadPersonalApi(unittest.TestCase):
    def setUp(self):
        FakePersonalAdapter.instances = []
        FakeLegacyAdapter.instances = []
        self.temp_dir = tempfile.TemporaryDirectory()
        self.config = FakeConfig(self.temp_dir.name)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_personal_api_login_preserves_legacy_profile_files(self):
        legacy_settings = os.path.join(self.temp_dir.name, "user-settings.json")
        with open(legacy_settings, "w", encoding="utf-8") as fh:
            json.dump({"userData": {"gender": "MALE"}}, fh)

        with patch("garmindb.download.GarminPersonalApiAdapter", FakePersonalAdapter), \
             patch("garmindb.download.GarminConnectAuthAdapter", FakeLegacyAdapter):
            dl = Download(self.config, source="personal_api")
            self.assertTrue(dl.login())

        self.assertEqual(len(FakeLegacyAdapter.instances), 0)
        self.assertTrue(os.path.isfile(os.path.join(self.temp_dir.name, "personal-api-settings.json")))
        with open(legacy_settings, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), {"userData": {"gender": "MALE"}})

    def test_personal_api_routes_group_a_and_b_and_skips_group_c(self):
        day = datetime.date(2026, 12, 7)
        with patch("garmindb.download.GarminPersonalApiAdapter", FakePersonalAdapter), \
             patch("garmindb.download.GarminConnectAuthAdapter", FakeLegacyAdapter), \
             patch("garmindb.download.time.sleep"):
            dl = Download(self.config, source="personal_api")
            dl.login()

            dl.get_daily_summaries(lambda _y: self.temp_dir.name, day, 1, True)
            dl.get_sleep(self.temp_dir.name, day, 1, True)
            dl.get_weight(self.temp_dir.name, day, 1, True)
            dl.get_rhr(self.temp_dir.name, day, 1, True)
            dl.get_hydration(lambda _y: self.temp_dir.name, day, 1, True)
            dl.get_hrv(self.temp_dir.name, day, 1, True)
            dl.get_fitness_age(self.temp_dir.name, day, 1, True)
            dl.get_body_composition(self.temp_dir.name, day, 1, True)
            dl.get_body_battery(self.temp_dir.name, day, 1, True)
            dl.get_activity_types(self.temp_dir.name, True)

            # Group C endpoints should be skipped cleanly with no garth instantiated
            dl.get_monitoring(lambda _y: self.temp_dir.name, day, 1)
            dl.get_training_readiness(self.temp_dir.name, day, 1, True)
            dl.get_training_status(self.temp_dir.name, day, 1, True)
            dl.get_endurance_score(self.temp_dir.name, day, 1, True)
            dl.get_hill_score(self.temp_dir.name, day, 1, True)
            dl.get_lactate_threshold(self.temp_dir.name, day, 1, True)
            dl.get_running_predictions(self.temp_dir.name, day, 1, True)

        self.assertEqual(len(FakeLegacyAdapter.instances), 0)
        paths = [path for path, _kw in FakePersonalAdapter.instances[0].connectapi_calls]
        self.assertEqual(paths, [
            "/usersummary-service/v2/dailysummaries",
            "/sleep-service/sleep/dailySleep",
            "/weight-service/weight/range/2026-12-07/2026-12-07",
            "/wellness-service/wellness/dailyHeartRate",
            "/usersummary-service/stats/hydration/daily/2026-12-07/2026-12-07",
            "/hrv-service/hrv/2026-12-07",
            "/fitnessage-service/fitnessage/v2/2026-12-07",
            "/weight-service/weight/range/2026-12-07/2026-12-07",
            "/wellness-service/wellness/bodyBattery/reports/daily",
            "/activity-service/activity/activityTypes/simple",
        ])
        with open(os.path.join(self.temp_dir.name, "body_battery_2026-12-07.json"), encoding="utf-8") as fh:
            bb = json.load(fh)
        self.assertIsNone(bb["events"])

    def test_hybrid_delegates_only_group_c_and_never_falls_back_on_401_or_429(self):
        day = datetime.date(2026, 12, 7)
        with patch("garmindb.download.GarminPersonalApiAdapter", FakePersonalAdapter), \
             patch("garmindb.download.GarminConnectAuthAdapter", FakeLegacyAdapter), \
             patch("garmindb.download.time.sleep"):
            dl = Download(self.config, source="hybrid")
            dl.login()
            personal = FakePersonalAdapter.instances[0]
            legacy = FakeLegacyAdapter.instances[0]

            # Group B goes to personal only; legacy is NOT even logged in yet
            dl.get_sleep(self.temp_dir.name, day, 1, True)
            self.assertEqual(legacy.login_calls, [])

            # 429 on Personal API must propagate and NEVER trigger legacy login
            personal.fail_with = GarminConnectRateLimitError("HTTP 429")
            with self.assertRaises(GarminConnectRateLimitError):
                dl.get_hrv(self.temp_dir.name, day, 1, True)
            self.assertEqual(legacy.login_calls, [])

            # 401/Auth error on Personal API must NEVER trigger legacy fallback
            personal.fail_with = GarminConnectAuthError("HTTP 401")
            dl.get_rhr(self.temp_dir.name, day, 1, True)
            self.assertEqual(legacy.login_calls, [])

            # Group C delegates to legacy garth using token-only mode (no credential/MFA fallback)
            personal.fail_with = None
            dl.get_training_readiness(self.temp_dir.name, day, 1, True)
            dl.get_training_status(self.temp_dir.name, day, 1, True)
            dl.get_body_battery(self.temp_dir.name, day, 1, True)

        self.assertEqual(legacy.login_calls, [False])
        legacy_paths = [p for p, _kw in legacy.connectapi_calls]
        self.assertEqual(legacy_paths, [
            "/metrics-service/metrics/trainingreadiness/2026-12-07",
            "/metrics-service/metrics/trainingstatus/aggregated/2026-12-07",
            "/wellness-service/wellness/bodyBattery/events/2026-12-07",
        ])

    def test_auto_source_resolution(self):
        token_file = os.path.join(self.temp_dir.name, "garmin_tokens.json")
        cfg_no_token = FakeConfig(self.temp_dir.name, source="auto", token_store_file=token_file)
        with patch("garmindb.download.has_personal_api_key", return_value=False):
            self.assertEqual(Download._resolve_source(cfg_no_token), "garth")
        with patch("garmindb.download.has_personal_api_key", return_value=True):
            self.assertEqual(Download._resolve_source(cfg_no_token), "personal_api")
            with open(token_file, "w", encoding="utf-8") as fh:
                fh.write("{}")
            self.assertEqual(Download._resolve_source(cfg_no_token), "hybrid")

    def test_hybrid_with_missing_or_rejected_garth_tokens_skips_group_c_without_mfa(self):
        from garminconnect import GarminConnectAuthenticationError
        from garmindb.garmin_connect_auth_adapter import GarminConnectAuthAdapter

        class StrictHybridConfig(FakeConfig):
            def get_garmin_base_domain(self):
                return "garmin.com"

            def get_user(self):
                raise AssertionError("hybrid must never read username")

            def get_password(self):
                raise AssertionError("hybrid must never read password")

        def explode_mfa():
            raise AssertionError("hybrid must never prompt for MFA")

        class RejectingTokenGarmin:
            calls = 0

            def __init__(self, **_kwargs):
                RejectingTokenGarmin.calls += 1

            def login(self, _tokenstore):
                raise GarminConnectAuthenticationError("token rejected")

        day = datetime.date(2026, 12, 7)
        token_file = os.path.join(self.temp_dir.name, "garmin_tokens.json")

        # Case 1: missing garmin_tokens.json -> Group C skips cleanly, Group B still succeeds on Personal API
        cfg = StrictHybridConfig(self.temp_dir.name, source="hybrid", token_store_file=token_file)
        with patch("garmindb.download.GarminPersonalApiAdapter", FakePersonalAdapter), \
             patch("garmindb.download.GarminConnectAuthAdapter",
                   lambda c: GarminConnectAuthAdapter(c, garmin_factory=RejectingTokenGarmin, mfa_prompt=explode_mfa)), \
             patch("garmindb.download.time.sleep"):
            dl = Download(cfg, source="hybrid")
            dl.login()
            dl.get_sleep(self.temp_dir.name, day, 1, True)
            dl.get_training_readiness(self.temp_dir.name, day, 1, True)
            dl.get_training_status(self.temp_dir.name, day, 1, True)
        self.assertEqual(RejectingTokenGarmin.calls, 0)
        self.assertFalse(os.path.isfile(os.path.join(self.temp_dir.name, f"training_readiness_{day}.json")))

        # Case 2: present but rejected garmin_tokens.json -> tries token once, skips Group C without credential/MFA fallback
        with open(token_file, "w", encoding="utf-8") as fh:
            fh.write("{}")
        with patch("garmindb.download.GarminPersonalApiAdapter", FakePersonalAdapter), \
             patch("garmindb.download.GarminConnectAuthAdapter",
                   lambda c: GarminConnectAuthAdapter(c, garmin_factory=RejectingTokenGarmin, mfa_prompt=explode_mfa)), \
             patch("garmindb.download.time.sleep"):
            dl2 = Download(cfg, source="hybrid")
            dl2.login()
            dl2.get_training_readiness(self.temp_dir.name, day, 1, True)
            dl2.get_training_status(self.temp_dir.name, day, 1, True)
        self.assertEqual(RejectingTokenGarmin.calls, 1)
        self.assertFalse(os.path.isfile(os.path.join(self.temp_dir.name, f"training_status_{day}.json")))


class TestDualSchemaImports(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_params = DbParams(db_type="sqlite", db_path=self.temp_dir.name)
        self.db = GarminDb(self.db_params)
        self.metric = fitfile.field_enums.DisplayMeasure.metric

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_daily_summary_imports_personal_api_v2_and_legacy(self):
        v2_payload = {
            "data": [{
                "calendarDate": "2026-12-07",
                "movement": {
                    "steps": {"goal": 5600, "value": 10299, "distanceInMeters": 9842.0},
                    "floorsAscended": {"goal": 25, "value": 51},
                    "floorsDescended": {"value": 62},
                },
                "calories": {"burnedResting": 2297, "burnedActive": 616, "burnedTotal": 2913, "consumedGoal": 3060},
                "heartRate": {"minValue": 49, "maxValue": 163, "restingValue": 52},
                "intensityMinutes": {"goal": 150, "moderate": 17, "vigorous": 6},
                "stress": {"avgLevel": 19},
                "bodyBattery": {"minValue": 40, "maxValue": 98, "chargedValue": 62},
                "respiration": {"avgValue": 13, "maxValue": 21, "minValue": 6},
                "pulseOx": {"avgValue": 96, "minValue": 92},
            }]
        }
        with open(os.path.join(self.temp_dir.name, "daily_summary_2026-12-07.json"), "w", encoding="utf-8") as fh:
            json.dump(v2_payload, fh)

        importer = GarminSummaryData(self.db_params, self.temp_dir.name, False, self.metric, 0)
        importer.process()
        row = DailySummary.get(self.db, datetime.date(2026, 12, 7))
        self.assertIsNotNone(row)
        self.assertEqual(row.steps, 10299)
        self.assertEqual(row.rhr, 52.0)
        self.assertEqual(row.calories_total, 2913.0)
        self.assertEqual(row.calories_active, 616.0)
        self.assertEqual(row.calories_bmr, 2297.0)
        self.assertEqual(row.spo2_min, 92.0)
        self.assertEqual(row.bb_max, 98)

    def test_sleep_weight_rhr_hydration_personal_api_schemas(self):
        # Sleep flat Personal API DTO
        sleep_payload = {
            "calendarDate": "2026-12-07",
            "sleepTimeSeconds": 30300,
            "deepSleepSeconds": 5700,
            "lightSleepSeconds": 18720,
            "remSleepSeconds": 5880,
            "awakeSleepSeconds": 960,
            "averageSpO2Value": 97.0,
            "averageRespirationValue": 13.0,
            "avgSleepStress": 15.0,
            "sleepScores": {"overall": {"value": 89, "qualifierKey": "GOOD"}},
        }
        with open(os.path.join(self.temp_dir.name, "sleep_2026-12-07.json"), "w", encoding="utf-8") as fh:
            json.dump(sleep_payload, fh)

        # Weight range Personal API
        weight_payload = {
            "dailyWeightSummaries": [{
                "summaryDate": "2026-12-05",
                "latestWeight": {"weight": 87500.0, "calendarDate": "2026-12-05"},
            }]
        }
        with open(os.path.join(self.temp_dir.name, "weight_2026-12-05.json"), "w", encoding="utf-8") as fh:
            json.dump(weight_payload, fh)

        # RHR dailyHeartRate Personal API
        rhr_payload = {"calendarDate": "2026-12-07", "restingHeartRate": 52}
        with open(os.path.join(self.temp_dir.name, "rhr_2026-12-07.json"), "w", encoding="utf-8") as fh:
            json.dump(rhr_payload, fh)

        # Hydration empty list + populated list
        with open(os.path.join(self.temp_dir.name, "hydration_2026-12-06.json"), "w", encoding="utf-8") as fh:
            json.dump([], fh)
        with open(os.path.join(self.temp_dir.name, "hydration_2026-12-07.json"), "w", encoding="utf-8") as fh:
            json.dump([{"calendarDate": "2026-12-07", "valueInML": 2000, "goalInML": 3000, "sweatLossInML": 500}], fh)

        GarminSleepData(self.db_params, self.temp_dir.name, False, 0).process()
        GarminWeightData(self.db_params, self.temp_dir.name, False, self.metric, 0).process()
        GarminRhrData(self.db_params, self.temp_dir.name, False, 0).process()
        GarminHydrationData(self.db_params, self.temp_dir.name, False, self.metric, 0).process()

        sleep_row = Sleep.get(self.db, datetime.date(2026, 12, 7))
        self.assertIsNotNone(sleep_row)
        self.assertEqual(sleep_row.score, 89)
        self.assertEqual(sleep_row.total_sleep, datetime.time(8, 25))

        weight_row = Weight.get(self.db, datetime.date(2026, 12, 5))
        self.assertIsNotNone(weight_row)
        self.assertAlmostEqual(weight_row.weight, 87.5)

        rhr_row = RestingHeartRate.get(self.db, datetime.date(2026, 12, 7))
        self.assertIsNotNone(rhr_row)
        self.assertEqual(rhr_row.resting_heart_rate, 52.0)

        ds_row = DailySummary.get(self.db, datetime.date(2026, 12, 7))
        self.assertIsNotNone(ds_row)
        self.assertEqual(ds_row.hydration_intake, 2000)
        self.assertEqual(ds_row.hydration_goal, 3000)

    def test_personal_api_settings_sets_measurement_system(self):
        with open(os.path.join(self.temp_dir.name, "personal-api-settings.json"), "w", encoding="utf-8") as fh:
            json.dump({"displayName": "test_user", "measurementSystem": "metric", "preferredLocale": "pt_BR", "timeZone": "America/Sao_Paulo"}, fh)
        GarminPersonalApiSettings(self.db_params, self.temp_dir.name, 0).process()
        self.assertEqual(Attributes.measurements_type(self.db), fitfile.field_enums.DisplayMeasure.metric)


if __name__ == "__main__":
    unittest.main(verbosity=2)
