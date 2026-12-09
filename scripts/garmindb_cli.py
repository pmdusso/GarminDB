#!/usr/bin/env python3

"""
A script that imports and analyzes Garmin health device data into a database.

The data is either copied from a USB mounted Garmin device or downloaded from Garmin Connect.
"""

__author__ = "Tom Goetz"
__copyright__ = "Copyright Tom Goetz"
__license__ = "GPL"

import logging
import sys
import argparse
import datetime
import os
import tempfile
import zipfile
import glob

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from garmindb import python_version_check, log_version, format_version  # noqa: E402
from garmindb.garmindb import GarminDb, Attributes, Sleep, Weight, RestingHeartRate, Hrv, TrainingReadiness, ConnectMetricRaw  # noqa: E402
from garmindb.garmindb import MonitoringDb, MonitoringHeartRate, ActivitiesDb, GarminSummaryDb  # noqa: E402
from garmindb.summarydb import SummaryDb  # noqa: E402

from garmindb import Download, Copy, Analyze  # noqa: E402
from garmindb import FitFileProcessor, ActivityFitFileProcessor, MonitoringFitFileProcessor, SleepFitFileProcessor  # noqa: E402
from garmindb import GarminUserSettings, GarminSocialProfile, GarminPersonalInformation, GarminPersonalApiSettings, GarminWeightData, GarminSummaryData, \
    GarminMonitoringFitData, GarminSleepFitData, GarminSleepData, GarminRhrData, GarminSettingsFitData, GarminHydrationData, GarminConnectMetricRawData  # noqa: E402
from garmindb import GarminJsonSummaryData, GarminJsonDetailsData, GarminTcxData, GarminActivitiesFitData  # noqa: E402
from garmindb import ActivityExporter  # noqa: E402

from garmindb import GarminConnectConfigManager, PluginManager  # noqa: E402
from garmindb.garmin_connect_auth_adapter import GarminConnectRateLimitError  # noqa: E402
from garmindb import Statistics  # noqa: E402
from garmindb import OpenWithBaseCamp, OpenWithGoogleEarth  # noqa: E402


logging.basicConfig(filename='garmindb.log', filemode='w', level=logging.INFO)
logger = logging.getLogger(__file__)
logger.addHandler(logging.StreamHandler(stream=sys.stdout))
root_logger = logging.getLogger()


RAW_CONNECT_STATS = {
    Statistics.training_status: ('training_status', 'get_training_status_dir', 'get_training_status', r'training_status_\d{4}-\d{2}-\d{2}\.json'),
    Statistics.endurance_score: ('endurance_score', 'get_endurance_score_dir', 'get_endurance_score', r'endurance_score_\d{4}-\d{2}-\d{2}\.json'),
    Statistics.hill_score: ('hill_score', 'get_hill_score_dir', 'get_hill_score', r'hill_score_\d{4}-\d{2}-\d{2}\.json'),
    Statistics.lactate_threshold: (
        'lactate_threshold', 'get_lactate_threshold_dir', 'get_lactate_threshold',
        r'lactate_threshold_\d{4}-\d{2}-\d{2}(?:_\d{4}-\d{2}-\d{2})?\.json'),
    Statistics.body_battery: ('body_battery', 'get_body_battery_dir', 'get_body_battery', r'body_battery_\d{4}-\d{2}-\d{2}\.json'),
    Statistics.body_composition: ('body_composition', 'get_body_composition_dir', 'get_body_composition', r'body_composition_\d{4}-\d{2}-\d{2}\.json'),
    Statistics.fitness_age: ('fitness_age', 'get_fitness_age_dir', 'get_fitness_age', r'fitness_age_\d{4}-\d{2}-\d{2}\.json'),
    Statistics.running_predictions: (
        'running_predictions', 'get_running_predictions_dir', 'get_running_predictions',
        r'running_predictions_\d{4}-\d{2}-\d{2}(?:_\d{4}-\d{2}-\d{2})?\.json'),
}


