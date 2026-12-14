"""Byte-preserving application of READY repair plans to original FIT files."""

from __future__ import annotations

import os
import struct
import tempfile
from bisect import bisect_left
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from itertools import pairwise
from math import isfinite
from pathlib import Path

import fitdecode
from fitdecode.utils import compute_crc  # type: ignore[import-untyped]

from warpbuster.fit.compat import CompatibleFitReader
from warpbuster.fit.diff import diff_fit
from warpbuster.fit.reader import read_fit
from warpbuster.fit.validate import validate_fit
from warpbuster.geo import geodesic_distance_m
from warpbuster.integrity.odometer import validate_distance_spike_evidence
from warpbuster.models.activity import ActivityData, ActivityRecord, FitPreservationData
from warpbuster.models.fit import FitWriteResult
from warpbuster.models.integrity import DistanceSpikeEvidence, IntegrityConfidence
from warpbuster.models.reconstruction import (
    CandidateCoordinate,
    CoordinateState,
    GapOrigin,
    GapRepairPlan,
    ReconstructionReason,
    RepairPlan,
    RepairSelection,
)
from warpbuster.reconstruction.altitude_completion import (
    AltitudeCompletionPlan,
    AltitudeCompletionStatus,
)
from warpbuster.reconstruction.selection import select_repair_intervals

_SEMICIRCLES_PER_DEGREE = (1 << 31) / 180.0
_DISTANCE_QUANTIZATION_M = 0.01
_DISTANCE_REGRESSION_TOLERANCE_M = 0.01
# FIT summary timestamps have one-second resolution while total_elapsed_time may carry
# milliseconds. Values selecting an end more than one second apart are inconsistent.
_SUMMARY_END_ALIGNMENT_TOLERANCE_SECONDS = 1.0


class FitWriteError(ValueError):
    """Raised when a FIT repair cannot be applied without violating safety rules."""


@dataclass(frozen=True, slots=True)
class _PatchRequest:
    message_index: int
    message_type: str
    occurrence_index: int
    field_name: str
    value: int | float
    raw_value: bool
    category: str


def default_output_path(source_path: str | Path) -> Path:
    """Return the non-overwriting default output name for one original FIT."""
    source = Path(source_path)
    return source.with_name(f"{source.stem}.fixed{source.suffix}")


