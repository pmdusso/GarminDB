# test/test_performance_targets.py
import json

import pytest

from garmindb.analysis.performance_targets import (
    PerformanceTargets,
    RaceTarget,
    load_performance_targets,
)


def test_missing_file_returns_empty_defaults():
    t = load_performance_targets("/nonexistent/targets.json")
    assert isinstance(t, PerformanceTargets)
    assert t.ftp_watts is None
    assert t.wkg_target is None


def test_loads_values(tmp_path):
    p = tmp_path / "targets.json"
    p.write_text(json.dumps({
        "ftp_watts": 325,
        "weight_target_kg": 80,
        "wkg_target": 4.0,
        "race_name": "L'Etape Campos do Jordao",
        "race_date": "2026-09-27",
    }))
    t = load_performance_targets(str(p))
    assert t.ftp_watts == 325
    assert t.weight_target_kg == 80
    assert t.wkg_target == 4.0
    assert t.race_name == "L'Etape Campos do Jordao"


def test_malformed_numeric_value_raises_clear_error(tmp_path):
    # A non-numeric numeric field must fail loudly at load time, not silently
    # produce a garbage W/kg later in the report.
    p = tmp_path / "targets.json"
    p.write_text(json.dumps({"ftp_watts": "abc"}))
    with pytest.raises(ValueError) as exc:
        load_performance_targets(str(p))
    assert "ftp_watts" in str(exc.value)


def test_numeric_strings_are_coerced(tmp_path):
    # Numeric values supplied as strings are coerced to float, not rejected.
    p = tmp_path / "targets.json"
    p.write_text(json.dumps({"ftp_watts": "325", "wkg_target": "4.0"}))
    t = load_performance_targets(str(p))
    assert t.ftp_watts == 325.0
    assert t.wkg_target == 4.0


def test_loads_races_calendar_and_profile(tmp_path):
    p = tmp_path / "targets.json"
    p.write_text(json.dumps({
        "ftp_watts": 325,
        "race_name": "Legends Bike Race",
        "race_date": "2027-04-29",
        "race_profile": "stage race de gravel · 4 etapas",
        "races": [
            {
                "name": "SOUL Gravellands",
                "date": "2027-02-20",
                "priority": "B",
                "location": "Farroupilha/RS",
                "profile": "150 km · 3.800 m+",
            },
            {
                "name": "Legends Bike Race",
                "date": "2027-04-29",
                "priority": "A",
            },
        ],
    }))
    t = load_performance_targets(str(p))
    assert t.race_profile == "stage race de gravel · 4 etapas"
    assert len(t.races) == 2
    assert t.races[0] == RaceTarget(
        name="SOUL Gravellands",
        date="2027-02-20",
        priority="B",
        location="Farroupilha/RS",
        profile="150 km · 3.800 m+",
    )


def test_malformed_races_raises_value_error(tmp_path):
    p = tmp_path / "targets.json"
    p.write_text(json.dumps({"races": [{"name": "Missing date"}]}))
    with pytest.raises(ValueError):
        load_performance_targets(str(p))
