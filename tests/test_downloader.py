"""downloader.py: link parsing, filenames, scan, queue items, resumable download, 2FA."""

import asyncio

import pytest
from telethon.errors import SessionPasswordNeededError
from telethon.tl import types as T

import downloader as dl
from downloader import TelegramDownloader as TD
from fakes import FakeClient, content, make_downloader, make_msg


def run(coro):
    return asyncio.run(coro)


# ---- parse_link -------------------------------------------------------------

@pytest.mark.parametrize('link, expected', [
    ('https://t.me/c/123/456', (-100123, 456)),
    ('https://t.me/c/123/9/456', (-100123, 456)),          # forum topic
    ('https://t.me/c/123/456?single', (-100123, 456)),     # album item link
    ('https://t.me/c/123/456?comment=7', (-100123, 456)),
    ('https://t.me/c/123', (-100123, None)),                # whole group
    ('https://t.me/c/123/', (-100123, None)),
    ('https://t.me/somechan/77', ('somechan', 77)),
    ('https://t.me/somechan/5/77', ('somechan', 77)),
    ('https://t.me/somechan', ('somechan', None)),
    ('  https://t.me/somechan/77  ', ('somechan', 77)),     # pasted with spaces
    ('t.me/c/123/456', (-100123, 456)),                     # no scheme
    ('http://telegram.me/somechan/77', ('somechan', 77)),
    ('HTTPS://T.ME/somechan/77', ('somechan', 77)),
])
def test_parse_link_valid(link, expected):
    assert TD.parse_link(link) == expected


@pytest.mark.parametrize('link', [
    '', None, 'hello', 'https://example.com/c/1/2', 'https://t.me/c/', 'https://t.me/',
    'https://t.me/joinchat/AbCdEf', 'https://t.me/+AbCdEf', 'https://t.me/abc/12',
    'https://t.me/c/abc/12', 'https://t.me/somechan/12x',
])
def test_parse_link_invalid(link):
    assert TD.parse_link(link) == (None, None)


# ---- filenames --------------------------------------------------------------

def test_filename_from_attribute():
    assert TD._filename_for(make_msg(1, name='Movie.mp4')) == 'Movie.mp4'


def test_filename_fallback_by_type():
    assert TD._filename_for(make_msg(7)) == 'video_7.mp4'
    assert TD._filename_for(make_msg(8, kind='photo')) == 'file_8.jpg'
    assert TD._filename_for(make_msg(9, kind='doc')) == 'file_9.pdf'


@pytest.mark.parametrize('bad, expected', [
    ('../../etc/passwd', '_.._etc_passwd'),       # no escaping the folder
    ('a/b\\c.mp4', 'a_b_c.mp4'),
    ('what?: "x" <y> |z*.mp4', 'what__ _x_ _y_ _z_.mp4'),
    ('...', 'fallback.mp4'),
    ('   ', 'fallback.mp4'),
    ('tab\there.mp4', 'tab_here.mp4'),
])
def test_safe_filename(bad, expected):
    assert TD.safe_filename(bad, 'fallback.mp4') == expected


def test_safe_filename_long_name_keeps_extension():
    name = TD.safe_filename('x' * 400 + '.mkv', 'f')
    assert name.endswith('.mkv') and len(name) <= 170


def test_filename_attribute_is_sanitised():
    assert TD._filename_for(make_msg(1, name='a/b:c.mp4')) == 'a_b_c.mp4'


# ---- what counts as a downloadable file --------------------------------------

@pytest.mark.parametrize('kind, ok', [
    ('video', True), ('doc', True), ('sticker', False), ('voice', False),
    ('gif', False), ('webpage', False), ('text', False), ('photo', False),
])
def test_is_downloadable_file(kind, ok):
    assert TD._is_downloadable_file(make_msg(1, kind=kind)) is ok


def test_is_downloadable_file_none():
    assert TD._is_downloadable_file(None) is False


# ---- albums and message links -----------------------------------------------

def _album_client():
    return FakeClient([
        make_msg(99, kind='text'),
        make_msg(100, name='a.mp4', grouped_id=7),
        make_msg(101, name='b.mp4', grouped_id=7),
        make_msg(102, kind='photo', grouped_id=7),
        make_msg(103, name='other.mp4', grouped_id=8),   # next album
        make_msg(104, name='single.mp4'),
    ])


def test_link_to_middle_of_album_returns_whole_album():
    d = make_downloader(_album_client())
    chat, msgs = run(d._link_messages('https://t.me/c/123/101'))
    assert chat == -100123
    assert [m.id for m in msgs] == [100, 101, 102]


