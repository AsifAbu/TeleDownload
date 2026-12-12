"""Telegram video downloader using Telethon (pure Python, Android-compatible)."""

import asyncio
import os
import re
from telethon import TelegramClient, utils
from telethon.errors import SessionPasswordNeededError


class TelegramDownloader:
    def __init__(self, api_id, api_hash, session_path):
        self.api_id = int(api_id)
        self.api_hash = str(api_hash)
        self.client = TelegramClient(session_path, self.api_id, self.api_hash)
        self._connected = False

    async def connect(self):
        await self.client.connect()
        self._connected = True
        return await self.client.is_user_authorized()

    async def send_code(self, phone):
        self._code_accepted = False  # a new code starts the sign-in over
        result = await self.client.send_code_request(phone)
        return result.phone_code_hash

    async def sign_in(self, phone, code, phone_code_hash=None, password=None):
        # Once Telegram accepts the code and asks for the 2FA password, the code
        # step is done: a retry must send only the password, not the code again.
        if not getattr(self, '_code_accepted', False):
            try:
                await self.client.sign_in(phone, code, phone_code_hash=phone_code_hash)
                return
            except SessionPasswordNeededError:
                self._code_accepted = True
                if not password:
                    raise ValueError(
                        'Code accepted. Your account has two-step verification: '
                        'enter your 2FA password and tap Verify again.')
        if not password:
            raise ValueError('Enter your 2FA password and tap Verify again.')
        await self.client.sign_in(password=password)

    async def is_authorized(self):
        if not self._connected:
            await self.connect()
        return await self.client.is_user_authorized()

    @staticmethod
    def parse_link(link):
        link = link.strip()

        # https://t.me/c/CHATID/MSGID (private group/channel)
        m = re.match(r'https?://t\.me/c/(\d+)/(\d+)', link)
        if m:
            chat_id = int('-100' + m.group(1))
            msg_id = int(m.group(2))
            return chat_id, msg_id

        # https://t.me/USERNAME/MSGID (public channel/group)
        m = re.match(r'https?://t\.me/([A-Za-z0-9_]+)/(\d+)', link)
        if m:
            username = m.group(1)
            msg_id = int(m.group(2))
            return username, msg_id

        return None, None

    async def get_video_info(self, link):
        chat, msg_id = self.parse_link(link)
        if chat is None:
            return None

        message = await self.client.get_messages(chat, ids=msg_id)
        if not message or not message.media:
            return None

        filename = f"video_{msg_id}.mp4"
        file_size = 0

        if hasattr(message.media, 'document'):
            doc = message.media.document
            file_size = doc.size or 0
            for attr in doc.attributes:
                if hasattr(attr, 'file_name') and attr.file_name:
                    filename = attr.file_name
                    break

        return {
            'filename': filename,
            'size': file_size,
            'size_mb': round(file_size / (1024 * 1024), 1),
            'caption': message.text or '',
        }

    async def _album_messages(self, chat, message):
        """All media messages in the same album as `message`, oldest first.

        Telegram sends an album (a post with several files) as separate
        messages sharing a grouped_id; a link points at only one of them.
        An album holds at most 10 items, so the rest are within 9 ids.
        """
        if not message.grouped_id:
            return [message]
        ids = list(range(max(1, message.id - 9), message.id + 10))
        nearby = await self.client.get_messages(chat, ids=ids)
        album = [m for m in nearby
                 if m and m.grouped_id == message.grouped_id and m.media]
        return sorted(album, key=lambda m: m.id) or [message]

    @staticmethod
    def _filename_for(message):
        doc = getattr(message.media, 'document', None)
        if doc is not None:
            for attr in doc.attributes:
                if getattr(attr, 'file_name', None):
                    return attr.file_name
        ext = utils.get_extension(message.media) or '.bin'
        kind = 'video' if ext in ('.mp4', '.mkv', '.mov', '.webm') else 'file'
        return f"{kind}_{message.id}{ext}"

    async def download_video(self, link, output_dir, progress_callback=None):
        """Download every file the link points to.

        Returns a list of (filepath, filename). progress_callback is called as
        (file_index, file_count, received_bytes, total_bytes).
        """
        chat, msg_id = self.parse_link(link)
        if chat is None:
            raise ValueError("Invalid Telegram link format")

        message = await self.client.get_messages(chat, ids=msg_id)
        if not message:
            raise ValueError("Message not found. Are you a member of this group?")
        if not message.media:
            raise ValueError("This message has no media attached")

        # Always take the whole album. Telegram's "Copy Link" on an album item
        # often adds "?single", but the user wants every file in the post.
        messages = await self._album_messages(chat, message)

        os.makedirs(output_dir, exist_ok=True)
        results = []
        for index, msg in enumerate(messages, start=1):
            filename = self._filename_for(msg)
            filepath = os.path.join(output_dir, filename)

            def _progress(received, total, index=index):
                if progress_callback:
                    progress_callback(index, len(messages), received, total)

            await self.client.download_media(msg, file=filepath, progress_callback=_progress)
            results.append((filepath, filename))

        return results

    async def disconnect(self):
        if self._connected:
            await self.client.disconnect()
            self._connected = False
