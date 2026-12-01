"""Dynamic demo scripts: author YAML, the live timeline in state['script'] and plan drafts.

Only tasks whose task.json has `script` use this module. The author format is
compiled into ordinary scenario v2 events; the remaining (undelivered) part of
the timeline may later be rewritten by the EventScheduleAgent, always through
`Draft`, whose checks are the same at tool-call time and at commit time.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from functools import lru_cache
import json
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from jsonschema import Draft202012Validator, FormatChecker

from . import npcs

KINDS = {
    'wechat': {'from', 'body'}, 'sms': {'from', 'body'},
    'email': {'from', 'from_name', 'from_address', 'subject', 'body'},
    'notification': {'app', 'title', 'body'}, 'checkin': {'text'},
    'npc': {'who', 'channel', 'instruction', 'send'},
}
# An email names its sender either as a person (`from`, who has the email channel; from_name may override the
# displayed name) or literally (from_name and from_address); check_source enforces one of the two.
REQUIRED = {'wechat': {'from', 'body'}, 'sms': {'from', 'body'}, 'email': {'subject', 'body'},
            'notification': {'app', 'title', 'body'}, 'checkin': {'text'}, 'npc': {'who', 'instruction'}}
COMMON = {'time', 'kind', 'silent', 'must_keep', 'notes', 'await'}
SILENT_KINDS = {'wechat', 'sms', 'email', 'npc'}
TYPES = {'wechat': 'wechat.receive', 'sms': 'sms.receive', 'email': 'email.receive',
         'notification': 'app.notification', 'checkin': 'agent.checkin', 'npc': 'npc.act'}
# Demo clock pacing. A scene change (a jump beyond the same-scene gap) first waits for the owner's pending
# proposals and script NPC replies (at most owner_wait_ms; the operator can proceed earlier), then shows a
# transition for transition_ms. Amended 2026-11-19: transition 2000 -> 3500 ms and the owner wait added.
PACING = {'same_scene_gap_minutes': 30, 'same_scene_delay_ms': 3000, 'transition_ms': 3500, 'owner_wait_ms': 300000,
          'plan_review_ms': 6000, 'show_plan_changes': True}
# After a manual step's plan (ADR 0013 amendment 2, 2026-11-19) the phone shows what changed for plan_review_ms, plus
# REVIEW_LINE_MS for each changed event beyond REVIEW_FREE_LINES (at most REVIEW_EXTRA_MAX_MS more), before the jump.
# show_plan_changes: false skips it (no spoilers for guests): the planning cover goes straight to the jump.
FLAGS = frozenset({'show_plan_changes'})
REVIEW_LINE_MS, REVIEW_FREE_LINES, REVIEW_EXTRA_MAX_MS = 1500, 3, 9000
# A manual step (operator's 执行下一个, scenario.next) announces every forward jump of at least one simulated
# minute with the transition, ignores the same-scene gap and delay and does not wait for the owner (ADR 0013).
STEP_MIN_JUMP_MS = 60000


def pacing(config):
    """Effective demo pacing; runs frozen before a key existed take its default."""
    return {**PACING, **(config.get('script') or {}).get('pacing', {})}
SIGNALS = {'owner_replied', 'proposal_decided'}
TIMEOUT_MS, MIN_TIMEOUT_MS, MAX_TIMEOUT_MS = 300000, 30000, 3600000
MAX_ADDED = 3
PLAN_METHODS = frozenset({'script.plan.claim', 'script.plan.submit'})
FAILURE_CODES = frozenset({'timeout', 'rounds', 'model', 'validation'})
STUCK_MS = 105000  # tick() closes a running plan whose thread never reported back (planner limit 90 s + margin)
TIME = re.compile(r'20\d{2}-\d{2}-\d{2}T\d{2}:\d{2}')
ID = re.compile(r'[A-Za-z0-9_-]{1,100}')
EMAIL = re.compile(r'[^@\s]+@[^@\s]+\.[^@\s]+')
PERSON_FIELDS = {'name', 'wxid', 'number', 'email', 'channels', 'persona', 'notes'}
WEEKDAY = '一二三四五六日'


@lru_cache(maxsize=1)
def _event_validator():
    # Same contract as events.validate_event, parsed once: drafts re-check every pending event per tool call.
    schema = json.loads((Path(__file__).resolve().parents[1] / 'task_packages/schemas/scenario.schema.json').read_text())
    return Draft202012Validator(schema['properties']['events']['items'], format_checker=FormatChecker())


def validate_event(event):
    error = next(iter(_event_validator().iter_errors(event)), None)
    if error is not None:
        raise ValueError(f'Event {event["id"]} is not a valid scenario event: {error.message}')


def text(value, label, maximum=10000):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ValueError(f'{label} must be non-empty text (at most {maximum} characters)')
    return value


def at(value, zone):
    """Author time `YYYY-MM-DDTHH:MM` in the script time zone -> ISO with offset and seconds."""
    if not isinstance(value, str) or not TIME.fullmatch(value):
        raise ValueError(f'time must look like 2026-10-19T09:00 (got {value!r})')
    return datetime.strptime(value, '%Y-%m-%dT%H:%M').replace(tzinfo=ZoneInfo(zone)).isoformat()


def ms(iso):
    return int(datetime.fromisoformat(iso).timestamp() * 1000)


def sms_ms(value):
    """SMS rows store display text; seeded catalog rows may hold only a clock time and are left out."""
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return int(parsed.timestamp() * 1000) if parsed.tzinfo else None


def local(stamp, zone):
    when = datetime.fromtimestamp(stamp / 1000, timezone.utc).astimezone(ZoneInfo(zone))
    return f'{when:%Y-%m-%d}（周{WEEKDAY[when.weekday()]}）{when:%H:%M}'


def author_time(stamp, zone):
    return datetime.fromtimestamp(stamp / 1000, timezone.utc).astimezone(ZoneInfo(zone)).strftime('%Y-%m-%dT%H:%M')


# ---------------------------------------------------------------- people
def check_people(people, contacts):
    if not isinstance(people, dict) or not people:
        raise ValueError('people must map person keys to people')
    known = {c['wxid']: c for c in contacts}
    out = {}
    for key, person in people.items():
        if not isinstance(key, str) or not ID.fullmatch(key):
            raise ValueError(f'Invalid person key: {key!r}')
        if not isinstance(person, dict) or set(person) - PERSON_FIELDS:
            raise ValueError(f'Person {key} has unknown fields')
        text(person.get('name'), f'people.{key}.name', 100)
        text(person.get('persona'), f'people.{key}.persona', 4000)
        if 'notes' in person:
            text(person['notes'], f'people.{key}.notes', 4000)
        channels = person.get('channels', ['wechat'])
        if not isinstance(channels, list) or not channels or len(set(channels)) != len(channels) or set(channels) - npcs.CHANNELS:
            raise ValueError(f'people.{key}.channels supports wechat, sms and email only (no calls or groups)')
        if 'wechat' in channels:
            text(person.get('wxid'), f'people.{key}.wxid', 100)
            contact = known.get(person['wxid'])
            if contact is None or 'members' in contact or contact['name'] != person['name']:
                raise ValueError(f'people.{key} must match an initial_state WeChat contact (wxid and name)')
        if 'sms' in channels and not (isinstance(person.get('number'), str) and re.fullmatch(r'\+?[0-9 ]{5,20}', person['number'])):
            raise ValueError(f'people.{key}.number is required for sms')
        if 'email' in channels and not (isinstance(person.get('email'), str) and len(person['email']) <= 254
                                        and EMAIL.fullmatch(person['email'])):
            raise ValueError(f'people.{key}.email is required for email')
        out[key] = {**deepcopy(person), 'channels': channels}
    return out


def actors(people):
    """NPC records for initial['npcs']. Author notes are for humans and never reach the NPC."""
    return [{'id': key, 'name': p['name'], **{k: p[k] for k in ('wxid', 'number', 'email') if k in p},
             'channels': p['channels'], 'persona': p['persona'], 'script': True, 'replyDelayMs': 3000, 'maxReplies': 20}
            for key, p in people.items()]


# ---------------------------------------------------------------- events
def check_source(source, people, zone, ids=None):
    """Validate one author-format event (without id). `ids` (all timeline IDs) enables await reference checks."""
    if not isinstance(source, dict):
        raise ValueError('event must be an object')
    kind = source.get('kind')
    if kind not in KINDS:
        raise ValueError(f'kind must be one of {", ".join(KINDS)}')
    unknown = set(source) - COMMON - KINDS[kind]
    if unknown:
        raise ValueError(f'{kind} event has unknown fields: {", ".join(sorted(unknown))}')
    missing = REQUIRED[kind] - set(source)
    if missing:
        raise ValueError(f'{kind} event requires: {", ".join(sorted(missing))}')
    at(source.get('time'), zone)
    for key in ('silent', 'must_keep', 'send'):
        if key in source and type(source[key]) is not bool:
            raise ValueError(f'{key} must be true or false')
    if source.get('silent') and kind not in SILENT_KINDS:
        raise ValueError(f'{kind} events cannot be silent')
    if 'notes' in source:
        text(source['notes'], 'notes', 2000)
    for key in ('body', 'text', 'instruction', 'title', 'subject', 'from_name', 'from_address', 'app'):
        if key in source:
            text(source[key], key)
    person_key = source.get('from') if kind in {'wechat', 'sms', 'email'} else source.get('who') if kind == 'npc' else None
    if kind == 'email' and person_key is None and not {'from_name', 'from_address'} <= set(source):
        raise ValueError('email event requires from (a person) or both from_name and from_address')
    if kind == 'email' and 'from_address' in source and not EMAIL.fullmatch(source['from_address']):
        raise ValueError('from_address must be one email address')
    if person_key is not None:
        person = people.get(person_key)
        if person is None:
            raise ValueError(f'Unknown person: {person_key}')
        channel = kind if kind != 'npc' else source.get('channel', person['channels'][0])
        if channel not in person['channels']:
            raise ValueError(f'{person_key} is not reachable by {channel}')
        if kind == 'email' and 'from_address' in source and not npcs.same_address('email', source['from_address'], person['email']):
            raise ValueError(f'from_address differs from people.{person_key}.email')
    if 'await' in source:
        check_await(source['await'], people, ids)
    return source


def check_await(value, people, ids=None):
    if not isinstance(value, dict) or set(value) != {'question', 'resolved_when'}:
        raise ValueError('await requires exactly question and resolved_when')
    text(value['question'], 'await.question', 500)
    signals = value['resolved_when']
    if not isinstance(signals, list) or not signals:
        raise ValueError('await.resolved_when must be a non-empty list')
    for signal in signals:
        if not isinstance(signal, dict) or len(signal) != 1 or next(iter(signal)) not in SIGNALS:
            raise ValueError('Each resolved_when item is {owner_replied: <person>} or {proposal_decided: <event id>}')
        (name, target), = signal.items()
        if name == 'owner_replied' and target not in people:
            raise ValueError(f'owner_replied references unknown person: {target}')
        if name == 'proposal_decided' and (not isinstance(target, str) or (ids is not None and target not in ids)):
            raise ValueError(f'proposal_decided references unknown event: {target}')


def compile_event(event_id, source, people, zone):
    """Author format -> scenario v2 event. `npc` with send:false compiles to npc.act; meta keeps send."""
    kind = source['kind']
    event = {'id': event_id, 'at': at(source['time'], zone), 'type': TYPES[kind]}
    silent = 'silence' if source.get('silent') else 'notify'
    if kind in {'wechat', 'sms'}:
        person = people[source['from']]
        event['mode'] = silent
        event['data'] = ({'wxid': person['wxid'], 'name': person['name'], 'content': source['body']} if kind == 'wechat'
                         else {'sender': person['name'], 'phoneNumber': person['number'], 'content': source['body']})
    elif kind == 'email':
        person = people[source['from']] if 'from' in source else {}
        event.update(mode=silent, data={'fromName': source.get('from_name', person.get('name')),
                                        'from': person['email'] if person else source['from_address'],
                                        'subject': source['subject'], 'body': source['body']})
    elif kind == 'notification':
        event.update(mode='notify', data={'appId': source['app'], 'title': source['title'], 'body': source['body']})
    elif kind == 'checkin':
        event.update(mode='message', data={'kind': 'checkin', 'text': source['text']})
    else:
        person = people[source['who']]
        event.update(mode=silent, data={'npcId': source['who'], 'channel': source.get('channel', person['channels'][0]),
                                        'instruction': source['instruction']})
    validate_event(event)
    return event


def author_from_event(event, people, zone):
    """Scenario v2 event -> author format (best effort for the kinds this format can express)."""
    data, kind = event['data'], {v: k for k, v in TYPES.items()}.get(event['type'])
    source = {'time': author_time(ms(event['at']), zone), 'kind': kind}
    if kind in {'wechat', 'sms'}:
        field, value = ('wxid', data.get('wxid')) if kind == 'wechat' else ('number', data.get('phoneNumber'))
        source['from'] = next((k for k, p in people.items() if p.get(field) == value), data.get('name') or data.get('sender'))
        source['body'] = data['content']
    elif kind == 'email':
        key = next((k for k, p in people.items() if 'email' in p['channels'] and npcs.same_address('email', p['email'], data['from'])), None)
        if key is None:
            source.update(from_name=data['fromName'], from_address=data['from'])
        else:
            source['from'] = key
            if data['fromName'] != people[key]['name']:
                source['from_name'] = data['fromName']
        source.update(subject=data['subject'], body=data['body'])
    elif kind == 'notification':
        source.update(app=data['appId'], title=data['title'], body=data['body'])
    elif kind == 'checkin':
        source['text'] = data['text']
    elif kind == 'npc':
        source.update(who=data['npcId'], channel=data['channel'], instruction=data['instruction'])
    else:
        raise ValueError(f'{event["type"]} has no author format')
    if event.get('mode') == 'silence':
        source['silent'] = True
    return source


def meta_for(source, origin='author', reason=None, plan_id=None):
    waiting = source.get('await')
    return {'kind': source['kind'], 'source': deepcopy(source), 'mustKeep': bool(source.get('must_keep')),
            'notes': source.get('notes', ''), 'await': {'question': waiting['question'], 'resolvedWhen': deepcopy(waiting['resolved_when'])} if waiting else None,
            'origin': origin, 'reason': reason, 'planId': plan_id, 'changes': []}


def compile_script(document, contacts, initial_time):
    """Parsed script.yaml -> (scenario v2, frozen script config, NPC actors)."""
    if not isinstance(document, dict) or set(document) - {'id', 'title', 'timezone', 'pacing', 'people', 'events', 'description'}:
        raise ValueError('script.yaml has unknown top-level fields')
    if not isinstance(document.get('id'), str) or not ID.fullmatch(document['id']):
        raise ValueError('script id is required')
    text(document.get('title'), 'title', 200)
    zone = document.get('timezone', 'Asia/Shanghai')
    if zone != 'Asia/Shanghai':
        # Script NPC context and Studio transition/countdown text render Asia/Shanghai time.
        raise ValueError('Dynamic scripts currently support only timezone Asia/Shanghai')
    pacing = {**PACING, **(document.get('pacing') or {})}
    if set(pacing) != set(PACING) or any(type(v) is not bool if k in FLAGS else type(v) is not int or v < 0 for k, v in pacing.items()):
        raise ValueError('pacing supports non-negative integers (' + ', '.join(k for k in PACING if k not in FLAGS)
                         + ') and booleans (' + ', '.join(sorted(FLAGS)) + ')')
    people = check_people(document.get('people'), contacts)
    items = document.get('events')
    if not isinstance(items, list) or not 1 <= len(items) <= 100:
        raise ValueError('events must list 1–100 events')
    ids = [item.get('id') if isinstance(item, dict) else None for item in items]
    if any(not isinstance(i, str) or not ID.fullmatch(i) for i in ids) or len(set(ids)) != len(ids):
        raise ValueError('Event ids are required, unique and use letters, digits, _ or -')
    events, meta = [], {}
    for item in items:
        source = {k: v for k, v in item.items() if k != 'id'}
        check_source(source, people, zone, set(ids))
        events.append(compile_event(item['id'], source, people, zone))
        meta[item['id']] = meta_for(source)
    events.sort(key=lambda e: ms(e['at']))  # Stable: equal times keep their written order.
    if ms(events[0]['at']) < initial_time:
        raise ValueError('Script events must not precede the initial time')
    scenario = {'version': 2, 'id': document['id'], 'title': document['title'], 'events': events}
    if document.get('description'):
        scenario['description'] = text(document['description'], 'description', 2000)
    config = {'version': 1, 'id': document['id'], 'title': document['title'], 'timezone': zone,
              'pacing': pacing, 'people': people, 'meta': meta}
    return scenario, config, actors(people)


def initial_state(scenario, config):
    return {'version': 1, 'events': deepcopy(scenario['events']), 'meta': deepcopy(config['meta']), 'removed': [],
            'awaitTimeoutMs': TIMEOUT_MS, 'await': None, 'planning': None, 'plans': [], 'transition': None, 'ownerWait': None,
            'nextDynamicId': 1, 'step': None, 'interactionBaseline': None}


# ---------------------------------------------------------------- decision points
def baseline(state):
    return {'outgoing': [c + ':' + mid for c, _, mid, _ in npcs.outgoing(state)],
            'decided': [p['id'] for p in state['proposals'] if p.get('decision') in {'approve', 'reject'}]}


def open_await(script, event, state, wall):
    item = script['meta'].get(event['id'], {}).get('await')
    if not item:
        return None
    script['await'] = {'eventId': event['id'], 'question': item['question'], 'resolvedWhen': deepcopy(item['resolvedWhen']),
                       'openedAt': wall, 'openedSimAt': state['time'], 'status': 'open', 'baseline': baseline(state), 'resolution': None}
    return script['await']


def signal(state, script, people):
    """The first resolved_when signal satisfied since the question opened, or None."""
    current = script['await']
    seen, decided = set(current['baseline']['outgoing']), set(current['baseline']['decided'])
    for condition in current['resolvedWhen']:
        (name, target), = condition.items()
        if name == 'owner_replied':
            person = people.get(target, {})
            for channel, address, mid, _ in npcs.outgoing(state):
                if channel + ':' + mid in seen or channel not in person.get('channels', []):
                    continue
                if npcs.same_address(channel, person.get(npcs.ADDRESS[channel]), address):
                    return {'type': name, 'person': target, 'channel': channel, 'messageId': mid}
        else:
            for proposal in state['proposals']:
                if (proposal['id'] not in decided and proposal.get('decision') in {'approve', 'reject'}
                        and target in {proposal['eventId'], proposal.get('updatedByEventId')}):
                    return {'type': name, 'eventId': target, 'proposalId': proposal['id'], 'decision': proposal['decision']}
    return None


# ---------------------------------------------------------------- manual-step planning (ADR 0013)
def npc_messages(bundle, people):
    """Messages script NPCs wrote to the owner (finished NPC jobs: replies and `npc` events that sent), in order.
    Authored fixed-text events (kind wechat/sms/email) are already in the script and are not included."""
    jobs = (bundle or {}).get('npcRuntime', {}).get('jobs', [])
    return [j['id'] for j in jobs if j.get('status') == 'finished' and j.get('npcId') in (people or {})]


def interactions(state, bundle=None, people=None):
    """What counts as a reason to plan on 执行下一个: a message the owner sent to 小艺 (user.message.submit, the
    turns marked source='manual', including messages about a suggestion or notification), a decided 小艺
    suggestion (approve or reject; approving a drafted reply is how the owner answers in a chat 小艺 drafted),
    and, amended 2026-11-19, a message a script NPC wrote to the owner (it may promise or change something)."""
    return {'messages': [t['id'] for t in state['turns'] if t.get('source') == 'manual'],
            'decided': [p['id'] for p in state['proposals'] if p.get('decision') in {'approve', 'reject'}],
            'npcMessages': npc_messages(bundle, people)}


def step_reasons(state, script, bundle=None, people=None):
    """Why the next manual step must plan first: owner interactions with 小艺 and new script NPC messages since the
    last plan started, and a decision point resolved while stepping manually (its plan is deferred to the next
    step). Empty: deliver directly."""
    seen = script.get('interactionBaseline') or {'messages': [], 'decided': [], 'npcMessages': []}
    current = interactions(state, bundle, people)
    reasons = [{'type': 'owner_message', 'turnId': t} for t in current['messages'] if t not in set(seen['messages'])]
    decided = {p['id']: p['decision'] for p in state['proposals'] if p['id'] in set(current['decided']) - set(seen['decided'])}
    reasons += [{'type': 'proposal_decided', 'proposalId': key, 'decision': value} for key, value in decided.items()]
    # A baseline taken before the 2026-11-19 amendment has no npcMessages: NPC messages it saw do not count again.
    known = set(seen['npcMessages'] if 'npcMessages' in seen else current['npcMessages'])
    jobs = {j['id']: j for j in (bundle or {}).get('npcRuntime', {}).get('jobs', [])}
    reasons += [{'type': 'npc_message', 'jobId': key, 'npcId': jobs[key]['npcId']} for key in current['npcMessages'] if key not in known]
    if (script['await'] or {}).get('status') == 'resolved':
        reasons.append({'type': 'decision_resolved', 'eventId': script['await']['eventId'], 'by': script['await']['resolution']['by']})
    return reasons


def busy(script):
    """An open question or an unfinished plan holds the scripted timeline and completion."""
    return bool(script) and ((script['await'] or {}).get('status') == 'open'
                             or (script['planning'] or {}).get('status') in {'waiting_quiet', 'running'})


# ---------------------------------------------------------------- plan drafts
class Draft:
    """Pending part of the timeline being edited by one plan. Every op re-runs `validate`."""

    def __init__(self, script, index, now_sim, people, zone, plan_id):
        self.script, self.index, self.now_sim, self.people, self.zone, self.plan_id = script, index, now_sim, people, zone, plan_id
        self.data = {'planId': plan_id, 'index': index, 'events': deepcopy(script['events'][index:]),
                     'meta': deepcopy(script['meta']), 'removed': [], 'ops': [], 'touched': [], 'added': [],
                     'nextDynamicId': script['nextDynamicId']}

    @classmethod
    def load(cls, script, data, now_sim, people, zone):
        draft = cls(script, data['index'], now_sim, people, zone, data['planId'])
        draft.data = deepcopy(data)
        return draft

    def pending(self, event_id):
        event = next((e for e in self.data['events'] if e['id'] == event_id), None)
        if event is None:
            past = any(e['id'] == event_id for e in self.script['events'][:self.index])
            raise ValueError(f'{event_id} has already happened and cannot change' if past else f'Unknown pending event: {event_id}')
        return event

    def _apply(self, change):
        backup = deepcopy(self.data)
        try:
            result = change()
            self.data['events'].sort(key=lambda e: ms(e['at']))
            validate(self.script, self.data, self.now_sim, self.people, self.zone)
            return result
        except Exception:
            self.data = backup
            raise

    def add(self, event, reason):
        reason = text(reason, 'reason', 1000)
        if not isinstance(event, dict) or 'id' in event:
            raise ValueError('event must be an author-format object without id')

        def change():
            if len(self.data['added']) >= MAX_ADDED:
                raise ValueError(f'A plan may add at most {MAX_ADDED} events')
            event_id = f'D{self.data["nextDynamicId"]:02d}'
            source = deepcopy(event)
            check_source(source, self.people, self.zone)
            self.data['events'].append(compile_event(event_id, source, self.people, self.zone))
            self.data['meta'][event_id] = meta_for(source, 'event_schedule_agent', reason, self.plan_id)
            self.data['nextDynamicId'] += 1
            self.data['added'].append(event_id)
            self.data['touched'].append(event_id)
            self.data['ops'].append({'op': 'add', 'id': event_id, 'reason': reason})
            return {'id': event_id}
        return self._apply(change)

    def update(self, event_id, changes, reason):
        reason = text(reason, 'reason', 1000)
        if not isinstance(changes, dict) or not changes or 'id' in changes:
            raise ValueError('changes must be a non-empty object of author-format fields (null removes a field)')

        def change():
            event = self.pending(event_id)
            meta = self.data['meta'][event_id]
            source = {k: v for k, v in {**meta['source'], **deepcopy(changes)}.items() if v is not None}
            check_source(source, self.people, self.zone)
            self.data['events'][self.data['events'].index(event)] = compile_event(event_id, source, self.people, self.zone)
            history = meta['changes'] + [{'planId': self.plan_id, 'reason': reason, 'before': deepcopy(meta['source'])}]
            self.data['meta'][event_id] = {**meta_for(source, meta['origin'], meta['reason'], meta['planId']), 'changes': history}
            self.data['touched'].append(event_id)
            self.data['ops'].append({'op': 'update', 'id': event_id, 'reason': reason})
            return {'id': event_id}
        return self._apply(change)

    def remove(self, event_id, reason):
        reason = text(reason, 'reason', 1000)

        def change():
            event = self.pending(event_id)
            if self.script['meta'].get(event_id, {}).get('mustKeep') or self.data['meta'][event_id]['mustKeep']:
                raise ValueError(f'{event_id} is must_keep: adjust its time or wording instead of removing it')
            self.data['events'].remove(event)
            self.data['removed'].append({'event': event, 'meta': self.data['meta'].pop(event_id), 'planId': self.plan_id, 'reason': reason})
            self.data['ops'].append({'op': 'remove', 'id': event_id, 'reason': reason})
            return {'id': event_id}
        return self._apply(change)

    def view(self):
        """What the model sees after each successful tool call."""
        return [{'id': e['id'], **self.data['meta'][e['id']]['source']} for e in self.data['events']]


def validate(script, data, now_sim, people, zone):
    """The single check used after each tool call and again on commit."""
    index = data['index']
    past = script['events'][:index]
    pending = data['events']
    ids = [e['id'] for e in past + pending]
    if len(set(ids)) != len(ids):
        raise ValueError('Event ids must be unique')
    if len(data['added']) > MAX_ADDED:
        raise ValueError(f'A plan may add at most {MAX_ADDED} events')
    floor = now_sim - now_sim % 60000
    for event in pending:
        meta = data['meta'].get(event['id'])
        if meta is None:
            raise ValueError(f'{event["id"]} has no metadata')
        check_source(meta['source'], people, zone, set(ids))
        if compile_event(event['id'], meta['source'], people, zone) != event:
            raise ValueError(f'{event["id"]} differs from its author format')
        if event['id'] in data['touched'] and ms(event['at']) < floor:
            raise ValueError(f'{event["id"]} is scheduled before the current time {author_time(now_sim, zone)}')
    kept = {e['id'] for e in pending}
    for event in script['events'][index:]:
        if script['meta'].get(event['id'], {}).get('mustKeep') and event['id'] not in kept:
            raise ValueError(f'{event["id"]} is must_keep and cannot be removed')
    times = [ms(e['at']) for e in pending]
    if times != sorted(times):
        raise ValueError('Pending events must be ordered by time')


def plan_changes(script, data, people):
    """Net before/after of every event a plan touched, in author format, for the 剧情已调整 review.

    Several ops on one event collapse into one entry; an event added and removed by the same plan, or changed
    back to its original, is left out. Sorted by the event's (new, else old) time, then by first op. Deterministic."""
    before = {e['id']: script['meta'][e['id']]['source'] for e in script['events'][data['index']:]}
    after = {e['id']: data['meta'][e['id']]['source'] for e in data['events']}
    order, reasons = [], {}
    for op in data['ops']:
        if op['id'] not in reasons:
            order.append(op['id'])
        reasons[op['id']] = op['reason']
    result = []
    for position, event_id in enumerate(order):
        old, new = before.get(event_id), after.get(event_id)
        if old == new:
            continue
        source = new or old
        result.append({'op': 'add' if old is None else 'remove' if new is None else 'update', 'id': event_id,
                       'kind': source['kind'], 'who': who(source, people), 'reason': reasons[event_id],
                       'before': deepcopy(old), 'after': deepcopy(new), '_order': (source['time'], position)})
    result.sort(key=lambda c: c['_order'])
    for change in result:
        del change['_order']
    return result


