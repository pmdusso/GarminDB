"""Objects for importing Garmin data from Garmin Connect downloads and FIT files."""

__author__ = "Tom Goetz"
__copyright__ = "Copyright Tom Goetz"
__license__ = "GPL"


import sys
import logging
import datetime
import enum
import json
import os
import re

import fitfile
from idbutils import JsonFileProcessor, Conversions
from idbutils.file_processor import FileProcessor

from .garmindb import GarminDb, Attributes, Weight, Sleep, SleepEvents, RestingHeartRate, DailySummary, Hrv, TrainingReadiness, ConnectMetricRaw
from .fit_data import FitData


logger = logging.getLogger(__file__)
logger.addHandler(logging.StreamHandler(stream=sys.stdout))
root_logger = logging.getLogger()


class GarminWeightData(JsonFileProcessor):
    """Class for importing JSON formatted Garmin Connect weight data into a database."""

    def __init__(self, db_params, input_dir, latest, measurement_system, debug):
        """
        Return an instance of GarminWeightData.

        Parameters:
        ----------
        db_params (object): configuration data for accessing the database
        input_dir (string): directory (full path) to check for weight data files
        latest (Boolean): check for latest files only
        measurement_system (enum): which measurement system to use when importing the files
        debug (Boolean): enable debug logging

        """
        logger.info("Processing weight data")
        super().__init__(r'weight_\d{4}-\d{2}-\d{2}\.json', input_dir=input_dir, latest=latest, debug=debug)
        self.measurement_system = measurement_system
        self.garmin_db = GarminDb(db_params)
        self.conversions = {'startDate': self._parse_date, 'summaryDate': self._parse_date}

    def _process_json(self, json_data):
        if 'dateWeightList' in json_data:
            weight_list = json_data['dateWeightList']
            if len(weight_list) > 0:
                weight = fitfile.Weight.from_grams(weight_list[0]['weight'])
                point = {
                    'day': json_data['startDate'],
                    'weight': weight.kgs_or_lbs(self.measurement_system)
                }
                Weight.insert_or_update(self.garmin_db, point)
                return 1
            return 0

        summaries = json_data.get('dailyWeightSummaries') or []
        updates = 0
        for summary in summaries:
            if not isinstance(summary, dict):
                continue
            latest = summary.get('latestWeight')
            if not isinstance(latest, dict):
                metrics = summary.get('allWeightMetrics') or []
                latest = metrics[0] if metrics and isinstance(metrics[0], dict) else None
            if not latest or latest.get('weight') is None:
                continue
            day = summary.get('summaryDate') or latest.get('calendarDate')
            if day is None:
                continue
            if isinstance(day, str):
                day = self._parse_date(day)
            weight = fitfile.Weight.from_grams(latest['weight'])
            point = {
                'day': day,
                'weight': weight.kgs_or_lbs(self.measurement_system)
            }
            Weight.insert_or_update(self.garmin_db, point)
            updates += 1
        return updates


class GarminMonitoringFitData(FitData):
    """Class for importing monitoring FIT files into a database."""

    def __init__(self, input_dir, latest, measurement_system, debug):
        """
        Return an instance of GarminMonitoringFitData.

        Parameters:
        ----------
        input_dir (string): directory (full path) to check for monitoring data files
        latest (Boolean): check for latest files only
        measurement_system (enum): which measurement system to use when importing the files
        debug (Boolean): enable debug logging

        """
        fit_types = [t for t in (fitfile.FileType.monitoring_b, getattr(fitfile.FileType, 'hrv_status', None)) if t is not None]
        super().__init__(input_dir, debug, latest, True, fit_types, measurement_system)


class GarminSleepFitData(FitData):
    """Class for importing sleep FIT files into a database."""

    def __init__(self, input_dir, latest, measurement_system, debug):
        """
        Return an instance of GarminSleepFitData.

        Parameters:
        ----------
        input_dir (string): directory (full path) to check for monitoring data files
        latest (Boolean): check for latest files only
        measurement_system (enum): which measurement system to use when importing the files
        debug (Boolean): enable debug logging

        """
        super().__init__(input_dir, debug, latest, True, [fitfile.FileType.sleep], measurement_system)


