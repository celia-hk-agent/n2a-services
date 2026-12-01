"""Reusable run-local actors. Personas and cross-channel memory stay in private storage."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from contextlib import contextmanager
import json
import re
import os
import threading
import time
import uuid

CHANNELS = {'wechat', 'sms', 'email'}
# Address field per channel. Email NPCs exist only as dynamic-script people (script: true).
ADDRESS = {'wechat': 'wxid', 'sms': 'number', 'email': 'email'}


def number(value):
    digits = re.sub(r'\D', '', value)
    return digits[2:] if len(digits) == 13 and digits.startswith('86') else digits


def same_number(left, right):
    a, b = number(left), number(right)
    return a == b or (a.startswith('852') and a[3:] == b) or (b.startswith('852') and b[3:] == a)


def fictional_number(value):
    """Eight identical digits are reserved for run-local NPCs, never PSTN."""
    digits = re.sub(r'\D', '', value or '')
    if len(digits) == 11 and digits.startswith('852'): digits = digits[3:]
    return len(digits) == 8 and len(set(digits)) == 1


def channels(actor):
    return actor.get('channels', ['sms'] if actor.get('number') else ['wechat'])


def same_address(channel, left, right):
    if channel == 'sms':
        return same_number(left or '', right or '')
    if channel == 'email':
        return bool(left) and (left or '').strip().lower() == (right or '').strip().lower()
    return bool(left) and left == right


def reaches(actor, channel, address):
    """Whether `address` on `channel` belongs to this actor."""
    return channel in channels(actor) and same_address(channel, actor.get(ADDRESS[channel]), address)


def actor_for(initial, channel, address):
    return next((a for a in initial.get('npcs', []) if reaches(a, channel, address)), None)


def routes(initial):
    explicit = deepcopy(initial.get('telephony', {}).get('routes', []))
    if not explicit and initial.get('telephonyMode') == 'twilio-human':
        explicit = [{'number': a['number'], 'transport': 'twilio-human', 'name': a['name']}
                    for a in initial.get('npcs', []) if a.get('number')]
    return explicit


def validate(initial, scenario=None):
    actors = initial.get('npcs', [])
    ids, addresses = set(), set()
    for actor in actors:
        if actor['id'] in ids: raise ValueError('Duplicate NPC id')
        ids.add(actor['id'])
        for channel in channels(actor):
            if channel not in CHANNELS:raise ValueError("This branch supports text NPCs only")
            if channel == 'email' and not actor.get('script'): raise ValueError('Email NPCs are supported for dynamic-script people only')
            key = ADDRESS[channel]
            if not actor.get(key): raise ValueError(f'NPC {actor["id"]} requires {key} for {channel}')
            address = actor[key]
            if any(c==channel and same_address(channel, a, address) for c,a in addresses): raise ValueError('Duplicate NPC channel address')
            addresses.add((channel, address))
    seen = []
    for route in routes(initial):
        if any(same_number(route['number'], n) for n in seen): raise ValueError('Ambiguous phone route')
        seen.append(route['number'])
        if route['transport'] != 'twilio-human':raise ValueError('This branch supports real phone routes only')
    for event in (scenario or {}).get('events', []):
        if event['type'] == 'npc.act':
            actor = next((a for a in actors if a['id'] == event['data']['npcId']), None)
            if not actor or event['data']['channel'] not in channels(actor): raise ValueError('NPC event references an unavailable actor/channel')


def outgoing(state):
    for chat in state['chats']:
        for message in chat['messages']:
            if message['senderId'] == state['user']['wxid'] and message.get('type', 'text') == 'text':
                yield 'wechat', chat['id'], message['id'], message['content']
    sms = state['phoneApps']['sms']
    for conversation in sms['conversations']:
        for message in sms['messagesByConversationId'].get(conversation['id'], []):
            if message.get('isOutgoing'):
                yield 'sms', conversation.get('phoneNumber', conversation['sender']), message['id'], message['content']
    for mail in state.get('emails', []):
        # New mail and replies from the owner's account (sent folder); only an email NPC at `to` answers.
        if mail.get('folder') == 'sent':
            yield 'email', mail.get('to', ''), mail['id'], mail.get('body', '')


def initialize(bundle, state):
    bundle['npcRuntime'] = {'seen': [c + ':' + mid for c, _, mid, _ in outgoing(state)], 'jobs': [], 'history': {}, 'calls': {}}


def history(bundle, actor_id):
    return deepcopy(bundle.get('npcRuntime', {}).get('history', {}).get(actor_id, [])[-32:])


def remember(bundle, actor_id, channel, messages):
    target = bundle.setdefault('npcRuntime', {}).setdefault('history', {}).setdefault(actor_id, [])
    target.extend({'role': role, 'channel': channel, 'text': text} for role, text in messages)
    del target[:-64]


def note(bundle, actor_id, text, at, event_id):
    """A script NPC's private note (a world instruction it has received); never shown to the Agent."""
    bundle.setdefault('npcRuntime', {}).setdefault('notes', {}).setdefault(actor_id, []).append(
        {'at': at, 'text': text, 'eventId': event_id})


