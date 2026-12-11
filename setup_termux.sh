#!/data/data/com.termux/files/usr/bin/bash
# ------------------------------------------------------------------
# Termux setup: quick alternative to building an APK.
# Install Termux from F-Droid, open it, and paste this whole script.
# ------------------------------------------------------------------

set -e

echo "=== Installing Python and dependencies ==="
pkg update -y
pkg install -y python openssl libffi

pip install --upgrade pip
pip install telethon pyaes rsa

echo ""
echo "=== Setup complete! ==="
echo ""
echo "To download a video, run:"
echo "  python ~/tg_download.py"
echo ""
echo "First run will ask for your API ID, API Hash, and phone number."
echo "Get API credentials at https://my.telegram.org"
echo ""

# Create the CLI download script
cat > ~/tg_download.py << 'PYEOF'
"""Simple CLI Telegram video downloader for Termux."""

import asyncio
import os
import json
import sys

# Add the project dir to path if running from there
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from telethon import TelegramClient
from telethon.errors import SessionPasswordNeededError
import re

CONFIG_FILE = os.path.expanduser('~/tg_config.json')
SESSION_FILE = os.path.expanduser('~/tg_session')
DOWNLOAD_DIR = os.path.expanduser('~/storage/shared/TelegramDownloads')


def load_config():
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE) as f:
            return json.load(f)
    return {}


def save_config(cfg):
    with open(CONFIG_FILE, 'w') as f:
        json.dump(cfg, f)


def parse_link(link):
    link = link.strip()
    m = re.match(r'https?://t\.me/c/(\d+)/(\d+)', link)
    if m:
        return int('-100' + m.group(1)), int(m.group(2))
    m = re.match(r'https?://t\.me/([A-Za-z0-9_]+)/(\d+)', link)
    if m:
        return m.group(1), int(m.group(2))
    return None, None


async def main():
    cfg = load_config()

    if not cfg.get('api_id'):
        print('\n--- First-time setup ---')
        print('Go to https://my.telegram.org -> API Development Tools')
        print('Create an app and enter the credentials below.\n')
        cfg['api_id'] = input('API ID: ').strip()
        cfg['api_hash'] = input('API Hash: ').strip()
        cfg['phone'] = input('Phone (with country code, e.g. +91...): ').strip()
        save_config(cfg)

    client = TelegramClient(SESSION_FILE, int(cfg['api_id']), cfg['api_hash'])
    await client.connect()

    if not await client.is_user_authorized():
        await client.send_code_request(cfg['phone'])
        code = input('\nEnter the code sent to Telegram: ').strip()
        try:
            await client.sign_in(cfg['phone'], code)
        except SessionPasswordNeededError:
            pw = input('Enter your 2FA password: ').strip()
            await client.sign_in(password=pw)
        print('Logged in!\n')

    link = input('\nPaste Telegram video link: ').strip()
    chat, msg_id = parse_link(link)

    if chat is None:
        print('Invalid link format.')
        return

    print('Fetching message...')
    message = await client.get_messages(chat, ids=msg_id)

    if not message or not message.media:
        print('No media found in this message.')
        return

    filename = f'video_{msg_id}.mp4'
    if hasattr(message.media, 'document'):
        for attr in message.media.document.attributes:
            if hasattr(attr, 'file_name') and attr.file_name:
                filename = attr.file_name
                break

    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    filepath = os.path.join(DOWNLOAD_DIR, filename)

    total_size = getattr(getattr(message.media, 'document', None), 'size', 0)

    def progress(received, total):
        if total:
            pct = received / total * 100
            mb = received / (1024 * 1024)
            total_mb = total / (1024 * 1024)
            print(f'\rDownloading: {mb:.1f}/{total_mb:.1f} MB ({pct:.0f}%)', end='', flush=True)

    print(f'Downloading: {filename}')
    if total_size:
        print(f'Size: {total_size / (1024*1024):.1f} MB')

    await client.download_media(message, file=filepath, progress_callback=progress)

    print(f'\n\nSaved to: {filepath}')
    await client.disconnect()


if __name__ == '__main__':
    asyncio.run(main())
PYEOF

echo "CLI script created at ~/tg_download.py"
echo ""
echo "IMPORTANT: Run this once to allow Termux file access:"
echo "  termux-setup-storage"
