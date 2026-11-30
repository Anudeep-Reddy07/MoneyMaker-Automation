#!/usr/bin/env python3
"""Print the next configured YouTube publish slot as an RFC 3339 UTC timestamp."""

from __future__ import annotations

import argparse
import os
import re
import sys
from datetime import datetime, time, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))
DEFAULT_SLOTS = "10:30,13:00,15:30,18:00"
RFC3339_PATTERN = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"
)


def parse_slots(value: str) -> list[time]:
    entries = [entry.strip() for entry in value.split(",")]
    if not entries or any(not entry for entry in entries):
        raise ValueError("publish slot list must not be empty")

    slots = []
    for entry in entries:
        if not re.fullmatch(r"\d{2}:\d{2}", entry):
            raise ValueError(f"invalid publish slot: {entry!r}; expected HH:MM")
        try:
            slots.append(time.fromisoformat(entry))
        except ValueError as exc:
            raise ValueError(f"invalid publish slot: {entry!r}") from exc
    return sorted(slots)


def parse_now(value: str) -> datetime:
    if not RFC3339_PATTERN.fullmatch(value):
        raise ValueError("--now must be an RFC 3339 timestamp with timezone")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    except ValueError as exc:
        raise ValueError(f"invalid --now timestamp: {value!r}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("--now must include a timezone")
    return parsed.astimezone(timezone.utc)


def next_publish_slot(now: datetime, slots: list[time], lead_minutes: int) -> datetime:
    if lead_minutes < 0:
        raise ValueError("PUBLISH_MIN_LEAD_MINUTES must not be negative")
    if not slots:
        raise ValueError("publish slot list must not be empty")

    earliest = now.astimezone(timezone.utc) + timedelta(minutes=lead_minutes)
    day = earliest.astimezone(IST).date()
    while True:
        for slot in slots:
            candidate = datetime.combine(day, slot, tzinfo=IST).astimezone(timezone.utc)
            if candidate >= earliest:
                return candidate
        day += timedelta(days=1)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--now", help="fixed RFC 3339 timestamp for testing")
    args = parser.parse_args()

    try:
        slots = parse_slots(os.environ.get("PUBLISH_SLOTS_IST", DEFAULT_SLOTS))
        lead_value = os.environ.get("PUBLISH_MIN_LEAD_MINUTES", "45")
        lead_minutes = int(lead_value)
        if lead_minutes < 0:
            raise ValueError("PUBLISH_MIN_LEAD_MINUTES must not be negative")
        now = parse_now(args.now) if args.now else datetime.now(timezone.utc)
        result = next_publish_slot(now, slots, lead_minutes)
    except (ValueError, OverflowError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(result.strftime("%Y-%m-%dT%H:%M:%SZ"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