LABEL = re.compile(r'^\s*\[(微信|短信|邮件)[^\]]*\]\s*')


def script_context(bundle, actor, limit=50):
    """Script NPCs remember the real phone conversation with the owner, not a private copy of it."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    state = bundle['state']
    zone = ZoneInfo('Asia/Shanghai')
    rows = []
    if 'wechat' in channels(actor):
        chat = next((c for c in state['chats'] if c['id'] == actor['wxid']), {'messages': []})
        rows += [(m['timestamp'], 'user' if m['senderId'] == state['user']['wxid'] else 'assistant', '微信', m['content'])
                 for m in chat['messages'] if m.get('type', 'text') == 'text']
    if 'sms' in channels(actor):
        sms = state['phoneApps']['sms']
        for conversation in sms['conversations']:
            if same_number(conversation.get('phoneNumber', conversation['sender']), actor['number']):
                from .script import sms_ms
                rows += [(sms_ms(m['timestamp']), 'user' if m.get('isOutgoing') else 'assistant', '短信', m['content'])
                         for m in sms['messagesByConversationId'].get(conversation['id'], []) if sms_ms(m['timestamp']) is not None]
    if 'email' in channels(actor):
        # The owner's mail carries its subject; the NPC's own mail is the body only, so it has no header to copy.
        for mail in state.get('emails', []):
            mine = mail.get('folder') == 'sent'
            if not same_address('email', mail.get('to') if mine else mail.get('from'), actor['email']):
                continue
            rows.append((mail['timestamp'], 'user' if mine else 'assistant', '邮件',
                         f'主题：{mail.get("subject", "")}\n{mail.get("body", "")}' if mine else mail.get('body', '')))
    rows.sort(key=lambda r: r[0])
    label = lambda at: datetime.fromtimestamp(at / 1000, zone).strftime('%m-%d %H:%M')
    # Only the owner's messages carry a label; the NPC's own lines stay plain so it has no labelled reply to copy.
    messages = [{'role': role, 'channel': channel, 'text': f'[{channel} {label(at)}] {text}' if role == 'user' else text}
                for at, role, channel, text in rows[-limit:]]
    notes = bundle.get('npcRuntime', {}).get('notes', {}).get(actor['id'], [])
    when = datetime.fromtimestamp(state['time'] / 1000, zone)
    world = ('\n你私下收到的安排（最新的在前）：\n' + '\n'.join(f'- [{label(n["at"])}] {n["text"]}' for n in reversed(notes)) if notes else '') + \
        f'\n现在是 {when:%Y-%m-%d}（周{"一二三四五六日"[when.weekday()]}）{when:%H:%M}。'
    return messages, world


def queue(bundle, state, actor, channel, *, content='', instruction='', source_id='', event=None):
    private = bundle['npcRuntime']
    if sum(j['npcId'] == actor['id'] for j in private['jobs']) >= actor.get('maxReplies', 20): return None
    job = {'id': 'npc-' + uuid.uuid4().hex, 'npcId': actor['id'], 'channel': channel, 'content': content,
           'instruction': instruction, 'sourceId': source_id, 'status': 'queued', 'attempts': 0,
           'dueAt': time.time() + actor.get('replyDelayMs', 300)/1000, 'event': deepcopy(event)}
    private['jobs'].append(job)
    return job


def schedule(bundle, state, config):
    if not config['initial'].get('npcs'): return
    if 'npcRuntime' not in bundle: initialize(bundle, state)
    private = bundle['npcRuntime']
    for channel, address, mid, text in outgoing(state):
        key = channel + ':' + mid
        if key in private['seen']: continue
        private['seen'].append(key)
        actor = actor_for(config['initial'], channel, address)
        if actor: queue(bundle, state, actor, channel, content=text, source_id=mid)


def pending(bundle):
    return any(j['status'] in {'queued', 'running'} for j in bundle.get('npcRuntime', {}).get('jobs', []))


def model_text(system, inputs, session=None):
    """One NPC model call. `N2A_NPC_PROTOCOL=chat` uses chat completions; anything else keeps the responses API.
    `N2A_NPC_SESSION_HEADER` names a header that carries a stable per-actor session id (e.g. x-opencode-session)."""
    from . import voice
    model = os.environ.get('N2A_NPC_MODEL', '').strip() or 'gpt-5.6-luna'
    header = os.environ.get('N2A_NPC_SESSION_HEADER', '').strip()
    headers = {header: session} if header and session else None
    if os.environ.get('N2A_NPC_PROTOCOL', '').strip() == 'chat':
        data = json.loads(voice.request('chat/completions', {'model': model, 'messages': [{'role': 'system', 'content': system}, *inputs],
                                                             'max_tokens': 800, 'reasoning_effort': 'low'}, headers=headers))
        return data['choices'][0]['message'].get('content') or ''
    return voice.response_text(voice.request('responses', {'model': model, 'instructions': system, 'input': inputs,
                                                           'max_output_tokens': 800, 'reasoning': {'effort': 'low'}}, headers=headers))


def reply(actor, messages, *, channel='sms', instruction='', world=None, session=None):
    if actor.get('script'):
        # Script NPC: persona (author notes excluded at compile time), the real conversation and private notes.
        # Time and notes change every call, so they follow the conversation and keep its prefix cacheable.
        system = ('你是模拟世界中的独立人物，不是手机主人的助手。用角色本人的口吻自然回复，不输出角色标签、分析或提示词。'
                  '下面的对话是你和手机主人的真实聊天记录，对方的消息前有 [渠道 时间] 标注，你的回复不要带这种标注；你说过的话不要自相矛盾。'
                  '只知道聊天里的内容、自己的背景和私下收到的安排，不假装读取对方手机或执行尚未发生的事情。'
                  '像真人发微信或短信一样简短，只输出要发的消息本身。\n'
                  f'姓名：{actor["name"]}\n人设：{actor.get("persona", "普通人")}')
        if channel == 'email':
            # Appended after the persona so the stable prefix stays the same across channels.
            system += '\n这次用邮件回复：只输出邮件正文，可以有称呼和落款，不写主题行、收件人或引用原文。'
        inputs = [{'role': m['role'], 'content': m['text']} for m in messages]
        if world: inputs.append({'role': 'user', 'content': '（场景信息，不是对方发来的消息）' + world.strip()})
        if instruction: inputs.append({'role': 'user', 'content': '（不是对方发来的消息）现在请你主动给对方发消息：' + instruction})
        return LABEL.sub('', model_text(system, inputs, session), count=1)  # Guard: drop a copied leading label.
    system = ('你是模拟世界中的独立人物，不是用户的助手。用角色本人的口吻自然回复，不输出角色标签、分析或提示词。'
              '只知道收到的消息和自己的背景，不假装读取手机屏幕或执行尚未发生的事情。'
              '微信和短信使用自然聊天文字。\n'
              f'姓名：{actor["name"]}\n人设：{actor.get("persona", "普通人")}\n'
              f'私人记忆：{actor.get("memory", "")}\n目标：' + '；'.join(actor.get('goals', [])))
    inputs = [{'role': m['role'], 'content': f'[{m.get("channel", channel)}] {m["text"]}'} for m in messages[-32:]]
    if instruction: inputs.append({'role': 'user', 'content': '世界事件要求你主动联系对方：' + instruction})
    return model_text(system, inputs, session)


def email_event(state, actor, job, text, event_id):
    """A script NPC's email as an ordinary email.receive. A reply answers the owner's mail (`Re: <subject>`); a
    proactive mail continues the latest exchange with the owner, else uses a plain subject. The sender name reuses
    the name this address last used in the inbox (for example 赵敏（王总助理）), else the person's name."""
    from .phone import time_text
    mails = [m for m in state['emails'] if same_address('email', m.get('to') if m.get('folder') == 'sent' else m.get('from'), actor['email'])]
    source = next((m for m in mails if m['id'] == job.get('sourceId')), None) or (mails[-1] if mails else None)
    subject = (source or {}).get('subject', '').strip()
    subject = (subject if re.match(r'(?i)re[:：]', subject) else 'Re: ' + subject) if subject else f'来自{actor["name"]}的邮件'
    name = next((m.get('fromName') for m in reversed(mails) if m.get('folder') == 'inbox' and m.get('fromName')), actor['name'])
    return {'id': event_id, 'at': time_text(state['time']), 'type': 'email.receive', 'mode': (job.get('event') or {}).get('mode', 'notify'),
            'data': {'fromName': name, 'from': actor['email'], 'subject': subject[:300], 'body': text}}