def write_repaired_fit(
    activity: ActivityData,
    plan: RepairPlan,
    output_path: str | Path | None = None,
    *,
    minimum_confidence: IntegrityConfidence = IntegrityConfidence.HIGH,
    overwrite: bool = False,
    altitude_completion: AltitudeCompletionPlan | None = None,
) -> FitWriteResult:
    """Atomically apply candidates, replacing an existing output only when requested."""
    preservation = activity.preservation
    if not isinstance(preservation, FitPreservationData):
        raise FitWriteError("FIT writer requires original FIT preservation data")
    selection = select_repair_intervals(plan, minimum_confidence)
    _require_writeable_selection(selection)
    source_path = preservation.source_path
    if source_path.read_bytes() != preservation.raw_bytes:
        raise FitWriteError("original FIT changed after it was read")
    destination = Path(output_path) if output_path is not None else default_output_path(source_path)
    if destination.resolve() == source_path.resolve():
        raise FitWriteError("output path must differ from the original FIT path")
    if plan.course_path is not None and destination.resolve() == plan.course_path.resolve():
        raise FitWriteError("output path must differ from the input course path")
    if destination.exists() and not overwrite:
        raise FitWriteError(f"output already exists: {destination}")
    if not destination.parent.exists():
        raise FitWriteError(f"output directory does not exist: {destination.parent}")

    if len(plan.coordinate_mask) != len(activity.records):
        raise FitWriteError("writer requires a complete independent coordinate mask")
    if plan.activity_path.resolve() != source_path.resolve() or any(
        item.record_index != record.index
        or (item.original_latitude, item.original_longitude) != (record.latitude, record.longitude)
        for record, item in zip(activity.records, plan.coordinate_mask, strict=True)
    ):
        raise FitWriteError("coordinate mask does not match the source activity")
    for candidate in selection.selected_interval_plans:
        course_fallback = (
            isinstance(candidate, GapRepairPlan)
            and candidate.provenance is not None
            and (
                ReconstructionReason.COURSE_GAP_FALLBACK in candidate.reasons
                or ReconstructionReason.FULL_GNSS_BLACKOUT in candidate.reasons
            )
        )
        for update in candidate.coordinate_updates:
            if (
                not 0 <= update.record_index < len(plan.coordinate_mask)
                or plan.coordinate_mask[update.record_index].state is CoordinateState.PRESERVED
            ):
                raise FitWriteError("coordinate update is outside the independent edit mask")
            if (
                plan.coordinate_mask[update.record_index].state
                is CoordinateState.COURSE_REPLACEMENT
                and not course_fallback
            ):
                raise FitWriteError("course replacement requires a selected GPX fallback")
    _validate_composed_geometry(activity, plan, selection)
    unresolved_invalidated = selection.unresolved_invalidated_indices
    requests = list(_patch_requests(activity, selection))
    if altitude_completion is not None:
        requests.extend(_altitude_patch_requests(activity, selection, altitude_completion))
    for item in selection.invalidations:
        if item.record_index not in unresolved_invalidated:
            continue
        record = activity.records[item.record_index]
        for field_name in ("position_lat", "position_long"):
            requests.append(
                _record_request(
                    record, field_name, 0x7FFFFFFF, raw_value=True, category="coordinate"
                )
            )
    patched_bytes, category_counts = _patch_fit_bytes(preservation.raw_bytes, tuple(requests))
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            prefix=f".{destination.name}.",
            suffix=".tmp",
            dir=destination.parent,
            delete=False,
        ) as temporary:
            temporary.write(patched_bytes)
            temporary.flush()
            os.fsync(temporary.fileno())
            temporary_path = Path(temporary.name)

        validation = validate_fit(temporary_path)
        if not validation.valid:
            raise FitWriteError("patched FIT failed validation")
        extra_fields = frozenset(
            (request.message_type, request.field_name)
            for request in requests
            if request.category == "altitude"
            or (request.category == "summary" and request.raw_value)
        )
        diff = (
            diff_fit(source_path, temporary_path, expected_extra_fields=extra_fields)
            if extra_fields
            else diff_fit(source_path, temporary_path)
        )
        if not diff.structure_compatible:
            raise FitWriteError("patched FIT changed data message structure")
        if (
            diff.definitions_unchanged != (category_counts.get("definition_added", 0) == 0)
            or diff.added_coordinate_field_count != category_counts.get("coordinate_added", 0)
            or diff.definition_count_delta != category_counts.get("definition_added", 0)
            or temporary_path.read_bytes() != patched_bytes
        ):
            raise FitWriteError("patched FIT contains unplanned schema or byte changes")
        if diff.unexpected_changed_field_count:
            raise FitWriteError(
                "patched FIT contains "
                f"{diff.unexpected_changed_field_count} unexpected field changes"
            )
        written = read_fit(temporary_path)
        _verify_written_repair(
            activity, written, plan, selection, tuple(requests), altitude_completion
        )
        if overwrite:
            os.replace(temporary_path, destination)
        else:
            try:
                os.link(temporary_path, destination)
            except FileExistsError as error:
                raise FitWriteError(f"output already exists: {destination}") from error
            temporary_path.unlink()
        temporary_path = None
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)

    return FitWriteResult(
        source_path=source_path,
        output_path=destination,
        bytes_written=len(patched_bytes),
        coordinate_field_change_count=category_counts.get("coordinate", 0),
        distance_field_change_count=category_counts.get("distance", 0),
        summary_field_change_count=category_counts.get("summary", 0),
        altitude_field_change_count=category_counts.get("altitude", 0),
        selection=selection,
        validation=replace(validation, path=destination),
        diff=replace(diff, fixed_path=destination),
        plan=replace(plan, output_written=True),
        post_write_verified=True,
    )


def _require_writeable_selection(selection: RepairSelection) -> None:
    if not selection.has_changes:
        raise FitWriteError(
            "no reconstruction candidate meets minimum confidence "
            f"{selection.minimum_confidence.value.upper()}"
        )


def _validate_composed_geometry(
    activity: ActivityData,
    plan: RepairPlan,
    selection: RepairSelection,
    *,
    written: ActivityData | None = None,
) -> None:
    """Check only new edges, including both immediate neighbors, before any write."""
    updates = {
        update.record_index: update
        for candidate in selection.selected_interval_plans
        for update in candidate.coordinate_updates
    }
    if written is not None:
        for index, update in tuple(updates.items()):
            record = written.records[index]
            if record.latitude is None or record.longitude is None:
                raise FitWriteError("written replacement has missing coordinates")
            updates[index] = replace(
                update, candidate_latitude=record.latitude, candidate_longitude=record.longitude
            )
    for update in updates.values():
        if not (
            isfinite(update.candidate_latitude)
            and -90 <= update.candidate_latitude <= 90
            and isfinite(update.candidate_longitude)
            and -180 <= update.candidate_longitude <= 180
        ):
            raise FitWriteError("candidate coordinates must be finite and within geographic bounds")
    # Check the actual fixed-width FIT coordinates, including rounding at joins.
    updates = {
        index: replace(
            update,
            candidate_latitude=round(update.candidate_latitude * _SEMICIRCLES_PER_DEGREE)
            / _SEMICIRCLES_PER_DEGREE,
            candidate_longitude=round(update.candidate_longitude * _SEMICIRCLES_PER_DEGREE)
            / _SEMICIRCLES_PER_DEGREE,
        )
        for index, update in updates.items()
    }
    limit = plan.maximum_new_transition_speed_mps
    if not isfinite(limit) or limit <= 0:
        raise FitWriteError("invalid new-transition speed limit")
    pairs = {
        (i - 1, i) for index in updates for i in (index, index + 1) if 0 < i < len(activity.records)
    }
    for a_index, b_index in sorted(pairs):
        a, b = activity.records[a_index], activity.records[b_index]
        if a.continuity_id != b.continuity_id:
            raise FitWriteError("reconstruction crosses a continuity boundary")
        if a.timestamp is None or b.timestamp is None or b.timestamp <= a.timestamp:
            raise FitWriteError("reconstruction edge has unusable timestamps")
        a_lat, a_lon = _repaired_position(a, updates)
        b_lat, b_lon = _repaired_position(b, updates)
        if a_lat is None or a_lon is None or b_lat is None or b_lon is None:
            raise FitWriteError("reconstruction has no immediate positioned neighbor")
        distance = geodesic_distance_m(a_lat, a_lon, b_lat, b_lon)
        if not isfinite(distance) or distance / (b.timestamp - a.timestamp).total_seconds() > limit:
            raise FitWriteError(
                "reconstruction creates an implausible boundary or internal transition"
            )


