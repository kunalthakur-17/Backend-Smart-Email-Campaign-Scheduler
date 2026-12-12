from datetime import datetime, timedelta, timezone
import random


def generate_random_schedule(
    count: int,
    min_delay_seconds: int,
    max_delay_seconds: int,
    start_time: datetime | None = None,
    rng: random.Random | None = None,
) -> list[tuple[int, datetime]]:
    """
    Generate consecutive random waiting intervals and cumulative send timestamps.

    Each entry returns (interval_seconds, scheduled_at) where interval_seconds is
    the random gap after the previous email (or campaign start for the first email).
    """
    if count <= 0:
        return []
    if min_delay_seconds < 0 or max_delay_seconds < min_delay_seconds:
        raise ValueError("Invalid delay range: ensure 0 <= min_delay_seconds <= max_delay_seconds")

    generator = rng or random.Random()
    anchor = start_time or datetime.now(timezone.utc)
    if anchor.tzinfo is None:
        anchor = anchor.replace(tzinfo=timezone.utc)

    schedule: list[tuple[int, datetime]] = []
    cumulative_seconds = 0
    for _ in range(count):
        interval = generator.randint(min_delay_seconds, max_delay_seconds)
        cumulative_seconds += interval
        schedule.append((interval, anchor + timedelta(seconds=cumulative_seconds)))

    return schedule
