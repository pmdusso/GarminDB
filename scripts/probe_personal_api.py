#!/usr/bin/env python3
"""Read-only live spike and parity probe for the Garmin Connect Personal API.

Reads GARMIN_PERSONAL_API_KEY or GARMIN_CONNECT_API_KEY from the environment or a
local .env file without ever printing secret values or tokens. Writes nothing to
~/HealthData/; any temporary binary downloads live inside a TemporaryDirectory.
"""

import argparse
import base64
import datetime
import hashlib
import json
import os
import sys
import tempfile
import time
import zipfile

import requests

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import fitfile  # noqa: E402

BASE_URL = "https://personal.connectapi.garmin.com"
TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
# Override with GARMIN_PERSONAL_API_ENV_FILE; default is the .env one level above the repo.
DEFAULT_ENV_FILE = os.path.expanduser(
    os.environ.get("GARMIN_PERSONAL_API_ENV_FILE")
    or os.path.join(os.path.dirname(REPO_ROOT), ".env")
)
DEFAULT_HEALTH_DIR = os.path.expanduser("~/HealthData")
BINARY_ACCEPT = "application/zip, application/x-zip-compressed, application/octet-stream"


def load_api_key(env_file=None):
    """Resolve Personal API key from env vars or .env file without echoing it."""
    for name in ("GARMIN_PERSONAL_API_KEY", "GARMIN_CONNECT_API_KEY"):
        val = os.environ.get(name, "").strip()
        if val:
            return val, f"env:{name}"

    path = env_file or DEFAULT_ENV_FILE
    if path and os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                if k in ("GARMIN_PERSONAL_API_KEY", "GARMIN_CONNECT_API_KEY"):
                    v = v.strip().strip('"').strip("'")
                    if v:
                        return v, f"file:{os.path.basename(path)}:{k}"
    return None, None


def decode_jwt_claims(token):
    """Decode JWT payload claims without verifying signature (for exp inspection)."""
    parts = token.split(".")
    if len(parts) < 2:
        return {}
    payload_b64 = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        raw = base64.urlsafe_b64decode(payload_b64.encode("ascii"))
        return json.loads(raw.decode("utf-8"))
    except (ValueError, TypeError, UnicodeDecodeError):
        return {}


def exchange_token(api_key, timeout=30, cache_path=None):
    """Return cached 24h bearer JWT or exchange Personal API key for one."""
    cache_file = os.path.expanduser(cache_path or "~/.GarminDb/personal_api_bearer_token.json")
    fingerprint = hashlib.sha256(f"{BASE_URL}\0{api_key}".encode("utf-8")).hexdigest()
    if os.path.isfile(cache_file):
        try:
            with open(cache_file, "r", encoding="utf-8") as fh:
                cached = json.load(fh)
            if cached.get("fingerprint") == fingerprint and float(cached.get("expires_at", 0)) - time.time() > 3600:
                token = cached["access_token"]
                claims = decode_jwt_claims(token)
                exp = float(cached["expires_at"])
                return token, {
                    "http_status": 200,
                    "cached": True,
                    "jwt_exp_utc": datetime.datetime.fromtimestamp(exp, datetime.timezone.utc).isoformat(),
                    "jwt_ttl_hours": round((exp - time.time()) / 3600.0, 2),
                    "jwt_claim_keys": sorted(claims.keys()),
                }
        except (OSError, ValueError, KeyError, TypeError):
            pass

    url = BASE_URL + TOKEN_PATH
    resp = None
    for attempt in range(1, 4):
        resp = requests.post(
            url,
            headers={
                "Authorization": f"ApiKey {api_key}",
                "Accept": "*/*",
            },
            timeout=timeout,
        )
        if resp.status_code not in (502, 503, 504) or attempt == 3:
            break
        time.sleep(attempt * 3)

    info = {
        "http_status": resp.status_code,
        "content_type": resp.headers.get("Content-Type", ""),
        "cached": False,
    }
    if resp.status_code != 200:
        info["error_body_len"] = len(resp.text or "")
        return None, info

    token = None
    try:
        data = resp.json()
        if isinstance(data, dict):
            token = data.get("access_token") or data.get("token")
            info["response_keys"] = sorted(data.keys())
            if "expires_in" in data:
                info["expires_in_s"] = data["expires_in"]
        elif isinstance(data, str):
            token = data.strip()
    except ValueError:
        token = resp.text.strip().strip('"')

    if not token:
        return None, info

    claims = decode_jwt_claims(token)
    exp = claims.get("exp")
    if isinstance(exp, (int, float)):
        ttl_h = round((exp - time.time()) / 3600.0, 2)
        info["jwt_exp_utc"] = datetime.datetime.fromtimestamp(exp, datetime.timezone.utc).isoformat()
        info["jwt_ttl_hours"] = ttl_h
        os.makedirs(os.path.dirname(cache_file), exist_ok=True)
        fd = os.open(cache_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"fingerprint": fingerprint, "access_token": token, "expires_at": float(exp)}, fh)
    info["jwt_claim_keys"] = sorted(claims.keys())
    return token, info


