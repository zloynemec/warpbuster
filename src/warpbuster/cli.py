"""Command-line entry point for WarpBuster Core."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from warpbuster import __version__
from warpbuster.activity_reader import ActivityReadError, read_activity
from warpbuster.config import GpsAnalysisConfig, IntegrityConfig
from warpbuster.fit.diff import diff_fit
from warpbuster.fit.reader import FitReadError
from warpbuster.fit.validate import validate_fit
from warpbuster.fit.writer import (
    default_output_path,
)
from warpbuster.gps import analyze_gps, gps_json, trusted_gpx
from warpbuster.gpx.course import GpxCourseReadError, read_gpx_course
from warpbuster.integrity import analyze_integrity
from warpbuster.models.integrity import IntegrityConfidence, IntegrityStatus
from warpbuster.models.reconstruction import RepairPlanStatus
from warpbuster.pipeline import (
    DEFAULT_REPAIR_POLICY,
    LEGACY_REPAIR_POLICY,
    CoverageStatus,
    DEMMode,
    EndpointHints,
    OSMMode,
    PipelineConfig,
    PipelineError,
    RepairRun,
    UserEndpoint,
    run_repair,
)
from warpbuster.report.analyze import analyze_console, analyze_json
from warpbuster.report.fit import (
    diff_console,
    diff_json,
    validation_console,
    validation_json,
    write_result_console,
    write_result_json,
    write_result_report,
)
from warpbuster.report.html import (
    HtmlReportError,
    ensure_html_output_available,
    write_analyze_html,
    write_repair_html,
)
from warpbuster.report.inspect import inspect_console, inspect_json
from warpbuster.report.repair import coverage_report, repair_console, repair_json, repair_report

_AUTO_HTML_PATH = object()


def default_analyze_html_path(activity_file: str | Path) -> Path:
    """Return the default opt-in analysis HTML path next to the source activity."""
    source = Path(activity_file)
    return source.with_name(f"{source.stem}.analyze.html")


def default_repair_html_path(activity_file: str | Path) -> Path:
    """Return the default opt-in repair HTML path next to the source FIT."""
    source = Path(activity_file)
    return source.with_name(f"{source.stem}.repair.html")


def _resolve_html_argument(
    value: object,
    activity_file: Path,
    *,
    repair: bool,
) -> Path | None:
    if value is _AUTO_HTML_PATH:
        return (
            default_repair_html_path(activity_file)
            if repair
            else default_analyze_html_path(activity_file)
        )
    if value is None or isinstance(value, Path):
        return value
    raise TypeError("invalid --html argument")


def build_parser() -> argparse.ArgumentParser:
    """Build the command-line parser."""
    parser = argparse.ArgumentParser(
        prog="warpbuster",
        description="Detect physically impossible GNSS data in FIT and GPX activities.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    subparsers = parser.add_subparsers(dest="command")
    gps_parser = subparsers.add_parser(
        "analyze-gps",
        help="analyze Trail Companion locations.csv and export trusted points",
    )
    gps_parser.add_argument("locations_csv", type=Path)
    gps_parser.add_argument("--json", type=Path, required=True, metavar="REPORT")
    gps_parser.add_argument("--gpx", type=Path, required=True, metavar="TRACK")
    gps_parser.add_argument(
        "--profile",
        choices=("running", "generic"),
        default="running",
        help="detector profile; default running assumes running/trail",
    )
    gps_parser.add_argument("--overwrite", action="store_true")
    inspect_parser = subparsers.add_parser(
        "inspect",
        help="inspect the contents of a FIT or GPX activity",
    )
    inspect_parser.add_argument("activity_file", type=Path, help="path to a FIT or GPX file")
    inspect_parser.add_argument(
        "--json",
        action="store_true",
        help="emit a machine-readable JSON report",
    )
    analyze_parser = subparsers.add_parser(
        "analyze",
        help="analyze local physical transitions in a FIT or GPX activity",
    )
    analyze_parser.add_argument("activity_file", type=Path, help="path to a FIT or GPX file")
    analyze_parser.add_argument(
        "--json",
        action="store_true",
        help="emit a machine-readable JSON report",
    )
    analyze_parser.add_argument(
        "--html",
        nargs="?",
        const=_AUTO_HTML_PATH,
        type=Path,
        metavar="REPORT",
        help=(
            "write an interactive HTML report with an online map "
            "(default: <activity-stem>.analyze.html)"
        ),
    )
    analyze_parser.add_argument(
        "--course",
        type=Path,
        help=("show a reference GPX course in the HTML report without using it for detection"),
    )
    analyze_parser.add_argument(
        "--overwrite",
        action="store_true",
        help="atomically replace an existing HTML report",
    )
    analyze_parser.add_argument(
        "-v",
        "--verbose",
        action="count",
        default=0,
        help="show pipeline details; repeat for detector diagnostics",
    )
    repair_options = argparse.ArgumentParser(add_help=False)
    repair_options.add_argument("activity_file", type=Path, help="path to the original FIT file")
    repair_options.add_argument(
        "--dry-run",
        action="store_true",
        help="build and report RepairPlan without writing FIT",
    )
    repair_options.add_argument(
        "--output",
        type=Path,
        help="output FIT path (default: <stem>.fixed.fit)",
    )
    repair_options.add_argument(
        "--overwrite",
        action="store_true",
        help="atomically replace existing FIT and HTML outputs",
    )
    repair_options.add_argument(
        "--min-confidence",
        type=_confidence_argument,
        choices=tuple(IntegrityConfidence),
        default=None,
        metavar="{low,medium,high}",
        help="repair confidence threshold (process/OSM: medium; legacy repair: high)",
    )
    repair_options.add_argument(
        "--min-invalidation-confidence",
        type=_confidence_argument,
        choices=(IntegrityConfidence.HIGH, IntegrityConfidence.MEDIUM),
        default=None,
        help="coordinate invalidation threshold (process: medium; repair: high)",
    )
    repair_options.add_argument(
        "--fill-missing-from-course",
        action="store_true",
        default=None,
        help="fill original/invalidated gaps from GPX, including assumed course start/finish",
    )
    repair_options.add_argument(
        "--osm-graph-id",
        help="automatically apply OSM fallback from this exact prepared graph after GPX",
    )
    repair_options.add_argument(
        "--osm-routing-config",
        type=Path,
        help="optional osm-routing.toml used with --osm-graph-id",
    )
    repair_options.add_argument(
        "--osm-cache-dir",
        type=Path,
        help="optional prepared graph cache override used with --osm-graph-id",
    )
    repair_options.add_argument(
        "--approximate-missing-osm",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="select a hard-safe approximate OSM route for original missing positions (process default: on)",
    )
    repair_options.add_argument(
        "--dem-mode",
        type=DEMMode,
        choices=tuple(DEMMode),
        default=None,
        help="DEM evidence: disabled, offline cache, or automatic tiles (process default: follows OSM mode)",
    )
    repair_options.add_argument("--dem-snapshot-id", help="exact verified DEM snapshot identity")
    repair_options.add_argument("--dem-cache-dir", type=Path, help="DEM tile cache directory")
    repair_options.add_argument("--dem-timeout-seconds", type=int, default=60)
    repair_options.add_argument(
        "--complete-missing-altitude",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="fill only absent FIT altitude in selected OSM gaps from verified DEM (process default: on)",
    )
    repair_options.add_argument(
        "--fit-altitude-datum",
        choices=("egm96",),
        help="per-file declaration that existing FIT altitude uses WGS84/EGM96 geoid",
    )
    repair_options.add_argument(
        "--json",
        action="store_true",
        help="emit a machine-readable RepairPlan",
    )
    repair_options.add_argument(
        "--html",
        nargs="?",
        const=_AUTO_HTML_PATH,
        type=Path,
        metavar="REPORT",
        help=(
            "write an interactive repair HTML report with an online map "
            "(default: <activity-stem>.repair.html)"
        ),
    )
    repair_options.add_argument(
        "-v",
        "--verbose",
        action="count",
        default=0,
        help="show anchor matching thresholds and safety details",
    )
    repair_parser = subparsers.add_parser(
        "repair",
        parents=[repair_options],
        help="repair a FIT from a safe course-based plan",
    )
    repair_parser.add_argument(
        "--course",
        type=Path,
        help="optional reference GPX course; without it only coordinate cleaning is available",
    )
    process_parser = subparsers.add_parser(
        "process",
        parents=[repair_options],
        help="process FIT with optional GPX, OSM and DEM",
        description="Process FIT with an optional GPX course, including OSM snapshots and routing graphs.",
    )
    process_parser.add_argument(
        "course_file", nargs="?", type=Path, help="optional reference GPX course"
    )
    process_parser.add_argument(
        "--start",
        type=_endpoint_argument,
        metavar="LAT,LON",
        help="assumed activity start for a missing FIT prefix",
    )
    process_parser.add_argument(
        "--finish",
        type=_endpoint_argument,
        metavar="LAT,LON",
        help="assumed activity finish for a missing FIT suffix",
    )
    process_parser.add_argument(
        "--loop-point",
        type=_endpoint_argument,
        metavar="LAT,LON",
        help="shared start and finish for one loop",
    )
    process_parser.add_argument(
        "--minimum-observed-gps-coverage-percent",
        "--min-gps-coverage-percent",
        type=float,
        default=PipelineConfig().minimum_observed_gps_coverage_percent,
        help="FIT-only minimum observed GPS coverage by active time (default: 51)",
    )
    process_parser.add_argument(
        "--osm-mode",
        type=OSMMode,
        choices=tuple(OSMMode),
        default=OSMMode.AUTO,
        help="auto downloads missing coverage; offline uses cache; disabled uses GPX only",
    )
    process_parser.add_argument(
        "--osm-max-area-km2",
        type=float,
        default=PipelineConfig().osm_maximum_area_km2,
        help="maximum union OSM coverage area per job in km² (default: 1000)",
    )
    process_parser.add_argument(
        "--work-dir",
        type=Path,
        default=PipelineConfig().data_dir,
        help="service files and reusable OSM caches (default: .warpbuster)",
    )
    validate_parser = subparsers.add_parser(
        "validate",
        help="validate FIT decoding, CRC, timestamps, coordinates, and distance",
    )
    validate_parser.add_argument("fit_file", type=Path, help="path to a FIT file")
    validate_parser.add_argument(
        "--json",
        action="store_true",
        help="emit a machine-readable validation report",
    )
    diff_parser = subparsers.add_parser(
        "diff",
        help="compare original and repaired FIT preservation",
    )
    diff_parser.add_argument("original_fit", type=Path, help="path to the original FIT")
    diff_parser.add_argument("fixed_fit", type=Path, help="path to the repaired FIT")
    diff_parser.add_argument(
        "--json",
        action="store_true",
        help="emit a machine-readable FIT diff",
    )
    diff_parser.add_argument(
        "-v",
        "--verbose",
        action="count",
        default=0,
        help="show a bounded sample of changed fields",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the WarpBuster command-line interface."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "analyze-gps":
        try:
            gps_policy = GpsAnalysisConfig(
                detector=(
                    IntegrityConfig.running() if args.profile == "running" else IntegrityConfig()
                )
            )
            gps_result = analyze_gps(args.locations_csv, gps_policy)
            _write_gps_outputs(
                args.locations_csv,
                (
                    (args.json, gps_json(gps_result)),
                    (args.gpx, trusted_gpx(gps_result)),
                ),
                overwrite=args.overwrite,
            )
        except (ValueError, OSError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        counts = {
            status: sum(point.status == status for point in gps_result.points)
            for status in ("trusted", "rejected", "uncertain")
        }
        print(
            f"GPS: {counts['trusted']} trusted, {counts['rejected']} rejected, "
            f"{counts['uncertain']} uncertain; profile={args.profile}"
        )
        if not counts["trusted"]:
            print("No trusted points; GPX contains no track points.")
        return 0
    if args.command == "inspect":
        try:
            activity = read_activity(args.activity_file)
        except (ActivityReadError, OSError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        print(inspect_json(activity) if args.json else inspect_console(activity))
        return 0
    if args.command == "analyze":
        args.html = _resolve_html_argument(args.html, args.activity_file, repair=False)
        if args.course is not None and args.html is None:
            print("error: analyze --course requires --html", file=sys.stderr)
            return 2
        if args.overwrite and args.html is None:
            print("error: analyze --overwrite requires --html", file=sys.stderr)
            return 2
        if args.course is not None and args.activity_file.suffix.casefold() != ".fit":
            print("error: analyze --course requires a FIT activity input", file=sys.stderr)
            return 2
        try:
            activity = read_activity(args.activity_file)
        except (ActivityReadError, OSError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        integrity = analyze_integrity(activity)
        course = None
        if args.course is not None:
            try:
                course = read_gpx_course(args.course)
            except (GpxCourseReadError, OSError) as error:
                print(f"error: {error}", file=sys.stderr)
                return 2
        if args.html is not None:
            try:
                write_analyze_html(
                    activity,
                    integrity,
                    args.html,
                    course=course,
                    overwrite=args.overwrite,
                )
            except (HtmlReportError, OSError) as error:
                print(f"error: {error}", file=sys.stderr)
                return 2
        rendered = (
            analyze_json(activity, integrity)
            if args.json
            else analyze_console(activity, integrity, verbosity=args.verbose)
        )
        print(_html_notice(rendered, args.html) if not args.json else rendered)
        if integrity.status in {IntegrityStatus.CORRUPTED, IntegrityStatus.SUSPICIOUS}:
            return 1
        return 0
    if args.command in {"repair", "process"}:
        complete = args.command == "process"
        if complete:
            args.course = args.course_file
            if args.course is not None and any((args.start, args.finish, args.loop_point)):
                print("error: user endpoints require FIT-only mode", file=sys.stderr)
                return 2
            try:
                endpoint_hints = (
                    EndpointHints(args.start, args.finish, args.loop_point)
                    if any((args.start, args.finish, args.loop_point))
                    else None
                )
            except (TypeError, ValueError) as error:
                print(f"error: {error}", file=sys.stderr)
                return 2
            if endpoint_hints is not None and args.approximate_missing_osm is False:
                print(
                    "error: user endpoints require approximate missing OSM selection",
                    file=sys.stderr,
                )
                return 2
        else:
            endpoint_hints = None
        args.html = _resolve_html_argument(args.html, args.activity_file, repair=True)
        if args.activity_file.suffix.casefold() != ".fit":
            print("error: repair input must be the original FIT file", file=sys.stderr)
            return 2
        policy = (
            DEFAULT_REPAIR_POLICY
            if complete
            else replace(
                LEGACY_REPAIR_POLICY,
                minimum_confidence=(
                    DEFAULT_REPAIR_POLICY.minimum_confidence
                    if args.osm_graph_id
                    else LEGACY_REPAIR_POLICY.minimum_confidence
                ),
            )
        )
        policy = replace(
            policy,
            fill_missing_from_course=(
                args.fill_missing_from_course
                if args.fill_missing_from_course is not None
                else policy.fill_missing_from_course and args.course is not None
            ),
            minimum_confidence=args.min_confidence or policy.minimum_confidence,
            minimum_invalidation_confidence=(
                args.min_invalidation_confidence or policy.minimum_invalidation_confidence
            ),
        )
        args.min_confidence = policy.minimum_confidence
        if args.fill_missing_from_course and args.course is None:
            print("error: --fill-missing-from-course requires --course", file=sys.stderr)
            return 2
        if args.osm_graph_id is None and (
            args.osm_routing_config is not None or args.osm_cache_dir is not None
        ):
            print(
                "error: --osm-routing-config/--osm-cache-dir require --osm-graph-id",
                file=sys.stderr,
            )
            return 2
        if args.html is not None:
            try:
                ensure_html_output_available(
                    args.html,
                    overwrite=args.overwrite,
                    protected_paths=(args.activity_file,)
                    + ((args.course,) if args.course is not None else ()),
                )
            except HtmlReportError as error:
                print(f"error: {error}", file=sys.stderr)
                return 2
            fit_destination = (
                args.output if args.output is not None else default_output_path(args.activity_file)
            )
            if not args.dry_run and args.html.resolve() == fit_destination.resolve():
                print(
                    "error: HTML report path must differ from FIT output path",
                    file=sys.stderr,
                )
                return 2
        try:
            osm_enabled = (
                (args.osm_mode is not OSMMode.DISABLED) if complete else bool(args.osm_graph_id)
            )
            approximate = (
                args.approximate_missing_osm
                if args.approximate_missing_osm is not None
                else complete and osm_enabled
            )
            dem_mode = args.dem_mode or (
                DEMMode.AUTO
                if approximate and complete and args.osm_mode is OSMMode.AUTO
                else DEMMode.OFFLINE
                if approximate and complete
                else DEMMode.DISABLED
            )
            complete_altitude = (
                args.complete_missing_altitude
                if args.complete_missing_altitude is not None
                else complete and dem_mode is not DEMMode.DISABLED
            )
            execution = PipelineConfig(
                data_dir=args.work_dir if complete else PipelineConfig().data_dir,
                osm_mode=args.osm_mode if complete else OSMMode.DISABLED,
                osm_maximum_area_km2=(
                    args.osm_max_area_km2 if complete else PipelineConfig().osm_maximum_area_km2
                ),
                osm_graph_id=args.osm_graph_id,
                osm_routing_config=args.osm_routing_config,
                osm_cache_dir=args.osm_cache_dir,
                approximate_osm=approximate,
                dem_mode=dem_mode,
                dem_snapshot_id=args.dem_snapshot_id,
                dem_cache_dir=args.dem_cache_dir,
                dem_timeout_seconds=args.dem_timeout_seconds,
                complete_missing_altitude=complete_altitude,
                fit_altitude_datum=(
                    "WGS84/EGM96 geoid" if args.fit_altitude_datum == "egm96" else None
                ),
                minimum_observed_gps_coverage_percent=(
                    args.minimum_observed_gps_coverage_percent
                    if complete
                    else PipelineConfig().minimum_observed_gps_coverage_percent
                ),
            )
        except ValueError as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        try:
            run = run_repair(
                args.activity_file,
                args.course,
                args.output,
                policy=policy,
                config=execution,
                dry_run=args.dry_run,
                overwrite=args.overwrite,
                endpoint_hints=endpoint_hints,
            )
        except PipelineError as error:
            print(f"error: {error}", file=sys.stderr)
            return 3 if error.code == "repair_refused" else 2
        activity, course, integrity = run.activity, run.course, run.integrity
        config, plan, selection = run.reconstruction_config, run.plan, run.selection
        osm_result, ranking_result = run.osm.discovery, run.ranking
        if run.osm.warning:
            print(f"warning: {run.osm.warning}", file=sys.stderr)
        elif complete and run.osm.status == "unavailable":
            retained = (
                "retaining GPX and cleaning"
                if course is not None
                else "retaining original FIT geometry"
            )
            print(
                f"warning: OSM [{run.osm.error_code}]; {retained}",
                file=sys.stderr,
            )
        if args.dry_run:
            if args.html is not None:
                try:
                    write_repair_html(
                        activity,
                        integrity,
                        course,
                        plan,
                        config,
                        args.html,
                        minimum_confidence=args.min_confidence,
                        overwrite=args.overwrite,
                        osm_result=osm_result,
                        ranking_result=ranking_result,
                        dem_stage=_dem_summary(run) if args.approximate_missing_osm else None,
                        coverage=run.coverage if complete else None,
                    )
                except (HtmlReportError, OSError) as error:
                    print(f"error: {error}", file=sys.stderr)
                    return 2
            rendered = (
                repair_json(
                    plan,
                    course,
                    config,
                    minimum_confidence=args.min_confidence,
                    osm_result=osm_result,
                    ranking_result=ranking_result,
                    coverage=run.coverage if complete else None,
                )
                if args.json
                else repair_console(
                    plan,
                    course,
                    config,
                    minimum_confidence=args.min_confidence,
                    verbosity=args.verbose,
                    osm_result=osm_result,
                    ranking_result=ranking_result,
                )
            )
            if args.json and (complete or args.approximate_missing_osm):
                rendered = _process_json(rendered, run)
            if not args.json and args.approximate_missing_osm:
                rendered += _approximate_notice(run)
            if not args.json and complete:
                rendered += _fit_only_notice(run)
            print(_html_notice(rendered, args.html) if not args.json else rendered)
            if selection.has_changes or plan.status is RepairPlanStatus.NOT_NEEDED:
                return 0
            return 3
        if not selection.has_changes:
            if args.html is not None:
                try:
                    write_repair_html(
                        activity,
                        integrity,
                        course,
                        plan,
                        config,
                        args.html,
                        minimum_confidence=args.min_confidence,
                        overwrite=args.overwrite,
                        osm_result=osm_result,
                        ranking_result=ranking_result,
                        dem_stage=_dem_summary(run) if args.approximate_missing_osm else None,
                        coverage=run.coverage if complete else None,
                    )
                except (HtmlReportError, OSError) as error:
                    print(f"error: {error}", file=sys.stderr)
                    return 2
            rendered = (
                repair_json(
                    plan,
                    course,
                    config,
                    minimum_confidence=args.min_confidence,
                    osm_result=osm_result,
                    ranking_result=ranking_result,
                    coverage=run.coverage if complete else None,
                )
                if args.json
                else repair_console(
                    plan,
                    course,
                    config,
                    minimum_confidence=args.min_confidence,
                    verbosity=args.verbose,
                    osm_result=osm_result,
                    ranking_result=ranking_result,
                )
            )
            if args.json and (complete or args.approximate_missing_osm):
                rendered = _process_json(rendered, run)
            if not args.json and args.approximate_missing_osm:
                rendered += _approximate_notice(run)
            if not args.json and complete:
                rendered += _fit_only_notice(run)
            print(_html_notice(rendered, args.html) if not args.json else rendered)
            if plan.status is RepairPlanStatus.NOT_NEEDED:
                return 0
            if run.coverage.status is CoverageStatus.BELOW_THRESHOLD:
                assert run.coverage.observed_percent is not None
                assert run.coverage.threshold_percent is not None
                print(
                    "error: observed GPS coverage "
                    f"{run.coverage.observed_percent:.4f}% is below "
                    f"{run.coverage.threshold_percent:.4f}% required for FIT-only reconstruction",
                    file=sys.stderr,
                )
                return 3
            if run.coverage.status is CoverageStatus.UNAVAILABLE:
                print(
                    f"error: observed GPS coverage unavailable: {run.coverage.reason}",
                    file=sys.stderr,
                )
                return 3
            print(
                "error: no coordinate invalidation or reconstruction candidate meets minimum confidence "
                f"{args.min_confidence.value.upper()}",
                file=sys.stderr,
            )
            return 3
        result = run.write_result
        assert result is not None
        if args.html is not None:
            try:
                fixed_activity = run.fixed_activity
                write_repair_html(
                    activity,
                    integrity,
                    course,
                    plan,
                    config,
                    args.html,
                    minimum_confidence=args.min_confidence,
                    fixed_activity=fixed_activity,
                    write_result=result,
                    overwrite=args.overwrite,
                    osm_result=osm_result,
                    ranking_result=ranking_result,
                    dem_stage=_dem_summary(run) if args.approximate_missing_osm else None,
                    coverage=run.coverage if complete else None,
                )
            except (FitReadError, HtmlReportError, OSError) as error:
                print(
                    f"error: FIT was written to {result.output_path}, "
                    f"but HTML report failed: {error}",
                    file=sys.stderr,
                )
                return 3
        if args.json and (complete or args.osm_graph_id is not None):
            document = write_result_report(result)
            document["repair_plan"] = repair_report(
                result.plan or plan,
                course,
                config,
                minimum_confidence=args.min_confidence,
                osm_result=osm_result,
                ranking_result=ranking_result,
                coverage=run.coverage if complete else None,
            )
            rendered = json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True)
        else:
            rendered = write_result_json(result) if args.json else write_result_console(result)
        if args.json and (complete or args.approximate_missing_osm):
            rendered = _process_json(rendered, run)
        if not args.json and args.approximate_missing_osm:
            rendered += _approximate_notice(run)
        if not args.json and complete:
            rendered += _fit_only_notice(run)
        print(_html_notice(rendered, args.html) if not args.json else rendered)
        return 0
    if args.command == "validate":
        validation_result = validate_fit(args.fit_file)
        print(
            validation_json(validation_result)
            if args.json
            else validation_console(validation_result)
        )
        return 0 if validation_result.valid else 4
    if args.command == "diff":
        try:
            diff_result = diff_fit(args.original_fit, args.fixed_fit)
        except (FitReadError, OSError) as error:
            print(f"error: {error}", file=sys.stderr)
            return 2
        print(
            diff_json(diff_result)
            if args.json
            else diff_console(diff_result, verbosity=args.verbose)
        )
        if (
            not diff_result.structure_compatible
            or not diff_result.definitions_unchanged
            or diff_result.unexpected_changed_field_count
        ):
            return 4
        return 0
    parser.print_help()
    return 0


def _write_gps_outputs(
    source: Path,
    outputs: tuple[tuple[Path, str], tuple[Path, str]],
    *,
    overwrite: bool,
) -> None:
    """Stage both artifacts before publishing; protect source aliases and existing files."""
    destinations = tuple(path for path, _ in outputs)
    paths = (source, *destinations)
    for index, path in enumerate(paths):
        for other in paths[:index]:
            if path.resolve() == other.resolve() or (
                path.exists() and other.exists() and path.samefile(other)
            ):
                raise ValueError("input and both output paths must be distinct")
    for path in destinations:
        if path.is_symlink():
            raise ValueError(f"output must not be a symlink: {path}")
        if path.exists() and (not overwrite or not path.is_file()):
            raise ValueError(f"output already exists (use --overwrite to replace a file): {path}")
    staged: dict[Path, Path] = {}
    try:
        for destination, contents in outputs:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=destination.parent,
                prefix=f".{destination.name}.",
                suffix=".tmp",
                delete=False,
            ) as stream:
                staged[destination] = Path(stream.name)
                stream.write(contents)
        # shortcut: publication is atomic per file; use a transaction if pair-wide atomicity is needed.
        for destination, temporary in staged.items():
            if overwrite:
                os.replace(temporary, destination)
            else:
                os.link(temporary, destination)
    finally:
        for temporary in staged.values():
            temporary.unlink(missing_ok=True)


def _confidence_argument(value: str) -> IntegrityConfidence:
    try:
        return IntegrityConfidence(value.casefold())
    except ValueError as error:
        raise argparse.ArgumentTypeError("confidence must be one of: low, medium, high") from error


def _endpoint_argument(value: str) -> UserEndpoint:
    parts = value.split(",")
    if len(parts) != 2:
        raise argparse.ArgumentTypeError("endpoint must be LAT,LON")
    try:
        return UserEndpoint(float(parts[0]), float(parts[1]))
    except ValueError as error:
        raise argparse.ArgumentTypeError(f"invalid endpoint: {error}") from error


def _html_notice(rendered: str, output_path: Path | None) -> str:
    if output_path is None:
        return rendered
    return f"{rendered}\nHTML report: {output_path}"


def _process_json(rendered: str, run: RepairRun) -> str:
    """Include reproducible acquisition provenance in local full-process JSON."""
    document = json.loads(rendered)
    document["pipeline"] = {
        "mode": "fit_with_course" if run.course is not None else "fit_only",
        "observed_gps_coverage": coverage_report(run.coverage),
        "policy": run.policy.as_dict(),
        "osm": {
            "status": run.osm.status,
            "stage": run.osm.stage,
            "error_code": run.osm.error_code,
            "audit": run.osm.private_audit,
        },
        "dem": _dem_summary(run),
        "altitude_completion": run.dem.altitude.public_summary(),
    }
    return json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True)


def _fit_only_notice(run: RepairRun) -> str:
    gate = coverage_report(run.coverage)
    if run.course is not None:
        return "\nProcessing mode: FIT with GPX; observed GPS gate: not applicable"
    observed = (
        f"{gate['observed_gps_coverage_percent']}%"
        if gate["observed_gps_coverage_percent"] is not None
        else "unavailable"
    )
    lines = [
        f"Processing mode: FIT-only; observed GPS gate: {gate['status']}",
        f"  observed={observed}; "
        f"minimum={gate['minimum_observed_gps_coverage_percent']}%; "
        f"active={gate['active_duration_seconds']} s; "
        f"observed={gate['observed_gps_duration_seconds']} s; "
        f"maximum interval={gate['maximum_observed_gps_interval_seconds']} s",
    ]
    if gate["reason"]:
        lines.append(f"  reason={gate['reason']}")
    for item in json.loads(run.plan.endpoint_audit_json or "[]"):
        lines.append(
            f"  {item.get('kind')}: {item.get('status')}; "
            f"point={item.get('endpoint')}; route={item.get('selected_route_id')}; "
            f"reason={item.get('reason')}"
        )
    return "\n" + "\n".join(lines)


def _dem_summary(run: RepairRun) -> dict[str, object]:
    return {
        "status": run.dem.status,
        "snapshot_id": run.dem.snapshot_id,
        "error_code": run.dem.error_code,
        "duration_seconds": round(run.dem.duration_seconds, 3),
        "altitude_completion": run.dem.altitude.public_summary(),
    }


def _approximate_notice(run: RepairRun) -> str:
    automatic = json.loads(run.plan.automatic_osm_json) if run.plan.automatic_osm_json else {}
    decisions = automatic.get("decisions", [])
    lines = [
        f"Approximate OSM policy: {automatic.get('policy', 'unavailable')}",
        f"DEM: {run.dem.status}" + (f" ({run.dem.error_code})" if run.dem.error_code else ""),
        "Altitude completion: " + str(run.dem.altitude.public_summary()["status"]),
    ]
    for decision in decisions:
        if decision.get("selected_route_id"):
            lines.append(
                f"  route={decision['selected_route_id']}; "
                f"mode={decision.get('selection_mode', 'unknown')}; actual path unconfirmed"
            )
    return "\n" + "\n".join(lines)