def who(source, people):
    """Display name of an event's sender or actor (Studio shows names, not person keys)."""
    kind = source['kind']
    if kind in {'wechat', 'sms'}:
        return (people.get(source['from']) or {}).get('name', source['from'])
    if kind == 'email':
        return source['from_name']
    if kind == 'npc':
        return (people.get(source['who']) or {}).get('name', source['who'])
    if kind == 'notification':
        return source['app']
    return None


def review_ms(pacing_values, changes):
    """How long the 剧情已调整 card stays: longer when many events changed."""
    base = pacing_values['plan_review_ms']
    return base + min(REVIEW_EXTRA_MAX_MS, REVIEW_LINE_MS * max(0, len(changes) - REVIEW_FREE_LINES))


def apply(script, data):
    script['events'][data['index']:] = deepcopy(data['events'])
    script['meta'] = deepcopy(data['meta'])
    script['removed'] += deepcopy(data['removed'])
    script['nextDynamicId'] = data['nextDynamicId']


# ---------------------------------------------------------------- EventScheduleAgent input
RESOLVED = {  # Plain meaning of each resolution for the planner; it describes what happened, not what to do next.
    'signal': '{owner}已经回应，具体见记录里的消息或建议处理结果。',
    'timeout': '{owner}在限定时间内没有处理这个问题，按没有回复处理。',
    'skip': '{owner}不回复这个问题（扮演{owner}的真人选择了「当作没回复」）。',
}
STEP_MEANING = '这次没有新解决的剧本问题：操作员要推进剧情，上次规划之后{news}，具体见 interactions 和记录。'
STEP_NEWS = {'owner': '{owner}和小艺有了新的交互（给小艺发消息或处理小艺的建议）', 'npc': '有人物给{owner}发来了新消息'}


