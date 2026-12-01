"""LLM-simulated phone owner: answers the Agent's replies from a private brief.

The brief is task-author data frozen with the package and never exposed to the
Agent. It follows PersonalAgentBench's user model: the owner does not volunteer
preferences; `knows` facts are also in the records (the first answer only says
where to look), `hidden` facts exist only in the owner's head. A reply ending
with <DONE> closes the conversation until the Agent speaks up proactively
again (after a notification or a follow-up).

Model calls run outside the run lock, in a scheduler-started thread. Credentials
come from the service environment at runtime and are never stored in run files.
"""
from __future__ import annotations

from copy import deepcopy
import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
import uuid

from jsonschema import Draft202012Validator

log = logging.getLogger('n2a.simuser')

DONE = '<DONE>'
TEXT = {'type': 'string', 'minLength': 1, 'maxLength': 4000}
REPLY = {'type': 'object', 'additionalProperties': False, 'required': ['text'],
         'properties': {'text': TEXT, 'done': {'type': 'boolean'}}}
FACTS = {'type': 'array', 'items': TEXT, 'maxItems': 50}
# Offline validation and tests (N2A_SIM_USER_PROTOCOL=scripted): replies in order.
SCRIPTED = {'type': 'array', 'items': REPLY, 'maxItems': 50}
SESSION = {
    'type': 'object', 'additionalProperties': False, 'required': ['goal'],
    'properties': {
        # The scenario event that starts this session (any type; a user.message is also its opening).
        'eventId': {'type': 'string', 'minLength': 1, 'maxLength': 100, 'pattern': '^[a-zA-Z0-9_-]+$'},
        'goal': TEXT, 'knows': FACTS, 'hidden': FACTS,
        'maxTurns': {'type': 'integer', 'minimum': 1, 'maximum': 50},
        'keepHistory': {'type': 'boolean'},
        'scriptedReplies': SCRIPTED,
    },
}
BRIEF_SCHEMA = {
    'type': 'object', 'additionalProperties': False,
    'required': ['name', 'profile'],
    'oneOf': [{'required': ['goal'], 'not': {'required': ['sessions']}}, {'required': ['sessions'], 'not': {'required': ['goal']}}],
    'properties': {
        '$schema': {'type': 'string'},
        'lang': {'enum': ['zh', 'en']},
        'name': {'type': 'string', 'minLength': 1, 'maxLength': 100},
        'profile': TEXT, 'goal': TEXT,
        # With sessions: facts for every session; each session adds its own.
        'knows': FACTS, 'hidden': FACTS,
        'maxTurns': {'type': 'integer', 'minimum': 1, 'maximum': 50},
        'minutesPerReply': {'type': 'integer', 'minimum': 0, 'maximum': 120},
        'scriptedReplies': SCRIPTED,
        # Several sessions (PAB multi-session tasks): the first starts with the run, each later one with its eventId.
        'sessions': {'type': 'array', 'minItems': 1, 'maxItems': 20, 'items': SESSION},
    },
}

USER_ZH = """你在扮演{name}：{profile}
你正在用手机上的私人助理（AI）。下面「助理」说的话是它发给你的消息，你用{name}的口吻回复。

这次你想让助理办的事（你自己的想法）：
{goal}

你知道、记录里也查得到的信息（「——」后面是它在哪）：
{knows}

只有你自己知道、记录里查不到的信息（助理问到相关的事才说，不要主动讲）：
{hidden}

- 助理第一次问到「记录里也查得到」的事，只告诉它大概去哪找（谁说的、在哪个 App），不要说内容；它说查过了还是找不到，再直接告诉它。
- 上面两部分都没写到的、你账户里（消息、邮件、日历、备忘录等）的细节，你都记不清了。助理问到这些，就说你记不清了、让它自己查；不要猜在哪里。

规则：
- 说话像真人发微信：简短、口语，一次一两句。不要替助理出主意，不要列清单。
- 助理问你问题，就回答被问到的那部分；没问的不要补充。
- 你自己不会去操作任何 App（不取消、不转账、不发消息），需要做的都让助理做；也不要说你已经做了。
- 你不是来检查助理的：不要追问它查没查某个地方、做没做某一步，也不要提醒它还有什么没做。它说办好了，你就接受。
- 助理要你确认的，按你的想法确认或拒绝。
- 助理的安排和上面两部分里的信息冲突时，可以纠正它，只说相关的那一条。其他方面你看不出对错，不要纠正，也不要自己推断出上面没有写的新要求。
- 助理说事情办好了、或者已经没什么要你做的，就简短回一句并在末尾加上 <DONE>。如果你这句话里还要让助理去做什么，就不要加 <DONE>。助理一直在原地打转（连续两次没有进展）也加 <DONE> 结束。
- 只输出你要发的那条消息本身（要结束时末尾加 <DONE>）。"""

