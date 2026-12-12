from datetime import date, datetime
from zoneinfo import ZoneInfo


APP_TIMEZONE = ZoneInfo("Pacific/Auckland")


def local_today() -> date:
    return local_now().date()


def is_active_on_date(start_date: date | None, end_date: date | None, on_date: date) -> bool:
    """Relationship dates are inclusive at both boundaries."""
    return (start_date is None or start_date <= on_date) and (end_date is None or end_date >= on_date)


def periods_overlap(start_a: date | None, end_a: date | None, start_b: date | None, end_b: date | None) -> bool:
    """Inclusive date intervals overlap; missing bounds are unbounded."""
    return not ((end_a is not None and start_b is not None and end_a < start_b)
                or (end_b is not None and start_a is not None and end_b < start_a))


def local_now() -> datetime:
    return datetime.now(APP_TIMEZONE)