class GarminSettingsFitData(FitData):
    """Class for importing settings FIT files into a database."""

    def __init__(self, input_dir, debug):
        """
        Return an instance of GarminSettingsFitData.

        Parameters:
        ----------
        input_dir (string): directory (full path) to check for settings data files
        debug (Boolean): enable debug logging

        """
        super().__init__(input_dir, debug, fit_types=[fitfile.FileType.settings])


class SleepActivityLevels(enum.Enum):
    """Enum of values used to encode activity levels during sleep on Gamin Connect."""

    deep_sleep = 0.0
    light_sleep = 1.0
    awake = 2.0
    more_awake = 3.0


class RemSleepActivityLevels(enum.Enum):
    """Enum of values used to encode activity levels during sleep (including REM sleep) on Gamin Connect."""

    unmeasurable = -1.0
    deep_sleep = 0.0
    light_sleep = 1.0
    rem_sleep = 2.0
    awake = 3.0


class GarminSleepData(JsonFileProcessor):
    """Class for importing JSON formatted Garmin Connect sleep data into a database."""

    def __init__(self, db_params, input_dir, latest, debug):
        """
        Return an instance of GarminSleepData.

        Parameters:
        ----------
        db_params (object): configuration data for accessing the database
        input_dir (string): directory (full path) to check for sleep data files
        latest (Boolean): check for latest files only
        debug (Boolean): enable debug logging

        """
        logger.info("Processing sleep data")
        super().__init__(r'sleep_\d{4}-\d{2}-\d{2}\.json', input_dir=input_dir, latest=latest, debug=debug)
        self.garmin_db = GarminDb(db_params)
        self.conversions = {
            'calendarDate': self._parse_date,
            'sleepTimeSeconds': fitfile.conversions.secs_to_dt_time,
            'sleepStartTimestampGMT': Conversions.epoch_ms_to_dt,
            'sleepEndTimestampGMT': Conversions.epoch_ms_to_dt,
            'sleepStartTimestampLocal': Conversions.epoch_ms_to_dt,
            'sleepEndTimestampLocal': Conversions.epoch_ms_to_dt,
            'deepSleepSeconds': fitfile.conversions.secs_to_dt_time,
            'lightSleepSeconds': fitfile.conversions.secs_to_dt_time,
            'remSleepSeconds': fitfile.conversions.secs_to_dt_time,
            'awakeSleepSeconds': fitfile.conversions.secs_to_dt_time,
            'startGMT': self._parse_date,
            'endGMT': self._parse_date
        }

    def _process_json(self, json_data):
        daily_sleep = json_data.get('dailySleepDTO')
        is_flat_personal = False
        if daily_sleep is None and isinstance(json_data, dict) and 'calendarDate' in json_data and 'sleepTimeSeconds' in json_data:
            daily_sleep = json_data
            is_flat_personal = True
        if daily_sleep is None:
            return 0
        date = daily_sleep.get('calendarDate')
        if date is None:
            return 0
        start_utc = daily_sleep.get('sleepStartTimestampGMT')
        start_local = daily_sleep.get('sleepStartTimestampLocal')
        if start_utc and start_local:
            utc_offset = (start_local - start_utc).total_seconds()
        else:
            utc_offset = 0
        self.local_tz = datetime.timezone(datetime.timedelta(seconds=utc_offset))
        if json_data.get('remSleepData'):
            root_logger.info("Importing %s with REM data and UTC offset %r", date, utc_offset)
            sleep_activity_levels = RemSleepActivityLevels
        else:
            root_logger.info("Importing %s without REM data and UTC offset %r", date, utc_offset)
            sleep_activity_levels = SleepActivityLevels
        score = None
        qualifier = None
        try:
            sleep_core_overall = daily_sleep.get('sleepScores').get('overall')
            score = sleep_core_overall.get('value')
            qualifier = sleep_core_overall.get('qualifierKey')
        except AttributeError:
            root_logger.warn("Could not get sleep score for %s", date)

        day_data = {
            'day': date,
            'start': daily_sleep.get('sleepStartTimestampGMT'),
            'end': daily_sleep.get('sleepEndTimestampGMT'),
            'total_sleep': daily_sleep.get('sleepTimeSeconds'),
            'deep_sleep': daily_sleep.get('deepSleepSeconds'),
            'light_sleep': daily_sleep.get('lightSleepSeconds'),
            'rem_sleep': daily_sleep.get('remSleepSeconds'),
            'awake': daily_sleep.get('awakeSleepSeconds'),
            'avg_spo2': daily_sleep.get('averageSpO2Value'),
            'avg_rr': daily_sleep.get('averageRespirationValue'),
            'avg_stress': daily_sleep.get('avgSleepStress'),
            'score': score,
            'qualifier': qualifier
        }
        Sleep.insert_or_update(self.garmin_db, day_data, ignore_none=True)
        sleep_levels = json_data.get('sleepLevels')
        if sleep_levels is None:
            return 1 if is_flat_personal else 0
        for sleep_level in sleep_levels:
            start = sleep_level['startGMT']
            start_local = start + datetime.timedelta(seconds=utc_offset)
            end = sleep_level['endGMT']
            event = sleep_activity_levels(sleep_level['activityLevel'])
            duration = (datetime.datetime.min + (end - start)).time()
            root_logger.info("Sleep event %r (%r) %r", start_local, start, event)
            level_data = {
                'timestamp': start_local,
                'event': event.name,
                'duration': duration
            }
            SleepEvents.insert_or_update(self.garmin_db, level_data, ignore_none=True)
        return len(sleep_levels)


