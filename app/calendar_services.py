import json
import logging
import threading
from datetime import datetime, timezone
from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
import msal
import requests

from app.config import (
    GOOGLE_SCOPES,
    MICROSOFT_CLIENT_ID, MICROSOFT_CLIENT_SECRET, MICROSOFT_TENANT_ID,
    MICROSOFT_SCOPES,
)
from app.db import connect

log = logging.getLogger(__name__)

def _now():
    return int(datetime.now().timestamp())

def get_connection(discord_user_id, provider):
    with connect() as db:
        row = db.execute(
            "SELECT account_email, token_json FROM connections WHERE discord_user_id=? AND provider=?",
            (str(discord_user_id), provider)
        ).fetchone()
    if not row:
        return None
    token = json.loads(row["token_json"])
    token.setdefault("account_email", row["account_email"] or "")
    return token

def save_connection(discord_user_id, provider, email, token):
    token = dict(token)
    token["account_email"] = email or ""
    with connect() as db:
        old = db.execute(
            "SELECT account_email FROM connections WHERE discord_user_id=? AND provider=?",
            (str(discord_user_id), provider)
        ).fetchone()
        if old and (old["account_email"] or "") != (email or ""):
            # Different account connected: past deliveries went to the old one.
            db.execute("DELETE FROM deliveries WHERE discord_user_id=? AND provider=?",
                       (str(discord_user_id), provider))
        db.execute("""
        INSERT INTO connections(discord_user_id,provider,account_email,token_json,updated_at)
        VALUES(?,?,?,?,?)
        ON CONFLICT(discord_user_id,provider) DO UPDATE SET
          account_email=excluded.account_email,
          token_json=excluded.token_json,
          updated_at=excluded.updated_at
        """, (str(discord_user_id), provider, email or "", json.dumps(token), _now()))

def delete_connection(discord_user_id, provider):
    # Only unlinks the account. disconnect_provider() handles deleting events
    # and their delivery records first.
    with connect() as db:
        db.execute("DELETE FROM connections WHERE discord_user_id=? AND provider=?",
                   (str(discord_user_id), provider))

def _google_service(discord_user_id):
    token = get_connection(discord_user_id, "google")
    if not token:
        raise RuntimeError("Google account is not connected. Pick Google Calendar in the calendar panel to connect it.")
    email = token.get("account_email", "")
    creds = Credentials.from_authorized_user_info(token, GOOGLE_SCOPES)
    if not creds.valid:
        if not creds.refresh_token:
            raise RuntimeError("Google session expired. Please Disconnect and connect Google Calendar again from the calendar panel.")
        creds.refresh(Request())
        save_connection(discord_user_id, "google", email, json.loads(creds.to_json()))
    return build("calendar", "v3", credentials=creds, cache_discovery=False)

def google_event_exists(discord_user_id, event_id):
    """False if the user deleted the event (Google keeps it as 'cancelled') or it's gone."""
    from googleapiclient.errors import HttpError
    try:
        item = _google_service(discord_user_id).events().get(calendarId="primary", eventId=event_id).execute()
    except HttpError as exc:
        if exc.resp.status in (404, 410):
            return False
        raise
    return item.get("status") != "cancelled"

def _google_body(event):
    start = {"dateTime": event["start"].isoformat()}
    end = {"dateTime": event["end"].isoformat()}
    body = {
        "summary": event["title"],
        "description": event["description"],
        "location": event["location"],
        "start": start,
        "end": end,
    }
    if event.get("rrule"):
        # Google needs an IANA timezone on recurring events so repeats follow DST.
        tz = event.get("tzid") if "/" in event.get("tzid", "") else "UTC"
        start["timeZone"] = end["timeZone"] = tz
        body["recurrence"] = [f"RRULE:{event['rrule']}"]
    return body

def google_create_event(discord_user_id, event):
    service = _google_service(discord_user_id)
    created = service.events().insert(calendarId="primary", body=_google_body(event)).execute()
    return created.get("id")

def google_update_event(discord_user_id, event_id, event):
    """Overwrite an existing event with the current ICS details."""
    service = _google_service(discord_user_id)
    service.events().update(calendarId="primary", eventId=event_id, body=_google_body(event)).execute()

