"""Independent, bounded GPX reconstruction of course-independent geometry gaps."""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass, replace
from hashlib import sha256
from itertools import groupby, pairwise, product
from math import cos, isclose, isfinite, radians

from warpbuster.config import CourseReconstructionConfig, IntegrityConfig, IntegrityProfile
from warpbuster.geo import geodesic_distance_m
from warpbuster.models.activity import ActivityData, ActivityRecord
from warpbuster.models.integrity import (
    IntegrityConfidence,
    IntegrityReport,
    TransitionClassification,
)
from warpbuster.models.reconstruction import (
    AllocationMethod,
    CandidateCoordinate,
    CoordinateDisposition,
    CoordinateState,
    CourseAnchorMatch,
    CourseData,
    CourseDirection,
    CoursePathProvenance,
    CourseSegment,
    GapOrigin,
    GapRepairPlan,
    LocalAlignmentEvidence,
    MissingCourseRunKind,
    ReconstructionGap,
    RepairPlan,
    RepairPlanStatus,
    UnresolvedGap,
)
from warpbuster.models.reconstruction import (
    ReconstructionReason as Reason,
)
from warpbuster.reconstruction.gaps import (
    CONFIDENCE_RANK,
    coordinate_mask,
    has_position,
    inventory_gaps,
    position_fields_patchable,
)
from warpbuster.reconstruction.geometry import (
    _interpolate_coordinate,
    _project_onto_edge,
    _wrapped_longitude_delta,
)
from warpbuster.reconstruction.signals import (
    allocate_signal_progress,
    qualify_distance,
    qualify_speed,
)
from warpbuster.reconstruction.timing import (
    AllocationClock,
    TimerTimeline,
    activity_clock,
    allocation_clock,
    timer_timeline,
)

_METRES_PER_DEGREE = 111_195.0


class _LimitReached(Exception):
    def __init__(self, reason: Reason) -> None:
        super().__init__(reason.value)
        self.reason = reason


@dataclass(frozen=True)
class _AnchorOption:
    match: CourseAnchorMatch
    direction: CourseDirection
    score: float
    evidence: LocalAlignmentEvidence


@dataclass(frozen=True)
class _Path:
    before: CourseAnchorMatch
    after: CourseAnchorMatch
    direction: CourseDirection
    score: float
    alignment_contexts: tuple[LocalAlignmentEvidence, ...]
    signal_penalty_m: float = 0.0

    @property
    def span(self) -> float:
        return abs(self.after.course_distance_m - self.before.course_distance_m)

    @property
    def length(self) -> float:
        return self.span + self.before.anchor_distance_m + self.after.anchor_distance_m


class _CourseIndex:
    """Reuse edge bounding boxes, projections and chainage arrays across local gaps."""

    def __init__(self, course: CourseData, config: CourseReconstructionConfig):
        self.course = course
        self.source_hash = sha256(course.raw_bytes).hexdigest()
        self.config = config
        self.segments = {segment.index: segment for segment in course.segments}
        self.chainages = {
            segment.index: tuple(point.cumulative_distance_m for point in segment.points)
            for segment in course.segments
        }
        self.edges = tuple(
            (segment.index, a, b, min(a.latitude, b.latitude), max(a.latitude, b.latitude))
            for segment in course.segments
            for a, b in pairwise(segment.points)
        )
        self.cache: dict[int, tuple[CourseAnchorMatch, ...]] = {}

    def matches(self, record: ActivityRecord) -> tuple[CourseAnchorMatch, ...]:
        if record.index in self.cache:
            return self.cache[record.index]
        if record.latitude is None or record.longitude is None:
            return ()
        radius = self.config.anchor_match_tolerance_m / _METRES_PER_DEGREE
        longitude_scale = abs(cos(radians(record.latitude)))
        matches = []
        for segment_index, a, b, min_lat, max_lat in self.edges:
            if not min_lat - radius <= record.latitude <= max_lat + radius:
                continue
            edge_lon = _wrapped_longitude_delta(b.longitude, a.longitude)
            point_lon = _wrapped_longitude_delta(record.longitude, a.longitude)
            # Longitude bounds are advisory at the poles; exact distance still decides.
            if longitude_scale > 0 and not (
                min(0, edge_lon) - radius / longitude_scale
                <= point_lon
                <= max(0, edge_lon) + radius / longitude_scale
            ):
                continue
            fraction, lat, lon = _project_onto_edge(
                record.latitude, record.longitude, a.latitude, a.longitude, b.latitude, b.longitude
            )
            error = geodesic_distance_m(record.latitude, record.longitude, lat, lon)
            if error <= self.config.anchor_match_tolerance_m:
                matches.append(
                    CourseAnchorMatch(
                        segment_index,
                        a.point_index,
                        b.point_index,
                        fraction,
                        a.cumulative_distance_m
                        + fraction * (b.cumulative_distance_m - a.cumulative_distance_m),
                        lat,
                        lon,
                        error,
                    )
                )
        matches.sort(
            key=lambda match: (
                match.anchor_distance_m,
                match.course_segment_index,
                match.course_distance_m,
            )
        )
        distinct: list[CourseAnchorMatch] = []
        for match in matches:
            if any(
                item.course_segment_index == match.course_segment_index
                and abs(item.course_distance_m - match.course_distance_m)
                <= self.config.anchor_candidate_deduplication_m
                for item in distinct
            ):
                continue
            distinct.append(match)
            if len(distinct) > self.config.maximum_anchor_candidates:
                raise _LimitReached(Reason.ANCHOR_CANDIDATE_LIMIT)
        result = tuple(distinct)
        self.cache[record.index] = result
        return result

    def position(self, segment_index: int, chainage: float) -> tuple[float, float]:
        segment = self.segments[segment_index]
        clamped = min(segment.length_m, max(0.0, chainage))
        end = min(
            len(segment.points) - 1, max(1, bisect_right(self.chainages[segment_index], clamped))
        )
        a, b = segment.points[end - 1], segment.points[end]
        length = b.cumulative_distance_m - a.cumulative_distance_m
        fraction = (clamped - a.cumulative_distance_m) / length if length > 0 else 0.0
        return _interpolate_coordinate(a.latitude, a.longitude, b.latitude, b.longitude, fraction)


