"""Rotate thumbnail looks and ending clips by publish slot, without stored state."""

from __future__ import annotations

import os
import random
from datetime import datetime, time, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))


def _shuffled(n: int, salt: str, number: int) -> list[int]:
    order = list(range(n))
    random.Random(f"{salt}:{number}").shuffle(order)
    return order


def pick_index(n: int, slot_number: int, salt: str) -> int:
    """Index for a slot: shuffled rounds of n, never the same index twice in a row."""
    if n < 1:
        raise ValueError("nothing to pick from")
    if n == 1:
        return 0
    number, position = divmod(slot_number, n)
    if n == 2:
        # Two items can only alternate, so every round repeats the first one.
        return _shuffled(n, salt, 0)[position]
    order = _shuffled(n, salt, number)
    # Swapping the first two never changes a round's last item when n > 2.
    if order[0] == _shuffled(n, salt, number - 1)[-1]:
        order[0], order[1] = order[1], order[0]
    return order[position]


def slot_number_from_publish_at(publish_at_iso: str | None, slots_ist_csv: str | None) -> int | None:
    """Running number of the IST slot nearest to the publish time, or None if unknown."""
    try:
        publish_at = datetime.fromisoformat((publish_at_iso or "").strip().replace("Z", "+00:00"))
        slots = sorted({time.fromisoformat(s.strip()) for s in (slots_ist_csv or "").split(",") if s.strip()})
    except ValueError:
        return None
    if not slots:
        return None
    if publish_at.tzinfo is None:
        publish_at = publish_at.replace(tzinfo=timezone.utc)
    today = publish_at.astimezone(IST).date()
    # Look at the neighbouring days too: 00:05 belongs to the 23:30 slot before it.
    _, number = min(
        (
            abs(datetime.combine(day, slot, tzinfo=IST) - publish_at),
            day.toordinal() * len(slots) + index,
        )
        for day in (today - timedelta(days=1), today, today + timedelta(days=1))
        for index, slot in enumerate(slots)
    )
    return number


def current_slot_number() -> int | None:
    """Slot number of this run; None for immediate uploads, so callers pick at random."""
    return slot_number_from_publish_at(
        os.environ.get("YOUTUBE_PUBLISH_AT"), os.environ.get("PUBLISH_SLOTS_IST")
    )
