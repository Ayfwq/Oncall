from datetime import datetime, timedelta


def parse_window(start: str | None, end: str | None, *, days: int) -> tuple[datetime, datetime]:
    if not isinstance(start, str) or not isinstance(end, str):
        raise ValueError("start and end must both be provided")
    left, right = (datetime.fromisoformat(value.replace("Z", "+00:00")) for value in (start, end))
    if left.utcoffset() is None or right.utcoffset() is None:
        raise ValueError("window requires timezone offsets")
    if not timedelta(0) < right - left <= timedelta(days=days):
        raise ValueError("invalid window length")
    return left, right
