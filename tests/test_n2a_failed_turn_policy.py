"""`execution.continueAfterFailedTurn`: which runs go on after a failed Assistant turn."""
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from n2a_service.runtime import Runtime

TASKS = Path(__file__).parent / 'fixtures'
UNSET = object()


class FailedTurnPolicyTests(unittest.TestCase):
    def start(self, graded, flag=UNSET):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        package = root / 'tasks' / 'meeting-task'
        shutil.copytree(TASKS / 'meeting-task', package)
        task = json.loads((package / 'task.json').read_text())
        if not graded:
            task.pop('evaluation', None)
        if flag is not UNSET:
            task['execution']['continueAfterFailedTurn'] = flag
        (package / 'task.json').write_text(json.dumps(task, ensure_ascii=False))
        self.runtime = Runtime(root / 'runs', root / 'tasks')
        self.clock = 1000000
        patcher = patch('n2a_service.runtime.now', side_effect=lambda: self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.run = self.runtime.create('meeting-task', start_mode='manual')['runId']

    def call(self, method, params=None, turn=None, role='operator'):
        return self.runtime.call(self.run, method, params, role, turn)

    def claimed_flag(self, graded, flag=UNSET):
        self.start(graded, flag)
        self.clock += 4000
        self.call('scenario.next')
        return self.call('agent.turn.next', {'requestId': 'claim-1'}, role='agent')['continueAfterFailedTurn']

    def test_existing_graded_and_ungraded_tasks_keep_strict_default(self):
        self.assertIs(self.claimed_flag(graded=False), False)
        self.assertIs(self.claimed_flag(graded=True), False)

    def test_only_the_new_demo_explicitly_enables_the_new_policies(self):
        for path in TASKS.glob('*/task.json'):
            task = json.loads(path.read_text())
            expected = path.parent.name == 'demo-wang-meeting'
            with self.subTest(task=path.parent.name):
                self.assertIs(Runtime.merge_enabled({'task': task}), expected)
                self.assertIs(Runtime.continue_after_failed_turn({'task': task}), expected)

    def test_explicit_flag_wins(self):
        self.assertIs(self.claimed_flag(graded=True, flag=True), True)
        self.assertIs(self.claimed_flag(graded=False, flag=False), False)

    def test_recovered_claim_carries_the_same_decision(self):
        self.start(graded=False, flag=True)
        self.clock += 4000
        self.call('scenario.next')
        self.call('agent.turn.next', {'requestId': 'claim-1'}, role='agent')
        recovered = self.call('agent.turn.recover', {'requestId': 'claim-1'}, role='agent')
        self.assertIs(recovered['continueAfterFailedTurn'], True)

    def test_failed_turn_is_recorded_and_the_next_input_can_be_claimed(self):
        self.start(graded=False, flag=True)
        self.clock += 4000
        self.call('scenario.next')
        first = self.call('agent.turn.next', {}, role='agent')
        self.call('agent.turn.finish', {'outcome': 'failed', 'summary': 'Model provider HTTP 502; bounded retry budget exhausted.',
                                        'runtime': {'status': 'failed', 'source': 'test'}}, first['turnId'], 'agent')
        state = self.runtime.store(self.run).read()
        self.assertEqual(state['phase'], 'running')
        self.assertEqual(next(t for t in state['turns'] if t['id'] == first['turnId'])['outcome'], 'failed')
        self.clock += 4000
        self.call('scenario.next')
        second = self.call('agent.turn.next', {}, role='agent')
        self.assertNotEqual(second['turnId'], first['turnId'])


if __name__ == '__main__':
    unittest.main()