class GarminRhrData(JsonFileProcessor):
    """Class for importing JSON formatted Garmin Connect resting heart rate data into a database."""

    def __init__(self, db_params, input_dir, latest, debug):
        """
        Return an instance of GarminRhrData.

        Parameters:
        ----------
        db_params (object): configuration data for accessing the database
        input_dir (string): directory (full path) to check for resting heart rate data files
        latest (Boolean): check for latest files only
        debug (Boolean): enable debug logging

        """
        logger.info("Processing rhr data")
        super().__init__(r'rhr_\d{4}-\d{2}-\d{2}\.json', input_dir=input_dir, latest=latest, debug=debug)
        self.garmin_db = GarminDb(db_params)
        self.conversions = {'statisticsStartDate': self._parse_date, 'calendarDate': self._parse_date}

    def _process_json(self, json_data):
        if 'allMetrics' in json_data:
            rhr_list = json_data['allMetrics']['metricsMap']['WELLNESS_RESTING_HEART_RATE']
            if len(rhr_list) > 0:
                rhr = rhr_list[0].get('value')
                if rhr:
                    point = {
                        'day': json_data['statisticsStartDate'],
                        'resting_heart_rate': rhr
                    }
                    RestingHeartRate.insert_or_update(
                        self.garmin_db, point, ignore_none=True)
                    return 1
            return 0

        rhr = json_data.get('restingHeartRate')
        day = json_data.get('calendarDate')
        if rhr and day is not None:
            if isinstance(day, str):
                day = self._parse_date(day)
            point = {
                'day': day,
                'resting_heart_rate': rhr
            }
            RestingHeartRate.insert_or_update(
                self.garmin_db, point, ignore_none=True)
            return 1
        return 0


