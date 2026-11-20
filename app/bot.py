import asyncio
import logging
import time
from datetime import datetime, timezone

import discord
from discord import app_commands
from discord.ext import commands, tasks

from app.ics_service import load_event, EventError, describe_rrule, is_live
from app import oauth
from app.oauth import google_auth_url, microsoft_auth_url
from app.calendar_services import get_connection, refresh_events, disconnect_provider
from app.feed import subscribe_page_url
from app.db import connect
from app.config import ICS_PATH

log = logging.getLogger(__name__)


# "Authorize ..." messages waiting for a sign-in result, keyed by OAuth state.
# Discord lets us edit them for 15 minutes (interaction token lifetime).
_pending_auth: dict[str, tuple[discord.WebhookMessage, float]] = {}
_EDIT_WINDOW = 14 * 60

def _remember_auth_message(state, message):
    now = time.monotonic()
    for key in [k for k, (_, t) in _pending_auth.items() if now - t > _EDIT_WINDOW]:
        _pending_auth.pop(key, None)
    _pending_auth[state] = (message, now)

async def _deliver_result(state, user_id, text):
    """Show the sign-in result in Discord: replace the Authorize message, else DM."""
    entry = _pending_auth.pop(state, None)
    if entry and time.monotonic() - entry[1] < _EDIT_WINDOW:
        try:
            await entry[0].edit(content=text, view=None)
            return
        except discord.HTTPException:
            log.warning("Could not edit authorize message; falling back to DM")
    try:
        user = await bot.fetch_user(int(user_id))
        await user.send(text)
    except discord.HTTPException:
        log.warning("Could not DM sign-in result to user %s", user_id)

def _notify_from_web(state, user_id, text):
    # Called from the OAuth callback's worker thread: hand off to the bot's loop.
    asyncio.run_coroutine_threadsafe(_deliver_result(state, user_id, text), bot.loop)

oauth.discord_notifier = _notify_from_web

AUTH_PROVIDERS = {
    "google": ("Google Calendar", google_auth_url),
    "microsoft": ("Outlook", microsoft_auth_url),
}

class CalendarChoiceView(discord.ui.View):
    """The calendar panel dropdown. Persistent: no timeout + fixed custom_id, and
    registered in setup_hook, so it keeps working after the bot restarts."""

    def __init__(self, join_url=None):
        super().__init__(timeout=None)
        # Link buttons need no handler, so they don't affect persistence.
        if join_url:
            self.add_item(discord.ui.Button(label="Join meeting", url=join_url, emoji="🎥", row=0))

    async def _send_auth_link(self, interaction, name, url_fn):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            origin = (interaction.guild_id, interaction.channel_id)
            url = await asyncio.to_thread(url_fn, interaction.user.id, origin)
        except Exception:
            log.exception("Could not start %s authorization", name)
            await interaction.followup.send(
                f"Could not start {name} authorization. Please try again later.", ephemeral=True)
            return
        view = discord.ui.View()
        view.add_item(discord.ui.Button(label=f"Authorize {name}", url=url))
        message = await interaction.followup.send(
            f"Open the secure {name} authorization page. After you approve, the meeting is added "
            "to your calendar automatically and the result will appear here.",
            view=view, ephemeral=True, wait=True
        )
        # Remember this message so the sign-in result can replace it later.
        state = url.rsplit("/", 1)[-1]
        _remember_auth_message(state, message)

    async def _send_subscribe_link(self, interaction):
        # Apple/Yahoo have no sign-in API for apps, so we offer a subscription
        # feed instead. Discord link buttons only allow https, so the button
        # opens a page that hands off to webcal:// on Apple devices.
        url = await asyncio.to_thread(subscribe_page_url)
        view = discord.ui.View()
        view.add_item(discord.ui.Button(label="Subscribe in Apple Calendar", url=url, emoji="🍎"))
        await interaction.response.send_message(
            "🍎 **Apple Calendar / Other**\n"
            "Tap the button, then choose **Subscribe**. The meeting is added and stays up to date "
            "automatically when its details change.\n"
            "Using Yahoo or another app? The same page shows a link you can paste into "
            "*Add calendar → From URL*.\n"
            "To remove it later, unsubscribe in your calendar app.",
            view=view, ephemeral=True
        )

    @discord.ui.select(
        custom_id="cal:choose",
        row=1,
        placeholder="Connect calendar…",
        options=[
            discord.SelectOption(label="Google Calendar", value="google", emoji="📅",
                                 description="Add to your Google Calendar"),
            discord.SelectOption(label="Outlook", value="microsoft", emoji="📨",
                                 description="Add to your Outlook / Microsoft 365 calendar"),
            discord.SelectOption(label="Apple Calendar / Other", value="apple", emoji="🍎",
                                 description="iPhone, Mac, Yahoo and other calendar apps"),
        ],
    )
    async def choose_calendar(self, interaction: discord.Interaction, select: discord.ui.Select):
        provider = select.values[0]
        try:
            if provider == "apple":
                await self._send_subscribe_link(interaction)
                return
            name, url_fn = AUTH_PROVIDERS[provider]
            connection = await asyncio.to_thread(get_connection, str(interaction.user.id), provider)
            if connection:
                # Already connected: offer Refresh / Disconnect instead of signing in again.
                await interaction.response.send_message(
                    _connected_text(name, connection), view=manage_view(provider), ephemeral=True)
                return
            await self._send_auth_link(interaction, name, url_fn)
        finally:
            # The panel is shared: clear the selection so the same option can be
            # picked again (Discord ignores re-selecting the current value).
            try:
                event = await asyncio.to_thread(load_event)
                await interaction.message.edit(view=panel_view(event))
            except (discord.HTTPException, EventError):
                pass

