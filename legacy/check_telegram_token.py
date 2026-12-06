import asyncio
from telegram import Bot

TOKEN = "8955007458:AAEkIugpSHeHS3JXQqR-2ukprVPY3_-ptlg"

async def main():
    bot = Bot(TOKEN)
    me = await bot.get_me()
    print("Bot ID:", me.id)
    print("Username:", me.username)
    print("Name:", me.first_name)

asyncio.run(main())