class GarminProfile(JsonFileProcessor):
    """Class for importing JSON formatted Garmin Connect profile data into a database."""

    def __init__(self, db_params, file_regex, input_dir, debug):
        """
        Return an instance of GarminProfile.

        Parameters:
        ----------
        db_params (object): configuration data for accessing the database
        file_regex (string): matches files to be processed
        input_dir (string): directory (full path) to check for profile data files
        debug (Boolean): enable debug logging

        """
        logger.info("Processing profile data")
        super().__init__(file_regex, input_dir=input_dir, latest=False, debug=debug)
        self.garmin_db = GarminDb(db_params)
        self.conversions = {'calendarDate': self._parse_date}

    def _process_json(self, json_data):
        attributes = self._process_attributes(json_data)
        logger.info("Processing profile data: %r", attributes)
        for attribute_name, attribute_value in attributes.items():
            Attributes.set_newer(self.garmin_db, attribute_name, attribute_value)
        return len(attributes)


class GarminUserSettings(GarminProfile):
    """Class for importing JSON formatted Garmin Connect user settings data into a database."""

    def __init__(self, db_params, input_dir, debug):
        """
        Return an instance of GarminProfile.

        Parameters:
        ----------
        db_params (object): configuration data for accessing the database
        input_dir (string): directory (full path) to check for profile data files
        debug (Boolean): enable debug logging

        """
        logger.info("Processing user settings data")
        super().__init__(db_params, r'^user-settings\.json', input_dir=input_dir, debug=debug)

    def _process_attributes(self, json_data):
        user_data = json_data['userData']
        measurement_system = fitfile.field_enums.DisplayMeasure.from_string(user_data['measurementSystem'])
        gender = fitfile.field_enums.Gender.from_string(user_data['gender'])
        weight = fitfile.Weight.from_grams(user_data['weight'])
        height = fitfile.Distance.from_cm(user_data['height'])
        return {
            'measurement_system': str(measurement_system),
            'gender': str(gender),
            'weight': weight.kgs_or_lbs(measurement_system),
            'height': height.meters_or_feet(measurement_system),
            'vo2max_running': user_data['vo2MaxRunning'],
            'vo2max_cycling': user_data['vo2MaxCycling'],
            'handedness': user_data['handedness'].lower()
        }


class GarminPersonalInformation(GarminProfile):
    """Class for importing JSON formatted Garmin Connect user personal information data into a database."""

    def __init__(self, db_params, input_dir, debug):
        """
        Return an instance of GarminProfile.

        Parameters:
        ----------
        db_params (object): configuration data for accessing the database
        input_dir (string): directory (full path) to check for profile data files
        debug (Boolean): enable debug logging

        """
        logger.info("Processing user personal information data")
        super().__init__(db_params, r'^personal-information\.json', input_dir=input_dir, debug=debug)

    def _process_attributes(self, json_data):
        user_info = json_data['userInfo']
        return {
            'locale': user_info['locale'],
            'time_zone': user_info['timeZone'],
            'country_code': user_info['countryCode'],
        }


class GarminSocialProfile(GarminProfile):
    """Class for importing JSON formatted Garmin Connect social profile data into a database."""

    def __init__(self, db_params, input_dir, debug):
        """
        Return an instance of GarminProfile.

        Parameters:
        ----------
        db_params (object): configuration data for accessing the database
        input_dir (string): directory (full path) to check for profile data files
        debug (Boolean): enable debug logging

        """
        logger.info("Processing user settings data")
        super().__init__(db_params, r'^social-profile\.json', input_dir=input_dir, debug=debug)

    def _process_attributes(self, json_data):
        return {
            'id': json_data['id'],
            'userName': json_data['userName'],
            'name': json_data['fullName']
        }


class GarminPersonalApiSettings(GarminProfile):
    """Import Garmin Personal API /userprofile-service/userprofile/settings into Attributes."""

    def __init__(self, db_params, input_dir, debug):
        logger.info("Processing personal API settings data")
        super().__init__(db_params, r'^personal-api-settings\.json', input_dir=input_dir, debug=debug)

    def _process_attributes(self, json_data):
        attrs = {}
        ms = json_data.get('measurementSystem')
        if ms:
            attrs['measurement_system'] = str(fitfile.field_enums.DisplayMeasure.from_string(ms))
        if json_data.get('preferredLocale'):
            attrs['locale'] = json_data['preferredLocale']
        if json_data.get('timeZone'):
            attrs['time_zone'] = json_data['timeZone']
        if json_data.get('displayName'):
            attrs['userName'] = json_data['displayName']
        return attrs


