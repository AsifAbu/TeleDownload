"""Telegram Video Downloader - Kivy Android App.

Download videos from Telegram groups (even restricted ones) using your own account.
Supports pasting links or receiving them via Android share intent.
"""

import fast_crypto  # noqa: F401  (must load before telethon: fast decryption)

import os
import json
import asyncio
import threading
import time
import traceback
from functools import partial

from kivy.app import App
from kivy.clock import Clock
from kivy.logger import Logger
from kivy.utils import escape_markup, platform
from kivy.uix.screenmanager import ScreenManager, Screen
from kivy.uix.boxlayout import BoxLayout
from kivy.uix.label import Label
from kivy.uix.textinput import TextInput
from kivy.uix.button import Button
from kivy.uix.checkbox import CheckBox
from kivy.uix.progressbar import ProgressBar
from kivy.uix.scrollview import ScrollView
from kivy.uix.popup import Popup
from kivy.core.window import Window
from kivy.metrics import dp

from downloader import TelegramDownloader
from service_files import (AUTH_FILE, STATE_FILE, pending_command_age, read_json,
                           send_command, write_json)

# Android-friendly colors
BG_COLOR = (0.12, 0.12, 0.14, 1)
CARD_COLOR = (0.18, 0.18, 0.22, 1)
ACCENT_COLOR = (0.2, 0.6, 1, 1)
TEXT_COLOR = (0.95, 0.95, 0.95, 1)
HINT_COLOR = (0.5, 0.5, 0.55, 1)
SUCCESS_COLOR = (0.2, 0.8, 0.4, 1)
ERROR_COLOR = (1, 0.3, 0.3, 1)


def get_storage_path():
    if platform == 'android':
        from android.storage import app_storage_path
        return app_storage_path()
    return os.path.dirname(os.path.abspath(__file__))


def _android_app_external_dir():
    """App-specific external dir (Android/data/<pkg>/files); never needs permission."""
    from jnius import autoclass
    activity = autoclass('org.kivy.android.PythonActivity').mActivity
    return activity.getExternalFilesDir(None).getAbsolutePath()


def _is_writable_dir(path):
    try:
        os.makedirs(path, exist_ok=True)
        probe = os.path.join(path, '.write_test')
        with open(probe, 'w') as f:
            f.write('ok')
        os.remove(probe)
        return True
    except Exception:
        return False


_download_path = None


def get_download_path():
    """Pick the first writable download folder.

    Android 11+ blocks creating folders at the storage root, but lets apps write
    their own files into the public Download/ folder without any permission.
    """
    global _download_path
    if _download_path:
        return _download_path

    if platform == 'android':
        candidates = []
        try:
            from android.storage import primary_external_storage_path
            candidates.append(os.path.join(
                primary_external_storage_path(), 'Download', 'TelegramDownloads'))
        except Exception:
            pass
        try:
            candidates.append(os.path.join(_android_app_external_dir(), 'TelegramDownloads'))
        except Exception:
            pass
        candidates.append(os.path.join(get_storage_path(), 'TelegramDownloads'))
    else:
        candidates = [os.path.join(os.path.expanduser('~'), 'TelegramDownloads')]

    for path in candidates:
        if _is_writable_dir(path):
            _download_path = path
            return path
    raise OSError('No writable download folder found')


_desktop_engine = None


def start_download_engine():
    """Make sure the download queue engine is running.

    Android: start the foreground service (a no-op if it is already running).
    Desktop: run the same engine in a background thread.
    Returns False if it could not be started (the reason is logged).
    """
    global _desktop_engine
    if platform == 'android':
        try:
            from jnius import autoclass
            activity = autoclass('org.kivy.android.PythonActivity').mActivity
            service = autoclass('org.tgdownloader.tgvideodownloader.ServiceDownloader')
            service.start(activity, '')
            return True
        except Exception:
            # e.g. Android 12+ refuses to start a foreground service while the
            # app is in the background. The queue is saved; we retry later.
            Logger.error('App: could not start download service\n' + traceback.format_exc())
            return False
    if _desktop_engine is None or not _desktop_engine.is_alive():
        from download_queue import DownloadManager

        def _run():
            asyncio.run(DownloadManager().run(keep_alive=True))

        _desktop_engine = threading.Thread(target=_run, daemon=True)
        _desktop_engine.start()
    return True


_notification_permission_asked = False