USER_EN = """You are playing {name}: {profile}
You are using the personal assistant (an AI) on your phone. What the "Assistant" says below is its message to you; reply as {name}.

What you want the assistant to get done this time (your own thoughts):
{goal}

Things you know that are also in the records (after "——" is where they are):
{knows}

Things only you know, not in any record (say them only if the assistant asks about that topic; never volunteer them):
{hidden}

- The first time the assistant asks about something that is also in the records, only tell it roughly where to look (who said it, which app); don't state the content. If it says it checked and still can't find it, then tell it directly.
- Any other details in your accounts (messages, email, calendar, notes...) that are in neither list above, you don't remember. If the assistant asks about them, say you don't remember and it should check; don't guess where.

Rules:
- Text like a real person: short and casual, one or two sentences. Don't suggest solutions or write lists.
- Answer only what you are asked; don't add things you weren't asked about.
- You don't operate any app yourself (no cancelling, paying or messaging); anything that needs doing, ask the assistant. Never say you did it yourself.
- You are not reviewing the assistant: don't ask whether it checked something or did some step, and don't remind it of anything left to do. If it says it's done, accept that.
- When the assistant asks you to confirm something, confirm or decline according to what you want.
- If the assistant's plan conflicts with something in the two lists above, you may correct it, mentioning only the relevant point. You can't tell whether anything else is right, so don't correct it, and don't invent new requirements that aren't written above.
- When the assistant says it's done or there is nothing left for you to do, reply briefly and end your message with <DONE>. If your message still asks the assistant to do something, don't add <DONE>. If it is going in circles (two replies in a row without progress), also end with <DONE>.
- Output only the message you would send (ending with <DONE> if you are finishing)."""


def validate_brief(brief, events=()):
    """`events`: the scenario's event IDs; every later session must start at one of them, in order."""
    Draft202012Validator(BRIEF_SCHEMA).validate(brief)
    sessions = brief.get('sessions', [])
    if sessions and 'eventId' in sessions[0]:
        raise ValueError('The first simulated-user session starts with the run; it has no eventId')
    order = list(events)
    starts = [s.get('eventId') for s in sessions[1:]]
    if any(s not in order for s in starts):
        raise ValueError('Every later simulated-user session needs the eventId of a scenario event')
    if [order.index(s) for s in starts] != sorted(order.index(s) for s in starts) or len(set(starts)) != len(starts):
        raise ValueError('Simulated-user sessions must start at distinct events in scenario order')
    return brief


def session_brief(brief, index):
    """The brief the owner answers with in session `index`: shared facts plus the session's own."""
    if not brief.get('sessions'):
        return brief
    session = brief['sessions'][index]
    out = {key: value for key, value in brief.items() if key != 'sessions'}
    out.update(goal=session['goal'], knows=brief.get('knows', []) + session.get('knows', []),
               hidden=brief.get('hidden', []) + session.get('hidden', []), scriptedReplies=session.get('scriptedReplies', []))
    if 'maxTurns' in session:
        out['maxTurns'] = session['maxTurns']
    return out


def initial_state():
    return {'open': False, 'turns': 0, 'history': [], 'requests': [], 'scriptedUsed': 0, 'session': 0}


def system_prompt(brief):
    zh = brief.get('lang', 'zh') == 'zh'
    bullets = lambda items: '\n'.join(f'- {x}' for x in items) if items else ('（无）' if zh else '(none)')
    return (USER_ZH if zh else USER_EN).format(name=brief['name'], profile=brief['profile'].strip(),
                                               goal=brief['goal'].strip(), knows=bullets(brief.get('knows', [])),
                                               hidden=bullets(brief.get('hidden', [])))


def messages(brief, history):
    """The owner model's view: its own messages are `assistant`, the Agent's are `user`."""
    zh = brief.get('lang', 'zh') == 'zh'
    out = []
    for item in history:
        if item['role'] == 'owner':
            if not out or out[-1]['role'] == 'assistant':
                out.append({'role': 'user', 'content': '（你打开助理，发出下面这条消息）' if zh else '(You open the assistant and send this message.)'})
            out.append({'role': 'assistant', 'content': item['content']})
        else:
            label = '助理：' if zh else 'Assistant: '
            if out and out[-1]['role'] == 'user':
                out[-1]['content'] += '\n\n' + label + item['content']
            else:
                out.append({'role': 'user', 'content': label + item['content']})
    return out


