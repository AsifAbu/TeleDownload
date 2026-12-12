"""Download queue engine: runs in the Android service, or in a thread on desktop.

Each queue item is one file. Up to PARALLEL_DOWNLOADS download at once; the
rest wait. Items can be paused (partial file kept, resumed from where it
stopped), resumed, cancelled (partial file deleted) and removed from the list.

The app talks to the engine only through files (see service_files.py):
commands in, STATE_FILE out. The state is saved, so paused items and their
progress survive the service being stopped or killed.
"""

import asyncio
import os
import time
import traceback

import fast_crypto  # noqa: F401  (must load before telethon: fast decryption)
from telethon.sessions import StringSession

from downloader import TelegramDownloader
from service_files import (AUTH_FILE, COMMANDS_DIR, STATE_FILE, read_json,
                           write_json)

PARALLEL_DOWNLOADS = 2
# With nothing left to download, the engine stops after this long.
IDLE_EXIT_SECONDS = 5

ACTIVE = ('queued', 'downloading')
FINISHED = ('done', 'cancelled')


class DownloadManager:
    def __init__(self, on_file_done=None):
        state = read_json(STATE_FILE) or {}
        self.items = state.get('items', [])
        for item in self.items:
            if item['state'] == 'downloading':
                item['state'] = 'queued'  # the process was killed mid-file: resume it
        self.on_file_done = on_file_done
        self.client = None
        self._client_lock = asyncio.Lock()
        self.tasks = {}  # item id -> asyncio.Task
        self._last_save = 0

    # ---- state -----------------------------------------------------------

    def _find(self, item_id):
        return next((i for i in self.items if i['id'] == item_id), None)

    def save(self, force=False):
        """Write the queue. The run loop calls this every iteration, so the
        file's 'updated' time doubles as a heartbeat the app can watch."""
        now = time.monotonic()
        if force or now - self._last_save >= 0.5:
            self._last_save = now
            write_json(STATE_FILE, {'items': self.items, 'updated': time.time()})

    def _reserve_path(self, output_dir, filename, msg_id):
        """A path no file on disk and no other queued item is using."""
        taken = {i.get('path') for i in self.items if i['state'] != 'cancelled'}
        path = os.path.join(output_dir, filename)
        if path in taken or os.path.exists(path):
            stem, ext = os.path.splitext(filename)
            path = os.path.join(output_dir, f'{stem}_{msg_id}{ext}')
            n = 2
            while path in taken or os.path.exists(path):
                path = os.path.join(output_dir, f'{stem}_{msg_id}_{n}{ext}')
                n += 1
        return path

    @staticmethod
    def _delete_partial(item):
        try:
            os.remove(item['path'])
        except OSError:
            pass

    # ---- commands from the app -------------------------------------------

    def _read_commands(self):
        try:
            names = sorted(n for n in os.listdir(COMMANDS_DIR) if n.endswith('.json'))
        except OSError:
            return []
        commands = []
        for name in names:
            path = os.path.join(COMMANDS_DIR, name)
            command = read_json(path)
            try:
                os.remove(path)
            except OSError:
                pass
            if command:
                commands.append(command)
        return commands

    def apply(self, command):
        op = command.get('op')
        if op == 'add':
            for new in command['items']:
                existing = self._find(new['id'])
                if existing and existing['state'] not in FINISHED:
                    continue  # already in the list and not finished
                if (existing and existing['state'] == 'done'
                        and os.path.exists(existing['path'])):
                    continue  # already downloaded; re-download only if deleted
                if existing:
                    self.items.remove(existing)
                new['path'] = self._reserve_path(
                    new['output_dir'], new['filename'], new['msg_id'])
                new.update(filename=os.path.basename(new['path']),
                           state='queued', received=0, error='')
                self.items.append(new)
        elif op == 'clear_finished':
            self.items = [i for i in self.items if i['state'] not in FINISHED]
        else:
            item = self._find(command.get('id'))
            if item is None:
                return
            if op == 'pause' and item['state'] in ACTIVE:
                item['state'] = 'paused'  # a running worker sees this and stops
            elif op == 'resume' and item['state'] in ('paused', 'error'):
                item.update(state='queued', error='')
            elif op == 'cancel' and item['state'] not in FINISHED:
                item.update(state='cancelled', received=0)
                if item['id'] not in self.tasks:
                    self._delete_partial(item)  # a running worker deletes its own
            elif op == 'remove' and item['state'] not in ACTIVE:
                if item['state'] != 'done':
                    self._delete_partial(item)
                self.items.remove(item)
        self.save(force=True)

    # ---- downloading -----------------------------------------------------

    async def _get_client(self):
        async with self._client_lock:
            if self.client is None:
                auth = read_json(AUTH_FILE)
                if not auth:
                    raise ValueError('Not logged in. Open the app and log in again.')
                client = TelegramDownloader(
                    auth['api_id'], auth['api_hash'], StringSession(auth['session']))
                if not await client.is_authorized():
                    raise ValueError('Not logged in. Open the app and log in again.')
                self.client = client
            return self.client

    async def _run_item(self, item):
        try:
            client = await self._get_client()

            def progress(received, total):
                item['received'] = received
                if total:
                    item['size'] = total
                self.save()
                return item['state'] == 'downloading'  # False: paused/cancelled

            finished = await client.download_resumable(
                TelegramDownloader.peer_from_dict(item['peer']), item['msg_id'],
                item['path'], progress)
            if finished and item['state'] == 'downloading':
                item.update(state='done', received=item['size'])
                if self.on_file_done:
                    self.on_file_done(item['path'])
        except Exception as exc:
            traceback.print_exc()
            if item['state'] == 'downloading':
                item.update(state='error', error=str(exc) or type(exc).__name__)
        finally:
            if item['state'] == 'cancelled':
                self._delete_partial(item)
                item['received'] = 0
            self.tasks.pop(item['id'], None)
            self.save(force=True)

    def _start_workers(self):
        for item in self.items:
            if len(self.tasks) >= PARALLEL_DOWNLOADS:
                break
            if item['state'] == 'queued' and item['id'] not in self.tasks:
                item['state'] = 'downloading'
                self.tasks[item['id']] = asyncio.ensure_future(self._run_item(item))

    def _busy(self):
        return bool(self.tasks) or any(i['state'] == 'queued' for i in self.items)

    async def run(self, keep_alive=False):
        """Process commands and downloads; return once idle (unless keep_alive)."""
        print(f'DownloadManager: AES backend = {fast_crypto.backend()}')
        self.save(force=True)
        idle_since = None
        try:
            while True:
                for command in self._read_commands():
                    try:
                        self.apply(command)
                    except Exception:
                        # A bad command must not take the whole service down.
                        traceback.print_exc()
                self._start_workers()
                self.save()
                if self._busy() or keep_alive:
                    idle_since = None
                else:
                    idle_since = idle_since or time.monotonic()
                    if time.monotonic() - idle_since >= IDLE_EXIT_SECONDS:
                        break
                await asyncio.sleep(0.3)
        finally:
            for task in list(self.tasks.values()):
                task.cancel()
            self.save(force=True)
            if self.client is not None:
                await self.client.disconnect()