def _verify_written_repair(
    original: ActivityData,
    written: ActivityData,
    plan: RepairPlan,
    selection: RepairSelection,
    requests: tuple[_PatchRequest, ...],
    altitude_completion: AltitudeCompletionPlan | None = None,
) -> None:
    """Verify the decoded temporary FIT before atomic publication, not just the plan."""
    if len(original.records) != len(written.records):
        raise FitWriteError("written record count changed")
    updates = {
        u.record_index: u
        for candidate in selection.selected_interval_plans
        for u in candidate.coordinate_updates
    }
    invalidated = selection.unresolved_invalidated_indices
    altitude_by_index = (
        {item.record_index: item.altitude_m for item in altitude_completion.updates}
        if altitude_completion is not None
        else {}
    )
    for a, b in zip(original.records, written.records, strict=True):
        expected = (a.latitude, a.longitude)
        if a.index in invalidated:
            expected = (None, None)
        elif a.index in updates:
            update = updates[a.index]
            expected = (
                round(update.candidate_latitude * _SEMICIRCLES_PER_DEGREE)
                / _SEMICIRCLES_PER_DEGREE,
                round(update.candidate_longitude * _SEMICIRCLES_PER_DEGREE)
                / _SEMICIRCLES_PER_DEGREE,
            )
        if (b.latitude, b.longitude) != expected or a.timestamp != b.timestamp:
            raise FitWriteError("written coordinates/timestamps disagree with the selected scope")
        if a.index in altitude_by_index:
            if b.altitude is None or abs(b.altitude - altitude_by_index[a.index]) > 0.101:
                raise FitWriteError("written altitude disagrees with DEM completion plan")
        elif a.altitude != b.altitude:
            raise FitWriteError("plausible FIT altitude changed outside the completion scope")
    _validate_composed_geometry(original, plan, selection, written=written)
    # Re-encoding planned fields must be an exact no-op, including quantization
    # and cumulative/summary corrections. This also checks untruncated FIT fields.
    raw = written.preservation.raw_bytes
    verified, _counts = _patch_fit_bytes(raw, requests)
    if verified != raw:
        raise FitWriteError("written fields disagree with planned metric/coordinate corrections")


