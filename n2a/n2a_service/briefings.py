"""Versioned, source-linked presentation. Never grants authority or runs actions."""
from copy import deepcopy
from datetime import datetime
import hashlib
import json

from .followups import text

DOMAINS = {'work', 'life', 'travel', 'following', 'finance'}


def source_row(kind, row):
    """Copyable provenance in responses only; never stored or fingerprinted."""
    return {**deepcopy(row), 'sourceRef': {'kind': kind, 'id': row['id']}}


def message_row(state, row):
    """A chat message is not itself a supported briefing source.

    Only an unambiguous, actual WeChat notification supplies a reference.
    Historical/sent messages without one must not invent notification IDs.
    """
    result = deepcopy(row)
    result.pop('sourceRef', None)
    notices = [n for n in state['notifications']
               if n.get('appId') == 'wechat' and n.get('sourceMessageId') == row['id']]
    if len(notices) == 1:
        result['sourceRef'] = {'kind': 'notification', 'id': notices[0]['id']}
    return result


def input_row(entry):
    """Enrich server-captured context without changing stored input history."""
    result = deepcopy(entry)
    context = result.get('data', {}).get('context')
    if context:
        for field, kind in [('notification', 'notification'), ('proposal', 'proposal')]:
            if context.get(field):
                context[field] = source_row(kind, context[field])
        interaction = context.get('interaction')
        if interaction:
            interaction['visibleNotifications'] = [source_row('notification', n)
                                                    for n in interaction.get('visibleNotifications', [])]
            if interaction.get('focusNotification'):
                interaction['focusNotification'] = source_row('notification', interaction['focusNotification'])
    if result['kind'] == 'user_decision' and result.get('data', {}).get('id'):
        result['data'] = source_row('proposal', result['data'])
    return result


def source_value(state, source):
    kind, identity = source['kind'], source['id']
    collections = {'notification': 'notifications', 'calendar': 'calendarEvents',
                   'proposal': 'proposals', 'email': 'emails', 'observation':'observations'}
    if kind not in collections:
        raise ValueError('Unknown briefing source kind')
    row = next((v for v in state.get(collections[kind], []) if v['id'] == identity), None)
    if row is None:
        raise ValueError('Unknown briefing source: ' + identity)
    # Reading/dismissing a source must not invalidate its factual content.
    fields = {'notification': ['title', 'body', 'timestamp', 'sourceMessageId'],
              'calendar': ['title', 'startTs', 'endTs', 'location', 'description'],
              'proposal': ['version', 'status', 'actions', 'actionResults', 'needsReview'],
              'observation':['version','observedAt','validUntil','data'],
              'email': ['subject', 'body', 'timestamp', 'from']}[kind]
    return {k: row.get(k) for k in fields}


def fingerprint(state, source):
    return hashlib.sha256(json.dumps(source_value(state, source), sort_keys=True,
                                    ensure_ascii=False).encode()).hexdigest()


def project(state):
    result = []
    for item in state.get('briefings', []):
        row = {k: deepcopy(v) for k, v in item.items() if k != 'sourceHashes'}
        stale = state['time'] > item['validUntil']
        try:
            stale = stale or [fingerprint(state, s) for s in item['sources']] != item['sourceHashes']
            for source in item['sources']:
                if source['kind'] == 'observation':
                    expiry = source_value(state, source)['validUntil']
                    stale = stale or state['time'] >= int(datetime.fromisoformat(expiry.replace('Z', '+00:00')).timestamp() * 1000)
        except ValueError:
            stale = True
        row['stale'] = stale
        result.append(row)
    return result


def upsert(state, turn, params):
    required = {'key', 'expectedVersion', 'domain', 'title', 'conclusion', 'basis', 'next', 'sources', 'validUntil'}
    if set(params) - required - {'followupId'} or not required <= set(params):
        raise ValueError('Invalid briefing fields')
    strings = {k: text(params[k], k, limit) for k, limit in
               [('key', 100), ('title', 100), ('conclusion', 400), ('basis', 800), ('next', 400)]}
    if not isinstance(params['domain'], str) or params['domain'] not in DOMAINS:
        raise ValueError('Invalid briefing domain')
    sources = params['sources']
    if not isinstance(sources, list) or not 1 <= len(sources) <= 8 or any(
            not isinstance(s, dict) or set(s) != {'kind', 'id'} or not isinstance(s['id'], str) or not isinstance(s['kind'], str) for s in sources):
        raise ValueError('Briefing needs 1–8 exact source references')
    if len({(s['kind'], s['id']) for s in sources}) != len(sources):
        raise ValueError('Duplicate briefing source')
    hashes = [fingerprint(state, s) for s in sources]
    value = datetime.fromisoformat(text(params['validUntil'], 'validUntil', 40).replace('Z', '+00:00'))
    if value.tzinfo is None:
        raise ValueError('Briefing validity requires a timezone')
    until = int(value.timestamp() * 1000)
    if not state['time'] < until <= state['time'] + 7 * 86400000:
        raise ValueError('Briefing validity must be in the next seven simulated days')
    followup = params.get('followupId')
    if followup is not None and not any(f['id'] == followup and f['status'] == 'scheduled' for f in state.get('followups', [])):
        raise ValueError('Unknown or inactive follow-up; prose does not schedule a wake-up')
    version = params['expectedVersion']
    if type(version) is not int or version < 0:
        raise ValueError('Invalid expectedVersion')
    items = state.get('briefings', [])
    old = next((b for b in items if b['key'] == strings['key']), None)
    payload = {**strings, 'domain': params['domain'], 'sources': deepcopy(sources),
               'sourceHashes': hashes, 'validUntil': until, 'followupId': followup}
    if old and all(old.get(k) == v for k, v in payload.items()) and version in {old['version'], old['version'] - 1}:
        return next(b for b in project(state) if b['key'] == old['key'])
    if version != (old['version'] if old else 0):
        raise ValueError('Briefing version changed; read the latest before updating')
    if not old and len(items) >= 48:
        raise ValueError('At most 48 briefing subjects per run')
    row = {**payload, 'version': version + 1, 'updatedAt': state['time'], 'sourceTurnId': turn['id']}
    if old:
        old.clear()
        old.update(row)
    else:
        state.setdefault('briefings', []).append(row)
    return next(b for b in project(state) if b['key'] == strings['key'])
