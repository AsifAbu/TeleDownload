"""main.py: the Kivy app logic (needs Kivy and a display; skipped otherwise).

Set SKIP_UI_TESTS=1 to skip, e.g. on a headless CI runner.
"""

import os
import time

import pytest

if os.environ.get('SKIP_UI_TESTS'):
    pytest.skip('UI tests disabled', allow_module_level=True)
pytest.importorskip('kivy')

from kivy.clock import Clock  # noqa: E402

import main  # noqa: E402
import service_files as sf  # noqa: E402


def pump(condition=lambda: False, timeout=3.0):
    """Run Kivy's clock until condition() is true (or timeout)."""
    end = time.time() + timeout
    while time.time() < end:
        Clock.tick()
        if condition():
            return True
        time.sleep(0.01)
    return condition()


class FakeAppDownloader:
    api_id, api_hash = 1, 'h'

    def __init__(self):
        self.scan_result = (-100123, [
            {'id': 101, 'filename': 'one.mp4', 'size': 1048576, 'is_video': True},
            {'id': 102, 'filename': 'two [b]bold[/b].mp4', 'size': 2097152, 'is_video': True},
            {'id': 103, 'filename': 'notes.pdf', 'size': 1000, 'is_video': False},
        ], False)
        self.prepared = []

    def export_session(self):
        return 'SESSION'

    async def scan(self, link):
        return self.scan_result

    async def prepare_items(self, **kwargs):
        self.prepared.append(kwargs)
        ids = kwargs.get('msg_ids') or [999]
        return [{'id': f'channel123_{i}', 'peer': {'type': 'channel', 'id': 123, 'hash': 1},
                 'msg_id': i, 'filename': f'f{i}.mp4', 'size': 10} for i in ids]


@pytest.fixture
def app_env(queue_paths, monkeypatch, tmp_path):
    fake = FakeAppDownloader()
    monkeypatch.setattr(main, 'downloader', fake)
    monkeypatch.setattr(main, '_download_path', str(tmp_path / 'downloads'))
    os.makedirs(str(tmp_path / 'downloads'))
    starts = []
    monkeypatch.setattr(main, 'start_download_engine', lambda: starts.append(1) or True)
    return {'fake': fake, 'starts': starts, **queue_paths}


@pytest.fixture
def screen(app_env):
    s = main.MainScreen(name='main')
    yield s
    s.on_leave()


def commands():
    if not os.path.isdir(sf.COMMANDS_DIR):
        return []
    return [sf.read_json(os.path.join(sf.COMMANDS_DIR, n))
            for n in sorted(os.listdir(sf.COMMANDS_DIR))]


# ---- AsyncBridge: the original crash ----------------------------------------

def test_bridge_delivers_errors_without_nameerror():
    got = []

    async def boom():
        raise ValueError('code expired')
    main.async_bridge.run(boom(), on_error=got.append)
    assert pump(lambda: got)
    assert str(got[0]) == 'code expired'


def test_bridge_swallows_ui_callback_bugs():
    ran = []

    async def ok():
        return 1

    def buggy(_):
        ran.append(1)
        raise ZeroDivisionError
    main.async_bridge.run(ok(), on_success=buggy)
    assert pump(lambda: ran)        # ran, and the exception didn't escape pump()


# ---- config and folders -----------------------------------------------------

def test_load_config_survives_corrupt_file(tmp_path, monkeypatch):
    path = tmp_path / 'config.json'
    monkeypatch.setattr(main, 'config_path', str(path))
    assert main.load_config() == {}
    path.write_text('{oops')
    assert main.load_config() == {}
    path.write_text('[1, 2]')
    assert main.load_config() == {}
    main.save_config({'api_id': '1'})
    assert main.load_config() == {'api_id': '1'}


def test_download_path_desktop(tmp_path, monkeypatch):
    monkeypatch.setattr(main, '_download_path', None)
    monkeypatch.setattr(main.os.path, 'expanduser', lambda p: str(tmp_path))
    assert main.get_download_path() == str(tmp_path / 'TelegramDownloads')


