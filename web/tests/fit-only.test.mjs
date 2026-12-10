import assert from "node:assert/strict";
import { test } from "node:test";
import { coverageDetails, coverageMessage, coverageRefused, coordinateFreeMessage, endpointMessage, gapCells, osmStatusMessage, openSubmittedResult, returnToUpload, finishResultNavigation } from "../dist/assets/fit-only.mjs";

test("full GPX reconstruction explains the assumption and preserved telemetry", () => {
  const report = { mode: "fit_with_course", outcome: "repaired", coordinate_free_reconstruction: {
    status: "applied", recorded_distance_m: 11481.08, course_distance_m: 12343.88,
    distance_ratio_error: 0.0751496586, message: "SECRET <script>untrusted()</script>",
  } };
  const message = coordinateFreeMessage(report);
  assert.match(message, /В исходном FIT не было координат/);
  assert.match(message, /всей записи восстановлены по GPX/);
  assert.match(message, /от первой до последней точки/);
  assert.match(message, /накопленной дистанции FIT/);
  assert.match(message, /11,48 км/);
  assert.match(message, /12,34 км/);
  assert.match(message, /7,51%/);
  assert.match(message, /высота и показания датчиков сохранены/);
  assert.match(message, /путь и направление прохождения не подтверждены/);
  assert.doesNotMatch(message, /SECRET|<script>/);
  for (const status of ["planned", "skipped", undefined]) {
    assert.equal(coordinateFreeMessage({ ...report, coordinate_free_reconstruction: {
      ...report.coordinate_free_reconstruction, status,
    } }), "");
  }
  assert.equal(coordinateFreeMessage({ ...report, outcome: "unresolved" }), "");
  assert.equal(coordinateFreeMessage({ ...report, mode: "fit_only" }), "");
  assert.equal(coordinateFreeMessage({ outcome: "repaired" }), "");
  const noDistances = coordinateFreeMessage({ ...report, coordinate_free_reconstruction: { status: "applied" } });
  assert.match(noDistances, /всей записи восстановлены по GPX/);
  assert.doesNotMatch(noDistances, /NaN|undefined|км|%/);
  assert.deepEqual(gapCells({ number: 1, kind: "whole_activity", provider: "gpx", action: "applied", filled_points: 100 }), [
    "1", "Вся запись", "—", "Восстановлен по GPX", "100", "Полное восстановление по GPX; фактический путь не подтверждён",
  ]);
});

const uid = "a".repeat(43);
const refusal = status => ({ mode: "fit_only", observed_gps_coverage: {
  status, observed_gps_coverage_percent: status === "unavailable" ? null : 50.999,
  minimum_observed_gps_coverage_percent: 51, reason: "invalid_record_timestamps",
} });
function browser() {
  const b = { url: "/fix", reloads: 0 };
  b.history = { state: null, pushState(state, _, url) { this.state = state; b.url = url; }, replaceState(state, _, url) { this.state = state; if (url) b.url = url; } };
  b.location = { reload() { b.reloads++; } };
  return b;
}

test("refusal returns only its initiating navigation and retains message across reload", () => {
  for (const status of ["below_threshold", "unavailable"]) {
    const b = browser(); openSubmittedResult(uid, b);
    assert.equal(returnToUpload(refusal(status), uid, b), true);
    assert.equal(b.url, "/fix"); assert.equal(b.reloads, 2);
    assert.match(coverageMessage(b.history.state.warpbusterCoverageRefusal), /Выбери FIT повторно и добавь GPX/);
    assert.equal(JSON.stringify(b.history.state).includes(uid), false);
    assert.equal(returnToUpload(refusal(status), uid, b), false);
  }
});

test("separate visit, another job, old report, and partial success never redirect", () => {
  const b = browser();
  assert.equal(returnToUpload(refusal("below_threshold"), uid, b), false);
  openSubmittedResult(uid, b);
  assert.equal(returnToUpload(refusal("below_threshold"), "b".repeat(43), b), false);
  assert.equal(returnToUpload({ outcome: "unresolved" }, uid, b), false);
  assert.equal(returnToUpload({ mode: "fit_only", partial: true, outcome: "repaired", observed_gps_coverage: { status: "passed" } }, uid, b), false);
  finishResultNavigation(uid, b);
  assert.equal(b.history.state, null);
});