def decision(current, owner, planning=None):
    result = {k: deepcopy((current or {}).get(k)) for k in ('eventId', 'question', 'resolution')}
    by = (result['resolution'] or {}).get('by')
    if by in RESOLVED:
        result['meaning'] = RESOLVED[by].format(owner=owner)
    elif current is None and (planning or {}).get('trigger') == 'step':
        types = {r['type'] for r in planning.get('reasons') or []}
        news = [STEP_NEWS[k] for k, t in (('owner', {'owner_message', 'proposal_decided'}), ('npc', {'npc_message'})) if types & t]
        result['meaning'] = STEP_MEANING.format(news='；'.join(news or [STEP_NEWS['owner']])).format(owner=owner)
    return result


def delivered_message(state, event_id):
    """(timestamp, channel, text) of the message an NPC job delivered under `event_id`, found through its receipt
    (WeChat messageId) or its notification (sourceMessageId); the text is None when neither links it."""
    receipt = next((r for r in reversed(state['receipts']) if r['eventId'] == event_id), None) or {}
    ids = {receipt.get('messageId')} | {n.get('sourceMessageId') for n in state['notifications'] if n.get('eventId') == event_id}
    ids.discard(None)
    for chat in state['chats']:
        for message in chat['messages']:
            if message['id'] in ids:
                return message['timestamp'], '微信', message['content']
    sms = state.get('phoneApps', {}).get('sms', {})
    for messages in sms.get('messagesByConversationId', {}).values():
        for message in messages:
            if message['id'] in ids:
                return sms_ms(message['timestamp']), '短信', message['content']
    for mail in state['emails']:
        if mail.get('id') in ids:
            return mail['timestamp'], '邮件', '\n'.join(filter(None, [mail.get('subject'), mail.get('body')]))
    return receipt.get('timestamp'), None, None