def google_delete_event(discord_user_id, event_id):
    """Delete an event; already-gone events count as deleted."""
    from googleapiclient.errors import HttpError
    try:
        _google_service(discord_user_id).events().delete(calendarId="primary", eventId=event_id).execute()
    except HttpError as exc:
        if exc.resp.status not in (404, 410):
            raise

def google_revoke(token):
    """Revoke the bot's access on Google's side. Returns True on success."""
    value = token.get("refresh_token") or token.get("token")
    if not value:
        return False
    r = requests.post("https://oauth2.googleapis.com/revoke", params={"token": value},
                      headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=15)
    return r.ok

def microsoft_access_token(discord_user_id):
    token = get_connection(discord_user_id, "microsoft")
    if not token:
        raise RuntimeError("Outlook is not connected. Pick Outlook in the calendar panel to connect it.")
    cache = msal.SerializableTokenCache()
    cache.deserialize(token["cache"])
    app = msal.ConfidentialClientApplication(
        MICROSOFT_CLIENT_ID,
        authority=f"https://login.microsoftonline.com/{MICROSOFT_TENANT_ID}",
        client_credential=MICROSOFT_CLIENT_SECRET,
        token_cache=cache,
    )
    accounts = app.get_accounts()
    result = app.acquire_token_silent(MICROSOFT_SCOPES, account=accounts[0]) if accounts else None
    if not result or "access_token" not in result:
        raise RuntimeError("Outlook session expired. Please Disconnect and connect Outlook again from the calendar panel.")
    if cache.has_state_changed:
        token["cache"] = cache.serialize()
        save_connection(discord_user_id, "microsoft", token.get("account_email", ""), token)
    return result["access_token"]

def _graph_utc(dt):
    # Convert to UTC so Graph gets the correct instant whatever the source timezone.
    return {"dateTime": dt.astimezone(timezone.utc).replace(tzinfo=None).isoformat(), "timeZone": "UTC"}

# Graph prefers Windows timezone names; unmapped IANA names are passed through.
_IANA_TO_WINDOWS = {
    "America/New_York": "Eastern Standard Time",
    "America/Chicago": "Central Standard Time",
    "America/Denver": "Mountain Standard Time",
    "America/Phoenix": "US Mountain Standard Time",
    "America/Los_Angeles": "Pacific Standard Time",
    "America/Toronto": "Eastern Standard Time",
    "Europe/London": "GMT Standard Time",
    "Europe/Paris": "Romance Standard Time",
    "Europe/Berlin": "W. Europe Standard Time",
    "Asia/Kolkata": "India Standard Time",
    "Asia/Calcutta": "India Standard Time",
    "Asia/Dubai": "Arabian Standard Time",
    "Asia/Singapore": "Singapore Standard Time",
    "Australia/Sydney": "AUS Eastern Standard Time",
    "UTC": "UTC",
}
_GRAPH_DAYS = {"MO": "monday", "TU": "tuesday", "WE": "wednesday", "TH": "thursday",
               "FR": "friday", "SA": "saturday", "SU": "sunday"}

def _graph_recurrence(rrule_text, start_local):
    """Convert a simple RRULE into a Graph patternedRecurrence, or None if unsupported."""
    try:
        parts = dict(p.split("=", 1) for p in rrule_text.split(";") if "=" in p)
        freq = parts.get("FREQ")
        interval = int(parts.get("INTERVAL", "1"))
        byday = [d for d in parts.get("BYDAY", "").split(",") if d]
        if freq == "DAILY" and not byday:
            pattern = {"type": "daily", "interval": interval}
        elif freq == "WEEKLY":
            if any(len(d) != 2 for d in byday):
                return None
            days = [_GRAPH_DAYS[d] for d in byday] or [start_local.strftime("%A").lower()]
            pattern = {"type": "weekly", "interval": interval, "daysOfWeek": days,
                       "firstDayOfWeek": "sunday"}
        elif freq == "MONTHLY" and not byday:
            pattern = {"type": "absoluteMonthly", "interval": interval,
                       "dayOfMonth": int(parts.get("BYMONTHDAY", start_local.day))}
        else:
            return None
        rng = {"startDate": start_local.date().isoformat()}
        if "COUNT" in parts:
            rng.update(type="numbered", numberOfOccurrences=int(parts["COUNT"]))
        elif "UNTIL" in parts:
            u = parts["UNTIL"][:8]
            rng.update(type="endDate", endDate=f"{u[:4]}-{u[4:6]}-{u[6:8]}")
        else:
            rng["type"] = "noEnd"
        return {"pattern": pattern, "range": rng}
    except (KeyError, ValueError):
        return None

