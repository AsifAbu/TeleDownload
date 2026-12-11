#!/usr/bin/env python3
"""
Telegram Video Downloader
Works on Android (Termux), macOS, Linux, Windows.

Setup (one time):
  pip install telethon

Usage:
  python tg_download.py                        # Interactive menu
  python tg_download.py <telegram_link>        # Download one video by link
  python tg_download.py --group                # Browse groups & download videos

First run asks for Telegram API credentials.
Get them at: https://my.telegram.org -> API Development Tools
"""

import asyncio
import os
import re
import sys
import json
from datetime import datetime

try:
    from telethon import TelegramClient
    from telethon.errors import SessionPasswordNeededError
    from telethon.tl.types import (
        MessageMediaDocument,
        MessageMediaPhoto,
        DocumentAttributeVideo,
        DocumentAttributeFilename,
        DocumentAttributeAudio,
    )
except ImportError:
    print("Telethon not installed. Run:")
    print("  pip install telethon")
    sys.exit(1)


# --- Paths ---
HOME = os.path.expanduser("~")
CONFIG_FILE = os.path.join(HOME, ".tg_downloader_config.json")
SESSION_FILE = os.path.join(HOME, ".tg_downloader_session")

ANDROID_SHARED = os.path.join(HOME, "storage", "shared")
if os.path.isdir(ANDROID_SHARED):
    DOWNLOAD_DIR = os.path.join(ANDROID_SHARED, "TelegramDownloads")
else:
    DOWNLOAD_DIR = os.path.join(HOME, "TelegramDownloads")


def load_config():
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE) as f:
            return json.load(f)
    return {}


def save_config(cfg):
    with open(CONFIG_FILE, "w") as f:
        json.dump(cfg, f, indent=2)


def parse_link(link):
    link = link.strip()
    m = re.match(r"https?://t\.me/c/(\d+)/(\d+)", link)
    if m:
        return int("-100" + m.group(1)), int(m.group(2))
    m = re.match(r"https?://t\.me/([A-Za-z0-9_]+)/(\d+)", link)
    if m:
        return m.group(1), int(m.group(2))
    return None, None


def format_size(size_bytes):
    if not size_bytes:
        return "unknown size"
    if size_bytes < 1024:
        return f"{size_bytes} B"
    elif size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    elif size_bytes < 1024 * 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.1f} MB"
    else:
        return f"{size_bytes / (1024 * 1024 * 1024):.2f} GB"


def is_video_message(message):
    if not message or not message.media:
        return False
    if isinstance(message.media, MessageMediaDocument) and message.media.document:
        doc = message.media.document
        for attr in doc.attributes:
            if isinstance(attr, DocumentAttributeVideo):
                return True
            if isinstance(attr, DocumentAttributeFilename):
                name = attr.file_name.lower()
                if any(name.endswith(ext) for ext in (".mp4", ".mkv", ".avi", ".mov", ".webm", ".3gp")):
                    return True
    return False


def get_filename(message):
    if hasattr(message.media, "document") and message.media.document:
        for attr in message.media.document.attributes:
            if isinstance(attr, DocumentAttributeFilename) and attr.file_name:
                return attr.file_name
    return f"video_{message.id}.mp4"


def get_file_size(message):
    if hasattr(message.media, "document") and message.media.document:
        return message.media.document.size or 0
    return 0


def print_progress(received, total):
    if total:
        pct = int(received / total * 100)
        bar_len = 30
        filled = int(bar_len * received / total)
        bar = "█" * filled + "░" * (bar_len - filled)
        done_mb = received / (1024 * 1024)
        total_mb = total / (1024 * 1024)
        print(f"\r  [{bar}] {pct:3d}%  {done_mb:.1f}/{total_mb:.1f} MB", end="", flush=True)