def test_link_to_single_message():
    d = make_downloader(_album_client())
    _, msgs = run(d._link_messages('https://t.me/c/123/104?single'))
    assert [m.id for m in msgs] == [104]


def test_album_near_message_id_1():
    d = make_downloader(FakeClient([make_msg(1, grouped_id=5), make_msg(2, grouped_id=5)]))
    _, msgs = run(d._link_messages('https://t.me/c/123/2'))
    assert [m.id for m in msgs] == [1, 2]


@pytest.mark.parametrize('link, error', [
    ('nonsense', 'Invalid Telegram link'),
    ('https://t.me/c/123', 'group link'),
    ('https://t.me/c/123/555', 'Message not found'),
    ('https://t.me/c/123/99', 'no file'),      # text message
])
def test_link_messages_errors(link, error):
    d = make_downloader(_album_client())
    with pytest.raises(ValueError, match=error):
        run(d._link_messages(link))


def test_link_preview_is_not_a_file():
    d = make_downloader(FakeClient([make_msg(5, kind='webpage')]))
    with pytest.raises(ValueError, match='no file'):
        run(d._link_messages('https://t.me/c/123/5'))


# ---- scan -------------------------------------------------------------------

def test_scan_message_link_lists_album():
    d = make_downloader(_album_client())
    chat, items, is_group = run(d.scan('https://t.me/c/123/100'))
    assert is_group is False
    assert [(i['id'], i['filename'], i['is_video']) for i in items] == [
        (100, 'a.mp4', True), (101, 'b.mp4', True), (102, 'file_102.jpg', False)]
    assert items[0]['size'] == 100


def test_scan_group_link_filters_and_orders_newest_first():
    d = make_downloader(FakeClient([
        make_msg(1, name='old.mp4'), make_msg(2, kind='sticker'), make_msg(3, kind='doc'),
        make_msg(4, kind='voice'), make_msg(5, kind='text'), make_msg(6, kind='webpage'),
        make_msg(7, name='new.mp4'),
    ]))
    chat, items, is_group = run(d.scan('https://t.me/c/123'))
    assert is_group is True
    assert [i['id'] for i in items] == [7, 3, 1]


def test_scan_group_respects_limit():
    d = make_downloader(FakeClient([make_msg(i) for i in range(1, 21)]))
    _, items, _ = run(d.scan('https://t.me/c/123', group_limit=5))
    assert [i['id'] for i in items] == [20, 19, 18, 17, 16]


def test_scan_invalid_link():
    with pytest.raises(ValueError):
        run(make_downloader(FakeClient()).scan('hello'))


# ---- queue items and peers --------------------------------------------------

def test_prepare_items_from_link():
    d = make_downloader(_album_client())
    items = run(d.prepare_items(link='https://t.me/c/123/100'))
    assert [i['msg_id'] for i in items] == [100, 101, 102]
    assert items[0] == {'id': 'channel123_100', 'peer': {'type': 'channel', 'id': 123,
                        'hash': 999}, 'msg_id': 100, 'filename': 'a.mp4', 'size': 100}


def test_prepare_items_from_scan_selection_skips_missing_and_non_files():
    d = make_downloader(_album_client())
    items = run(d.prepare_items(chat=-100123, msg_ids=[104, 555, 99]))
    assert [i['msg_id'] for i in items] == [104]


def test_prepare_items_all_missing():
    d = make_downloader(_album_client())
    with pytest.raises(ValueError, match='no longer exist'):
        run(d.prepare_items(chat=-100123, msg_ids=[555]))


@pytest.mark.parametrize('peer', [
    T.InputPeerChannel(1, 2), T.InputPeerChat(3), T.InputPeerUser(4, 5)])
def test_peer_round_trip(peer):
    assert TD.peer_from_dict(TD.peer_to_dict(peer)) == peer


def test_peer_unsupported():
    with pytest.raises(ValueError):
        TD.peer_to_dict(T.InputPeerSelf())


# ---- resumable download -----------------------------------------------------

@pytest.fixture
def small_chunks(monkeypatch):
    monkeypatch.setattr(dl, 'RESUME_CHUNK', 8)


def test_download_complete(tmp_path, small_chunks):
    client = FakeClient([make_msg(1, size=50)])
    seen = []
    path = str(tmp_path / 'sub' / 'f.mp4')   # folder is created
    assert run(make_downloader(client).download_resumable(
        -100123, 1, path, lambda r, t: seen.append((r, t)))) is True
    assert open(path, 'rb').read() == content(1, 50)
    assert seen[0] == (0, 50) and seen[-1] == (50, 50)