def _graph_payload(event):
    payload = {
        "subject": event["title"],
        "body": {"contentType": "text", "content": event["description"]},
        "location": {"displayName": event["location"] or "Zoom"},
        "start": _graph_utc(event["start"]),
        "end": _graph_utc(event["end"]),
    }
    recurrence = _graph_recurrence(event["rrule"], event["start"]) if event.get("rrule") else None
    if recurrence:
        # Recurring: send local wall-clock time + zone so repeats follow DST.
        tz = _IANA_TO_WINDOWS.get(event.get("tzid", ""), event.get("tzid") or "UTC")
        payload["start"] = {"dateTime": event["start"].replace(tzinfo=None).isoformat(), "timeZone": tz}
        payload["end"] = {"dateTime": event["end"].replace(tzinfo=None).isoformat(), "timeZone": tz}
        payload["recurrence"] = recurrence
    elif event.get("rrule"):
        # Repeat pattern Graph can't express: add the next upcoming occurrence instead.
        duration = event["end"] - event["start"]
        payload["start"] = _graph_utc(event["next_start"])
        payload["end"] = _graph_utc(event["next_start"] + duration)
    return payload

def _graph(method, path, discord_user_id, **kwargs):
    access_token = microsoft_access_token(discord_user_id)
    return requests.request(
        method, f"https://graph.microsoft.com/v1.0{path}",
        headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
        timeout=25, **kwargs
    )

def _graph_error(response):
    return RuntimeError(f"Microsoft Graph error {response.status_code}: {response.text[:500]}")

def microsoft_create_event(discord_user_id, event):
    response = _graph("POST", "/me/events", discord_user_id, json=_graph_payload(event))
    if not response.ok:
        raise _graph_error(response)
    return response.json().get("id")

def microsoft_update_event(discord_user_id, event_id, event):
    """Overwrite an existing event with the current ICS details."""
    response = _graph("PATCH", f"/me/events/{event_id}", discord_user_id, json=_graph_payload(event))
    if not response.ok:
        raise _graph_error(response)

def microsoft_delete_event(discord_user_id, event_id):
    """Delete an event; already-gone events count as deleted."""
    response = _graph("DELETE", f"/me/events/{event_id}", discord_user_id)
    if not response.ok and response.status_code != 404:
        raise _graph_error(response)

def microsoft_event_exists(discord_user_id, event_id):
    """False if the event was deleted from the user's Outlook calendar."""
    response = _graph("GET", f"/me/events/{event_id}?$select=id,isCancelled", discord_user_id)
    if response.status_code == 404:
        return False
    if not response.ok:
        raise _graph_error(response)
    return not response.json().get("isCancelled", False)

def get_delivery(discord_user_id, provider, uid):
    """Provider event id of a successful earlier delivery, or None."""
    with connect() as db:
        row = db.execute(
            "SELECT provider_event_id, status FROM deliveries WHERE discord_user_id=? AND provider=? AND event_uid=?",
            (str(discord_user_id), provider, uid)
        ).fetchone()
    return row["provider_event_id"] if row and row["status"] == "success" else None

def get_deliveries(discord_user_id, provider):
    """All successful deliveries for this user/provider: list of (event_uid, provider_event_id)."""
    with connect() as db:
        rows = db.execute(
            "SELECT event_uid, provider_event_id FROM deliveries "
            "WHERE discord_user_id=? AND provider=? AND status='success' AND provider_event_id IS NOT NULL",
            (str(discord_user_id), provider)
        ).fetchall()
    return [(r["event_uid"], r["provider_event_id"]) for r in rows]

def _forget_delivery(discord_user_id, provider, uid):
    with connect() as db:
        db.execute("DELETE FROM deliveries WHERE discord_user_id=? AND provider=? AND event_uid=?",
                   (str(discord_user_id), provider, uid))