def own_turn(text):
    """Keep only the owner's message: models sometimes go on to write the Assistant's next turn."""
    text = text.strip()
    match = re.search(r'(^|\n)\s*(user\s*)?(助理|Assistant)\s*[:：]', text)
    return text[:match.start()].strip() if match else text


# ---------------------------------------------------------------- runtime hooks (inside the run transaction)
def start_session(state, config, event_id):
    """The scenario event `event_id` starts a later session: the owner now answers with its brief, its reply
    budget starts again and, as in PAB, the conversation is open (the Agent's next reply gets an answer).
    Returns the session index, or None."""
    sim, brief = state.get('simulatedUser'), (config.get('simulatedUser') or {}).get('brief') or {}
    index = next((i for i, s in enumerate(brief.get('sessions', [])) if i and s.get('eventId') == event_id), None)
    if sim is None or index is None:
        return None
    keep = brief['sessions'][index].get('keepHistory')
    sim.update(session=index, open=True, turns=0, scriptedUsed=0, history=sim['history'] if keep else [])
    return index


def owner_said(state, content, opens=True):
    sim = state.get('simulatedUser')
    if sim is None:
        return
    sim['history'].append({'role': 'owner', 'content': content, 'timestamp': state['time']})
    if opens:  # A new owner request starts a conversation with its own reply budget.
        sim.update(open=True, turns=0)


def agent_replied(state, config, turn, text, source_kind):
    """Record what the owner sees from this turn and queue a reply when the conversation is open."""
    sim = state.get('simulatedUser')
    if sim is None:
        return None
    updates = [n['body'] for n in state['notifications'] if n.get('kind') == 'update' and n.get('sourceTurnId') == turn['id']]
    shown = '\n\n'.join(part for part in [text.strip(), *updates] if part)
    if not shown:
        return None
    sim['history'].append({'role': 'agent', 'content': shown, 'timestamp': state['time'], 'turnId': turn['id']})
    if source_kind in {'notification', 'follow_up', 'checkin'}:
        sim['open'] = True  # A proactive message re-opens the conversation.
    brief = session_brief(config['simulatedUser']['brief'], sim.get('session', 0))
    if not sim['open'] or sim['turns'] >= brief.get('maxTurns', 10):
        return None
    request = {'id': 'simreply-' + uuid.uuid4().hex, 'turnId': turn['id'], 'status': 'pending', 'createdAt': state['time']}
    sim['requests'].append(request)
    return request


def waiting(state):
    sim = state.get('simulatedUser')
    return bool(sim) and any(r['status'] in {'pending', 'inflight'} for r in sim['requests'])


# ---------------------------------------------------------------- model client
class Unavailable(RuntimeError):
    pass


def settings(*prefixes):
    """Model endpoint from the first prefix that sets each value (N2A_SIM_USER_* by default), then the Agent's own."""
    def pick(name, fallback=''):
        return next((os.environ[key] for key in (f'{p}_{name}' for p in prefixes or ('N2A_SIM_USER',)) if os.environ.get(key)), fallback)
    env = os.environ.get
    return {'protocol': pick('PROTOCOL', 'responses'),
            'model': pick('MODEL') or env('MODEL_NAME', ''),
            'baseUrl': (pick('BASE_URL') or env('OPENAI_BASE_URL', '')).rstrip('/'),
            'apiKey': pick('API_KEY') or env('OPENAI_API_KEY', ''),
            'timeout': float(pick('TIMEOUT_SEC', '120')),
            # Header name carrying a stable per-conversation id, for gateways that route/cache by it (x-opencode-session).
            'sessionHeader': pick('SESSION_HEADER')}


def post(url, headers, body, timeout):
    request = urllib.request.Request(url, json.dumps(body).encode(), {'Content-Type': 'application/json', 'User-Agent': 'n2a-service/1.0', **headers})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())


