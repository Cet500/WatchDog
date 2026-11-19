"""Age-based windows for one numeric series.

A window is the half-open UTC interval [bucket_start, bucket_start + bucket_seconds),
aligned to the Unix epoch. Empty windows are not stored. Coarser windows keep
min, max, sum and the number of real measurements.
"""
from .config import Stage


BATCH_PARENTS = 256


def steady_points(profile, retention_seconds):
    """How many aligned windows one series holds after the bands are full.

    `profile` starts with the raw step at age 0. Band edges must be multiples
    of the width used inside the band. A clock that is not on those edges can
    change the total by one window per band.
    """
    edges = [stage.start_age_seconds for stage in profile] + [retention_seconds]
    total = 0
    for index, stage in enumerate(profile):
        begin, end = edges[index], edges[index + 1]
        if end <= begin:
            continue
        if (end - begin) % stage.bucket_seconds != 0:
            raise ValueError('band edges are not aligned to the bucket width')
        total += (end - begin) // stage.bucket_seconds
    return total


def aggregate(parts):
    """Combine child windows. `parts` are (min, max, sum, count)."""
    usable = [part for part in parts if part[3] > 0]
    if not usable:
        return None
    return (
        min(part[0] for part in usable),
        max(part[1] for part in usable),
        sum(part[2] for part in usable),
        sum(part[3] for part in usable),
    )


def parent_start(bucket_start, parent_width):
    return (bucket_start // parent_width) * parent_width


def parent_closed(parent_start_at, parent_width, now, start_age_seconds):
    return parent_start_at + parent_width <= now - start_age_seconds


def deletable(bucket_start, bucket_seconds, profile, now, retention_seconds):
    """Drop a window only when every coarser window covering it is also past retention."""
    end = bucket_start + bucket_seconds
    if end > now - retention_seconds:
        return False
    for stage in profile:
        if not isinstance(stage, Stage) or stage.bucket_seconds <= bucket_seconds:
            continue
        start = parent_start(bucket_start, stage.bucket_seconds)
        if start + stage.bucket_seconds > now - retention_seconds:
            return False
    return True