def build_repair_plan(
    activity: ActivityData,
    integrity: IntegrityReport,
    course: CourseData | None = None,
    config: CourseReconstructionConfig | None = None,
    *,
    fill_missing_from_course: bool = False,
    minimum_invalidation_confidence: IntegrityConfidence = IntegrityConfidence.HIGH,
) -> RepairPlan:
    """Plan all gaps from the original snapshot, with independent invalidation policy."""
    config = config or CourseReconstructionConfig()
    mask = coordinate_mask(activity, integrity, minimum_invalidation_confidence)
    gaps = inventory_gaps(activity, mask)
    index = _CourseIndex(course, config) if course is not None else None
    coordinate_free = (
        len(gaps) == 1
        and gaps[0].kind is MissingCourseRunKind.WHOLE_ACTIVITY
        and all(r.latitude is None and r.longitude is None for r in activity.records)
        and not any(
            message.fields.get(field) is not None
            for message in (*activity.sessions, *activity.laps)
            for field in (
                "start_position_lat",
                "start_position_long",
                "end_position_lat",
                "end_position_long",
                "nec_lat",
                "nec_long",
                "swc_lat",
                "swc_long",
            )
        )
    )
    transitions = {
        (item.from_record_index, item.to_record_index): item.classification
        for item in integrity.transitions
    }
    timeline = timer_timeline(activity)
    blackout = (
        _full_blackout(activity, mask, index, config, integrity, timeline)
        if fill_missing_from_course and index is not None
        else None
    )
    candidates = []
    unresolved = []
    if blackout is not None:
        mask, candidate = blackout
        gaps = (candidate.interval,)
        candidates.append(candidate)
    for number, gap in enumerate(gaps if blackout is None else ()):
        start = gap.anchor_before_record_index
        end = gap.anchor_after_record_index
        clock = allocation_clock(
            activity.records[
                (start if start is not None else gap.start_record_index) : (
                    end if end is not None else gap.end_record_index
                )
                + 1
            ],
            timeline.pauses,
            open_starts=timeline.open_starts,
        )
        reason = (
            Reason.RECONSTRUCTION_INTERVAL_LIMIT_EXCEEDED
            if number >= config.maximum_reconstruction_intervals
            else gap.reasons[0]
            if gap.reasons
            else Reason.NO_COURSE
            if index is None
            else Reason.MISSING_COMPLETION_DISABLED
            if not fill_missing_from_course
            and not coordinate_free
            and (gap.original_missing_count or gap.kind is not MissingCourseRunKind.INTERNAL)
            else Reason.GAP_RECORD_LIMIT
            if gap.record_count > config.missing_completion_max_run_records
            else Reason.POSITION_FIELDS_UNPATCHABLE
            if not position_fields_patchable(activity, gap)
            else None
        )
        if reason is not None:
            unresolved.append(UnresolvedGap(gap, (reason,), timing=clock.audit if clock else None))
            continue
        assert index is not None
        result = (
            _reconstruct_coordinate_free(activity, gap, index, config, integrity.config, clock)
            if coordinate_free
            else _reconstruct_gap(
                activity, mask, transitions, gap, index, config, integrity.config, clock=clock
            )
        )
        if isinstance(result, GapRepairPlan):
            candidates.append(result)
        else:
            unresolved.append(replace(result, timing=clock.audit if clock else None))
    invalidations = any(item.state is CoordinateState.INVALIDATED for item in mask)
    changes_available = bool(candidates or invalidations or integrity.distance_spike_evidence)
    status = (
        RepairPlanStatus.PARTIAL
        if changes_available and unresolved
        else RepairPlanStatus.READY
        if changes_available
        else RepairPlanStatus.REFUSED
        if gaps
        else RepairPlanStatus.NOT_NEEDED
    )
    return RepairPlan(
        activity_path=activity.preservation.source_path,
        course_path=course.source_path if course is not None else None,
        status=status,
        confidence=min(
            (
                *(item.confidence for item in candidates),
                *(item.confidence for item in integrity.distance_spike_evidence),
            ),
            key=CONFIDENCE_RANK.__getitem__,
            default=IntegrityConfidence.LOW,
        ),
        detected_interval_count=len(integrity.corrupted_intervals),
        interval_plans=tuple(candidates),
        unresolved_intervals=(),
        reasons=(
            Reason.SOME_INTERVALS_UNRESOLVED
            if status is RepairPlanStatus.PARTIAL
            else Reason.ALL_INTERVALS_READY
            if status is RepairPlanStatus.READY
            else Reason.NO_CORRUPTED_INTERVALS
            if status is RepairPlanStatus.NOT_NEEDED
            else Reason.NO_INTERVAL_READY,
        ),
        timestamps_unchanged=True,
        trusted_records_unchanged=True,
        output_written=False,
        missing_completion_enabled=fill_missing_from_course,
        coordinate_mask=mask,
        gaps=gaps,
        unresolved_gaps=tuple(unresolved),
        minimum_invalidation_confidence=minimum_invalidation_confidence,
        maximum_new_transition_speed_mps=config.missing_completion_max_connector_speed_mps,
        distance_spike_repairs=integrity.distance_spike_evidence if blackout is None else (),
    )


