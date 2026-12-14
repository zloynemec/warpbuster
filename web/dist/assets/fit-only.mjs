// Shared public-report presentation and navigation. No activity data in URLs.
import { formatDuration } from "./run-summary.mjs";

const number = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 2 });
const percent = value => Number.isFinite(value) ? `${number.format(value)}%` : "—";
export const coverageReasons = {
  invalid_record_timestamps: "Временные метки записи не позволяют выполнить расчёт.",
  unresolved_timer_state: "Не удалось однозначно определить паузы записи.",
  no_active_time: "В записи не найдено активного времени.",
};

export function coverageRefused(report) {
  return report.mode === "fit_only" && ["below_threshold", "unavailable"].includes(report.observed_gps_coverage?.status);
}

export function coverageMessage(coverage) {
  if (coverage?.status === "below_threshold") {
    return `Для восстановления без GPX недостаточно сохранившихся GPS-данных: ${percent(coverage.observed_gps_coverage_percent)} активного времени при минимуме ${percent(coverage.minimum_observed_gps_coverage_percent)}. Выбери FIT повторно и добавь GPX маршрута.`;
  }
  if (coverage?.status === "unavailable") {
    return `Не удалось определить покрытие GPS по времени записи. ${coverageReasons[coverage.reason] || ""} Восстановление без GPX не запущено. Выбери FIT повторно и добавь GPX маршрута.`.replace(/ +/g, " ");
  }
  return "";
}

export function coverageDetails(coverage) {
  if (!coverage) return "Для этого отчёта сведения о GPS-покрытии недоступны.";
  if (coverage.status === "not_applicable") return "С GPX порог GPS-покрытия не применяется.";
  return `Исходное GPS-покрытие: ${percent(coverage.observed_gps_coverage_percent)}. Минимум: ${percent(coverage.minimum_observed_gps_coverage_percent)}. Активное время: ${formatDuration(coverage.active_duration_seconds)}. С GPS: ${formatDuration(coverage.observed_gps_duration_seconds)}.`;
}

export function openSubmittedResult(uid, browser = window) {
  if (!/^[A-Za-z0-9_-]{43}$/.test(uid)) throw new Error("Сервер вернул некорректный результат.");
  // The marker belongs to this navigation entry, not to every visit by the owner.
  browser.history.pushState({ warpbusterUpload: uid }, "", `/res/${uid}`);
  browser.location.reload();
}

export function returnToUpload(report, uid, browser = window) {
  if (!coverageRefused(report) || browser.history.state?.warpbusterUpload !== uid) return false;
  const gate = report.observed_gps_coverage;
  browser.history.replaceState({ warpbusterCoverageRefusal: {
    status: gate.status, reason: gate.reason,
    observed_gps_coverage_percent: gate.observed_gps_coverage_percent,
    minimum_observed_gps_coverage_percent: gate.minimum_observed_gps_coverage_percent,
  } }, "", "/fix");
  browser.location.reload();
  return true;
}

export function finishResultNavigation(uid, browser = window) {
  if (browser.history.state?.warpbusterUpload === uid) browser.history.replaceState(null, "");
}

export function endpointMessage(report) {
  if (report.mode === "fit_with_course" && report.course_endpoint_assumptions) {
    return "При восстановлении считаем границы GPX стартом и финишем активности. Финиш используем, если до него можно добраться за записанное время."
      + (report.course_endpoint_assumptions.finish_unreachable ? " В этой записи финиш недостижим за оставшееся время и не использован." : "");
  }
  if (report.mode !== "fit_only") return "";
  const kinds = new Set((report.gaps || []).filter(gap => gap.action !== "applied").map(gap => gap.kind));
  const prefix = kinds.has("prefix"), suffix = kinds.has("suffix");
  if (prefix && suffix) return "Начало и конец записи остались без координат: для их восстановления не хватает данных.";
  if (prefix) return "Начало записи осталось без координат: для его восстановления не хватает данных.";
  if (suffix) return "Конец записи остался без координат: для его восстановления не хватает данных.";
  return "";
}

export function coordinateFreeMessage(report) {
  const reconstruction = report.coordinate_free_reconstruction;
  if (report.mode !== "fit_with_course" || report.outcome !== "repaired" || reconstruction?.status !== "applied") return "";
  const distances = [reconstruction.recorded_distance_m, reconstruction.course_distance_m, reconstruction.distance_ratio_error].every(Number.isFinite)
    ? ` Дистанция FIT: ${number.format(reconstruction.recorded_distance_m / 1000)} км; GPX: ${number.format(reconstruction.course_distance_m / 1000)} км; расхождение: ${percent(reconstruction.distance_ratio_error * 100)}.`
    : "";
  if (reconstruction.distance_source === "gpx") {
    const progress = {
      recorded_distance: "по накопленной дистанции FIT",
      recorded_speed: "по записанной скорости FIT",
      timestamps: "по активному времени",
    }[reconstruction.allocation_method];
    return "Координаты всей записи восстановлены по GPX от первой до последней точки. Положение во времени оценено "
      + progress + ". Итоговая дистанция рассчитана по GPX." + distances;
  }
  return "В исходном FIT не было координат. Координаты всей записи восстановлены по GPX от первой до последней точки в порядке их записи. Положение в каждый момент рассчитано по накопленной дистанции FIT."
    + distances + " Временные метки, записанные дистанция и скорость, высота и показания датчиков сохранены. Это предполагаемый маршрут: фактический путь и направление прохождения не подтверждены.";
}

