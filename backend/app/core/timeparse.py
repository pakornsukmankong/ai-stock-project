from datetime import datetime, timezone


def parse_ts(value: str) -> datetime:
    """Parse a Postgres timestamptz string (fractional seconds of any length).

    Python 3.9's fromisoformat only accepts 3 or 6 fractional digits; Postgres
    returns anything from 1 to 6, so normalise before parsing.
    """
    text = value.replace("Z", "+00:00")
    if "." in text:
        head, rest = text.split(".", 1)
        tz_at = max(rest.find("+"), rest.find("-"))
        frac, tz = (rest[:tz_at], rest[tz_at:]) if tz_at != -1 else (rest, "")
        text = f"{head}.{frac[:6].ljust(6, '0')}{tz}"
    parsed = datetime.fromisoformat(text)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