def test_download_path_unwritable_raises(monkeypatch):
    monkeypatch.setattr(main, '_download_path', None)
    monkeypatch.setattr(main, '_is_writable_dir', lambda p: False)
    with pytest.raises(OSError):
        main.get_download_path()


def test_android_service_start_failure_returns_false(monkeypatch):
    monkeypatch.setattr(main, 'platform', 'android')   # jnius isn't installed here
    assert main.start_download_engine() is False


# ---- scan and select --------------------------------------------------------

def test_scan_lists_files_ticked_for_a_post(screen):
    screen.link_input.text = 'https://t.me/c/123/101'
    screen.on_scan()
    assert pump(lambda: screen.scan_rows)
    assert len(screen.scan_rows) == 3
    assert screen.download_btn.text == 'Download (3)'
    assert screen.select_all_btn.text == 'Select none'
    assert not screen.scan_btn.disabled


def test_group_scan_starts_unticked(screen, app_env):
    app_env['fake'].scan_result = (-100123, app_env['fake'].scan_result[1], True)
    screen.link_input.text = 'https://t.me/c/123'
    screen.on_scan()
    assert pump(lambda: screen.scan_rows)
    assert screen.download_btn.text == 'Download (0)'


def test_filename_markup_is_escaped(screen):
    screen.link_input.text = 'https://t.me/c/123/101'
    screen.on_scan()
    pump(lambda: screen.scan_rows)
    label = screen.results_list.children[1].children[0]   # rows are added bottom-up
    assert '&bl;b&br;bold' in label.text


def test_select_all_toggles(screen):
    screen.link_input.text = 'https://t.me/c/123/101'
    screen.on_scan()
    pump(lambda: screen.scan_rows)
    screen.on_select_all()
    assert screen.download_btn.text == 'Download (0)'
    screen.on_select_all()
    assert screen.download_btn.text == 'Download (3)'


def test_editing_link_clears_old_results(screen):
    screen.link_input.text = 'https://t.me/c/123/101'
    screen.on_scan()
    pump(lambda: screen.scan_rows)
    screen.link_input.text = 'https://t.me/c/123/200'
    assert screen.scan_rows == [] and screen.download_btn.text == 'Download'


@pytest.mark.parametrize('link, message', [
    ('', 'paste a Telegram link'),
    ('hello', 'Invalid link'),
])
def test_scan_rejects_bad_links(screen, link, message):
    screen.link_input.text = link
    screen.on_scan()
    assert message in screen.status_label.text


def test_scan_error_is_shown_and_buttons_reenabled(screen, app_env):
    async def failing(link):
        raise ValueError('Message not found')
    app_env['fake'].scan = failing
    screen.link_input.text = 'https://t.me/c/123/101'
    screen.on_scan()
    assert pump(lambda: 'Message not found' in screen.status_label.text)
    assert not screen.scan_btn.disabled and not screen.download_btn.disabled


# ---- adding downloads -------------------------------------------------------

def test_download_selected_sends_add_command(screen, app_env):
    screen.link_input.text = 'https://t.me/c/123/101'
    screen.on_scan()
    pump(lambda: screen.scan_rows)
    screen.scan_rows[2][1].active = False
    screen.on_download()
    assert pump(lambda: commands())
    cmd = commands()[0]
    assert cmd['op'] == 'add' and [i['msg_id'] for i in cmd['items']] == [101, 102]
    assert all(i['output_dir'] == main._download_path for i in cmd['items'])
    assert sf.read_json(sf.AUTH_FILE)['session'] == 'SESSION'
    assert app_env['starts']                                  # engine started
    assert screen.download_btn.text == 'Download (0)'         # unticked after adding


def test_download_without_scan_uses_link(screen, app_env):
    screen.link_input.text = 'https://t.me/c/123/101'
    screen.on_download()
    assert pump(lambda: commands())
    assert app_env['fake'].prepared == [{'link': 'https://t.me/c/123/101'}]


def test_group_link_without_scan_is_refused(screen):
    screen.link_input.text = 'https://t.me/c/123'
    screen.on_download()
    assert 'tap Scan' in screen.status_label.text
    assert commands() == []