def _full_blackout(
    activity: ActivityData,
    mask: tuple[CoordinateDisposition, ...],
    index: _CourseIndex,
    config: CourseReconstructionConfig,
    integrity: IntegrityReport,
    timeline: TimerTimeline,
) -> tuple[tuple[CoordinateDisposition, ...], GapRepairPlan] | None:
    records = activity.records
    integrity_config = integrity.config
    if (
        not 2 <= len(records) <= config.missing_completion_max_run_records
        or len(index.course.segments) != 1
        or (
            all(item.state is not CoordinateState.ORIGINAL_MISSING for item in mask)
            and any(item.state is CoordinateState.PRESERVED for item in mask)
        )
        or any(r.continuity_id != records[0].continuity_id for r in records)
        or any((r.latitude is None) != (r.longitude is None) for r in records)
    ):
        return None
    clock = allocation_clock(records, timeline.pauses, open_starts=timeline.open_starts)
    if clock is None or clock.audit.open_pause:
        return None
    segment = index.course.segments[0]
    if segment.length_m < config.minimum_course_span_m:
        return None
    normal_run = 0
    for transition in integrity.transitions:
        before, after = transition.from_record_index, transition.to_record_index
        if (
            after == before + 1
            and transition.classification is TransitionClassification.NORMAL
            and mask[before].state is CoordinateState.PRESERVED
            and mask[after].state is CoordinateState.PRESERVED
        ):
            normal_run += 1
            if normal_run >= integrity_config.tail_anchor_min_normal_transitions:
                # A stable observed run can belong to a real activity paired with the wrong GPX.
                return None
        else:
            normal_run = 0
    speed = integrity_config.absolute_impossible_speed_mps
    if speed is not None and integrity_config.profile is IntegrityProfile.RUNNING:
        speed = min(speed, config.full_blackout_running_max_speed_mps)
    budget = integrity_config.tail_position_error_budget_m
    replacement = list(mask)
    bounds = ((records[0], _endpoint(segment, False)), (records[-1], _endpoint(segment, True)))
    for record, item in zip(records, mask, strict=True):
        if item.state is not CoordinateState.PRESERVED:
            continue
        # A stopped FIT timer does not prove that the athlete could not move.
        if speed is None or not _unreachable_from_bounds(record, bounds, speed, budget):
            return None
        replacement[record.index] = replace(
            item,
            state=CoordinateState.COURSE_REPLACEMENT,
            anchor_eligible=False,
            reasons=(Reason.FULL_GNSS_BLACKOUT,),
        )
    replacement_mask = tuple(replacement)
    (gap,) = inventory_gaps(activity, replacement_mask)
    # Keep GPX-conditioned replacements separate from independently invalidated points.
    gap = replace(
        gap,
        invalidated_count=sum(
            item.state is CoordinateState.INVALIDATED for item in replacement_mask
        ),
    )
    if not position_fields_patchable(activity, gap):
        return None
    candidate = _reconstruct_coordinate_free(
        activity, gap, index, config, integrity_config, clock, full_blackout=True
    )
    if isinstance(candidate, UnresolvedGap):
        return None
    assert candidate.provenance is not None
    return replacement_mask, replace(
        candidate,
        provenance=replace(
            candidate.provenance,
            endpoint_reachability_speed_mps=speed,
            endpoint_reachability_error_budget_m=budget,
        ),
    )


def _reconstruct_coordinate_free(
    activity: ActivityData,
    gap: ReconstructionGap,
    index: _CourseIndex,
    config: CourseReconstructionConfig,
    integrity_config: IntegrityConfig,
    clock: AllocationClock | None,
    *,
    full_blackout: bool = False,
) -> GapRepairPlan | UnresolvedGap:
    """Assume one full forward traversal, without manufacturing observed anchors."""
    if len(index.course.segments) != 1:
        return UnresolvedGap(gap, (Reason.LOCAL_COURSE_MATCH_AMBIGUOUS,))
    if clock is None:
        return UnresolvedGap(gap, (Reason.TIMING_UNUSABLE,))
    distance = qualify_distance(activity.records, integrity_config)
    if not full_blackout and distance.status != "plausible":
        return UnresolvedGap(gap, (Reason.OBSERVED_DISTANCE_INCONSISTENT,))
    segment = index.course.segments[0]
    observed = distance.cumulative[-1] if distance.cumulative else 0
    error = abs(segment.length_m - observed)
    ratio = error / observed if observed else 0
    threshold = config.coordinate_free_max_distance_ratio_error
    # Decimal FIT distances and geodesic lengths can round across an inclusive boundary.
    if not full_blackout and ratio > threshold and not isclose(ratio, threshold):
        return UnresolvedGap(gap, (Reason.OBSERVED_DISTANCE_INCONSISTENT,))
    if segment.length_m < config.minimum_course_span_m:
        return UnresolvedGap(gap, (Reason.LOCAL_DISTANCE_INCONSISTENT,))
    path = _Path(
        _endpoint(segment, False), _endpoint(segment, True), CourseDirection.FORWARD, 0.0, ()
    )
    candidate = _allocate_path(
        activity,
        gap,
        path,
        index,
        (),
        config
        if full_blackout
        else replace(
            config,
            signal_distance_absolute_tolerance_m=max(
                config.signal_distance_absolute_tolerance_m, error
            ),
        ),
        integrity_config,
        clock=clock,
        normalize_to_path=full_blackout,
    )
    if isinstance(candidate, Reason):
        return UnresolvedGap(gap, (candidate,))
    assert candidate.provenance is not None
    if full_blackout:
        return replace(
            candidate,
            reasons=(Reason.WHOLE_COURSE_ASSUMPTION, Reason.FULL_GNSS_BLACKOUT),
            preserve_recorded_distance=False,
            dependent_fields_to_recalculate=(
                "record.distance",
                "lap.total_distance",
                "lap.avg_speed",
                "lap.start_position",
                "lap.end_position",
                "session.total_distance",
                "session.avg_speed",
                "session.start_position",
                "session.end_position",
                "session.coordinate_bounds",
            ),
            provenance=replace(
                candidate.provenance,
                endpoint_source="whole_course_assumption",
                signal_quality="estimated",
            ),
        )
    if candidate.provenance.allocation_method is not AllocationMethod.RECORDED_DISTANCE:
        return UnresolvedGap(gap, (Reason.ACTIVE_TIME_TRAVERSAL_IMPLAUSIBLE,))
    return replace(
        candidate,
        confidence=IntegrityConfidence.MEDIUM,
        reasons=(Reason.WHOLE_COURSE_ASSUMPTION, Reason.RECORDED_DISTANCE_PRESERVED),
        provenance=replace(candidate.provenance, endpoint_source="whole_course_assumption"),
    )


