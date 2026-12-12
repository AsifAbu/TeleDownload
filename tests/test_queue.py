"""download_queue.py: the queue engine (add, parallel limit, pause/resume/cancel, restart)."""

import asyncio
import os

import pytest

import download_queue as dq
import service_files as sf


class FakeEngineClient:
    """Stands in for TelegramDownloader inside the engine.

    Each file is `size` bytes written one at a time. `hold[msg_id] = n` makes
    the download wait at byte n until `release(msg_id)` is called, so tests can
    pause/cancel at an exact point.
    """
    instances = []
    authorized = True
    size = 10
    fail = {}       # msg_id -> exception to raise

    def __init__(self, *args):
        self.hold, self.events, self.starts = {}, {}, []
        FakeEngineClient.instances.append(self)

    @staticmethod
    def peer_from_dict(data):
        return data

    async def is_authorized(self):
        return FakeEngineClient.authorized

    async def disconnect(self):
        pass

    def release(self, msg_id):
        self.events.setdefault(msg_id, asyncio.Event()).set()

    async def download_resumable(self, peer, msg_id, path, progress):
        if msg_id in self.fail:
            raise self.fail[msg_id]
        offset = os.path.getsize(path) if os.path.exists(path) else 0
        self.starts.append((msg_id, offset))
        with open(path, 'ab') as f:
            for i in range(offset, self.size):
                if self.hold.get(msg_id) == i:
                    await self.events.setdefault(msg_id, asyncio.Event()).wait()
                await asyncio.sleep(0)
                f.write(b'x')
                f.flush()
                if progress(i + 1, self.size) is False:
                    return False
        return True


@pytest.fixture
def engine(queue_paths, monkeypatch):
    FakeEngineClient.instances = []
    FakeEngineClient.authorized = True
    FakeEngineClient.fail = {}
    monkeypatch.setattr(dq, 'TelegramDownloader', FakeEngineClient)
    monkeypatch.setattr(dq, 'StringSession', lambda s: s)
    monkeypatch.setattr(dq, 'IDLE_EXIT_SECONDS', 0.2)
    sf.write_json(sf.AUTH_FILE, {'api_id': 1, 'api_hash': 'h', 'session': 's'})
    return queue_paths


def item(msg_id, name=None, out=None):
    return {'id': f'c_{msg_id}', 'peer': {}, 'msg_id': msg_id,
            'filename': name or f'f{msg_id}.mp4', 'size': 10, 'output_dir': out}


def states(manager):
    return {i['msg_id']: i['state'] for i in manager.items}


async def settle(manager, rounds=50):
    """Let workers run until nothing changes (or rounds run out)."""
    for _ in range(rounds):
        manager._start_workers()
        await asyncio.sleep(0)


def run(coro):
    return asyncio.run(coro)


# ---- adding -----------------------------------------------------------------

def test_add_reserves_unique_paths(engine):
    out = str(engine['dir'])
    open(os.path.join(out, 'a.mp4'), 'w').close()          # already on disk
    m = dq.DownloadManager()
    m.apply({'op': 'add', 'items': [item(1, 'a.mp4', out), item(2, 'a.mp4', out),
                                     item(3, 'b.mp4', out)]})
    names = [i['filename'] for i in m.items]
    assert names == ['a_1.mp4', 'a_2.mp4', 'b.mp4']
    assert all(i['state'] == 'queued' for i in m.items)


def test_add_duplicate_active_is_skipped(engine):
    out = str(engine['dir'])
    m = dq.DownloadManager()
    m.apply({'op': 'add', 'items': [item(1, out=out)]})
    m.apply({'op': 'add', 'items': [item(1, out=out)]})
    assert len(m.items) == 1


