# RYZENx Passchanger — Telegram Bot

This is a high-performance Telegram bot for automated Microsoft account password recovery with secure OTP authentication, CAPTCHA handling, and admin controls.

## Files of interest
- `telegram_bot.py` — Main Telegram bot implementation with full admin panel and inline buttons.
- `passchanger.py` — Launcher that runs `telegram_bot.py`.
- `config.json` — Configuration (e.g., `webhook_url`, `captcha_channel_id`, `telegram_token`, `admin_id`).
- `requirements.txt` — Python dependencies.

## Setup
1. Create and activate a Python virtual environment.
2. Install dependencies:
```powershell
python -m pip install -r requirements.txt
```
3. Set environment variables (do NOT commit secrets):
```powershell
$env:TELEGRAM_TOKEN="<your_bot_token>"
$env:ADMIN_IDS="<your_telegram_id>"  # optional, numeric ID for admin
```
4. Start the bot:
```powershell
python passchanger.py
```

## Features
- **OTP Authentication:** Secure 6-digit one-time password system
- **Admin Panel:** Interactive buttons for user management and broadcasting
- **User Stats:** Track processing history and success rates
- **CAPTCHA Handling:** Automated and manual CAPTCHA solving
- **Broadcast System:** Send messages to all authorized users
- **User Management:** Authorize/revoke users with optional time limits

## Commands
**User:**
- `/start` - Bot introduction with quick start menu
- `/request_otp` - Get authentication code
- `/verify_otp <code>` - Verify and login
- `/process <email:pass> [newpass]` - Start password recovery
- `/status` - Check current session
- `/stats` - View personal statistics
- `/help` - View all commands

**Admin:**
- `/panel` - Admin control panel (interactive buttons)
- `/users` - List all authorized users with stats
- `/stats` - View global statistics
- `/broadcast <msg>` - Send message to all users
- `/auth <id> [mins]` - Authorize a user
- `/unauth <id>` - Revoke user access
- `/list_authed` - List authorized users
- `/set_webhook <url>` - Set webhook for notifications

## Notes
- The bot stores minimal state in `authorized_users.json` and `bot_stats.json` in the repository root.
- `captcha_channel_id` in `config.json` can be set to centralize CAPTCHA images.
- For security: rotate tokens if exposed in chat history.
- Generated passwords follow the format: `RYZENx######` (6 random digits)