test("gate decision comes from Core, never rounded UI percentages", () => {
  assert.equal(coverageRefused(refusal("below_threshold")), true);
  assert.equal(coverageRefused({ ...refusal("below_threshold"), mode: "fit_with_course" }), false);
  assert.match(coverageDetails({ status: "not_applicable" }), /не применяется/);
  assert.match(coverageDetails(), /недоступны/);
  assert.doesNotMatch(coverageMessage(refusal("unavailable").observed_gps_coverage), /0%/);
  assert.match(coverageMessage(refusal("unavailable").observed_gps_coverage), /Временные метки/);
  assert.doesNotMatch(coverageMessage({ status: "unavailable", reason: "SECRET" }), /SECRET/);
});

test("endpoint and gap text distinguishes partial repairs and missing ends", () => {
  const report = { mode: "fit_only", gaps: [{ kind: "prefix", action: "unresolved" }, { kind: "internal", action: "applied" }, { kind: "suffix", action: "unresolved" }] };
  assert.match(endpointMessage(report), /Начало и конец/);
  assert.equal(endpointMessage({ ...report, mode: "fit_with_course" }), "");
  assert.equal(endpointMessage({ mode: "fit_only", gaps: [{ kind: "internal", action: "unresolved" }] }), "");
  assert.deepEqual(gapCells({ number: 2, kind: "internal", provider: "osm", action: "applied", filled_points: 51 }), ["2", "Внутренний участок", "—", "Восстановлен по OSM", "51", "Вариант прошёл проверки"]);
  assert.doesNotMatch(gapCells({ reasons: ["SECRET"], action: "unresolved" }).join(" "), /SECRET/);
});

test("gap rows show elapsed time and explain a missing GPS anchor", () => {
  assert.deepEqual(gapCells({
    number: 5, kind: "internal", action: "unresolved", unresolved_points: 3407,
    elapsed_range_seconds: [4052, 7458], reasons: ["no_trusted_local_anchor"],
  }), ["5", "Внутренний участок", "1:07:32–2:04:18", "Не восстановлен", "3407", "Не хватает надёжных GPS-опор"]);
  assert.equal(gapCells({ elapsed_range_seconds: [0, 0] })[2], "0:00");
  assert.equal(gapCells({ elapsed_range_seconds: null })[2], "—");
  assert.match(gapCells({ reasons: ["local_course_match_not_found"] }).at(-1), /привязать.*GPX/);
});

test("OSM status explains an unresolved track with no eligible gaps", () => {
  const report = { osm: { status: "not_needed", eligible_gaps: 0 }, summary: { unresolved_gaps: 5 } };
  assert.match(osmStatusMessage(report), /поиск не запущен.*GPS-опор/);
  assert.equal(osmStatusMessage({ ...report, ...refusal("below_threshold") }), "OSM-поиск не запущен");
  assert.equal(osmStatusMessage({ ...report, summary: { unresolved_gaps: 0 } }), "OSM не потребовался");
  assert.equal(osmStatusMessage({ ...report, osm: { status: "disabled" } }), "OSM отключён оператором");
});

test("GPX reports disclose endpoint assumptions and replacements across gaps", () => {
  const report = { mode: "fit_with_course", course_endpoint_assumptions: { finish_unreachable: false } };
  assert.match(endpointMessage(report), /границы GPX стартом и финишем/);
  assert.doesNotMatch(endpointMessage(report), /не использован/);
  assert.match(endpointMessage({ ...report, course_endpoint_assumptions: { finish_unreachable: true } }), /финиш недостижим.*не использован/);
  assert.match(gapCells({ action: "applied", reasons: ["course_gap_fallback"], course_replacement_points: 4 }).at(-1), /Заменено недостижимых GPS-точек — 4/);
});