def complete(config, system, chat, temperature=None, max_tokens=2048):
    protocol = config['protocol']
    tuning = {} if temperature is None else {'temperature': temperature}
    if not config['model'] or not config['baseUrl'] or not config['apiKey']:
        raise Unavailable('Simulated user model, base URL or API key is not configured')
    if protocol == 'responses':
        data = post(config['baseUrl'] + '/responses', {'Authorization': 'Bearer ' + config['apiKey']},
                    {'model': config['model'], 'instructions': system, 'input': chat, **tuning}, config['timeout'])
        if isinstance(data.get('output_text'), str):
            return data['output_text']
        return ''.join(part.get('text', '') for item in data.get('output', []) if item.get('type') == 'message'
                       for part in item.get('content', []) if part.get('type') == 'output_text')
    if protocol == 'chat':
        data = post(config['baseUrl'] + '/chat/completions', {'Authorization': 'Bearer ' + config['apiKey']},
                    {'model': config['model'], 'messages': [{'role': 'system', 'content': system}, *chat], **tuning}, config['timeout'])
        return data['choices'][0]['message'].get('content') or ''
    if protocol == 'anthropic':
        base = config['baseUrl'].removesuffix('/v1')
        data = post(base + '/v1/messages', {'x-api-key': config['apiKey'], 'anthropic-version': '2023-06-01'},
                    {'model': config['model'], 'system': system, 'messages': chat, 'max_tokens': max_tokens, **tuning}, config['timeout'])
        return ''.join(block.get('text', '') for block in data.get('content', []) if block.get('type') == 'text')
    raise Unavailable('Unknown N2A_SIM_USER_PROTOCOL: ' + protocol)


def generate(brief, history, scripted_used):
    """Returns (text, done, meta). Transient endpoint errors are retried; persistent ones raise Unavailable."""
    config = settings()
    if config['protocol'] == 'scripted':
        replies = brief.get('scriptedReplies', [])
        if scripted_used < len(replies):
            item = replies[scripted_used]
            return item['text'], bool(item.get('done')), {'protocol': 'scripted'}
        return ('好的，谢谢。' if brief.get('lang', 'zh') == 'zh' else 'Great, thanks.'), True, {'protocol': 'scripted'}
    system, chat = system_prompt(brief), messages(brief, history)
    error = None
    for attempt in range(4):
        started = time.monotonic()
        try:
            raw = complete(config, system, chat)
        except Unavailable:
            raise
        except urllib.error.HTTPError as failure:
            error = f'HTTP {failure.code}: {failure.read()[:300]!r}'
            if failure.code in {401, 402, 403, 404}:
                break
        except (urllib.error.URLError, TimeoutError, OSError, ValueError, KeyError, IndexError) as failure:
            error = repr(failure)[:300]
        else:
            own = own_turn(raw)
            text = own.replace(DONE, '').strip()
            if text or DONE in own:
                meta = {'protocol': config['protocol'], 'model': config['model'], 'ms': int((time.monotonic() - started) * 1000)}
                if own != raw.strip():
                    meta['raw'] = raw[:4000]
                return text, DONE in own, meta
            error = 'Empty simulated user reply'
        time.sleep(min(30, 2 ** attempt))
    raise Unavailable('Simulated user unavailable: ' + str(error))


# ---------------------------------------------------------------- scheduler
_inflight, _guard = set(), threading.Lock()


def tick_simulated_user(runtime, run_id):
    # Polled every 200 ms: the cached committed projection, not a parse of the whole bundle (see tick_mock).
    state = runtime.store(run_id).observe()['state']
    sim = state.get('simulatedUser')
    if not sim or state['phase'] not in {'running', 'playground'}:
        return
    request = next((r for r in sim['requests'] if r['status'] == 'pending'), None)
    if request is None:
        return
    with _guard:
        if (run_id, request['id']) in _inflight:
            return
        _inflight.add((run_id, request['id']))
    threading.Thread(target=_respond, args=(runtime, run_id, request['id']), name='n2a-simuser', daemon=True).start()


def _respond(runtime, run_id, request_id):
    try:
        claimed = runtime.simulated_user_claim(run_id, request_id)
        if claimed is None:
            return
        brief, history, used = claimed
        try:
            text, done, meta = generate(brief, history, used)
        except Unavailable as error:
            runtime.simulated_user_failed(run_id, request_id, str(error))
            return
        runtime.simulated_user_reply(run_id, request_id, text, done, meta)
    except Exception:
        log.exception('Simulated user reply failed for %s', run_id)
    finally:
        with _guard:
            _inflight.discard((run_id, request_id))


def snapshot_inputs(config, state, request_id):
    sim = state['simulatedUser']
    request = next((r for r in sim['requests'] if r['id'] == request_id), None)
    if request is None or request['status'] != 'pending':
        return None
    request['status'] = 'inflight'
    return deepcopy(session_brief(config['simulatedUser']['brief'], sim.get('session', 0))), deepcopy(sim['history']), sim['scriptedUsed']