def _connected_text(name, connection, note=""):
    account = connection.get("account_email") or "your account"
    text = f"✅ **{name}** is connected as `{account}`."
    return f"{text}\n{note}" if note else text

def _refresh_text(name, counts):
    parts = []
    if counts["updated"]:
        parts.append("the meeting was updated to the latest details")
    if counts["added"]:
        parts.append("the meeting was added again")
    if counts["removed"]:
        parts.append(f"{counts['removed']} old meeting(s) removed")
    return f"🔄 Refreshed your {name}: " + ", ".join(parts) + "."

def _disconnect_text(provider, name, result):
    lines = [f"🔌 **{name}** disconnected."]
    if result["deleted"]:
        lines.append(f"Removed {result['deleted']} meeting(s) from your calendar.")
    if result["failed"]:
        lines.append(f"⚠️ {result['failed']} meeting(s) couldn't be removed (access may already be gone). "
                     "Please delete them from your calendar manually.")
    if provider == "google":
        lines.append("The bot's access to your Google account was revoked." if result["revoked"]
                     else "To fully remove the bot's access, visit https://myaccount.google.com/permissions")
    else:
        lines.append("To also remove the app from your Microsoft account, visit "
                     "https://account.live.com/consent/Manage (personal) or "
                     "https://myapps.microsoft.com (work/school).")
    return "\n".join(lines)

def _error_hint(exc):
    msg = str(exc)
    # Our own "not connected" / "session expired" messages are safe and useful to show.
    if "not connected" in msg or "session expired" in msg:
        return msg
    return "Something went wrong. Please try again later."

def _confirm_text(name):
    return (f"⚠️ **Disconnect {name}?**\nThis deletes every meeting this bot added to your {name} "
            "and removes the bot's access. This can't be undone.")

# Refresh / Disconnect / confirm buttons are DynamicItems: the provider is part
# of the custom_id (e.g. "cal:refresh:google"), so discord.py can rebuild the
# button from any old message after a restart, and they never time out.
_PROVIDER = r"(?P<provider>google|microsoft)"

def manage_view(provider):
    """Shown when the chosen calendar is already connected."""
    view = discord.ui.View(timeout=None)
    view.add_item(RefreshButton(provider))
    view.add_item(DisconnectButton(provider))
    return view

def confirm_view(provider):
    view = discord.ui.View(timeout=None)
    view.add_item(ConfirmDisconnectButton(provider))
    view.add_item(CancelDisconnectButton(provider))
    return view

class RefreshButton(discord.ui.DynamicItem[discord.ui.Button], template=r"cal:refresh:" + _PROVIDER):
    def __init__(self, provider):
        super().__init__(discord.ui.Button(label="Refresh", style=discord.ButtonStyle.primary,
                                           emoji="🔄", custom_id=f"cal:refresh:{provider}"))
        self.provider = provider

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["provider"])

    async def callback(self, interaction: discord.Interaction):
        name = AUTH_PROVIDERS[self.provider][0]
        await interaction.response.defer()
        user_id = str(interaction.user.id)
        connection = await asyncio.to_thread(get_connection, user_id, self.provider)
        if not connection:
            await interaction.edit_original_response(
                content=f"**{name}** is no longer connected. Pick it again in the calendar panel to connect it.", view=None)
            return
        try:
            event = await asyncio.to_thread(load_event)
            counts = await asyncio.to_thread(refresh_events, user_id, self.provider, event)
            note = _refresh_text(name, counts)
        except Exception as exc:
            log.exception("Refresh of %s failed for user %s", self.provider, user_id)
            note = f"⚠️ Refresh failed: {_error_hint(exc)}"
        await interaction.edit_original_response(
            content=_connected_text(name, connection, note), view=manage_view(self.provider))

