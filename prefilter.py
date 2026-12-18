"""Conservative, playlist-only detection of short ad breaks."""

from dataclasses import dataclass
from fractions import Fraction
from itertools import groupby

FRAME_RATES = (
    Fraction(24000, 1001),
    Fraction(24),
    Fraction(25),
    Fraction(30000, 1001),
    Fraction(30),
    Fraction(50),
    Fraction(60000, 1001),
    Fraction(60),
)


@dataclass(frozen=True)
class Segment:
    index: int
    url: str
    duration: Fraction | None
    group: int


def matches_fps(duration: Fraction, fps: Fraction) -> bool:
    frames = duration * fps
    return abs(frames - round(frames)) < Fraction(1, 10000)


def group_rate(group: list[Segment]) -> Fraction | None:
    """Find a common frame rate, treating integer multiples as compatible."""
    candidates = list(FRAME_RATES)
    for segment in group:
        if segment.duration is None or segment.duration <= 0:
            return None
        candidates = [fps for fps in candidates if matches_fps(segment.duration, fps)]
        if not candidates:
            return None
    lowest = candidates[0]
    if all(fps % lowest == 0 for fps in candidates):
        return lowest
    return None


def prefilter(segments: list[Segment]) -> tuple[Fraction, list[Segment]] | None:
    """Return the main FPS and ads only if all transitions can be explained."""
    groups = [list(items) for _, items in groupby(segments, key=lambda s: s.group)]
    if len(groups) < 3:
        return None

    rates = [group_rate(group) for group in groups]
    if None in rates:
        return None
    first = rates[0]
    # Use the higher rate when a group requires it, e.g. 30 and 60 fps.
    main = max(rate for rate in rates if rate % first == 0 or first % rate == 0)
    ads = []
    for i, (group, rate) in enumerate(zip(groups, rates)):
        if main % rate == 0:
            continue
        if (
            i == len(groups) - 1
            or main % rates[i - 1] != 0
            or main % rates[i + 1] != 0
            or sum(s.duration for s in group) > 60
        ):
            return None
        ads.extend(group)

    if not ads or 2 * sum(s.duration for s in ads) >= sum(s.duration for s in segments):
        return None
    return main, ads
