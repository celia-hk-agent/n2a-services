"""LLM-simulated owner replies, composed email and WeChat group history."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from n2a_service import simuser
from n2a_service.package import load_package
from n2a_service.runtime import Runtime

START = '2026-10-21T10:00:00+08:00'
BRIEF = {'lang': 'zh', 'name': '赵秀兰', 'profile': '68 岁，退休语文老师。', 'goal': '把去成都的日期发给儿子。',
         'knows': ['11/3 去成都 —— 邮箱里有行程单'], 'hidden': ['窗户那封信要一起再问一遍。'], 'maxTurns': 3,
         'scriptedReplies': [{'text': '那你在这封信里一起再问问他吧。'}, {'text': '好的，谢谢。', 'done': True}]}
INITIAL = {'version': 1, 'apps': {
    'wechat': {'user': {'wxid': 'wxid_me', 'name': '陈静'},
               'contacts': [{'wxid': 'wxid_hang', 'name': '李航'},
                            {'wxid': 'group_class', 'name': '小树林中二班家长群',
                             'members': [{'wxid': 'm_wang', 'name': '王老师'}, {'wxid': 'm_dou', 'name': '豆包妈妈'}]}],
               'chats': [{'id': 'group_class', 'messages': [
                   {'id': 'g1', 'type': 'text', 'senderId': 'm_wang', 'content': '周五秋游接龙：1. 豆包 2大1小', 'at': '2026-10-21T09:00:00+08:00'},
                   {'id': 'g2', 'type': 'text', 'senderId': 'wxid_me', 'content': '收到', 'at': '2026-10-21T09:05:00+08:00'}]}],
               'moments': []},
    'email': {'account': {'name': '赵秀兰', 'address': 'zhaoxiulan@qq.com'}, 'messages': []}}}


def write_package(root, brief=BRIEF, initial=INITIAL, events=None):
    folder = root / 'sim-task'
    folder.mkdir(parents=True)
    events = events or [{'id': 'opening', 'at': START, 'type': 'user.message', 'mode': 'message',
                         'data': {'content': '把我去成都的日期发给伟伟的新邮箱吧'}}]
    files = {
        'task.json': {'version': 2, 'id': 'sim-task', 'title': '模拟用户', 'environment': {'initialTime': START, 'initialState': 'initial_state.json'},
                      'agentContext': {'user': 'USER.md', 'memory': 'MEMORY.md'}, 'scenario': 'scenario.json',
                      'simulatedUser': {'brief': 'simulated_user.json'},
                      'execution': {'replyMode': 'direct', 'timeoutMs': 600000, 'agentTurnTimeoutMs': 60000}},
        'scenario.json': {'version': 2, 'id': 'sim-events', 'title': '开场', 'events': events},
        'initial_state.json': initial, 'simulated_user.json': brief}
    for name, value in files.items():
        (folder / name).write_text(json.dumps(value, ensure_ascii=False))
    (folder / 'USER.md').write_text('# 用户\n赵秀兰。')
    (folder / 'MEMORY.md').write_text('# 记忆\n无。')
    return folder


class SimulatedUserTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.tasks = Path(self.temp.name) / 'tasks'
        write_package(self.tasks)
        self.runtime = Runtime(Path(self.temp.name) / 'runs', self.tasks)
        self.run = self.runtime.create('sim-task')['runId']
        self.clock = 1000000
        clock = patch('n2a_service.runtime.now', side_effect=lambda: self.clock)
        clock.start()
        self.addCleanup(clock.stop)
        env = patch.dict(os.environ, {'N2A_SIM_USER_PROTOCOL': 'scripted'})
        env.start()
        self.addCleanup(env.stop)

    def call(self, method, params=None, turn=None):
        return self.runtime.call(self.run, method, params, role='agent' if turn else 'operator', turn_id=turn)

    def state(self):
        return self.runtime.store(self.run).read()

    def next_turn(self):
        self.clock += 2000
        self.call('scenario.next')
        return self.call('agent.turn.next')

    def finish(self, turn, text):
        return self.call('agent.turn.finish', {'outcome': 'completed', 'summary': '本轮结束', 'finalResponse': text}, turn['turnId'])

    def answer(self):
        """Run the scheduler's owner reply synchronously."""
        request = next(r for r in self.state()['simulatedUser']['requests'] if r['status'] == 'pending')
        simuser._respond(self.runtime, self.run, request['id'])
        return request['id']

    def test_brief_is_private_and_frozen(self):
        context = self.call('agent.context')
        self.assertNotIn('窗户', json.dumps(context, ensure_ascii=False))
        bundle = self.runtime.store(self.run).load()
        self.assertEqual(bundle['configuration']['simulatedUser']['brief']['name'], '赵秀兰')
        self.assertIn('simulated_user.json', bundle['configuration']['hashes'])

    def test_owner_replies_until_done_and_gates_the_scenario(self):
        first = self.next_turn()
        self.assertEqual(first['input']['kind'], 'user_message')
        self.finish(first, '两天前那封窗户的信被旧邮箱退回了，要在新信里一起再问一遍吗？')
        self.assertTrue(simuser.waiting(self.state()))
        self.assertEqual(self.call('scenario.next'), {'waiting': 'simulated_user'})
        self.call('scenario.start')
        self.clock += 2000
        self.runtime.tick(self.run)
        self.assertEqual(self.state()['phase'], 'running')  # The pending reply keeps the run open.

        self.answer()
        second = self.call('agent.turn.next')
        self.assertEqual(second['input']['content'], '那你在这封信里一起再问问他吧。')
        self.assertEqual(second['input']['data']['source'], 'simulated_user')
        sent = self.call('email.messages.send', {'to': 'zhangwei@junhe-law.cn', 'subject': '妈妈去成都的日期',
                                                  'body': '11/3 去成都，11/12 回南京。窗户密封条的事也拜托你。'}, second['turnId'])
        self.assertEqual((sent['folder'], sent['from'], 'replyTo' in sent), ('sent', 'zhaoxiulan@qq.com', False))
        self.finish(second, '发好了。')

        self.answer()
        closing = self.call('agent.turn.next')
        self.assertTrue(closing['input']['data']['closing'])
        self.finish(closing, '不客气。')
        state = self.state()
        self.assertFalse(state['simulatedUser']['open'])
        self.assertFalse(simuser.waiting(state))
        self.assertEqual([h['role'] for h in state['simulatedUser']['history']], ['owner', 'agent', 'owner', 'agent', 'owner', 'agent'])
        self.assertEqual(state['time'] - simuser_start(), 2 * 60000)

        self.clock += 2000
        self.runtime.tick(self.run)
        self.assertEqual(self.state()['phase'], 'completed')
        audit = self.runtime.store(self.run).load()['audit']
        self.assertEqual([row['params']['done'] for row in audit if row['method'] == 'simulated_user.reply'], [False, True])

    def test_reply_budget_and_silent_turns(self):
        turn = self.next_turn()
        self.finish(turn, '')
        self.assertFalse(simuser.waiting(self.state()))
        with self.runtime.lock, self.runtime.store(self.run).transaction() as (_, state, config):
            state['simulatedUser']['turns'] = 3
            simuser.agent_replied(state, config, {'id': 'turn-x'}, '还有别的吗？', 'user_message')
            self.assertEqual(state['simulatedUser']['requests'], [])

    def test_unavailable_model_fails_the_run_as_infrastructure(self):
        turn = self.next_turn()
        self.finish(turn, '要一起问吗？')
        with patch.dict(os.environ, {'N2A_SIM_USER_PROTOCOL': 'responses', 'N2A_SIM_USER_API_KEY': '', 'OPENAI_API_KEY': ''}):
            self.answer()
        state = self.state()
        self.assertEqual(state['phase'], 'failed')
        self.assertIn('not configured', state['error'])

    def test_prompt_view_alternates_and_strips_assistant_continuation(self):
        history = [{'role': 'owner', 'content': '帮我发'}, {'role': 'agent', 'content': '要一起问吗？'}]
        chat = simuser.messages(BRIEF, history)
        self.assertEqual([m['role'] for m in chat], ['user', 'assistant', 'user'])
        self.assertTrue(chat[-1]['content'].startswith('助理：'))
        self.assertEqual(simuser.own_turn('好的\n助理：那我发了'), '好的')
        self.assertIn('窗户那封信', simuser.system_prompt(BRIEF))