class DisconnectButton(discord.ui.DynamicItem[discord.ui.Button], template=r"cal:disconnect:" + _PROVIDER):
    def __init__(self, provider):
        super().__init__(discord.ui.Button(label="Disconnect", style=discord.ButtonStyle.danger,
                                           emoji="🔌", custom_id=f"cal:disconnect:{provider}"))
        self.provider = provider

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["provider"])

    async def callback(self, interaction: discord.Interaction):
        name = AUTH_PROVIDERS[self.provider][0]
        await interaction.response.edit_message(content=_confirm_text(name), view=confirm_view(self.provider))

class ConfirmDisconnectButton(discord.ui.DynamicItem[discord.ui.Button], template=r"cal:disconnect-yes:" + _PROVIDER):
    def __init__(self, provider):
        super().__init__(discord.ui.Button(label="Yes, disconnect", style=discord.ButtonStyle.danger,
                                           custom_id=f"cal:disconnect-yes:{provider}"))
        self.provider = provider

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["provider"])

    async def callback(self, interaction: discord.Interaction):
        name = AUTH_PROVIDERS[self.provider][0]
        await interaction.response.defer()
        user_id = str(interaction.user.id)
        try:
            result = await asyncio.to_thread(disconnect_provider, user_id, self.provider)
            text = _disconnect_text(self.provider, name, result)
        except Exception:
            log.exception("Disconnect of %s failed for user %s", self.provider, user_id)
            text = "⚠️ Disconnect failed. Please try again later."
        await interaction.edit_original_response(content=text, view=None)

class CancelDisconnectButton(discord.ui.DynamicItem[discord.ui.Button], template=r"cal:disconnect-no:" + _PROVIDER):
    def __init__(self, provider):
        super().__init__(discord.ui.Button(label="Cancel", style=discord.ButtonStyle.secondary,
                                           custom_id=f"cal:disconnect-no:{provider}"))
        self.provider = provider

    @classmethod
    async def from_custom_id(cls, interaction, item, match):
        return cls(match["provider"])

    async def callback(self, interaction: discord.Interaction):
        name = AUTH_PROVIDERS[self.provider][0]
        connection = await asyncio.to_thread(get_connection, str(interaction.user.id), self.provider)
        if not connection:
            await interaction.response.edit_message(content=f"**{name}** is not connected.", view=None)
            return
        await interaction.response.edit_message(
            content=_connected_text(name, connection), view=manage_view(self.provider))

# ---------------------------------------------------------------------------
# Calendar panel: one permanent public message per channel, posted by an admin.
# ---------------------------------------------------------------------------

def panel_text(event):
    """Panel message text. The countdown is rewritten every second by update_panels;
    the <t:...:F> timestamp shows in each viewer's own time zone."""
    start, end = event["next_start"], event["next_end"]
    lines = [f"📅 **{event['title']}**"]
    if event.get("rrule"):
        local = start.strftime("%I:%M %p").lstrip("0")
        zone = start.tzname() or event.get("tzid") or ""
        lines.append(f"🔁 Repeats {describe_rrule(event['rrule'])} at {local} {zone}".rstrip())
    now = datetime.now(timezone.utc)
    if is_live(event, now):
        lines.append(f"🔴 **Meeting in progress** · ⏳ ends in **{_remaining(end - now)}**")
    else:
        lines.append(f"🗓️ Next: <t:{int(start.timestamp())}:F>")
        lines.append(f"⏳ Starts in **{_remaining(start - now)}**")
    lines.append("")
    lines.append("Pick your calendar below to add this meeting. Only you will see your replies.")
    return "\n".join(lines)

def _remaining(delta):
    """'2d 4h 12m 09s' style countdown, to the second."""
    total = max(0, int(delta.total_seconds()))
    days, rest = divmod(total, 86400)
    hours, rest = divmod(rest, 3600)
    mins, secs = divmod(rest, 60)
    if days:
        return f"{days}d {hours}h {mins:02d}m {secs:02d}s"
    if hours:
        return f"{hours}h {mins:02d}m {secs:02d}s"
    return f"{mins}m {secs:02d}s"

def panel_view(event):
    """Dropdown, plus a Join button only while the meeting is live."""
    return CalendarChoiceView(join_url=event.get("join_url") if is_live(event) else None)