_CREATORS = {"google": google_create_event, "microsoft": microsoft_create_event}
_UPDATERS = {"google": google_update_event, "microsoft": microsoft_update_event}
_DELETERS = {"google": google_delete_event, "microsoft": microsoft_delete_event}
_EXISTS = {"google": google_event_exists, "microsoft": microsoft_event_exists}
_locks: dict = {}
_locks_guard = threading.Lock()

def _user_lock(user_id, provider):
    # One operation at a time per user+calendar (auto-add, refresh, disconnect),
    # so concurrent clicks can't create duplicates or race a delete.
    with _locks_guard:
        return _locks.setdefault((user_id, provider), threading.Lock())

def refresh_events(discord_user_id, provider, event):
    """Bring the user's calendar in line with the current ICS file.

    - the current meeting is updated in place (or re-added if they deleted it)
    - meetings the bot added from an older ICS file are removed
    Returns a dict of counts: updated, added, removed.
    """
    user_id = str(discord_user_id)
    result = {"updated": 0, "added": 0, "removed": 0}
    with _user_lock(user_id, provider):
        for uid, event_id in get_deliveries(user_id, provider):
            if uid == event["uid"]:
                continue
            _DELETERS[provider](user_id, event_id)   # stale meeting from an old ICS file
            _forget_delivery(user_id, provider, uid)
            result["removed"] += 1
        existing_id = get_delivery(user_id, provider, event["uid"])
        if existing_id and _EXISTS[provider](user_id, existing_id):
            _UPDATERS[provider](user_id, existing_id, event)
            mark_delivery(user_id, provider, event["uid"], existing_id, "success")
            result["updated"] += 1
        else:
            new_id = _CREATORS[provider](user_id, event)
            mark_delivery(user_id, provider, event["uid"], new_id, "success")
            result["added"] += 1
    return result

def disconnect_provider(discord_user_id, provider):
    """Delete every event the bot added to this calendar, revoke access, unlink.

    The account is always unlinked, even if deleting events or revoking fails
    (e.g. the user already removed access). Returns a dict describing what happened.
    """
    user_id = str(discord_user_id)
    result = {"deleted": 0, "failed": 0, "revoked": False}
    with _user_lock(user_id, provider):
        token = get_connection(user_id, provider)
        for uid, event_id in get_deliveries(user_id, provider):
            try:
                _DELETERS[provider](user_id, event_id)
                _forget_delivery(user_id, provider, uid)
                result["deleted"] += 1
            except Exception:
                log.exception("Could not delete %s event %s for user %s", provider, event_id, user_id)
                result["failed"] += 1
        if provider == "google" and token:
            try:
                result["revoked"] = google_revoke(token)
            except Exception:
                log.exception("Google revoke failed for user %s", user_id)
        delete_connection(user_id, provider)
    return result

def add_event(discord_user_id, provider, event):
    """Add the event to the user's connected calendar unless it's already there.

    Returns "added" or "exists". Raises on failure (and records it).
    Used by the OAuth callback (auto-add); the per-user lock stops concurrent
    requests from creating duplicates.
    """
    user_id = str(discord_user_id)
    with _user_lock(user_id, provider):
        existing_id = get_delivery(user_id, provider, event["uid"])
        if existing_id and _EXISTS[provider](user_id, existing_id):
            return "exists"
        try:
            event_id = _CREATORS[provider](user_id, event)
        except Exception:
            mark_delivery(user_id, provider, event["uid"], None, "failed")
            raise
        mark_delivery(user_id, provider, event["uid"], event_id, "success")
        return "added"

def mark_delivery(discord_user_id, provider, uid, provider_event_id, status):
    with connect() as db:
        db.execute("""
        INSERT INTO deliveries(discord_user_id,provider,event_uid,provider_event_id,status,updated_at)
        VALUES(?,?,?,?,?,?)
        ON CONFLICT(discord_user_id,provider,event_uid) DO UPDATE SET
          provider_event_id=excluded.provider_event_id,
          status=excluded.status,
          updated_at=excluded.updated_at
        """, (str(discord_user_id), provider, uid, provider_event_id, status, _now()))