def load_local_json(path):
    if not path or not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def summarize_shape(payload):
    """Return a concise, non-PII structural summary of a JSON payload."""
    if payload is None:
        return {"type": "null"}
    if isinstance(payload, dict):
        return {
            "type": "dict",
            "key_count": len(payload),
            "keys": sorted(payload.keys())[:25],
        }
    if isinstance(payload, list):
        first_keys = sorted(payload[0].keys())[:20] if payload and isinstance(payload[0], dict) else None
        return {
            "type": "list",
            "len": len(payload),
            "item_type": type(payload[0]).__name__ if payload else "empty",
            "first_keys": first_keys,
        }
    return {"type": type(payload).__name__}


def compare_keys(remote_obj, local_obj):
    """Compare top-level keys of two dicts (or first items of lists)."""
    if isinstance(remote_obj, list) and remote_obj and isinstance(remote_obj[0], dict):
        remote_obj = remote_obj[0]
    if isinstance(local_obj, list) and local_obj and isinstance(local_obj[0], dict):
        local_obj = local_obj[0]
    if not isinstance(remote_obj, dict) or not isinstance(local_obj, dict):
        return {"comparable": False, "remote_type": type(remote_obj).__name__, "local_type": type(local_obj).__name__}
    r_keys = set(remote_obj.keys())
    l_keys = set(local_obj.keys())
    return {
        "comparable": True,
        "shared": len(r_keys & l_keys),
        "only_remote": sorted(r_keys - l_keys)[:20],
        "only_local": sorted(l_keys - r_keys)[:20],
    }


def api_get_json(session, path, params=None, timeout=30):
    """GET JSON against Personal API without leaking Authorization headers."""
    time.sleep(0.25)
    url = BASE_URL + path
    resp = session.get(url, params=params, headers={"Accept": "application/json"}, timeout=timeout)
    out = {
        "path": path,
        "params": params,
        "status": resp.status_code,
        "content_type": resp.headers.get("Content-Type", "").split(";")[0],
        "bytes": len(resp.content),
    }
    if resp.status_code == 429:
        out["rate_limited"] = True
        return out, None
    if resp.status_code != 200:
        return out, None
    if not resp.content:
        out["shape"] = {"type": "empty"}
        return out, None
    try:
        data = resp.json()
    except ValueError:
        out["parse_error"] = True
        return out, None
    out["shape"] = summarize_shape(data)
    return out, data


def api_get_binary(session, path, params=None, timeout=30):
    """GET binary ZIP/FIT against Personal API."""
    time.sleep(0.25)
    url = BASE_URL + path
    resp = session.get(url, params=params, headers={"Accept": BINARY_ACCEPT}, timeout=timeout)
    out = {
        "path": path,
        "params": params,
        "status": resp.status_code,
        "content_type": resp.headers.get("Content-Type", "").split(";")[0],
        "bytes": len(resp.content),
    }
    if resp.status_code == 429:
        out["rate_limited"] = True
        return out, None
    if resp.status_code != 200:
        return out, None
    return out, resp.content


