# Discord Zoom Calendar Bot (Python)

A Discord bot that reads one fixed Zoom `.ics` file and lets members:
- Add it to Google Calendar using Google OAuth.
- Add it to Outlook using Microsoft OAuth.
- Subscribe to it in Apple Calendar, Yahoo or any app that accepts a calendar link. No sign-in needed.

## Important behavior

- An admin (Manage Server permission) runs `/calendar-panel` in a channel. The bot posts a permanent panel with the meeting and a **Connect calendar** dropdown (Google, Outlook, Apple / other). Members use the panel; replies are private to each member. The panel updates itself when the ICS changes.
- OAuth is completed in the user's browser, not inside Discord.
- After OAuth, the meeting is added to the connected calendar automatically and the user is sent back to the Discord channel.
- Choosing an already-connected calendar shows **Refresh** (sync to the current ICS) and **Disconnect** (delete the bot's meetings, revoke access, unlink).
- The bot currently uses one fixed ICS file, selecting the first VEVENT in it.

## 1. Requirements

- Python 3.11+
- A Discord application and bot token
- A public HTTPS domain for OAuth callbacks in production
- Google Cloud OAuth web client, if you want Google Calendar
- Microsoft Entra app registration, if you want Outlook

## 2. Install

```bash
python -m venv .venv
# Windows:
.venv\Scripts\activate
# macOS/Linux:
source .venv/bin/activate

pip install -r requirements.txt
cp .env.example .env   # Windows Command Prompt: copy .env.example .env
```

Put your real Zoom file at `zoom-event.ics` (or start from `examples/sample-event.ics`). It is git-ignored so your meeting link and passcode stay private. Then fill in your credentials in `.env`. Set `PUBLIC_BASE_URL` to your own domain, because the sign-in and subscribe links are built from it.

## 3. Discord setup

1. Create an application at https://discord.com/developers/applications
2. Add a Bot under the Bot tab and copy its token.
3. Under OAuth2 > URL Generator, select `bot` and `applications.commands`.
4. Give it permissions to use application commands and send messages.
5. Open the generated invite URL and add it to your server.
6. Put the token in `DISCORD_TOKEN`.

No privileged message content intent is required.

## 4. Google OAuth setup

1. Create a Google Cloud project.
2. Enable Google Calendar API.
3. Configure the OAuth consent screen.
4. Create an OAuth Client ID of type **Web application**.
5. Add this authorized redirect URI exactly:
   `https://YOUR_DOMAIN/oauth/google/callback`
6. Put the client ID and secret in `.env`.

The initial scope is `calendar.events`. Public production use may require Google OAuth verification depending on the consent-screen configuration and audience.

## 5. Microsoft OAuth setup

1. Create an app registration in Microsoft Entra.
2. Configure supported account types (choose the accounts you intend to support).
3. Add a **Web** redirect URI:
   `https://YOUR_DOMAIN/oauth/microsoft/callback`
4. Create a client secret.
5. Add delegated Microsoft Graph permissions: `User.Read`, `Calendars.ReadWrite`, `offline_access`.
6. Grant consent as required by your tenant.
7. Put the app ID, secret and tenant setting in `.env`.

## 6. Apple and other calendars

There is nothing to register. The bot serves the meeting at a private link that starts with `PUBLIC_BASE_URL`. Set `FEED_TOKEN` in `.env` to a long random string and keep it. If you leave it empty, the bot makes one and stores it in its database, and people's subscriptions stop working if that database is deleted.

## 7. Run locally

For OAuth testing, use a public HTTPS tunnel (for example, Cloudflare Tunnel) and set the exact public callback URLs in both provider consoles and `.env`.

```bash
python -m app.main
```

The bot and OAuth callback server run together. Health check: `https://YOUR_DOMAIN/health`.

## 8. Run with Docker

Put `zoom-event.ics` in this folder first. Docker creates an empty folder with that name if the file is missing. The compose file publishes port 8000, so leave `PORT=8000` or change both.

```bash
cp .env.example .env
# Edit .env and add your real ICS file
docker compose up -d --build
docker compose logs -f
```

## 9. Test

1. Start the bot and OAuth server.
2. As an admin, run `/calendar-panel` in a channel, then use the panel's dropdown.
3. Choose Google or Outlook and complete authorization. The meeting is added automatically and you are sent back to Discord.
4. Choose **Apple Calendar / Other** and check that the subscribe page opens.

## Production hardening checklist

Before inviting the public:
- Put the OAuth callback server behind HTTPS.
- Restrict who can use the bot if desired (add a guild allowlist).
- Encrypt OAuth tokens at rest; this starter stores token JSON in SQLite without application-level encryption.
- Add a privacy policy and retention policy.
- Add structured logs and monitoring.
- Review Google OAuth verification and Microsoft publisher/tenant requirements.
- Check your timezone for repeating meetings in Outlook. The bot knows the Windows names of the most common timezones (`_IANA_TO_WINDOWS` in `app/calendar_services.py`) and sends any other name to Microsoft as it is.
- Test the actual Zoom ICS file, especially recurring meetings, updates and cancellations.

## Known limitations of this starter

- It reads one fixed ICS file and uses its first VEVENT.
- All-day events are not supported.
- Outlook gets daily, weekly and simple monthly repeats. For other repeat patterns, only the next meeting is added.
- Calendar event creation is idempotent for successful deliveries recorded by the bot, but provider-side duplicate reconciliation after a network timeout should be added before high-volume production use.
- Google/Microsoft connections are associated with the Discord user ID.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for how to set it up, test a change and send a pull request.

## License

MIT. See [LICENSE](LICENSE).