def _patch_requests(
    activity: ActivityData,
    selection: RepairSelection,
) -> tuple[_PatchRequest, ...]:
    interval_plans = selection.selected_interval_plans
    requests: list[_PatchRequest] = []
    coordinate_updates = {
        update.record_index: update
        for interval in interval_plans
        for update in interval.coordinate_updates
    }
    expected_update_count = sum(len(interval.coordinate_updates) for interval in interval_plans)
    if len(coordinate_updates) != expected_update_count:
        raise FitWriteError("repair plan contains duplicate coordinate updates")

    for interval in interval_plans:
        scope_ranges = interval.reconstruction_scope_ranges or (
            (
                interval.interval.start_record_index,
                interval.interval.end_record_index,
            ),
        )
        allowed_indices: set[int] = set()
        for start_index, end_index in scope_ranges:
            if (
                start_index > end_index
                or start_index < interval.interval.start_record_index
                or end_index > interval.interval.end_record_index
            ):
                raise FitWriteError("reconstruction scope is outside its diagnostic interval")
            indices = set(range(start_index, end_index + 1))
            if allowed_indices.intersection(indices):
                raise FitWriteError("reconstruction scope ranges overlap")
            allowed_indices.update(indices)
        if {update.record_index for update in interval.coordinate_updates} != allowed_indices:
            raise FitWriteError("coordinate updates must exactly cover reconstruction scope")

    for record_index, update in coordinate_updates.items():
        if not 0 <= record_index < len(activity.records):
            raise FitWriteError(f"coordinate update record index is invalid: {record_index}")
        record = activity.records[record_index]
        if update.timestamp != record.timestamp:
            raise FitWriteError(f"coordinate update timestamp mismatch at record {record_index}")
        if not -90.0 <= update.candidate_latitude <= 90.0:
            raise FitWriteError(f"candidate latitude is invalid at record {record_index}")
        if not -180.0 <= update.candidate_longitude <= 180.0:
            raise FitWriteError(f"candidate longitude is invalid at record {record_index}")
        requests.extend(
            (
                _record_request(
                    record,
                    "position_lat",
                    round(update.candidate_latitude * _SEMICIRCLES_PER_DEGREE),
                    raw_value=True,
                    category="coordinate",
                ),
                _record_request(
                    record,
                    "position_long",
                    round(update.candidate_longitude * _SEMICIRCLES_PER_DEGREE),
                    raw_value=True,
                    category="coordinate",
                ),
            )
        )

    if any(ReconstructionReason.FULL_GNSS_BLACKOUT in item.reasons for item in interval_plans):
        requests.extend(_whole_course_distance_requests(activity, coordinate_updates))
        return tuple(requests)

    distance_recalculation_indices = {
        update.record_index
        for interval in interval_plans
        if not interval.preserve_recorded_distance
        for update in interval.coordinate_updates
    }
    geometry_corrections, _geometry_desired = _distance_corrections(
        activity,
        coordinate_updates,
        distance_recalculation_indices,
    )
    geometry_edges = {
        current.index
        for previous, current in pairwise(activity.records)
        if previous.index in distance_recalculation_indices
        or current.index in distance_recalculation_indices
    }
    spike_corrections = _distance_spike_corrections(
        activity, selection.distance_spike_repairs, geometry_edges
    )
    corrections = tuple(
        geometry + spike
        for geometry, spike in zip(geometry_corrections, spike_corrections, strict=True)
    )
    desired_distances = _desired_distances(activity, corrections)
    for record_index, distance_m in desired_distances.items():
        requests.append(
            _record_request(
                activity.records[record_index],
                "distance",
                distance_m,
                raw_value=False,
                category="distance",
            )
        )
    if desired_distances:
        requests.extend(_summary_requests(activity, corrections))
    return tuple(requests)


def _altitude_patch_requests(
    activity: ActivityData,
    selection: RepairSelection,
    completion: AltitudeCompletionPlan,
) -> tuple[_PatchRequest, ...]:
    if (
        completion.status is not AltitudeCompletionStatus.PLANNED
        or not completion.snapshot_id
        or not completion.profile_ids
    ):
        raise FitWriteError("altitude completion lacks a verified DEM plan")
    selected_indices = {
        update.record_index
        for candidate in selection.selected_interval_plans
        for update in candidate.coordinate_updates
        if isinstance(candidate, GapRepairPlan)
        and candidate.osm_provenance is not None
        and candidate.interval.origin is GapOrigin.ORIGINAL_MISSING
    }
    preservation = activity.preservation
    if not isinstance(preservation, FitPreservationData):
        raise FitWriteError("altitude completion requires original FIT preservation")
    requests: list[_PatchRequest] = []
    for update in completion.updates:
        if update.record_index not in selected_indices:
            raise FitWriteError("altitude completion is outside the selected OSM gap")
        record = activity.records[update.record_index]
        if record.altitude is not None:
            raise FitWriteError("existing FIT altitude cannot be overwritten")
        source = preservation.messages[record.source.message_index]
        if any(
            name in source.fields and source.fields[name] is not None
            for name in ("altitude", "enhanced_altitude")
        ):
            raise FitWriteError("FIT altitude source field is not actually missing")
        for name in update.field_names:
            if name in source.fields:
                if source.fields[name] is not None:
                    raise FitWriteError("FIT altitude source field is not invalid")
                value = update.altitude_m
                raw = False
            elif name == "enhanced_altitude":
                value = round((update.altitude_m + 500.0) * 5.0)
                raw = True
            else:
                raise FitWriteError("cannot add an unsupported FIT altitude field")
            requests.append(
                _record_request(record, name, value, raw_value=raw, category="altitude")
            )
    return tuple(requests)


def _distance_spike_corrections(
    activity: ActivityData,
    evidence: tuple[DistanceSpikeEvidence, ...],
    geometry_edges: set[int],
) -> tuple[float, ...]:
    deltas: dict[int, float] = {}
    for proof in evidence:
        if not validate_distance_spike_evidence(activity, proof):
            raise FitWriteError("distance-spike proof does not match the source activity")
        if proof.record_index in geometry_edges:
            continue
        if proof.record_index in deltas:
            raise FitWriteError("duplicate distance-spike correction")
        deltas[proof.record_index] = proof.replacement_increment_m - proof.original_increment_m
    cumulative = 0.0
    corrections = []
    for record in activity.records:
        cumulative += deltas.get(record.index, 0.0)
        corrections.append(cumulative)
    return tuple(corrections)