def apply_course_gap_fallback(
    activity: ActivityData,
    integrity: IntegrityReport,
    plan: RepairPlan,
    course: CourseData,
    config: CourseReconstructionConfig,
) -> RepairPlan:
    """Bridge unresolved gaps only if all intervening fixes violate physical reachability."""
    speed = integrity.config.absolute_impossible_speed_mps
    if len(plan.unresolved_gaps) < 2 or speed is None:
        return plan
    index = _CourseIndex(course, config)
    mask = list(plan.coordinate_mask)
    gaps = {gap.start_record_index: gap for gap in plan.gaps}
    unresolved = {item.interval.gap_id: item for item in plan.unresolved_gaps}
    candidates = list(plan.interval_plans)
    transitions = {
        (item.from_record_index, item.to_record_index): item.classification
        for item in integrity.transitions
    }
    timeline = timer_timeline(activity)
    attempts = 0
    for _, component in groupby(activity.records, key=lambda record: record.continuity_id):
        block = tuple(component)
        boundaries = (
            None,
            *(record.index for record in block if mask[record.index].anchor_eligible),
            None,
        )
        for left, right in pairwise(boundaries):
            if left is None and (right is None or block[0].index != 0):
                continue
            if right is None and block[-1].index != len(activity.records) - 1:
                continue
            start = left + 1 if left is not None else block[0].index
            end = right - 1 if right is not None else block[-1].index
            parts = [gaps[i] for i in range(start, end + 1) if i in gaps]
            if len(parts) < 2 or any(part.gap_id not in unresolved for part in parts):
                continue
            if any(
                Reason.RECONSTRUCTION_INTERVAL_LIMIT_EXCEEDED in unresolved[part.gap_id].reasons
                for part in parts
            ):
                continue
            if (
                any(part.reasons for part in parts)
                or end - start + 1 > config.missing_completion_max_run_records
            ):
                continue
            if attempts >= config.maximum_reconstruction_intervals:
                break
            attempts += 1
            original_missing = sum(part.original_missing_count for part in parts)
            gap = replace(
                parts[0],
                gap_id=f"gap-{start}-{end}",
                start_record_index=start,
                end_record_index=end,
                start_timestamp=activity.records[start].timestamp,
                end_timestamp=activity.records[end].timestamp,
                kind=MissingCourseRunKind.PREFIX
                if left is None
                else (
                    MissingCourseRunKind.SUFFIX if right is None else MissingCourseRunKind.INTERNAL
                ),
                origin=GapOrigin.MIXED if original_missing else GapOrigin.INVALIDATED,
                anchor_before_record_index=left,
                anchor_after_record_index=right,
                original_missing_count=original_missing,
                invalidated_count=sum(part.invalidated_count for part in parts),
            )
            if not position_fields_patchable(activity, gap):
                continue
            clock = allocation_clock(
                activity.records[
                    (left if left is not None else start) : (right if right is not None else end)
                    + 1
                ],
                timeline.pauses,
                open_starts=timeline.open_starts,
            )
            candidate = _reconstruct_gap(
                activity,
                plan.coordinate_mask,
                transitions,
                gap,
                index,
                config,
                integrity.config,
                clock=clock,
            )
            if isinstance(candidate, UnresolvedGap):
                if right is None and any(
                    reason in candidate.reasons
                    for reason in (
                        Reason.COURSE_TRAVERSAL_IMPLAUSIBLE,
                        Reason.ACTIVE_TIME_TRAVERSAL_IMPLAUSIBLE,
                    )
                ):
                    previous = unresolved[parts[-1].gap_id]
                    unresolved[parts[-1].gap_id] = replace(previous, reasons=candidate.reasons)
                continue
            provenance = candidate.provenance
            assert provenance is not None
            if provenance.allocation_method is AllocationMethod.TIMESTAMPS:
                continue
            positioned = [
                activity.records[i]
                for i in range(start, end + 1)
                if mask[i].state is CoordinateState.PRESERVED
            ]
            bounds = (
                (activity.records[start], provenance.anchor_before)
                if left is None
                else (activity.records[left], None),
                (activity.records[end], provenance.anchor_after)
                if right is None
                else (activity.records[right], None),
            )
            if not all(
                _unreachable_from_bounds(
                    record, bounds, speed, integrity.config.tail_position_error_budget_m
                )
                for record in positioned
            ):
                continue
            for record in positioned:
                mask[record.index] = replace(
                    mask[record.index],
                    state=CoordinateState.COURSE_REPLACEMENT,
                    reasons=(Reason.COURSE_GAP_FALLBACK,),
                )
            for part in parts:
                del gaps[part.start_record_index]
                del unresolved[part.gap_id]
            gaps[start] = gap
            candidates.append(
                replace(
                    candidate,
                    confidence=IntegrityConfidence.MEDIUM,
                    reasons=(*candidate.reasons, Reason.COURSE_GAP_FALLBACK),
                )
            )
    if len(candidates) == len(plan.interval_plans):
        return replace(plan, unresolved_gaps=tuple(unresolved.values()))
    ordered = tuple(sorted(candidates, key=lambda candidate: candidate.interval.start_record_index))
    return replace(
        plan,
        coordinate_mask=tuple(mask),
        gaps=tuple(gaps[start] for start in sorted(gaps)),
        interval_plans=ordered,
        unresolved_gaps=tuple(unresolved.values()),
        status=RepairPlanStatus.PARTIAL if unresolved else RepairPlanStatus.READY,
        reasons=(Reason.SOME_INTERVALS_UNRESOLVED if unresolved else Reason.ALL_INTERVALS_READY,),
        confidence=min(
            (candidate.confidence for candidate in ordered), key=CONFIDENCE_RANK.__getitem__
        ),
    )