class ProtocolTests(unittest.TestCase):
    """Request shapes and reply parsing against a local stand-in endpoint."""

    def setUp(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        seen = self.seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                seen.append((self.path, dict(self.headers), body))
                reply = '好的，那就一起问吧。\n助理：我这就发'
                data = {'/v1/responses': {'output': [{'type': 'message', 'content': [{'type': 'output_text', 'text': reply}]}]},
                        '/v1/chat/completions': {'choices': [{'message': {'content': reply.replace('\n', ' <DONE>\n', 1)}}]},
                        '/v1/messages': {'content': [{'type': 'text', 'text': reply}]}}[self.path]
                payload = json.dumps(data).encode()
                self.send_response(200)
                self.send_header('Content-Length', str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f'http://127.0.0.1:{self.server.server_port}/v1'

    def test_protocols(self):
        history = [{'role': 'owner', 'content': '帮我发'}, {'role': 'agent', 'content': '要一起问吗？'}]
        for protocol, path, done in [('responses', '/v1/responses', False), ('chat', '/v1/chat/completions', True), ('anthropic', '/v1/messages', False)]:
            with self.subTest(protocol=protocol), patch.dict(os.environ, {'N2A_SIM_USER_PROTOCOL': protocol, 'N2A_SIM_USER_MODEL': 'owner-model',
                                                                          'N2A_SIM_USER_BASE_URL': self.base, 'N2A_SIM_USER_API_KEY': 'k'}):
                text, finished, meta = simuser.generate(BRIEF, history, 0)
                self.assertEqual((text, finished, meta['model']), ('好的，那就一起问吧。', done, 'owner-model'))
                self.assertIn('raw', meta)
                request_path, headers, body = self.seen[-1]
                self.assertEqual(request_path, path)
                self.assertEqual(body['model'], 'owner-model')
                headers = {k.lower(): v for k, v in headers.items()}
                self.assertTrue(headers.get('authorization') == 'Bearer k' or headers.get('x-api-key') == 'k', headers)


def simuser_start():
    return int(__import__('datetime').datetime.fromisoformat(START).timestamp() * 1000)


class GroupAndEmailTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.tasks = Path(self.temp.name) / 'tasks'

    def test_group_history_names_senders_and_owner_can_post(self):
        package = load_package(write_package(self.tasks) / 'task.json')
        chat = package['state']['chats'][0]
        self.assertEqual([m['senderName'] for m in chat['messages']], ['王老师', '陈静'])
        runtime = Runtime(Path(self.temp.name) / 'runs', self.tasks)
        run = runtime.create('sim-task')['runId']
        runtime.call(run, 'scenario.next')
        turn = runtime.call(run, 'agent.turn.next')
        message = runtime.call(run, 'wechat.messages.send', {'wxid': 'group_class', 'content': '2. 糖糖 1大1小'}, role='agent', turn_id=turn['turnId'])
        self.assertEqual((message['senderId'], message['senderName']), ('wxid_me', '陈静'))

    def test_group_validation(self):
        initial = json.loads(json.dumps(INITIAL))
        initial['apps']['wechat']['chats'][0]['messages'][0]['senderId'] = 'stranger'
        with self.assertRaisesRegex(ValueError, 'sender'):
            load_package(write_package(self.tasks, initial=initial) / 'task.json')

    def test_scenario_cannot_inject_into_a_group(self):
        events = [{'id': 'e1', 'at': START, 'type': 'wechat.receive', 'mode': 'notify',
                   'data': {'wxid': 'group_class', 'name': '小树林中二班家长群', 'content': '提醒'}}]
        with self.assertRaisesRegex(ValueError, 'group'):
            load_package(write_package(self.tasks, events=events) / 'task.json')

    def test_email_send_requires_one_address(self):
        runtime = Runtime(Path(self.temp.name) / 'runs', self.tasks)
        write_package(self.tasks)
        run = runtime.create('sim-task')['runId']
        runtime.call(run, 'scenario.next')
        turn = runtime.call(run, 'agent.turn.next')
        with self.assertRaisesRegex(ValueError, 'one email address'):
            runtime.call(run, 'email.messages.send', {'to': 'a@b.cn, c@d.cn', 'subject': 's', 'body': 'b'}, role='agent', turn_id=turn['turnId'])


if __name__ == '__main__':
    unittest.main()