class GarminSummaryData(JsonFileProcessor):
    """Class for importing JSON formatted Garmin Connect daily summary data into a database."""

    def __init__(self, db_params, input_dir, latest, measurement_system, debug):
        """
        Return an instance of GarminSummaryData.

        Parameters:
        ----------
        db_params (dict): configuration data for accessing the database
        input_dir (string): directory (full path) to check for data files
        latest (Boolean): check for latest files only
        measurement_system (enum): which measurement system to use when importing the files
        debug (Boolean): enable debug logging

        """
        logger.info("Processing daily summary data")
        super().__init__(r'daily_summary_\d{4}-\d{2}-\d{2}\.json', input_dir=input_dir, latest=latest, debug=debug, recursive=True)
        self.input_dir = input_dir
        self.measurement_system = measurement_system
        self.garmin_db = GarminDb(db_params)
        self.conversions = {
            'calendarDate': self._parse_date,
            'moderateIntensityMinutes': fitfile.conversions.min_to_dt_time,
            'vigorousIntensityMinutes': fitfile.conversions.min_to_dt_time,
            'intensityMinutesGoal': fitfile.conversions.min_to_dt_time,
        }

    def _normalize_v2_row(self, row):
        """Map a Personal API /usersummary-service/v2/dailysummaries item into legacy flat keys."""
        movement = row.get('movement') or {}
        steps_obj = movement.get('steps') or {}
        floors_up_obj = movement.get('floorsAscended') or {}
        floors_down_obj = movement.get('floorsDescended') or {}
        calories = row.get('calories') or {}
        hr = row.get('heartRate') or {}
        intensity = row.get('intensityMinutes') or {}
        stress = row.get('stress') or {}
        bb = row.get('bodyBattery') or {}
        respiration = row.get('respiration') or {}
        pulse_ox = row.get('pulseOx') or {}

        def _mins_to_time(val):
            if val is None or isinstance(val, datetime.time):
                return val
            return fitfile.conversions.min_to_dt_time(val)

        day = row.get('calendarDate')
        if isinstance(day, str):
            day = self._parse_date(day)

        return {
            'calendarDate': day,
            'totalDistanceMeters': steps_obj.get('distanceInMeters'),
            'minHeartRate': hr.get('minValue'),
            'maxHeartRate': hr.get('maxValue'),
            'restingHeartRate': hr.get('restingValue'),
            'averageStressLevel': stress.get('avgLevel'),
            'dailyStepGoal': steps_obj.get('goal'),
            'totalSteps': steps_obj.get('value'),
            'userFloorsAscendedGoal': floors_up_obj.get('goal'),
            'moderateIntensityMinutes': _mins_to_time(intensity.get('moderate')),
            'vigorousIntensityMinutes': _mins_to_time(intensity.get('vigorous')),
            'intensityMinutesGoal': _mins_to_time(intensity.get('goal')),
            'floorsAscended': floors_up_obj.get('value'),
            'floorsDescended': floors_down_obj.get('value'),
            'netCalorieGoal': calories.get('consumedGoal'),
            'totalKilocalories': calories.get('burnedTotal'),
            'bmrKilocalories': calories.get('burnedResting'),
            'activeKilocalories': calories.get('burnedActive'),
            'consumedKilocalories': calories.get('consumed'),
            'averageSpo2': pulse_ox.get('avgValue'),
            'lowestSpo2': pulse_ox.get('minValue'),
            'avgWakingRespirationValue': respiration.get('avgValue'),
            'highestRespirationValue': respiration.get('maxValue'),
            'lowestRespirationValue': respiration.get('minValue'),
            'bodyBatteryChargedValue': bb.get('chargedValue'),
            'bodyBatteryHighestValue': bb.get('maxValue'),
            'bodyBatteryLowestValue': bb.get('minValue'),
            'wellnessDescription': row.get('wellnessDescription'),
        }

    def _process_single_summary(self, row):
        if any(k in row for k in ('movement', 'calories', 'heartRate', 'bodyBattery', 'pulseOx')) and 'totalSteps' not in row:
            row = self._normalize_v2_row(row)
        day = row.get('calendarDate')
        if day is None:
            return 0
        distance = fitfile.Distance.from_meters(
            self._get_field(row, 'totalDistanceMeters', int))
        summary = {
            'day': day,
            'hr_min': self._get_field(row, 'minHeartRate', float),
            'hr_max': self._get_field(row, 'maxHeartRate', float),
            'rhr': self._get_field(row, 'restingHeartRate', float),
            'stress_avg': self._get_field(row, 'averageStressLevel', float),
            'step_goal': self._get_field(row, 'dailyStepGoal', int),
            'steps': self._get_field(row, 'totalSteps', int),
            'floors_goal': self._get_field(row, 'userFloorsAscendedGoal', float),
            'moderate_activity_time': row.get('moderateIntensityMinutes'),
            'vigorous_activity_time': row.get('vigorousIntensityMinutes'),
            'intensity_time_goal': row.get('intensityMinutesGoal'),
            'floors_up': self._get_field(row, 'floorsAscended', float),
            'floors_down': self._get_field(row, 'floorsDescended', float),
            'distance': distance.kms_or_miles(self.measurement_system),
            'calories_goal': self._get_field(row, 'netCalorieGoal', float),
            'calories_total': self._get_field(row, 'totalKilocalories', float),
            'calories_bmr': self._get_field(row, 'bmrKilocalories', float),
            'calories_active': self._get_field(row, 'activeKilocalories', float),
            'calories_consumed': self._get_field(row, 'consumedKilocalories', float),
            'spo2_avg': self._get_field(row, 'averageSpo2', float),
            'spo2_min': self._get_field(row, 'lowestSpo2', float),
            'rr_waking_avg': self._get_field(row, 'avgWakingRespirationValue', float),
            'rr_max': self._get_field(row, 'highestRespirationValue', float),
            'rr_min': self._get_field(row, 'lowestRespirationValue', float),
            'bb_charged': self._get_field(row, 'bodyBatteryChargedValue', int),
            'bb_max': self._get_field(row, 'bodyBatteryHighestValue', int),
            'bb_min': self._get_field(row, 'bodyBatteryLowestValue', int),
            'description': self._get_field(row, 'wellnessDescription'),
        }
        DailySummary.insert_or_update(
            self.garmin_db, summary, ignore_none=True)
        return 1

    def _process_json(self, json_data):
        if isinstance(json_data, dict) and isinstance(json_data.get('data'), list):
            updates = 0
            for row in json_data['data']:
                if isinstance(row, dict):
                    updates += self._process_single_summary(row)
            return updates
        if isinstance(json_data, dict):
            return self._process_single_summary(json_data)
        return 0


