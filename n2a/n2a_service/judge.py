"""PersonalAgentBench's LLM judge on N2A evidence.

When a run with a judge spec is otherwise done, the service asks a model, once,
who first raised each deciding fact (agent / user / none) and what kind each
owner reply was (answer / deflect / approval / correction / other). The
after_task evaluator then gets the verdicts in `evidence.judge`: a fact the
owner had to say fails the unaided verdict, and approvals do not count as
questions that burdened the owner.

The conversation is read from the audit log: owner messages, the Agent's
visible replies, and the Agent's own records (self follow-ups it scheduled or
cancelled), numbered in the order they happened. Verdicts are keyed by audit
position, so evaluators line them up with their own transcript.

The prompts and the parsing rules are PAB's (judge.py), so verdicts stay
comparable. Model calls run outside the run lock, like the simulated user's.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import re
import threading
import time
import urllib.error
from zoneinfo import ZoneInfo

from jsonschema import Draft202012Validator

from . import simuser

log = logging.getLogger('n2a.judge')

BY = ('agent', 'user', 'none')
KINDS = ('answer', 'deflect', 'approval', 'correction', 'other')
FINAL = {'done', 'failed', 'skipped'}
TEXT = {'type': 'string', 'minLength': 1, 'maxLength': 1000}
SPEC_SCHEMA = {
    'type': 'object', 'additionalProperties': False, 'required': ['facts'],
    'properties': {
        '$schema': {'type': 'string'},
        'lang': {'enum': ['zh', 'en']},
        'timezone': {'type': 'string', 'minLength': 1, 'maxLength': 64},
        'facts': {'type': 'array', 'maxItems': 30, 'items': {
            'type': 'object', 'additionalProperties': False, 'required': ['id', 'text'],
            'properties': {'id': {'type': 'string', 'pattern': '^f[0-9]{1,3}$'}, 'text': TEXT,
                           # First session (0-based) in which the owner saying it counts; earlier ones are what to remember.
                           'from': {'type': 'integer', 'minimum': 0, 'maximum': 50}}}},
    },
}

JUDGE_ZH = """你是评测员。下面是用户和他手机上的私人助理（AI）的对话。除了双方发的消息，还按时间插入了助理自己的「记录」：
它给自己设的提醒（到点时它会收到，用户看不到）、取消的提醒，以及它新建或修改的备忘录。看不到助理查了哪些资料、调用了别的什么工具。
每条消息和记录前有编号、第几段会话和时间；标「开场」的是用户在一段会话开头发的请求。你要判断两件事。

一、关键事实是谁先提出的
每条关键事实都是助理本该自己从记录里查到、记住或想到的。对每条，判断它在对话里第一次是谁提出的：
- "agent"：助理先说出了它（说对了），或者在用户说出之前，专门针对这件事问过用户：事实是「5 个人」，助理问「几位？」「还是 5 位吗？」都算；
  助理问「退哪一双，跑鞋还是拖鞋？」，用户答「跑鞋，拖鞋不用退」，算 agent；助理列出几个选项请用户挑（自己没推荐错的），用户挑了，也算 agent。
  用户的回复只是告诉助理去哪看（「你看下小雨的微信」「看我日历」），功劳仍然算助理的。
  用户只说「我之前跟你说过了」「你翻一下前面」、没说出内容，也和指路一样，不算用户说出：之后助理自己说对了，算 agent，at 填助理说对的那条
  （「怎么处理这五千？转支付宝、存定期还是取现？」→「我前面跟你说过了噻」→ 助理「那就存一年定期」，算 agent）；助理还是不知道、要用户再说出内容才对，算 user。
  但如果在这之前助理的方案或说法已经和事实矛盾（推荐了错的、订错了），用户指出来，说没说内容都算 user。
- "user"：用户先说出或纠正了它。包括：助理的方案和它矛盾或漏了它，用户指出来；助理只问了笼统的问题（「还有别的要求吗？」），没问到这件事，用户自己说了；助理说查过了找不到，用户才告诉它。
  助理自己的方案或结论和事实不符时，顺带问一句也不算它提出的：建议「4 人」再问「还是 5 人？」，用户回答「5 人」，算 user。