def inspect_fit(fit_path):
    """Parse a FIT file with fitfile and extract parity stats."""
    with open(fit_path, "rb") as fh:
        sha256 = hashlib.sha256(fh.read()).hexdigest()[:16]
    ff = fitfile.file.File(fit_path, fitfile.field_enums.DisplayMeasure.metric)
    records = getattr(ff, "record", None) or []
    power_vals = [m.fields.get("power") for m in records if m.fields.get("power") is not None]
    hr_vals = [m.fields.get("heart_rate") for m in records if m.fields.get("heart_rate") is not None]
    sessions = getattr(ff, "session", None) or []
    hr_zones = None
    if sessions:
        hr_zones = sessions[0].fields.get("hr_zones_time") or sessions[0].fields.get("time_in_hr_zone")
        if hr_zones is not None:
            hr_zones = [str(z) for z in hr_zones] if isinstance(hr_zones, (list, tuple)) else str(hr_zones)
    return {
        "sha256_16": sha256,
        "file_type": str(ff.type),
        "record_count": len(records),
        "power_count": len(power_vals),
        "power_avg": round(sum(power_vals) / len(power_vals), 1) if power_vals else None,
        "hr_count": len(hr_vals),
        "hr_avg": round(sum(hr_vals) / len(hr_vals), 1) if hr_vals else None,
        "session_count": len(sessions),
        "session_hr_zones": hr_zones,
    }


def find_local_activity_fit(health_dir, activity_id):
    act_dir = os.path.join(health_dir, "FitFiles", "Activities")
    for name in (f"{activity_id}_ACTIVITY.fit", f"{activity_id}.fit"):
        candidate = os.path.join(act_dir, name)
        if os.path.isfile(candidate):
            return candidate
    return None