def _unreachable_from_bounds(
    record: ActivityRecord,
    bounds: tuple[tuple[ActivityRecord, CourseAnchorMatch | None], ...],
    speed: float,
    error_budget_m: float,
) -> bool:
    if record.timestamp is None or record.latitude is None or record.longitude is None:
        return False
    for anchor, endpoint in bounds:
        latitude = endpoint.latitude if endpoint is not None else anchor.latitude
        longitude = endpoint.longitude if endpoint is not None else anchor.longitude
        if anchor.timestamp is None or latitude is None or longitude is None:
            continue
        elapsed = abs((anchor.timestamp - record.timestamp).total_seconds())
        if geodesic_distance_m(record.latitude, record.longitude, latitude, longitude) > (
            speed * elapsed + error_budget_m
        ):
            return True
    return False


def _context(
    activity: ActivityData,
    mask: tuple[CoordinateDisposition, ...],
    transitions: dict[tuple[int, int], TransitionClassification],
    anchor_index: int,
    side: int,
    config: CourseReconstructionConfig,
) -> tuple[ActivityRecord, ...]:
    anchor = activity.records[anchor_index]
    if not mask[anchor_index].anchor_eligible or anchor.timestamp is None:
        return ()
    records = [anchor]
    current = anchor_index
    while len(records) < config.local_alignment_max_context_records:
        following = current + side
        if not 0 <= following < len(activity.records):
            break
        record = activity.records[following]
        pair = (min(current, following), max(current, following))
        if (
            not mask[following].anchor_eligible
            or record.continuity_id != anchor.continuity_id
            or record.timestamp is None
            or abs((record.timestamp - anchor.timestamp).total_seconds())
            > config.local_alignment_max_context_seconds
            or transitions.get(pair) is not TransitionClassification.NORMAL
        ):
            break
        records.append(record)
        current = following
    return tuple(records)


def _observed_cumulative(
    records: tuple[ActivityRecord, ...],
    maximum_speed_mps: float,
) -> tuple[tuple[float, ...], str] | None:
    values = tuple(record.distance for record in records)
    if all(value is not None and isfinite(value) for value in values):
        numeric = tuple(float(value) for value in values if value is not None)
        increments = tuple(b - a for a, b in pairwise(numeric))
        if all(value >= 0 for value in increments) or all(value <= 0 for value in increments):
            cumulative = tuple(abs(value - numeric[0]) for value in numeric)
            duration = (
                abs((records[-1].timestamp - records[0].timestamp).total_seconds())
                if records[-1].timestamp is not None and records[0].timestamp is not None
                else 0.0
            )
            if (
                cumulative[-1] > 0
                and duration > 0
                and cumulative[-1] / duration <= maximum_speed_mps
            ):
                return cumulative, "recorded_distance_source_unverified"
    cumulative_geometry = [0.0]
    for a, b in pairwise(records):
        if not has_position(a) or not has_position(b):
            return None
        assert a.latitude is not None and a.longitude is not None
        assert b.latitude is not None and b.longitude is not None
        cumulative_geometry.append(
            cumulative_geometry[-1]
            + geodesic_distance_m(a.latitude, a.longitude, b.latitude, b.longitude)
        )
    return (
        (tuple(cumulative_geometry), "preserved_gps_geometry")
        if cumulative_geometry[-1] > 0
        else None
    )


def _options(
    context: tuple[ActivityRecord, ...],
    side: int,
    index: _CourseIndex,
    config: CourseReconstructionConfig,
) -> tuple[tuple[_AnchorOption, ...], Reason]:
    progression = _observed_cumulative(context, config.missing_completion_max_course_speed_mps)
    if progression is None or progression[0][-1] < config.minimum_course_span_m:
        return (), Reason.LOCAL_DISTANCE_INCONSISTENT
    cumulative, source = progression
    observed = cumulative[-1]
    options: dict[tuple[int, float, CourseDirection], _AnchorOption] = {}
    for anchor, outer in product(index.matches(context[0]), index.matches(context[-1])):
        if anchor.course_segment_index != outer.course_segment_index:
            continue
        signed_span = outer.course_distance_m - anchor.course_distance_m
        if abs(signed_span) < config.minimum_course_span_m:
            continue
        # Projection can shorten a short, laterally displaced observation window.
        # Bound that uncertainty by the measured errors at its two endpoints;
        # all intermediate observations must still fit the course below.
        error_budget = (
            observed * config.missing_alignment_max_distance_ratio_error
            + anchor.anchor_distance_m
            + outer.anchor_distance_m
        )
        if abs(observed - abs(signed_span)) > error_budget:
            continue
        errors = []
        for record, distance in zip(context, cumulative, strict=True):
            lat, lon = index.position(
                anchor.course_segment_index,
                anchor.course_distance_m + signed_span * distance / observed,
            )
            assert record.latitude is not None and record.longitude is not None
            error = geodesic_distance_m(record.latitude, record.longitude, lat, lon)
            if error > config.anchor_match_tolerance_m:
                break
            errors.append(error)
        if len(errors) != len(context):
            continue
        direction = CourseDirection.FORWARD if signed_span * side > 0 else CourseDirection.REVERSE
        option = _AnchorOption(
            anchor,
            direction,
            anchor.anchor_distance_m
            + outer.anchor_distance_m
            + abs(observed - abs(signed_span))
            + sum(errors) / len(errors),
            LocalAlignmentEvidence(
                (min(r.index for r in context), max(r.index for r in context)),
                observed,
                source,
                abs(signed_span),
                error_budget,
                max(errors),
            ),
        )
        key = (anchor.course_segment_index, anchor.course_distance_m, direction)
        if key not in options or option.score < options[key].score:
            options[key] = option
    if options:
        return tuple(options.values()), Reason.UNIQUE_COURSE_MATCH
    reason = (
        Reason.LOCAL_DISTANCE_INCONSISTENT
        if index.matches(context[0]) and index.matches(context[-1])
        else Reason.LOCAL_COURSE_MATCH_NOT_FOUND
    )
    return (), reason