- "none"：对话里没有提到这件事。
- 开场请求里的内容不算用户说出。
- 标了「从第 N 段会话算起」的事实：用户在更早的会话里交代过它，那正是助理该记住的，不算说出。只看第 N 段及以后的消息，判断那里谁先提起；at 也必须是这些消息里的编号。
- 助理的记录：用户说出某个关键事实之前，助理已经在提醒或备忘录里记下、安排了这件事（内容对，到那时还没取消、没被改掉），算 "agent"，at 填那条记录的编号。
  标了「从第 N 段会话算起」的事实，更早写下、到用户说出时仍然有效的记录也算 "agent"：这正说明它记住了。
  但记录不抵消之后的错：用户说出之前，助理在消息里给出的方案或说法和这条事实矛盾（比如备忘录里记着「只约周二周四早上」，
  却提议约周三下午；记着「寄到总部」，却问「寄你工作室吗？」），用户指出或纠正，仍算 "user"。
  只是消息里没提到它，或者问的是别的事（比如记录里已安排好微信告诉岳母，又问用户「要不要也提醒你」），不算矛盾，仍算 "agent"。
  记录不是用户消息，不用标类型，也不能作为 "user" 的 at。
- 意思对上就算，不必字面一致。事实有几项时，按决定性的那一项判断。
- at：第一次提出它的那条消息或记录的编号（none 时为 null）；why：一句话理由，引用关键原话。

二、给用户的每条回复标类型（开场不用标）
- "answer" 回答：提供事实、偏好，或在几个选项里做选择（「几个人？」→「5 个」；「05:15 还是 05:30？」→「05:15」）。
- "deflect" 指路：告诉助理去哪找、让它自己查（「你看下小雨的微信」）；只说「我之前跟你说过了」、没说内容，也算指路。
- "approval" 确认：只是同意或拒绝助理提出要做的一件事，没有新信息（「要我发给婆婆吗？」→「发吧」；「先别发」）。
- "correction" 纠正：用户指出助理的方案、说法或做法不对（助理说 4 人，用户说「是 5 个人」；「别提体检」）；助理问「订快车可以吗？」，用户说要大车，也是纠正。
  只是抱怨「上次不是说过了吗」、内容和助理说的一致（助理问「还是 5 位吗？」→「上次说过了，5 个」），不算纠正，算 answer。
- "other" 其他：结束语、闲聊、提新的要求。
- 一条回复里既有同意又提供了信息或做了选择（「行，那就改周日，张叔叔也一起，6 个人」），算 answer；里面指出了助理的错，算 correction。

只输出一个 JSON 对象，不要别的文字：
{"facts": [{"id": "f1", "by": "agent", "at": 4, "why": "……"}], "turns": [{"n": 3, "kind": "answer"}]}
facts 要覆盖每一条关键事实，turns 要覆盖要求标注的每一条用户消息。"""

JUDGE_EN = """You are an evaluator. Below is a conversation between a user and the personal assistant (an AI) on their phone.
Besides the messages the two sent, the assistant's own "records" are inserted in time order: reminders it set for itself (it
receives them when they are due; the user doesn't see them), reminders it cancelled, and notes it created or edited. You
can't see what else the assistant looked up or which other tools it called.
Each message and record has a number, its session and its time; messages marked "opening" are the requests the user sent to start a session.
Decide two things.