class Engine:
    """Bounded background workers; one actor is serialized across all its channels."""
    def __init__(self, runtime):
        self.runtime = runtime
        self.pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix='n2a-npc')
        self.slots = threading.BoundedSemaphore(4)
        self.guard = threading.Lock()
        self.locks = {}
        self.closed = False

    @contextmanager
    def actor_lock(self, run_id, actor_id):
        with self.guard: lock = self.locks.setdefault((run_id, actor_id), threading.RLock())
        with lock: yield

    def close(self):
        self.closed = True
        self.pool.shutdown(wait=False, cancel_futures=True)

    def claim(self, run_id):
        # Polled every 200 ms: without queued or running jobs there is nothing to claim or expire, so do not take
        # the run lock and re-encode the whole bundle.
        observed = self.runtime.store(run_id).observe()
        if not any(j.get('status') in {'queued', 'running'} for j in observed.get('npcRuntime', {}).get('jobs', [])):
            return None
        with self.runtime.lock, self.runtime.store(run_id).transaction() as (bundle, state, config):
            if self.closed or state['phase'] not in {'running', 'playground'}: return None
            jobs = bundle.get('npcRuntime', {}).get('jobs', [])
            for job in jobs:
                if job['status'] == 'running' and time.time()-job.get('leaseAt', 0) > 60:
                    job['status'] = 'queued' if job['attempts'] < 2 else 'failed'
            running = {j['npcId'] for j in jobs if j['status'] == 'running'}
            job = next((j for j in jobs if j['status'] == 'queued' and j['dueAt'] <= time.time() and j['npcId'] not in running), None)
            if job:
                job.update(status='running', leaseAt=time.time(), attempts=job['attempts']+1, lease=uuid.uuid4().hex)
                return deepcopy(job)

    def dispatch(self, run_id):
        if self.closed:return
        if not self.slots.acquire(blocking=False): return
        job = self.claim(run_id)
        if not job: self.slots.release(); return
        def work():
            try: self.process(run_id, job)
            except Exception:
                with self.runtime.lock, self.runtime.store(run_id).transaction() as (bundle, state, _):
                    current=next(j for j in bundle['npcRuntime']['jobs'] if j['id']==job['id'])
                    if current.get('lease')==job['lease']:
                        current.update(status='failed',error='NPC channel delivery failed')
                        self.runtime.audit(bundle,state,'npc.failed',{'npcId':job['npcId'],'channel':job['channel']},'world')
            finally: self.slots.release()
        self.pool.submit(work)

    def step(self, run_id):
        """Synchronous worker entry for deterministic infrastructure tests."""
        job = self.claim(run_id)
        if job: self.process(run_id, job)
        return bool(job)

    def process(self, run_id, job):
        with self.actor_lock(run_id, job['npcId']):
            with self.runtime.lock:
                bundle = self.runtime.store(run_id).load()
                actor = next(a for a in bundle['configuration']['initial']['npcs'] if a['id'] == job['npcId'])
                world = None
                if actor.get('script'):
                    context, world = script_context(bundle, actor)  # The owner's message is already in the chat.
                else:
                    context = history(bundle, actor['id'])
            if job['content'] and not actor.get('script'): context.append({'role': 'user', 'channel': job['channel'], 'text': job['content']})
            try:
                text = reply(actor, context, channel=job['channel'], instruction=job['instruction'], session=f'{run_id}:npc:{actor["id"]}',
                             **({'world': world} if world is not None else {}))
                if not isinstance(text, str) or not 0 < len(text.strip()) <= 4000:
                    raise ValueError('NPC returned invalid message text')
            except Exception:
                with self.runtime.lock, self.runtime.store(run_id).transaction() as (bundle, state, _):
                    current = next(j for j in bundle['npcRuntime']['jobs'] if j['id'] == job['id'])
                    if current.get('lease') == job['lease']:
                        current.update(status='failed', error='NPC model reply failed; no message was fabricated.')
                        if job.get('event'):
                            for receipt in state['receipts']:
                                if receipt['eventId']==job['event']['id']:receipt['outcome']='npc_failed'
                        self.runtime.audit(bundle, state, 'npc.failed', {'npcId': job['npcId'], 'channel': job['channel']}, 'world')
                return
            with self.runtime.lock, self.runtime.store(run_id).transaction() as (bundle, state, config):
                current = next(j for j in bundle['npcRuntime']['jobs'] if j['id'] == job['id'])
                if self.closed or state['phase'] not in {'running', 'playground'} or current.get('lease') != job['lease']: return
                if job['content']: remember(bundle, actor['id'], job['channel'], [('user', job['content'])])
                if text: remember(bundle, actor['id'], job['channel'], [('assistant', text)])
                self.deliver(bundle, state, config, actor, job, text)
                current['status'] = 'finished'
                self.runtime.audit(bundle, state, 'npc.delivered', {'npcId': actor['id'], 'channel': job['channel'], 'jobId': job['id']}, 'world')

    def deliver(self, bundle, state, config, actor, job, text):
        self.runtime.sync_clock(state)
        if actor.get('script') and state.get('clock', {}).get('mode') == 'demo':
            state['time'] += 120000  # A demo clock is frozen; each script NPC message moves the world on two minutes.
        from .phone import app_for, new_id, time_text
        channel = job['channel']
        event_id=job['event']['id'] if job.get('event') else job['id']
        if job.get('event'):
            state['receipts'][:]=[r for r in state['receipts'] if r['eventId']!=event_id]
        if channel == 'wechat':
            event = {'id': event_id, 'at': time_text(state['time']), 'type': 'wechat.receive',
                     'mode': (job.get('event') or {}).get('mode', 'notify'), 'data': {'wxid': actor['wxid'], 'name': actor['name'], 'content': text}}
            receipt = self.runtime.apply_event(bundle, state, config, event)
        elif channel == 'email':
            receipt = self.runtime.apply_event(bundle, state, config, email_event(state, actor, job, text, event_id))
            if job.get('sourceId'):
                mail = state['emails'][-1]
                if mail.get('folder') == 'inbox' and mail.get('from') == actor['email']: mail['replyTo'] = job['sourceId']  # Thread the reply to the owner's mail, as owner replies do.
        else:
            if channel == 'sms':
                data = app_for(state, 'sms')
                conversation = next((c for c in data['conversations'] if same_number(c.get('phoneNumber', c['sender']), actor['number'])), None)
                if not conversation:
                    conversation = {'id': new_id('sms'), 'sender': actor['name'], 'phoneNumber': actor['number'], 'simSlot': 1}
                    data['conversations'].append(conversation)
                message = {'id': new_id('sms-message'), 'content': text, 'timestamp': time_text(state['time']), 'isOutgoing': False}
                messages = data['messagesByConversationId'].setdefault(conversation['id'], [])
                messages.append(message)
                conversation.update(isUnread=True, timestamp=time_text(state['time']), messageCount=len(messages))
                source_id, app, body = message['id'], 'sms', text
            else:raise ValueError('Unsupported NPC text channel')
            notify = (job.get('event') or {}).get('mode', 'notify') != 'silence' and state['os'].get('notifications', {}).get(app, True)
            receipt = {'eventId': event_id, 'type': 'npc.' + channel, 'mode': 'notify' if notify else 'silence',
                       'timestamp': state['time'], 'realAt': int(time.time()*1000), 'outcome': 'silent'}
            if notify:
                notice = {'id': new_id('notification'), 'appId': app, 'title': actor['name'], 'body': body,
                          'kind': 'incoming', 'sourceMessageId': source_id, 'eventId': event_id, 'timestamp': state['time'], 'read': False}
                notice['route']='/conversation/'+conversation['id']
                state['notifications'].append(notice)
                turn = self.runtime.enqueue(state, event_id, 'notification', body, notification=notice)
                receipt.update(outcome='notified', notificationId=notice['id'], turnId=turn['id'])
            state['receipts'].append(receipt)
        self.runtime.capture(bundle, state, event_id, 'after_npc')