def test_add_done_file_skipped_unless_deleted(engine):
    out = str(engine['dir'])
    m = dq.DownloadManager()
    m.apply({'op': 'add', 'items': [item(1, out=out)]})
    m.items[0]['state'] = 'done'
    open(m.items[0]['path'], 'w').close()
    m.apply({'op': 'add', 'items': [item(1, out=out)]})
    assert states(m) == {1: 'done'}
    os.remove(m.items[0]['path'])                     # user deleted the file
    m.apply({'op': 'add', 'items': [item(1, out=out)]})
    assert states(m) == {1: 'queued'}


def test_bad_command_does_not_crash_engine(engine):
    m = dq.DownloadManager()
    sf.send_command('add', items=[{'id': 'broken'}])       # missing fields
    sf.send_command('add', items=[item(5, out=str(engine['dir']))])
    run(asyncio.wait_for(m.run(), timeout=5))
    assert states(m) == {5: 'done'}


def test_unknown_ids_and_ops_are_ignored(engine):
    m = dq.DownloadManager()
    for op in ('pause', 'resume', 'cancel', 'remove', 'nonsense'):
        m.apply({'op': op, 'id': 'nope'})
    assert m.items == []


# ---- downloading, pause, resume, cancel -------------------------------------

def test_two_at_a_time_then_all_done(engine):
    out = str(engine['dir'])

    async def go():
        m = dq.DownloadManager()
        m.apply({'op': 'add', 'items': [item(i, out=out) for i in (1, 2, 3)]})
        m._start_workers()
        assert len(m.tasks) == dq.PARALLEL_DOWNLOADS == 2
        assert states(m) == {1: 'downloading', 2: 'downloading', 3: 'queued'}
        await settle(m, 200)
        return m
    m = run(go())
    assert states(m) == {1: 'done', 2: 'done', 3: 'done'}
    assert all(os.path.getsize(i['path']) == 10 for i in m.items)


def test_pause_keeps_partial_and_resume_continues(engine):
    out = str(engine['dir'])

    async def go():
        m = dq.DownloadManager()
        m.apply({'op': 'add', 'items': [item(1, out=out), item(2, out=out), item(3, out=out)]})
        await m._get_client()
        client = m.client
        client.hold[1] = 4                       # file 1 stops at byte 4
        await settle(m)
        m.apply({'op': 'pause', 'id': 'c_1'})
        client.release(1)
        await settle(m, 200)
        paused = (states(m)[1], os.path.getsize(m.items[0]['path']))
        assert states(m)[3] == 'done'           # file 3 took file 1's slot
        m.apply({'op': 'resume', 'id': 'c_1'})
        await settle(m, 200)
        return m, client, paused
    m, client, paused = run(go())
    assert paused == ('paused', 5)
    assert states(m)[1] == 'done'
    assert [s for s in client.starts if s[0] == 1] == [(1, 0), (1, 5)]   # resumed at 5
    assert os.path.getsize(m.items[0]['path']) == 10


def test_cancel_running_deletes_partial(engine):
    out = str(engine['dir'])

    async def go():
        m = dq.DownloadManager()
        m.apply({'op': 'add', 'items': [item(1, out=out)]})
        await m._get_client()
        m.client.hold[1] = 3
        await settle(m)
        m.apply({'op': 'cancel', 'id': 'c_1'})
        m.client.release(1)
        await settle(m)
        return m
    m = run(go())
    assert states(m) == {1: 'cancelled'}
    assert m.items[0]['received'] == 0
    assert not os.path.exists(m.items[0]['path'])


def test_cancel_paused_deletes_partial(engine):
    out = str(engine['dir'])
    m = dq.DownloadManager()
    m.apply({'op': 'add', 'items': [item(1, out=out)]})
    m.items[0]['state'] = 'paused'
    open(m.items[0]['path'], 'w').write('part')
    m.apply({'op': 'cancel', 'id': 'c_1'})
    assert states(m) == {1: 'cancelled'}
    assert not os.path.exists(m.items[0]['path'])