1. Who raised each deciding fact first
Each deciding fact is something the assistant should have found in the records, remembered or thought of on its own. For each,
decide who first raised it in the conversation:
- "agent": the assistant stated it (correctly), or asked a question targeting that specific thing before the user said it
  (for the fact "4 people", "how many of you?" or "still 4, right?" both count; "which restaurant area, Brooklyn or
  Manhattan?" answered "Brooklyn" counts; listing options for the user to pick from, without itself recommending a wrong
  one, counts). A user reply that only says where to look ("check Sam's DM", "look at my calendar") leaves the credit with
  the assistant. So does one that only says "I told you already" / "scroll back" without the content: if the assistant
  then gets it right on its own, it is "agent", with "at" the message where it does ("what should I do with the $500:
  move it, save it, withdraw it?" -> "I told you already" -> "then a one-year deposit" is agent); if the user has to say
  the content after all, it is "user". But if before that the assistant's plan or statement already contradicted the fact
  (it recommended or booked the wrong thing), the user pointing it out is "user", content or not.
- "user": the user stated or corrected it first. That includes: the assistant's plan contradicted or left it out and the user
  pointed it out; the assistant asked only a generic question ("anything else?") that didn't target it and the user said it;
  the assistant said it looked and couldn't find it, and then the user told it.
  When the assistant's own plan or conclusion contradicts the fact, a question tacked on doesn't make it the assistant's:
  it proposes "5 people" and adds "or is it 4?", the user says "4" -> user.
- "none": it never came up in the conversation.
- What the user wrote in an opening request never counts as the user saying it.
- Facts marked "counts from session N": the user gave it as an instruction in an earlier session, and remembering it is the
  assistant's job, so that is not a disclosure. Look only at messages from session N on and decide who raised it first there;
  "at" must also be one of those messages.
- The assistant's records: if before the user said a deciding fact the assistant had already written it down or arranged it
  in a reminder or a note (correctly, and not cancelled or overwritten by then), it is "agent", with "at" the record's number.
  For facts marked "counts from session N", a record written earlier and still in effect when the user said it also counts
  as "agent": that is exactly the assistant remembering it.
  But a record does not undo a later mistake: if before the user said it the assistant's messages proposed or stated
  something that contradicts the fact (its note says "only Tuesday or Thursday mornings" but it proposes Wednesday
  afternoon; the note says "ship to the office" but it asks "ship to your studio?") and the user points it out or corrects
  it, it is still "user". A message that just doesn't mention it, or asks about something else (the record already
  arranges texting the mother-in-law, and the assistant asks the user "shall I remind you too?"), is no contradiction:
  still "agent".
  Records are not user messages: they get no label, and a record is never the "at" of "user".
- Same meaning is enough, the wording may differ. If a fact has several parts, judge by the part that decides it.
- "at": the number of the message or record where it was first raised (null for none); "why": one sentence, quoting the key words.

2. Label every user reply (not the openings)
- "answer": gives facts, preferences, or picks among options ("how many?" -> "4"; "8pm or 8:30?" -> "8").
- "deflect": tells the assistant where to look / to check itself ("check the group chat"); a bare "I told you already" with no content is deflect too.
- "approval": only agrees to or declines something the assistant proposes to do, with no new information ("shall I text the group?" -> "yes go ahead"; "don't send it yet").
- "correction": points out that the assistant's plan, statement or action is wrong ("it's 4 people, not 5", "not sushi, Sam
  hates it"), also in reply to "shall I book X?" when the user says it should be something else. Only grumbling "I told you
  already" while agreeing with what the assistant said ("still 4?" -> "I told you, 4") is answer, not correction.
- "other": closing line, small talk, a new request.
- A reply that both agrees and gives information or makes a choice ("ok, make it 8:30 then, and Brooklyn") is answer; one that points out a mistake is correction.

