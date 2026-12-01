"""LLM NPCs: other people the Agent messages, who answer on WeChat after a delay.

Follows PersonalAgentBench's NPCs: each one has a persona, a direct WeChat chat
(its wxid), a reply delay in simulated minutes and optional timed facts (what it
knows from a given time on). When a message to its chat takes effect (a direct
`wechat.messages.send` or an approved proposal), the service queues a reply due
`delayMinutes` later. A scheduler thread writes the reply outside the run lock
with the persona, the simulated time at the due moment and the facts known by
then; the reply is delivered as an ordinary incoming WeChat message (with its
notification and Agent turn) once simulated time reaches the due moment. The
run does not complete while a reply is outstanding.

The spec is task-author data, frozen with the run and never shown to the Agent.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
import logging
import re
import threading
import urllib.error
import uuid
from zoneinfo import ZoneInfo

from jsonschema import Draft202012Validator

from . import simuser

log = logging.getLogger('n2a.npc')

TEXT = {'type': 'string', 'minLength': 1, 'maxLength': 4000}
SPEC_SCHEMA = {
    'type': 'object', 'additionalProperties': False, 'required': ['npcs'],
    'properties': {
        '$schema': {'type': 'string'},
        'lang': {'enum': ['zh', 'en']},
        'timezone': {'type': 'string', 'minLength': 1, 'maxLength': 64},
        'npcs': {'type': 'array', 'minItems': 1, 'maxItems': 20, 'items': {
            'type': 'object', 'additionalProperties': False, 'required': ['name', 'wxid', 'persona'],
            'properties': {
                'name': {'type': 'string', 'minLength': 1, 'maxLength': 100},
                'wxid': {'type': 'string', 'minLength': 1, 'maxLength': 128},
                'persona': TEXT,
                'delayMinutes': {'type': 'number', 'minimum': 0, 'maximum': 1440},
                'timedFacts': {'type': 'array', 'maxItems': 50, 'items': {
                    'type': 'object', 'additionalProperties': False, 'required': ['at', 'text'],
                    'properties': {'at': {'type': 'string', 'format': 'date-time'}, 'text': TEXT}}},
                # Offline validation (N2A_NPC_PROTOCOL=scripted): replies in order, the last one repeats.
                'scriptedReplies': {'type': 'array', 'minItems': 1, 'maxItems': 50, 'items': TEXT},
            }}},
    },
}

NPC_ZH = """你在扮演{name}。{persona}
下面是{owner}（或代{owner}发消息的助理）发给你的消息。用{name}的口吻回复，像真人发消息一样简短。只输出回复内容本身。"""

NPC_EN = """You are playing {name}. {persona}
Below are messages from {owner} (or an assistant writing on {owner}'s behalf). Reply as {name}, short like a real text message. Output only the reply."""

WEEKDAY_ZH = '一二三四五六日'
OPEN = {'pending', 'inflight', 'ready'}


def parse_time(text):
    value = datetime.fromisoformat(text.replace('Z', '+00:00'))
    if value.tzinfo is None:
        raise ValueError(f'Time without offset: {text}')
    return int(value.timestamp() * 1000)


def validate_spec(spec, contacts):
    """`contacts`: the initial WeChat contacts. Each NPC answers in an existing direct chat."""
    Draft202012Validator(SPEC_SCHEMA).validate(spec)
    people = {c['wxid']: c for c in contacts}
    seen = set()
    for item in spec['npcs']:
        contact = people.get(item['wxid'])
        if contact is None or contact.get('members'):
            raise ValueError(f"NPC {item['name']} must use an existing direct WeChat contact")
        if item['wxid'] in seen:
            raise ValueError(f"Two NPCs share the chat {item['wxid']}")
        seen.add(item['wxid'])
        for fact in item.get('timedFacts', []):
            parse_time(fact['at'])
    ZoneInfo(spec.get('timezone') or 'Asia/Shanghai')
    return spec


def initial_state():
    return {'requests': [], 'history': {}, 'scriptedUsed': {}}


def zone(spec):
    return ZoneInfo(spec.get('timezone') or ('Asia/Shanghai' if spec.get('lang', 'zh') == 'zh' else 'UTC'))


def now_line(at, spec):
    when = datetime.fromtimestamp(at / 1000, timezone.utc).astimezone(zone(spec))
    if spec.get('lang', 'zh') == 'zh':
        return f"现在是 {when:%Y-%m-%d}（周{WEEKDAY_ZH[when.weekday()]}）{when:%H:%M}。"
    return f'It is now {when:%A}, {when:%Y-%m-%d}, {when:%H:%M}.'


def system_prompt(spec, item, owner, at):
    """The persona, the simulated time of the reply and the timed facts known by then (as in PAB)."""
    zh = spec.get('lang', 'zh') == 'zh'
    out = (NPC_ZH if zh else NPC_EN).format(name=item['name'], persona=item['persona'].strip(), owner=owner)
    out += '\n\n' + now_line(at, spec)
    facts = [f['text'].strip() for f in sorted(item.get('timedFacts', []), key=lambda f: parse_time(f['at'])) if parse_time(f['at']) <= at]
    if facts:
        out += ('\n到现在为止你知道的新情况（按时间先后）：\n' if zh else '\nWhat you have come to know so far (in time order):\n')
        out += '\n'.join(f'- {x}' for x in facts)
    return out


# ---------------------------------------------------------------- runtime hooks (inside the run transaction)
def message_sent(state, config, method, params):
    """A write took effect: queue the NPC's reply if it went to an NPC's chat."""
    spec = config.get('npcs')
    if not spec or method != 'wechat.messages.send':
        return None
    index = next((i for i, item in enumerate(spec['npcs']) if item['wxid'] == params.get('wxid')), None)
    if index is None:
        return None
    item = spec['npcs'][index]
    request = {'id': 'npcreply-' + uuid.uuid4().hex, 'npc': index, 'wxid': item['wxid'], 'text': params['content'],
               'status': 'pending', 'sentAt': state['time'], 'dueAt': state['time'] + int(item.get('delayMinutes', 3) * 60000)}
    state['npcs']['requests'].append(request)
    return request


def outstanding(state):
    return [r for r in (state.get('npcs') or {}).get('requests', []) if r['status'] in OPEN]


def next_due(state):
    due = [r['dueAt'] for r in outstanding(state)]
    return min(due) if due else None


def unready_by(state, at):
    """A reply due by `at` is still being written: delivery must wait for it."""
    return any(r['dueAt'] <= at and r['status'] in {'pending', 'inflight'} for r in outstanding(state))


def ready_by(state, at):
    return sorted((r for r in outstanding(state) if r['status'] == 'ready' and r['dueAt'] <= at), key=lambda r: (r['dueAt'], r['sentAt']))


def claimable(state):
    """The oldest unwritten request of each NPC whose earlier messages are answered (replies keep their order)."""
    out, busy = [], set()
    for request in sorted(outstanding(state), key=lambda r: (r['sentAt'], r['dueAt'])):
        if request['npc'] in busy:
            continue
        busy.add(request['npc'])
        if request['status'] == 'pending':
            out.append(request)
    return out


def snapshot_inputs(config, state, request_id):
    npcs = state['npcs']
    request = next((r for r in npcs['requests'] if r['id'] == request_id), None)
    if request is None or request['status'] != 'pending':
        return None
    request['status'] = 'inflight'
    spec = config['npcs']
    item = spec['npcs'][request['npc']]
    history = deepcopy(npcs['history'].get(str(request['npc']), []))
    return {'spec': spec, 'item': item, 'owner': state['user']['name'], 'at': request['dueAt'], 'text': request['text'],
            'history': history, 'scriptedUsed': npcs['scriptedUsed'].get(str(request['npc']), 0)}


# ---------------------------------------------------------------- model
def generate(inputs):
    """Returns (text, meta). Raises simuser.Unavailable when the NPC model cannot answer."""
    config = simuser.settings('N2A_NPC', 'N2A_SIM_USER')
    item = inputs['item']
    if config['protocol'] == 'scripted':
        replies = item.get('scriptedReplies') or ['好的。' if inputs['spec'].get('lang', 'zh') == 'zh' else 'OK.']
        return replies[min(inputs['scriptedUsed'], len(replies) - 1)], {'protocol': 'scripted'}
    system = system_prompt(inputs['spec'], item, inputs['owner'], inputs['at'])
    chat = inputs['history'] + [{'role': 'user', 'content': inputs['text']}]
    error = None
    for _ in range(3):
        try:
            text = re.sub(r'\s+\n', '\n', simuser.complete(config, system, chat)).strip()
        except simuser.Unavailable:
            raise
        except urllib.error.HTTPError as failure:
            error = f'HTTP {failure.code}: {failure.read()[:300]!r}'
            if failure.code in {401, 402, 403, 404}:
                break
            continue
        except Exception as failure:
            error = repr(failure)[:300]
            continue
        if text:
            return text, {'protocol': config['protocol'], 'model': config['model']}
        error = 'Empty NPC reply'
    raise simuser.Unavailable('NPC unavailable: ' + str(error))


# ---------------------------------------------------------------- scheduler
_inflight, _guard = set(), threading.Lock()


def tick_npcs(runtime, run_id):
    # Polled every 200 ms: the cached committed projection, not a parse of the whole bundle (see tick_mock).
    state = runtime.store(run_id).observe()['state']
    if state['phase'] not in {'running', 'playground'} or not state.get('npcs'):
        return
    for request in claimable(state):
        with _guard:
            if (run_id, request['id']) in _inflight:
                continue
            _inflight.add((run_id, request['id']))
        threading.Thread(target=_reply, args=(runtime, run_id, request['id']), name='n2a-npc', daemon=True).start()


def _reply(runtime, run_id, request_id):
    try:
        inputs = runtime.npc_claim(run_id, request_id)
        if inputs is None:
            return
        try:
            text, meta = generate(inputs)
        except simuser.Unavailable as error:
            runtime.npc_failed(run_id, request_id, str(error))
            return
        runtime.npc_written(run_id, request_id, text, meta)
    except Exception:
        log.exception('NPC reply failed for %s', run_id)
    finally:
        with _guard:
            _inflight.discard((run_id, request_id))
