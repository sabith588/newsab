# Minimal launcher: start the Telegram bot implementation
import os

try:
    from telegram_bot import main as telegram_main
except Exception:
    telegram_main = None

if __name__ == "__main__":
    if telegram_main:
        telegram_main()
    else:
        print("telegram_bot.py not available or failed to import. Run telegram_bot.py directly.")
