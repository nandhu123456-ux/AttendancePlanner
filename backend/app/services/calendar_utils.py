"""Calendar utility functions for determining class days.

Provides a single source of truth for deciding whether a given date is an
instructional (class) day, based on the academic calendar document.
"""
from datetime import date, datetime


def _to_date(value) -> date | None:
    """Convert a date-like value (date, datetime, ISO string) to a date."""
    if value is None:
        return None
    if isinstance(value, date):
        return value
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, str):
        return datetime.strptime(value, "%Y-%m-%d").date()
    return None


def _range_contains(event: dict, d: date) -> bool:
    """Return True if d falls within [start_date, end_date] inclusive."""
    start = _to_date(event.get("start_date"))
    end = _to_date(event.get("end_date"))
    if start is None or end is None:
        return False
    return start <= d <= end


def is_class_day(d: date, calendar: dict | None = None) -> bool:
    """Return True if the given date is a class day according to the calendar.

    Calendar-based exclusions (all inclusive on both ends:
    start_date <= d <= end_date):

    1. semester_break          -> not a class day
    2. exams.sessional_1       -> not a class day
    3. exams.sessional_2       -> not a class day (if present)
    4. non_instructional_days  -> not a class day
    5. holidays                -> not a class day

    If calendar is None or empty, returns True (no calendar restrictions).
    Defensive: missing sessional_2 / semester_break / non_instructional_days
    / holidays keys are treated as empty.

    Day-of-week / weekend filtering is NOT performed here — that is handled
    by the timetable slot matching in future_class_instances.
    """
    if not calendar:
        return True

    # 1. semester_break
    for event in calendar.get("semester_break") or []:
        if isinstance(event, dict) and _range_contains(event, d):
            return False

    # 2. exams.sessional_1 / sessional_2 (defensive: sessional_2 may be absent)
    exams = calendar.get("exams")
    if isinstance(exams, dict):
        for key in ("sessional_1", "sessional_2"):
            sessional = exams.get(key)
            if sessional and isinstance(sessional, dict) and _range_contains(sessional, d):
                return False
    elif isinstance(exams, list):
        for sessional in exams:
            if isinstance(sessional, dict) and _range_contains(sessional, d):
                return False

    # 3. non_instructional_days
    for event in calendar.get("non_instructional_days") or []:
        if isinstance(event, dict) and _range_contains(event, d):
            return False

    # 4. holidays
    for event in calendar.get("holidays") or []:
        if isinstance(event, dict) and _range_contains(event, d):
            return False

    return True