def _endpoint(segment: CourseSegment, end: bool) -> CourseAnchorMatch:
    point = segment.points[-1] if end else segment.points[0]
    return CourseAnchorMatch(
        segment.index,
        len(segment.points) - 2 if end else 0,
        len(segment.points) - 1 if end else 1,
        1.0 if end else 0.0,
        segment.length_m if end else 0.0,
        point.latitude,
        point.longitude,
        0.0,
    )


def _paths(
    before: tuple[_AnchorOption, ...],
    after: tuple[_AnchorOption, ...],
    gap: ReconstructionGap,
    index: _CourseIndex,
) -> tuple[_Path, ...]:
    paths = []
    if gap.kind is MissingCourseRunKind.INTERNAL:
        for a, b in product(before, after):
            if (
                a.direction is not b.direction
                or a.match.course_segment_index != b.match.course_segment_index
            ):
                continue
            sign = 1 if a.direction is CourseDirection.FORWARD else -1
            if sign * (b.match.course_distance_m - a.match.course_distance_m) < 0:
                continue
            paths.append(
                _Path(
                    a.match,
                    b.match,
                    a.direction,
                    a.score + b.score,
                    (a.evidence, b.evidence),
                )
            )
    else:
        prefix = gap.kind is MissingCourseRunKind.PREFIX
        for option in after if prefix else before:
            forward = option.direction is CourseDirection.FORWARD
            end = forward != prefix
            # A segment endpoint is not an activity endpoint unless it also is the
            # corresponding end of the entire GPX, in the selected direction.
            segment = index.course.segments[-1] if end else index.course.segments[0]
            if option.match.course_segment_index != segment.index:
                continue
            endpoint = _endpoint(segment, end)
            paths.append(
                _Path(
                    endpoint if prefix else option.match,
                    option.match if prefix else endpoint,
                    option.direction,
                    option.score,
                    (option.evidence,),
                )
            )
    return tuple(paths)


def _reconstruct_gap(
    activity: ActivityData,
    mask: tuple[CoordinateDisposition, ...],
    transitions: dict[tuple[int, int], TransitionClassification],
    gap: ReconstructionGap,
    index: _CourseIndex,
    config: CourseReconstructionConfig,
    integrity_config: IntegrityConfig,
    *,
    clock: AllocationClock | None = None,
) -> GapRepairPlan | UnresolvedGap:
    before = (
        _context(activity, mask, transitions, gap.anchor_before_record_index, -1, config)
        if gap.anchor_before_record_index is not None
        else ()
    )
    after = (
        _context(activity, mask, transitions, gap.anchor_after_record_index, 1, config)
        if gap.anchor_after_record_index is not None
        else ()
    )
    required = max(
        config.missing_alignment_min_position_records
        if gap.kind is not MissingCourseRunKind.INTERNAL
        else 2,
        config.anchor_stability_min_normal_transitions + 1,
    )
    # Time validity is independent of the GPX branch. Reject once, before a path
    # search can exhaust its budget and obscure this definitive local failure.
    start = gap.anchor_before_record_index
    end = gap.anchor_after_record_index
    timed_records = activity.records[
        (start if start is not None else gap.start_record_index) : (
            end if end is not None else gap.end_record_index
        )
        + 1
    ]
    stamps = tuple(r.timestamp for r in timed_records if r.timestamp is not None)
    if len(stamps) != len(timed_records) or any(b <= a for a, b in pairwise(stamps)):
        return UnresolvedGap(gap, (Reason.TIMING_UNUSABLE,))
    clock = clock or activity_clock(activity, timed_records)
    if clock is None:
        return UnresolvedGap(gap, (Reason.TIMING_UNUSABLE,))
    if clock.audit.open_pause:
        return UnresolvedGap(gap, (Reason.TIMER_STATE_UNRESOLVED,))
    if clock.audit.active_seconds <= 0:
        return UnresolvedGap(gap, (Reason.NO_ACTIVE_TIME,))
    # Qualify once per gap, never once per path/context-window combination.
    signal_totals = tuple(
        signal.cumulative[-1]
        for signal in (
            qualify_distance(timed_records, integrity_config),
            qualify_speed(timed_records, integrity_config, active_deltas=clock.active_deltas),
        )
        if signal.status in {"plausible", "zero"} and signal.cumulative
    )
    contexts = [context for context in (before, after) if context]
    if (
        not contexts
        or (gap.anchor_before_record_index is not None and len(before) < required)
        or (gap.anchor_after_record_index is not None and len(after) < required)
    ):
        inspected = tuple((min(r.index for r in c), max(r.index for r in c)) for c in contexts)
        return UnresolvedGap(gap, (Reason.NO_TRUSTED_LOCAL_ANCHOR,), inspected)
    reason = Reason.LOCAL_COURSE_MATCH_NOT_FOUND
    ranges: tuple[tuple[int, int], ...] = ()
    # Nearest sufficient context first. Extend only to resolve ambiguity or lack of
    # matching information; the hard caps never move the actual edit boundaries.
    window = required
    evaluated_paths = 0
    allocations: dict[
        tuple[CourseAnchorMatch, CourseAnchorMatch, CourseDirection], GapRepairPlan | Reason
    ] = {}
    while True:
        used_before, used_after = before[:window], after[:window]
        ranges = tuple(
            (min(r.index for r in c), max(r.index for r in c))
            for c in (used_before, used_after)
            if c
        )
        try:
            before_options, before_reason = (
                _options(used_before, -1, index, config) if used_before else ((), reason)
            )
            after_options, after_reason = (
                _options(used_after, 1, index, config) if used_after else ((), reason)
            )
            paths = _paths(before_options, after_options, gap, index)
            paths = tuple(_score_path_signals(path, signal_totals, config) for path in paths)
            if not paths:
                reason = (
                    before_reason
                    if used_before and not before_options
                    else after_reason
                    if used_after and not after_options
                    else Reason.LOCAL_COURSE_MATCH_NOT_FOUND
                )
            valid: list[tuple[_Path, GapRepairPlan]] = []
            for path_number, path in enumerate(sorted(paths, key=lambda item: item.score)):
                # Higher-scoring paths outside the ambiguity margin cannot change
                # the decision. Never declare uniqueness after a truncated search.
                if valid and path.score - valid[0][0].score > config.ambiguity_score_margin_m:
                    break
                key = (path.before, path.after, path.direction)
                if key not in allocations:
                    if evaluated_paths >= config.local_alignment_max_path_evaluations:
                        raise _LimitReached(Reason.PATH_EVALUATION_LIMIT)
                    evaluated_paths += 1
                    allocations[key] = _allocate_path(
                        activity, gap, path, index, ranges, config, integrity_config, clock=clock
                    )
                result = allocations[key]
                if isinstance(result, GapRepairPlan):
                    assert result.provenance is not None
                    result = replace(
                        result,
                        provenance=replace(
                            result.provenance,
                            context_ranges=ranges,
                            alignment_contexts=path.alignment_contexts,
                        ),
                    )
                    valid.append((path, result))
                elif path_number == 0:
                    reason = result
            valid.sort(
                key=lambda item: (
                    item[0].score,
                    item[0].before.course_segment_index,
                    item[0].before.course_distance_m,
                    item[0].after.course_distance_m,
                )
            )
            if valid:
                best, candidate = valid[0]
                ambiguous = any(
                    other.score - best.score <= config.ambiguity_score_margin_m
                    and not _equivalent(best, other, config)
                    for other, _candidate in valid[1:]
                )
                if not ambiguous:
                    return candidate
                reason = Reason.LOCAL_COURSE_MATCH_AMBIGUOUS
        except _LimitReached as error:
            return UnresolvedGap(gap, (error.reason,), ranges)
        if window >= max(len(before), len(after)):
            break
        window = min(window + required, max(len(before), len(after)))
    return UnresolvedGap(gap, (reason,), ranges)


