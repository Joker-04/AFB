# AFB — Auto Forward Bot

Standalone Telegram channel forwarding worker. AFB uses a Telethon user session to read channel history and publish to destination channels, with a BotFather bot for admin controls.

## Included features
- Historical backfill plus live new-message forwarding.
- Multiple source/destination routes.
- Forward mode (retains source attribution) and Copy mode (re-uploads without attribution).
- Admin-only route management, pause/resume and status commands.
- SQLite duplicate tracking and persistent backfill checkpoints.
- FloodWait and transient Telegram RPC retry handling.

## Telegram requirements
1. The account used for `SESSION_STRING` must be a member of each source channel.
2. That account must be an administrator allowed to post in each destination.
3. For private channels, join them with that account before creating routes.
4. AFB does not bypass protected-content restrictions or Telegram access controls.
5. Copy mode downloads and re-uploads media. Album items may be delivered individually in this initial version.

## Setup
1. Create a bot using [@BotFather](https://t.me/BotFather).
2. Get `API_ID` and `API_HASH` from [my.telegram.org](https://my.telegram.org).
3. Install Python 3.10+ and run `pip install -r requirements.txt`.
4. Run `python generate_session.py` on a trusted computer, sign in, and copy the generated session string privately.
5. Copy `.env.example` to `.env` and fill in the values. Never commit `.env` or share your session string.
6. Run `python main.py`.

## Admin commands
- `/start`, `/help`
- `/add SOURCE DESTINATION [forward|copy]`
- `/list`
- `/mode ROUTE_ID forward|copy`
- `/backfill ROUTE_ID`
- `/pause ROUTE_ID`, `/resume ROUTE_ID`
- `/remove ROUTE_ID`
- `/status`

Example: `/add @sourcechannel @destinationchannel forward`

## Render
Deploy as a **Background Worker**, not a web service. Set `API_ID`, `API_HASH`, `BOT_TOKEN`, `ADMIN_IDS`, and `SESSION_STRING` in the service environment. The included `render.yaml` configures a persistent disk for SQLite. Persistent disks may incur charges; without persistent storage, checkpoints and duplicate history may be lost on redeploy.

## Security
Never commit `.env`, API credentials, bot tokens or Telethon session strings. Use a dedicated Telegram account where possible and test with a small channel first.