def main():
    parser = argparse.ArgumentParser(description="Probe Garmin Connect Personal API (read-only).")
    parser.add_argument("--env-file", default=DEFAULT_ENV_FILE, help="Path to .env file")
    parser.add_argument("--health-dir", default=DEFAULT_HEALTH_DIR, help="Path to ~/HealthData for read-only parity comparison")
    parser.add_argument("--date", default=None, help="Target date YYYY-MM-DD (default: yesterday)")
    args = parser.parse_args()

    probe_date = (
        datetime.date.fromisoformat(args.date)
        if args.date
        else datetime.date.today() - datetime.timedelta(days=1)
    )
    start_date = probe_date - datetime.timedelta(days=2)
    d_str = probe_date.isoformat()
    s_str = start_date.isoformat()
    year_str = str(probe_date.year)

    api_key, key_source = load_api_key(args.env_file)
    if not api_key:
        print(json.dumps({"error": "No GARMIN_PERSONAL_API_KEY or GARMIN_CONNECT_API_KEY found"}, indent=2))
        return 2

    token, token_info = exchange_token(api_key)
    report = {
        "probe_date": d_str,
        "range_start": s_str,
        "key_source": key_source,
        "token_exchange": token_info,
        "group_a": {},
        "group_b": {},
        "group_c": {},
        "fit_parity": {},
        "value_parity": {},
    }
    if not token:
        print(json.dumps(report, indent=2))
        return 1

    session = requests.Session()
    session.headers.update({"Authorization": f"Bearer {token}"})

    local_social = load_local_json(os.path.join(args.health_dir, "FitFiles", "social-profile.json"))
    local_display_name = local_social.get("displayName") if isinstance(local_social, dict) else None

    def check_rate_limit(meta):
        if meta.get("rate_limited"):
            report["aborted_rate_limit"] = True
            print(json.dumps(report, indent=2, default=str))
            sys.exit(3)

    # ---------------- GROUP A: 1:1 routes ----------------
    # 1. HRV
    meta, hrv_data = api_get_json(session, f"/hrv-service/hrv/{d_str}")
    check_rate_limit(meta)
    local_hrv = load_local_json(os.path.join(args.health_dir, "RHR", f"hrv_{d_str}.json"))
    if isinstance(hrv_data, dict) and isinstance(local_hrv, dict):
        meta["key_diff"] = compare_keys(hrv_data, local_hrv)
        r_sum = hrv_data.get("hrvSummary") or {}
        l_sum = local_hrv.get("hrvSummary") or {}
        report["value_parity"]["hrv"] = {
            "remote": {k: r_sum.get(k) for k in ("calendarDate", "weeklyAvg", "lastNightAvg", "status")},
            "local": {k: l_sum.get(k) for k in ("calendarDate", "weeklyAvg", "lastNightAvg", "status")},
        }
    report["group_a"]["hrv"] = meta

    # 2. Activity search
    meta, act_list = api_get_json(session, "/activitylist-service/activities/search/activities", params={"start": "0", "limit": "15"})
    check_rate_limit(meta)
    chosen_activity_id = None
    cycling_activity_id = None
    if isinstance(act_list, list) and act_list:
        for act in act_list:
            aid = str(act.get("activityId", ""))
            if not aid:
                continue
            local_fit = find_local_activity_fit(args.health_dir, aid)
            if chosen_activity_id is None and local_fit:
                chosen_activity_id = aid
            type_key = (act.get("activityType") or {}).get("typeKey", "")
            if cycling_activity_id is None and local_fit and ("cycl" in type_key or "biking" in type_key or act.get("avgPower")):
                cycling_activity_id = aid
        if chosen_activity_id is None:
            chosen_activity_id = str(act_list[0].get("activityId", ""))
        local_act_json = load_local_json(os.path.join(args.health_dir, "FitFiles", "Activities", f"activity_{chosen_activity_id}.json"))
        matching_remote = next((a for a in act_list if str(a.get("activityId")) == chosen_activity_id), act_list[0])
        if local_act_json is not None:
            meta["key_diff"] = compare_keys(matching_remote, local_act_json)
    report["group_a"]["activity_search"] = meta

    # 3. Activity details
    if chosen_activity_id:
        meta, act_detail = api_get_json(session, f"/activity-service/activity/{chosen_activity_id}")
        check_rate_limit(meta)
        local_detail = load_local_json(os.path.join(args.health_dir, "FitFiles", "Activities", f"activity_details_{chosen_activity_id}.json"))
        if act_detail is not None and local_detail is not None:
            meta["key_diff"] = compare_keys(act_detail, local_detail)
        report["group_a"]["activity_details"] = meta

    # 4. Activity types (legacy vs /simple)
    meta, act_types = api_get_json(session, "/activity-service/activity/activityTypes")
    check_rate_limit(meta)
    local_types = load_local_json(os.path.join(args.health_dir, "FitFiles", "Activities", "activity_types.json"))
    if act_types is not None and local_types is not None:
        meta["key_diff"] = compare_keys(act_types, local_types)
    report["group_a"]["activity_types"] = meta

    meta, act_types_simple = api_get_json(session, "/activity-service/activity/activityTypes/simple")
    check_rate_limit(meta)
    if act_types_simple is not None and local_types is not None:
        meta["key_diff"] = compare_keys(act_types_simple, local_types)
    report["group_a"]["activity_types_simple"] = meta

    # 5. Activity ZIP/FIT download + parity
    fit_ids = [aid for aid in dict.fromkeys([chosen_activity_id, cycling_activity_id]) if aid]
    with tempfile.TemporaryDirectory() as tmpdir:
        for aid in fit_ids:
            meta, zip_bytes = api_get_binary(session, f"/download-service/files/activity/{aid}")
            check_rate_limit(meta)
            fit_entry = {"download": meta}
            if zip_bytes:
                zpath = os.path.join(tmpdir, f"act_{aid}.zip")
                with open(zpath, "wb") as fh:
                    fh.write(zip_bytes)
                extract_dir = os.path.join(tmpdir, f"act_{aid}")
                os.makedirs(extract_dir, exist_ok=True)
                with zipfile.ZipFile(zpath, "r") as zf:
                    names = zf.namelist()
                    zf.extractall(extract_dir)
                fit_entry["zip_members"] = names
                fit_members = [n for n in names if n.lower().endswith(".fit")]
                if fit_members:
                    remote_fit_path = os.path.join(extract_dir, fit_members[0])
                    fit_entry["remote_fit"] = inspect_fit(remote_fit_path)
                    local_fit_path = find_local_activity_fit(args.health_dir, aid)
                    if local_fit_path:
                        fit_entry["local_fit"] = inspect_fit(local_fit_path)
                        fit_entry["exact_sha256_match"] = (
                            fit_entry["remote_fit"]["sha256_16"] == fit_entry["local_fit"]["sha256_16"]
                        )
            report["fit_parity"][aid] = fit_entry
        report["group_a"]["activity_download_fit"] = {
            aid: entry["download"] for aid, entry in report["fit_parity"].items()
        }

        # 6. Body Battery daily report
        meta, bb_daily = api_get_json(
            session,
            "/wellness-service/wellness/bodyBattery/reports/daily",
            params={"startDate": d_str, "endDate": d_str},
        )
        check_rate_limit(meta)
        local_bb = load_local_json(os.path.join(args.health_dir, "BodyBattery", f"body_battery_{d_str}.json"))
        if bb_daily is not None and isinstance(local_bb, dict) and local_bb.get("daily") is not None:
            meta["key_diff_vs_local_daily"] = compare_keys(bb_daily, local_bb["daily"])
        report["group_a"]["body_battery_daily"] = meta

        # ---------------- GROUP B: v2 / altered routes ----------------
        # 7. Profile settings + check legacy profile endpoints
        meta, prof_settings = api_get_json(session, "/userprofile-service/userprofile/settings")
        check_rate_limit(meta)
        local_us = load_local_json(os.path.join(args.health_dir, "FitFiles", "user-settings.json"))
        if isinstance(prof_settings, dict) and isinstance(local_us, dict):
            meta["key_diff_vs_user_settings"] = compare_keys(prof_settings, local_us)
            user_data = prof_settings.get("userData")
            if isinstance(user_data, dict):
                meta["userData_keys"] = sorted(user_data.keys())
        report["group_b"]["profile_settings"] = meta

        for label, legacy_path in (
            ("legacy_social_profile", "/userprofile-service/socialProfile"),
            ("legacy_user_settings", "/userprofile-service/userprofile/user-settings"),
            ("legacy_personal_info", "/userprofile-service/userprofile/personal-information"),
        ):
            meta, _ = api_get_json(session, legacy_path)
            check_rate_limit(meta)
            report["group_b"][label] = meta

        # 8. Daily summary v2
        meta, ds_v2 = api_get_json(
            session,
            "/usersummary-service/v2/dailysummaries",
            params={"startDate": s_str, "endDate": d_str},
        )
        check_rate_limit(meta)
        local_ds = load_local_json(os.path.join(args.health_dir, "FitFiles", "Monitoring", year_str, f"daily_summary_{d_str}.json"))
        if isinstance(ds_v2, dict):
            rows = ds_v2.get("data") if isinstance(ds_v2.get("data"), list) else []
            meta["data_len"] = len(rows)
            row_for_day = next((r for r in rows if isinstance(r, dict) and r.get("calendarDate") == d_str), rows[-1] if rows else None)
            if isinstance(row_for_day, dict):
                meta["row_keys"] = sorted(row_for_day.keys())
                if isinstance(local_ds, dict):
                    meta["key_diff_vs_local"] = compare_keys(row_for_day, local_ds)
                    fields = ("calendarDate", "totalSteps", "restingHeartRate", "minHeartRate", "maxHeartRate",
                              "averageStressLevel", "totalKilocalories", "activeKilocalories", "bmrKilocalories",
                              "lowestSpo2", "averageSpo2", "bodyBatteryHighestValue", "bodyBatteryLowestValue")
                    report["value_parity"]["daily_summary"] = {
                        "remote": {k: row_for_day.get(k) for k in fields},
                        "local": {k: local_ds.get(k) for k in fields},
                    }
        report["group_b"]["daily_summary_v2"] = meta

        # 9. Sleep v2
        meta, sleep_v2 = api_get_json(session, "/sleep-service/sleep/dailySleep", params={"date": d_str})
        check_rate_limit(meta)
        local_sleep = load_local_json(os.path.join(args.health_dir, "Sleep", f"sleep_{d_str}.json"))
        if isinstance(sleep_v2, dict) and isinstance(local_sleep, dict):
            meta["key_diff_vs_local"] = compare_keys(sleep_v2, local_sleep)
            r_dto = sleep_v2.get("dailySleepDTO")
            l_dto = local_sleep.get("dailySleepDTO")
            if isinstance(r_dto, dict) and isinstance(l_dto, dict):
                meta["dailySleepDTO_key_diff"] = compare_keys(r_dto, l_dto)
                sfields = ("calendarDate", "sleepTimeSeconds", "deepSleepSeconds", "lightSleepSeconds",
                           "remSleepSeconds", "awakeSleepSeconds", "averageSpO2Value", "averageRespirationValue", "avgSleepStress")
                report["value_parity"]["sleep"] = {
                    "remote": {k: r_dto.get(k) for k in sfields},
                    "local": {k: l_dto.get(k) for k in sfields},
                    "remote_score": ((r_dto.get("sleepScores") or {}).get("overall") or {}).get("value"),
                    "local_score": ((l_dto.get("sleepScores") or {}).get("overall") or {}).get("value"),
                    "remote_sleepLevels_len": len(sleep_v2.get("sleepLevels") or []),
                    "local_sleepLevels_len": len(local_sleep.get("sleepLevels") or []),
                }
        report["group_b"]["sleep_v2"] = meta

        # 10. Weight / Body Composition
        meta, weight_range = api_get_json(
            session,
            f"/weight-service/weight/range/{s_str}/{d_str}",
            params={"includeAll": "true"},
        )
        check_rate_limit(meta)
        local_weight = load_local_json(os.path.join(args.health_dir, "Weight", f"weight_{d_str}.json"))
        if isinstance(weight_range, dict) and isinstance(local_weight, dict):
            meta["key_diff_vs_local"] = compare_keys(weight_range, local_weight)
            summaries = weight_range.get("dailyWeightSummaries")
            if isinstance(summaries, list):
                meta["dailyWeightSummaries_len"] = len(summaries)
                if summaries and isinstance(summaries[0], dict):
                    meta["first_summary_keys"] = sorted(summaries[0].keys())
        report["group_b"]["weight_range"] = meta

        meta, _ = api_get_json(
            session,
            "/weight-service/weight/dateRange",
            params={"startDate": s_str, "endDate": d_str},
        )
        check_rate_limit(meta)
        report["group_b"]["weight_dateRange_legacy"] = meta

        # 11. Hydration
        meta, hyd_daily = api_get_json(session, f"/usersummary-service/stats/hydration/daily/{s_str}/{d_str}")
        check_rate_limit(meta)
        local_hyd = load_local_json(os.path.join(args.health_dir, "FitFiles", "Monitoring", year_str, f"hydration_{d_str}.json"))
        if hyd_daily is not None and local_hyd is not None:
            meta["key_diff_vs_local"] = compare_keys(hyd_daily, local_hyd)
        report["group_b"]["hydration_daily"] = meta

        meta, _ = api_get_json(session, f"/usersummary-service/usersummary/hydration/allData/{d_str}")
        check_rate_limit(meta)
        report["group_b"]["hydration_allData_legacy"] = meta

        # 12. Daily Heart Rate / RHR
        meta, daily_hr = api_get_json(session, "/wellness-service/wellness/dailyHeartRate", params={"date": d_str})
        check_rate_limit(meta)
        local_rhr = load_local_json(os.path.join(args.health_dir, "RHR", f"rhr_{d_str}.json"))
        if isinstance(daily_hr, dict):
            local_rhr_val = None
            if isinstance(local_rhr, dict):
                rlist = ((local_rhr.get("allMetrics") or {}).get("metricsMap") or {}).get("WELLNESS_RESTING_HEART_RATE") or []
                if rlist:
                    local_rhr_val = rlist[0].get("value")
            report["value_parity"]["rhr"] = {
                "remote_restingHeartRate": daily_hr.get("restingHeartRate"),
                "remote_lastSevenDaysAvgRestingHeartRate": daily_hr.get("lastSevenDaysAvgRestingHeartRate"),
                "local_rhr": local_rhr_val,
            }
        report["group_b"]["daily_heart_rate"] = meta

        # 13. Fitness Age v2 & legacy
        meta, fa_v2 = api_get_json(session, f"/fitnessage-service/fitnessage/v2/{d_str}")
        check_rate_limit(meta)
        local_fa = load_local_json(os.path.join(args.health_dir, "FitnessAge", f"fitness_age_{d_str}.json"))
        if fa_v2 is not None and local_fa is not None:
            meta["key_diff_vs_local"] = compare_keys(fa_v2, local_fa)
        report["group_b"]["fitness_age_v2"] = meta

        meta, _ = api_get_json(session, f"/fitnessage-service/fitnessage/{d_str}")
        check_rate_limit(meta)
        report["group_b"]["fitness_age_legacy"] = meta

        # 14. MaxMet / VO2max
        meta, _ = api_get_json(session, f"/metrics-service/metrics/maxmet/daily/{s_str}/{d_str}")
        check_rate_limit(meta)
        report["group_b"]["maxmet_vo2max"] = meta

        # ---------------- GROUP C: advanced fork routes ----------------
        # 15. Monitoring wellness ZIP
        meta, well_zip = api_get_binary(session, f"/download-service/files/wellness/{d_str}")
        check_rate_limit(meta)
        if well_zip:
            wpath = os.path.join(tmpdir, f"wellness_{d_str}.zip")
            with open(wpath, "wb") as fh:
                fh.write(well_zip)
            try:
                with zipfile.ZipFile(wpath, "r") as zf:
                    meta["zip_member_count"] = len(zf.namelist())
                    meta["zip_members_sample"] = zf.namelist()[:10]
            except zipfile.BadZipFile:
                meta["bad_zip"] = True
        report["group_c"]["monitoring_wellness_zip"] = meta

        group_c_specs = [
            ("training_readiness", f"/metrics-service/metrics/trainingreadiness/{d_str}", None,
             os.path.join(args.health_dir, "TrainingReadiness", f"training_readiness_{d_str}.json")),
            ("training_status", f"/metrics-service/metrics/trainingstatus/aggregated/{d_str}", None,
             os.path.join(args.health_dir, "TrainingStatus", f"training_status_{d_str}.json")),
            ("endurance_score", "/metrics-service/metrics/endurancescore", {"calendarDate": d_str},
             os.path.join(args.health_dir, "EnduranceScore", f"endurance_score_{d_str}.json")),
            ("hill_score", "/metrics-service/metrics/hillscore", {"calendarDate": d_str},
             os.path.join(args.health_dir, "HillScore", f"hill_score_{d_str}.json")),
            ("body_battery_events", f"/wellness-service/wellness/bodyBattery/events/{d_str}", None, None),
            ("lactate_threshold_latest", "/biometric-service/biometric/latestLactateThreshold", None, None),
            ("lactate_threshold_power", f"/biometric-service/biometric/powerToWeight/latest/{d_str}", {"sport": "Running"}, None),
            ("lactate_threshold_range_speed", f"/biometric-service/stats/lactateThresholdSpeed/range/{s_str}/{d_str}",
             {"sport": "RUNNING", "aggregation": "daily", "aggregationStrategy": "LATEST"}, None),
            ("lactate_threshold_range_hr", f"/biometric-service/stats/lactateThresholdHeartRate/range/{s_str}/{d_str}",
             {"sport": "RUNNING", "aggregation": "daily", "aggregationStrategy": "LATEST"}, None),
            ("lactate_threshold_range_ftp", f"/biometric-service/stats/functionalThresholdPower/range/{s_str}/{d_str}",
             {"sport": "RUNNING", "aggregation": "daily", "aggregationStrategy": "LATEST"}, None),
            ("race_predictions_latest_no_dn", "/metrics-service/metrics/racepredictions/latest", None, None),
            ("running_tolerance", "/metrics-service/metrics/runningtolerance/stats",
             {"startDate": s_str, "endDate": d_str, "aggregation": "daily"}, None),
        ]
        if local_display_name:
            group_c_specs.append(
                ("race_predictions_latest_with_dn", f"/metrics-service/metrics/racepredictions/latest/{local_display_name}", None, None)
            )

        for name, path, params, local_path in group_c_specs:
            meta, data = api_get_json(session, path, params=params)
            check_rate_limit(meta)
            if data is not None and local_path:
                local_obj = load_local_json(local_path)
                if local_obj is not None:
                    meta["key_diff_vs_local"] = compare_keys(data, local_obj)
            report["group_c"][name] = meta

    print(json.dumps(report, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
