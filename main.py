"""Telegram Video Downloader - Kivy Android App.

Download videos from Telegram groups (even restricted ones) using your own account.
Supports pasting links or receiving them via Android share intent.
"""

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
from kivy.utils import platform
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

from downloader import DownloadCancelled, TelegramDownloader
from service_files import CANCEL_FILE, JOB_FILE, STATUS_FILE, read_json, write_json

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


def start_download_service():
    """Start the foreground download service (see download_service.py)."""
    from jnius import autoclass
    activity = autoclass('org.kivy.android.PythonActivity').mActivity
    service = autoclass('org.tgdownloader.tgvideodownloader.ServiceDownloader')
    service.start(activity, '')


def stop_download_service():
    from jnius import autoclass
    activity = autoclass('org.kivy.android.PythonActivity').mActivity
    service = autoclass('org.tgdownloader.tgvideodownloader.ServiceDownloader')
    service.stop(activity)


def request_notification_permission():
    """Android 13+ hides the 'Downloading' notification unless allowed.
    The download runs either way; this only makes it visible."""
    if platform != 'android':
        return
    try:
        from android.permissions import request_permissions
        request_permissions(['android.permission.POST_NOTIFICATIONS'])
    except Exception:
        pass


def scan_media_file(path):
    """Tell Android about a new file so it shows up in Gallery / Files."""
    if platform != 'android':
        return
    try:
        from jnius import autoclass
        activity = autoclass('org.kivy.android.PythonActivity').mActivity
        scanner = autoclass('android.media.MediaScannerConnection')
        scanner.scanFile(activity, [path], None, None)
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
    if os.path.exists(config_path):
        with open(config_path, 'r') as f:
            return json.load(f)
    return {}


def save_config(data):
    os.makedirs(os.path.dirname(config_path) or '.', exist_ok=True)
    with open(config_path, 'w') as f:
        json.dump(data, f)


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


