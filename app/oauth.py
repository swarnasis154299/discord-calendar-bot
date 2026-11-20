import html
import json
import logging
import os
import secrets
import time

# Google may return scopes in a different form than requested
# (e.g. "email" vs ".../userinfo.email"); don't treat that as an error.
os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")

import msal
import requests
from fastapi import APIRouter
from fastapi.responses import HTMLResponse, RedirectResponse
from google_auth_oauthlib.flow import Flow

from app.config import (
    GOOGLE_CLIENT_ID, GOOGLE_CLIENT_SECRET, GOOGLE_REDIRECT_URI, GOOGLE_SCOPES,
    MICROSOFT_CLIENT_ID, MICROSOFT_CLIENT_SECRET, MICROSOFT_TENANT_ID,
    MICROSOFT_REDIRECT_URI, MICROSOFT_SCOPES, PUBLIC_BASE_URL,
)
from app.db import connect
from app.calendar_services import save_connection, add_event
from app.ics_service import load_event

log = logging.getLogger(__name__)
router = APIRouter()
STATE_TTL_SECONDS = 600

def create_state(provider, discord_user_id, state, auth_url, code_verifier=None, origin=None):
    """origin = (guild_id or None, channel_id) of where the user clicked, to send them back."""
    guild_id, channel_id = origin or (None, None)
    with connect() as db:
        db.execute(
            "INSERT INTO oauth_states(state,provider,discord_user_id,created_at,code_verifier,auth_url,"
            "guild_id,channel_id) VALUES(?,?,?,?,?,?,?,?)",
            (state, provider, str(discord_user_id), int(time.time()), code_verifier, auth_url,
             str(guild_id) if guild_id else None, str(channel_id) if channel_id else None)
        )

def _short_link(state):
    # Discord link buttons allow at most 512 characters, and provider login URLs
    # are longer, so the button points here and we redirect to the real URL.
    return f"{PUBLIC_BASE_URL}/oauth/go/{state}"

def consume_state(state, provider):
    """Return the stored state row (single use), or None if missing/expired."""
    if not state:
        return None
    with connect() as db:
        row = db.execute(
            "SELECT * FROM oauth_states WHERE state=? AND provider=?",
            (state, provider)
        ).fetchone()
        if not row:
            return None
        db.execute("DELETE FROM oauth_states WHERE state=?", (state,))
    if int(time.time()) - row["created_at"] > STATE_TTL_SECONDS:
        return None
    return dict(row)

def _google_flow(state=None, code_verifier=None):
    return Flow.from_client_config(
        {"web": {
            "client_id": GOOGLE_CLIENT_ID,
            "client_secret": GOOGLE_CLIENT_SECRET,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "redirect_uris": [GOOGLE_REDIRECT_URI],
        }},
        scopes=GOOGLE_SCOPES,
        redirect_uri=GOOGLE_REDIRECT_URI,
        state=state,
        code_verifier=code_verifier,
    )

def _microsoft_client(cache=None):
    return msal.ConfidentialClientApplication(
        MICROSOFT_CLIENT_ID,
        authority=f"https://login.microsoftonline.com/{MICROSOFT_TENANT_ID}",
        client_credential=MICROSOFT_CLIENT_SECRET,
        token_cache=cache,
    )

def google_auth_url(discord_user_id, origin=None):
    if not GOOGLE_CLIENT_ID or not GOOGLE_CLIENT_SECRET:
        raise RuntimeError("Google OAuth is not configured.")
    state = secrets.token_urlsafe(32)
    flow = _google_flow(state=state)
    url, _ = flow.authorization_url(access_type="offline", prompt="consent")
    # Newer google-auth-oauthlib uses PKCE: keep the verifier for the callback.
    create_state("google", discord_user_id, state, url, code_verifier=flow.code_verifier, origin=origin)
    return _short_link(state)

def microsoft_auth_url(discord_user_id, origin=None):
    if not MICROSOFT_CLIENT_ID or not MICROSOFT_CLIENT_SECRET:
        raise RuntimeError("Microsoft OAuth is not configured.")
    state = secrets.token_urlsafe(32)
    url = _microsoft_client().get_authorization_request_url(
        scopes=MICROSOFT_SCOPES, state=state, redirect_uri=MICROSOFT_REDIRECT_URI
    )
    create_state("microsoft", discord_user_id, state, url, origin=origin)
    return _short_link(state)

@router.get("/oauth/go/{state}")
def go_to_provider(state: str):
    """Redirect a short Discord button link to the provider's full login URL."""
    with connect() as db:
        row = db.execute("SELECT auth_url, created_at FROM oauth_states WHERE state=?", (state,)).fetchone()
    if not row or not row["auth_url"] or int(time.time()) - row["created_at"] > STATE_TTL_SECONDS:
        return _page("This link has expired. Return to Discord and click the button again.", 400)
    return RedirectResponse(row["auth_url"], status_code=302)

def _page(message, status=200):
    return HTMLResponse(f"<p>{html.escape(message)}</p>", status_code=status)

# Set by the bot: called as notify(state, discord_user_id, text) to post the
# result back in Discord. Runs in a worker thread; the bot schedules the send
# on its own event loop.
discord_notifier = None

def _notify(state, row, text):
    if discord_notifier:
        try:
            discord_notifier(state, row["discord_user_id"], text)
        except Exception:
            log.exception("Could not send result to Discord")