export function resultMessage(report) {
  if (coverageRefused(report)) return ["Восстановление без GPX не запущено.", "Недостаточно пригодных исходных GPS-данных. Исходный FIT не изменён, исправленный файл не создавался."];
  if (report.outcome === "repaired") return [
    report.partial ? "Трек восстановлен частично." : "Трек обработан.",
    coordinateFreeMessage(report) || (report.partial
      ? "Проверенные изменения сохранены в исправленном FIT. Остальные участки остались невосстановленными. Исходный файл не изменён."
      : "Повреждённые участки восстановлены по доступным GPX и OSM данным. Временные метки и показания датчиков сохранены."),
  ];
  if (report.outcome === "unchanged") return ["Без изменений.", "Ядро не выбрало изменений для записи. Исправленный FIT не создавался."];
  if (report.osm?.status === "unavailable") return ["Восстановление не выполнено: ошибка OSM.", osmFailureMessage(report) + " Исправленный FIT не создавался."];
  return ["Нужно больше уверенности.", "Безопасного варианта исправления не найдено. Исходный FIT не изменён, исправленный файл не создавался. На карте показан исходный трек."];
}

export function osmStatusMessage(report) {
  const osm = report.osm;
  if (osm?.status === "not_needed" && osm.eligible_gaps === 0 && report.summary?.unresolved_gaps > 0) {
    return coverageRefused(report)
      ? "OSM-поиск не запущен"
      : "OSM-поиск не запущен из-за отсутствия подходящих GPS-опор";
  }
  return {
    not_needed: "OSM не потребовался",
    disabled: "OSM отключён оператором",
    complete: "OSM-проверка завершена",
    partial: "OSM-проверка завершена частично",
    unavailable: "Сбой при обработке OSM",
  }[osm?.status] || "";
}

export function osmFailureMessage(report) {
  if (report.osm?.status !== "unavailable") return "";
  const stages = {
    setup: "Не удалось запустить обработку OSM.",
    coverage: "Не удалось подготовить область OSM для восстановления.",
    acquisition: "Не удалось получить данные OSM для восстановления.",
    prepare: "Не удалось подготовить карту OSM для поиска маршрута.",
    routing: "Не удалось выполнить поиск маршрута по OSM.",
  };
  return (stages[report.osm.stage] || "При обработке OSM произошёл технический сбой.") + (report.outcome === "repaired"
    ? " Проверенные изменения сохранены в исправленном FIT. Остальные участки не восстановлены."
    : " Изменения не записаны. На карте показан исходный трек.");
}

export function altitudeMessage(report) {
  const altitude = report.altitude_completion;
  if (!altitude || ["disabled", "not_needed"].includes(altitude.status)) return "";
  return altitude.status === "applied"
    ? `Из DEM заполнена только отсутствующая высота: ${altitude.completed_records} записей. Существующая высота FIT сохранена.`
    : "Отсутствующая высота не дополнена. Имеющиеся значения высоты FIT сохранены.";
}

const gapKinds = { internal: "Внутренний участок", prefix: "Начало записи", suffix: "Конец записи", whole_activity: "Вся запись" };
const gapReasons = {
  no_course: "Нет подходящего пути для восстановления",
  insufficient_observed_gps_coverage: "Недостаточно исходных GPS-данных",
  observed_gps_coverage_unavailable: "Покрытие GPS не определено",
  missing_start_hint: "Недостаточно данных для начала записи",
  missing_finish_hint: "Недостаточно данных для конца записи",
  no_trusted_local_anchor: "Не хватает надёжных GPS-опор",
  local_course_match_not_found: "Не удалось привязать участок к GPX",
  local_course_match_ambiguous: "Найдено несколько подходящих участков GPX",
  timing_unusable: "Временные метки участка не позволяют восстановить координаты",
  course_traversal_implausible: "Участок GPX нельзя пройти за записанное время",
  active_time_traversal_implausible: "Для прохождения участка GPX не хватает активного времени",
};
export function gapCells(gap) {
  const applied = gap.action === "applied";
  const provider = { gpx: "GPX", osm: "OSM" }[gap.provider];
  const reasons = [...new Set((gap.reasons || []).map(reason => gapReasons[reason]).filter(Boolean))];
  const [start, end] = gap.elapsed_range_seconds ?? [];
  const elapsed = Number.isFinite(start) && Number.isFinite(end) && start >= 0 && end >= start
    ? (start === end ? formatDuration(start) : `${formatDuration(start)}–${formatDuration(end)}`) : "—";
  const replacement = gap.course_replacement_points > 0
    ? ` Заменено недостижимых GPS-точек — ${number.format(gap.course_replacement_points)}.` : "";
  const explanation = gap.reasons?.includes("course_gap_fallback")
    ? `GPX соединил соседние разрывы.${replacement}`
    : gap.kind === "whole_activity" && gap.provider === "gpx"
      ? "Полное восстановление по GPX; фактический путь не подтверждён"
      : gap.estimated ? "Распределение по времени" : "Вариант прошёл проверки";
  return [String(gap.number), gapKinds[gap.kind] || "Участок", elapsed, applied ? `Восстановлен${provider ? ` по ${provider}` : ""}` : "Не восстановлен",
    String(applied ? gap.filled_points ?? "—" : gap.unresolved_points ?? "—"),
    applied ? explanation : reasons.join(". ") || "Недостаточно данных или уверенности"];
}