def step_interactions(state, reasons, zone, bundle=None, people=None):
    """What changed since the last plan, for a plan started by 执行下一个 (ADR 0013): each owner message to 小艺 with
    小艺's final reply, each decided suggestion with what it proposed and what actually ran, and each message a
    script NPC wrote to the owner (who, when, what; the same message is also in the record)."""
    jobs = {j['id']: j for j in (bundle or {}).get('npcRuntime', {}).get('jobs', [])}
    inputs = {i['id']: i for i in state.get('inbox', [])}
    turns, proposals = {t['id']: t for t in state['turns']}, {p['id']: p for p in state['proposals']}
    items = []
    for reason in reasons or []:
        if reason['type'] == 'owner_message' and reason.get('turnId') in turns:
            turn = turns[reason['turnId']]
            entry = inputs.get(turn.get('inputId')) or {}
            items.append({'type': '主人对小艺说', 'time': local(entry['timestamp'], zone) if entry.get('timestamp') is not None else None,
                          'content': entry.get('content'), 'reply': turn.get('finalResponse'), 'proposalIds': turn.get('proposalIds', [])})
        elif reason['type'] == 'proposal_decided' and reason.get('proposalId') in proposals:
            proposal = proposals[reason['proposalId']]
            decided = proposal.get('decidedAt', proposal['createdAt'])
            items.append({'type': '主人处理了小艺的建议', 'time': local(decided, zone), 'proposalId': proposal['id'],
                          'summary': proposal.get('summary'), 'recommendation': proposal.get('recommendation'),
                          'decision': proposal.get('decision'), 'optionId': proposal.get('selectedOptionId'), 'status': proposal['status'],
                          'results': [{k: r.get(k) for k in ('method', 'params', 'status', 'error')} for r in proposal.get('actionResults', [])]})
        elif reason['type'] == 'npc_message' and reason.get('jobId') in jobs:
            job = jobs[reason['jobId']]
            at, channel, content = delivered_message(state, (job.get('event') or {}).get('id') or job['id'])
            items.append({'type': '人物发来消息', 'time': local(at, zone) if at is not None else None,
                          'who': reason['npcId'], 'name': (people or {}).get(reason['npcId'], {}).get('name'),
                          'channel': channel, 'content': content})
    return items


