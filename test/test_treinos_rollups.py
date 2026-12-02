import datetime as dt
import sqlite3

from garmindb.analysis.treinos_rollups import (
    daily_hrv_series,
    materialize_power_summary,
    materialize_training_load,
)


def test_training_load_rollup_is_idempotent_and_estimates_missing_load(tmp_path):
    db = sqlite3.connect(tmp_path / "garmin_activities.db")
    db.executescript("""
        CREATE TABLE activities (
            activity_id TEXT, start_time TEXT, sport TEXT, distance REAL,
            moving_time TEXT, elapsed_time TEXT, training_load REAL,
            training_effect REAL, anaerobic_training_effect REAL
        );
    """)
    db.execute(
        "INSERT INTO activities VALUES (?,?,?,?,?,?,?,?,?)",
        ("a1", "2026-07-01 06:00:00", "cycling", 20.0, "01:00:00", "01:05:00", 100.0, 3.0, 1.0),
    )
    db.execute(
        "INSERT INTO activities VALUES (?,?,?,?,?,?,?,?,?)",
        ("a2", "2026-07-01 18:00:00", "cycling", 10.0, "00:30:00", "00:32:00", None, 2.0, 0.5),
    )
    db.commit()
    db.close()

    materialize_training_load(tmp_path)
    materialize_training_load(tmp_path)

    db = sqlite3.connect(tmp_path / "garmin_activities.db")
    row = db.execute("SELECT * FROM daily_training_load").fetchone()
    count = db.execute("SELECT COUNT(*) FROM daily_training_load").fetchone()[0]
    db.close()

    assert count == 1
    assert row[0] == "2026-07-01"
    assert row[1] == "cycling"
    assert row[2] == 2
    assert row[3] == 1.5
    assert row[4] == 30.0
    assert row[5] == 118.0
    assert row[6] == 1
    assert row[7] == 2.5
    assert row[8] == 0.75


def test_power_summary_rollup_uses_activity_records_power(tmp_path):
    db = sqlite3.connect(tmp_path / "garmin_activities.db")
    db.executescript("""
        CREATE TABLE activities (
            activity_id TEXT, start_time TEXT, sport TEXT, moving_time TEXT
        );
        CREATE TABLE activity_records (
            activity_id TEXT, timestamp TEXT, power INTEGER
        );
    """)
    db.execute("INSERT INTO activities VALUES (?,?,?,?)", ("a1", "2026-07-02 07:00:00", "cycling", "00:05:00"))
    for i, power in enumerate([100, 200, 300, 400, 500], start=1):
        db.execute(
            "INSERT INTO activity_records VALUES (?,?,?)",
            ("a1", f"2026-07-02 07:00:0{i}", power),
        )
    db.commit()
    db.close()

    materialize_power_summary(tmp_path)

    db = sqlite3.connect(tmp_path / "garmin_activities.db")
    row = db.execute("SELECT activity_id, day, avg_power, max_power, best_5s, best_60s, sample_count FROM activity_power_summary").fetchone()
    db.close()

    assert row == ("a1", "2026-07-02", 300.0, 500, 300.0, None, 5)


def test_daily_hrv_series_prefers_connect_hrv_over_shifted_monitoring_columns(tmp_path):
    mon = sqlite3.connect(tmp_path / "garmin_monitoring.db")
    mon.executescript("""
        CREATE TABLE monitoring_hrv_status (
            timestamp TEXT, weekly_average REAL, last_night REAL,
            last_night_average REAL, baseline_low REAL, baseline_high REAL, status INTEGER
        );
    """)
    mon.execute(
        "INSERT INTO monitoring_hrv_status VALUES (?,?,?,?,?,?,?)",
        ("2026-11-29 09:47:11.000000", 40.0, 35.0, 52.0, 32.0, 34.0, 4),
    )
    mon.commit()
    mon.close()

    garmin = sqlite3.connect(tmp_path / "garmin.db")
    garmin.executescript("""
        CREATE TABLE hrv (
            day TEXT, weekly_avg REAL, last_night_avg REAL, status TEXT,
            baseline_low REAL, baseline_upper REAL
        );
    """)
    garmin.execute(
        "INSERT INTO hrv VALUES (?,?,?,?,?,?)",
        ("2026-11-29 00:00:00.000000", 40, 35, "BALANCED", 34, 45),
    )
    garmin.commit()
    garmin.close()

    rows = daily_hrv_series(tmp_path, dt.date(2026, 11, 20), dt.date(2026, 11, 29))

    assert rows == [{
        "day": "2026-11-29",
        "weekly_avg": 40,
        "last_night_avg": 35,
        "baseline_low": 34,
        "baseline_upper": 45,
        "status": "BALANCED",
        "source": "garmin",
    }]


def test_daily_hrv_series_monitoring_fallback_reads_last_night_not_5min_peak(tmp_path):
    mon = sqlite3.connect(tmp_path / "garmin_monitoring.db")
    mon.executescript("""
        CREATE TABLE monitoring_hrv_status (
            timestamp TEXT, weekly_average REAL, last_night REAL,
            last_night_average REAL, baseline_low REAL, baseline_high REAL, status INTEGER
        );
    """)
    mon.execute(
        "INSERT INTO monitoring_hrv_status VALUES (?,?,?,?,?,?,?)",
        ("2023-01-01 08:15:00.000000", 41.0, 39.0, 61.0, 31.0, 34.0, 4),
    )
    mon.commit()
    mon.close()

    rows = daily_hrv_series(tmp_path, dt.date(2023, 1, 1), dt.date(2023, 1, 1))

    assert rows == [{
        "day": "2023-01-01",
        "weekly_avg": 41.0,
        "last_night_avg": 39.0,
        "baseline_low": None,
        "baseline_upper": None,
        "status": 4,
        "source": "monitoring",
    }]