async def setup_client():
    cfg = load_config()
    if not cfg.get("api_id"):
        print()
        print("--- First-time Setup ---")
        print()
        print("You need Telegram API credentials.")
        print("1. Go to https://my.telegram.org")
        print("2. Log in with your phone number")
        print("3. Click 'API Development Tools'")
        print("4. Create an app (any name works)")
        print("5. Copy API ID and API Hash below")
        print()
        cfg["api_id"] = input("API ID (number): ").strip()
        cfg["api_hash"] = input("API Hash: ").strip()
        cfg["phone"] = input("Phone (with country code, e.g. +91...): ").strip()
        save_config(cfg)
        print("\nCredentials saved!\n")

    client = TelegramClient(SESSION_FILE, int(cfg["api_id"]), cfg["api_hash"])
    await client.connect()

    if not await client.is_user_authorized():
        print(f"Sending code to {cfg['phone']}...")
        await client.send_code_request(cfg["phone"])
        code = input("Enter code from Telegram: ").strip()
        try:
            await client.sign_in(cfg["phone"], code)
        except SessionPasswordNeededError:
            pw = input("2FA password: ").strip()
            await client.sign_in(password=pw)
        print("Logged in!\n")

    return client, cfg


async def download_one(client, link):
    """Download a single video by Telegram link."""
    chat, msg_id = parse_link(link)
    if chat is None:
        print("Invalid link format.")
        return

    print("Fetching message...")
    try:
        message = await client.get_messages(chat, ids=msg_id)
    except Exception as e:
        print(f"Error: {e}")
        return

    if not message or not message.media:
        print("No media found in this message.")
        return

    filename = get_filename(message)
    file_size = get_file_size(message)

    print(f"  File: {filename}")
    print(f"  Size: {format_size(file_size)}")

    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    filepath = os.path.join(DOWNLOAD_DIR, filename)

    if os.path.exists(filepath) and file_size and os.path.getsize(filepath) == file_size:
        print(f"  Already exists, skipping.")
        return

    print("  Downloading...")
    await client.download_media(message, file=filepath, progress_callback=print_progress)
    print(f"\n  Saved: {filepath}")


async def browse_groups(client):
    """List groups and download videos from chosen group."""
    print("\nFetching your groups and channels...\n")

    dialogs = []
    async for dialog in client.iter_dialogs():
        if dialog.is_group or dialog.is_channel:
            dialogs.append(dialog)

    if not dialogs:
        print("No groups/channels found.")
        return

    # Show groups
    print(f"Found {len(dialogs)} groups/channels:\n")
    for i, d in enumerate(dialogs, 1):
        members = ""
        if hasattr(d.entity, "participants_count") and d.entity.participants_count:
            members = f" ({d.entity.participants_count} members)"
        print(f"  {i:3d}. {d.name}{members}")

    print()
    choice = input("Enter group number (or 'q' to go back): ").strip()
    if choice.lower() in ("q", "quit", ""):
        return

    try:
        idx = int(choice) - 1
        dialog = dialogs[idx]
    except (ValueError, IndexError):
        print("Invalid choice.")
        return

    await browse_group_videos(client, dialog)


