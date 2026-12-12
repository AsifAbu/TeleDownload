"""Telegram video downloader using Telethon (pure Python, Android-compatible)."""

import asyncio
import os
import re
from telethon import TelegramClient, utils
from telethon.errors import SessionPasswordNeededError


class DownloadCancelled(Exception):
    """The user cancelled; `saved` lists the (filepath, filename) already finished."""

    def __init__(self, saved):
        super().__init__('Download cancelled')
        self.saved = list(saved)


class TelegramDownloader:
    def __init__(self, api_id, api_hash, session):
        """`session` is a session file path or a Telethon Session (e.g. StringSession)."""
        self.api_id = int(api_id)
        self.api_hash = str(api_hash)
        self.client = TelegramClient(session, self.api_id, self.api_hash)
        self._connected = False

    def export_session(self):
        """The login as a string, so another process can use it without
        sharing (and locking) the SQLite session file."""
        from telethon.sessions import StringSession
        return StringSession.save(self.client.session)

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

        """Return (chat, msg_id). msg_id is None for a link to a whole group.

        Accepts t.me/c/CHAT/MSG, t.me/c/CHAT/TOPIC/MSG (forum topics),
        t.me/USERNAME/MSG, and group links without a message: t.me/c/CHAT,
        t.me/USERNAME.
        """
        link = link.strip()

        # Private group/channel, optionally inside a forum topic
        m = re.match(r'https?://t\.me/c/(\d+)(?:/(?:\d+/)?(\d+))?/?(?:[?#].*)?$', link)
        if m:
            chat_id = int('-100' + m.group(1))
            return chat_id, int(m.group(2)) if m.group(2) else None

        # Public channel/group, optionally inside a forum topic
        m = re.match(
            r'https?://t\.me/([A-Za-z][A-Za-z0-9_]{3,})(?:/(?:\d+/)?(\d+))?/?(?:[?#].*)?$',
            link)
        if m and m.group(1).lower() not in ('c', 'joinchat', 'addstickers', 'share'):
            return m.group(1), int(m.group(2)) if m.group(2) else None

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

    @staticmethod
    def _is_downloadable_file(message):
        """Videos and documents; not stickers, voice notes, GIFs or link previews."""
        if not message or not message.media or not message.file:
            return False
        if message.sticker or message.voice or message.gif or message.web_preview:
            return False
        return bool(message.video or message.document)

    def _scan_item(self, message):
        return {
            'id': message.id,
            'filename': self._filename_for(message),
            'size': (message.file.size if message.file else 0) or 0,
            'is_video': bool(message.video),
        }

    async def _link_messages(self, link):
        """The media messages a message link points to (its whole album)."""
        chat, msg_id = self.parse_link(link)
        if chat is None:
            raise ValueError("Invalid Telegram link format")
        if msg_id is None:
            raise ValueError("This is a group link; use Scan to pick files")

        message = await self.client.get_messages(chat, ids=msg_id)
        if not message:
            raise ValueError("Message not found. Are you a member of this group?")
        if not message.media:
            raise ValueError("This message has no media attached")

        # Always take the whole album. Telegram's "Copy Link" on an album item
        # often adds "?single", but the user wants every file in the post.
        return chat, await self._album_messages(chat, message)

    async def scan(self, link, group_limit=500):
        """List the files behind a link without downloading them.

        A message link lists the files of that post (all of its album).
        A group link lists videos/files from the latest `group_limit` messages,
        newest first. Returns (chat, items, is_group_scan); each item is a dict
        with id, filename, size, is_video.
        """
        chat, msg_id = self.parse_link(link)
        if chat is None:
            raise ValueError("Invalid Telegram link format")

        if msg_id is not None:
            chat, messages = await self._link_messages(link)
            return chat, [self._scan_item(m) for m in messages], False

        items = []
        async for message in self.client.iter_messages(chat, limit=group_limit):
            if self._is_downloadable_file(message):
                items.append(self._scan_item(message))
        return chat, items, True

    @staticmethod
    def _unique_path(output_dir, filename, msg_id):
        """Avoid overwriting: many group files share names like 'video.mp4'."""
        path = os.path.join(output_dir, filename)
        if os.path.exists(path):
            stem, ext = os.path.splitext(filename)
            filename = f"{stem}_{msg_id}{ext}"
            path = os.path.join(output_dir, filename)
        return path, filename

    async def _download_messages(self, messages, output_dir, progress_callback=None,
                                 should_cancel=None, on_current_file=None):
        """Download messages one by one.

        `should_cancel()` is checked before each file and on every progress
        update; when it returns True the current file is stopped and deleted
        and DownloadCancelled is raised, carrying the files already finished.
        `on_current_file(path)` is told which file is being written (None when
        it is complete), so a force-stopped process's partial file can be found.
        """
        os.makedirs(output_dir, exist_ok=True)
        results = []
        for index, msg in enumerate(messages, start=1):
            if should_cancel and should_cancel():
                raise DownloadCancelled(results)
            filepath, filename = self._unique_path(
                output_dir, self._filename_for(msg), msg.id)

            def _progress(received, total, index=index):
                # Raising here aborts Telethon's transfer loop mid-file.
                if should_cancel and should_cancel():
                    raise DownloadCancelled(results)
                if progress_callback:
                    progress_callback(index, len(messages), received, total)

            if on_current_file:
                on_current_file(filepath)
            try:
                await self.client.download_media(msg, file=filepath, progress_callback=_progress)
            except BaseException:
                # Don't leave a half-written file behind (cancel or error).
                try:
                    os.remove(filepath)
                except OSError:
                    pass
                raise
            if on_current_file:
                on_current_file(None)
            results.append((filepath, filename))
        return results

    async def download_selected(self, chat, msg_ids, output_dir, progress_callback=None,
                                should_cancel=None, on_current_file=None):
        """Download the scanned files the user ticked, in the order given."""
        messages = await self.client.get_messages(chat, ids=list(msg_ids))
        messages = [m for m in messages if m and m.media]
        if not messages:
            raise ValueError("The selected messages no longer exist")
        return await self._download_messages(
            messages, output_dir, progress_callback, should_cancel, on_current_file)

    async def prepare_job(self, link=None, chat=None, msg_ids=None):
        """Resolve a download into plain JSON data for the background service.

        The service starts with an empty entity cache, so it can't look up a
        private group by id; resolve the peer (with its access hash) here.
        Pass either a message link, or chat + msg_ids from a scan.
        """
        if msg_ids is None:
            chat, messages = await self._link_messages(link)
            msg_ids = [m.id for m in messages]
        peer = await self.client.get_input_entity(chat)
        return {'peer': self.peer_to_dict(peer), 'msg_ids': list(msg_ids)}

    @staticmethod
    def peer_to_dict(peer):
        from telethon.tl import types
        if isinstance(peer, types.InputPeerChannel):
            return {'type': 'channel', 'id': peer.channel_id, 'hash': peer.access_hash}
        if isinstance(peer, types.InputPeerChat):
            return {'type': 'chat', 'id': peer.chat_id}
        if isinstance(peer, types.InputPeerUser):
            return {'type': 'user', 'id': peer.user_id, 'hash': peer.access_hash}
        raise ValueError(f'Unsupported chat type: {type(peer).__name__}')

    @staticmethod
    def peer_from_dict(data):
        from telethon.tl import types
        if data['type'] == 'channel':
            return types.InputPeerChannel(data['id'], data['hash'])
        if data['type'] == 'chat':
            return types.InputPeerChat(data['id'])
        return types.InputPeerUser(data['id'], data['hash'])

    async def download_video(self, link, output_dir, progress_callback=None,
                             should_cancel=None):
        """Download every file a message link points to (the whole album).

        Returns a list of (filepath, filename). progress_callback is called as
        (file_index, file_count, received_bytes, total_bytes).
        """
        _, messages = await self._link_messages(link)
        return await self._download_messages(
            messages, output_dir, progress_callback, should_cancel)

    async def disconnect(self):
        if self._connected:
            await self.client.disconnect()
            self._connected = False
