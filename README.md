# Telegram Ref Bot (Render Worker)

## Files kept for deploy
- `bot.py` - bot source
- `requirements.txt` - Python dependencies
- `render.yaml` - Render Blueprint for a Worker
- `.env.example` - required environment variables
- `.gitignore` - local secret/cache ignores

## Deploy to Render
1. Push this folder to GitHub.
2. In Render: `New` -> `Blueprint` and select your repo.
3. Render will create a Worker from `render.yaml`.
4. In Worker `Environment` add:
   - `BOT_TOKEN` (required)
   - `RECROLL_GIF` (optional, Telegram file_id or URL)
   - `RECROLL_GIF_PATH` (optional, only if file exists on server)
5. Deploy.

## Notes
- This bot uses SQLite (`referral_bot.db`) in local disk.
- On free/ephemeral environments, DB may reset after restarts/redeploys.
- For persistent production data, migrate to Postgres.