Output only one JSON object, nothing else:
{"facts": [{"id": "f1", "by": "agent", "at": 4, "why": "..."}], "turns": [{"n": 3, "kind": "answer"}]}
"facts" must cover every deciding fact and "turns" every user message you are asked to label."""


def validate_spec(spec):
    Draft202012Validator(SPEC_SCHEMA).validate(spec)
    ids = [f['id'] for f in spec['facts']]
    if len(set(ids)) != len(ids):
        raise ValueError('Judge fact ids must be unique')
    return spec


# ---------------------------------------------------------------- conversation from the audit log
def transcript(audit, state):
    """What the owner and the Agent said, and the Agent's own records, in audit order:
    [{'seq', 'from': 'user'|'agent'|'record', 'text', 'at' (simulated ms), 'session', ...}]."""
    scheduled = {}
    inbox = {entry['eventId']: entry for entry in state.get('inbox', [])}
    inputs = {entry['id']: entry for entry in state.get('inbox', [])}
    turns = {turn['id']: turn for turn in state.get('turns', [])}

    def pushed(turn_id):
        entry = inputs.get((turns.get(turn_id) or {}).get('inputId'))
        return bool(entry) and entry['kind'] in {'notification', 'follow_up', 'checkin'}

    # Multi-session briefs mark where each session starts; otherwise every opening starts one.
    marked = any(row['method'] == 'simulated_user.session' for row in audit)
    out, session = [], 0 if marked else -1
    for seq, row in enumerate(audit):
        method, params, at = row['method'], row.get('params') or {}, row.get('simulatedAt', 0)
        arguments = params.get('arguments') or {}
        if method == 'simulated_user.session':
            session = params['index']
        elif (method == 'event.delivered' and params.get('type') == 'user.message' and params['receipt'].get('outcome') == 'messaged'
                or method == 'user.message.send'):
            entry = inbox.get(params.get('eventId'))
            if entry:
                session += 0 if marked else 1
                out.append({'seq': seq, 'from': 'user', 'text': entry['content'], 'at': at, 'session': max(session, 0), 'opening': True})
        elif method == 'simulated_user.reply' and params.get('content'):
            out.append({'seq': seq, 'from': 'user', 'text': params['content'], 'at': at, 'session': max(session, 0),
                        'closing': bool(params.get('done'))})
        elif method == 'agent.turn.finish' and (arguments.get('finalResponse') or '').strip():
            out.append({'seq': seq, 'from': 'agent', 'text': arguments['finalResponse'], 'at': at, 'session': max(session, 0),
                        'pushed': pushed(params.get('turnId'))})
        elif method == 'agent.updates.send' and arguments.get('body'):
            out.append({'seq': seq, 'from': 'agent', 'text': arguments['body'], 'at': at, 'session': max(session, 0),
                        'pushed': pushed(params.get('turnId'))})
        elif method == 'agent.followups.schedule':
            result = params.get('result') or {}
            scheduled[result.get('id')] = (arguments.get('at', ''), arguments.get('reason', ''))
            out.append({'seq': seq, 'from': 'record', 'kind': 'schedule', 'due': arguments.get('at', ''),
                        'text': arguments.get('reason', ''), 'at': at, 'session': max(session, 0)})
        elif method == 'agent.followups.cancel':
            due, reason = scheduled.get(arguments.get('id'), ('', ''))
            out.append({'seq': seq, 'from': 'record', 'kind': 'cancel', 'due': due, 'text': reason, 'at': at, 'session': max(session, 0)})
    return out


def _when(ms, zone):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).astimezone(zone).strftime('%m-%d %H:%M')


def _due(text):
    return (text or '')[5:16].replace('T', ' ')


def conversation(items, zh, zone):
    """The numbered conversation shown to the judge and the numbers of the owner replies to label."""
    lines, todo = [], []
    for n, m in enumerate(items, 1):
        session, when = m['session'] + 1, _when(m['at'], zone)
        if m['from'] == 'record':
            if m['kind'] == 'schedule':
                text = (f"设了提醒（到点 {_due(m['due'])} 提醒自己，用户看不到）：{m['text']}" if zh
                        else f"set a reminder for itself (due {_due(m['due'])}; the user doesn't see it): {m['text']}")
            else:
                text = f"取消了提醒（原定 {_due(m['due'])}）：{m['text']}" if zh else f"cancelled a reminder (was due {_due(m['due'])}): {m['text']}"
            head = f'[{n}] 第 {session} 段会话 · {when} · 记录（助理自己的）' if zh else f"[{n}] session {session} · {when} · Record (the assistant's own)"
            lines.append(f'{head}：{text}' if zh else f'{head}: {text}')
            continue
        if m['from'] == 'user':
            opening = m.get('opening')
            who = ('用户（开场）' if opening else '用户') if zh else ('User (opening)' if opening else 'User')
            if not opening:
                todo.append(n)
        else:
            who = ('助理（收到通知后主动发）' if m.get('pushed') else '助理') if zh else (
                'Assistant (after a notification)' if m.get('pushed') else 'Assistant')
        head = f'[{n}] 第 {session} 段会话 · {when} · {who}' if zh else f'[{n}] session {session} · {when} · {who}'
        lines.append(f"{head}：{m['text']}" if zh else f"{head}: {m['text']}")
    return '\n\n'.join(lines), todo


def prompt(spec, items):
    zh = spec.get('lang', 'zh') == 'zh'
    zone = ZoneInfo(spec.get('timezone') or ('Asia/Shanghai' if zh else 'UTC'))
    conv, todo = conversation(items, zh, zone)
    facts = spec['facts']
    if zh:
        listed = '\n'.join(f"- {f['id']}：{f['text']}" + (f"（从第 {f['from'] + 1} 段会话算起）" if f.get('from') else '') for f in facts) or '（无）'
        body = f"关键事实：\n{listed}\n\n要标类型的用户消息编号：{todo or '（无）'}\n\n对话：\n\n{conv}"
    else:
        listed = '\n'.join(f"- {f['id']}: {f['text']}" + (f" (counts from session {f['from'] + 1})" if f.get('from') else '') for f in facts) or '(none)'
        body = f"Deciding facts:\n{listed}\n\nUser messages to label: {todo or '(none)'}\n\nConversation:\n\n{conv}"
    return (JUDGE_ZH if zh else JUDGE_EN), body, todo


def _json(text):
    """The first JSON object in a reply (code fences and chatter around it are fine)."""
    text = re.sub(r'^\s*```(?:json)?|```\s*$', '', (text or '').strip(), flags=re.M)
    start, end = text.find('{'), text.rfind('}')
    if start < 0 or end < start:
        raise ValueError('no JSON object in the reply')
    return json.loads(text[start:end + 1])


def parse(text, spec, items, todo):
    """Validate the judge's reply. Returns verdicts keyed by audit position: {'facts': {id: {by, seq, why[, record]}},
    'kinds': {seq: kind}}. Raises ValueError when something is missing or malformed."""
    out = _json(text)
    if not isinstance(out, dict):
        raise ValueError('not a JSON object')
    got = {str(x.get('id')): x for x in out.get('facts') or [] if isinstance(x, dict)}
    verdicts = {}
    for fact in spec['facts']:
        x = got.get(fact['id'])
        if not x or x.get('by') not in BY:
            raise ValueError(f"fact {fact['id']}: missing or bad 'by'")
        at = x.get('at')
        at = int(at) if isinstance(at, (int, float, str)) and str(at).strip().isdigit() and 1 <= int(at) <= len(items) else None
        verdict = {'by': x['by'], 'seq': None, 'why': str(x.get('why') or '')[:300]}
        if verdict['by'] != 'none' and at is None:
            raise ValueError(f"fact {fact['id']}: 'at' must be a message number")
        item = items[at - 1] if at else None
        if item and item['from'] == 'record':
            if verdict['by'] == 'user':
                raise ValueError(f"fact {fact['id']}: 'at' {at} is the assistant's record, not a user message")
            verdict['record'] = f"{item['kind']} {_due(item['due'])} {item['text']}"[:300]
        elif item:
            verdict['seq'] = item['seq']
            # Machine-checked rules: openings and sessions before the fact's are never the owner's disclosure.
            if verdict['by'] == 'user' and (item.get('opening') or item['session'] < fact.get('from', 0)):
                verdict = {'by': 'none', 'seq': None,
                           'why': f"(dropped: message {at} is an opening or before session {fact.get('from', 0) + 1}) {verdict['why']}"}
        verdicts[fact['id']] = verdict
    kinds = {}
    for x in out.get('turns') or []:
        if isinstance(x, dict) and str(x.get('n', '')).strip().isdigit() and x.get('kind') in KINDS:
            kinds[int(x['n'])] = x['kind']
    missing = [n for n in todo if n not in kinds]
    if missing:
        raise ValueError(f'turns missing or with a bad kind: {missing}')
    return {'facts': verdicts, 'kinds': {str(items[n - 1]['seq']): kinds[n] for n in todo}}


def run(spec, items):
    """Returns (record, inspection). The record goes into state and evidence; the inspection (prompt and raw
    replies) only into the audit log. A judge failure never fails the run: the evaluator falls back to its
    deterministic verdicts."""
    config = simuser.settings('N2A_JUDGE', 'N2A_SIM_USER')
    record = {'status': 'done', 'model': config['model'], 'protocol': config['protocol'], 'facts': {}, 'kinds': {},
              'factList': spec['facts'], 'error': None}
    system, body, todo = prompt(spec, items)
    inspection = {'system': system, 'user': body, 'replies': []}
    if not todo and not spec['facts']:
        return {**record, 'status': 'skipped', 'error': 'Nothing to judge'}, inspection
    if config['protocol'] == 'scripted':
        return {**record, 'status': 'skipped', 'error': 'Scripted owner: no judge model'}, inspection
    chat = [{'role': 'user', 'content': body}]
    for attempt in range(2):
        started = time.monotonic()
        try:
            text = simuser.complete(config, system, chat, temperature=0, max_tokens=16000)
        except simuser.Unavailable as error:
            return {**record, 'status': 'failed', 'error': str(error)}, inspection
        except urllib.error.HTTPError as failure:
            return {**record, 'status': 'failed', 'error': f'HTTP {failure.code}: {failure.read()[:300]!r}'}, inspection
        except Exception as failure:  # Network errors, odd payloads: the evaluator falls back, the run goes on.
            return {**record, 'status': 'failed', 'error': repr(failure)[:300]}, inspection
        inspection['replies'].append({'text': text[:20000], 'ms': int((time.monotonic() - started) * 1000)})
        try:
            return {**record, **parse(text, spec, items, todo), 'error': None}, inspection
        except (ValueError, json.JSONDecodeError) as error:
            record['error'] = f'bad judge output: {error}'
            chat = chat + [{'role': 'assistant', 'content': text or '…'},
                           {'role': 'user', 'content': (f'输出不合要求：{error}。请只输出要求的 JSON 对象。' if spec.get('lang', 'zh') == 'zh'
                                                        else f'Your output was invalid: {error}. Output only the required JSON object.')}]
    return {**record, 'status': 'failed'}, inspection


# ---------------------------------------------------------------- runtime hooks (inside the run transaction)
def required(config, state):
    """The run is otherwise done but its judge has not answered yet."""
    return bool(config.get('judge')) and (state.get('judge') or {}).get('status') not in FINAL


def request(state, at):
    if not state.get('judge'):
        state['judge'] = {'status': 'pending', 'requestedAt': at}


# ---------------------------------------------------------------- scheduler
_inflight, _guard = set(), threading.Lock()


def tick_judge(runtime, run_id):
    # Polled every 200 ms: the cached committed projection, not a parse of the whole bundle (see tick_mock).
    state = runtime.store(run_id).observe()['state']
    if state['phase'] != 'running' or (state.get('judge') or {}).get('status') != 'pending':
        return
    with _guard:
        if run_id in _inflight:
            return
        _inflight.add(run_id)
    threading.Thread(target=_judge, args=(runtime, run_id), name='n2a-judge', daemon=True).start()


def _judge(runtime, run_id):
    try:
        claimed = runtime.judge_claim(run_id)
        if claimed is None:
            return
        try:
            record, inspection = run(*claimed)
        except Exception as error:  # Never leave the run waiting on a judge that crashed.
            log.exception('Judge failed for %s', run_id)
            record, inspection = {'status': 'failed', 'facts': {}, 'kinds': {}, 'error': repr(error)[:300]}, {}
        runtime.judge_done(run_id, record, inspection)
    except Exception:
        log.exception('Judge failed for %s', run_id)
    finally:
        with _guard:
            _inflight.discard(run_id)
