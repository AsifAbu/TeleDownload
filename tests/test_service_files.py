"""service_files.py: the files the app and the download service share."""

import os
import time

import service_files as sf


def test_write_then_read(tmp_path):
    path = str(tmp_path / 'x.json')
    sf.write_json(path, {'a': [1, 2]})
    assert sf.read_json(path) == {'a': [1, 2]}
    assert not os.path.exists(path + '.tmp')      # atomic write cleans up


def test_read_missing_or_corrupt_returns_none(tmp_path):
    assert sf.read_json(str(tmp_path / 'missing.json')) is None
    bad = tmp_path / 'bad.json'
    bad.write_text('{half')
    assert sf.read_json(str(bad)) is None


def test_send_command_and_age(queue_paths):
    assert sf.pending_command_age() is None          # folder doesn't exist yet
    sf.send_command('pause', id='c_1')
    sf.send_command('resume', id='c_1')
    names = sorted(os.listdir(sf.COMMANDS_DIR))
    assert [n.split('_', 1)[1] for n in names] == ['pause.json', 'resume.json']
    assert sf.read_json(os.path.join(sf.COMMANDS_DIR, names[0])) == {'op': 'pause', 'id': 'c_1'}
    age = sf.pending_command_age()
    assert age is not None and 0 <= age < 5


def test_pending_age_ignores_foreign_and_temp_files(queue_paths):
    os.makedirs(sf.COMMANDS_DIR)
    open(os.path.join(sf.COMMANDS_DIR, 'notes.json'), 'w').close()
    open(os.path.join(sf.COMMANDS_DIR, '123_x.json.tmp'), 'w').close()
    assert sf.pending_command_age() is None


def test_pending_age_reports_oldest(queue_paths):
    os.makedirs(sf.COMMANDS_DIR)
    old = time.time_ns() - 3_000_000_000
    open(os.path.join(sf.COMMANDS_DIR, f'{old}_add.json'), 'w').close()
    sf.send_command('pause', id='x')
    assert 2.5 < sf.pending_command_age() < 10
