import io
import math
from datetime import datetime, timezone
from statistics import fmean

import joblib
import numpy as np
from sklearn.ensemble import HistGradientBoostingRegressor

from .feed import CYCLE, DAY, HOUR, SLOT, first_target, floor_slot


HORIZONS = 48
ISSUE_OFFSET = 17 * 60
BASELINE = "same-slot-last-week"
GROUPS = {
    "calendar": slice(0, 5),
    "recent": slice(5, 10),
    "weekly": slice(10, 11),
}
FEATURE_SETS = (
    ("calendar",),
    ("calendar", "recent"),
    ("calendar", "weekly"),
    ("calendar", "recent", "weekly"),
)


class History:
    def __init__(self, versions):
        self.versions = versions

    def actual(self, slot, as_of):
        for available_at, value in reversed(self.versions.get(slot, ())):
            if available_at <= as_of:
                return value
        return None

    def recent(self, issue):
        latest_completed = floor_slot(issue) - SLOT
        values = [self.actual(latest_completed - i * SLOT, issue) for i in range(48)]
        latest = next((value for value in values if value is not None), None)
        mean_3h = [value for value in values[:6] if value is not None]
        mean_24h = [value for value in values if value is not None]
        return [
            latest,
            values[3],
            values[11],
            fmean(mean_3h) if len(mean_3h) >= 3 else None,
            fmean(mean_24h) if len(mean_24h) >= 24 else None,
        ]


def batch(history, issue):
    targets = [first_target(issue) + offset * SLOT for offset in range(HORIZONS)]
    recent = history.recent(issue)
    rows, baseline = [], []
    for target in targets:
        date = datetime.fromtimestamp(target, timezone.utc)
        day_phase = math.tau * (date.hour + date.minute / 60) / 24
        week_phase = math.tau * date.weekday() / 7
        weekly = history.actual(target - 7 * DAY, issue)
        rows.append([
            (target + SLOT - issue) / HOUR,
            math.sin(day_phase), math.cos(day_phase),
            math.sin(week_phase), math.cos(week_phase),
            *recent, weekly,
        ])
        baseline.append(weekly if weekly is not None else recent[0])
    return targets, np.asarray(rows, dtype=float), baseline


def select(features, groups):
    return np.column_stack([features[:, GROUPS[group]] for group in groups])


def examples(history, start, stop, labels_as_of):
    first_issue = ((start - ISSUE_OFFSET + CYCLE - 1) // CYCLE) * CYCLE + ISSUE_OFFSET
    features, actuals, baselines, horizons = [], [], [], []
    for issue in range(first_issue, stop, CYCLE):
        targets, rows, baseline = batch(history, issue)
        for offset, target in enumerate(targets):
            label = history.actual(target, labels_as_of)
            if label is None or baseline[offset] is None:
                continue
            features.append(rows[offset])
            actuals.append(label)
            baselines.append(baseline[offset])
            horizons.append(offset + 1)
    return (
        np.asarray(features).reshape(-1, 11),
        np.asarray(actuals),
        np.asarray(baselines),
        np.asarray(horizons),
    )


def fit(data, groups):
    features, actuals, _, _ = data
    if len(actuals) < 1000:
        raise ValueError("Too few available readings to fit the model")
    model = HistGradientBoostingRegressor(
        loss="absolute_error", max_iter=100, max_leaf_nodes=15,
        early_stopping=False, random_state=7,
    )
    return model.fit(select(features, groups), actuals)


def score(predictions, actuals, horizons):
    errors = np.abs(predictions - actuals)
    return {
        "mae": round(float(errors.mean()), 4),
        "by_horizon": {
            "first_6h": round(float(errors[horizons <= 12].mean()), 4),
            "next_18h": round(float(errors[horizons > 12].mean()), 4),
        },
        "count": len(errors),
    }


def predict(model, features, groups):
    return np.maximum(0, model.predict(select(features, groups)))


def train(history, now, incumbent):
    # An incumbent must never be assessed on observations it was trained with.
    incumbent_cutoff = incumbent[0]["trained_at"] if incumbent else 0
    holdout_start = max(now - 7 * DAY, incumbent_cutoff)
    start = now - 90 * DAY
    holdout = examples(history, holdout_start, now, now)
    if len(holdout[1]) < 400:
        raise ValueError("Too few labeled forecasts in the promotion window")

    fold_errors = {groups: [] for groups in FEATURE_SETS}
    for days_before in (21, 14, 7):
        cutoff = holdout_start - days_before * DAY
        training = examples(history, start, cutoff, cutoff)
        validation = examples(history, cutoff, cutoff + 7 * DAY, cutoff + 7 * DAY)
        features, actuals, _, _ = validation
        if len(actuals) < 700:
            raise ValueError("Too few labeled forecasts in a feature selection fold")
        for groups in FEATURE_SETS:
            model = fit(training, groups)
            errors = np.abs(predict(model, features, groups) - actuals)
            fold_errors[groups].append(float(errors.mean()))

    best = min(FEATURE_SETS, key=lambda groups: fmean(fold_errors[groups]))
    candidate = fit(examples(history, start, holdout_start, holdout_start), best)
    features, actuals, baseline, horizons = holdout
    candidate_score = score(predict(candidate, features, best), actuals, horizons)
    baseline_score = score(baseline, actuals, horizons)
    incumbent_score = None
    if incumbent:
        incumbent_score = score(predict(incumbent[1], features, incumbent[0]["groups"]), actuals, horizons)
    threshold = min(baseline_score["mae"], incumbent_score["mae"] if incumbent_score else math.inf)
    promoted = candidate_score["mae"] < threshold
    report = {
        "evaluated_at": now,
        "holdout_start": holdout_start,
        "feature_sets": [
            {"groups": groups, "fold_mae": [round(error, 4) for error in errors]}
            for groups, errors in fold_errors.items()
        ],
        "selected_groups": best,
        "candidate": candidate_score,
        "baseline": baseline_score,
        "incumbent": incumbent_score,
        "promoted": promoted,
    }
    if not promoted:
        return report, None
    final_model = fit(examples(history, start, now, now), best)
    metadata = {"version": f"hgb-{now}", "trained_at": now, "groups": best}
    blob = io.BytesIO()
    joblib.dump(final_model, blob, compress=3)
    return report, (metadata, blob.getvalue())
