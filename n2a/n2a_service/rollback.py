"""Event-boundary restore coordinated with a fenced, idle native Agent session."""
from copy import deepcopy
import uuid
from . import phone_clock

METHODS = {'agent.runtime.checkpoint', 'agent.runtime.command', 'agent.runtime.restored',
           'agent.runtime.restore_failed', 'operator.rollback'}


def busy(bundle):
    state = bundle['state']
    if any(t['status'] in {'running', 'queued'} for t in state.get('turns', [])):
        return True
    if any(c.get('status') in {'ringing', 'connected', 'preparing', 'connecting', 'in-progress', 'ending'} for c in state.get('telephony', {}).get('calls', [])):
        return True
    if any(i.get('status') == 'pending' for i in state.get('userMessageInteractions', [])):
        return True
    def inflight(value):
        if isinstance(value, dict):
            return value.get('status') in {'inflight', 'running', 'generating'} or any(inflight(v) for v in value.values())
        return isinstance(value, list) and any(inflight(v) for v in value)
    return any(inflight(state.get(k)) for k in ('simulatedUser', 'npcs', 'judge', 'userMessageInteractions')) or inflight(bundle.get('npcRuntime'))


def boundary(state):
    return next((t['id'] for t in reversed(state.get('turns', [])) if t['status'] == 'finished'), 'initial')


# Histories that only grow. A restore point records how far they reached (plus the last entry's id)
# instead of a copy: copies made at every point hold the whole earlier history, so the run file grew
# with the square of the run length (38 MB, about 2 s per commit, after 21 points on 2026-11-20).
HISTORY = {'audit': 'revision', 'eventSnapshots': 'seq', 'scriptPlans': 'planId'}
GONE = "This checkpoint's history is no longer in the run"


def version(value):
    """Checkpoints and fork points are written once per key; this tells a rewrite of the key apart."""
    if not isinstance(value, dict):
        return None
    return value.get('auditSeq', value.get('revision', (value.get('after') or {}).get('revision')))


def capture(bundle, seq, captured_at):
    # Do not recursively nest historical restore points/archives. RunStore deduplicates
    # the immutable app-state parts just like its existing event snapshots.
    saved = {}
    for key, value in bundle.items():
        if key in {'restorePoints', 'restoreCommand'}:
            continue
        if key in HISTORY and isinstance(value, list):
            saved[key] = {'$history': len(value), 'last': value[-1].get(HISTORY[key]) if value else None}
            if key == 'scriptPlans':  # A plan's entry changes until it has an outcome: keep open ones as they are now.
                saved[key]['open'] = {str(i): deepcopy(v) for i, v in enumerate(value) if v.get('outcome') is None}
        elif key in {'checkpoints', 'rollbackPoints'} and isinstance(value, dict):
            saved[key] = {'$keys': {k: version(v) for k, v in value.items()},
                          'copies': {k: deepcopy(v) for k, v in value.items() if version(v) is None}}
        else:
            saved[key] = deepcopy(value)
    bundle.setdefault('restorePoints', {})[str(seq)] = {
        'capturedAt': captured_at, 'boundary': boundary(saved['state']),
        'idle': not busy(saved), 'bundle': saved}


def materialize(bundle, saved):
    """The bundle a restore point stands for. Points saved before 2026-11-20 hold full copies."""
    restored = {}
    for key, value in saved.items():
        if isinstance(value, dict) and '$history' in value:
            current, size = bundle.get(key, []), value['$history']
            if len(current) < size or (size and current[size - 1].get(HISTORY[key]) != value['last']):
                raise ValueError(GONE)
            restored[key] = [deepcopy(value.get('open', {}).get(str(i), item)) for i, item in enumerate(current[:size])]
        elif isinstance(value, dict) and '$keys' in value:
            current, copies = bundle.get(key, {}), value['copies']
            if any(k not in copies and (k not in current or version(current[k]) != v) for k, v in value['$keys'].items()):
                raise ValueError(GONE)
            restored[key] = {k: deepcopy(copies[k] if k in copies else current[k]) for k in value['$keys']}
        else:
            restored[key] = deepcopy(value)
    return restored


def directory(bundle, row):
    point = bundle.get('restorePoints', {}).get(str(row['seq']))
    native = bundle.get('nativeCheckpoints', {}).get(point['boundary']) if point else None
    return {**row, 'restorable': bool(point and point['idle'] and native and native.get('engine') == 'hermes')}


def rebase(value, delta):
    """Pause wall-clock budgets, keeping simulated timestamps and history intact."""
    wall = {'startedAt', 'deadlineAt', 'postTaskDeadlineAt', 'scenarioCompletedAt',
            'lastDeliveryAt', 'leaseAt'}
    if isinstance(value, dict):
        for key, item in value.items():
            if key in wall and isinstance(item, (int, float)) and item:
                # NPC worker leases/due times are seconds; runtime clocks are ms.
                value[key] = item + (delta / 1000 if key == 'leaseAt' else delta)
            else:
                rebase(item, delta)
    elif isinstance(value, list):
        for item in value:
            rebase(item, delta)


