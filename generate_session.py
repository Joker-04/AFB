import asyncio
from getpass import getpass
from telethon import TelegramClient
from telethon.sessions import StringSession

async def main():
    api_id = int(input('API ID: ').strip())
    api_hash = getpass('API HASH (hidden): ').strip()
    client = TelegramClient(StringSession(), api_id, api_hash)
    await client.start()
    print('\nKeep this session string private. Anyone holding it can access your Telegram account:\n')
    print(client.session.save())
    await client.disconnect()

if __name__ == '__main__':
    asyncio.run(main())
