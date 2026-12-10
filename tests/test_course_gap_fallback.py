"""Reconstruction-only release of physically impossible fixes that split GPX gaps."""

from pathlib import Path

import pytest

from tests.activity_factory import eastward_observations
from tests.fit_factory import write_trajectory_activity
from tests.gpx_factory import write_gpx_activity
from warpbuster.geo import geodesic_distance_m
from warpbuster.models.integrity import IntegrityConfidence
from warpbuster.models.reconstruction import AllocationMethod, CoordinateState, GapRepairPlan
from warpbuster.pipeline import run_repair
from warpbuster.reconstruction.gaps import coordinate_mask
from warpbuster.report.gaps import course_endpoint_assumptions, gap_audit


def _interrupted_track(
    directory: Path, *, late_offset_m: float = 4_000.0, finish_offset_m: float = 600.0
) -> tuple[Path, Path, bytes]:
    fit_path, course_path = directory / "source.fit", directory / "course.gpx"
    count = 301
    distances = [float(index * 2) for index in range(count)]
    track = eastward_observations(list(range(count)), distances)
    early_fix = eastward_observations([95.0], [4_000.0])[0]
    late_fixes = eastward_observations(
        list(range(250, 254)), [late_offset_m + index for index in range(4)]
    )
    observations: list[tuple[int, float | None, float | None]] = []
    for index, (_, lat, lon) in enumerate(track):
        if index < 80:
            observations.append((index, lat, lon))
        elif index == 95:
            observations.append((index, *early_fix[1:]))
        elif 250 <= index <= 253:
            observations.append((index, *late_fixes[index - 250][1:]))
        else:
            observations.append((index, None, None))
    original = write_trajectory_activity(
        fit_path, observations, distances_m=distances, speeds_mps=[2.0] * count
    )
    route = eastward_observations(list(range(count)), [*distances[:-1], finish_offset_m])
    write_gpx_activity(
        course_path,
        [[(lat, lon, None, None) for _, lat, lon in route if lat is not None and lon is not None]],
    )
    return fit_path, course_path, original


def test_gpx_fallback_repairs_both_gaps_and_replaces_only_unreachable_fixes(
    tmp_path: Path,
) -> None:
    source, course, original_bytes = _interrupted_track(tmp_path)
    independent = run_repair(source, dry_run=True)
    repaired = run_repair(source, course)
    assert repaired.integrity == independent.integrity
    assert [
        (i.start_record_index, i.end_record_index) for i in repaired.integrity.corrupted_intervals
    ] == [(95, 95)]
    mask = coordinate_mask(repaired.activity, repaired.integrity, IntegrityConfidence.MEDIUM)
    assert all(
        item.state is CoordinateState.PRESERVED and not item.anchor_eligible
        for item in mask[250:254]
    )

    written = repaired.write_result
    fixed_activity = repaired.fixed_activity
    assert written is not None and written.post_write_verified
    assert fixed_activity is not None
    assert written.distance_field_change_count == written.summary_field_change_count == 0
    assert written.diff.unexpected_changed_field_count == 0
    assert written.diff.timestamps.percentage == written.diff.sensors.percentage == 100
    assert source.read_bytes() == original_bytes

    (candidate,) = repaired.selection.selected_interval_plans
    assert isinstance(candidate, GapRepairPlan)
    assert candidate.provenance is not None
    assert candidate.provenance.allocation_method is AllocationMethod.RECORDED_DISTANCE
    assert (candidate.interval.start_record_index, candidate.interval.end_record_index) == (80, 300)
    assert not repaired.plan.unresolved_gaps
    assert (
        gap_audit(repaired.plan, repaired.selection)["gap_inventory"][0]["course_replacement_count"]
        == 4
    )

    assert fixed_activity.records[:80] == repaired.activity.records[:80]
    assert repaired.course is not None
    last = fixed_activity.records[-1]
    finish = repaired.course.segments[0].points[-1]
    assert last.latitude is not None and last.longitude is not None
    assert geodesic_distance_m(last.latitude, last.longitude, finish.latitude, finish.longitude) < 1
    for old, new in zip(
        repaired.activity.records[250:254], fixed_activity.records[250:254], strict=True
    ):
        assert old.latitude is not None and old.longitude is not None
        assert new.latitude is not None and new.longitude is not None
        assert geodesic_distance_m(old.latitude, old.longitude, new.latitude, new.longitude) > 3_000


@pytest.mark.parametrize(
    ("late_offset_m", "finish_offset_m"),
    [(4_000.0, 10_000.0), (900.0, 600.0)],
    ids=["physically-unreachable-finish", "reachable-off-course-fixes"],
)
def test_gpx_fallback_preserves_fixes_when_it_cannot_safely_replace_them(
    tmp_path: Path, late_offset_m: float, finish_offset_m: float
) -> None:
    source, course, original_bytes = _interrupted_track(
        tmp_path, late_offset_m=late_offset_m, finish_offset_m=finish_offset_m
    )
    repaired = run_repair(source, course)
    assert not repaired.selection.selected_interval_plans
    assumptions = course_endpoint_assumptions(repaired.plan)
    assert assumptions is not None
    assert assumptions["finish_unreachable"] == (finish_offset_m == 10_000.0)
    assert repaired.fixed_activity is not None
    for old, new in zip(
        repaired.activity.records[250:254], repaired.fixed_activity.records[250:254], strict=True
    ):
        assert (new.latitude, new.longitude) == (old.latitude, old.longitude)
    assert repaired.fixed_activity.records[-1].latitude is None
    assert repaired.fixed_activity.records[-1].longitude is None
    assert source.read_bytes() == original_bytes
