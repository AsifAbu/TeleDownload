import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture
def queue_paths(tmp_path, monkeypatch):
    """Point every app/engine file (state, commands, auth) at a temp folder."""
    import service_files as sf
    paths = {
        'STATE_FILE': str(tmp_path / 'state.json'),
        'COMMANDS_DIR': str(tmp_path / 'commands'),
        'AUTH_FILE': str(tmp_path / 'auth.json'),
    }
    modules = [sf]
    for name in ('download_queue', 'main'):
        if name in sys.modules:
            modules.append(sys.modules[name])
    for module in modules:
        for key, value in paths.items():
            if hasattr(module, key):
                monkeypatch.setattr(module, key, value)
    paths['dir'] = tmp_path
    return paths
