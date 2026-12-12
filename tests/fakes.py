"""Real Telethon message objects plus a fake client, so tests run offline."""

import datetime

from telethon.tl import types as T
from telethon.tl.custom.message import Message

NOW = datetime.datetime(2026, 1, 1)


def content(msg_id, size):
    """Deterministic bytes for a file, so resumed downloads can be checked."""
    return bytes((msg_id * 31 + i) % 251 for i in range(size))


def _document(size, mime, attributes):
    return T.Document(id=1, access_hash=1, file_reference=b'', date=NOW,
                      mime_type=mime, size=size, dc_id=1, attributes=attributes)


def make_msg(msg_id, kind='video', name=None, size=100, grouped_id=None, chat_id=123):
    attrs = [T.DocumentAttributeFilename(file_name=name)] if name else []
    if kind == 'video':
        media = T.MessageMediaDocument(document=_document(
            size, 'video/mp4', attrs + [T.DocumentAttributeVideo(duration=1, w=1, h=1)]))
    elif kind == 'doc':
        media = T.MessageMediaDocument(document=_document(size, 'application/pdf', attrs))
    elif kind == 'sticker':
        media = T.MessageMediaDocument(document=_document(size, 'image/webp', attrs + [
            T.DocumentAttributeSticker(alt='x', stickerset=T.InputStickerSetEmpty())]))
    elif kind == 'voice':
        media = T.MessageMediaDocument(document=_document(size, 'audio/ogg', attrs + [
            T.DocumentAttributeAudio(duration=1, voice=True)]))
    elif kind == 'gif':
        media = T.MessageMediaDocument(document=_document(size, 'video/mp4', attrs + [
            T.DocumentAttributeAnimated(), T.DocumentAttributeVideo(duration=1, w=1, h=1)]))
    elif kind == 'photo':
        media = T.MessageMediaPhoto(photo=T.Photo(
            id=1, access_hash=1, file_reference=b'', date=NOW, dc_id=1,
            sizes=[T.PhotoSize(type='x', w=1, h=1, size=size)]))
    elif kind == 'webpage':
        media = T.MessageMediaWebPage(webpage=T.WebPageEmpty(id=1))
    elif kind == 'text':
        media = None
    else:
        raise ValueError(kind)
    return Message(id=msg_id, peer_id=T.PeerChannel(chat_id), date=NOW, message='',
                   media=media, grouped_id=grouped_id)


class FakeClient:
    """The parts of TelegramClient the app uses, backed by a dict of messages."""

    def __init__(self, messages=()):
        self.messages = {m.id: m for m in messages}
        self.download_offsets = []   # (file size, offset) for each iter_download
        self.sign_in_calls = []
        self.sign_in_behaviour = []  # exceptions to raise, in order (None = success)
        self.codes_sent = 0

    async def get_messages(self, chat, ids):
        if isinstance(ids, list):
            return [self.messages.get(i) for i in ids]
        return self.messages.get(ids)

    async def iter_messages(self, chat, limit):
        for msg_id in sorted(self.messages, reverse=True)[:limit]:
            yield self.messages[msg_id]

    async def get_input_entity(self, chat):
        if isinstance(chat, int):
            return T.InputPeerChannel(int(str(abs(chat))[3:]), 999)  # -100123 -> 123
        return T.InputPeerUser(55, 777)

    async def iter_download(self, doc, offset=0, request_size=None, file_size=None):
        self.download_offsets.append((doc.size, offset))
        msg_id = next(m.id for m in self.messages.values()
                      if m.document is not None and m.document is doc)
        data = content(msg_id, doc.size)
        for start in range(offset, len(data), request_size):
            yield data[start:start + request_size]

    async def download_media(self, message, file=None):
        with open(file, 'wb') as f:
            f.write(b'photo')
        return file

    async def sign_in(self, phone=None, code=None, phone_code_hash=None, password=None):
        self.sign_in_calls.append('password' if password else 'code')
        result = self.sign_in_behaviour.pop(0) if self.sign_in_behaviour else None
        if result is not None:
            raise result

    async def send_code_request(self, phone):
        self.codes_sent += 1
        return type('Sent', (), {'phone_code_hash': 'hash'})()


def make_downloader(client):
    import downloader
    d = downloader.TelegramDownloader.__new__(downloader.TelegramDownloader)
    d.api_id, d.api_hash = 1, 'hash'
    d.client = client
    d._connected = True
    return d
