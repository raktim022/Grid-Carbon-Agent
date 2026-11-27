import argparse
import io
import json
import shutil
import sqlite3
import time
from collections import defaultdict
from contextlib import closing
from pathlib import Path
from statistics import fmean

import joblib

from .feed import (
    ASSUMED_DELAY, CYCLE, DAY, HISTORY_DAYS, HOUR, SLOT,
    demo_actuals, fetch_actuals, floor_slot, iso, stamp,
)
from .model import BASELINE, History, batch, predict, train


SCHEMA = """
CREATE TABLE IF NOT EXISTS observations (
    target INTEGER NOT NULL, available INTEGER NOT NULL, value REAL NOT NULL,
    PRIMARY KEY (target, available)
);
CREATE VIEW IF NOT EXISTS actuals AS
    SELECT o.target, o.value FROM observations o
    WHERE o.available = (
        SELECT max(other.available) FROM observations other WHERE other.target = o.target
    );
CREATE TABLE IF NOT EXISTS issues (
    cycle INTEGER PRIMARY KEY, issued INTEGER NOT NULL UNIQUE, model TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS forecasts (
    issued INTEGER NOT NULL REFERENCES issues(issued) ON DELETE CASCADE,
    target INTEGER NOT NULL, horizon INTEGER NOT NULL, value REAL NOT NULL,
    baseline REAL NOT NULL, PRIMARY KEY (issued, target)
);
CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS model (
    id INTEGER PRIMARY KEY CHECK (id = 1), metadata TEXT NOT NULL, weights BLOB NOT NULL
);
"""
STALE = 12 * HOUR
REFRESH_WINDOW = 3 * DAY


def get_setting(db, name):
    row = db.execute("SELECT value FROM settings WHERE name = ?", (name,)).fetchone()
    return json.loads(row[0]) if row else None


def set_setting(db, name, value):
    db.execute(
        "INSERT OR REPLACE INTO settings VALUES (?, ?)", (name, json.dumps(value))
    )