async def browse_group_videos(client, dialog):
    """List and download videos from a specific group."""
    print(f"\nScanning videos in '{dialog.name}'...")
    print("(This may take a moment for large groups)\n")

    videos = []
    count = 0
    async for message in client.iter_messages(dialog.entity):
        count += 1
        if count % 500 == 0:
            print(f"  Scanned {count} messages, found {len(videos)} videos so far...", flush=True)
        if is_video_message(message):
            videos.append(message)
        if len(videos) >= 500:
            print("  (Showing first 500 videos)")
            break

    if not videos:
        print("No videos found in this group.")
        return

    print(f"\nFound {len(videos)} videos:\n")

    total_size = 0
    for i, msg in enumerate(videos, 1):
        filename = get_filename(msg)
        size = get_file_size(msg)
        total_size += size
        date = msg.date.strftime("%Y-%m-%d") if msg.date else "unknown"
        caption = ""
        if msg.text:
            caption = f" - {msg.text[:50]}{'...' if len(msg.text) > 50 else ''}"
        print(f"  {i:3d}. [{date}] {filename} ({format_size(size)}){caption}")

    print(f"\n  Total size: {format_size(total_size)}")
    print()
    print("Options:")
    print("  'all'       - Download ALL videos")
    print("  '1,3,5'     - Download specific videos (comma-separated)")
    print("  '1-10'      - Download a range")
    print("  'new'       - Download only videos not already saved")
    print("  'q'         - Go back")
    print()

    choice = input("Your choice: ").strip().lower()

    if choice in ("q", "quit", ""):
        return

    # Determine which videos to download
    to_download = []

    if choice == "all":
        to_download = list(range(len(videos)))
    elif choice == "new":
        os.makedirs(DOWNLOAD_DIR, exist_ok=True)
        existing = set(os.listdir(DOWNLOAD_DIR))
        for i, msg in enumerate(videos):
            if get_filename(msg) not in existing:
                to_download.append(i)
        if not to_download:
            print("\nAll videos already downloaded!")
            return
        print(f"\n{len(to_download)} new videos to download.")
    elif "-" in choice and choice.replace("-", "").replace(" ", "").isdigit():
        parts = choice.split("-")
        start = int(parts[0]) - 1
        end = int(parts[1])
        to_download = list(range(max(0, start), min(end, len(videos))))
    elif "," in choice or choice.isdigit():
        nums = [n.strip() for n in choice.split(",")]
        for n in nums:
            if n.isdigit():
                idx = int(n) - 1
                if 0 <= idx < len(videos):
                    to_download.append(idx)
    else:
        print("Invalid choice.")
        return

    if not to_download:
        print("Nothing to download.")
        return

    # Create group subfolder
    safe_name = re.sub(r'[^\w\s-]', '', dialog.name).strip()[:50]
    group_dir = os.path.join(DOWNLOAD_DIR, safe_name)
    os.makedirs(group_dir, exist_ok=True)

    print(f"\nDownloading {len(to_download)} videos to: {group_dir}\n")

    downloaded = 0
    skipped = 0
    failed = 0

    for idx in to_download:
        msg = videos[idx]
        filename = get_filename(msg)
        file_size = get_file_size(msg)
        filepath = os.path.join(group_dir, filename)

        # Skip if already exists with same size
        if os.path.exists(filepath) and file_size and os.path.getsize(filepath) == file_size:
            print(f"  [{downloaded + skipped + failed + 1}/{len(to_download)}] {filename} - already exists, skipping")
            skipped += 1
            continue

        print(f"  [{downloaded + skipped + failed + 1}/{len(to_download)}] {filename} ({format_size(file_size)})")

        try:
            await client.download_media(msg, file=filepath, progress_callback=print_progress)
            print()
            downloaded += 1
        except Exception as e:
            print(f"\n  Error: {e}")
            failed += 1

    print()
    print(f"Done! Downloaded: {downloaded}, Skipped: {skipped}, Failed: {failed}")
    print(f"Saved to: {group_dir}")


async def main():
    print()
    print("╔══════════════════════════════════════╗")
    print("║   Telegram Video Downloader          ║")
    print("╚══════════════════════════════════════╝")

    client, cfg = await setup_client()

    me = await client.get_me()
    print(f"Logged in as: {me.first_name}")
    print(f"Download folder: {DOWNLOAD_DIR}")

    # If a link was passed as argument, download it directly
    if len(sys.argv) > 1 and sys.argv[1].startswith("http"):
        await download_one(client, sys.argv[1])
        await client.disconnect()
        return

    # Interactive menu
    while True:
        print()
        print("┌─────────────────────────────────┐")
        print("│  1. Browse groups & download     │")
        print("│  2. Download by link             │")
        print("│  3. Quit                         │")
        print("└─────────────────────────────────┘")
        print()
        choice = input("Choose (1/2/3): ").strip()

        if choice == "1":
            await browse_groups(client)
        elif choice == "2":
            link = input("\nPaste Telegram link: ").strip()
            if link:
                await download_one(client, link)
        elif choice == "3" or choice.lower() in ("q", "quit", "exit"):
            break
        else:
            print("Invalid choice.")

    await client.disconnect()
    print("Bye!")


if __name__ == "__main__":
    asyncio.run(main())