def handle(runtime, bundle, method, params, role, now):
    state = bundle['state']
    if method == 'operator.rollback':
        if role != 'operator':
            raise PermissionError('Rollback is operator-only')
        seq = params.get('seq')
        if type(seq) is not int or set(params) != {'seq'}:
            raise ValueError('Rollback requires a snapshot seq')
        pending = bundle.get('restoreCommand')
        if pending and state['phase'] == 'restoring':
            if pending['seq'] == seq and pending['status'] == 'failed':
                pending.update(status='queued', error=None)
                state['rollback'] = {k: v for k, v in pending.items() if k not in {'native', 'keepTurnIds', 'keepEventIds'}}
                runtime.audit(bundle, state, 'operator.rollback.retry', {'id': pending['id'], 'seq': seq}, role)
                return deepcopy(state['rollback'])
            raise ValueError('A rollback is already pending')
        if state['phase'] not in {'ready', 'running', 'playground'}:
            raise ValueError('Rollback requires a live experiment')
        point = bundle.get('restorePoints', {}).get(str(seq))
        native = bundle.get('nativeCheckpoints', {}).get(point['boundary']) if point else None
        if not point or not point['idle'] or not native or native.get('engine') != 'hermes':
            raise ValueError('This checkpoint has no restorable idle Hermes session')
        if busy(bundle):
            raise ValueError('Wait for the current Agent and background operations to finish before rollback')
        materialize(bundle, point['bundle'])  # Refuse before fencing the run, not after the native restore.
        calls = state.get('telephony', {}).get('calls', [])
        prior = point['bundle']['state'].get('telephony', {}).get('calls', [])
        if state.get('realPhoneEnabled') and calls != prior:
            raise ValueError('Real calls occurred after this checkpoint and cannot be rolled back; start a new experiment')
        command = {'id': 'rollback-' + uuid.uuid4().hex, 'seq': seq, 'status': 'queued',
                   'native': deepcopy(native), 'requestedAt': now,
                   'keepTurnIds': [t['id'] for t in point['bundle']['state'].get('turns', [])],
                   'keepEventIds': [t['eventId'] for t in point['bundle']['state'].get('turns', [])]}
        # Keep a durable copy before either authority changes. A crash/failure
        # leaves the run fenced in restoring rather than silently continuing.
        from .storage import write_json
        archive = runtime.root / state['runId'] / 'rollback-history'
        archive.mkdir(exist_ok=True)
        write_json(archive / (command['id'] + '.json'), bundle)
        bundle['restoreCommand'] = command
        state.update(phase='restoring', auto=False, rollback={k: v for k, v in command.items() if k not in {'native', 'keepTurnIds', 'keepEventIds'}})
        runtime.audit(bundle, state, 'operator.rollback.request', {'id': command['id'], 'seq': seq}, role)
        return deepcopy(state['rollback'])

    if role != 'agent':
        raise PermissionError('Native runtime coordination requires the Agent runtime token')
    if method == 'agent.runtime.checkpoint':
        native = params.get('native')
        if any(t['status'] == 'running' for t in state.get('turns', [])):
            raise ValueError('Native checkpoint requires an idle event boundary')
        if not isinstance(native, dict) or native.get('engine') != 'hermes' or not isinstance(native.get('session_id'), str) or not isinstance(native.get('message_ids'), list) or any(type(x) is not int for x in native['message_ids']):
            raise ValueError('Invalid native checkpoint')
        bundle.setdefault('nativeCheckpoints', {})[boundary(state)] = deepcopy(native)
        return {'saved': True}
    command = bundle.get('restoreCommand')
    if method == 'agent.runtime.command':
        return deepcopy(command) if command and state['phase'] == 'restoring' and command['status'] == 'queued' else None
    if not command or params.get('id') != command['id'] or state['phase'] != 'restoring':
        raise ValueError('Stale rollback command')
    if method == 'agent.runtime.restore_failed':
        command.update(status='failed', error=str(params.get('error', 'Native restore failed'))[:1000])
        state['rollback'] = {k: v for k, v in command.items() if k not in {'native', 'keepTurnIds', 'keepEventIds'}}
        runtime.audit(bundle, state, 'agent.runtime.restore_failed', {'id': command['id']}, role)
        return {'paused': True}
    if params.get('native') != command['native']:
        raise ValueError('Native session did not restore the requested checkpoint')
    point = bundle['restorePoints'][str(command['seq'])]
    points = {k: v for k, v in bundle['restorePoints'].items() if int(k) <= command['seq']}
    counter, revision = bundle.get('snapshotSeq', 0), state['revision']
    restored = materialize(bundle, point['bundle'])
    rebase(restored['state'], now - point['capturedAt'])
    phone_clock.reanchor(restored['state'], now)
    for job in restored.get('npcRuntime', {}).get('jobs', []):
        if job.get('status') == 'queued':
            job['dueAt'] += (now - point['capturedAt']) / 1000
    restored['state'].update(auto=False, revision=revision + 1,
        rollback={'id': command['id'], 'seq': command['seq'], 'status': 'completed', 'restoredAt': now})
    bundle.clear()
    bundle.update(restored, restorePoints=points, snapshotSeq=counter)
    bundle.setdefault('nativeCheckpoints', {})[point['boundary']] = deepcopy(command['native'])
    runtime.audit(bundle, bundle['state'], 'operator.rollback', {'seq': command['seq'], 'id': command['id']}, 'operator')
    return {'restored': True, 'seq': command['seq']}
