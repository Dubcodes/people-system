from datetime import date, datetime
from zoneinfo import ZoneInfo


APP_TIMEZONE = ZoneInfo("Pacific/Auckland")


def local_today() -> date:
    return local_now().date()


def is_active_on_date(start_date: date | None, end_date: date | None, on_date: date) -> bool:
    """Relationship dates are inclusive at both boundaries."""
    return (start_date is None or start_date <= on_date) and (end_date is None or end_date >= on_date)


def local_now() -> datetime:
    return datetime.now(APP_TIMEZONE)
