# Treinos Dashboard — Status Multicards DTO Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Extend the `carga-performance` group of the `--treinos-dashboard` JSON DTO with a `training_status` field carrying the real (already-fetched-but-discarded) Garmin values a downstream BloodB multicards UI needs: absolute acute training load + official ratio, a weekly-average HRV reading with Garmin's own balance status, and real min/max target ranges for the three load-focus categories.

**Architecture:** All new data is already being fetched from `connect_metric_raw` (`training_status` metric payload) and from `daily_hrv_series()` inside this same module — nothing new is downloaded, imported, or persisted. This is a pure read/reshape addition: one new builder function (`_build_training_status_panel`) assembles a new nested `training_status` dict from data `_build_carga_performance` already has in scope, and three redundant flat `scorecard` rows (which duplicated this same data in a less structured shape) are removed since the spec they feed ("Treinos Garmin Status Multicards", sibling repo `Treinos/docs/superpowers/specs/2026-07-08-treinos-garmin-status-multicards-design.md") explicitly replaces that reading with the new panel.

**Tech Stack:** Python 3, stdlib `sqlite3`/`json`/`statistics`, pytest (hermetic SQLite fixtures, no real `~/HealthData` needed).

## Global Constraints

- Repo: `/Users/pmdusso/code/personal/health/GarminDB` (path has no spaces, but the sibling `Treinos` repo path does — always quote paths in shell commands regardless).
- All changes go to the `develop` branch, not `master` (per this repo's `CLAUDE.md`). Check out `develop` (or a feature branch off it) before starting.
- `make flake8` MUST pass before submitting/committing.
- Never read/select `latitude`, `longitude`, `name`, `description`, device IDs, or any other activity/device-identifying column into the DTO — this module's docstring and existing tests (`device-123` leak check) enforce this; new code must preserve it.
- Timestamps: `day`/`first_day`-style columns are already local dates — do not reconvert them.
- Test runner for this module: pytest, run from the `test/` directory: `cd test && ../.venv/bin/python -m pytest -p no:cacheprovider -q test_treinos_dashboard.py`. Full safe suite: `make -C test analysis`.

---

### Task 1: Add `training_status` panel to the `carga-performance` DTO group

**Files:**
- Modify: `garmindb/analysis/treinos_dashboard.py:207-268` (helpers) and `:380-467` (`_build_carga_performance`)
- Test: `test/test_treinos_dashboard.py`

**Interfaces:**
- Consumes: `_official_training_metrics(db_dir, end)` (existing, line 207) → `(status, load)` dicts, where `status` may contain a nested `acuteTrainingLoadDTO` dict with keys `dailyTrainingLoadAcute`, `dailyTrainingLoadChronic`, `dailyAcuteChronicWorkloadRatio`; `daily_hrv_series(db_dir, start, end)` (existing import, line 14) → list of `{day, weekly_avg, last_night_avg, baseline_low, baseline_upper, status, source}` dicts, most-recent-last.
- Produces: `carga-performance` group dict gains a new top-level key `training_status`, shape:
  ```python
  {
      "status": {"label": str, "level": "good"|"warning"|"neutral", "note": str} | None,
      "vo2max": {"value": float, "unit": "ml/kg/min"} | None,
      "hrv": {
          "value_ms": float | None, "window": "weekly_avg",
          "baseline_low": float | None, "baseline_high": float | None,
          "label_pt": str, "level": "good"|"warning"|"neutral",
      } | None,
      "acute_load": {
          "value": int | None, "chronic": int | None, "ratio": float | None,
          "band_low": 0.8, "band_high": 1.3, "level": "good"|"warning"|"neutral",
      } | None,
      "load_focus": [
          {"label": str, "current": int, "target_min": int | None, "target_max": int | None},
          ...
      ],
  }
  ```
  `scorecard` rows `"VO2max bike"`, `"Aeróbico baixo"`, `"Aeróbico alto"`, `"Anaeróbico"` are removed (their data now lives in `training_status`). `"FTP"`, `"W/kg"`, `"eFTP medido"`, `"Endurance Score"` stay in `scorecard` unchanged — later BloodB tasks consume both keys.

- [ ] **Step 1: Write the failing tests**

Replace the body of `test_carga_performance_uses_official_connect_metrics` in `test/test_treinos_dashboard.py` (currently lines 180-191) with:

```python
def test_carga_performance_uses_official_connect_metrics(tmp_path):
    _mk_dbs(tmp_path)

    carga = build_dashboard(db_dir=str(tmp_path), period_end=END)["carga-performance"]

    assert any(h["label"] == "Status Garmin" and h["value"] == "Mantendo" for h in carga["hero"])
    assert {"label": "Endurance Score", "current": 7422, "target": None, "unit": ""} in carga["scorecard"]
    assert any(i["title"] == "Foco de carga Garmin" and "aeróbica baixa" in i["body"] for i in carga["insights"])

    ts = carga["training_status"]
    assert ts["status"] == {"label": "Mantendo", "level": "good", "note": "oficial Garmin Connect"}
    assert ts["vo2max"] == {"value": 51.0, "unit": "ml/kg/min"}
    assert ts["acute_load"] == {
        "value": 1068, "chronic": 841, "ratio": 1.2,
        "band_low": 0.8, "band_high": 1.3, "level": "good",
    }
    assert ts["hrv"]["value_ms"] == 52
    assert ts["hrv"]["label_pt"] == "Equilibrado"
    assert ts["hrv"]["level"] == "good"
    load_focus = {row["label"]: row for row in ts["load_focus"]}
    assert load_focus["Aeróbico baixo"] == {
        "label": "Aeróbico baixo", "current": 491, "target_min": 526, "target_max": 1179,
    }
    assert load_focus["Aeróbico alto"] == {
        "label": "Aeróbico alto", "current": 2032, "target_min": 670, "target_max": 1323,
    }
    assert load_focus["Anaeróbico"] == {
        "label": "Anaeróbico", "current": 755, "target_min": 217, "target_max": 652,
    }

    scorecard_labels = {row["label"] for row in carga["scorecard"]}
    assert "VO2max bike" not in scorecard_labels
    assert "Aeróbico baixo" not in scorecard_labels
    assert "Aeróbico alto" not in scorecard_labels
    assert "Anaeróbico" not in scorecard_labels

    dump = json.dumps(carga, ensure_ascii=False)
    assert "device-123" not in dump
```

- [ ] **Step 2: Run the tests to verify they fail**

```bash
cd "/Users/pmdusso/code/personal/health/GarminDB/test" && ../.venv/bin/python -m pytest -p no:cacheprovider -q test_treinos_dashboard.py
```
Expected: `test_carga_performance_uses_official_connect_metrics` FAILS with `KeyError: 'training_status'` (key doesn't exist yet).

- [ ] **Step 3: Add the classification helpers**

In `garmindb/analysis/treinos_dashboard.py`, immediately after `_append_load_focus_scorecard` (which this step also deletes — see Step 4), add:

```python
def _acute_load_level(ratio, low=0.8, high=1.3):
    if ratio is None:
        return "neutral"
    return "good" if low <= ratio <= high else "warning"


_HRV_STATUS_PT = {
    "BALANCED": ("Equilibrado", "good"),
    "UNBALANCED": ("Desequilibrado", "warning"),
    "LOW": ("Baixo", "warning"),
    "HIGH": ("Alto", "warning"),
}


def _hrv_status_pt(status, value, baseline_low, baseline_upper):
    known = _HRV_STATUS_PT.get(str(status or "").upper())
    if known:
        return known
    if value is not None and baseline_low is not None and baseline_upper is not None:
        if value < baseline_low:
            return ("Baixo", "warning")
        if value > baseline_upper:
            return ("Alto", "warning")
        return ("Equilibrado", "good")
    return ("Sem dado", "neutral")


def _build_training_status_panel(db_dir, end, official_status, official_load, vo2max_value, status_label, status_level):
    if not status_label and not official_load and vo2max_value is None:
        return None
    acute = official_status.get("acuteTrainingLoadDTO") or {}
    acute_value = _number(acute.get("dailyTrainingLoadAcute"))
    acute_ratio = acute.get("dailyAcuteChronicWorkloadRatio")

    hrv_rows = daily_hrv_series(db_dir, end - _dt.timedelta(days=BASELINE_DAYS), end)
    hrv_last = hrv_rows[-1] if hrv_rows else None
    hrv_label, hrv_level = _hrv_status_pt(
        hrv_last.get("status") if hrv_last else None,
        hrv_last.get("weekly_avg") if hrv_last else None,
        hrv_last.get("baseline_low") if hrv_last else None,
        hrv_last.get("baseline_upper") if hrv_last else None,
    )

    load_focus = []
    rows = (
        ("Aeróbico baixo", "monthlyLoadAerobicLow", "monthlyLoadAerobicLowTargetMin", "monthlyLoadAerobicLowTargetMax"),
        ("Aeróbico alto", "monthlyLoadAerobicHigh", "monthlyLoadAerobicHighTargetMin", "monthlyLoadAerobicHighTargetMax"),
        ("Anaeróbico", "monthlyLoadAnaerobic", "monthlyLoadAnaerobicTargetMin", "monthlyLoadAnaerobicTargetMax"),
    )
    for label, value_key, min_key, max_key in rows:
        current = _number((official_load or {}).get(value_key))
        if current is None:
            continue
        load_focus.append({
            "label": label,
            "current": current,
            "target_min": _number((official_load or {}).get(min_key)),
            "target_max": _number((official_load or {}).get(max_key)),
        })

    return {
        "status": {"label": status_label, "level": status_level, "note": "oficial Garmin Connect"} if status_label else None,
        "vo2max": {"value": vo2max_value, "unit": "ml/kg/min"} if vo2max_value is not None else None,
        "hrv": {
            "value_ms": hrv_last.get("weekly_avg") if hrv_last else None,
            "window": "weekly_avg",
            "baseline_low": hrv_last.get("baseline_low") if hrv_last else None,
            "baseline_high": hrv_last.get("baseline_upper") if hrv_last else None,
            "label_pt": hrv_label,
            "level": hrv_level,
        } if hrv_last else None,
        "acute_load": {
            "value": acute_value,
            "chronic": acute_chronic if (acute_chronic := _number(acute.get("dailyTrainingLoadChronic"))) is not None else None,
            "ratio": acute_ratio,
            "band_low": 0.8,
            "band_high": 1.3,
            "level": _acute_load_level(acute_ratio),
        } if acute_value is not None else None,
        "load_focus": load_focus,
    }
```

Note: `daily_hrv_series` is already imported at the top of the module (line 14) — no new import needed. `BASELINE_DAYS` (=90) is the existing module constant, reused as the HRV lookback window so a recent `weekly_avg` is found even on days without a fresh HRV reading.

- [ ] **Step 4: Wire the panel into `_build_carga_performance` and drop the redundant scorecard rows**

In `_build_carga_performance` (currently lines 380-467), replace:

```python
    if _first(vo2, "vo2_max"):
        scorecard.append({"label": "VO2max bike", "current": _first(vo2, "vo2_max"), "target": None, "unit": ""})
    power_rows = power_summary_rows(db_dir, start, end)
```

with:

```python
    power_rows = power_summary_rows(db_dir, start, end)
```

and replace:

```python
    official_status, official_load = _official_training_metrics(db_dir, end)
    endurance_score = _number(_official_endurance_score(db_dir, end))
    status_label = _training_status_pt(official_status.get("trainingStatusFeedbackPhrase"))
    if endurance_score is not None:
        scorecard.append({"label": "Endurance Score", "current": endurance_score, "target": None, "unit": ""})
    _append_load_focus_scorecard(scorecard, official_load)
```

with:

```python
    official_status, official_load = _official_training_metrics(db_dir, end)
    endurance_score = _number(_official_endurance_score(db_dir, end))
    status_label = _training_status_pt(official_status.get("trainingStatusFeedbackPhrase"))
    status_level = _training_status_level(official_status.get("trainingStatusFeedbackPhrase"))
    if endurance_score is not None:
        scorecard.append({"label": "Endurance Score", "current": endurance_score, "target": None, "unit": ""})
    training_status = _build_training_status_panel(
        db_dir, end, official_status, official_load, _first(vo2, "vo2_max"), status_label, status_level,
    )
```

Finally, in the `return {...}` block at the end of `_build_carga_performance` (currently lines 459-467), add the new key:

```python
    return {
        "period_start": start.isoformat(), "period_end": end.isoformat(),
        "hero": hero,
        "main_chart": _chart("lines", "Carga aguda × crônica (EPOC)", x,
                             [{"label": "Carga aguda (EPOC 7d)", "values": [round(v, 1) for v in acute]},
                              {"label": "Carga crônica (EPOC 42d)", "values": [round(v, 1) for v in chronic]}]),
        "charts": charts,
        "insights": insights, "zones": zones, "scorecard": scorecard,
        "training_status": training_status,
    }
```

Delete the now-unused `_append_load_focus_scorecard` function entirely (it was at lines 256-268 before this task's edits — its logic was folded into `_build_training_status_panel`'s `load_focus` loop in Step 3).

- [ ] **Step 5: Run the tests to verify they pass**

```bash
cd "/Users/pmdusso/code/personal/health/GarminDB/test" && ../.venv/bin/python -m pytest -p no:cacheprovider -q test_treinos_dashboard.py
```
Expected: PASS (all tests in the file, including the untouched `test_build_dashboard_returns_treinos_v2_contract`, `test_build_dashboard_payload_excludes_activity_pii`, `test_build_dashboard_empty_db_gracefully_returns_four_groups`).

- [ ] **Step 6: Run the full safe analysis suite and flake8**

```bash
cd "/Users/pmdusso/code/personal/health/GarminDB" && make -C test analysis && make flake8
```
Expected: all green. (`_append_load_focus_scorecard`'s removal must not leave an unused-import or unused-name flake8 warning — double check nothing else references it via `grep -rn "_append_load_focus_scorecard" garmindb/ test/` before committing; expected: no matches.)

- [ ] **Step 7: Record the HRV status data-quality caveat**

Per this repo's own `docs/knowledge/` convention (see `docs/knowledge/2026-07-07-hrv-status-vs-raw-coverage.md` for the existing format) and the workspace-wide rule of documenting non-obvious discoveries before they're forgotten: create `docs/knowledge/2026-07-08-hrv-status-column-type-mismatch.md` (tag `#needs-peer-review`) noting that `garmin.hrv.status` is a text label (`BALANCED`/`UNBALANCED`/`LOW`) but `monitoring_hrv_status.status` observed in the real local DB holds small integers (0/2/3/4), not text — `_hrv_status_pt` falls back to the baseline-comparison heuristic whenever the status value doesn't match a known text label, so this is handled, but the next person touching HRV status should know the two sources don't share an encoding. **Do not commit this file** — it's for local human peer review only, same as this repo's other `docs/knowledge/*.md` entries.

- [ ] **Step 8: Commit**

```bash
cd "/Users/pmdusso/code/personal/health/GarminDB" && git add garmindb/analysis/treinos_dashboard.py test/test_treinos_dashboard.py
git commit -m "feat(treinos-dashboard): expose training_status panel (acute load, HRV weekly avg, load-focus ranges)"
```

---

## Self-Review

**Spec coverage:** The sibling design spec's "Dados" section needs: Status Garmin (existing, unchanged), foco de carga with real min/max (Task 1 ✅), carga aguda/crônica + ACWR (Task 1's `acute_load` ✅ — note the spec's "carga absoluta" ask is satisfied by `dailyTrainingLoadAcute`, a genuinely official Garmin number, not the module's own EWMA), HRV (Task 1's `hrv.value_ms` using `weekly_avg` ✅), VO2 máximo (Task 1's `vo2max` ✅, moved out of `scorecard`). No gaps.

**Placeholder scan:** No TBD/TODO; every step has real code lifted from or consistent with the actual current file contents I read directly.

**Type consistency:** `training_status.load_focus[].label` values (`"Aeróbico baixo"`, `"Aeróbico alto"`, `"Anaeróbico"`) match exactly what the downstream BloodB plan expects (see `Treinos/docs/superpowers/plans/2026-07-08-treinos-garmin-status-multicards-impl.md`, Task 3) — same three literal strings, same field names (`current`, `target_min`, `target_max`).
