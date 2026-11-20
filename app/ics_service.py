import re
from datetime import datetime, timedelta, timezone
from icalendar import Calendar
from app.config import ICS_PATH

class EventError(Exception):
    pass

def load_event():
    if not ICS_PATH.is_file():
        raise EventError(f"ICS file not found: {ICS_PATH}")
    try:
        cal = Calendar.from_ical(ICS_PATH.read_bytes())
    except Exception as exc:
        raise EventError(f"Could not parse ICS file: {exc}") from exc

    events = [c for c in cal.walk() if c.name == "VEVENT"]
    if not events:
        raise EventError("The ICS file contains no VEVENT.")

    # Single-meeting bot: use the first event. Recurrence (RRULE) is not expanded.
    event = events[0]
    start = event.get("DTSTART")
    end = event.get("DTEND")
    if start is None or end is None:
        raise EventError("ICS event is missing DTSTART or DTEND.")

    start_dt = start.dt
    end_dt = end.dt
    if not isinstance(start_dt, datetime) or not isinstance(end_dt, datetime):
        raise EventError("All-day events are not supported by this version.")

    if start_dt.tzinfo is None:
        # Floating times are interpreted as UTC as a safe fallback.
        start_dt = start_dt.replace(tzinfo=timezone.utc)
    if end_dt.tzinfo is None:
        end_dt = end_dt.replace(tzinfo=timezone.utc)

    uid = str(event.get("UID", "")).strip()
    if not uid:
        raise EventError("ICS event is missing UID.")

    # Recurrence: keep the RRULE text (e.g. "FREQ=WEEKLY;INTERVAL=1;BYDAY=TH")
    # plus the source timezone so repeats stay at the same local time across DST.
    rrule = event.get("RRULE")
    rrule_text = rrule.to_ical().decode() if rrule is not None else ""
    tzid = start.params.get("TZID") or getattr(start_dt.tzinfo, "key", None) or ""
    vtimezones = [c.to_ical().decode() for c in cal.walk("VTIMEZONE")]
    next_start, next_end = (_next_occurrence(cal, (start_dt, end_dt)) if rrule_text
                            else (start_dt, end_dt))
    location = str(event.get("LOCATION", ""))
    description = str(event.get("DESCRIPTION", ""))

    return {
        "uid": uid,
        "rrule": rrule_text,
        "tzid": str(tzid),
        "vtimezones": vtimezones,
        # Next occurrence that hasn't ended yet (an ongoing meeting counts).
        "next_start": next_start,
        "next_end": next_end,
        "join_url": _find_join_url(location, description),
        "title": str(event.get("SUMMARY", "Zoom Meeting")),
        "description": description,
        "location": location,
        "start": start_dt,
        "end": end_dt,
        "organizer": str(event.get("ORGANIZER", "")),
        "raw_event": event,
    }

def _next_occurrence(cal, fallback, now=None):
    """(start, end) of the next occurrence that hasn't ended yet (an ongoing meeting counts)."""
    try:
        import recurring_ical_events
        now = now or datetime.now(timezone.utc)
        for occ in recurring_ical_events.of(cal).between(now, now + timedelta(days=400)):
            start, end = occ.get("DTSTART").dt, occ.get("DTEND").dt
            if isinstance(start, datetime) and isinstance(end, datetime):
                return start, end
    except Exception:
        pass
    return fallback

def is_live(event, now=None):
    """True while the meeting is in progress."""
    now = now or datetime.now(timezone.utc)
    return event["next_start"] <= now < event["next_end"]

_URL_RE = re.compile(r"https://[^\s<>\"']+")

def _find_join_url(location, description):
    """The meeting's join link: prefer a Zoom link, else the first https link."""
    urls = _URL_RE.findall(location) + _URL_RE.findall(description)
    for url in urls:
        if "zoom.us/" in url:
            return url.rstrip(".,);")
    return urls[0].rstrip(".,);") if urls else ""

_DAY_NAMES = {"MO": "Monday", "TU": "Tuesday", "WE": "Wednesday", "TH": "Thursday",
              "FR": "Friday", "SA": "Saturday", "SU": "Sunday"}

def describe_rrule(rrule_text):
    """Human-readable summary of a simple RRULE, e.g. 'every week on Thursday'."""
    parts = dict(p.split("=", 1) for p in rrule_text.split(";") if "=" in p)
    unit = {"DAILY": "day", "WEEKLY": "week", "MONTHLY": "month", "YEARLY": "year"}.get(parts.get("FREQ"), "")
    if not unit:
        return "on a recurring schedule"
    n = int(parts.get("INTERVAL", "1"))
    text = f"every {unit}" if n == 1 else f"every {n} {unit}s"
    days = [_DAY_NAMES.get(d[-2:], d) for d in parts.get("BYDAY", "").split(",") if d]
    if days:
        text += " on " + ", ".join(days)
    return text