def _desired_distances(activity: ActivityData, corrections: tuple[float, ...]) -> dict[int, float]:
    desired: dict[int, float] = {}
    for record in activity.records:
        if record.distance is None:
            continue
        corrected = record.distance + corrections[record.index]
        if corrected < 0:
            raise FitWriteError("distance correction would produce a negative value")
        if abs(corrected - record.distance) >= _DISTANCE_QUANTIZATION_M / 2.0:
            desired[record.index] = corrected
    return desired


def _record_request(
    record: ActivityRecord,
    field_name: str,
    value: int | float,
    *,
    raw_value: bool,
    category: str,
) -> _PatchRequest:
    return _PatchRequest(
        message_index=record.source.message_index,
        message_type="record",
        occurrence_index=record.source.occurrence_index,
        field_name=field_name,
        value=value,
        raw_value=raw_value,
        category=category,
    )


def _distance_corrections(
    activity: ActivityData,
    coordinate_updates: Mapping[int, CandidateCoordinate],
    distance_recalculation_indices: set[int],
) -> tuple[tuple[float, ...], dict[int, float]]:
    corrections = [0.0] * len(activity.records)
    desired: dict[int, float] = {}
    if not distance_recalculation_indices or not any(
        record.distance is not None for record in activity.records
    ):
        return tuple(corrections), desired

    for previous, current in pairwise(activity.records):
        corrections[current.index] = corrections[previous.index]
        if current.continuity_id != previous.continuity_id:
            # Do not turn a recording boundary into a reconstructed edge.
            continue
        if (
            previous.index not in distance_recalculation_indices
            and current.index not in distance_recalculation_indices
        ):
            continue
        if previous.distance is None or current.distance is None:
            raise FitWriteError(
                "cannot safely correct a partial distance stream around repaired coordinates"
            )
        original_increment = current.distance - previous.distance
        if original_increment < -_DISTANCE_REGRESSION_TOLERANCE_M:
            raise FitWriteError("cannot correct a decreasing source distance stream")
        previous_latitude, previous_longitude = _repaired_position(
            previous,
            coordinate_updates,
        )
        current_latitude, current_longitude = _repaired_position(
            current,
            coordinate_updates,
        )
        if (
            previous_latitude is None
            or previous_longitude is None
            or current_latitude is None
            or current_longitude is None
        ):
            raise FitWriteError("repaired distance edge has missing coordinates")
        replacement_increment = geodesic_distance_m(
            previous_latitude,
            previous_longitude,
            current_latitude,
            current_longitude,
        )
        corrections[current.index] += replacement_increment - original_increment

    for record in activity.records:
        if record.distance is None:
            continue
        corrected = record.distance + corrections[record.index]
        if corrected < 0:
            raise FitWriteError("distance correction would produce a negative value")
        if abs(corrected - record.distance) >= _DISTANCE_QUANTIZATION_M / 2.0:
            desired[record.index] = corrected
    return tuple(corrections), desired


def _repaired_position(
    record: ActivityRecord,
    coordinate_updates: Mapping[int, CandidateCoordinate],
) -> tuple[float | None, float | None]:
    update = coordinate_updates.get(record.index)
    if update is None:
        return record.latitude, record.longitude
    return update.candidate_latitude, update.candidate_longitude


def _summary_requests(
    activity: ActivityData,
    corrections: tuple[float, ...],
) -> tuple[_PatchRequest, ...]:
    requests: list[_PatchRequest] = []
    for message in (*activity.laps, *activity.sessions):
        original_total = _number(message.fields.get("total_distance"))
        if original_total is None:
            continue
        correction = _summary_correction(activity, message.fields, corrections)
        if abs(correction) < _DISTANCE_QUANTIZATION_M / 2.0:
            continue
        corrected_total = original_total + correction
        if corrected_total < 0:
            raise FitWriteError(
                f"distance correction would make {message.message_type} total negative"
            )
        requests.append(
            _PatchRequest(
                message_index=message.index,
                message_type=message.message_type,
                occurrence_index=message.occurrence_index,
                field_name="total_distance",
                value=corrected_total,
                raw_value=False,
                category="summary",
            )
        )
        timer_time = _number(message.fields.get("total_timer_time"))
        if timer_time is None or timer_time <= 0:
            continue
        corrected_average_speed = corrected_total / timer_time
        for field_name in ("avg_speed", "enhanced_avg_speed"):
            if field_name not in message.stored_field_names:
                continue
            requests.append(
                _PatchRequest(
                    message_index=message.index,
                    message_type=message.message_type,
                    occurrence_index=message.occurrence_index,
                    field_name=field_name,
                    value=corrected_average_speed,
                    raw_value=False,
                    category="summary",
                )
            )
    return tuple(requests)