class MainScreen(Screen):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        root = BoxLayout(orientation='vertical', padding=dp(16), spacing=dp(8))

        root.add_widget(make_label(
            'Download Video',
            font_size=dp(22), bold=True, height=dp(44),
        ))

        root.add_widget(make_label(
            'Paste a message link (or a group link), tap Scan,\n'
            'tick the files you want, then tap Download.',
            font_size=dp(13), height=dp(44), color=HINT_COLOR,
        ))

        self.link_input = make_input(hint='https://t.me/c/1234567890/123')
        self.link_input.bind(text=self._on_link_changed)
        root.add_widget(self.link_input)

        self.scan_btn = make_button('Scan', on_press=self.on_scan)
        root.add_widget(self.scan_btn)

        # Scan results: "N files found" + Select all, then a checkbox list
        header = BoxLayout(orientation='horizontal', size_hint_y=None, height=dp(40))
        self.results_label = make_label('', font_size=dp(14), color=HINT_COLOR)
        header.add_widget(self.results_label)
        self.select_all_btn = Button(
            text='Select all', size_hint=(None, None), size=(dp(120), dp(36)),
            font_size=dp(14), background_color=CARD_COLOR, color=TEXT_COLOR,
            opacity=0, disabled=True,
        )
        self.select_all_btn.bind(on_press=self.on_select_all)
        header.add_widget(self.select_all_btn)
        root.add_widget(header)

        results_scroll = ScrollView(size_hint_y=0.6)
        self.results_list = BoxLayout(orientation='vertical', size_hint_y=None, spacing=dp(2))
        self.results_list.bind(minimum_height=self.results_list.setter('height'))
        results_scroll.add_widget(self.results_list)
        root.add_widget(results_scroll)

        self.progress = ProgressBar(max=100, value=0, size_hint_y=None, height=dp(16))
        root.add_widget(self.progress)

        self.progress_label = make_label('', font_size=dp(13), color=HINT_COLOR, height=dp(26))
        root.add_widget(self.progress_label)

        # Download + Cancel side by side; Cancel only shows while downloading.
        buttons = BoxLayout(orientation='horizontal', size_hint_y=None, height=dp(50),
                            spacing=dp(8))
        self.download_btn = make_button('Download', on_press=self.on_download)
        buttons.add_widget(self.download_btn)
        self.cancel_btn = make_button(
            'Cancel', on_press=self.on_cancel, background_color=ERROR_COLOR,
            size_hint_x=0, opacity=0, disabled=True)
        buttons.add_widget(self.cancel_btn)
        root.add_widget(buttons)

        self.status_label = make_label('', font_size=dp(14), height=dp(34))
        root.add_widget(self.status_label)

        # Downloaded files list
        root.add_widget(make_label(
            'Downloaded files:', font_size=dp(15), bold=True, height=dp(30),
        ))

        scroll = ScrollView(size_hint_y=0.4)
        self.files_list = BoxLayout(
            orientation='vertical', size_hint_y=None, spacing=dp(4),
        )
        self.files_list.bind(minimum_height=self.files_list.setter('height'))
        scroll.add_widget(self.files_list)
        root.add_widget(scroll)

        self.add_widget(root)

        self.scan_chat = None
        self.scan_rows = []   # [(item dict, CheckBox)]
        self._busy = False
        self._cancel_requested = False

    def on_enter(self, *args):
        self.refresh_files_list()
        if not self._busy:
            self.resume_job_watch()

    def set_link(self, link):
        self.link_input.text = link

    # ---- helpers ---------------------------------------------------------

    def _show_status(self, text, color=HINT_COLOR):
        self.status_label.color = color
        self.status_label.text = text

    def _set_busy(self, busy, downloading=False):
        self._busy = busy
        self.scan_btn.disabled = busy
        self.download_btn.disabled = busy
        self._show_cancel(busy and downloading)
        self.select_all_btn.disabled = busy or not self.scan_rows
        for _, cb in self.scan_rows:
            cb.disabled = busy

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
            self.download_btn.text = f'Download selected ({count})'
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
        if not link or self._busy:
            return
        self._clear_scan()
        self._set_busy(True)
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
            self._set_busy(False)
            self._update_download_label()

        def on_error(e):
            self._set_busy(False)
            self._show_status(f'Error: {e}', ERROR_COLOR)

        async_bridge.run(do_scan(), on_success, on_error)

    def _add_result_row(self, item, checked):
        row = BoxLayout(orientation='horizontal', size_hint_y=None, height=dp(44))
        cb = CheckBox(active=checked, size_hint_x=None, width=dp(44))
        cb.bind(active=self._update_download_label)
        row.add_widget(cb)

        size_mb = item['size'] / (1024 * 1024)
        icon = 'Video' if item['is_video'] else 'File'
        lbl = make_label(
            f"{item['filename']}\n[size={int(dp(11))}]{icon} - {size_mb:.1f} MB[/size]",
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

    # ---- download --------------------------------------------------------

    def on_download(self, *args):
        if self._busy:
            return
        if self.scan_rows:
            selected = self._selected_items()
            if not selected:
                self._show_status('Tick at least one file to download', ERROR_COLOR)
                return
            job_args = {'chat': self.scan_chat, 'msg_ids': [item['id'] for item in selected]}
        else:
            # No scan: download everything the link points to (used by Share).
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

        self._cancel_requested = False
        self._set_busy(True, downloading=True)
        self.progress.value = 0
        self.progress_label.text = ''
        self._show_status('Starting download...')

        if platform == 'android':
            self._start_background_download(job_args, download_dir)
        else:
            self._download_in_app(job_args, download_dir)

    def _show_progress(self, index, count, received, total):
        if total and total > 0:
            pct = received / total * 100
            prefix = f'File {index} of {count}:  ' if count > 1 else ''
            self._update_progress(
                pct, f'{prefix}{received / 1048576:.1f} / {total / 1048576:.1f} MB')

    def _download_finished(self, saved_names):
        self._set_busy(False)
        self.progress.value = 100
        self.progress_label.text = 'Complete!'
        if len(saved_names) == 1:
            self._show_status(f'Saved: {saved_names[0]}', SUCCESS_COLOR)
        else:
            self._show_status(f'Saved {len(saved_names)} files', SUCCESS_COLOR)
        self.refresh_files_list()

    def _download_failed(self, error):
        if isinstance(error, DownloadCancelled):
            self._download_cancelled([name for _, name in error.saved])
            return
        self._set_busy(False)
        self.progress.value = 0
        self.progress_label.text = ''
        self._show_status(f'Error: {error}', ERROR_COLOR)

    # ---- cancel ----------------------------------------------------------

    def _show_cancel(self, visible):
        self.cancel_btn.size_hint_x = 0.4 if visible else 0
        self.cancel_btn.opacity = 1 if visible else 0
        self.cancel_btn.disabled = not visible
        self.cancel_btn.text = 'Cancel'

    def on_cancel(self, *args):
        if not self._busy or self._cancel_requested:
            return
        self._cancel_requested = True
        self.cancel_btn.disabled = True
        self.cancel_btn.text = 'Cancelling...'
        self._show_status('Cancelling...')
        job_id = getattr(self, '_watched_job', None)
        if platform == 'android' and job_id:
            # Ask the service to stop; it deletes the partial file and reports
            # back. If it doesn't answer (e.g. stuck connecting), force-stop it.
            write_json(CANCEL_FILE, {'job_id': job_id})
            Clock.schedule_once(lambda dt: self._force_cancel(job_id), 8)
        # Desktop, or Android before the service started: the download code
        # checks self._cancel_requested (see should_cancel / on_prepared).

    def _force_cancel(self, job_id):
        if getattr(self, '_watched_job', None) != job_id:
            return  # the service already answered
        stop_download_service()
        Clock.unschedule(self._poll_status)
        self._watched_job = None
        status = read_json(STATUS_FILE) or {}
        # The service was killed mid-file: delete the half-written file.
        partial = status.get('current_path')
        if partial:
            try:
                os.remove(partial)
            except OSError:
                pass
        write_json(STATUS_FILE, dict(status, job_id=job_id, state='cancelled',
                                     current_path=None))
        self._download_cancelled(status.get('saved', []))

    def _download_cancelled(self, saved_names):
        self._set_busy(False)
        self.progress.value = 0
        self.progress_label.text = ''
        if saved_names:
            self._show_status(
                f'Cancelled - {len(saved_names)} file(s) finished before cancel were kept',
                HINT_COLOR)
        else:
            self._show_status('Download cancelled', HINT_COLOR)
        self.refresh_files_list()

    # Desktop: no background service, download in this process.
    def _download_in_app(self, job_args, download_dir):
        def progress_cb(*a):
            Clock.schedule_once(lambda dt: self._show_progress(*a), 0)

        def should_cancel():
            return self._cancel_requested

        async def do_download():
            if 'link' in job_args:
                return await downloader.download_video(
                    job_args['link'], download_dir, progress_cb, should_cancel)
            return await downloader.download_selected(
                job_args['chat'], job_args['msg_ids'], download_dir, progress_cb,
                should_cancel)

        async_bridge.run(
            do_download(),
            lambda results: self._download_finished([name for _, name in results]),
            self._download_failed)

    # Android: hand the job to the foreground service so it survives the app
    # being backgrounded, frozen or the screen being locked.
    def _start_background_download(self, job_args, download_dir):
        request_notification_permission()

        async def prepare():
            job = await downloader.prepare_job(**job_args)
            job.update(
                job_id=str(time.time()),
                api_id=downloader.api_id,
                api_hash=downloader.api_hash,
                session=downloader.export_session(),
                output_dir=download_dir,
            )
            return job

        def on_prepared(job):
            if self._cancel_requested:  # cancelled before the service started
                self._download_cancelled([])
                return
            # Clear status/cancel files left by an earlier job.
            for path in (STATUS_FILE, CANCEL_FILE):
                try:
                    os.remove(path)
                except OSError:
                    pass
            write_json(JOB_FILE, job)
            start_download_service()
            self._watch_job(job['job_id'])

        async_bridge.run(prepare(), on_prepared, self._download_failed)

    def _watch_job(self, job_id):
        self._watched_job = job_id
        if not self._cancel_requested:
            self._show_status('Downloading in background - you can leave the app')
        Clock.unschedule(self._poll_status)
        Clock.schedule_interval(self._poll_status, 0.5)

    def _poll_status(self, dt):
        status = read_json(STATUS_FILE)
        if not status or status.get('job_id') != getattr(self, '_watched_job', None):
            return  # service not started yet
        if status['state'] == 'running':
            self._show_progress(status['index'], status['count'],
                                status['received'], status['total'])
            return
        Clock.unschedule(self._poll_status)
        self._watched_job = None
        if status['state'] == 'done':
            self._download_finished(status['saved'])
        elif status['state'] == 'cancelled':
            self._download_cancelled(status.get('saved', []))
        else:
            self._download_failed(status['error'])

    def resume_job_watch(self):
        """After the app restarts, pick up a download still running in the service."""
        status = read_json(STATUS_FILE)
        if status and status.get('state') == 'running':
            self._cancel_requested = False
            self._set_busy(True, downloading=True)
            self._watch_job(status['job_id'])

    def _update_progress(self, pct, text):
        self.progress.value = pct
        self.progress_label.text = text

    def refresh_files_list(self):
        self.files_list.clear_widgets()
        try:
            download_dir = get_download_path()
            files = sorted(
                (f for f in os.listdir(download_dir) if not f.startswith('.')),
                reverse=True,
            )
        except Exception as e:
            self.files_list.add_widget(make_label(
                f'  Cannot open download folder: {e}',
                font_size=dp(13), color=ERROR_COLOR, height=dp(32),
            ))
            return

        self.files_list.add_widget(make_label(
            f'  Saved to: {download_dir}',
            font_size=dp(12), color=HINT_COLOR, height=dp(28),
        ))
        for fname in files[:50]:
            fpath = os.path.join(download_dir, fname)
            try:
                size_mb = os.path.getsize(fpath) / (1024 * 1024)
            except OSError:
                continue
            lbl = make_label(
                f'  {fname}  ({size_mb:.1f} MB)',
                font_size=dp(13),
                height=dp(32),
                color=(0.8, 0.8, 0.85, 1),
            )
            self.files_list.add_widget(lbl)

        if not files:
            self.files_list.add_widget(make_label(
                '  No videos downloaded yet',
                font_size=dp(13), color=HINT_COLOR, height=dp(32),
            ))


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------

class TelegramDownloaderApp(App):
    phone = ''
    _pending_link = None

    def build(self):
        Window.clearcolor = BG_COLOR
        self.title = 'TG Video Downloader'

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