class GarminHydrationData(JsonFileProcessor):
    """Class for importing JSON formatted Garmin Connect daily summary data into a database."""

    def __init__(self, db_params, input_dir, latest, measurement_system, debug):
        """
        Return an instance of GarminHydrationData.

        Parameters:
        ----------
        db_params (object): configuration data for accessing the database
        input_dir (string): directory (full path) to check for data files
        latest (Boolean): check for latest files only
        measurement_system (enum): which measurement system to use when importing the files
        debug (Boolean): enable debug logging

        """
        logger.debug("Processing daily hydration data")
        super().__init__(r'hydration_\d{4}-\d{2}-\d{2}\.json', input_dir=input_dir, latest=latest, debug=debug, recursive=True)
        self.input_dir = input_dir
        self.measurement_system = measurement_system
        self.garmin_db = GarminDb(db_params)
        self.conversions = {
            'calendarDate': self._parse_date
        }

    def _process_single_hydration(self, entry):
        day = entry.get('calendarDate')
        if day is None:
            return 0
        if isinstance(day, str):
            day = self._parse_date(day)
        intake_ml = entry.get('valueInML')
        goal_ml = entry['baseGoalInML'] if 'baseGoalInML' in entry else entry.get('goalInML')
        sweat_ml = entry.get('sweatLossInML')
        hydration_intake = fitfile.Volume.from_milliliters(intake_ml)
        hydration_goal = fitfile.Volume.from_milliliters(goal_ml)
        sweat_loss = fitfile.Volume.from_milliliters(sweat_ml)
        summary = {
            'day': day,
            'hydration_intake': hydration_intake.ml_or_oz(self.measurement_system, rounded=True),
            'hydration_goal': hydration_goal.ml_or_oz(self.measurement_system, rounded=True),
            'sweat_loss': sweat_loss.ml_or_oz(self.measurement_system, rounded=True)
        }
        root_logger.debug("Processing daily hydration data %r", summary)
        DailySummary.insert_or_update(
            self.garmin_db, summary, ignore_none=True)
        return 1

    def _process_json(self, json_data):
        if isinstance(json_data, list):
            updates = 0
            for entry in json_data:
                if isinstance(entry, dict):
                    updates += self._process_single_hydration(entry)
            return updates
        if isinstance(json_data, dict):
            return self._process_single_hydration(json_data)
        return 0


