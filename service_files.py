"""Files shared by the app and the download service (separate processes)."""

import json
import os


def _private_dir():
    try:
        from android.storage import app_storage_path
        return app_storage_path()
    except ImportError:
        return os.path.dirname(os.path.abspath(__file__))


JOB_FILE = os.path.join(_private_dir(), 'download_job.json')
STATUS_FILE = os.path.join(_private_dir(), 'download_status.json')
# Holds the job_id the user cancelled; the service polls it while downloading.
CANCEL_FILE = os.path.join(_private_dir(), 'download_cancel.json')


def write_json(path, data):
    """Write atomically so the other process never reads half a file."""
    tmp = path + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(data, f)
    os.replace(tmp, path)


def read_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None