class GarminDbMain():

    stats_to_db_map = {
        Statistics.monitoring            : MonitoringDb,
        Statistics.steps                 : MonitoringDb,
        Statistics.itime                 : MonitoringDb,
        Statistics.sleep                 : GarminDb,
        Statistics.rhr                   : GarminDb,
        Statistics.weight                : GarminDb,
        Statistics.hrv                   : GarminDb,
        Statistics.training_readiness    : GarminDb,
        Statistics.training_status       : GarminDb,
        Statistics.endurance_score       : GarminDb,
        Statistics.hill_score            : GarminDb,
        Statistics.lactate_threshold     : GarminDb,
        Statistics.body_battery          : GarminDb,
        Statistics.body_composition      : GarminDb,
        Statistics.fitness_age           : GarminDb,
        Statistics.running_predictions   : GarminDb,
        Statistics.activities            : ActivitiesDb
    }

    summary_dbs = [GarminSummaryDb, SummaryDb]

    def __init__(self, config_path=None):
        self.gc_config = GarminConnectConfigManager(config_path)
        self.plugin_manager = PluginManager(self.gc_config.get_plugins_dir(), self.gc_config.get_db_params())

    def __get_date_and_days(self, db, latest, table, col, stat_name):
        if latest:
            last_ts = table.latest_time(db, col)
            if last_ts is None:
                date, days = self.gc_config.stat_start_date(stat_name)
                logger.info("Recent %s data not found, using: %s : %s", stat_name, date, days)
            else:
                # start from the day before the last day in the DB
                logger.info("Downloading latest %s data from: %s", stat_name, last_ts)
                last_ts_date_date = last_ts.date() if isinstance(last_ts, datetime.datetime) else last_ts
                date = last_ts_date_date - datetime.timedelta(days=1)
                days = (datetime.date.today() - date).days
        else:
            date, days = self.gc_config.stat_start_date(stat_name)
            days = min((datetime.date.today() - date).days, days)
            logger.info("Downloading all %s data from: %s [%d]", stat_name, date, days)
        if date is None or days is None:
            logger.error("Missing config: need %s_start_date and download_days. Edit GarminConnectConfig.py.", stat_name)
            sys.exit()
        return (date, days)

    def __get_raw_metric_date_and_days(self, latest, metric):
        garmin_db = GarminDb(self.gc_config.get_db_params())
        if latest:
            last = ConnectMetricRaw.latest_period_end(garmin_db, metric)
            if last:
                date = datetime.date.fromisoformat(last[:10]) - datetime.timedelta(days=1)
                days = (datetime.date.today() - date).days
            else:
                date, days = self.gc_config.stat_start_date(metric)
        else:
            date, days = self.gc_config.stat_start_date(metric)
            days = min((datetime.date.today() - date).days, days)
        return date, days

    def copy_data(self, overwrite, latest, stats):
        """Copy data from a mounted Garmin USB device to files."""
        logger.info("___Copying Data___")
        copy = Copy(self.gc_config)

        settings_dir = self.gc_config.get_fit_files_dir()
        root_logger.info("Copying settings to %s", settings_dir)
        copy.copy_settings(settings_dir)

        if Statistics.activities in stats:
            activities_dir = self.gc_config.get_activities_dir()
            root_logger.info("Copying activities to %s", activities_dir)
            copy.copy_activities(activities_dir, latest)

        if Statistics.monitoring in stats:
            monitoring_dir = self.gc_config.get_monitoring_dir(datetime.datetime.now().year)
            root_logger.info("Copying monitoring to %s", monitoring_dir)
            copy.copy_monitoring(monitoring_dir, latest)

        if Statistics.sleep in stats:
            monitoring_dir = self.gc_config.get_monitoring_dir(datetime.datetime.now().year)
            root_logger.info("Copying sleep to %s", monitoring_dir)
            copy.copy_sleep(monitoring_dir, latest)

    def download_data(self, overwrite, latest, stats, source=None):
        """Download selected activity types from Garmin Connect and save the data in files. Overwrite previously downloaded data if indicated."""
        logger.info("___Downloading %s Data___", 'Latest' if latest else 'All')

        download = Download(self.gc_config, source=source)
        if not download.login():
            logger.error("Failed to login!")
            sys.exit(1)
        if Statistics.activities in stats:
            if latest:
                activity_count = self.gc_config.latest_activity_count()
            else:
                activity_count = self.gc_config.all_activity_count()
            activities_dir = self.gc_config.get_activities_dir()
            root_logger.info("Fetching %d activities to %s", activity_count, activities_dir)
            download.get_activity_types(activities_dir, overwrite)
            download.get_activities(activities_dir, activity_count, overwrite)

        if Statistics.monitoring in stats:
            date, days = self.__get_date_and_days(MonitoringDb(self.gc_config.get_db_params()), latest, MonitoringHeartRate, MonitoringHeartRate.heart_rate, 'monitoring')
            if days > 0:
                monitoring_dir = self.gc_config.get_monitoring_base_dir()
                root_logger.info("Date range to update: %s (%d) to %s", date, days, monitoring_dir)
                download.get_daily_summaries(self.gc_config.get_monitoring_dir, date, days, overwrite)
                download.get_hydration(self.gc_config.get_monitoring_dir, date, days, overwrite)
                download.get_monitoring(self.gc_config.get_monitoring_dir, date, days)
                root_logger.info("Saved monitoring files for %s (%d) to %s for processing", date, days, monitoring_dir)

        if Statistics.sleep in stats:
            date, days = self.__get_date_and_days(GarminDb(self.gc_config.get_db_params()), latest, Sleep, Sleep.total_sleep, 'sleep')
            if days > 0:
                sleep_dir = self.gc_config.get_sleep_dir()
                root_logger.info("Date range to update: %s (%d) to %s", date, days, sleep_dir)
                download.get_sleep(sleep_dir, date, days, overwrite)
                root_logger.info("Saved sleep files for %s (%d) to %s for processing", date, days, sleep_dir)

        if Statistics.weight in stats:
            date, days = self.__get_date_and_days(GarminDb(self.gc_config.get_db_params()), latest, Weight, Weight.weight, 'weight')
            if days > 0:
                weight_dir = self.gc_config.get_weight_dir()
                root_logger.info("Date range to update: %s (%d) to %s", date, days, weight_dir)
                download.get_weight(weight_dir, date, days, overwrite)
                root_logger.info("Saved weight files for %s (%d) to %s for processing", date, days, weight_dir)

        if Statistics.rhr in stats:
            date, days = self.__get_date_and_days(GarminDb(self.gc_config.get_db_params()), latest, RestingHeartRate, RestingHeartRate.resting_heart_rate, 'rhr')
            if days > 0:
                rhr_dir = self.gc_config.get_rhr_dir()
                root_logger.info("Date range to update: %s (%d) to %s", date, days, rhr_dir)
                download.get_rhr(rhr_dir, date, days, overwrite)
                root_logger.info("Saved rhr files for %s (%d) to %s for processing", date, days, rhr_dir)

        if Statistics.hrv in stats:
            date, days = self.__get_date_and_days(GarminDb(self.gc_config.get_db_params()), latest, Hrv, Hrv.day, 'hrv')
            if days > 0:
                hrv_dir = self.gc_config.get_rhr_dir()  # HRV tends to be in the same place as RHR or monitoring
                root_logger.info("Date range to update: %s (%d) to %s", date, days, hrv_dir)
                download.get_hrv(hrv_dir, date, days, overwrite)
                root_logger.info("Saved hrv files for %s (%d) to %s for processing", date, days, hrv_dir)

        if Statistics.training_readiness in stats:
            date, days = self.__get_date_and_days(GarminDb(self.gc_config.get_db_params()), latest, TrainingReadiness, TrainingReadiness.day, 'training_readiness')
            if days > 0:
                tr_dir = self.gc_config.get_training_readiness_dir()
                root_logger.info("Date range to update: %s (%d) to %s", date, days, tr_dir)
                download.get_training_readiness(tr_dir, date, days, overwrite)
                root_logger.info("Saved training readiness files for %s (%d) to %s for processing", date, days, tr_dir)

        for stat, (metric, dir_method, download_method, _regex) in RAW_CONNECT_STATS.items():
            if stat in stats:
                date, days = self.__get_raw_metric_date_and_days(latest, metric)
                if days > 0:
                    out_dir = getattr(self.gc_config, dir_method)()
                    root_logger.info("Date range to update: %s (%d) to %s", date, days, out_dir)
                    getattr(download, download_method)(out_dir, date, days, overwrite)
                    root_logger.info("Saved %s files for %s (%d) to %s", metric, date, days, out_dir)

    def import_data(self, debug, latest, stats):
        """Import previously downloaded Garmin data into the database."""
        logger.info("___Importing %s Data___", 'Latest' if latest else 'All')

        # Import the user profile and/or settings FIT file first so that we can get the measurement system and some other things sorted out first.
        fit_files_dir = self.gc_config.get_fit_files_dir()
        gus = GarminUserSettings(self.gc_config.get_db_params(), fit_files_dir, debug)
        if gus.file_count() > 0:
            gus.process()

        gpi = GarminPersonalInformation(self.gc_config.get_db_params(), fit_files_dir, debug)
        if gpi.file_count() > 0:
            gpi.process()

        gsp = GarminSocialProfile(self.gc_config.get_db_params(), fit_files_dir, debug)
        if gsp.file_count() > 0:
            gsp.process()

        gpas = GarminPersonalApiSettings(self.gc_config.get_db_params(), fit_files_dir, debug)
        if gpas.file_count() > 0:
            gpas.process()

        gsfd = GarminSettingsFitData(fit_files_dir, debug)
        if gsfd.file_count() > 0:
            gsfd.process_files(FitFileProcessor(self.gc_config.get_db_params(), self.plugin_manager, debug))

        gdb = GarminDb(self.gc_config.get_db_params())
        measurement_system = Attributes.measurements_type(gdb)

        if Statistics.weight in stats:
            weight_dir = self.gc_config.get_weight_dir()
            gwd = GarminWeightData(self.gc_config.get_db_params(), weight_dir, latest, measurement_system, debug)
            if gwd.file_count() > 0:
                gwd.process()

        monitoring_dir = self.gc_config.get_monitoring_base_dir()
        if Statistics.monitoring in stats:
            gsd = GarminSummaryData(self.gc_config.get_db_params(), monitoring_dir, latest, measurement_system, debug)
            if gsd.file_count() > 0:
                gsd.process()

            ghd = GarminHydrationData(self.gc_config.get_db_params(), monitoring_dir, latest, measurement_system, debug)
            if ghd.file_count() > 0:
                ghd.process()

            gfd = GarminMonitoringFitData(monitoring_dir, latest, measurement_system, debug)
            if gfd.file_count() > 0:
                gfd.process_files(MonitoringFitFileProcessor(self.gc_config.get_db_params(), self.plugin_manager, debug))

        if Statistics.sleep in stats:
            # If we have sleep data from Garmin connect, use it, otherwise process FIT sleep files.
            gsd = GarminSleepData(self.gc_config.get_db_params(), self.gc_config.get_sleep_dir(), latest, debug)
            if gsd.file_count() > 0:
                gsd.process()
            else:
                gsd = GarminSleepFitData(monitoring_dir, latest=False, measurement_system=measurement_system, debug=2)
                if gsd.file_count() > 0:
                    gsd.process_files(SleepFitFileProcessor(self.gc_config.get_db_params()))

        if Statistics.rhr in stats:
            rhr_dir = self.gc_config.get_rhr_dir()
            grhrd = GarminRhrData(self.gc_config.get_db_params(), rhr_dir, latest, debug)
            if grhrd.file_count() > 0:
                grhrd.process()

        if Statistics.hrv in stats:
            from garmindb import GarminHrvData
            hrv_dir = self.gc_config.get_rhr_dir()
            ghrvd = GarminHrvData(self.gc_config.get_db_params(), hrv_dir, latest, debug)
            if ghrvd.file_count() > 0:
                ghrvd.process()

        if Statistics.training_readiness in stats:
            from garmindb import GarminTrainingReadinessData
            tr_dir = self.gc_config.get_training_readiness_dir()
            gtrd = GarminTrainingReadinessData(self.gc_config.get_db_params(), tr_dir, latest, debug)
            if gtrd.file_count() > 0:
                gtrd.process()

        for stat, (metric, dir_method, _download_method, regex) in RAW_CONNECT_STATS.items():
            if stat in stats:
                raw_dir = getattr(self.gc_config, dir_method)()
                raw = GarminConnectMetricRawData(self.gc_config.get_db_params(), raw_dir, metric, regex, latest, debug)
                if raw.file_count() > 0:
                    raw.process()

        if Statistics.activities in stats:
            activities_dir = self.gc_config.get_activities_dir()
            # Tcx fields are less precise than the JSON files, so load Tcx first and overwrite with better JSON values.
            gtd = GarminTcxData(activities_dir, latest, measurement_system, debug)
            if gtd.file_count() > 0:
                gtd.process_files(self.gc_config.get_db_params())

            gjsd = GarminJsonSummaryData(self.gc_config.get_db_params(), activities_dir, latest, measurement_system, debug)
            if gjsd.file_count() > 0:
                gjsd.process()

            gdjd = GarminJsonDetailsData(self.gc_config.get_db_params(), activities_dir, latest, measurement_system, debug)
            if gdjd.file_count() > 0:
                gdjd.process()

            gfd = GarminActivitiesFitData(activities_dir, latest, measurement_system, debug)
            if gfd.file_count() > 0:
                gfd.process_files(ActivityFitFileProcessor(self.gc_config.get_db_params(), self.plugin_manager, debug))

    def analyze_data(self, debug):
        """Analyze the downloaded and imported Garmin data and create summary tables."""
        logger.info("___Analyzing Data___")
        analyze = Analyze(self.gc_config, debug - 1)
        analyze.summary()
        analyze.create_dynamic_views()

    def backup_dbs(self):
        """Backup GarminDb database files."""
        dbs = glob.glob(self.gc_config.get_db_dir() + os.sep + '*.db')
        backupfile = self.gc_config.get_backup_dir()  + os.sep + str(int(datetime.datetime.now().timestamp())) + '_dbs.zip'
        logger.info("Backiping up dbs %s to %s", dbs, backupfile)
        with zipfile.ZipFile(backupfile, 'w') as backupzip:
            for db in dbs:
                backupzip.write(db)

    def delete_dbs(self, delete_db_list=[GarminDb, MonitoringDb, ActivitiesDb, GarminSummaryDb, SummaryDb]):
        """Delete selected database files, or all if none selected."""
        for db in delete_db_list:
            db.delete_db(self.gc_config.get_db_params())

    def export_activity(self, debug, directory, export_activity_id):
        """Export an activity given its database id."""
        garmin_db = GarminDb(self.gc_config.get_db_params())
        measurement_system = Attributes.measurements_type(garmin_db)
        ae = ActivityExporter(directory, export_activity_id, measurement_system, debug)
        ae.process(self.gc_config.get_db_params())
        return ae.write('activity_%s.tcx' % export_activity_id)

    def basecamp_activity(self, debug, export_activity_id):
        """Export an activity given its database id."""
        file_with_path = self.export_activity(debug, tempfile.mkdtemp(), export_activity_id)
        logger.info("Opening activity %d (%s) in BaseCamp", export_activity_id, file_with_path)
        OpenWithBaseCamp.open(file_with_path)

    def google_earth_activity(self, debug, export_activity_id):
        """Export an activity given its database id."""
        file_with_path = self.export_activity(debug, tempfile.mkdtemp(), export_activity_id)
        logger.info("Opening activity %d (%s) in GoogleEarth", export_activity_id, file_with_path)
        OpenWithGoogleEarth.open(file_with_path)


