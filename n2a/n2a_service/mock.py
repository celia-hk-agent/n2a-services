"""Deterministic API-only test Agent. No model calls and no hidden scenario reads."""
import time


def now():
    return int(time.time() * 1000)


def respond(call, turn):
    # A merged turn carries several notifications (ADR 0014); each is handled, then the turn finishes once.
    notices = [i.get('notification') for i in turn['inputs']] if turn.get('inputs') else [turn.get('notification')]
    notices = [n for n in notices if n]
    if not notices:
        call('agent.turn.finish', {'outcome': 'no_action', 'summary': 'Mock 已收到用户消息或决定。'})
        return
    ids = []
    for notice in notices:
        proposal_id = propose(call, notice)
        if proposal_id and proposal_id not in ids:
            ids.append(proposal_id)
    call('agent.turn.finish', {'outcome': 'proposed' if ids else 'no_action',
                             'summary': '建议已提交，等待用户确认。' if ids else '无需操作。', 'proposalIds': ids})


def propose(call, notice):
    proposals = call('agent.proposals.list')
    if notice['appId'] == 'email':
        mail = call('email.messages.get', {'id': notice['sourceMessageId']})
        return call('agent.proposals.submit', {
            'notificationId': notice['id'], 'summary': f"收到{mail['fromName']}的邮件：{mail['subject']}",
            'recommendation': '建议回复确认已收到资料。',
            'actions': [{'method': 'email.messages.reply', 'params': {'id': mail['id'], 'body': '资料已收到，谢谢。'}}],
        })['id']
    if notice.get('wxid'):
        # Read actual chat data, as an external Agent would.
        call('wechat.messages.list', {'wxid': notice['wxid']})
        prior = next((p for p in proposals if p['status'] == 'pending' and any(
            a['method'] == 'wechat.messages.send' and a['params']['wxid'] == notice['wxid'] for a in p['actions'])), None)
        content = '收到最新安排，我确认日程后回复是否参加。' if prior else '收到，我确认日程后回复是否参加。'
        params = {'summary': f"{notice['title']}：{notice['body']}",
                  'recommendation': '建议先确认收到，核对日程后再确认能否参加。',
                  'actions': [{'method': 'wechat.messages.send', 'params': {'wxid': notice['wxid'], 'content': content}}]}
        if prior:
            params.update(id=prior['id'], expectedVersion=prior['version'], reason='收到同一联系人的新消息，更新待确认建议。')
            return call('agent.proposals.update', params)['id']
        params['notificationId'] = notice['id']
        return call('agent.proposals.submit', params)['id']
    return None


def tick_mock(runtime, run_id):
    state = runtime.store(run_id).observe()['state']
    if not state['mock'] or state['phase'] not in {'running', 'playground'}:
        return
    active = next((t for t in state['turns'] if t['status'] == 'running'), None)
    if active is None:
        runtime.call(run_id, 'agent.turn.next', role='mock')
        return
    if active.get('worker') != 'mock' or now() - active['startedAt'] < state['mockDelayMs']:
        return
    members = [active, *(t for t in state['turns'] if t['id'] in set(active.get('mergedTurnIds') or []))]
    notices = [next((n for n in state['notifications'] if n['id'] == m.get('notificationId')), None) for m in members]
    turn = {'turnId': active['id'], 'notification': notices[0], 'inputs': [{'notification': n} for n in notices]}
    def call(method, params=None):
        return runtime.call(run_id, method, params, role='mock', turn_id=active['id'])
    respond(call, turn)