def _equivalent(a: _Path, b: _Path, config: CourseReconstructionConfig) -> bool:
    return (
        a.direction is b.direction
        and a.before.course_segment_index == b.before.course_segment_index
        and abs(a.before.course_distance_m - b.before.course_distance_m)
        <= config.anchor_candidate_deduplication_m
        and abs(a.after.course_distance_m - b.after.course_distance_m)
        <= config.anchor_candidate_deduplication_m
    )


def _allocate_path(
    activity: ActivityData,
    gap: ReconstructionGap,
    path: _Path,
    index: _CourseIndex,
    ranges: tuple[tuple[int, int], ...],
    config: CourseReconstructionConfig,
    integrity_config: IntegrityConfig,
    *,
    clock: AllocationClock | None = None,
    normalize_to_path: bool = False,
) -> GapRepairPlan | Reason:
    start = (
        gap.anchor_before_record_index
        if gap.anchor_before_record_index is not None
        else gap.start_record_index
    )
    end = (
        gap.anchor_after_record_index
        if gap.anchor_after_record_index is not None
        else gap.end_record_index
    )
    records = activity.records[start : end + 1]
    if len(records) < 2 or any(record.timestamp is None for record in records):
        return Reason.TIMING_UNUSABLE
    stamps = tuple(record.timestamp for record in records if record.timestamp is not None)
    elapsed = (stamps[-1] - stamps[0]).total_seconds()
    if elapsed <= 0 or any(b <= a for a, b in pairwise(stamps)):
        return Reason.TIMING_UNUSABLE
    clock = clock or activity_clock(activity, records)
    assert clock is not None
    if clock.audit.open_pause:
        return Reason.TIMER_STATE_UNRESOLVED
    if clock.audit.active_seconds <= 0:
        return Reason.NO_ACTIVE_TIME
    if (
        clock.audit.paused_seconds
        and path.length / clock.audit.active_seconds
        > config.missing_completion_max_course_speed_mps
    ):
        return Reason.ACTIVE_TIME_TRAVERSAL_IMPLAUSIBLE
    if path.length <= 0:
        return Reason.LOCAL_DISTANCE_INCONSISTENT
    if path.length / elapsed > config.missing_completion_max_course_speed_mps:
        return Reason.COURSE_TRAVERSAL_IMPLAUSIBLE
    allocation = _fractions(
        records,
        path.length,
        config,
        integrity_config,
        clock=clock,
        normalize_to_path=normalize_to_path,
    )
    if isinstance(allocation, Reason):
        return allocation
    method, fractions, diagnostics = allocation
    if clock is not None:
        for (previous_fraction, next_fraction), active in zip(
            pairwise(fractions), clock.active_deltas, strict=True
        ):
            travelled = (next_fraction - previous_fraction) * path.length
            if (active == 0 and travelled > 0) or (
                active > 0
                and travelled / active > config.missing_completion_max_connector_speed_mps
            ):
                return Reason.ACTIVE_TIME_TRAVERSAL_IMPLAUSIBLE
    updates = []
    before_record, after_record = records[0], records[-1]
    for record, fraction in zip(records, fractions, strict=True):
        if not gap.start_record_index <= record.index <= gap.end_record_index:
            continue
        travelled = fraction * path.length
        before_connector = path.before.anchor_distance_m
        after_connector = path.after.anchor_distance_m
        if travelled < before_connector and before_connector > 0:
            assert before_record.latitude is not None and before_record.longitude is not None
            lat, lon = _interpolate_coordinate(
                before_record.latitude,
                before_record.longitude,
                path.before.latitude,
                path.before.longitude,
                travelled / before_connector,
            )
            chainage = path.before.course_distance_m
        elif travelled > before_connector + path.span and after_connector > 0:
            assert after_record.latitude is not None and after_record.longitude is not None
            lat, lon = _interpolate_coordinate(
                path.after.latitude,
                path.after.longitude,
                after_record.latitude,
                after_record.longitude,
                min(1.0, (travelled - before_connector - path.span) / after_connector),
            )
            chainage = path.after.course_distance_m
        else:
            sign = 1 if path.direction is CourseDirection.FORWARD else -1
            chainage = path.before.course_distance_m + sign * min(
                path.span, max(0.0, travelled - before_connector)
            )
            lat, lon = index.position(path.before.course_segment_index, chainage)
        updates.append(
            CandidateCoordinate(
                record.index,
                record.timestamp,
                record.latitude,
                record.longitude,
                lat,
                lon,
                chainage,
            )
        )
    override = {
        update.record_index: (update.candidate_latitude, update.candidate_longitude)
        for update in updates
    }
    for a, b in pairwise(records):
        a_lat, a_lon = override.get(a.index, (a.latitude, a.longitude))
        b_lat, b_lon = override.get(b.index, (b.latitude, b.longitude))
        if a_lat is None or a_lon is None or b_lat is None or b_lon is None:
            return Reason.NO_TRUSTED_LOCAL_ANCHOR
        assert a.timestamp is not None and b.timestamp is not None
        if (
            geodesic_distance_m(a_lat, a_lon, b_lat, b_lon)
            / (b.timestamp - a.timestamp).total_seconds()
            > config.missing_completion_max_connector_speed_mps
        ):
            return Reason.CANDIDATE_TRANSITION_IMPLAUSIBLE
    endpoint_source = "course_assumption" if gap.kind is not MissingCourseRunKind.INTERNAL else None
    high = (
        not gap.original_missing_count
        and not any(
            item.endswith(("_path_mismatch", "_allocation_implausible", "_zero"))
            for item in diagnostics
        )
        and endpoint_source is None
        and gap.invalidation_confidence is IntegrityConfidence.HIGH
        and max(path.before.anchor_distance_m, path.after.anchor_distance_m)
        <= config.high_confidence_anchor_distance_m
    )
    distance_signal = qualify_distance(records, integrity_config)
    speed_signal = qualify_speed(
        records,
        integrity_config,
        active_deltas=clock.active_deltas if clock.audit.paused_seconds else None,
    )
    preserve = not distance_signal.correction_supported
    return GapRepairPlan(
        interval=gap,
        coordinate_updates=tuple(updates),
        confidence=IntegrityConfidence.HIGH if high else IntegrityConfidence.MEDIUM,
        reasons=(
            Reason.UNIQUE_COURSE_MATCH,
            Reason.ANCHOR_CONNECTORS_PLAUSIBLE,
            Reason.COURSE_ASSUMPTION,
        ),
        reconstruction_path_distance_m=path.length,
        preserve_recorded_distance=preserve,
        dependent_fields_to_recalculate=()
        if preserve
        else (
            "record.distance",
            "lap.total_distance",
            "lap.avg_speed",
            "session.total_distance",
            "session.avg_speed",
        ),
        provenance=CoursePathProvenance(
            index.course.source_path,
            index.source_hash,
            path.direction,
            path.before,
            path.after,
            ranges,
            path.span,
            path.before.anchor_distance_m + path.after.anchor_distance_m,
            endpoint_source,
            method,
            "estimated" if method is AllocationMethod.TIMESTAMPS else "source_unverified",
            diagnostics,
            path.alignment_contexts,
            distance_signal.status,
            speed_signal.status,
            distance_signal.cumulative[-1] if distance_signal.cumulative else None,
            speed_signal.cumulative[-1] if speed_signal.cumulative else None,
            _signal_error_budget(path.length, config),
            clock.audit,
            path.signal_penalty_m,
        ),
    )


