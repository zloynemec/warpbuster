"""Isolated Core adapter and allowlisted public projection, never the local HTML payload."""

import argparse
import json
import math
import os
import re
from dataclasses import replace
from pathlib import Path

from warpbuster.pipeline import (
    APPROXIMATE_DECISION_REASONS,
    DEMMode,
    OSMMode,
    PipelineError,
    run_repair,
)
from warpbuster.pipeline.coverage import CoverageStatus
from warpbuster.report.gaps import (
    coordinate_free_reconstruction,
    course_endpoint_assumptions,
    distance_policy,
    gap_audit,
)
from warpbuster.report.repair import coverage_report

from .config import WebConfig
from .diagnostics import exception_diagnostic
from .performance import public_performance

PUBLIC_FIELDS = {
    ("record", "position_lat"),
    ("record", "position_long"),
    ("record", "distance"),
    ("lap", "total_distance"),
    ("lap", "avg_speed"),
    ("lap", "enhanced_avg_speed"),
    ("session", "total_distance"),
    ("session", "avg_speed"),
    ("session", "enhanced_avg_speed"),
}


class ProcessingError(Exception):
    """An intentionally non-sensitive error code."""


def finite(value):
    return value if isinstance(value, int | float) and math.isfinite(value) else None


def _safe_id(value):
    return (
        value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9:_-]{1,128}", value) else None
    )


def track(activity):
    segments = []
    current = []
    continuity = None
    for record in activity.records:
        lat, lon = finite(record.latitude), finite(record.longitude)
        valid = lat is not None and lon is not None and -90 <= lat <= 90 and -180 <= lon <= 180
        if not valid or record.continuity_id != continuity:
            if current:
                segments.append(current)
            current = []
        continuity = record.continuity_id
        if valid:
            current.append([lat, lon])
    if current:
        segments.append(current)
    return segments


