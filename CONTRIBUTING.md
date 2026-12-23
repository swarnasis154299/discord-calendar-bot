# Contributing to discord-calendar-bot

Thanks for helping. The bot adds a Zoom meeting to people's own calendars, so please be careful with anything that touches sign-in or tokens. I read every issue and pull request myself.

**Not sure where to start?** Open an issue and tell me what you want to change. For anything bigger than a small fix, please do that before you write code, so your time isn't wasted.

## Set it up

Follow the [README](README.md) with your own Discord application and a test server. `examples/sample-event.ics` is a safe meeting file to test with.

You can work on the web part without Google or Microsoft credentials. Only `DISCORD_TOKEN` is needed to start the bot.

## Test a change

There is no automated test suite yet.

1. Copy `examples/sample-event.ics` to `zoom-event.ics` and run `python -m app.main`.
2. Check that `http://localhost:8000/health` answers `{"status":"ok"}`.
3. Run `/calendar-panel` in your test server and use the dropdown.
4. If you changed Google or Outlook code, connect a test account, then try **Refresh** and **Disconnect**.

## How the code is laid out

- `app/bot.py`: the Discord panel, buttons and slash command
- `app/oauth.py`: Google and Microsoft sign-in
- `app/calendar_services.py`: adds, updates and removes calendar events
- `app/feed.py`: the subscription link for Apple and other calendars
- `app/ics_service.py`: reads the meeting file
- `app/db.py`: SQLite tables

Never put tokens, keys, `.env` files or real member data in an issue or pull request. For security problems, see [SECURITY.md](SECURITY.md).

## Send a pull request

1. Fork this repo and make a branch: `git checkout -b short-name-of-the-change`.
2. Keep it to one change. Two fixes are easier to review as two pull requests.
3. Run the checks above and say in the pull request what you ran and what you saw.
4. Update the README if a command, setting or default changes.

If you used an AI tool, that's fine. Please read and test the result yourself first, because I'll ask you about it.

By contributing, you agree that your work is released under this project's [MIT license](LICENSE).