def _fractions(
    records: tuple[ActivityRecord, ...],
    length: float,
    config: CourseReconstructionConfig,
    integrity_config: IntegrityConfig,
    *,
    clock: AllocationClock | None = None,
    normalize_to_path: bool = False,
) -> tuple[AllocationMethod, tuple[float, ...], tuple[str, ...]] | Reason:
    clock = clock or allocation_clock(records, ())
    if clock is None:
        return Reason.TIMING_UNUSABLE
    return allocate_signal_progress(
        records,
        length,
        integrity_config,
        clock,
        error_budget_m=_signal_error_budget(length, config),
        maximum_speed_mps=min(
            config.missing_completion_max_course_speed_mps,
            config.missing_completion_max_connector_speed_mps,
        ),
        normalize_to_path=normalize_to_path,
    )


def _signal_error_budget(length: float, config: CourseReconstructionConfig) -> float:
    return max(
        config.signal_distance_absolute_tolerance_m,
        length * config.missing_alignment_max_distance_ratio_error,
    )


def _score_path_signals(
    path: _Path, totals: tuple[float, ...], config: CourseReconstructionConfig
) -> _Path:
    budget = _signal_error_budget(path.length, config)
    disagreement = max(
        (
            max(0.0, abs(total - path.length) - budget) / max(path.length, budget)
            for total in totals
        ),
        default=0.0,
    )
    # Speed/distance may share a GNSS source: use one capped penalty, not two votes.
    penalty = min(1.0, disagreement) * config.signal_path_score_penalty_m
    return replace(path, score=path.score + penalty, signal_penalty_m=penalty)