def _whole_course_distance_requests(
    activity: ActivityData, updates: Mapping[int, CandidateCoordinate]
) -> tuple[_PatchRequest, ...]:
    records = activity.records
    if len(updates) != len(records):
        raise FitWriteError("full GPX distance requires replacement coordinates for every record")
    points = tuple(updates[r.index] for r in records)
    distances = tuple(
        point.course_distance_m for point in points if point.course_distance_m is not None
    )
    if (
        len(distances) != len(points)
        or distances[0] != 0
        or any(not isfinite(d) for d in distances)
        or any(b < a for a, b in pairwise(distances))
    ):
        raise FitWriteError("invalid cumulative GPX distance")
    requests = [
        _record_request(
            record,
            "distance",
            round(distance / _DISTANCE_QUANTIZATION_M),
            raw_value=True,
            category="distance",
        )
        for record, distance in zip(records, distances, strict=True)
    ]
    stamps = tuple(r.timestamp for r in records if r.timestamp is not None)
    if len(stamps) != len(records):
        raise FitWriteError("full GPX distance requires all record timestamps")
    final_summaries = {group[-1].index for group in (activity.laps, activity.sessions) if group}
    for message in (*activity.laps, *activity.sessions):
        start_time = message.fields.get("start_time")
        if not isinstance(start_time, datetime):
            continue
        end_time = _summary_end_time(message.fields, start_time)
        first = _nearest_record(stamps, start_time)
        last = _nearest_record(stamps, end_time)
        if (
            message.index in final_summaries
            and abs((stamps[-1] - end_time).total_seconds())
            <= _SUMMARY_END_ALIGNMENT_TOLERANCE_SECONDS
        ):
            last = len(stamps) - 1
        portion = points[first : last + 1]
        if not portion:
            raise FitWriteError("cannot align GPX geography with FIT summary")
        distance = distances[last] - distances[first]
        timer = _number(message.fields.get("total_timer_time"))
        measures = {"total_distance": distance}
        if timer is not None and timer > 0:
            measures.update(avg_speed=distance / timer, enhanced_avg_speed=distance / timer)
        geography = {
            "start_position_lat": portion[0].candidate_latitude,
            "start_position_long": portion[0].candidate_longitude,
            "end_position_lat": portion[-1].candidate_latitude,
            "end_position_long": portion[-1].candidate_longitude,
            "nec_lat": max(p.candidate_latitude for p in portion),
            "nec_long": max(p.candidate_longitude for p in portion),
            "swc_lat": min(p.candidate_latitude for p in portion),
            "swc_long": min(p.candidate_longitude for p in portion),
        }
        requests.extend(
            _PatchRequest(
                message.index,
                message.message_type,
                message.occurrence_index,
                key,
                value,
                raw_value,
                "summary",
            )
            for raw_value, fields in (
                (False, measures),
                (True, {k: round(v * _SEMICIRCLES_PER_DEGREE) for k, v in geography.items()}),
            )
            for key, value in fields.items()
            if key in message.stored_field_names
        )
    return tuple(requests)


def _nearest_record(stamps: tuple[datetime, ...], stamp: datetime) -> int:
    index = min(bisect_left(stamps, stamp), len(stamps) - 1)
    if index and abs(stamp - stamps[index - 1]) < abs(stamps[index] - stamp):
        return index - 1
    return index


def _summary_correction(
    activity: ActivityData,
    fields: Mapping[str | int, object],
    corrections: tuple[float, ...],
) -> float:
    start_time = fields.get("start_time")
    if not isinstance(start_time, datetime):
        raise FitWriteError("cannot align distance summary without a start timestamp")
    end_time = _summary_end_time(fields, start_time)
    end_indices = [
        record.index
        for record in activity.records
        if record.timestamp is not None and record.timestamp <= end_time
    ]
    if not end_indices:
        raise FitWriteError("distance summary ends before the first activity record")
    before_indices = [
        record.index
        for record in activity.records
        if record.timestamp is not None and record.timestamp < start_time
    ]
    correction_before = corrections[before_indices[-1]] if before_indices else 0.0
    return corrections[end_indices[-1]] - correction_before


