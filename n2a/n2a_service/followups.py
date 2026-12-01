"""Persistent Agent-owned wake-ups and owner-facing informational updates."""
from copy import deepcopy
from datetime import datetime
import uuid


def text(value, name, limit):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError('Invalid ' + name)
    return value.strip()


def validate(params, fields):
    if set(params) != set(fields):
        raise ValueError('Expected parameters: ' + ', '.join(fields))


def schedule(state, config, turn, params):
    validate(params, ('key', 'at', 'reason'))
    key = text(params['key'], 'key', 100)
    reason = text(params['reason'], 'reason', 2000)
    value = text(params['at'], 'at', 40)
    date = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if date.tzinfo is None:
        raise ValueError('Follow-up time requires a timezone')
    due = int(date.timestamp() * 1000)
    existing = next((f for f in state.get('followups', []) if f['key'] == key), None)
    if existing:
        if existing['dueAt'] != due or existing['reason'] != reason:
            raise ValueError('Follow-up key already used with different content')
        return deepcopy(existing)
    if due <= state['time']:
        raise ValueError('Follow-up must be after the current simulated time')
    if len(state.get('followups', [])) >= 100:
        raise ValueError('At most 100 follow-ups may be created per run')
    item = {'id': 'followup-' + uuid.uuid4().hex, 'key': key, 'dueAt': due,
            'reason': reason, 'status': 'scheduled', 'createdAt': state['time'],
            'sourceTurnId': turn['id'], 'sourceEventId': turn['eventId']}
    state.setdefault('followups', []).append(item)
    return deepcopy(item)


def cancel(state, params):
    validate(params, ('id',))
    item = next((f for f in state.get('followups', []) if f['id'] == params['id']), None)
    if item is None:
        raise ValueError('Unknown follow-up')
    if item['status'] == 'delivered':
        raise ValueError('Follow-up already delivered')
    item.update(status='cancelled', cancelledAt=state['time'])
    return deepcopy(item)


def send_update(state, turn, params):
    validate(params, ('key', 'title', 'body'))
    values = {k: text(params[k], k, limit) for k, limit in [('key',100),('title',200),('body',4000)]}
    existing = next((n for n in state['notifications'] if n.get('updateKey') == values['key']), None)
    if existing:
        if any(existing[k] != values[k] for k in ('title', 'body')):
            raise ValueError('Update key already used with different content')
        return deepcopy(existing)
    item = {'id': 'update-' + uuid.uuid4().hex, 'updateKey': values['key'], 'appId':'assistant',
            'kind':'update', 'title':values['title'], 'body':values['body'], 'read':False,
            'timestamp':state['time'], 'sourceTurnId':turn['id'], 'eventId':turn['eventId']}
    state['notifications'].append(item)
    return deepcopy(item)