def test_download_stops_when_progress_returns_false(tmp_path, small_chunks):
    client = FakeClient([make_msg(1, size=50)])
    path = str(tmp_path / 'f.mp4')
    result = run(make_downloader(client).download_resumable(
        -100123, 1, path, lambda r, t: r < 20))
    assert result is False
    assert open(path, 'rb').read() == content(1, 50)[:24]   # partial kept


def test_resume_continues_from_aligned_offset(tmp_path, small_chunks):
    client = FakeClient([make_msg(1, size=50)])
    path = str(tmp_path / 'f.mp4')
    with open(path, 'wb') as f:
        f.write(content(1, 50)[:21])          # 21 bytes: not chunk-aligned
    assert run(make_downloader(client).download_resumable(-100123, 1, path)) is True
    assert client.download_offsets == [(50, 16)]   # rounded down to 8-byte chunks
    assert open(path, 'rb').read() == content(1, 50)


def test_resume_of_complete_file_downloads_nothing(tmp_path, small_chunks):
    client = FakeClient([make_msg(1, size=50)])
    path = str(tmp_path / 'f.mp4')
    with open(path, 'wb') as f:
        f.write(content(1, 50))
    assert run(make_downloader(client).download_resumable(-100123, 1, path)) is True
    assert client.download_offsets == []


def test_partial_bigger_than_file_restarts(tmp_path, small_chunks):
    client = FakeClient([make_msg(1, size=50)])
    path = str(tmp_path / 'f.mp4')
    with open(path, 'wb') as f:
        f.write(b'x' * 80)
    assert run(make_downloader(client).download_resumable(-100123, 1, path)) is True
    assert client.download_offsets == [(50, 0)]
    assert open(path, 'rb').read() == content(1, 50)


def test_photo_downloads_whole(tmp_path):
    client = FakeClient([make_msg(1, kind='photo')])
    path = str(tmp_path / 'p.jpg')
    assert run(make_downloader(client).download_resumable(-100123, 1, path)) is True
    assert open(path, 'rb').read() == b'photo'


@pytest.mark.parametrize('msgs', [[], [make_msg(1, kind='text')], [make_msg(1, kind='webpage')]])
def test_download_missing_message(tmp_path, msgs):
    with pytest.raises(ValueError, match='no longer exists'):
        run(make_downloader(FakeClient(msgs)).download_resumable(
            -100123, 1, str(tmp_path / 'f')))


# ---- login / 2FA ------------------------------------------------------------

def test_sign_in_without_2fa():
    client = FakeClient()
    run(make_downloader(client).sign_in('+1', '12345'))
    assert client.sign_in_calls == ['code']


def test_sign_in_2fa_then_retry_sends_only_password():
    client = FakeClient()
    client.sign_in_behaviour = [SessionPasswordNeededError(request=None)]
    d = make_downloader(client)
    with pytest.raises(ValueError, match='two-step verification'):
        run(d.sign_in('+1', '12345'))
    run(d.sign_in('+1', '12345', password='pw'))
    assert client.sign_in_calls == ['code', 'password']


def test_sign_in_2fa_code_and_password_together():
    client = FakeClient()
    client.sign_in_behaviour = [SessionPasswordNeededError(request=None)]
    run(make_downloader(client).sign_in('+1', '12345', password='pw'))
    assert client.sign_in_calls == ['code', 'password']


def test_sign_in_retry_without_password_asks_again():
    client = FakeClient()
    client.sign_in_behaviour = [SessionPasswordNeededError(request=None)]
    d = make_downloader(client)
    with pytest.raises(ValueError):
        run(d.sign_in('+1', '12345'))
    with pytest.raises(ValueError, match='2FA password'):
        run(d.sign_in('+1', '12345'))
    assert client.sign_in_calls == ['code']   # code not resent


def test_new_code_restarts_sign_in():
    client = FakeClient()
    client.sign_in_behaviour = [SessionPasswordNeededError(request=None)]
    d = make_downloader(client)
    with pytest.raises(ValueError):
        run(d.sign_in('+1', '12345'))
    run(d.send_code('+1'))
    run(d.sign_in('+1', '67890'))
    assert client.sign_in_calls == ['code', 'code']


def test_export_session_round_trip():
    from telethon.sessions import StringSession
    d = TD(1, 'hash', StringSession())
    assert isinstance(d.export_session(), str)