def _summary_end_time(
    fields: Mapping[str | int, object],
    start_time: datetime,
) -> datetime:
    declared_end = fields.get("timestamp")
    elapsed_seconds = _number(fields.get("total_elapsed_time"))
    elapsed_end = (
        start_time + timedelta(seconds=elapsed_seconds)
        if elapsed_seconds is not None and elapsed_seconds >= 0.0
        else None
    )

    if isinstance(declared_end, datetime):
        if elapsed_end is None:
            if declared_end < start_time:
                raise FitWriteError("distance summary ends before its start timestamp")
            return declared_end
        alignment_error = abs((declared_end - elapsed_end).total_seconds())
        if alignment_error <= _SUMMARY_END_ALIGNMENT_TOLERANCE_SECONDS:
            return declared_end

    if elapsed_end is not None:
        return elapsed_end
    raise FitWriteError(
        "cannot align distance summary without a consistent end timestamp "
        "or non-negative total_elapsed_time"
    )


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return float(value)


def _patch_fit_bytes(
    raw_bytes: bytes,
    requests: tuple[_PatchRequest, ...],
) -> tuple[bytes, dict[str, int]]:
    patches_by_message: dict[int, list[_PatchRequest]] = {}
    for request in requests:
        patches_by_message.setdefault(request.message_index, []).append(request)
    patched = bytearray(raw_bytes)
    applied_requests: set[tuple[int, str]] = set()
    category_counts: dict[str, int] = {}
    data_message_index = 0
    header_count = 0
    crc_offsets: list[int] = []
    # Offsets stay in the original stream until every in-place patch is complete.
    expansions: list[tuple[int, int, bytes, bytes, bytes, int]] = []

    try:
        with CompatibleFitReader(raw_bytes) as reader:
            for frame in reader:
                if isinstance(frame, fitdecode.FitHeader):
                    header_count += 1
                elif isinstance(frame, fitdecode.FitCRC):
                    crc_offsets.append(int(frame.chunk.offset))
                elif isinstance(frame, fitdecode.FitDataMessage):
                    additions: list[_PatchRequest] = []
                    for request in patches_by_message.get(data_message_index, ()):
                        _apply_request(patched, frame, request, applied_requests, category_counts)
                        if (request.message_index, request.field_name) not in applied_requests:
                            additions.append(request)
                    if additions:
                        definition, original, values, native_size = _coordinate_extension(
                            frame, additions
                        )
                        offset = int(frame.chunk.offset)
                        expansions.append(
                            (
                                offset,
                                len(frame.chunk.bytes),
                                definition,
                                original,
                                values,
                                native_size,
                            )
                        )
                        for request in additions:
                            applied_requests.add((request.message_index, request.field_name))
                            category_counts[request.category] = (
                                category_counts.get(request.category, 0) + 1
                            )
                        category_counts["coordinate_added"] = category_counts.get(
                            "coordinate_added", 0
                        ) + sum(request.category == "coordinate" for request in additions)
                        category_counts["definition_added"] = (
                            category_counts.get("definition_added", 0) + 2
                        )
                    data_message_index += 1
    except Exception as error:
        raise FitWriteError(f"cannot patch original FIT structure: {error}") from error

    if header_count != 1 or crc_offsets != [len(raw_bytes) - 2]:
        raise FitWriteError("writer supports exactly one FIT container with one footer CRC")
    expected_requests = {(request.message_index, request.field_name) for request in requests}
    missing_requests = expected_requests - applied_requests
    if missing_requests:
        missing = ", ".join(f"message {index}.{name}" for index, name in sorted(missing_requests))
        raise FitWriteError(f"required FIT fields are absent: {missing}")
    if expansions:
        parts: list[bytes] = []
        cursor = 0
        for offset, size, definition, original, values, native_size in expansions:
            # Restore immediately: other records sharing this local ID must retain
            # their original schema and payload.
            parts.append(bytes(patched[cursor:offset]))
            parts.append(definition)
            parts.append(bytes(patched[offset : offset + 1 + native_size]))
            parts.append(values)
            parts.append(bytes(patched[offset + 1 + native_size : offset + size]))
            parts.append(original)
            cursor = offset + size
        parts.append(bytes(patched[cursor:]))
        patched = bytearray(b"".join(parts))
        header_size = patched[0]
        if header_size not in (12, 14):
            raise FitWriteError("schema expansion requires a 12- or 14-byte FIT header")
        patched[4:8] = (len(patched) - header_size - 2).to_bytes(4, "little")
        if header_size == 14:
            patched[12:14] = compute_crc(patched[:12]).to_bytes(2, "little")
    patched[-2:] = compute_crc(patched[:-2]).to_bytes(2, byteorder="little")
    return bytes(patched), category_counts


