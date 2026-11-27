# Grid carbon forecast

A batch forecasting pipeline for Great Britain's national electricity carbon intensity. It fetches NESO actuals, predicts the next 48 complete half-hour intervals, scores earlier forecasts as actuals arrive, and publishes a static dashboard. Each forecast is retained with its issue time, target interval and model version.

## Run locally

Use Python 3.11. From this directory in PowerShell:

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
$env:OMP_NUM_THREADS = '2'
.\.venv\Scripts\python -m unittest discover -s tests
.\.venv\Scripts\python -m carbon.pipeline refresh
.\.venv\Scripts\python -m http.server 8000 --directory dist
```

Open [the local dashboard](http://localhost:8000/). The first live refresh backfills 98 days, evaluates the initial model and generates 48 predictions. Subsequent refreshes fetch a rolling window to catch late readings and revisions. Commands use `.state/state.db` and `dist/` by default. To rebuild the dashboard from existing state, run `python -m carbon.pipeline build`.

To exercise scoring without waiting for live labels, run two synthetic refreshes with separate state and output:

```powershell
.\.venv\Scripts\python -m carbon.pipeline refresh --demo --now 2026-11-26T06:17:00Z --state .state/demo.db --out dist/demo
.\.venv\Scripts\python -m carbon.pipeline refresh --demo --now 2026-11-26T12:17:00Z --state .state/demo.db --out dist/demo
.\.venv\Scripts\python -m http.server 8000 --directory dist/demo
```

## Deploy to GitHub Pages

1. Push this project's **contents**, including `.github/`, to the `main` branch of a public GitHub repository. Use the project directory as the repository root.
2. In **Settings → Pages**, set **Source** to **GitHub Actions**.
3. In **Actions → Forecast and publish**, choose **Run workflow** with **refresh**. The deployment job displays the Pages URL. If the initial push ran before Pages was enabled, this manual run completes deployment.
4. Confirm the `carbon-state` branch contains `state.db` and the dashboard shows an issue time and 48 forecast intervals. Live error appears after a later refresh observes actuals for a previous issue.

The workflow needs repository policy to permit its `contents: write` job token to create and update `carbon-state` and its Pages job to publish from `main`. The state branch holds the active model and rolling history. Only the generated dashboard and forecast/metrics JSON go to Pages. Keep the state branch writable by trusted maintainers and the workflow because the Python model is deserialized from this branch.

| Trigger | Behavior |
| --- | --- |
| Pull request | Test the parser, issue-time feature cutoffs, model fitting, scoring, and dashboard generation. |
| Push to `main` | Run checks and publish from existing state, or bootstrap if this is the first deployment. |
| Four times daily at :17 UTC | Validate fresh readings, issue a forecast, persist state and publish. A repeat in the same six-hour cycle preserves that cycle's forecast. |
| Sunday at 07:37 UTC | Refresh and evaluate a candidate model against the baseline and incumbent. |
| Manual | Refresh, retrain, or publish again from persisted state. |

A data validation failure stops publishing and leaves the previous dashboard available. A deployment failure after state is written can be retried with the **publish** operation. Enable GitHub Actions failure notifications. The dashboard displays source freshness, missing slots, the number of predictions scored, and seven-day mean absolute error (MAE) for the forecast and baseline. Scheduled Actions can be delayed or disabled on inactive public repositories.

## Model and evaluation

- **Features.** Target half-hour and weekday encoded cyclically, lead time, recent actuals and trailing means, and the value for the same half-hour one week earlier. UTC is used throughout.
- **Feature selection.** Compare four feature sets across three chronological, seven-day validation folds. Fit a scikit-learn histogram gradient-boosted regressor to one row per issue and target interval. Training labels must be available at the fitting cutoff.
- **Promotion.** Compare the selected candidate with a same-slot-last-week baseline and any incumbent on a separate recent holdout. The incumbent's fitting cutoff precedes the holdout. Retraining waits for at least three days of new observations after a promotion. Refit the winner on available data. If a first candidate fails the gate, publish the baseline. The baseline uses the latest available actual when the week-ago value is missing.
- **Availability.** Historical bootstrap assumes data was available one hour after interval end, capped at the actual ingestion time. The live pipeline records ingestion times and versions revisions. Historical evaluation therefore approximates point-in-time availability. Live scores use forecasts stored at issue time and the latest observed actual.
- **Retention.** The current database keeps up to 120 days of actuals and 35 days of forecasts. Git retains previous state commits.

Data from the [NESO Carbon Intensity API](https://api.carbonintensity.org.uk/), licensed under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). The pipeline transforms the source data and produces its own forecasts. See [GitHub Pages workflow setup](https://docs.github.com/en/pages/getting-started-with-github-pages/using-custom-workflows-with-github-pages) and [GitHub Actions schedule limits](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule).
