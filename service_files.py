"""Files shared by the app and the download service (separate processes).

The app never edits the queue directly: it drops command files into
COMMANDS_DIR and the service (the only writer of STATE_FILE) applies them.
"""

import json
import os
import time


def _private_dir():
    try:
        from android.storage import app_storage_path
        return app_storage_path()
    except ImportError:
        return os.path.dirname(os.path.abspath(__file__))


# Queue state, written only by the download engine: {"items": [...]}
STATE_FILE = os.path.join(_private_dir(), 'download_state.json')
# One JSON file per command from the app, applied in name (= time) order.
COMMANDS_DIR = os.path.join(_private_dir(), 'download_commands')
# Login for the engine's own Telegram connection (as private as the session file).
AUTH_FILE = os.path.join(_private_dir(), 'download_auth.json')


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


def send_command(op, **data):
    """Queue a command for the download engine (add/pause/resume/cancel/...)."""
    os.makedirs(COMMANDS_DIR, exist_ok=True)
    name = f'{time.time_ns()}_{op}.json'
    write_json(os.path.join(COMMANDS_DIR, name), dict(data, op=op))


def pending_command_age():
    """Seconds since the oldest unprocessed command was written, or None."""
    try:
        names = [n for n in os.listdir(COMMANDS_DIR) if n.endswith('.json')]
    except OSError:
        return None
    if not names:
        return None
    stamps = []
    for name in names:
        try:
            stamps.append(int(name.split('_', 1)[0]))
        except ValueError:
            continue  # not one of ours
    if not stamps:
        return None
    return (time.time_ns() - min(stamps)) / 1e9