def _coordinate_extension(
    frame: object, requests: list[_PatchRequest]
) -> tuple[bytes, bytes, bytes, int]:
    """Append only known native coordinate/height fields before developer payload.

    FIT definitions use a one-byte field count and three-byte native descriptors.
    Neither the original definition nor existing payload bytes are re-encoded.
    """
    definition = frame.def_mesg  # type: ignore[attr-defined]
    original = bytes(definition.chunk.bytes)
    fields = definition.field_defs
    field_numbers = {field.def_num for field in fields}
    known_fields = {
        ("coordinate", "position_lat"): (0, 0x85),
        ("coordinate", "position_long"): (1, 0x85),
        ("altitude", "enhanced_altitude"): (78, 0x86),  # scale 5, offset 500 m
        ("distance", "distance"): (5, 0x86),  # centimetres
    }
    descriptors = bytearray()
    values = bytearray()
    for request in requests:
        specification = known_fields.get((request.category, request.field_name))
        if (
            frame.name != "record"  # type: ignore[attr-defined]
            or specification is None
            or (number := specification[0]) in field_numbers
            or not request.raw_value
        ):
            raise FitWriteError(f"cannot add FIT field {request.message_type}.{request.field_name}")
        unsigned = specification[1] == 0x86
        minimum = 0 if unsigned else -0x80000000
        maximum = 0xFFFFFFFE if unsigned else 0x7FFFFFFE
        if not minimum <= request.value <= maximum:
            raise FitWriteError("native FIT field value is outside encodable range")
        field_numbers.add(number)
        descriptors.extend((number, 4, specification[1]))
        values.extend(
            struct.pack(
                f"{definition.endian}{'I' if unsigned else 'i'}",
                round(request.value),
            )
        )
    count = len(fields) + len(requests)
    if count > 255:
        raise FitWriteError("native extension exceeds FIT field count limit")
    boundary = 6 + 3 * len(fields)
    expanded = original[:5] + bytes((count,)) + original[6:boundary]
    expanded += bytes(descriptors) + original[boundary:]
    return expanded, original, bytes(values), sum(int(field.size) for field in fields)


def _apply_request(
    patched: bytearray,
    frame: object,
    request: _PatchRequest,
    applied_requests: set[tuple[int, str]],
    category_counts: dict[str, int],
) -> None:
    if str(frame.name) != request.message_type:  # type: ignore[attr-defined]
        raise FitWriteError(
            f"message {request.message_index} type changed from "
            f"{request.message_type} to {frame.name}"  # type: ignore[attr-defined]
        )
    if int(frame.chunk.index) < 0:  # type: ignore[attr-defined]
        raise FitWriteError("FIT frame has no stable raw chunk")
    field_data = next(
        (
            field
            for field in frame.fields  # type: ignore[attr-defined]
            if field.field_def is not None
            and not field.field_def.is_dev
            and field.name == request.field_name
        ),
        None,
    )
    if field_data is None:
        return
    field_definition = field_data.field_def
    if field_definition.size != field_definition.base_type.size:
        raise FitWriteError(
            f"cannot patch non-scalar field {request.message_type}.{request.field_name}"
        )
    if request.category == "altitude":
        field = field_data.field
        expected_type = "uint16" if request.field_name == "altitude" else "uint32"
        if (
            field is None
            or field_definition.base_type.name != expected_type
            or getattr(field, "scale", None) != 5
            or getattr(field, "offset", None) != 500
        ):
            raise FitWriteError("FIT altitude field semantics are not the standard profile")
    if (
        request.category == "distance"
        and request.raw_value
        and (
            field_definition.base_type.name != "uint32"
            or getattr(field_data.field, "scale", None) != 100
            or getattr(field_data.field, "offset", None) not in (None, 0)
        )
    ):
        raise FitWriteError("FIT distance field semantics are not the standard profile")
    payload_offset = int(frame.chunk.offset) + 1  # type: ignore[attr-defined]
    for definition in frame.def_mesg.all_field_defs:  # type: ignore[attr-defined]
        if definition is field_definition:
            break
        payload_offset += int(definition.size)
    encoded = _encode_field(frame, field_data, request)
    original = bytes(patched[payload_offset : payload_offset + len(encoded)])
    applied_requests.add((request.message_index, request.field_name))
    if original == encoded:
        return
    patched[payload_offset : payload_offset + len(encoded)] = encoded
    category_counts[request.category] = category_counts.get(request.category, 0) + 1


def _encode_field(frame: object, field_data: object, request: _PatchRequest) -> bytes:
    field_definition = field_data.field_def  # type: ignore[attr-defined]
    value: int | float = request.value
    if not request.raw_value:
        field = field_data.field  # type: ignore[attr-defined]
        if field is None:
            raise FitWriteError(
                f"cannot encode unknown field {request.message_type}.{request.field_name}"
            )
        offset = getattr(field, "offset", None)
        scale = getattr(field, "scale", None)
        if offset:
            value += offset
        if scale:
            value *= scale
    base_type = field_definition.base_type
    if not base_type.name.startswith("float"):
        value = round(value)
    try:
        return struct.pack(f"{frame.def_mesg.endian}{base_type.fmt}", value)  # type: ignore[attr-defined]
    except (OverflowError, struct.error) as error:
        raise FitWriteError(
            f"value for {request.message_type}.{request.field_name} is not encodable"
        ) from error