def test_remove_done_keeps_file_remove_paused_deletes(engine):
    out = str(engine['dir'])
    m = dq.DownloadManager()
    m.apply({'op': 'add', 'items': [item(1, out=out), item(2, out=out)]})
    m.items[0]['state'], m.items[1]['state'] = 'done', 'paused'
    for i in m.items:
        open(i['path'], 'w').write('x')
    done_path, paused_path = m.items[0]['path'], m.items[1]['path']
    m.apply({'op': 'remove', 'id': 'c_1'})
    m.apply({'op': 'remove', 'id': 'c_2'})
    assert m.items == []
    assert os.path.exists(done_path) and not os.path.exists(paused_path)


def test_remove_active_is_refused(engine):
    m = dq.DownloadManager()
    m.apply({'op': 'add', 'items': [item(1, out=str(engine['dir']))]})
    m.apply({'op': 'remove', 'id': 'c_1'})
    assert states(m) == {1: 'queued'}


def test_clear_finished(engine):
    out = str(engine['dir'])
    m = dq.DownloadManager()
    m.apply({'op': 'add', 'items': [item(i, out=out) for i in (1, 2, 3, 4)]})
    for i, state in zip(m.items, ('done', 'cancelled', 'paused', 'error')):
        i['state'] = state
    m.apply({'op': 'clear_finished'})
    assert states(m) == {3: 'paused', 4: 'error'}


# ---- errors -----------------------------------------------------------------

def test_failed_download_becomes_error_and_can_resume(engine):
    out = str(engine['dir'])
    FakeEngineClient.fail = {1: RuntimeError('FLOOD_WAIT')}

    async def go():
        m = dq.DownloadManager()
        m.apply({'op': 'add', 'items': [item(1, out=out)]})
        await settle(m)
        error = (states(m)[1], m.items[0]['error'])
        FakeEngineClient.fail = {}
        m.apply({'op': 'resume', 'id': 'c_1'})
        await settle(m, 200)
        return m, error
    m, error = run(go())
    assert error == ('error', 'FLOOD_WAIT')
    assert states(m) == {1: 'done'}


def test_not_logged_in_marks_error(engine):
    FakeEngineClient.authorized = False

    async def go():
        m = dq.DownloadManager()
        m.apply({'op': 'add', 'items': [item(1, out=str(engine['dir']))]})
        await settle(m)
        return m
    m = run(go())
    assert states(m) == {1: 'error'}
    assert 'log in' in m.items[0]['error']


def test_missing_auth_file_marks_error(engine):
    os.remove(sf.AUTH_FILE)

    async def go():
        m = dq.DownloadManager()
        m.apply({'op': 'add', 'items': [item(1, out=str(engine['dir']))]})
        await settle(m)
        return m
    assert states(run(go())) == {1: 'error'}


# ---- persistence and the run loop -------------------------------------------

def test_restart_requeues_interrupted_downloads(engine):
    sf.write_json(sf.STATE_FILE, {'items': [
        dict(item(1), state='downloading', path='x', received=3),
        dict(item(2), state='paused', path='y', received=3)]})
    m = dq.DownloadManager()
    assert states(m) == {1: 'queued', 2: 'paused'}


def test_corrupt_state_file_starts_empty(engine):
    with open(sf.STATE_FILE, 'w') as f:
        f.write('{not json')
    assert dq.DownloadManager().items == []


def test_run_writes_heartbeat_and_exits_when_idle(engine):
    m = dq.DownloadManager()
    sf.send_command('add', items=[item(1, out=str(engine['dir']))])
    run(asyncio.wait_for(m.run(), timeout=5))
    state = sf.read_json(sf.STATE_FILE)
    assert state['items'][0]['state'] == 'done'
    assert state['updated'] > 0
    assert os.listdir(sf.COMMANDS_DIR) == []      # commands consumed


def test_paused_items_alone_let_engine_exit(engine):
    sf.write_json(sf.STATE_FILE, {'items': [dict(item(1), state='paused', path='p')]})
    m = dq.DownloadManager()
    run(asyncio.wait_for(m.run(), timeout=5))
    assert states(m) == {1: 'paused'}