class GarminHrvData(JsonFileProcessor):
    """Class for importing JSON formatted Garmin Connect heart rate variability (HRV) data into a database."""

    def __init__(self, db_params, input_dir, latest, debug):
        """
        Return an instance of GarminHrvData.

        Parameters:
        ----------
        db_params (object): configuration data for accessing the database
        input_dir (string): directory (full path) to check for HRV data files
        latest (Boolean): check for latest files only
        debug (Boolean): enable debug logging

        """
        super().__init__(r'hrv_\d{4}-\d{2}-\d{2}\.json', input_dir=input_dir, latest=latest, debug=debug)
        self.garmin_db = GarminDb(db_params)
        self.conversions = {'calendarDate': self._parse_date}

    def _process_json(self, json_data):
        hrv_summary = json_data.get('hrvSummary')
        if hrv_summary is None:
            return 0
        day = hrv_summary.get('calendarDate')
        if day is None:
            return 0
        if isinstance(day, str):
            day = self._parse_date(day)
        # Garmin sends "baseline": null (not an absent key) for the several
        # weeks before a personal HRV baseline exists, e.g. for a
        # newly-registered device. dict.get(key, {}) only falls back to {}
        # when the key is absent, not when its value is None, so that case
        # reached _get_field() with a None object and raised
        # "'NoneType' object is not subscriptable" on every single sync
        # during that period.
        baseline = hrv_summary.get('baseline') or {}
        point = {
            'day': day.date() if hasattr(day, 'date') else day,
            'weekly_avg': self._get_field(hrv_summary, 'weeklyAvg', int),
            'last_night_avg': self._get_field(hrv_summary, 'lastNightAvg', int),
            'last_night_5min_high': self._get_field(hrv_summary, 'lastNight5MinHigh', int),
            'baseline_low': self._get_field(baseline, 'balancedLow', int),
            'baseline_upper': self._get_field(baseline, 'balancedUpper', int),
            'status': self._get_field(hrv_summary, 'status', str)
        }
        Hrv.insert_or_update(self.garmin_db, point, ignore_none=True)
        return 1