def _auto_add(row, provider, provider_name, account_email=""):
    """Add the meeting right after connecting.

    Returns (ok, html message for the page, markdown message for Discord).
    """
    who = f" (`{account_email}`)" if account_email else ""
    try:
        event = load_event()
        status = add_event(row["discord_user_id"], provider, event)
    except Exception:
        log.exception("Auto-add to %s failed for user %s", provider, row["discord_user_id"])
        retry = provider_name.split()[0]
        return (False,
                "Your account is connected, but adding the meeting failed. In Discord, open "
                f"the calendar panel and choose <b>{html.escape(retry)}</b> again to retry.",
                f"⚠️ Your {provider_name}{who} is connected, but adding the meeting **failed**. "
                f"Choose **{retry}** in the calendar panel again to retry.")
    title = event["title"]
    if status == "added":
        return (True, f"<b>{html.escape(title)}</b> was added to your {html.escape(provider_name)}.",
                f"✅ **{title}** was added to your {provider_name}{who}.")
    return (True, f"<b>{html.escape(title)}</b> is already in your {html.escape(provider_name)}.",
            f"✅ **{title}** is already in your {provider_name}{who}.")

def _finish(state, row, provider, provider_name, account_email):
    """Auto-add, tell Discord the result, and return the browser page."""
    ok, page_msg, discord_msg = _auto_add(row, provider, provider_name, account_email)
    _notify(state, row, discord_msg)
    return _success_page(provider_name, row, ok, page_msg)

def _fail(state, row, provider_name, page_text, status):
    """Sign-in failed: tell Discord and return the error page."""
    retry = provider_name.split()[0]
    _notify(state, row, f"⚠️ {provider_name} sign-in **failed or was cancelled**. "
                          f"Choose **{retry}** in the calendar panel to try again.")
    return _page(page_text, status)

def _success_page(provider_name, row, ok, message):
    """Result page that sends the user back to the Discord channel they started from."""
    heading = "&#9989; Added to your calendar" if ok else f"&#9888;&#65039; {html.escape(provider_name)} connected"
    guild = row.get("guild_id") or "@me"
    channel = row.get("channel_id")
    path = f"channels/{guild}/{channel}" if channel else "channels/@me"
    # discord.com channel links open the Discord app when it's installed
    # (and Discord in the browser otherwise).
    discord_link = f"https://discord.com/{path}"
    return HTMLResponse(f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="2;url={discord_link}">
<title>{html.escape(provider_name)}</title>
<style>
 body{{font-family:system-ui,sans-serif;background:#313338;color:#f2f3f5;display:flex;
      align-items:center;justify-content:center;min-height:100vh;margin:0}}
 .card{{background:#2b2d31;padding:32px 40px;border-radius:12px;text-align:center;max-width:420px}}
 a.btn{{display:inline-block;margin:8px 4px 0;padding:10px 18px;border-radius:6px;
        background:#5865f2;color:#fff;text-decoration:none;font-weight:600}}
 p{{color:#b5bac1}}
</style></head>
<body><div class="card">
 <h2>{heading}</h2>
 <p>{message}</p>
 <p>Taking you back to Discord&hellip;</p>
 <a class="btn" href="{discord_link}">Open Discord</a>
</div>
<script>setTimeout(function(){{ window.location.href = "{discord_link}"; }}, 1500);</script>
</body></html>""")

# Plain `def` routes: FastAPI runs them in a threadpool, so the blocking
# network/DB calls below don't freeze the Discord bot's event loop.
@router.get("/oauth/google/callback")
def google_callback(code: str = "", state: str = "", error: str = ""):
    row = consume_state(state, "google")
    if not row:
        return _page("Authorization expired or invalid. Return to Discord and try again.", 400)
    if error or not code:
        return _fail(state, row, "Google Calendar",
                     f"Google authorization failed: {error or 'no code returned'}", 400)
    try:
        flow = _google_flow(state=state, code_verifier=row.get("code_verifier"))
        flow.fetch_token(code=code)
        creds = flow.credentials
        token = json.loads(creds.to_json())
        userinfo = requests.get(
            "https://www.googleapis.com/oauth2/v2/userinfo",
            headers={"Authorization": f"Bearer {creds.token}"}, timeout=15
        )
        email = userinfo.json().get("email", "") if userinfo.ok else ""
        save_connection(row["discord_user_id"], "google", email, token)
    except Exception:
        log.exception("Google OAuth callback failed")
        return _fail(state, row, "Google Calendar",
                     "Could not connect Google Calendar. Return to Discord and try again.", 500)
    return _finish(state, row, "google", "Google Calendar", email)

@router.get("/oauth/microsoft/callback")
def microsoft_callback(code: str = "", state: str = "", error: str = "", error_description: str = ""):
    row = consume_state(state, "microsoft")
    if not row:
        return _page("Authorization expired or invalid. Return to Discord and try again.", 400)
    if error or not code:
        return _fail(state, row, "Outlook calendar",
                     f"Microsoft authorization failed: {error_description or error or 'no code returned'}", 400)
    try:
        cache = msal.SerializableTokenCache()
        result = _microsoft_client(cache).acquire_token_by_authorization_code(
            code, scopes=MICROSOFT_SCOPES, redirect_uri=MICROSOFT_REDIRECT_URI
        )
        if "access_token" not in result:
            log.warning("Microsoft token exchange failed: %s", result.get("error_description"))
            return _fail(state, row, "Outlook calendar",
                         "Microsoft token exchange failed. Return to Discord and try again.", 400)
        profile = requests.get(
            "https://graph.microsoft.com/v1.0/me",
            headers={"Authorization": f"Bearer {result['access_token']}"}, timeout=15
        )
        profile_data = profile.json() if profile.ok else {}
        email = profile_data.get("mail") or profile_data.get("userPrincipalName", "")
        save_connection(row["discord_user_id"], "microsoft", email, {"cache": cache.serialize()})
    except Exception:
        log.exception("Microsoft OAuth callback failed")
        return _fail(state, row, "Outlook calendar",
                     "Could not connect Outlook. Return to Discord and try again.", 500)
    return _finish(state, row, "microsoft", "Outlook calendar", email)
