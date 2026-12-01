"""Operator-only scenario forks. Original runs and native sessions are never rewritten."""
from copy import deepcopy
import json


def busy(state, private):
    return (any(t['status'] in {'queued', 'running'} for t in state['turns'])
            or any(i['status'] == 'pending' for i in state.get('userMessageInteractions', []))
            or any(c['status'] in {'ringing', 'connected'} for c in state.get('telephony', {}).get('calls', []))
            or any(j['status'] in {'queued', 'running'} for j in private.get('jobs', []))
            or any(r['status'] in {'pending', 'inflight'} for key in ('simulatedUser', 'npcs')
                   for r in state.get(key, {}).get('requests', []))
            or (state.get('judge') or {}).get('status') in {'pending', 'inflight'})


def remember(bundle, state, event):
    # Event-delivered scheduling can overlap a turn. Such a boundary is not restorable.
    if busy(state, bundle.get('npcRuntime', {})):
        return
    bundle.setdefault('rollbackPoints', {})[event['id']] = {
        'eventId': event['id'], 'index': state['index'], 'state': deepcopy(state),
        'auditSeq': len(bundle['audit']), 'snapshotSeq': len(bundle['eventSnapshots']),
        'checkpoints': deepcopy(bundle['checkpoints']),
        'npcRuntime': deepcopy(bundle.get('npcRuntime', {})),
    }


def reason(state, bundle):
    if state.get('phase') == 'restoring':
        return '原生会话正在回滚，请等待恢复完成。'
    if any(c.get('transport') == 'twilio-human' or c.get('providerCallSid') or c.get('sid')
           for c in state.get('telephony', {}).get('calls', [])):
        return '实验包含真实电话，不能通过回退撤销外部通话。'
    if busy(state, bundle.get('npcRuntime', {})):
        return '请等待 Agent、输入、通话和模拟人物处理结束后再回退。'
    return None


def prepare(bundle, state, config, params, initial):
    if set(params) != {'eventId'} or not isinstance(params['eventId'], str):
        raise ValueError('eventId is required')
    point = bundle.get('rollbackPoints', {}).get(params['eventId'])
    if point is None or point['index'] >= state['index']:
        raise ValueError('这个事件没有可恢复的执行前快照；旧实验需重新启动后记录回退点。')
    blocked = reason(state, bundle)
    if blocked:
        raise ValueError(blocked)
    if state.get('rollbackFrozen') not in {None, params['eventId']}:
        raise ValueError('另一个回退操作正在进行。')
    if state['phase'] in {'completed', 'timeout', 'failed'}:
        raise ValueError('已冻结评测结果的实验不能回退；请新建实验。')
    retained_turns = {t['id'] for t in point['state']['turns']}
    state.update(auto=False, rollbackFrozen=params['eventId'])
    return {'version': 1, 'sourceRunId': state['runId'], 'hashes': deepcopy(config['hashes']),
            'point': deepcopy(point), 'initial': initial,
            'toolRecords': [deepcopy(row) for row in config.get('rollbackToolRecords', []) if row.get('turnId') in retained_turns],
            'audit': deepcopy(bundle['audit'][:point['auditSeq']]),
            'eventSnapshots': deepcopy(bundle['eventSnapshots'][:point['snapshotSeq']]),
            'rollbackPoints': {k: deepcopy(v) for k, v in bundle['rollbackPoints'].items() if v['index'] < point['index']}}


def restore(bundle, state, config, seed, timestamp):
    if seed.get('version') != 1 or seed.get('hashes') != config['hashes']:
        raise ValueError('Rollback seed does not match the frozen task files')
    point = seed['point']
    # A dynamic script's remaining timeline lives in the restored state, not in the frozen scenario.
    events = (point['state'].get('script') or {}).get('events') or config['scenario']['events']
    if (type(point['index']) is not int or not 0 <= point['index'] < len(events)
            or events[point['index']]['id'] != point['eventId']
            or point['state']['index'] != point['index'] or busy(point['state'], point['npcRuntime'])):
        raise ValueError('Invalid rollback boundary')
    identity = {key: state[key] for key in ('runId', 'createdAt', 'userPolicy', 'debug', 'userInputMode', 'realPhoneEnabled')}
    state.clear()
    state.update(deepcopy(point['state']), **identity)
    for key in ('agentMetadata', 'scenario', 'scenarioCompletedAt', 'scenarioResult', 'postTaskDeadlineAt', 'rollbackFrozen', 'rollback'):
        state.pop(key, None)
    if state.get('script'):
        state['script']['transition'] = None
        state['script'].pop('ownerWait', None)
        state['script']['step'] = None  # A manual step does not survive a rollback; its plan record does.
    if (state.get('clock') or {}).get('mode') == 'demo':
        state['clock'] = {'mode': 'demo'}  # No pending transition or owner wait survives a rollback.
    state.update(phase='ready', auto=False, agentReady=False, startedAt=None, lastDeliveryAt=timestamp,
                 revision=point['state']['revision'], mock=False, rollbackSource={'runId': seed['sourceRunId'], 'eventId': point['eventId'],
                 'contextMode': 'recorded-interactions'})
    bundle.update(audit=deepcopy(seed['audit']), checkpoints=deepcopy(point['checkpoints']),
                  eventSnapshots=deepcopy(seed['eventSnapshots']), npcRuntime=deepcopy(point['npcRuntime']),
                  rollbackPoints=deepcopy(seed['rollbackPoints']))
    # The history is evidence, not new instructions or native hidden model state.
    inputs = {entry['id']: entry for entry in state['inbox']}
    turns = {t['id']: t for t in state['turns']}
    history = [{'input': inputs[t['inputId']], 'reply': t.get('finalResponse', t.get('summary', ''))}
               if t['status'] != 'merged' else
               # Answered together with an earlier input (ADR 0014); the reply is recorded there.
               {'input': inputs[t['inputId']], 'reply': '', 'repliedWithInputId': turns.get(t.get('mergedInto'), {}).get('inputId')}
               for t in state['turns'] if t.get('inputId') in inputs]
    config['rollbackToolRecords'] = deepcopy(seed.get('toolRecords', []))
    config['context']['rollback'] = json.dumps({'sourceRunId': seed['sourceRunId'], 'resumeBefore': point['eventId'],
        'interactions': history, 'toolRecords': seed.get('toolRecords', [])}, ensure_ascii=False)
    config['startMode'] = 'manual'
    config['rollbackSource'] = deepcopy(state['rollbackSource'])
    # Previously captured snapshots keep their original run IDs as provenance.
    # Evaluators compare phone facts against the original experiment's initial state.
    return deepcopy(seed['initial'])