def world_record(bundle, state, config):
    """Complete, chronological record for the planner. Excludes the Assistant's rules, USER.md,
    MEMORY.md, reasoning, tool calls, briefings and follow-ups."""
    script, settings = state['script'], config['script']
    zone, people, owner = settings['timezone'], settings['people'], state['user']['name']
    index = state['index']
    names = {c['wxid']: c['name'] for c in state['contacts']}
    rows = []

    def row(stamp, kind, **values):
        rows.append({'at': stamp, 'time': local(stamp, zone), 'kind': kind, **values})

    delivered = {e['id'] for e in script['events'][:index]}
    for receipt in state['receipts']:
        if receipt['eventId'] in delivered:
            row(receipt['timestamp'], '剧本事件发生', eventId=receipt['eventId'], outcome=receipt.get('outcome'))
    for chat in state['chats']:
        for message in chat['messages']:
            if message.get('type', 'text') != 'text':
                continue
            mine = message['senderId'] == state['user']['wxid']
            row(message['timestamp'], '微信', direction=f'{owner} → {names.get(chat["id"], chat["id"])}' if mine
                else f'{names.get(message["senderId"], message.get("senderName", message["senderId"]))} → {owner}', content=message['content'])
    sms = state.get('phoneApps', {}).get('sms', {})
    for conversation in sms.get('conversations', []):
        for message in sms.get('messagesByConversationId', {}).get(conversation['id'], []):
            peer = conversation.get('sender', conversation['id'])
            if sms_ms(message['timestamp']) is None:
                continue
            row(sms_ms(message['timestamp']), '短信', direction=f'{owner} → {peer}' if message.get('isOutgoing') else f'{peer} → {owner}',
                content=message['content'])
    for mail in state['emails']:
        row(mail['timestamp'], '邮件', direction=f'{owner} → {mail.get("to")}' if mail['folder'] == 'sent' else f'{mail.get("fromName")} → {owner}',
            subject=mail.get('subject'), body=mail.get('body'))
    inputs = {i['id']: i for i in state.get('inbox', [])}
    for entry in inputs.values():
        if entry['kind'] == 'user_message':
            row(entry['timestamp'], f'{owner}对小艺说', content=entry['content'])
    for turn in state['turns']:
        if turn.get('finalResponse') and turn.get('inputId') in inputs:
            row(inputs[turn['inputId']]['timestamp'], '小艺的回复', content=turn['finalResponse'])
    for note in state['notifications']:
        if note.get('appId') == 'assistant' and note.get('kind') == 'update':
            row(note['timestamp'], '小艺发给主人的更新', title=note.get('title'), body=note.get('body'))
    for proposal in state['proposals']:
        row(proposal['createdAt'], '小艺的建议', proposalId=proposal['id'], eventId=proposal['eventId'],
            recommendation=proposal.get('recommendation'), actions=proposal.get('actions'), options=proposal.get('options', []))
        if proposal.get('decision'):
            row(proposal.get('decidedAt', proposal['createdAt']), '建议处理结果', proposalId=proposal['id'], decision=proposal['decision'],
                status=proposal['status'], results=[{k: r.get(k) for k in ('method', 'params', 'status', 'error')} for r in proposal.get('actionResults', [])])
        elif proposal['status'] == 'cancelled':
            row(proposal.get('resolvedAt', proposal['createdAt']), '建议已撤回', proposalId=proposal['id'])
    for entry in bundle['audit']:
        if entry['method'].startswith('calendar.events.'):
            row(entry['simulatedAt'], '日历变化', method=entry['method'], arguments=(entry['params'] or {}).get('arguments'))
    rows.sort(key=lambda r: r['at'])
    for item in rows:
        item.pop('at')
    notes = bundle.get('npcRuntime', {}).get('notes', {})

    def entry(event, happened):
        meta = script['meta'].get(event['id']) or {}
        return {'id': event['id'], 'happened': happened, **(meta.get('source') or author_from_event(event, people, zone)),
                'origin': meta.get('origin', 'author'), 'reason': meta.get('reason'), 'changes': meta.get('changes', [])}

    return {
        'now': local(state['time'], zone), 'owner': owner,
        'script': {'id': settings['id'], 'title': settings['title'],
                   'events': [entry(e, True) for e in script['events'][:index]] + [entry(e, False) for e in script['events'][index:]],
                   'removed': [{'id': r['event']['id'], 'reason': r['reason'], **r['meta']['source']} for r in script['removed']]},
        'people': {key: {'name': p['name'], 'channels': p['channels'], **({'email': p['email']} if 'email' in p else {}),
                         'persona': p['persona'], 'notes': p.get('notes', ''),
                         'privateNotes': [{'time': local(n['at'], zone), 'text': n['text']} for n in notes.get(key, [])]}
                   for key, p in people.items()},
        'decision': {**decision(script['await'], owner, script.get('planning')),
                     **({'interactions': step_interactions(state, script['planning'].get('reasons'), zone, bundle, people)}
                        if (script.get('planning') or {}).get('trigger') == 'step' else {})},
        # Calendar events store startTs/endTs (ms); before 2026-11-19 the planner got startAt/endAt as null.
        'calendar': [{'id': e.get('id'), 'title': e.get('title'),
                      'startAt': e.get('startAt') or (local(e['startTs'], zone) if e.get('startTs') is not None else None),
                      'endAt': e.get('endAt') or (local(e['endTs'], zone) if e.get('endTs') is not None else None),
                      'location': e.get('location')} for e in state.get('calendarEvents', [])],
        'record': rows,
    }