def test_nothing_ticked_is_refused(screen):
    screen.link_input.text = 'https://t.me/c/123/101'
    screen.on_scan()
    pump(lambda: screen.scan_rows)
    screen.on_select_all()
    screen.on_download()
    assert 'Tick at least one' in screen.status_label.text


def test_scan_and_download_stay_usable_while_downloading(screen):
    sf.write_json(sf.STATE_FILE, {'updated': time.time(), 'items': [
        {'id': 'a', 'filename': 'a.mp4', 'state': 'downloading', 'size': 10, 'received': 5}]})
    screen._poll_queue(0)
    assert not screen.scan_btn.disabled and not screen.download_btn.disabled


def test_engine_failure_is_reported(screen, monkeypatch):
    monkeypatch.setattr(main, 'start_download_engine', lambda: False)
    screen.send('pause', id='x')
    assert 'Could not start' in screen.status_label.text


# ---- downloads list ---------------------------------------------------------

def _state(*items, updated=None):
    sf.write_json(sf.STATE_FILE, {'updated': time.time() if updated is None else updated,
                                  'items': list(items)})


def _item(item_id, state, received=5, size=10, **extra):
    return dict(id=item_id, filename=f'{item_id}.mp4', state=state, received=received,
                size=size, **extra)


def test_queue_rows_follow_state_file(screen):
    _state(_item('a', 'downloading'), _item('b', 'paused'))
    screen._poll_queue(0)
    assert set(screen.queue_rows) == {'a', 'b'}
    row = screen.queue_rows['a']
    assert row.bar.value == 50 and 'Downloading' in row.info_label.text
    _state(_item('b', 'done', received=10))
    screen._poll_queue(0)
    assert set(screen.queue_rows) == {'b'}
    assert screen.queue_rows['b'].close_btn.text == 'Remove'


def test_empty_queue_shows_placeholder(screen):
    screen._poll_queue(0)
    assert screen._empty_label is not None
    _state(_item('a', 'queued'))
    screen._poll_queue(0)
    assert screen._empty_label is None


@pytest.mark.parametrize('state, toggle, close', [
    ('queued', 'pause', 'cancel'),
    ('downloading', 'pause', 'cancel'),
    ('paused', 'resume', 'cancel'),
    ('error', 'resume', 'cancel'),
    ('done', None, 'remove'),
    ('cancelled', None, 'remove'),
])
def test_row_buttons_send_right_command(screen, state, toggle, close):
    _state(_item('a', state, error='boom' if state == 'error' else ''))
    screen._poll_queue(0)
    row = screen.queue_rows['a']
    assert row.toggle_btn.disabled is (toggle is None)
    if toggle:
        row.on_toggle()
    row.on_close()
    ops = [c['op'] for c in commands()]
    assert ops == ([toggle] if toggle else []) + [close]


def test_error_row_shows_reason(screen):
    _state(_item('a', 'error', error='FLOOD_WAIT'))
    screen._poll_queue(0)
    assert screen.queue_rows['a'].info_label.text == 'Failed: FLOOD_WAIT'


def test_dead_engine_is_restarted(screen, app_env):
    _state(_item('a', 'downloading'), updated=time.time() - 60)
    screen._poll_queue(0)
    assert app_env['starts']


def test_live_engine_is_not_restarted(screen, app_env):
    _state(_item('a', 'downloading'))
    screen._poll_queue(0)
    assert not app_env['starts']


def test_stuck_command_restarts_engine(screen, app_env):
    os.makedirs(sf.COMMANDS_DIR)
    old = time.time_ns() - 5_000_000_000
    sf.write_json(os.path.join(sf.COMMANDS_DIR, f'{old}_pause.json'), {'op': 'pause'})
    screen._poll_queue(0)
    assert app_env['starts']


def test_corrupt_state_file_does_not_crash(screen):
    with open(sf.STATE_FILE, 'w') as f:
        f.write('{bad')
    screen._poll_queue(0)
    assert screen.queue_rows == {}


def test_on_enter_resumes_engine_for_active_items(screen, app_env):
    _state(_item('a', 'queued'))
    screen.on_enter()
    assert app_env['starts']
    assert 'Saved to:' in screen.folder_label.text
