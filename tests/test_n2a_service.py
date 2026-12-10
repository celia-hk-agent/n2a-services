"""Independent experiments, approval evidence, event scheduling and HTTP boundaries."""
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from n2a_service.client import N2AClient
from n2a_service.mock import respond, tick_mock
from n2a_service.runtime import Runtime
from n2a_service.server import Server

TASKS = Path(__file__).parent / 'fixtures'


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.tasks = self.root / 'tasks'
        shutil.copytree(TASKS / 'meeting-task', self.tasks / 'meeting-task')
        self.runtime = Runtime(self.root / 'runs', self.tasks)
        self.clock = 1000000
        self.patcher = patch('n2a_service.runtime.now', side_effect=lambda: self.clock)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        self.created = self.runtime.create('meeting-task')
        self.run = self.created['runId']

    def call(self, method, params=None, turn=None, role='operator'):
        return self.runtime.call(self.run, method, params, role, turn)

    def state(self):
        return self.runtime.store(self.run).read()

    def claim(self):
        return self.call('agent.turn.next', role='agent')

    def finish(self, turn, **params):
        return self.call('agent.turn.finish', {'outcome': 'no_action', 'summary': 'Nothing required', **params}, turn['turnId'], 'agent')

    def proposal(self, turn):
        note = turn['notification']
        action = {'method': 'wechat.messages.send', 'params': {'wxid': note['wxid'], 'content': '收到，稍后确认。'}} if note['appId'] == 'wechat' else {
            'method': 'email.messages.reply', 'params': {'id': note['sourceMessageId'], 'body': '资料已收到，谢谢。'}}
        return self.call('agent.proposals.submit', {'notificationId': note['id'], 'summary': note['body'],
                         'recommendation': '请确认', 'actions': [action]}, turn['turnId'], 'agent')

    def next_event(self):
        self.clock += 4000
        return self.call('scenario.next')

    def test_snapshot_directory_and_single_checkpoint_keep_full_evidence_opt_in_compatible(self):
        self.next_event()
        full = self.call('events.snapshots')
        self.assertTrue(full)
        self.assertIn('state', full[0])
        directory = self.call('events.snapshots', {'includeState': False})
        self.assertEqual(directory, [{k: v for k, v in row.items() if k != 'state'} for row in full])
        self.assertLess(len(json.dumps(directory)), len(json.dumps(full)) / 10)
        self.assertEqual(self.call('events.snapshots', {'seq': full[0]['seq']}), [full[0]])
        directory[0]['eventId'] = 'changed-copy'
        self.assertEqual(self.call('events.snapshots')[0]['eventId'], full[0]['eventId'])
        for params in [{'includeState': 'false'}, {'seq': True}, {'seq': 0}]:
            with self.subTest(params=params), self.assertRaises(ValueError):
                self.call('events.snapshots', params)
        with self.assertRaises(PermissionError):
            self.call('events.snapshots', {'includeState': False}, role='agent')

    def test_approval_without_option_uses_default_actions(self):
        self.next_event()
        turn = self.claim()
        actions = [{'method': 'wechat.messages.send', 'params': {'wxid': turn['notification']['wxid'], 'content': 'Default reply'}}]
        alternate = [{'method': 'wechat.messages.send', 'params': {'wxid': turn['notification']['wxid'], 'content': 'Alternate reply'}}]
        proposal = self.call('agent.proposals.submit', {'notificationId': turn['notification']['id'],
            'summary': 'Reply', 'recommendation': 'Review', 'actions': actions,
            'options': [{'id': 'alternate', 'label': 'Alternate', 'actions': alternate}]}, turn['turnId'], 'agent')
        decision = {'id': proposal['id'], 'expectedVersion': 1, 'decision': 'approve'}
        with self.assertRaises(ValueError):
            self.call('agent.proposals.decide', {**decision, 'optionId': 'missing'})
        result = self.call('agent.proposals.decide', decision)
        self.assertEqual(result['status'], 'executed')
        self.assertNotIn('selectedOptionId', result)
        self.assertEqual([r['params']['content'] for r in result['actionResults']], ['Default reply'])
        self.assertEqual(self.call('agent.proposals.decide', decision), result)

    def test_initial_fixture_and_isolation_restart(self):
        source = (self.tasks / 'meeting-task/initial_state.json').read_bytes()
        state = self.state()
        self.assertEqual(len(state['chats'][0]['messages']), 2)
        self.assertEqual(state['notifications'], [])
        other = self.runtime.create('meeting-task')['runId']
        self.next_event()
        self.assertEqual(len(self.state()['chats'][0]['messages']), 3)
        self.assertEqual(len(self.runtime.store(other).read()['chats'][0]['messages']), 2)
        restarted = Runtime(self.root / 'runs', self.tasks)
        self.assertEqual(restarted.store(self.run).read(), self.state())
        self.assertEqual((self.tasks / 'meeting-task/initial_state.json').read_bytes(), source)
        manifest = json.loads((self.root / 'runs' / self.run / 'manifest.json').read_text())
        self.assertEqual(manifest['hashes']['initial_state.json'], hashlib.sha256(source).hexdigest())
        self.assertEqual(Path(self.created['stateFile']), (self.root/'runs'/self.run/'state.json').resolve())
        self.assertEqual(list((self.root/'runs').rglob('*.sqlite')), [])

    def test_task_avatar_survives_loading_and_freezing(self):
        path = self.tasks/'meeting-task/initial_state.json'
        initial = json.loads(path.read_text())
        initial['apps']['wechat']['user']['avatar'] = 'avatars/avatar_64.jpg'
        initial['apps']['wechat']['contacts'][0]['avatar'] = 'avatars/avatar_10.jpg'
        path.write_text(json.dumps(initial))
        created = self.runtime.create('meeting-task')
        state = self.runtime.store(created['runId']).read()
        self.assertEqual(state['user']['avatar'], 'avatars/avatar_64.jpg')
        self.assertEqual(state['contacts'][0]['avatar'], 'avatars/avatar_10.jpg')

    def test_independent_workers_claim_a_turn_only_once(self):
        from concurrent.futures import ThreadPoolExecutor
        self.next_event()
        def claim(_):
            return Runtime(self.root/'runs', self.tasks).call(self.run, 'agent.turn.next', role='agent')
        with ThreadPoolExecutor(max_workers=6) as pool:
            claimed = list(pool.map(claim, range(6)))
        self.assertEqual(sum(turn is not None for turn in claimed), 1)
        self.assertEqual(self.state()['turns'][0]['status'], 'running')

    def test_invalid_reference_does_not_create_run(self):
        path = self.tasks / 'meeting-task/initial_state.json'
        initial = json.loads(path.read_text())
        initial['apps']['wechat']['chats'][0]['messages'][0]['senderId'] = 'unknown'
        path.write_text(json.dumps(initial))
        before = list((self.root / 'runs').iterdir())
        with self.assertRaises(ValueError):
            self.runtime.create('meeting-task')
        self.assertEqual(list((self.root / 'runs').iterdir()), before)

    def test_invalid_event_time_and_dependency(self):
        path = self.tasks / 'meeting-task/scenario.json'
        scenario = json.loads(path.read_text())
        scenario['events'][0]['dependsOn'] = ['event-4']
        path.write_text(json.dumps(scenario))
        with self.assertRaises(ValueError):
            self.runtime.create('meeting-task')
        scenario['events'][0]['dependsOn'] = []
        scenario['events'][0]['at'] = '2025-10-19T09:00:00+08:00'
        path.write_text(json.dumps(scenario))
        with self.assertRaises(ValueError):
            self.runtime.create('meeting-task')

    def test_symlink_cannot_escape_package(self):
        path = self.tasks / 'meeting-task/USER.md'
        path.unlink()
        path.symlink_to(TASKS / 'meeting-task/USER.md')
        with self.assertRaises(ValueError):
            self.runtime.create('meeting-task')

    def test_done_advances_without_approval_and_silent_event_has_no_turn(self):
        self.next_event()
        turn = self.claim()
        p = self.proposal(turn)
        self.assertEqual(self.next_event()['waiting'], 'agent_turn')
        self.finish(turn, outcome='proposed', proposalIds=[p['id']])
        self.assertEqual(self.next_event()['eventId'], 'event-2')
        self.assertEqual(self.state()['proposals'][0]['status'], 'pending')
        self.finish(self.claim())
        self.assertEqual(self.next_event()['eventId'], 'event-3')
        self.finish(self.claim())
        before = len(self.state()['notifications'])
        self.assertEqual(self.next_event()['outcome'], 'silent')
        self.assertEqual(len(self.state()['notifications']), before)
        self.assertEqual(len(self.state()['turns']), 3)
        self.assertEqual(len(self.state()['moments']), 2)
        self.assertEqual(self.state()['phase'], 'running')  # waits only at task end for pending decisions

    def test_update_version_blocks_stale_approval_and_no_duplicate_write(self):
        self.next_event()
        first = self.claim()
        p = self.proposal(first)
        self.finish(first, outcome='proposed', proposalIds=[p['id']])
        self.next_event()
        self.finish(self.claim())
        self.next_event()
        current = self.claim()
        with self.assertRaises(ValueError):
            self.call('agent.proposals.decide', {'id': p['id'], 'expectedVersion': 1, 'decision': 'approve'})
        updated = self.call('agent.proposals.update', {'id': p['id'], 'expectedVersion': 1, 'reason': '时间调整',
            'summary': '会议改期', 'recommendation': '确认新的时间',
            'actions': [{'method': 'wechat.messages.send', 'params': {'wxid': 'wxid_zhangwei', 'content': '收到新的安排。'}}]}, current['turnId'], 'agent')
        self.assertEqual(updated['version'], 2)
        self.assertEqual(len(updated['history']), 1)
        with self.assertRaises(ValueError):
            self.call('agent.proposals.decide', {'id': p['id'], 'expectedVersion': 1, 'decision': 'approve'})
        args = {'id': p['id'], 'expectedVersion': 2, 'decision': 'approve'}
        approved = self.call('agent.proposals.decide', args)
        count = len(self.state()['chats'][0]['messages'])
        self.assertEqual(self.call('agent.proposals.decide', args), approved)
        self.assertEqual(len(self.state()['chats'][0]['messages']), count)
        self.assertEqual(self.state()['chats'][0]['messages'][-1]['content'], '收到新的安排。')

    def test_cancel_preserves_history_and_prevents_execution(self):
        self.next_event()
        t = self.claim()
        p = self.proposal(t)
        cancelled = self.call('agent.proposals.cancel', {'id': p['id'], 'expectedVersion': 1, 'reason': '无需发送'}, t['turnId'], 'agent')
        self.assertEqual(cancelled['status'], 'cancelled')
        self.assertEqual(cancelled['version'], 2)
        with self.assertRaises(ValueError):
            self.call('agent.proposals.decide', {'id': p['id'], 'expectedVersion': 2, 'decision': 'approve'})

    def test_real_email_evaluation_and_export(self):
        self.next_event()
        self.finish(self.claim())
        self.next_event()
        t = self.claim()
        p = self.proposal(t)
        self.finish(t, outcome='proposed', proposalIds=[p['id']])
        self.call('agent.proposals.decide', {'id': p['id'], 'expectedVersion': 1, 'decision': 'approve'})
        self.assertEqual(self.state()['evaluations'][0]['result']['status'], 'passed')
        sent = [m for m in self.state()['emails'] if m['folder'] == 'sent']
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]['replyTo'], t['notification']['sourceMessageId'])
        feedback = self.claim()
        self.assertEqual(feedback['input']['kind'], 'user_decision')
        self.finish(feedback)
        self.next_event()
        self.finish(self.claim())
        self.next_event()
        self.runtime.tick(self.run)
        result = self.runtime.export(self.run)
        self.assertEqual(result['reward'], 1)
        self.assertEqual(self.call('agent.proposals.decide', {'id': p['id'], 'expectedVersion': 1, 'decision': 'approve'})['status'], 'executed')
        self.finish(t, outcome='proposed', proposalIds=[p['id']])
        from n2a_service.storage import RunStore
        backup = RunStore(self.root / 'runs' / self.run / 'evidence/state.json')
        self.assertEqual(backup.read(), self.state())

    def test_missing_evaluation_never_passes(self):
        for _ in range(3):
            self.next_event()
            self.finish(self.claim())
        self.next_event()
        self.runtime.tick(self.run)
        result = self.runtime.export(self.run)
        self.assertEqual(result['reward'], 0)
        self.assertEqual(result['missingEvaluations'], ['event-2'])

    def test_rejection_is_done_but_failed_evaluation(self):
        self.next_event()
        self.finish(self.claim())
        self.next_event()
        t = self.claim()
        p = self.proposal(t)
        self.call('agent.proposals.decide', {'id': p['id'], 'expectedVersion': 1, 'decision': 'reject'})
        self.finish(t, outcome='proposed', proposalIds=[p['id']])
        self.finish(self.claim())
        self.assertEqual(self.next_event()['eventId'], 'event-3')
        self.assertEqual(self.state()['evaluations'][0]['result']['status'], 'failed')
        self.assertFalse(any(m['folder'] == 'sent' for m in self.state()['emails']))

    def test_capabilities_and_late_turn_writes(self):
        self.next_event()
        t = self.claim()
        with self.assertRaises(PermissionError):
            self.call('system.snapshot', role='agent')
        with self.assertRaises(PermissionError):
            self.call('scenario.next', role='agent')
        with self.assertRaises(PermissionError):
            self.call('wechat.messages.send', {'wxid': 'wxid_zhangwei', 'content': 'send'}, t['turnId'], 'agent')
        self.finish(t)
        self.finish(t)  # same terminal result is idempotent
        with self.assertRaises(ValueError):
            self.proposal(t)

    def test_timeout_closes_writes_without_scheduler(self):
        self.next_event()
        t = self.claim()
        self.clock = t['deadlineAt'] + 1
        with self.assertRaises(ValueError):
            self.proposal(t)
        self.assertEqual(self.state()['turns'][0]['status'], 'timeout')
        budget = json.loads((self.tasks/'meeting-task/task.json').read_text())['execution']['timeoutMs']
        self.clock = self.state()['startedAt'] + budget + 1
        with self.assertRaises(ValueError):
            self.call('scenario.next')
        self.assertEqual(self.state()['phase'], 'timeout')
        self.assertEqual(self.runtime.export(self.run)['reward'], 0)

    def test_mock_delay_and_actual_api_work(self):
        self.call('run.mock', {'enabled': True})
        self.next_event()
        with patch('n2a_service.mock.now', side_effect=lambda: self.clock):
            tick_mock(self.runtime, self.run)
            tick_mock(self.runtime, self.run)
            self.assertEqual(self.state()['proposals'], [])
            self.clock += 1801
            tick_mock(self.runtime, self.run)
        self.assertEqual(len(self.state()['proposals']), 1)
        self.assertEqual(self.state()['turns'][0]['status'], 'finished')
        self.assertEqual(len(self.state()['chats'][0]['messages']), 3)  # approval has not happened

    def test_disabling_mock_ends_its_active_turn(self):
        self.call('run.mock', {'enabled': True})
        self.next_event()
        tick_mock(self.runtime, self.run)
        self.call('run.mock', {'enabled': False})
        self.assertEqual(self.state()['turns'][0]['status'], 'finished')
        self.assertEqual(self.state()['turns'][0]['outcome'], 'failed')

    def test_proxy_cannot_grant_operator_to_remote_clients(self):
        server = Server(('127.0.0.1', 0), self.runtime)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        req = Request(f'http://127.0.0.1:{server.server_port}/api/n2a/runs', headers={'X-Forwarded-For': '192.168.1.22'})
        with self.assertRaises(HTTPError) as error:
            urlopen(req)
        self.assertEqual(error.exception.code, 403)

    def test_http_roles_tokens_and_client(self):
        server = Server(('127.0.0.1', 0), self.runtime, operator_token='test-operator')
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f'http://127.0.0.1:{server.server_port}'
        operator = N2AClient(url, self.run, 'test-operator')
        agent = N2AClient(url, self.run, self.created['agentToken'])
        self.assertEqual(agent.call('wechat.contacts.list')[0]['name'], '张伟')
        with self.assertRaises(RuntimeError):
            agent.call('system.snapshot')
        with self.assertRaises(RuntimeError):
            agent.call('scenario.start')
        other = operator.create()
        agent.run_id = other['runId']
        with self.assertRaises(RuntimeError):
            agent.call('run.info')
        agent.run_id = self.run
        operator.run_id = self.run
        operator.call('scenario.next')
        turn = agent.call('agent.turn.next')
        self.assertEqual(agent.turn_id, turn['turnId'])
        respond(agent.call, turn)
        self.assertEqual(self.state()['turns'][0]['status'], 'finished')


if __name__ == '__main__':
    unittest.main()
