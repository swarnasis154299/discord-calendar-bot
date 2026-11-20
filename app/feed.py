"""Calendar subscription feed for Apple Calendar and other apps (Yahoo, etc.).

These calendars have no sign-in API for third-party apps, so instead of adding
an event we publish the meeting as a private subscription feed. Subscribed
calendars re-download it periodically, so changes to the ICS file show up
automatically.
"""
import html
import secrets

from fastapi import APIRouter
from fastapi.responses import HTMLResponse, Response
from icalendar import Calendar

from app.config import FEED_TOKEN, ICS_PATH, PUBLIC_BASE_URL
from app.db import connect

router = APIRouter()

def feed_token():
    """Unguessable token in the feed URL.

    FEED_TOKEN in .env takes priority so the URL survives a wiped database
    (existing subscriptions would break if it changed). Otherwise one is
    created once and stored in the DB.
    """
    if FEED_TOKEN:
        return FEED_TOKEN
    with connect() as db:
        row = db.execute("SELECT value FROM settings WHERE key='feed_token'").fetchone()
        if row:
            return row["value"]
        token = secrets.token_urlsafe(24)
        db.execute("INSERT INTO settings(key, value) VALUES('feed_token', ?)", (token,))
        return token

def subscribe_page_url():
    return f"{PUBLIC_BASE_URL}/subscribe/{feed_token()}"

def _feed_urls(token):
    https_url = f"{PUBLIC_BASE_URL}/feed/{token}.ics"
    webcal_url = "webcal://" + https_url.split("://", 1)[1]
    return https_url, webcal_url

def build_feed():
    """The ICS file, adjusted for subscription use."""
    cal = Calendar.from_ical(ICS_PATH.read_bytes())
    title = next((str(c.get("SUMMARY")) for c in cal.walk("VEVENT") if c.get("SUMMARY")), "Zoom Meeting")
    # A subscription is a published calendar, not an invitation.
    if "METHOD" in cal:
        del cal["METHOD"]
    for key in ("X-WR-CALNAME", "REFRESH-INTERVAL", "X-PUBLISHED-TTL"):
        if key in cal:
            del cal[key]
    cal.add("X-WR-CALNAME", title)
    # Ask calendar apps to check for changes hourly (Apple may still poll less often).
    cal.add("X-PUBLISHED-TTL", "PT1H")
    cal["REFRESH-INTERVAL;VALUE=DURATION"] = "PT1H"
    return cal.to_ical()

def _valid(token):
    return secrets.compare_digest(token, feed_token())

@router.get("/feed/{token}.ics")
def feed(token: str):
    if not _valid(token):
        return Response("Not found", status_code=404)
    return Response(build_feed(), media_type="text/calendar; charset=utf-8",
                    headers={"Content-Disposition": 'inline; filename="meeting.ics"',
                             "Cache-Control": "no-cache"})

@router.get("/subscribe/{token}")
def subscribe(token: str):
    """Landing page: Apple devices go straight to Calendar's Subscribe prompt."""
    if not _valid(token):
        return HTMLResponse("<p>This link is invalid. Use the calendar panel in Discord again.</p>", status_code=404)
    https_url, webcal_url = _feed_urls(token)
    h, w = html.escape(https_url), html.escape(webcal_url)
    return HTMLResponse(f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Subscribe to the meeting calendar</title>
<style>
 body{{font-family:system-ui,sans-serif;background:#313338;color:#f2f3f5;display:flex;
      align-items:center;justify-content:center;min-height:100vh;margin:0;padding:16px;box-sizing:border-box}}
 .card{{background:#2b2d31;padding:28px 32px;border-radius:12px;max-width:460px;width:100%}}
 h2{{margin-top:0;text-align:center}}
 a.btn{{display:block;text-align:center;margin:12px 0;padding:12px 18px;border-radius:6px;
        background:#5865f2;color:#fff;text-decoration:none;font-weight:600}}
 p,li{{color:#b5bac1;line-height:1.5}}
 .url{{display:flex;gap:8px;margin-top:8px}}
 input{{flex:1;padding:8px;border-radius:6px;border:0;background:#1e1f22;color:#f2f3f5}}
 button{{padding:8px 12px;border-radius:6px;border:0;background:#4e5058;color:#fff;cursor:pointer}}
</style></head>
<body><div class="card">
 <h2>&#127822; Add to your calendar</h2>
 <a class="btn" href="{w}">Subscribe in Apple Calendar</a>
 <p>On iPhone or Mac, tap the button and choose <b>Subscribe</b>.
    The meeting stays up to date automatically.</p>
 <p><b>Other calendars</b> (Yahoo and others): choose
    <i>Add calendar &rarr; From URL</i> (or <i>Follow other calendars</i>) and paste:</p>
 <div class="url"><input id="u" value="{h}" readonly>
  <button onclick="navigator.clipboard.writeText(document.getElementById('u').value);this.textContent='Copied!'">Copy</button></div>
 <p style="font-size:13px">To remove it later, unsubscribe or delete the calendar in your calendar app.</p>
</div>
<script>
 // Apple devices: open Calendar's Subscribe prompt right away.
 if (/iPhone|iPad|iPod|Macintosh/.test(navigator.userAgent)) {{
   setTimeout(function(){{ window.location.href = "{w}"; }}, 400);
 }}
</script>
</body></html>""")
