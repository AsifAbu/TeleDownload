"""Telegram Video Downloader - Kivy Android App.

Download videos from Telegram groups (even restricted ones) using your own account.
Supports pasting links or receiving them via Android share intent.
"""

import os
import json
import asyncio
import threading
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
from kivy.uix.progressbar import ProgressBar
from kivy.uix.scrollview import ScrollView
from kivy.uix.popup import Popup
from kivy.core.window import Window
from kivy.metrics import dp

from downloader import TelegramDownloader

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
        root = BoxLayout(orientation='vertical', padding=dp(20), spacing=dp(12))

        root.add_widget(make_label(
            'Download Video',
            font_size=dp(22), bold=True, height=dp(50),
        ))

        root.add_widget(make_label(
            'Paste a Telegram message link, or share a link\nfrom Telegram to this app.',
            font_size=dp(13), height=dp(50), color=HINT_COLOR,
        ))

        root.add_widget(make_label('Telegram Link'))
        self.link_input = make_input(
            hint='https://t.me/c/1234567890/123',
            multiline=False,
        )
        root.add_widget(self.link_input)

        self.info_label = make_label('', font_size=dp(14), color=HINT_COLOR)
        root.add_widget(self.info_label)

        self.progress = ProgressBar(max=100, value=0, size_hint_y=None, height=dp(20))
        root.add_widget(self.progress)

        self.progress_label = make_label('', font_size=dp(13), color=HINT_COLOR, height=dp(30))
        root.add_widget(self.progress_label)

        self.download_btn = make_button('Download', on_press=self.on_download)
        root.add_widget(self.download_btn)

        self.status_label = make_label('', font_size=dp(14))
        root.add_widget(self.status_label)

        # Downloaded files list
        root.add_widget(make_label(
            'Downloaded Videos:', font_size=dp(16), bold=True, height=dp(35),
        ))

        scroll = ScrollView(size_hint_y=1)
        self.files_list = BoxLayout(
            orientation='vertical', size_hint_y=None, spacing=dp(4),
        )
        self.files_list.bind(minimum_height=self.files_list.setter('height'))
        scroll.add_widget(self.files_list)
        root.add_widget(scroll)

        self.add_widget(root)

    def on_enter(self, *args):
        self.refresh_files_list()

    def set_link(self, link):
        self.link_input.text = link

    def on_download(self, *args):
        link = self.link_input.text.strip()
        if not link:
            self.status_label.color = ERROR_COLOR
            self.status_label.text = 'Please paste a Telegram link'
            return

        if not TelegramDownloader.parse_link(link)[0]:
            self.status_label.color = ERROR_COLOR
            self.status_label.text = 'Invalid link format. Use https://t.me/...'
            return

        self.download_btn.disabled = True
        self.progress.value = 0
        self.status_label.color = HINT_COLOR
        self.status_label.text = 'Starting download...'
        self.progress_label.text = ''

        try:
            download_dir = get_download_path()
        except Exception as e:
            self.download_btn.disabled = False
            self.status_label.color = ERROR_COLOR
            self.status_label.text = f'Error: {e}'
            return

        def progress_cb(index, count, received, total):
            if total and total > 0:
                pct = received / total * 100
                mb_done = received / (1024 * 1024)
                mb_total = total / (1024 * 1024)
                prefix = f'File {index} of {count}:  ' if count > 1 else ''
                text = f'{prefix}{mb_done:.1f} / {mb_total:.1f} MB'
                Clock.schedule_once(lambda dt: self._update_progress(pct, text), 0)

        async def do_download():
            return await downloader.download_video(link, download_dir, progress_cb)

        def on_success(results):
            for filepath, _ in results:
                scan_media_file(filepath)
            self.download_btn.disabled = False
            self.progress.value = 100
            self.progress_label.text = 'Complete!'
            self.status_label.color = SUCCESS_COLOR
            if len(results) == 1:
                self.status_label.text = f'Saved: {results[0][1]}'
            else:
                self.status_label.text = f'Saved {len(results)} files'
            self.link_input.text = ''
            self.refresh_files_list()

        def on_error(e):
            self.download_btn.disabled = False
            self.progress.value = 0
            self.progress_label.text = ''
            self.status_label.color = ERROR_COLOR
            self.status_label.text = f'Error: {e}'

        async_bridge.run(do_download(), on_success, on_error)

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
