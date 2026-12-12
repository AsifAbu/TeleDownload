"""Android foreground service that runs the download queue.

Android freezes the app process soon after the user switches apps or locks
the screen, which stalls any download running there. This service runs in
its own process with a foreground notification and a partial wake lock, so
Android keeps it (and its network) alive while files are downloading. It
stops itself once nothing is left to download (see download_queue.py).
"""

import asyncio
import traceback

import fast_crypto  # noqa: F401  (must load before telethon: fast decryption)
from download_queue import DownloadManager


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


def _media_scanner(service):
    """Make finished files show up in Gallery / Files."""
    def scan(path):
        try:
            from jnius import autoclass
            scanner = autoclass('android.media.MediaScannerConnection')
            scanner.scanFile(service, [path], None, None)
        except Exception:
            pass
    return scan


def main():
    service = _android_service()
    service.setAutoRestartService(False)
    wake_lock = None
    try:
        wake_lock = _acquire_wake_lock(service)
        asyncio.run(DownloadManager(on_file_done=_media_scanner(service)).run())
    except Exception:
        traceback.print_exc()
    finally:
        if wake_lock is not None:
            wake_lock.release()
        service.stopSelf()


if __name__ == '__main__':
    main()
