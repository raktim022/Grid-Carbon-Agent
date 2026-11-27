"use strict";

const element = (id) => document.getElementById(id);
const date = new Intl.DateTimeFormat("en-GB", {
  month: "short", day: "numeric", hour: "2-digit", minute: "2-digit",
  hourCycle: "h23", timeZone: "UTC",
});
const time = (value) => date.format(new Date(value));
const number = (value) => value === null ? "—" : value.toFixed(2);
const seriesKeys = [
  { key: "actual", label: "Actual", dash: [], width: 2.3 },
  { key: "forecast", label: "Forecast", dash: [6, 4], width: 2.6 },
  { key: "baseline", label: "Baseline", dash: [2, 4], width: 1.8 },
];

function tableRow(body, values) {
  const row = body.insertRow();
  values.forEach((value) => { row.insertCell().textContent = value; });
}

function showStatus(data) {
  const status = element("status");
  const timestamp = Math.min(Date.parse(data.latest_actual_end), Date.parse(data.last_refresh));
  const stale = Date.now() - timestamp > data.stale_after_hours * 3600000;
  status.textContent = data.demo ? "Synthetic demo" : stale ? "Data is stale" : "Feed is current";
  status.dataset.kind = data.demo || stale ? "warning" : "ok";
}

function showDashboard(data) {
  showStatus(data);
  setInterval(() => showStatus(data), 60_000);
  element("latest-actual").textContent = time(data.latest_actual_end) + " UTC";
  element("refresh").textContent = time(data.last_refresh) + " UTC";
  element("missing").textContent = data.missing_slots + " / 48";
  element("issued").textContent = "Issued " + time(data.issued) + " UTC · " + data.model;
  for (const point of data.series.filter((point) => point.forecast !== null)) {
    tableRow(element("intervals"), [time(point.time), number(point.actual), number(point.forecast), number(point.baseline)]);
  }
  for (const [label, scores] of [
    ["All intervals", data.metrics], ["First 6 hours", data.metrics.first_6h], ["Next 18 hours", data.metrics.next_18h],
  ]) {
    tableRow(element("performance"), [label, number(scores.forecast_mae), number(scores.baseline_mae), scores.count]);
  }
  const training = data.training;
  const outcome = training.promoted ? "Candidate promoted" : "Candidate held back";
  element("evaluation").textContent = outcome + " · Backtest MAE " + number(training.candidate.mae)
    + " vs " + number(training.baseline.mae) + " baseline · " + time(training.evaluated_at * 1000) + " UTC";
  setupChart(data.series);
}

function setupChart(points) {
  const canvas = element("chart");
  const ctx = canvas.getContext("2d");
  const colors = getComputedStyle(document.documentElement);
  const toggle = element("show-baseline");
  const tooltip = element("tooltip");
  let bounds;

  function draw() {
    const {width, height} = canvas.getBoundingClientRect();
    const scale = devicePixelRatio || 1;
    canvas.width = Math.round(width * scale);
    canvas.height = Math.round(height * scale);
    ctx.setTransform(scale, 0, 0, scale, 0, 0);
    const lines = toggle.checked ? seriesKeys : seriesKeys.slice(0, 2);
    const values = points.flatMap((point) => lines.map(({ key }) => point[key]).filter(Number.isFinite));
    const tick = Math.max(10, Math.ceil((Math.max(...values) - Math.min(...values)) / 50) * 10);
    const low = Math.max(0, Math.floor(Math.min(...values) / tick) * tick);
    const high = Math.max(low + tick, Math.ceil(Math.max(...values) / tick) * tick);
    const left = 41, right = width - 10, top = 11, bottom = height - 28;
    const x = (index) => left + index / (points.length - 1) * (right - left);
    const y = (value) => bottom - (value - low) / (high - low) * (bottom - top);
    bounds = { left, right, x, lines };
    ctx.font = "11px system-ui";
    ctx.textBaseline = "middle";
    ctx.fillStyle = colors.getPropertyValue("--muted");
    ctx.strokeStyle = colors.getPropertyValue("--line");
    for (let value = low; value <= high; value += tick) {
      ctx.fillText(value, 3, y(value));
      ctx.beginPath();
      ctx.moveTo(left, y(value));
      ctx.lineTo(right, y(value));
      ctx.stroke();
    }
    const divider = points.findIndex((point) => point.forecast !== null);
    ctx.fillStyle = "#eef6f1";
    ctx.fillRect(x(divider), top, right - x(divider), bottom - top);
    ctx.fillStyle = colors.getPropertyValue("--muted");
    ctx.textAlign = "center";
    const labels = width < 520 ? 3 : 6;
    for (let index = 0; index < labels; index++) {
      const point = Math.round(index * (points.length - 1) / (labels - 1));
      const position = Math.min(width - 42, Math.max(41, x(point)));
      ctx.fillText(time(points[point].time), position, height - 10);
    }
    for (const { key, dash, width: lineWidth } of lines) {
      ctx.strokeStyle = colors.getPropertyValue("--" + key);
      ctx.lineWidth = lineWidth;
      ctx.lineJoin = "round";
      ctx.setLineDash(dash);
      ctx.beginPath();
      let penDown = false;
      points.forEach((point, index) => {
        if (point[key] === null) {
          penDown = false;
          return;
        }
        if (penDown) ctx.lineTo(x(index), y(point[key]));
        else ctx.moveTo(x(index), y(point[key]));
        penDown = true;
      });
      ctx.stroke();
    }
    ctx.setLineDash([]);
  }

  new ResizeObserver(draw).observe(canvas);
  toggle.addEventListener("change", () => {
    element("baseline-legend").hidden = !toggle.checked;
    tooltip.hidden = true;
    draw();
  });
  canvas.addEventListener("pointermove", (event) => {
    if (!bounds) return;
    const {left, right, x, lines} = bounds;
    const index = Math.round((event.offsetX - left) / (right - left) * (points.length - 1));
    const point = points[index];
    if (!point) {
      tooltip.hidden = true;
      return;
    }
    const details = lines.filter(({ key }) => point[key] !== null)
      .map(({ key, label }) => label + ": " + number(point[key]));
    tooltip.textContent = [time(point.time) + " UTC", ...details].join("\n");
    tooltip.hidden = false;
    tooltip.style.left = Math.max(0, Math.min(canvas.clientWidth - tooltip.offsetWidth, x(index) + 8)) + "px";
  });
  canvas.addEventListener("pointerleave", () => { tooltip.hidden = true; });
}

fetch("forecast.json")
  .then((response) => {
    if (!response.ok) throw new Error("Forecast JSON returned HTTP " + response.status);
    return response.json();
  })
  .then(showDashboard)
  .catch((error) => {
    element("status").textContent = "Forecast unavailable";
    element("status").dataset.kind = "error";
    console.error(error);
  });