def _save_panel(message):
    with connect() as db:
        db.execute("INSERT OR REPLACE INTO panels(message_id, channel_id, guild_id) VALUES(?,?,?)",
                   (str(message.id), str(message.channel.id),
                    str(message.guild.id) if message.guild else None))

def _list_panels():
    with connect() as db:
        return [(r["message_id"], r["channel_id"]) for r in db.execute("SELECT message_id, channel_id FROM panels")]

def _forget_panel(message_id):
    with connect() as db:
        db.execute("DELETE FROM panels WHERE message_id=?", (str(message_id),))

_panel_cache: dict[str, str] = {}    # message_id -> text last written
_panel_live: dict[str, bool] = {}    # message_id -> live state of the buttons last sent
_event_cache = {"mtime": None, "event": None, "loaded": 0.0}

def _current_event():
    """The meeting, re-read only when the ICS file changes, the cached meeting has
    ended (to move on to the next one), or once a minute as a safety net."""
    mtime = ICS_PATH.stat().st_mtime
    cached = _event_cache["event"]
    if (cached is None or mtime != _event_cache["mtime"]
            or datetime.now(timezone.utc) >= cached["next_end"]
            or time.monotonic() - _event_cache["loaded"] > 60):
        _event_cache.update(event=load_event(), mtime=mtime, loaded=time.monotonic())
    return _event_cache["event"]

# Runs every 15 seconds (per-second edits got rate-limited by Discord). tasks.loop waits for each run to
# finish, so if Discord is slow or rate-limits us (discord.py waits on 429s
# automatically), edits never pile up: the next run just starts later.
@tasks.loop(seconds=15)
async def update_panels():
    try:
        event = await asyncio.to_thread(_current_event)
    except (EventError, OSError) as exc:
        log.error("Panel update skipped, ICS error: %s", exc)
        await asyncio.sleep(30)
        return
    text = panel_text(event)
    live = is_live(event)
    for message_id, channel_id in await asyncio.to_thread(_list_panels):
        if _panel_cache.get(message_id) == text:
            continue
        try:
            channel = bot.get_channel(int(channel_id)) or await bot.fetch_channel(int(channel_id))
            message = channel.get_partial_message(int(message_id))
            if _panel_live.get(message_id) != live:
                # Live state changed (or first edit since start): send buttons too.
                await message.edit(content=text, view=panel_view(event))
                _panel_live[message_id] = live
            else:
                await message.edit(content=text)
            _panel_cache[message_id] = text
        except discord.NotFound:
            log.info("Panel %s was deleted; forgetting it", message_id)
            await asyncio.to_thread(_forget_panel, message_id)
        except discord.HTTPException:
            log.exception("Could not update panel %s", message_id)
            await asyncio.sleep(5)

@update_panels.before_loop
async def _wait_until_ready():
    await bot.wait_until_ready()

class CalendarBot(commands.Bot):
    async def setup_hook(self):
        # Re-attach handlers for components on messages sent before a restart.
        self.add_view(CalendarChoiceView())
        self.add_dynamic_items(RefreshButton, DisconnectButton,
                               ConfirmDisconnectButton, CancelDisconnectButton)
        update_panels.start()
        await self.tree.sync()

intents = discord.Intents.default()
bot = CalendarBot(command_prefix="!", intents=intents)

@bot.event
async def on_ready():
    log.info("Discord bot logged in as %s (ID: %s)", bot.user, bot.user.id)

@bot.tree.command(name="calendar-panel",
                  description="Post the permanent calendar panel in this channel (admins only)")
@app_commands.guild_only()
# Only members with Manage Server see/use this; server admins can adjust it under
# Server Settings → Integrations.
@app_commands.default_permissions(manage_guild=True)
async def calendar_panel(interaction: discord.Interaction):
    try:
        event = await asyncio.to_thread(load_event)
    except EventError as exc:
        log.error("ICS error: %s", exc)
        await interaction.response.send_message(
            f"⚠️ The meeting file has a problem: {exc}", ephemeral=True)
        return
    try:
        message = await interaction.channel.send(panel_text(event), view=panel_view(event))
    except discord.Forbidden:
        await interaction.response.send_message(
            "⚠️ I don't have permission to send messages in this channel.", ephemeral=True)
        return
    await asyncio.to_thread(_save_panel, message)
    _panel_cache[str(message.id)] = panel_text(event)
    _panel_live[str(message.id)] = is_live(event)
    await interaction.response.send_message(
        "✅ Calendar panel posted. It updates itself every 15 seconds (countdown, live status, Join button). "
        "You can pin it so members can find it easily.", ephemeral=True)