def main(argv):
    """Manage Garmin device data."""
    python_version_check(sys.argv[0])

    parser = argparse.ArgumentParser()
    parser.add_argument("-v", "--version", help="print the program's version", action='version', version=format_version(sys.argv[0]))
    parser.add_argument("-t", "--trace", help="Turn on debug tracing", type=int, default=0)
    parser.add_argument("-f", "--config", help="Config file path", type=str, default=None)
    modes_group = parser.add_argument_group('Modes')
    modes_group.add_argument("-b", "--backup", help="Backup the database files.", dest='backup_dbs', action="store_true", default=False)
    modes_group.add_argument("-d", "--download", help="Download data from Garmin Connect for the chosen stats.", dest='download_data', action="store_true", default=False)
    modes_group.add_argument("-c", "--copy", help="copy data from a connected device", dest='copy_data', action="store_true", default=False)
    modes_group.add_argument("-i", "--import", help="Import data for the chosen stats", dest='import_data', action="store_true", default=False)
    modes_group.add_argument("--analyze", help="Analyze data in the db and create summary and derived tables.", dest='analyze_data', action="store_true", default=False)
    modes_group.add_argument("--rebuild_db", help="Delete Garmin DB db files and rebuild the database.", action="store_true", default=False)
    modes_group.add_argument("--delete_db", help="Delete Garmin DB db files for the selected activities.", action="store_true", default=False)
    modes_group.add_argument("-e", "--export-activity", help="Export an activity to a TCX file based on the activity\'s id", type=int)
    modes_group.add_argument("--basecamp-activity", help="Export an activity to Garmin BaseCamp", type=int)
    modes_group.add_argument("-g", "--google-earth-activity", help="Export an activity to Google Earth", type=int)
    # stat types to operate on
    stats_group = parser.add_argument_group('Statistics')
    stats_group.add_argument("-A", "--all", help="Download and/or import data for all enabled stats.", action="store_true", default=False)
    stats_group.add_argument("-a", "--activities", help="Download and/or import activities data.", dest='stats', action='append_const', const=Statistics.activities)
    stats_group.add_argument("-m", "--monitoring", help="Download and/or import monitoring data.", dest='stats', action='append_const', const=Statistics.monitoring)
    stats_group.add_argument("-r", "--rhr", help="Download and/or import resting heart rate data.", dest='stats', action='append_const', const=Statistics.rhr)
    stats_group.add_argument("--hrv", help="Download and/or import heart rate variability data.", dest='stats', action='append_const', const=Statistics.hrv)
    stats_group.add_argument("--training_readiness", help="Download and/or import training readiness data.",
                             dest='stats', action='append_const', const=Statistics.training_readiness)
    stats_group.add_argument("--training_status", help="Download and/or import training status data.",
                             dest='stats', action='append_const', const=Statistics.training_status)
    stats_group.add_argument("--endurance_score", help="Download and/or import endurance score data.",
                             dest='stats', action='append_const', const=Statistics.endurance_score)
    stats_group.add_argument("--hill_score", help="Download and/or import hill score data.",
                             dest='stats', action='append_const', const=Statistics.hill_score)
    stats_group.add_argument("--lactate_threshold", help="Download and/or import lactate threshold data.",
                             dest='stats', action='append_const', const=Statistics.lactate_threshold)
    stats_group.add_argument("--body_battery", help="Download and/or import body battery detail data.",
                             dest='stats', action='append_const', const=Statistics.body_battery)
    stats_group.add_argument("--body_composition", help="Download and/or import body composition data.",
                             dest='stats', action='append_const', const=Statistics.body_composition)
    stats_group.add_argument("--fitness_age", help="Download and/or import fitness age data.",
                             dest='stats', action='append_const', const=Statistics.fitness_age)
    stats_group.add_argument("--running_predictions", help="Download and/or import race prediction and running tolerance data.",
                             dest='stats', action='append_const', const=Statistics.running_predictions)
    stats_group.add_argument("-s", "--sleep", help="Download and/or import sleep data.", dest='stats', action='append_const', const=Statistics.sleep)
    stats_group.add_argument("-w", "--weight", help="Download and/or import weight data.", dest='stats', action='append_const', const=Statistics.weight)
    modifiers_group = parser.add_argument_group('Modifiers')
    modifiers_group.add_argument("-l", "--latest", help="Only download and/or import the latest data.", action="store_true", default=False)
    modifiers_group.add_argument("-o", "--overwrite", help="Overwrite existing files when downloading. The default is to only download missing files.",
                                 action="store_true", default=False)
    modifiers_group.add_argument("--source", choices=("auto", "personal_api", "hybrid", "garth"), default=None,
                                 help="Garmin download source: auto, personal_api, hybrid, or garth (default from GARMINDB_SOURCE / config, fallback garth).")
    args = parser.parse_args()

    log_version(sys.argv[0])

    if args.trace > 0:
        root_logger.setLevel(logging.DEBUG)
    else:
        root_logger.setLevel(logging.INFO)

    garminDbMain = GarminDbMain(args.config)
    if args.all:
        stats = garminDbMain.gc_config.enabled_stats()
    else:
        stats = args.stats

    root_logger.info("Enabled statistics: %r", stats)

    if args.backup_dbs:
        garminDbMain.backup_dbs()

    if args.delete_db:
        garminDbMain.delete_dbs([GarminDbMain.stats_to_db_map[stat] for stat in stats] + garminDbMain.summary_dbs)
        sys.exit()

    if args.rebuild_db:
        garminDbMain.delete_dbs([GarminDbMain.stats_to_db_map[stat] for stat in garminDbMain.gc_config.enabled_stats()] + garminDbMain.summary_dbs)
        garminDbMain.import_data(args.trace, args.latest, garminDbMain.gc_config.enabled_stats())
        garminDbMain.analyze_data(args.trace)

    if args.copy_data:
        garminDbMain.copy_data(args.overwrite, args.latest, stats)

    if args.download_data:
        try:
            garminDbMain.download_data(args.overwrite, args.latest, stats, source=args.source)
        except GarminConnectRateLimitError as e:
            logger.error("Stopped downloading: %s. Files downloaded so far are kept; try again in a few hours.", e)

    if args.import_data:
        garminDbMain.import_data(args.trace, args.latest, stats)

    if args.analyze_data:
        garminDbMain.analyze_data(args.trace)

    if args.export_activity:
        garminDbMain.export_activity(args.trace, os.getcwd(), args.export_activity)

    if args.basecamp_activity:
        garminDbMain.basecamp_activity(args.trace, args.basecamp_activity)

    if args.google_earth_activity:
        garminDbMain.google_earth_activity(args.trace, args.google_earth_activity)


if __name__ == "__main__":
    main(sys.argv[1:])