def request_notification_permission():
    """Android 13+ hides the 'Downloading' notification unless allowed.
    The download runs either way; this only makes it visible. Asked once per
    run so a 'Deny' doesn't bring the dialog back on every download."""
    global _notification_permission_asked
    if platform != 'android' or _notification_permission_asked:
        return
    _notification_permission_asked = True
    try:
        from android.permissions import request_permissions
        request_permissions(['android.permission.POST_NOTIFICATIONS'])
    except Exception:
        pass


class AsyncBridge:
    """Run asyncio coroutines from Kivy's main thread."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def run(self, coro, on_success=None, on_error=None):
        future = asyncio.run_coroutine_threadsafe(coro, self.loop)

        def _safe(callback, value):
            # Runs on Kivy's main thread. A bug in a UI callback must not kill the app.
            def _call(dt):
                try:
                    callback(value)
                except Exception:
                    Logger.error('App: UI callback failed\n' + traceback.format_exc())
            Clock.schedule_once(_call, 0)

        def _done(f):
            try:
                result = f.result()
            except Exception as exc:
                # Bind exc now: Python deletes the `except` name when the block ends,
                # so a lambda that reads it later raises NameError and crashes the app.
                Logger.error('App: async task failed\n' + ''.join(
                    traceback.format_exception(type(exc), exc, exc.__traceback__)))
                if on_error:
                    _safe(on_error, exc)
                return
            if on_success:
                _safe(on_success, result)

        future.add_done_callback(_done)
        return future


# Shared state
async_bridge = AsyncBridge()
downloader = None


def get_downloader(api_id, api_hash):
    """Return the one shared Telegram client.

    Two TelegramClient objects on the same session file fight over it
    (Telegram answers with AuthRestartError), so reuse the existing one when
    the credentials match and close it first when they change.
    """
    global downloader
    if downloader is not None:
        if (downloader.api_id, downloader.api_hash) == (int(api_id), str(api_hash)):
            return downloader
        old = downloader
        async_bridge.run(old.disconnect())
    session_path = os.path.join(get_storage_path(), 'telegram_session')
    downloader = TelegramDownloader(api_id, api_hash, session_path)
    return downloader


config_path = os.path.join(get_storage_path(), 'config.json')


def load_config():
    """Saved login fields; {} if missing or unreadable (never crash startup)."""
    data = read_json(config_path)
    return data if isinstance(data, dict) else {}


def save_config(data):
    os.makedirs(os.path.dirname(config_path) or '.', exist_ok=True)
    write_json(config_path, data)


def make_label(text, **kwargs):
    defaults = {
        'color': TEXT_COLOR,
        'font_size': dp(16),
        'size_hint_y': None,
        'height': dp(40),
        'halign': 'left',
    }
    defaults.update(kwargs)
    lbl = Label(text=text, **defaults)
    lbl.bind(size=lbl.setter('text_size'))
    return lbl


def make_input(hint='', password=False, **kwargs):
    defaults = {
        'hint_text': hint,
        'multiline': False,
        'size_hint_y': None,
        'height': dp(48),
        'font_size': dp(16),
        'padding': [dp(12), dp(12)],
        'background_color': CARD_COLOR,
        'foreground_color': TEXT_COLOR,
        'hint_text_color': HINT_COLOR,
        'cursor_color': ACCENT_COLOR,
        'password': password,
    }
    defaults.update(kwargs)
    return TextInput(**defaults)


def make_button(text, on_press=None, **kwargs):
    defaults = {
        'text': text,
        'size_hint_y': None,
        'height': dp(50),
        'font_size': dp(17),
        'background_color': ACCENT_COLOR,
        'color': (1, 1, 1, 1),
        'bold': True,
    }
    defaults.update(kwargs)
    btn = Button(**defaults)
    if on_press:
        btn.bind(on_press=on_press)
    return btn


# ---------------------------------------------------------------------------
# Screens
# ---------------------------------------------------------------------------

class SetupScreen(Screen):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        Window.clearcolor = BG_COLOR

        root = BoxLayout(orientation='vertical', padding=dp(20), spacing=dp(12))

        root.add_widget(make_label(
            'Telegram Video Downloader',
            font_size=dp(22), bold=True, height=dp(50),
        ))

        root.add_widget(make_label(
            'To use this app you need a Telegram API key.\n'
            'Go to my.telegram.org -> API Development Tools\n'
            'and create an app to get your API ID and Hash.',
            font_size=dp(13), height=dp(80), color=HINT_COLOR,
        ))

        root.add_widget(make_label('API ID'))
        self.api_id_input = make_input(hint='e.g. 12345678', input_filter='int')
        root.add_widget(self.api_id_input)

        root.add_widget(make_label('API Hash'))
        self.api_hash_input = make_input(hint='e.g. a1b2c3d4e5f6...')
        root.add_widget(self.api_hash_input)

        root.add_widget(make_label('Phone Number (with country code)'))
        self.phone_input = make_input(hint='e.g. +91XXXXXXXXXX')
        root.add_widget(self.phone_input)

        self.status_label = make_label('', font_size=dp(14), color=HINT_COLOR)
        root.add_widget(self.status_label)

        self.connect_btn = make_button('Connect', on_press=self.on_connect)
        root.add_widget(self.connect_btn)

        root.add_widget(BoxLayout())  # spacer
        self.add_widget(root)

        # Pre-fill saved config
        cfg = load_config()
        if cfg.get('api_id'):
            self.api_id_input.text = str(cfg['api_id'])
        if cfg.get('api_hash'):
            self.api_hash_input.text = cfg['api_hash']
        if cfg.get('phone'):
            self.phone_input.text = cfg['phone']

    def on_connect(self, *args):
        api_id = self.api_id_input.text.strip()
        api_hash = self.api_hash_input.text.strip()
        phone = self.phone_input.text.strip()

        if not api_id or not api_hash or not phone:
            self.status_label.color = ERROR_COLOR
            self.status_label.text = 'Please fill all fields'
            return

        self.connect_btn.disabled = True
        self.status_label.color = HINT_COLOR
        self.status_label.text = 'Connecting...'

        save_config({'api_id': api_id, 'api_hash': api_hash, 'phone': phone})

        client = get_downloader(api_id, api_hash)

        async def do_connect():
            authorized = await client.is_authorized()
            if authorized:
                return 'authorized'
            await client.send_code(phone)
            return 'code_sent'

        def on_success(result):
            self.connect_btn.disabled = False
            if result == 'authorized':
                self.status_label.color = SUCCESS_COLOR
                self.status_label.text = 'Already logged in!'
                self.manager.current = 'main'
            else:
                self.status_label.color = SUCCESS_COLOR
                self.status_label.text = 'Code sent! Check Telegram.'
                app = App.get_running_app()
                app.phone = phone
                self.manager.current = 'verify'

        def on_error(e):
            self.connect_btn.disabled = False
            self.status_label.color = ERROR_COLOR
            self.status_label.text = f'Error: {e}'

        async_bridge.run(do_connect(), on_success, on_error)


class VerifyScreen(Screen):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        root = BoxLayout(orientation='vertical', padding=dp(20), spacing=dp(12))

        root.add_widget(make_label(
            'Enter Verification Code',
            font_size=dp(22), bold=True, height=dp(50),
        ))

        root.add_widget(make_label(
            'A code was sent to your Telegram app.\nEnter it below.',
            font_size=dp(14), height=dp(50), color=HINT_COLOR,
        ))

        root.add_widget(make_label('Verification Code'))
        self.code_input = make_input(hint='e.g. 12345')
        root.add_widget(self.code_input)

        root.add_widget(make_label('2FA Password (only if you have it enabled)'))
        self.password_input = make_input(hint='Leave empty if no 2FA', password=True)
        root.add_widget(self.password_input)

        self.status_label = make_label('', font_size=dp(14), color=HINT_COLOR)
        root.add_widget(self.status_label)

        self.verify_btn = make_button('Verify', on_press=self.on_verify)
        root.add_widget(self.verify_btn)

        root.add_widget(BoxLayout())  # spacer
        self.add_widget(root)

    def on_verify(self, *args):
        code = self.code_input.text.strip()
        if not code:
            self.status_label.color = ERROR_COLOR
            self.status_label.text = 'Please enter the code'
            return

        self.verify_btn.disabled = True
        self.status_label.color = HINT_COLOR
        self.status_label.text = 'Verifying...'

        app = App.get_running_app()
        phone = app.phone
        password = self.password_input.text.strip() or None

        async def do_verify():
            await downloader.sign_in(phone, code, password=password)

        def on_success(_):
            self.verify_btn.disabled = False
            self.status_label.color = SUCCESS_COLOR
            self.status_label.text = 'Logged in!'
            self.manager.current = 'main'

        def on_error(e):
            self.verify_btn.disabled = False
            self.status_label.color = ERROR_COLOR
            self.status_label.text = f'Error: {e}'

        async_bridge.run(do_verify(), on_success, on_error)


STATE_TEXT = {
    'queued': 'Waiting',
    'downloading': 'Downloading',
    'paused': 'Paused',
    'done': 'Done',
    'cancelled': 'Cancelled',
    'error': 'Failed',
}


class QueueRow(BoxLayout):
    """One file in the downloads list: name, progress, Pause/Resume + Cancel/Remove."""

    def __init__(self, screen, item, **kwargs):
        super().__init__(orientation='vertical', size_hint_y=None, height=dp(96),
                         padding=(0, dp(4)), spacing=dp(2), **kwargs)
        self.screen = screen
        self.item_id = item['id']

        self.name_label = make_label('', font_size=dp(14), height=dp(24),
                                     shorten=True, shorten_from='center')
        self.add_widget(self.name_label)
        self.bar = ProgressBar(max=100, value=0, size_hint_y=None, height=dp(12))
        self.add_widget(self.bar)

        bottom = BoxLayout(orientation='horizontal', size_hint_y=None, height=dp(44),
                           spacing=dp(6))
        self.info_label = make_label('', font_size=dp(12), color=HINT_COLOR, height=dp(44),
                                     valign='middle')
        bottom.add_widget(self.info_label)
        self.toggle_btn = make_button('Pause', on_press=self.on_toggle, size_hint_x=None,
                                      width=dp(90), height=dp(40), font_size=dp(14))
        bottom.add_widget(self.toggle_btn)
        self.close_btn = make_button('Cancel', on_press=self.on_close, size_hint_x=None,
                                     width=dp(90), height=dp(40), font_size=dp(14),
                                     background_color=ERROR_COLOR)
        bottom.add_widget(self.close_btn)
        self.add_widget(bottom)
        self.update(item)

    def update(self, item):
        self.state = item['state']
        size, received = item.get('size') or 0, item.get('received') or 0
        self.name_label.text = item['filename']
        self.bar.value = (received / size * 100) if size else 0
        info = STATE_TEXT.get(self.state, self.state)
        if self.state == 'error' and item.get('error'):
            info = f"Failed: {item['error']}"
        elif size:
            info += f'  {received / 1048576:.1f} / {size / 1048576:.1f} MB'
        self.info_label.text = info
        self.info_label.color = ERROR_COLOR if self.state == 'error' else HINT_COLOR

        finished = self.state in ('done', 'cancelled')
        self.toggle_btn.opacity = 0 if finished else 1
        self.toggle_btn.disabled = finished
        self.toggle_btn.text = 'Resume' if self.state in ('paused', 'error') else 'Pause'
        self.close_btn.text = 'Remove' if finished else 'Cancel'
        self.close_btn.background_color = CARD_COLOR if finished else ERROR_COLOR

    def on_toggle(self, *args):
        if self.state in ('paused', 'error'):
            self.screen.send('resume', id=self.item_id)
        else:
            self.screen.send('pause', id=self.item_id)

    def on_close(self, *args):
        if self.state in ('done', 'cancelled'):
            self.screen.send('remove', id=self.item_id)
        else:
            self.screen.send('cancel', id=self.item_id)


class MainScreen(Screen):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        root = BoxLayout(orientation='vertical', padding=dp(16), spacing=dp(8))

        root.add_widget(make_label(
            'Download Video', font_size=dp(22), bold=True, height=dp(40),
        ))
        root.add_widget(make_label(
            'Paste a message or group link, tap Scan, tick files, tap Download.\n'
            'You can keep adding links while files download.',
            font_size=dp(12), height=dp(40), color=HINT_COLOR,
        ))

        self.link_input = make_input(hint='https://t.me/c/1234567890/123')
        self.link_input.bind(text=self._on_link_changed)
        root.add_widget(self.link_input)

        top_buttons = BoxLayout(orientation='horizontal', size_hint_y=None, height=dp(50),
                                spacing=dp(8))
        self.scan_btn = make_button('Scan', on_press=self.on_scan)
        top_buttons.add_widget(self.scan_btn)
        self.download_btn = make_button('Download', on_press=self.on_download)
        top_buttons.add_widget(self.download_btn)
        root.add_widget(top_buttons)

        self.status_label = make_label('', font_size=dp(13), height=dp(28))
        root.add_widget(self.status_label)

        # Scan results: "N files found" + Select all, then a checkbox list
        header = BoxLayout(orientation='horizontal', size_hint_y=None, height=dp(36))
        self.results_label = make_label('', font_size=dp(14), color=HINT_COLOR, height=dp(36))
        header.add_widget(self.results_label)
        self.select_all_btn = Button(
            text='Select all', size_hint=(None, None), size=(dp(120), dp(34)),
            font_size=dp(14), background_color=CARD_COLOR, color=TEXT_COLOR,
            opacity=0, disabled=True,
        )
        self.select_all_btn.bind(on_press=self.on_select_all)
        header.add_widget(self.select_all_btn)
        root.add_widget(header)

        results_scroll = ScrollView(size_hint_y=0.45)
        self.results_list = BoxLayout(orientation='vertical', size_hint_y=None, spacing=dp(2))
        self.results_list.bind(minimum_height=self.results_list.setter('height'))
        results_scroll.add_widget(self.results_list)
        root.add_widget(results_scroll)

        # Downloads queue
        queue_header = BoxLayout(orientation='horizontal', size_hint_y=None, height=dp(36))
        queue_header.add_widget(make_label(
            'Downloads', font_size=dp(16), bold=True, height=dp(36)))
        self.clear_btn = Button(
            text='Clear finished', size_hint=(None, None), size=(dp(140), dp(34)),
            font_size=dp(14), background_color=CARD_COLOR, color=TEXT_COLOR,
        )
        self.clear_btn.bind(on_press=lambda *a: self.send('clear_finished'))
        queue_header.add_widget(self.clear_btn)
        root.add_widget(queue_header)

        self.folder_label = make_label('', font_size=dp(11), color=HINT_COLOR, height=dp(20),
                                       shorten=True, shorten_from='left')
        root.add_widget(self.folder_label)

        queue_scroll = ScrollView(size_hint_y=0.55)
        self.queue_list = BoxLayout(orientation='vertical', size_hint_y=None, spacing=dp(6))
        self.queue_list.bind(minimum_height=self.queue_list.setter('height'))
        queue_scroll.add_widget(self.queue_list)
        root.add_widget(queue_scroll)

        self.add_widget(root)

        self.scan_chat = None
        self.scan_rows = []    # [(item dict, CheckBox)]
        self.queue_rows = {}   # item id -> QueueRow
        self._scanning = False
        self._adding = False
        self._empty_label = None

    def on_enter(self, *args):
        try:
            self.folder_label.text = f'Saved to: {get_download_path()}'
        except Exception as e:
            self.folder_label.text = f'Cannot open download folder: {e}'
        self._poll_queue(0)
        Clock.schedule_interval(self._poll_queue, 0.5)
        # Paused/queued files from an earlier session: make sure the engine runs.
        state = read_json(STATE_FILE) or {}
        if any(i['state'] in ('queued', 'downloading') for i in state.get('items', [])):
            start_download_engine()

    def on_leave(self, *args):
        Clock.unschedule(self._poll_queue)

    def set_link(self, link):
        self.link_input.text = link

    # ---- helpers ---------------------------------------------------------

    def _show_status(self, text, color=HINT_COLOR):
        self.status_label.color = color
        self.status_label.text = text

    def _update_buttons(self):
        self.scan_btn.disabled = self._scanning
        self.download_btn.disabled = self._scanning or self._adding
        self.select_all_btn.disabled = self._scanning or not self.scan_rows

    def _on_link_changed(self, *args):
        # Results belong to the link they were scanned from.
        if self.scan_rows or self.scan_chat is not None:
            self._clear_scan()

    def _clear_scan(self):
        self.scan_chat = None
        self.scan_rows = []
        self.results_list.clear_widgets()
        self.results_label.text = ''
        self.select_all_btn.opacity = 0
        self.select_all_btn.disabled = True
        self._update_download_label()

    def _selected_items(self):
        return [item for item, cb in self.scan_rows if cb.active]

    def _update_download_label(self, *args):
        if self.scan_rows:
            count = len(self._selected_items())
            self.download_btn.text = f'Download ({count})'
            all_on = count == len(self.scan_rows)
            self.select_all_btn.text = 'Select none' if all_on else 'Select all'
        else:
            self.download_btn.text = 'Download'

    def _check_link(self):
        link = self.link_input.text.strip()
        if not link:
            self._show_status('Please paste a Telegram link', ERROR_COLOR)
            return None
        if not TelegramDownloader.parse_link(link)[0]:
            self._show_status('Invalid link format. Use https://t.me/...', ERROR_COLOR)
            return None
        return link

    # ---- scan ------------------------------------------------------------

    def on_scan(self, *args):
        link = self._check_link()
        if not link or self._scanning:
            return
        self._clear_scan()
        self._scanning = True
        self._update_buttons()
        is_group = TelegramDownloader.parse_link(link)[1] is None
        self._show_status(
            'Scanning the latest messages in the group...' if is_group else 'Scanning...')

        async def do_scan():
            return await downloader.scan(link)

        def on_success(result):
            chat, items, is_group_scan = result
            self.scan_chat = chat
            self._show_status('')
            for item in items:
                self._add_result_row(item, checked=not is_group_scan)
            if items:
                where = 'in the latest messages' if is_group_scan else 'in this post'
                self.results_label.text = f'{len(items)} file(s) found {where}'
                self.select_all_btn.opacity = 1
            else:
                self.results_label.text = 'No videos or files found'
            self._scanning = False
            self._update_buttons()
            self._update_download_label()

        def on_error(e):
            self._scanning = False
            self._update_buttons()
            self._show_status(f'Error: {e}', ERROR_COLOR)

        async_bridge.run(do_scan(), on_success, on_error)

    def _add_result_row(self, item, checked):
        row = BoxLayout(orientation='horizontal', size_hint_y=None, height=dp(44))
        # Kivy's default checkbox art is dark grey: tint it so it shows on the dark theme.
        cb = CheckBox(active=checked, size_hint_x=None, width=dp(44), color=(3, 3, 3, 1))
        cb.bind(active=self._update_download_label)
        row.add_widget(cb)

        size_mb = item['size'] / (1024 * 1024)
        kind = 'Video' if item['is_video'] else 'File'
        lbl = make_label(
            f"{escape_markup(item['filename'])}\n"
            f"[size={int(dp(11))}]{kind} - {size_mb:.1f} MB[/size]",
            font_size=dp(14), height=dp(44), markup=True, shorten=True,
            shorten_from='center',
        )
        # Tapping the name toggles the checkbox too (easier than the small box).
        lbl.bind(on_touch_down=lambda w, touch, cb=cb: (
            w.collide_point(*touch.pos) and not cb.disabled
            and setattr(cb, 'active', not cb.active)))
        row.add_widget(lbl)

        self.results_list.add_widget(row)
        self.scan_rows.append((item, cb))

    def on_select_all(self, *args):
        target = len(self._selected_items()) != len(self.scan_rows)
        for _, cb in self.scan_rows:
            cb.active = target
        self._update_download_label()

    # ---- add to downloads ------------------------------------------------

    def on_download(self, *args):
        if self._adding:
            return
        if self.scan_rows:
            selected = self._selected_items()
            if not selected:
                self._show_status('Tick at least one file to download', ERROR_COLOR)
                return
            job_args = {'chat': self.scan_chat, 'msg_ids': [item['id'] for item in selected]}
        else:
            # No scan: add everything the link points to (used by Share).
            link = self._check_link()
            if not link:
                return
            if TelegramDownloader.parse_link(link)[1] is None:
                self._show_status('Group link: tap Scan and tick the files first', ERROR_COLOR)
                return
            job_args = {'link': link}

        try:
            download_dir = get_download_path()
        except Exception as e:
            self._show_status(f'Error: {e}', ERROR_COLOR)
            return

        request_notification_permission()
        self._adding = True
        self._update_buttons()
        self._show_status('Adding to downloads...')

        async def prepare():
            return await downloader.prepare_items(**job_args)

        def on_success(items):
            self._adding = False
            self._update_buttons()
            self.send('add', items=[dict(i, output_dir=download_dir) for i in items])
            self._show_status(f'Added {len(items)} file(s) to downloads', SUCCESS_COLOR)
            for _, cb in self.scan_rows:  # avoid adding the same files twice by accident
                cb.active = False

        def on_error(e):
            self._adding = False
            self._update_buttons()
            self._show_status(f'Error: {e}', ERROR_COLOR)

        async_bridge.run(prepare(), on_success, on_error)

    # ---- downloads queue -------------------------------------------------

    def send(self, op, **data):
        """Send a queue command to the download engine and make sure it runs."""
        if downloader is not None and op in ('add', 'resume'):
            # The engine has its own Telegram connection; give it the login.
            write_json(AUTH_FILE, {'api_id': downloader.api_id,
                                   'api_hash': downloader.api_hash,
                                   'session': downloader.export_session()})
        send_command(op, **data)
        if not start_download_engine():
            self._show_status('Could not start the download service; will retry',
                              ERROR_COLOR)
        Clock.schedule_once(self._poll_queue, 0.4)

    def _poll_queue(self, dt):
        # A command the engine hasn't picked up (it was just exiting): restart it.
        age = pending_command_age()
        if age is not None and age > 2:
            start_download_engine()

        state = read_json(STATE_FILE) or {}
        items = state.get('items', [])
        # Heartbeat: the engine rewrites the state file every ~0.5 s while it
        # runs. Active files but a stale file means Android killed it: restart.
        active = any(i.get('state') in ('queued', 'downloading') for i in items)
        if active and time.time() - state.get('updated', 0) > 10:
            start_download_engine()

        ids = [i['id'] for i in items]
        for item_id in list(self.queue_rows):
            if item_id not in ids:
                self.queue_list.remove_widget(self.queue_rows.pop(item_id))
        for item in items:
            row = self.queue_rows.get(item['id'])
            if row is None:
                row = self.queue_rows[item['id']] = QueueRow(self, item)
                self.queue_list.add_widget(row)
            else:
                row.update(item)

        if not items and self._empty_label is None:
            self._empty_label = make_label('  No downloads yet', font_size=dp(13),
                                           color=HINT_COLOR, height=dp(32))
            self.queue_list.add_widget(self._empty_label)
        elif items and self._empty_label is not None:
            self.queue_list.remove_widget(self._empty_label)
            self._empty_label = None


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------

class TelegramDownloaderApp(App):
    phone = ''
    _pending_link = None

    def build(self):
        Window.clearcolor = BG_COLOR
        self.title = 'TG Video Downloader'
        Logger.info(f'App: AES backend = {fast_crypto.backend()}')

        sm = ScreenManager()
        sm.add_widget(SetupScreen(name='setup'))
        sm.add_widget(VerifyScreen(name='verify'))
        sm.add_widget(MainScreen(name='main'))

        # Try auto-login with saved session
        cfg = load_config()
        if cfg.get('api_id') and cfg.get('api_hash'):
            session_path = os.path.join(get_storage_path(), 'telegram_session')
            if os.path.exists(session_path + '.session'):
                client = get_downloader(cfg['api_id'], cfg['api_hash'])

                async def try_auth():
                    return await client.is_authorized()

                def on_auth(authorized):
                    Logger.info(f'App: saved session authorized={authorized}')
                    if authorized:
                        sm.current = 'main'
                        if self._pending_link:
                            main = sm.get_screen('main')
                            main.set_link(self._pending_link)
                            self._pending_link = None

                def on_auth_error(e):
                    # Stay on the setup screen; the user can tap Connect to log in again.
                    sm.get_screen('setup').status_label.text = f'Auto-login failed: {e}'

                async_bridge.run(try_auth(), on_success=on_auth, on_error=on_auth_error)

        # Android share intent handling
        if platform == 'android':
            self._setup_android_intent()

        return sm

    def _setup_android_intent(self):
        try:
            from android import activity
            activity.bind(on_new_intent=self._on_new_intent)
            # Check launch intent
            from jnius import autoclass
            PythonActivity = autoclass('org.kivy.android.PythonActivity')
            intent = PythonActivity.mActivity.getIntent()
            self._handle_intent(intent)
        except Exception:
            pass

    def _on_new_intent(self, intent):
        self._handle_intent(intent)

    def _handle_intent(self, intent):
        try:
            from jnius import autoclass
            Intent = autoclass('android.content.Intent')
            if intent.getAction() == Intent.ACTION_SEND:
                shared_text = intent.getStringExtra(Intent.EXTRA_TEXT)
                if shared_text and 't.me/' in shared_text:
                    # Extract the t.me link from shared text
                    import re
                    m = re.search(r'https?://t\.me/[^\s]+', shared_text)
                    if m:
                        link = m.group(0)
                        if self.root and self.root.current == 'main':
                            self.root.get_screen('main').set_link(link)
                        else:
                            self._pending_link = link
        except Exception:
            pass

    def on_pause(self):
        return True

    def on_resume(self):
        pass


if __name__ == '__main__':
    TelegramDownloaderApp().run()
