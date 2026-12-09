"""Class for downloading health data from Garmin Connect."""

__author__ = "Tom Goetz"
__copyright__ = "Copyright Tom Goetz"
__license__ = "GPL"

import os
import sys
import re
import logging
import datetime
import time
import tempfile
import zipfile
import json
from tqdm import tqdm

import fitfile.conversions as conversions

from .garmin_connect_auth_adapter import GarminConnectAuthAdapter, GarminConnectAuthError, GarminConnectNotFoundError, GarminConnectRateLimitError
from .garmin_personal_api_adapter import GarminPersonalApiAdapter, has_personal_api_key


logger = logging.getLogger(__file__)
logger.addHandler(logging.StreamHandler(stream=sys.stdout))
root_logger = logging.getLogger()


class Download():
    """Class for downloading health data from Garmin Connect."""

    garmin_connect_user_profile_url = "/userprofile-service/userprofile"
    garmin_connect_wellness_url = "/wellness-service/wellness"
    garmin_connect_sleep_daily_url = garmin_connect_wellness_url + "/dailySleepData"
    garmin_connect_rhr = "/userstats-service/wellness/daily"
    garmin_connect_weight_url = "/weight-service/weight/dateRange"

    garmin_connect_activity_search_url = "/activitylist-service/activities/search/activities"
    garmin_connect_activity_service_url = "/activity-service/activity"

    garmin_connect_download_service_url = "/download-service/files"

    garmin_connect_usersummary_url = "/usersummary-service/usersummary"
    garmin_connect_daily_summary_url = garmin_connect_usersummary_url + "/daily"
    garmin_connect_daily_hydration_url = garmin_connect_usersummary_url + "/hydration/allData"
    garmin_connect_hrv_url = "/hrv-service/hrv"
    garmin_connect_training_readiness_url = "/metrics-service/metrics/trainingreadiness"
    garmin_connect_training_status_url = "/metrics-service/metrics/trainingstatus/aggregated"
    garmin_connect_endurance_score_url = "/metrics-service/metrics/endurancescore"
    garmin_connect_hill_score_url = "/metrics-service/metrics/hillscore"
    garmin_connect_body_battery_url = "/wellness-service/wellness/bodyBattery/reports/daily"
    garmin_connect_body_battery_events_url = "/wellness-service/wellness/bodyBattery/events"
    garmin_connect_biometric_url = "/biometric-service/biometric"
    garmin_connect_biometric_stats_url = "/biometric-service/stats"
    garmin_connect_fitnessage_url = "/fitnessage-service/fitnessage"
    garmin_connect_race_predictor_url = "/metrics-service/metrics/racepredictions"
    garmin_connect_running_tolerance_url = "/metrics-service/metrics/runningtolerance/stats"

    personal_api_daily_summary_url = "/usersummary-service/v2/dailysummaries"
    personal_api_sleep_daily_url = "/sleep-service/sleep/dailySleep"
    personal_api_weight_range_url = "/weight-service/weight/range"
    personal_api_hydration_daily_url = "/usersummary-service/stats/hydration/daily"
    personal_api_daily_hr_url = "/wellness-service/wellness/dailyHeartRate"
    personal_api_fitnessage_url = "/fitnessage-service/fitnessage/v2"
    personal_api_activity_types_url = "/activity-service/activity/activityTypes/simple"
    # https://connect.garmin.com/modern/proxy/usersummary-service/usersummary/hydration/allData/2019-11-29

    download_days_overlap = 3  # Existing donloaded data will be redownloaded and overwritten if it is within this number of days of now.

    def __init__(self, gc_config, source=None):
        """Create a new Download class instance."""
        logger.debug("__init__")
        self.gc_config = gc_config
        self.source = self._resolve_source(gc_config, source)
        self.legacy_garmin = None
        self._legacy_logged_in = None
        self._skipped_features = set()
        if self.source == 'garth':
            self.garmin = GarminConnectAuthAdapter(self.gc_config)
        elif self.source == 'personal_api':
            self.garmin = GarminPersonalApiAdapter(self.gc_config)
        elif self.source == 'hybrid':
            self.garmin = GarminPersonalApiAdapter(self.gc_config)
            self.legacy_garmin = GarminConnectAuthAdapter(self.gc_config)
        else:
            raise ValueError(f"Unsupported Garmin download source: {self.source!r}")

    @staticmethod
    def _resolve_source(gc_config, explicit_source=None):
        raw = explicit_source
        if not raw:
            getter = getattr(gc_config, 'get_download_source', None)
            raw = getter() if callable(getter) else 'garth'
        mode = str(raw).strip().lower()
        if mode == 'auto':
            if has_personal_api_key(gc_config):
                token_getter = getattr(gc_config, 'get_token_store_file', None)
                token_file = token_getter() if callable(token_getter) else None
                return 'hybrid' if (isinstance(token_file, str) and os.path.isfile(token_file)) else 'personal_api'
            return 'garth'
        return mode

    @property
    def _is_personal_api(self):
        return bool(getattr(self.garmin, 'is_personal_api', False))

    def _get_legacy_client(self, feature_name):
        """Return the legacy garth adapter for Group C endpoints (hybrid mode only)."""
        if not self._is_personal_api:
            return self.garmin
        if self.legacy_garmin is None:
            if feature_name not in self._skipped_features:
                self._skipped_features.add(feature_name)
                root_logger.info("Skipping %s: unsupported by Garmin Personal API (source=%s)", feature_name, self.source)
            return None
        if self._legacy_logged_in is None:
            try:
                self.legacy_garmin.login(allow_credential_fallback=False)
                self._legacy_logged_in = True
                if not getattr(self, 'display_name', None):
                    self.display_name = self.legacy_garmin.display_name
            except GarminConnectRateLimitError:
                raise
            except GarminConnectAuthError as e:
                self._legacy_logged_in = False
                root_logger.warning("Hybrid mode legacy garth token-only login unavailable for %s: %s", feature_name, e)
        return self.legacy_garmin if self._legacy_logged_in else None

    def login(self):
        """Authenticate to Garmin Connect."""
        try:
            self.garmin.login()
        except GarminConnectAuthError as e:
            root_logger.error("login failed: %s", e)
            return False

        profile_dir = self.gc_config.get_fit_files_dir()
        if self._is_personal_api:
            self.save_json_to_file(f'{profile_dir}/personal-api-settings', self.garmin.profile, True)
        else:
            self.save_json_to_file(f'{profile_dir}/social-profile', self.garmin.profile)
            self.save_json_to_file(f'{profile_dir}/user-settings', self.garmin.connectapi(f'{self.garmin_connect_user_profile_url}/user-settings'), True)
            self.save_json_to_file(f'{profile_dir}/personal-information', self.garmin.connectapi(f'{self.garmin_connect_user_profile_url}/personal-information'), True)

        self.display_name = self.garmin.display_name
        self.full_name = self.garmin.full_name
        root_logger.info("login (%s): %s (%s)", self.source, self.full_name, self.display_name)
        return True

    def __unzip_files(self, outdir):
        """Unzip and downloaded zipped files into the directory supplied."""
        root_logger.info("unzip_files: from %s to %s", self.temp_dir, outdir)
        for filename in os.listdir(self.temp_dir):
            match = re.search(r'.*\.zip', filename)
            if match:
                full_pathname = f'{self.temp_dir}/{filename}'
                with zipfile.ZipFile(full_pathname, 'r') as files_zip:
                    try:
                        files_zip.extractall(outdir)
                    except Exception as e:
                        logger.error('Failed to unzip %s to %s: %s', full_pathname, outdir, e)

    @classmethod
    def __convert_to_json(cls, object):
        return object.__str__()

    @classmethod
    def save_json_to_file(cls, filename, json_data, overwrite=False):
        """Save JSON formatted data to a file."""
        full_filename = f'{filename}.json'
        exists = os.path.isfile(full_filename)
        if not exists or overwrite:
            logger.debug("%s %s", 'Overwriting' if exists else 'Saving', full_filename)
            with open(full_filename, 'w') as file:
                file.write(json.dumps(json_data, default=cls.__convert_to_json))

    @classmethod
    def _skip_download(cls, json_filename, overwrite):
        """Return True if the JSON file was already downloaded and should not be overwritten, so the request can be skipped."""
        if not overwrite and os.path.isfile(f'{json_filename}.json'):
            root_logger.debug("Skipping download of %s.json, already present", json_filename)
            return True
        return False

    def save_binary_file(self, filename, url, overwrite=False, client=None):
        """Save binary data to a file."""
        exists = os.path.isfile(filename)
        if not exists or overwrite:
            logger.debug("%s %s", 'Overwriting' if exists else 'Saving', filename)
            response = (client or self.garmin).download(url)
            with open(filename, 'wb') as file:
                file.write(response)

    def __get_stat(self, stat_function, directory, date, days, overwrite):
        for day in tqdm(range(0, days), unit='days'):
            download_date = date + datetime.timedelta(days=day)
            # always overwrite for yesterday and today since the last download may have been a partial result
            delta = datetime.datetime.now().date() - download_date
            stat_overwrite = overwrite or delta.days <= self.download_days_overlap
            requested = True
            for attempt in range(1, 6):
                try:
                    requested = stat_function(directory, download_date, stat_overwrite)
                    break
                except GarminConnectRateLimitError:
                    # Unlike the transient failures retried below, a rate limit doesn't clear within the backoff.
                    raise
                except GarminConnectNotFoundError:
                    # A 404 means there is no data for that day yet (e.g. before the device was used); retrying will not help.
                    break
                except Exception as e:
                    if attempt == 5:
                        root_logger.error("Failed to download %s after %d attempts: %s", download_date, attempt, e)
                    else:
                        backoff_seconds = attempt * 5
                        root_logger.warning("Retrying %s after error on attempt %d/%d: %s", download_date, attempt, 5, e)
                        time.sleep(backoff_seconds)
            # pause for a second after every page access
            if requested:
                time.sleep(1)

    def __get_summary_day(self, directory_func, date, overwrite=False):
        """Download one day. Return True if Garmin Connect was requested, False if the file was already present."""
        root_logger.info("get_summary_day: %s", date)
        date_str = date.strftime('%Y-%m-%d')
        json_filename = f'{directory_func(date.year)}/daily_summary_{date_str}'
        if self._skip_download(json_filename, overwrite):
            return False
        if self._is_personal_api:
            url = self.personal_api_daily_summary_url
            params = {'startDate': date_str, 'endDate': date_str}
        else:
            params = {
                'calendarDate': date_str,
                '_': str(conversions.dt_to_epoch_ms(conversions.date_to_dt(date)))
            }
            url = f'{self.garmin_connect_daily_summary_url}/{self.display_name}'
        try:
            self.save_json_to_file(json_filename, self.garmin.connectapi(url, params=params), overwrite)
        except GarminConnectNotFoundError:
            root_logger.debug("No daily summary data for %s", date_str)
        except GarminConnectAuthError as e:
            root_logger.error("Exception getting daily summary: %s", e)
        return True

    def get_daily_summaries(self, directory_func, date, days, overwrite):
        """Download the daily summary data from Garmin Connect and save to a JSON file."""
        root_logger.info("Getting daily summaries: %s (%d)", date, days)
        self.__get_stat(self.__get_summary_day, directory_func, date, days, overwrite)

    def __get_monitoring_day(self, date, client=None):
        root_logger.info("get_monitoring_day: %s to %s", date, self.temp_dir)
        zip_filename = f'{self.temp_dir}/{date}.zip'
        url = f'{self.garmin_connect_download_service_url}/wellness/{date.strftime("%Y-%m-%d")}'
        try:
            self.save_binary_file(zip_filename, url, client=client)
        except GarminConnectNotFoundError:
            root_logger.debug("No monitoring data for %s", date)
        except GarminConnectAuthError as e:
            root_logger.error("Exception getting daily summary: %s", e)

    def get_monitoring(self, directory_func, date, days):
        """Download the daily monitoring data from Garmin Connect, unzip and save the raw files."""
        root_logger.info("Getting monitoring: %s (%d)", date, days)
        client = self._get_legacy_client("monitoring")
        if client is None:
            return
        for day in tqdm(range(0, days), unit='days'):
            day_date = date + datetime.timedelta(day)
            self.temp_dir = tempfile.mkdtemp()
            self.__get_monitoring_day(day_date, client=client)
            self.__unzip_files(directory_func(day_date.year))
            # pause for a second between every page access
            time.sleep(1)

    def __get_weight_day(self, directory, day, overwrite=False):
        """Download one day. Return True if Garmin Connect was requested, False if the file was already present."""
        root_logger.info("Checking weight: %s overwrite %r", day, overwrite)
        date_str = day.strftime('%Y-%m-%d')
        json_filename = f'{directory}/weight_{date_str}'
        if self._skip_download(json_filename, overwrite):
            return False
        if self._is_personal_api:
            url = f'{self.personal_api_weight_range_url}/{date_str}/{date_str}'
            params = {'includeAll': 'true'}
        else:
            url = self.garmin_connect_weight_url
            params = {
                'startDate' : date_str,
                'endDate'   : date_str,
                '_'         : str(conversions.dt_to_epoch_ms(conversions.date_to_dt(day)))
            }
        try:
            self.save_json_to_file(json_filename, self.garmin.connectapi(url, params=params), overwrite)
        except GarminConnectNotFoundError:
            root_logger.debug("No weight data for %s", date_str)
        except GarminConnectAuthError as e:
            root_logger.error("Exception getting daily summary: %s", e)
        return True

    def get_weight(self, directory, date, days, overwrite):
        """Download the sleep data from Garmin Connect and save to a JSON file."""
        root_logger.info("Getting weight: %s (%d)", date, days)
        self.__get_stat(self.__get_weight_day,
                        directory, date, days, overwrite)

    def __get_activity_summaries(self, start, count):
        root_logger.info("get_activity_summaries")
        params = {
            'start' : str(start),
            "limit" : str(count)
        }
        try:
            return self.garmin.connectapi(self.garmin_connect_activity_search_url, params=params)
        except GarminConnectAuthError as e:
            root_logger.error("Exception getting activity summary: %s", e)

    def __save_activity_details(self, directory, activity_id_str, overwrite):
        root_logger.debug("save_activity_details")
        json_filename = f'{directory}/activity_details_{activity_id_str}'
        try:
            url = f'{self.garmin_connect_activity_service_url}/{activity_id_str}'
            self.save_json_to_file(
                json_filename, self.garmin.connectapi(url), overwrite)
        except GarminConnectAuthError as e:
            root_logger.error("Exception getting daily summary %s", e)

    def __save_activity_file(self, activity_id_str):
        root_logger.debug("save_activity_file: %s", activity_id_str)
        zip_filename = f'{self.temp_dir}/activity_{activity_id_str}.zip'
        url = f'{self.garmin_connect_download_service_url}/activity/{activity_id_str}'
        try:
            self.save_binary_file(zip_filename, url)
        except GarminConnectAuthError as e:
            root_logger.error("Exception downloading activity file: %s", e)

    def get_activities(self, directory, count, overwrite=False):
        """Download activities files from Garmin Connect and save the raw files."""
        self.temp_dir = tempfile.mkdtemp()
        logger.info("Getting activities: '%s' (%d) temp %s", directory, count, self.temp_dir)
        activities = self.__get_activity_summaries(0, count)
        for activity in tqdm(activities or [], unit='activities'):
            activity_id_str = str(activity['activityId'])
            activity_name_str = conversions.printable(activity.get('activityName'))
            root_logger.info("get_activities: %s (%s)", activity_name_str, activity_id_str)
            json_filename = f'{directory}/activity_{activity_id_str}'
            if not os.path.isfile(json_filename + '.json') or overwrite:
                root_logger.info("get_activities: %s <- %r", json_filename, activity)
                self.__save_activity_details(directory, activity_id_str, overwrite)
                self.save_json_to_file(json_filename, activity)
                if not os.path.isfile(f'{directory}/{activity_id_str}.fit') or overwrite:
                    self.__save_activity_file(activity_id_str)
                # pause for a second between every page access
                time.sleep(1)
            else:
                root_logger.info("get_activities: skipping download of %s, already present", activity_id_str)
        self.__unzip_files(directory)

    def get_activity_types(self, directory, overwrite):
        """Download the activity types from Garmin Connect and save to a JSON file."""
        root_logger.info("get_activity_types: '%s'", directory)
        json_filename = f'{directory}/activity_types'
        try:
            url = self.personal_api_activity_types_url if self._is_personal_api else f'{self.garmin_connect_activity_service_url}/activityTypes'
            self.save_json_to_file(
                json_filename, self.garmin.connectapi(url), overwrite)
        except GarminConnectAuthError as e:
            root_logger.error("Exception getting activity types: %s", e)

    def __get_sleep_day(self, directory, date, overwrite=False):
        """Download one day. Return True if Garmin Connect was requested, False if the file was already present."""
        json_filename = f'{directory}/sleep_{date}'
        if self._skip_download(json_filename, overwrite):
            return False
        if self._is_personal_api:
            params = {'date': date.strftime("%Y-%m-%d")}
            url = self.personal_api_sleep_daily_url
        else:
            params = {
                'date'                  : date.strftime("%Y-%m-%d"),
                'nonSleepBufferMinutes' : 60
            }
            url = f'{self.garmin_connect_sleep_daily_url}/{self.display_name}'
        try:
            self.save_json_to_file(json_filename, self.garmin.connectapi(url, params=params), overwrite)
        except GarminConnectNotFoundError:
            root_logger.debug("No sleep data for %s", date)
        except GarminConnectAuthError as e:
            root_logger.error("Exception getting daily summary: %s", e)
        return True

    def get_sleep(self, directory, date, days, overwrite):
        """Download the sleep data from Garmin Connect and save to a JSON file."""
        root_logger.info("Getting sleep: %s (%d)", date, days)
        self.__get_stat(self.__get_sleep_day, directory, date, days, overwrite)

    def __get_rhr_day(self, directory, day, overwrite=False):
        """Download one day. Return True if Garmin Connect was requested, False if the file was already present."""
        date_str = day.strftime('%Y-%m-%d')
        json_filename = f'{directory}/rhr_{date_str}'
        if self._skip_download(json_filename, overwrite):
            return False
        if self._is_personal_api:
            params = {'date': date_str}
            url = self.personal_api_daily_hr_url
        else:
            params = {
                'fromDate'  : date_str,
                'untilDate' : date_str,
                'metricId'  : 60
            }
            url = f'{self.garmin_connect_rhr}/{self.display_name}'
        try:
            self.save_json_to_file(json_filename, self.garmin.connectapi(
                url, params=params), overwrite)
        except GarminConnectNotFoundError:
            root_logger.debug("No resting heart rate data for %s", date_str)
        except GarminConnectAuthError as e:
            root_logger.error("Exception getting daily summary %s", e)
        return True

    def get_rhr(self, directory, date, days, overwrite):
        """Download the resting heart rate data from Garmin Connect and save to a JSON file."""
        root_logger.info("Getting rhr: %s (%d)", date, days)
        self.__get_stat(self.__get_rhr_day, directory, date, days, overwrite)

    def __get_hydration_day(self, directory_func, day, overwrite=False):
        """Download one day. Return True if Garmin Connect was requested, False if the file was already present."""
        date_str = day.strftime('%Y-%m-%d')
        json_filename = f'{directory_func(day.year)}/hydration_{date_str}'
        if self._skip_download(json_filename, overwrite):
            return False
        if self._is_personal_api:
            url = f'{self.personal_api_hydration_daily_url}/{date_str}/{date_str}'
        else:
            url = f'{self.garmin_connect_daily_hydration_url}/{date_str}'
        try:
            self.save_json_to_file(json_filename, self.garmin.connectapi(url), overwrite)
        except GarminConnectNotFoundError:
            root_logger.debug("No hydration data for %s", date_str)
        except GarminConnectAuthError as e:
            root_logger.error("Exception getting hydration: %s", e)
        return True

    def get_hydration(self, directory_func, date, days, overwrite):
        """Download the hydration data from Garmin Connect and save to a JSON file."""
        root_logger.info("Getting hydration: %s (%d)", date, days)
        self.__get_stat(self.__get_hydration_day, directory_func, date, days, overwrite)

    def __get_hrv_day(self, directory, day, overwrite=False):
        """Download one day. Return True if Garmin Connect was requested, False if the file was already present."""
        date_str = day.strftime('%Y-%m-%d')
        json_filename = f'{directory}/hrv_{date_str}'
        if self._skip_download(json_filename, overwrite):
            return False
        url = f'{self.garmin_connect_hrv_url}/{date_str}'
        try:
            self.save_json_to_file(json_filename, self.garmin.connectapi(url), overwrite)
        except GarminConnectNotFoundError:
            root_logger.debug("No HRV data for %s", date_str)
        except Exception as e:
            root_logger.error("Exception getting hrv for %s: %s", date_str, e)
            raise
        return True

    def get_hrv(self, directory, date, days, overwrite):
        """Download the heart rate variability (HRV) data from Garmin Connect and save to a JSON file."""
        root_logger.info("Getting hrv: %s (%d)", date, days)
        self.__get_stat(self.__get_hrv_day, directory, date, days, overwrite)

    def __get_training_readiness_day(self, directory, day, overwrite=False, client=None):
        """Download one day. Return True if Garmin Connect was requested, False if the file was already present."""
        date_str = day.strftime('%Y-%m-%d')
        json_filename = f'{directory}/training_readiness_{date_str}'
        if self._skip_download(json_filename, overwrite):
            return False
        active_client = client or self._get_legacy_client("training_readiness")
        if active_client is None:
            return False
        url = f'{self.garmin_connect_training_readiness_url}/{date_str}'
        try:
            self.save_json_to_file(json_filename, active_client.connectapi(url), overwrite)
        except GarminConnectNotFoundError:
            root_logger.debug("No training readiness data for %s", date_str)
        except GarminConnectAuthError as e:
            root_logger.error("Exception getting training readiness %s", e)
        return True

    def get_training_readiness(self, directory, date, days, overwrite):
        """Download the training readiness data from Garmin Connect and save to a JSON file."""
        root_logger.info("Getting training readiness: %s (%d)", date, days)
        client = self._get_legacy_client("training_readiness")
        if client is None:
            return
        self.__get_stat(lambda outdir, day, force: self.__get_training_readiness_day(outdir, day, force, client=client),
                        directory, date, days, overwrite)

    def __get_daily_raw_metric(self, directory, day, name, url, overwrite=False, params=None, client=None):
        date_str = day.strftime('%Y-%m-%d')
        json_filename = f'{directory}/{name}_{date_str}'
        if self._skip_download(json_filename, overwrite):
            return False
        active_client = client or self.garmin
        try:
            self.save_json_to_file(json_filename, active_client.connectapi(url, params=params) if params else active_client.connectapi(url), overwrite)
        except GarminConnectNotFoundError:
            root_logger.debug("No %s data for %s", name, date_str)
        except GarminConnectAuthError as e:
            root_logger.error("Exception getting %s %s", name, e)
        return True

    def get_training_status(self, directory, date, days, overwrite):
        root_logger.info("Getting training status: %s (%d)", date, days)
        client = self._get_legacy_client("training_status")
        if client is None:
            return

        def one_day(outdir, day, force):
            date_str = day.strftime('%Y-%m-%d')
            return self.__get_daily_raw_metric(outdir, day, 'training_status',
                                               f'{self.garmin_connect_training_status_url}/{date_str}', force, client=client)
        self.__get_stat(one_day, directory, date, days, overwrite)

    def get_endurance_score(self, directory, date, days, overwrite):
        root_logger.info("Getting endurance score: %s (%d)", date, days)
        client = self._get_legacy_client("endurance_score")
        if client is None:
            return

        def one_day(outdir, day, force):
            date_str = day.strftime('%Y-%m-%d')
            return self.__get_daily_raw_metric(outdir, day, 'endurance_score',
                                               self.garmin_connect_endurance_score_url, force,
                                               {'calendarDate': date_str}, client=client)
        self.__get_stat(one_day, directory, date, days, overwrite)

    def get_hill_score(self, directory, date, days, overwrite):
        root_logger.info("Getting hill score: %s (%d)", date, days)
        client = self._get_legacy_client("hill_score")
        if client is None:
            return

        def one_day(outdir, day, force):
            date_str = day.strftime('%Y-%m-%d')
            return self.__get_daily_raw_metric(outdir, day, 'hill_score',
                                               self.garmin_connect_hill_score_url, force,
                                               {'calendarDate': date_str}, client=client)
        self.__get_stat(one_day, directory, date, days, overwrite)

    def get_fitness_age(self, directory, date, days, overwrite):
        root_logger.info("Getting fitness age: %s (%d)", date, days)
        base_url = self.personal_api_fitnessage_url if self._is_personal_api else self.garmin_connect_fitnessage_url

        def one_day(outdir, day, force):
            date_str = day.strftime('%Y-%m-%d')
            return self.__get_daily_raw_metric(outdir, day, 'fitness_age',
                                               f'{base_url}/{date_str}', force)
        self.__get_stat(one_day, directory, date, days, overwrite)

    def __get_body_battery_day(self, directory, day, overwrite=False):
        date_str = day.strftime('%Y-%m-%d')
        json_filename = f'{directory}/body_battery_{date_str}'
        if self._skip_download(json_filename, overwrite):
            return False
        try:
            daily = self.garmin.connectapi(
                self.garmin_connect_body_battery_url,
                params={'startDate': date_str, 'endDate': date_str})
            if self._is_personal_api:
                legacy = self._get_legacy_client("body_battery_events")
                if legacy is not None:
                    try:
                        events = legacy.connectapi(f'{self.garmin_connect_body_battery_events_url}/{date_str}')
                    except GarminConnectNotFoundError:
                        events = None
                else:
                    events = None
            else:
                events = self.garmin.connectapi(f'{self.garmin_connect_body_battery_events_url}/{date_str}')
            payload = {
                'daily': daily,
                'events': events,
            }
            self.save_json_to_file(json_filename, payload, overwrite)
        except GarminConnectNotFoundError:
            root_logger.debug("No body battery data for %s", date_str)
        except GarminConnectAuthError as e:
            root_logger.error("Exception getting body battery %s", e)
        return True

    def get_body_battery(self, directory, date, days, overwrite):
        root_logger.info("Getting body battery: %s (%d)", date, days)
        self.__get_stat(self.__get_body_battery_day, directory, date, days, overwrite)

    def get_lactate_threshold(self, directory, date, days, overwrite):
        root_logger.info("Getting lactate threshold: %s (%d)", date, days)
        if days <= 0:
            return
        client = self._get_legacy_client("lactate_threshold")
        if client is None:
            return
        end = date + datetime.timedelta(days=days - 1)
        start_str = date.strftime('%Y-%m-%d')
        end_str = end.strftime('%Y-%m-%d')
        suffix = start_str if start_str == end_str else f'{start_str}_{end_str}'
        json_filename = f'{directory}/lactate_threshold_{suffix}'
        try:
            payload = {
                'latest_speed_heart_rate': client.connectapi(
                    f'{self.garmin_connect_biometric_url}/latestLactateThreshold'),
                'latest_power': client.connectapi(
                    f'{self.garmin_connect_biometric_url}/powerToWeight/latest/{end_str}',
                    params={'sport': 'Running'}),
                'range_speed': client.connectapi(
                    f'{self.garmin_connect_biometric_stats_url}/lactateThresholdSpeed/range/{start_str}/{end_str}',
                    params={'sport': 'RUNNING', 'aggregation': 'daily', 'aggregationStrategy': 'LATEST'}),
                'range_heart_rate': client.connectapi(
                    f'{self.garmin_connect_biometric_stats_url}/lactateThresholdHeartRate/range/{start_str}/{end_str}',
                    params={'sport': 'RUNNING', 'aggregation': 'daily', 'aggregationStrategy': 'LATEST'}),
                'range_power': client.connectapi(
                    f'{self.garmin_connect_biometric_stats_url}/functionalThresholdPower/range/{start_str}/{end_str}',
                    params={'sport': 'RUNNING', 'aggregation': 'daily', 'aggregationStrategy': 'LATEST'}),
            }
            self.save_json_to_file(json_filename, payload, overwrite)
        except GarminConnectAuthError as e:
            root_logger.error("Exception getting lactate threshold %s", e)

    def __get_body_composition_day(self, directory, day, overwrite=False):
        date_str = day.strftime('%Y-%m-%d')
        if self._is_personal_api:
            return self.__get_daily_raw_metric(
                directory, day, 'body_composition',
                f'{self.personal_api_weight_range_url}/{date_str}/{date_str}', overwrite,
                {'includeAll': 'true'})
        return self.__get_daily_raw_metric(
            directory, day, 'body_composition', self.garmin_connect_weight_url, overwrite,
            {'startDate': date_str, 'endDate': date_str})

    def get_body_composition(self, directory, date, days, overwrite):
        root_logger.info("Getting body composition: %s (%d)", date, days)
        self.__get_stat(self.__get_body_composition_day, directory, date, days, overwrite)

    def get_running_predictions(self, directory, date, days, overwrite):
        root_logger.info("Getting running predictions: %s (%d)", date, days)
        if days <= 0:
            return
        client = self._get_legacy_client("running_predictions")
        if client is None:
            return
        start = date
        final = date + datetime.timedelta(days=days - 1)
        while start <= final:
            end = min(start + datetime.timedelta(days=364), final)
            start_str = start.strftime('%Y-%m-%d')
            end_str = end.strftime('%Y-%m-%d')
            json_filename = f'{directory}/running_predictions_{start_str}_{end_str}'
            try:
                payload = {
                    'latest': client.connectapi(
                        f'{self.garmin_connect_race_predictor_url}/latest/{self.display_name}'),
                    'daily': client.connectapi(
                        f'{self.garmin_connect_race_predictor_url}/daily/{self.display_name}',
                        params={'fromCalendarDate': start_str, 'toCalendarDate': end_str}),
                    'monthly': client.connectapi(
                        f'{self.garmin_connect_race_predictor_url}/monthly/{self.display_name}',
                        params={'fromCalendarDate': start_str, 'toCalendarDate': end_str}),
                    'running_tolerance': client.connectapi(
                        self.garmin_connect_running_tolerance_url,
                        params={'startDate': start_str, 'endDate': end_str, 'aggregation': 'daily'}),
                }
                force = overwrite or (datetime.datetime.now().date() - end).days <= self.download_days_overlap
                self.save_json_to_file(json_filename, payload, force)
            except GarminConnectAuthError as e:
                root_logger.error("Exception getting running predictions %s", e)
            start = end + datetime.timedelta(days=1)