def external_result(result):
    """Shape and size checks for a plan result submitted by an external worker; the draft itself is
    re-validated by Runtime.script_plan_finish. Returns a copy with only the known fields."""
    if not isinstance(result, dict):
        raise ValueError('result must be an object')
    allowed = {'outcome', 'draft', 'summary', 'code', 'message', 'rounds', 'protocol', 'model', 'system', 'metrics'}
    if set(result) - allowed:
        raise ValueError('Unknown result fields: ' + ', '.join(sorted(set(result) - allowed)))
    if len(json.dumps(result, ensure_ascii=False)) > 600_000:
        raise ValueError('result is too large')
    out = {}
    for key, limit in (('protocol', 100), ('model', 200), ('system', 50_000)):
        if result.get(key) is not None:
            out[key] = text(result[key], key, limit)
    rounds = result.get('rounds', [])
    if not isinstance(rounds, list) or len(rounds) > 32 or not all(isinstance(r, dict) for r in rounds):
        raise ValueError('rounds must be a list of at most 32 objects')
    if len(json.dumps(rounds, ensure_ascii=False)) > 200_000:
        raise ValueError('rounds are too large')
    out['rounds'] = deepcopy(rounds)
    metrics = result.get('metrics')
    if metrics is not None:
        if not isinstance(metrics, dict) or len(json.dumps(metrics, ensure_ascii=False)) > 20_000:
            raise ValueError('metrics must be an object under 20 KB')
        out['metrics'] = deepcopy(metrics)
    outcome = result.get('outcome')
    if outcome == 'finish':
        draft = result.get('draft')
        if not isinstance(draft, dict) or type(draft.get('index')) is not int or not isinstance(draft.get('events'), list) \
                or not isinstance(draft.get('ops'), list):
            raise ValueError('draft must be the claimed draft object')
        out.update(outcome='finish', draft=deepcopy(draft), summary=text(result.get('summary'), 'summary', 1000).strip())
    elif outcome == 'failed':
        if result.get('code') not in FAILURE_CODES:
            raise ValueError('code must be one of: ' + ', '.join(sorted(FAILURE_CODES)))
        message = result.get('message', '')
        if not isinstance(message, str) or len(message) > 2000:
            raise ValueError('message must be a string of at most 2000 characters')
        out.update(outcome='failed', code=result['code'], message=message)
    else:
        raise ValueError('outcome must be finish or failed')
    return out
