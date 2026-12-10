"""JSON durability, rollback and cross-process serialization."""
import json
import multiprocessing
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from n2a_service.storage import RunStore


def increment(path):
    import n2a_service.storage as storage
    storage.WRITES = 'async'  # Spawned children do not inherit the test's patch.
    store = RunStore(Path(path))
    for _ in range(10):
        with store.transaction() as (bundle, state, config):
            state['count'] += 1
            bundle['audit'].append({'count': state['count']})


def external_set(path, value):
    import n2a_service.storage as storage
    storage.WRITES = 'async'

    with RunStore(Path(path)).transaction() as (_, state, __):
        state['count'] = value


def committed_then_wait(path, ready):
    import n2a_service.storage as storage
    storage.WRITES = 'async'
    store = RunStore(Path(path))
    with store.transaction() as (_, state, __):
        state['count'] = 9
    store.flush(timeout=5)
    ready.set()
    threading.Event().wait(30)


class StorageTests(unittest.TestCase):
    def setUp(self):
        mode = patch('n2a_service.storage.WRITES', 'async')  # The suite default is sync (tests/conftest.py).
        mode.start(); self.addCleanup(mode.stop)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name)/'state.json'
        self.store = RunStore(self.path)
        self.store.initialize({'count': 0, 'text': '项目背景'}, {'private': 'fixture'})

    def test_flushed_async_commit_survives_worker_hard_kill(self):
        context = multiprocessing.get_context('spawn')
        ready = context.Event()
        worker = context.Process(target=committed_then_wait, args=(str(self.path), ready))
        worker.start()
        try:
            self.assertTrue(ready.wait(10), 'worker never flushed its commit')
            worker.kill(); worker.join(timeout=5)
            self.assertFalse(worker.is_alive())
            self.assertLess(worker.exitcode, 0)
            self.assertEqual(json.loads(self.path.read_text())['state']['count'], 9)
            self.assertEqual(self.store.read()['count'], 9)
        finally:
            if worker.is_alive():
                worker.kill(); worker.join(timeout=5)

    def test_processes_do_not_lose_state_or_audit_updates(self):
        context = multiprocessing.get_context('spawn')
        processes = [context.Process(target=increment, args=(str(self.path),)) for _ in range(3)]
        for process in processes:
            process.start()
        for process in processes:
            process.join(timeout=15)
            if process.is_alive():
                process.terminate();process.join()
                self.fail('Concurrent writer did not finish')
            self.assertEqual(process.exitcode, 0)
        saved = RunStore(self.path).load()
        self.assertEqual(saved['state']['count'], 30)
        self.assertEqual([row['count'] for row in saved['audit']], list(range(1,31)))
        self.assertEqual(saved['configuration'], {'private': 'fixture'})

    def test_failed_transaction_and_failed_write_leave_previous_file_intact(self):
        before = self.path.read_bytes()
        with self.assertRaisesRegex(ValueError, 'rollback'):
            with self.store.transaction() as (bundle, state, config):
                state['count'] = 1
                bundle['audit'].append({'bad': True})
                raise ValueError('rollback')
        self.assertEqual(self.store.read()['count'], 0)
        self.assertEqual(self.store.load()['audit'], [])
        self.assertEqual(self.path.read_bytes(), before)
        # A commit is in memory at once; a failing disk write keeps the old file and is retried.
        with patch('n2a_service.storage.os.replace', side_effect=OSError('disk failure')):
            with self.store.transaction() as (_, state, __):
                state['count'] = 2
            self.assertEqual(self.store.read()['count'], 2)
            with self.assertRaises(OSError):
                self.store.flush(timeout=0.6)
            self.assertEqual(self.path.read_bytes(), before)
        self.store.flush(timeout=5)
        self.assertEqual(json.loads(self.path.read_text())['state']['count'], 2)
        self.assertEqual(list(self.path.parent.glob('.state.json-*')), [])

    def test_readonly_observation_does_not_wait_for_uncommitted_writer(self):
        seen = []
        with self.store.transaction() as (_, state, __):
            state['count'] = 5
            def read():
                with self.store.transaction(read_only=True) as (_, snapshot, __):
                    seen.append(snapshot['count'])
            thread = threading.Thread(target=read, daemon=True)
            thread.start()
            thread.join(timeout=2)
            self.assertEqual(seen, [0])
        thread.join(timeout=2)
        with self.store.transaction(read_only=True) as (_, state, __):
            self.assertEqual(state['count'], 5)

    def test_readonly_transactions_do_not_rewrite_and_json_is_readable(self):
        before = self.path.stat().st_mtime_ns
        with self.store.transaction() as (_, state, __):
            self.assertEqual(state['text'], '项目背景')
        self.store.flush()
        self.assertEqual(self.path.stat().st_mtime_ns, before)
        self.assertEqual(json.loads(self.path.read_text())['state'], self.store.read())
        self.assertIn('项目背景', self.path.read_text())

    def test_commits_reach_the_file_without_a_flush_call_and_bursts_are_coalesced(self):
        with patch('n2a_service.storage.write_text', wraps=__import__('n2a_service.storage', fromlist=['write_text']).write_text) as write:
            for n in range(20):
                with self.store.transaction() as (bundle, state, __):
                    state['count'] = n
                    bundle['audit'].append({'n': n})
            deadline = __import__('time').monotonic() + 5
            while json.loads(self.path.read_text())['state']['count'] != 19:
                self.assertLess(__import__('time').monotonic(), deadline)
                __import__('time').sleep(0.01)
        self.assertLess(write.call_count, 20)
        self.assertEqual([row['n'] for row in json.loads(self.path.read_text())['audit']], list(range(20)))

    def test_external_transaction_waits_for_unwritten_commits(self):
        with patch('n2a_service.storage.COALESCE_SECONDS', 0.5):
            with self.store.transaction() as (_, state, __):
                state['count'] = 7
                state['text'] = 'kept'
            # Another process waits on the flock until this commit is in the file, then builds on it.
            process = multiprocessing.get_context('spawn').Process(target=external_set, args=(str(self.path), 8))
            process.start(); process.join(timeout=15)
            self.assertEqual(process.exitcode, 0)
        self.assertEqual(json.loads(self.path.read_text())['state']['text'], 'kept')
        self.assertEqual(self.store.read()['count'], 8)  # Reloaded after the external replacement.

    def test_history_entries_are_shared_between_versions_and_their_text_is_reused(self):
        for n in range(3):
            with self.store.transaction() as (bundle, _, __):
                bundle['audit'].append({'n': n})
        first = self.store.load()['audit'][0]
        with self.store.transaction() as (bundle, state, __):
            self.assertIs(bundle['audit'][0], first)
            state['count'] = 1
        self.store.flush()
        with patch('n2a_service.storage.encode', wraps=__import__('n2a_service.storage', fromlist=['encode']).encode) as encoded:
            self.store._text(self.store.load())
        self.assertNotIn(first, [call.args[0] for call in encoded.call_args_list])

    def test_snapshots_share_their_unchanged_parts_on_disk(self):
        apps = {'sms': {'conversations': [{'id': str(i), 'sender': '短信' * 20} for i in range(200)]}}
        state = {'runId': 'run-x', 'time': 1, 'phoneApps': apps, 'emails': [], 'count': 0}
        store = RunStore(self.path)
        store.initialize(state, {})
        for n in range(5):
            with store.transaction() as (bundle, live, _):
                live['count'] = n
                bundle['eventSnapshots'].append({'seq': n + 1, 'state': {**json.loads(json.dumps(live)), 'emails': [n]}})
                bundle['checkpoints'][f'turn:{n}'] = json.loads(json.dumps(live))
        store.flush()
        saved = RunStore(self.path).load()
        # Whole snapshots come back; the app data is stored once (the live state keeps its own copy).
        self.assertEqual([row['state']['emails'] for row in saved['eventSnapshots']], [[n] for n in range(5)])
        self.assertEqual(saved['checkpoints']['turn:4']['phoneApps'], apps)
        self.assertEqual(len(list((self.path.parent / 'blobs').glob('*.json'))), 1)
        self.assertLess(self.path.stat().st_size, 2 * len(json.dumps(apps, ensure_ascii=False).encode()))
        self.assertEqual(json.loads(self.path.read_text())['eventSnapshots'][0]['state']['phoneApps'].keys(), {'$blob'})
        # A read-only transaction over shared parts does not rewrite the file.
        before = self.path.stat().st_mtime_ns
        with store.transaction() as (bundle, _, __):
            self.assertEqual(bundle['eventSnapshots'][2]['state']['phoneApps'], apps)
        store.flush()
        self.assertEqual(self.path.stat().st_mtime_ns, before)
    def test_observation_is_isolated_and_refreshes_after_external_commit(self):
        first = self.store.observe()
        first['state']['count'] = 99
        first['configuration']['private'] = 'modified'
        self.assertEqual(self.store.observe()['state']['count'], 0)
        self.assertEqual(self.store.observe()['configuration']['private'], 'fixture')
        self.assertIs(RunStore(self.path), self.store)  # One store per file and process.
        process = multiprocessing.get_context('spawn').Process(target=external_set, args=(str(self.path), 1))
        process.start(); process.join(timeout=15)
        self.assertEqual(process.exitcode, 0)
        self.assertEqual(self.store.observe()['state']['count'], 1)
        self.assertEqual(set(self.store.observe()), {'state', 'configuration', 'audit', 'eventSnapshots', 'rollbackPoints', 'npcRuntime'})

    def test_observation_exposes_only_rollback_directory_and_npc_status(self):
        with self.store.transaction() as (bundle, _, __):
            bundle['rollbackPoints'] = {'e1': {'eventId': 'e1', 'index': 0, 'bundle': {'private': 'snapshot'}}}
            bundle['npcRuntime'] = {'jobs': [{'status': 'pending', 'prompt': 'private fixture'}], 'seen': ['wechat:m1'],
                                    'history': {'npc': [{'role': 'user', 'text': 'private history'}]}}
        observed = self.store.observe()
        self.assertEqual(observed['rollbackPoints'], {'e1': {'eventId': 'e1', 'index': 0}})
        # Message ids already handed to NPCs let an idle tick skip its write; prompts and history stay private.
        self.assertEqual(observed['npcRuntime'], {'jobs': [{'status': 'pending'}], 'seen': ['wechat:m1']})
        observed['rollbackPoints']['e1']['index'] = 99
        observed['npcRuntime']['jobs'][0]['status'] = 'changed'
        self.assertEqual(self.store.observe()['rollbackPoints']['e1']['index'], 0)
        self.assertEqual(self.store.observe()['npcRuntime']['jobs'][0]['status'], 'pending')

    def test_observation_shows_commits_while_the_file_write_is_failing(self):
        self.store.observe()
        with patch('n2a_service.storage.os.replace', side_effect=OSError('disk failure')):
            with self.store.transaction() as (_, state, __):
                state['count'] = 2
            self.assertEqual(self.store.observe()['state']['count'], 2)
        self.store.flush(timeout=5)

    def test_a_new_run_is_complete_on_disk_before_its_directory_is_renamed(self):
        # Runtime.create commits in a temporary directory and renames it; an unwritten commit there was lost.
        from n2a_service.runtime import Runtime
        root = self.path.parent
        runtime = Runtime(root / 'runs', Path(__file__).parent / 'fixtures')
        run = runtime.create('meeting-task')['runId']
        saved = json.loads((root / 'runs' / run / 'state.json').read_text())
        self.assertIn('npcRuntime', saved)
        RunStore(root / 'runs' / run / 'state.json').flush()


if __name__ == '__main__':
    unittest.main()