def open_state(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.execute("PRAGMA foreign_keys = ON")
    db.executescript(SCHEMA)
    return db


def ingest(db, values, now, initial):
    latest = dict(db.execute("SELECT target, value FROM actuals"))
    revisions = []
    for target, value in values.items():
        if target + SLOT > now or latest.get(target) == value:
            continue
        available = now
        if initial:
            available = min(now, target + SLOT + ASSUMED_DELAY)
        revisions.append((target, available, value))
    db.executemany("INSERT INTO observations VALUES (?, ?, ?)", revisions)
    return dict(db.execute("SELECT target, value FROM actuals"))


def validate(actuals, now, initial):
    cutoff = floor_slot(now - ASSUMED_DELAY)
    day_start = cutoff - DAY
    recent = sum(day_start <= target < cutoff for target in actuals)
    if recent < 36:
        raise ValueError(f"Only {recent} of 48 expected recent NESO actuals are present")
    if now - max(actuals) - SLOT > STALE:
        raise ValueError("The latest NESO actual is more than 12 hours old")
    if initial and len(actuals) < 0.85 * 48 * HISTORY_DAYS:
        raise ValueError("Historical backfill is less than 85% complete")


def load_history(db):
    versions = defaultdict(list)
    for target, available, value in db.execute("SELECT * FROM observations ORDER BY target, available"):
        versions[target].append((available, value))
    return History(versions)


def load_model(db):
    row = db.execute("SELECT metadata, weights FROM model WHERE id = 1").fetchone()
    if row:
        return json.loads(row[0]), joblib.load(io.BytesIO(row[1]))
    return None


def update(db, demo, retrain, as_of):
    starting_time = as_of if as_of is not None else int(time.time())
    last_run = get_setting(db, "last_refresh")
    is_initial = last_run is None
    if last_run is not None and (starting_time <= last_run or demo != get_setting(db, "demo")):
        raise ValueError("Refresh time must advance and the state must use the same data source")
    max_target = db.execute("SELECT max(target) FROM observations").fetchone()[0]
    stop = floor_slot(starting_time)
    history_start = stop - HISTORY_DAYS * DAY
    start = max(history_start, min(stop, max_target) - REFRESH_WINDOW) if max_target else history_start
    if demo:
        values = demo_actuals(start, floor_slot(starting_time - ASSUMED_DELAY))
    else:
        values = fetch_actuals(start, stop)
    now = as_of if as_of is not None else int(time.time())
    validate(values, now, is_initial)
    with db:
        actuals = ingest(db, values, now, is_initial)
        history = load_history(db)
        model = load_model(db)
        recent_model = model and now - model[0]["trained_at"] < 3 * DAY
        if retrain and recent_model:
            print("Retraining deferred until the active model has three days of new observations")
        elif retrain or is_initial:
            report, promoted = train(history, now, model)
            set_setting(db, "training", report)
            if promoted:
                meta, weights = promoted
                db.execute("INSERT OR REPLACE INTO model VALUES (1, ?, ?)", (json.dumps(meta), weights))
                model = meta, joblib.load(io.BytesIO(weights))
            print(f"Training: {json.dumps(report)}")

        cycle = now // CYCLE * CYCLE
        if not db.execute("SELECT 1 FROM issues WHERE cycle = ?", (cycle,)).fetchone():
            targets, features, baseline = batch(history, now)
            if any(value is None for value in baseline):
                raise ValueError("Missing values for the forecast baseline")
            if model:
                meta, estimator = model
                estimates = predict(estimator, features, meta["groups"])
                version = meta["version"]
            else:
                estimates, version = baseline, BASELINE
            db.execute("INSERT INTO issues VALUES (?, ?, ?)", (cycle, now, version))
            db.executemany("INSERT INTO forecasts VALUES (?, ?, ?, ?, ?)", [
                (now, target, offset, round(float(value), 2), round(reference, 2))
                for offset, (target, value, reference) in enumerate(zip(targets, estimates, baseline), 1)
            ])
        set_setting(db, "last_refresh", now)
        set_setting(db, "demo", demo)
        db.execute("DELETE FROM observations WHERE target < ?", (now - 120 * DAY,))
        db.execute("DELETE FROM issues WHERE issued < ?", (now - 35 * DAY,))
    print(f"Refresh: {iso(now)} / {len(actuals)} stored actual intervals")


def metrics(db, now):
    errors = db.execute("""
        SELECT f.horizon, abs(f.value - a.value), abs(f.baseline - a.value)
        FROM forecasts f JOIN actuals a ON f.target = a.target
        WHERE f.target >= ?
    """, (now - 7 * DAY,)).fetchall()

    def summarize(rows):
        return {
            "count": len(rows),
            "forecast_mae": round(fmean(row[1] for row in rows), 2) if rows else None,
            "baseline_mae": round(fmean(row[2] for row in rows), 2) if rows else None,
        }

    return {
        **summarize(errors),
        "first_6h": summarize([row for row in errors if row[0] <= 12]),
        "next_18h": summarize([row for row in errors if row[0] > 12]),
    }


def render(db, destination):
    now = get_setting(db, "last_refresh")
    if now is None:
        raise ValueError("Run refresh before building the dashboard")
    issued, version = db.execute("SELECT issued, model FROM issues ORDER BY issued DESC LIMIT 1").fetchone()
    cutoff = floor_slot(now - ASSUMED_DELAY)
    chart_start = floor_slot(issued) - DAY
    series_start = min(chart_start, cutoff - DAY)
    series = dict(db.execute("SELECT target, value FROM actuals WHERE target >= ?", (series_start,)))
    forecasts = db.execute("SELECT target, value, baseline FROM forecasts WHERE issued = ? ORDER BY target", (issued,)).fetchall()
    by_target = {target: (value, baseline) for target, value, baseline in forecasts}
    chart_end = forecasts[-1][0] + SLOT
    latest = db.execute("SELECT max(target) FROM actuals").fetchone()[0]
    data = {
        "demo": get_setting(db, "demo"),
        "last_refresh": iso(now),
        "latest_actual_end": iso(latest + SLOT),
        "stale_after_hours": STALE // HOUR,
        "missing_slots": sum(t not in series for t in range(cutoff - DAY, cutoff, SLOT)),
        "issued": iso(issued),
        "model": version,
        "metrics": metrics(db, now),
        "training": get_setting(db, "training"),
        "series": [
            {
                "time": iso(target), "actual": series.get(target),
                "forecast": by_target.get(target, (None, None))[0],
                "baseline": by_target.get(target, (None, None))[1],
            }
            for target in range(chart_start, chart_end, SLOT)
        ],
    }
    source = Path(__file__).resolve().parents[1] / "dashboard"
    destination.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source, destination, dirs_exist_ok=True)
    (destination / "forecast.json").write_text(json.dumps(data, allow_nan=False), encoding="utf-8")
    print(f"Dashboard built at {destination.resolve()}")


def main():
    parser = argparse.ArgumentParser(description="Forecast Great Britain's grid carbon intensity")
    parser.add_argument("command", choices=("refresh", "build"))
    parser.add_argument("--state", type=Path, default=Path(".state/state.db"))
    parser.add_argument("--out", type=Path, default=Path("dist"))
    parser.add_argument("--retrain", action="store_true")
    parser.add_argument("--demo", action="store_true")
    parser.add_argument("--now", type=stamp, help="Fixed UTC timestamp for --demo")
    args = parser.parse_args()
    if args.now is not None and not args.demo:
        parser.error("--now requires --demo")
    with closing(open_state(args.state)) as db:
        if args.command == "refresh":
            update(db, args.demo, args.retrain, args.now)
        render(db, args.out)


if __name__ == "__main__":
    main()
