import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from carbon.feed import DAY, HOUR, SLOT, parse_feed, stamp
from carbon.model import History, batch, examples
from carbon.pipeline import get_setting, open_state, render, update


class FeedTests(unittest.TestCase):
    def test_parser_uses_only_published_actuals(self):
        feed = {"data": [
            {"from": "2026-11-26T00:00Z", "to": "2026-11-26T00:30Z", "intensity": {"forecast": 147, "actual": 167}},
            {"from": "2026-11-26T00:30Z", "to": "2026-11-26T01:00Z", "intensity": {"forecast": 163, "actual": None}},
        ]}
        self.assertEqual(parse_feed(feed), {stamp("2026-11-26T00:00Z"): 167})
        feed["data"][0]["to"] = "2026-11-26T01:00Z"
        with self.assertRaisesRegex(ValueError, "Unexpected NESO interval"):
            parse_feed(feed)

    def test_future_readings_and_revisions_cannot_enter_features(self):
        issue = stamp("2026-11-26T12:17Z")
        target = issue // SLOT * SLOT - SLOT
        history = History({
            target: [(issue - 30, 120), (issue + 1, 999)],
            target + SLOT: [(issue + 30, 800)],
        })
        targets, features, baseline = batch(history, issue)
        self.assertEqual(len(targets), 48)
        self.assertEqual(targets[0], stamp("2026-11-26T12:30Z"))
        self.assertTrue(all(value == 120 for value in features[:, 5]))
        self.assertEqual(baseline[0], 120)

    def test_training_examples_respect_label_cutoff(self):
        issue = stamp("2026-11-26T12:17Z")
        target = stamp("2026-11-26T12:30Z")
        history = History({
            target - 7 * DAY: [(issue - DAY, 120)],
            target: [(target + SLOT + HOUR, 145)],
        })
        self.assertEqual(len(examples(history, issue, issue + 1, target + SLOT)[1]), 0)
        self.assertEqual(examples(history, issue, issue + 1, target + SLOT + HOUR)[1].tolist(), [145])


class PipelineTests(unittest.TestCase):
    def test_end_to_end_refresh_scores_forecast_and_preserves_previous_issue(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            issue = stamp("2026-11-26T06:17Z")
            with closing(open_state(root / "state.db")) as db:
                update(db, demo=True, retrain=False, as_of=issue)
                self.assertTrue(get_setting(db, "training")["promoted"])
                # A retrigger in the same cycle leaves the existing issue alone.
                update(db, demo=True, retrain=True, as_of=issue + 60)
                self.assertEqual(get_setting(db, "training")["evaluated_at"], issue)
                self.assertEqual(db.execute("SELECT count(*) FROM issues").fetchone()[0], 1)
                update(db, demo=True, retrain=False, as_of=issue + 6 * HOUR)
                render(db, root / "site")
                report = json.loads((root / "site/forecast.json").read_text(encoding="utf-8"))
                self.assertTrue(report["demo"])
                self.assertEqual(report["missing_slots"], 0)
                self.assertEqual(sum(point["forecast"] is not None for point in report["series"]), 48)
                self.assertGreater(report["metrics"]["count"], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM forecasts WHERE issued = ?", (issue,)).fetchone()[0], 48)

    def test_failed_fetch_keeps_existing_state(self):
        with tempfile.TemporaryDirectory() as temp:
            with closing(open_state(Path(temp) / "state.db")) as db:
                with patch("carbon.pipeline.fetch_actuals", return_value={}):
                    with self.assertRaises(ValueError):
                        update(db, demo=False, retrain=False, as_of=stamp("2026-11-26T06:17Z"))
                self.assertIsNone(get_setting(db, "last_refresh"))
                self.assertEqual(db.execute("SELECT count(*) FROM observations").fetchone()[0], 0)
