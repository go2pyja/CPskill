"""Timing rules for layout-first VP jobs. Keep action times separate from booked seconds."""

from decimal import ROUND_HALF_UP, Decimal
from itertools import accumulate, pairwise


def rounded_schedule(state):
    """Pinned tasks still use their original scheduling instructions."""
    refs = state.get("creative_references") or {}
    source = refs.get("skill.take-segment-prompts", {}).get("source_file")
    if source in {"take-segment-prompts/SKILL.md", "take-segment-prompts/vp-direct-whole-seconds.md"}:
        return False
    if not source and ("skill.location-segment-prompts" in refs or "skill.segment-prompt-authoring" in refs):
        return False
    options = state.get("request", {}).get("production", {})
    return not (options.get("generated_segment_duration_seconds") or options.get("total_duration_seconds"))


def round_seconds(seconds: Decimal) -> int:
    """Round once, after summing the director's decimal estimates, including exact .5 ties."""
    return int(seconds.to_integral_value(rounding=ROUND_HALF_UP))


def shot_endpoints(group, shots, supplied):
    """Use the booked end, keeping internal cut times in the director's shot order."""
    from .artifacts import ArtifactError

    ends = list(accumulate(Decimal(str(shots[key][1].estimated_seconds)) for key in group.shot_ids))
    if supplied is not None:
        if len(supplied) != len(ends) or any(a >= b for a, b in pairwise(supplied)):
            raise ArtifactError("shot_end_seconds must give one increasing endpoint per director shot")
        cuts = [Decimal(str(t)) for t in supplied[:-1]]
    else:
        cuts = ends[:-1]
    duration = group.request_seconds
    if cuts and cuts[-1] >= duration:
        # A very short last beat might disappear on rounding down. Preserve relative
        # durations in this case only. Never move a custom cut past the booked end.
        if cuts != ends[:-1] or round_seconds(ends[-1]) != duration:
            raise ArtifactError("shot_end_seconds: internal cuts must precede the booked end")
        cuts = [t * duration / ends[-1] for t in cuts]
    return [float(t) for t in cuts] + [float(duration)]
