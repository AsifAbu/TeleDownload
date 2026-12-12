"""Android foreground service that runs downloads.

The app process is frozen by Android soon after the user switches apps or
locks the screen, which stalls any download running there. This service runs
in its own process with a foreground notification and a partial wake lock, so
Android keeps it (and its network) alive until the download finishes.

The app writes a job file and starts the service; the service writes progress
to a status file that the app polls. See main.py: start_background_download.
"""

import asyncio
import json
import os
import time
import traceback

from telethon.sessions import StringSession

from downloader import DownloadCancelled, TelegramDownloader
from service_files import CANCEL_FILE, JOB_FILE, STATUS_FILE, read_json, write_json


def _android_service():
    from jnius import autoclass
    return autoclass('org.kivy.android.PythonService').mService


def _acquire_wake_lock(service):
    """Keep the CPU running while the screen is off."""
    from jnius import autoclass
    Context = autoclass('android.content.Context')
    PowerManager = autoclass('android.os.PowerManager')
    pm = service.getSystemService(Context.POWER_SERVICE)
    lock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, 'tgvideodownloader:download')
    lock.acquire()
    return lock


def _media_scan(service, path):
    try:
        from jnius import autoclass
        scanner = autoclass('android.media.MediaScannerConnection')
        scanner.scanFile(service, [path], None, None)
    except Exception:
        pass


class StatusWriter:
    """Progress for the app's UI, written at most every 0.5 s."""

    def __init__(self, job_id):
        self.status = {'job_id': job_id, 'state': 'running', 'index': 0, 'count': 0,
                       'received': 0, 'total': 0, 'saved': [], 'error': '',
                       'current_path': None}
        self._last = 0
        self.flush()

    def progress(self, index, count, received, total):
        self.status.update(index=index, count=count, received=received, total=total)
        now = time.monotonic()
        if now - self._last >= 0.5:
            self._last = now
            self.flush()

    def current_file(self, path):
        # Written immediately: if the app has to force-stop this process, it
        # reads this to delete the half-written file.
        self.status['current_path'] = path
        self.flush()

    def flush(self):
        write_json(STATUS_FILE, self.status)


class CancelCheck:
    """True once the app has asked to cancel this job (checked <= ~3x/second)."""

    def __init__(self, job_id):
        self.job_id = job_id
        self._last = 0
        self._cancelled = False

    def __call__(self):
        now = time.monotonic()
        if not self._cancelled and now - self._last >= 0.3:
            self._last = now
            data = read_json(CANCEL_FILE)
            self._cancelled = bool(data and data.get('job_id') == self.job_id)
        return self._cancelled


async def run_job(job, status):
    client = TelegramDownloader(job['api_id'], job['api_hash'],
                                StringSession(job['session']))
    try:
        if not await client.is_authorized():
            raise ValueError('Not logged in. Open the app and log in again.')
        peer = TelegramDownloader.peer_from_dict(job['peer'])
        return await client.download_selected(
            peer, job['msg_ids'], job['output_dir'], status.progress,
            should_cancel=CancelCheck(job['job_id']),
            on_current_file=status.current_file)
    finally:
        await client.disconnect()


def main():
    service = _android_service()
    service.setAutoRestartService(False)  # don't rerun a finished job
    wake_lock = None
    with open(JOB_FILE) as f:
        job = json.load(f)
    os.remove(JOB_FILE)  # holds the session string; don't leave it lying around
    status = StatusWriter(job['job_id'])
    try:
        wake_lock = _acquire_wake_lock(service)
        results = asyncio.run(run_job(job, status))
        for path, _ in results:
            _media_scan(service, path)
        status.status.update(state='done', saved=[name for _, name in results])
    except DownloadCancelled as exc:
        for path, _ in exc.saved:
            _media_scan(service, path)
        status.status.update(state='cancelled', saved=[name for _, name in exc.saved])
    except Exception as exc:
        traceback.print_exc()
        status.status.update(state='error', error=str(exc) or type(exc).__name__)
    finally:
        status.flush()
        try:
            os.remove(CANCEL_FILE)
        except OSError:
            pass
        if wake_lock is not None:
            wake_lock.release()
        service.stopSelf()


if __name__ == '__main__':
    main()