def process_job(
    directory: Path,
    record_limit: int,
    *,
    input_directory: Path | None = None,
    config: WebConfig | None = None,
    has_course: bool = True,
):
    # Direct library calls remain offline. The public worker passes its deployment config.
    web_config = config or replace(
        WebConfig.from_environment(),
        osm_mode=OSMMode.DISABLED,
        approximate_osm=False,
        dem_mode=DEMMode.DISABLED,
        dem_snapshot_id=None,
        complete_missing_altitude=False,
    )
    input_directory = input_directory if input_directory is not None else directory
    try:
        run = run_repair(
            input_directory / "original.fit",
            input_directory / "course.gpx" if has_course else None,
            directory / "corrected.fit",
            config=replace(web_config.pipeline_config(), record_limit=record_limit),
        )
    except PipelineError as error:
        raise ProcessingError(error.code) from error
    activity, course, integrity = run.activity, run.course, run.integrity
    plan, selection = run.plan, run.selection
    result, fixed = run.write_result, run.fixed_activity
    osm = run.osm
    osm_duration_seconds = run.osm_duration_seconds
    osm_eligible_gaps = run.osm_eligible_gaps

    # Construct every public field explicitly. Never serialize dataclasses, inspect_report,
    # repair_report, local HTML, exception text, source filenames or preservation objects.
    written_plan = result.plan if result is not None and result.plan is not None else plan
    audit = gap_audit(written_plan, selection)
    recording_start = activity.records[0].timestamp
    public_gaps = []
    for item in audit["gap_inventory"]:
        start_index, end_index = item["start_record_index"], item["end_record_index"]
        start = activity.records[start_index].timestamp
        end = activity.records[end_index].timestamp
        elapsed_range = (
            [(start - recording_start).total_seconds(), (end - recording_start).total_seconds()]
            if recording_start is not None
            and start is not None
            and end is not None
            and recording_start <= start <= end
            else None
        )
        allocation = (item.get("provenance") or {}).get("allocation_method")
        public_gaps.append(
            {
                "number": item["number"],
                "start": start_index,
                "end": end_index,
                "elapsed_range_seconds": elapsed_range,
                "kind": item["kind"],
                "filled_points": item["filled_count"],
                "course_replacement_points": item["course_replacement_count"]
                if item["status"] == "applied"
                else 0,
                "unresolved_points": item["unresolved_count"],
                "provider": item["provider"],
                "action": item["status"],
                "confidence": item["path_confidence"],
                "allocation_method": allocation,
                "estimated": allocation == "timestamps" or "full_gnss_blackout" in item["reasons"],
                "reasons": [str(reason) for reason in item["reasons"]],
            }
        )
    applied_gpx = sum(
        item["action"] == "applied" and item["provider"] == "gpx" for item in public_gaps
    )
    applied_osm = sum(
        item["action"] == "applied" and item["provider"] == "osm" for item in public_gaps
    )
    coverage_refused = run.coverage.status in {
        CoverageStatus.BELOW_THRESHOLD,
        CoverageStatus.UNAVAILABLE,
    }
    report = {
        "schema_version": 5,
        "mode": "fit_with_course" if course is not None else "fit_only",
        "observed_gps_coverage": {
            "status": run.coverage.status.value,
            "minimum_observed_gps_coverage_percent": run.coverage.threshold_percent,
            "observed_gps_coverage_percent": run.coverage.observed_percent,
            "active_duration_seconds": run.coverage.active_duration_seconds,
            "observed_gps_duration_seconds": run.coverage.observed_duration_seconds,
            "reason": run.coverage.reason
            if run.coverage.reason
            in {"invalid_record_timestamps", "unresolved_timer_state", "no_active_time"}
            else None,
        },
        "outcome": "repaired"
        if result
        else (
            "unchanged"
            if plan.status.value == "not_needed" and not coverage_refused
            else "unresolved"
        ),
        "partial": selection.is_partial
        or bool(selection.unresolved_invalidated_indices)
        or any(item["action"] == "unresolved" for item in public_gaps),
        "summary": {
            "record_count": len(activity.records),
            "detected_intervals": len(integrity.corrupted_intervals),
            "applied_intervals": selection.applied_interval_count,
            "skipped_intervals": selection.skipped_interval_count,
            "unresolved_points": audit["coordinate_coverage"]["unresolved"],
            "filled_points": audit["coordinate_coverage"]["filled"],
            "all_unresolved_points": audit["coordinate_coverage"]["unresolved"],
            "applied_gpx_gaps": applied_gpx,
            "applied_osm_gaps": applied_osm,
            "unresolved_gaps": sum(item["action"] == "unresolved" for item in public_gaps),
            "original_distance_m": finite(activity.recorded_distance_m),
            "corrected_distance_m": finite(fixed.recorded_distance_m) if fixed else None,
        },
        "tracks": {
            "original": track(activity),
            "corrected": track(fixed) if fixed else [],
            "course": [
                [[point.latitude, point.longitude] for point in segment.points]
                for segment in (course.segments if course else ())
            ],
        },
        "performance": public_performance(
            fixed if fixed else activity,
            source="corrected" if fixed else "original",
            distance_quality=distance_policy(selection)["quality"],
        ),
        "intervals": [
            {
                "start": decision.interval.start_record_index,
                "end": decision.interval.end_record_index,
                "confidence": decision.confidence.value,
                "action": decision.action.value,
            }
            for decision in selection.decisions
        ],
        "gaps": public_gaps,
        "osm": {
            "status": osm.status,
            "stage": osm.stage,
            "error_code": osm.error_code,
            "duration_seconds": round(osm_duration_seconds, 3),
            "eligible_gaps": osm_eligible_gaps,
            "coverage_cells": osm.metrics.coverage_cells if osm.metrics else None,
            "coverage_area_km2": round(osm.metrics.coverage_area_km2, 3) if osm.metrics else None,
            "coverage_seconds": round(osm.metrics.coverage_seconds, 3) if osm.metrics else None,
            "acquisition_seconds": round(osm.metrics.acquisition_seconds, 3)
            if osm.metrics
            else None,
            "prepare_seconds": round(osm.metrics.prepare_seconds, 3) if osm.metrics else None,
            "routing_seconds": round(osm.metrics.routing_seconds, 3) if osm.metrics else None,
            "snapshot_cache_hit": osm.metrics.snapshot_cache_hit if osm.metrics else None,
            "snapshot_stale": osm.metrics.snapshot_stale if osm.metrics else None,
            "graph_cache_hit": osm.metrics.graph_cache_hit if osm.metrics else None,
            "routing_queries": osm.metrics.routing_queries if osm.metrics else None,
            "candidate_gaps": osm.metrics.candidate_gaps if osm.metrics else None,
            "candidates": osm.metrics.candidates if osm.metrics else None,
        },
        "distance": {
            "quality": audit["distance"]["quality"],
            "uncertain": audit["distance"]["quality"] == "uncertain",
            "reason": audit["distance"]["reason"],
        },
        "fit_diff": None,
    }
    notice = coordinate_free_reconstruction(written_plan, selection)
    if notice is not None:
        report["coordinate_free_reconstruction"] = notice
    assumptions = course_endpoint_assumptions(written_plan)
    if assumptions is not None:
        report["course_endpoint_assumptions"] = {
            "finish_unreachable": assumptions["finish_unreachable"]
        }
    if web_config.complete_missing_altitude:
        report["altitude_completion"] = run.dem.altitude.public_summary()
    if web_config.approximate_osm:
        automatic = json.loads(plan.automatic_osm_json) if plan.automatic_osm_json else {}
        report["approximate_osm"] = {
            "policy_id": _safe_id(automatic.get("policy")),
            "unconfirmed_route_warning": "Approximate route; actual movement is unconfirmed",
            "decisions": [
                {
                    "selected_route_id": _safe_id(details.get("selected_route_id")),
                    "selection_mode": details.get("selection_mode")
                    if details.get("selection_mode")
                    in {"gpx_first", "ranked", "approximate_tie_break", "approximate_low_evidence"}
                    else None,
                    "approximate": details.get("approximate") is True,
                    "attempted_count": evidence.get("attempted_count")
                    if type(evidence.get("attempted_count")) is int
                    else 0,
                    "rejected_count": evidence.get("rejected_count")
                    if type(evidence.get("rejected_count")) is int
                    else 0,
                    "dem_status": evidence.get("dem_status")
                    if evidence.get("dem_status")
                    in {"not_requested", "usable", "uninformative", "unavailable"}
                    else None,
                    "dem_snapshot_id": _safe_id(evidence.get("dem_snapshot_id")),
                    "dem_profile_ids": [
                        value
                        for item in evidence.get("dem_profile_ids", [])
                        if (value := _safe_id(item)) is not None
                    ]
                    if isinstance(evidence.get("dem_profile_ids"), list)
                    else [],
                    "reasons": [
                        reason
                        for reason in evidence.get("reasons", [])
                        if isinstance(reason, str) and reason in APPROXIMATE_DECISION_REASONS
                    ]
                    if isinstance(evidence.get("reasons"), list)
                    else [],
                }
                for details in automatic.get("decisions", [])
                if isinstance(details, dict)
                for evidence in [details.get("approximate_audit") or {}]
                if isinstance(evidence, dict)
            ],
            "dem": {
                "status": run.dem.status,
                "error_code": run.dem.error_code,
                "snapshot_id": _safe_id(run.dem.snapshot_id),
                "duration_seconds": round(run.dem.duration_seconds, 3),
            },
        }
    if result:
        diff = result.diff
        report["fit_diff"] = {
            "changed_records": diff.changed_record_count,
            "changed_fields": diff.changed_field_count,
            "coordinate_fields": result.coordinate_field_change_count,
            "distance_fields": result.distance_field_change_count,
            "summary_fields": result.summary_field_change_count,
            "timestamps_unchanged": diff.timestamps.compared_count
            == diff.timestamps.unchanged_count,
            "sensors_unchanged": diff.sensors.compared_count == diff.sensors.unchanged_count,
            "developer_fields_unchanged": diff.developer_fields.compared_count
            == diff.developer_fields.unchanged_count,
            "unknown_fields_unchanged": diff.unknown_fields.compared_count
            == diff.unknown_fields.unchanged_count,
            "truncated_changes": diff.truncated_change_count,
            "changes": [
                {
                    "message": change.message_type,
                    "index": change.occurrence_index,
                    "field": change.field_name,
                    "before": finite(change.original_value),
                    "after": finite(change.fixed_value),
                }
                for change in diff.retained_changes
                if (change.message_type, change.field_name) in PUBLIC_FIELDS
            ],
        }
        if web_config.complete_missing_altitude:
            report["fit_diff"]["altitude_fields"] = result.altitude_field_change_count
            report["fit_diff"]["non_altitude_sensors_unchanged"] = (
                diff.sensors.compared_count - diff.sensors.unchanged_count
                == result.altitude_field_change_count
            )
    # Keep the full Core gate decision in private diagnostics, never served over HTTP.
    diagnostic_temporary = directory / "private-processing-audit.json.tmp"
    diagnostic_temporary.write_text(
        json.dumps(
            {
                "mode": "fit_with_course" if course is not None else "fit_only",
                "observed_gps_coverage": coverage_report(run.coverage),
            },
            allow_nan=False,
        ),
        encoding="utf-8",
    )
    diagnostic_temporary.chmod(0o600)
    diagnostic_temporary.replace(directory / "private-processing-audit.json")
    temporary = directory / "result.json.tmp"
    temporary.write_text(json.dumps(report, ensure_ascii=False, allow_nan=False), encoding="utf-8")
    temporary.chmod(0o600)
    temporary.replace(directory / "result.json")
    if osm.private_audit is not None:
        audit_temporary = directory / "private-osm-audit.json.tmp"
        audit_temporary.write_text(
            json.dumps(osm.private_audit, ensure_ascii=False, allow_nan=False), encoding="utf-8"
        )
        audit_temporary.chmod(0o600)
        audit_temporary.replace(directory / "private-osm-audit.json")
    return bool(result)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description="Process a private FIT with optional GPX")
    parser.add_argument("directory", type=Path, help="existing output directory")
    parser.add_argument("record_limit", type=int)
    parser.add_argument("--inputs", type=Path, help="input directory; defaults to output directory")
    parser.add_argument("--fit-only", action="store_true", help="explicitly process without GPX")
    args = parser.parse_args()
    directory = args.directory
    try:
        process_job(
            directory,
            args.record_limit,
            input_directory=args.inputs,
            config=WebConfig.from_environment(),
            has_course=not args.fit_only,
        )
    except ProcessingError as error:
        _write_failure(directory, str(error), error.__cause__ or error)
        return 1
    except Exception as error:
        _write_failure(directory, "processing_failed", error)
        return 1
    return 0


def _write_failure(directory, code, error):
    marker = directory / "failure.json"
    with marker.open("w", encoding="utf-8") as stream:
        os.fchmod(stream.fileno(), 0o600)
        json.dump({"code": code, "diagnostic": exception_diagnostic(error)}, stream)


if __name__ == "__main__":
    raise SystemExit(main())