class GarminTrainingReadinessData(JsonFileProcessor):
    """Class for importing JSON formatted Garmin Connect Training Readiness data into a database."""

    def __init__(self, db_params, input_dir, latest, debug):
        """Return an instance of GarminTrainingReadinessData.

        Parameters:
        ----------
        db_params (object): configuration data for accessing the database
        input_dir (string): directory (full path) to check for readiness files
        latest (Boolean): check for latest files only
        debug (Boolean): enable debug logging
        """
        super().__init__(r'training_readiness_\d{4}-\d{2}-\d{2}\.json', input_dir=input_dir, latest=latest, debug=debug)
        self.garmin_db = GarminDb(db_params)
        self.conversions = {'calendarDate': self._parse_date, 'timestamp': self._parse_date}

    def _process_json(self, json_data):
        # The endpoint returns a list of intra-day readings; keep the latest.
        if not json_data:
            return 0
        readings = json_data if isinstance(json_data, list) else [json_data]
        # Pick the latest intra-day reading by timestamp. Readings with a
        # timestamp sort ahead of those without (None), and same-type datetimes
        # are compared among themselves -- this avoids a TypeError from mixing a
        # converted (possibly tz-aware) datetime with a naive sentinel fallback.
        latest = max(readings, key=lambda r: (r.get('timestamp') is not None, r.get('timestamp')))
        day = latest.get('calendarDate')
        if day is None:
            return 0
        ts = latest.get('timestamp')
        point = {
            'day': day.date() if hasattr(day, 'date') else day,
            'timestamp': ts,
            'score': self._get_field(latest, 'score', int),
            'level': self._get_field(latest, 'level', str),
            'feedback_short': self._get_field(latest, 'feedbackShort', str),
            'feedback_long': self._get_field(latest, 'feedbackLong', str),
            'recovery_time': self._get_field(latest, 'recoveryTime', int),
            'sleep_score': self._get_field(latest, 'sleepScore', int),
            'sleep_score_factor_pct': self._get_field(latest, 'sleepScoreFactorPercent', int),
            'acwr_factor_pct': self._get_field(latest, 'acwrFactorPercent', int),
            'acute_load': self._get_field(latest, 'acuteLoad', int),
            'stress_history_factor_pct': self._get_field(latest, 'stressHistoryFactorPercent', int),
            'hrv_factor_pct': self._get_field(latest, 'hrvFactorPercent', int),
            'hrv_weekly_average': self._get_field(latest, 'hrvWeeklyAverage', int),
            'sleep_history_factor_pct': self._get_field(latest, 'sleepHistoryFactorPercent', int),
        }
        TrainingReadiness.insert_or_update(self.garmin_db, point, ignore_none=True)
        return 1


class GarminConnectMetricRawData:
    """Import raw Garmin Connect metric JSON files into one private table."""

    def __init__(self, db_params, input_dir, metric, file_regex, latest, debug):
        self.metric = metric
        self.debug = debug
        self.garmin_db = GarminDb(db_params)
        self.file_names = FileProcessor.dir_to_files(input_dir, file_regex, latest) if input_dir else []
        self.total_updates = 0

    def file_count(self):
        return len(self.file_names)

    def _period_from_file(self, filename):
        dates = re.findall(r'\d{4}-\d{2}-\d{2}', os.path.basename(filename or ''))
        if len(dates) >= 2:
            return dates[0], dates[1], 'range'
        if len(dates) == 1:
            return dates[0], dates[0], 'daily'
        return '', '', 'raw'

    def _process_json(self, json_data, period_start='', period_end='', granularity='raw'):
        point = {
            'metric': self.metric,
            'period_start': period_start,
            'period_end': period_end,
            'granularity': granularity,
            'payload_json': json.dumps(json_data, ensure_ascii=False, sort_keys=True, separators=(',', ':')),
            'imported_at': datetime.datetime.now(),
        }
        ConnectMetricRaw.insert_or_update(self.garmin_db, point, ignore_none=True)
        return 1

    def process(self):
        for filename in self.file_names:
            with open(filename, encoding='utf-8') as f:
                payload = json.load(f)
            period_start, period_end, granularity = self._period_from_file(filename)
            self.total_updates += self._process_json(payload, period_start, period_end, granularity)
