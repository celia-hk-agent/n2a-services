"""EventScheduleAgent: after each decision point (or a manual step after owner interactions with 小艺 or new NPC messages), rewrites the not-yet-happened part of a demo script.

Runs in a scheduler-started thread outside the run lock. Tool calls only edit a
thread-local `script.Draft`; the runtime re-validates and commits the whole
draft in one transaction (`Runtime.script_plan_finish`). Limits: 90 s real time,
8 model rounds, 3 added events. Any failure keeps the original remaining script.
Credentials come from the service environment and are never logged.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.error

from . import simuser
from .script import Draft, KINDS

log = logging.getLogger('n2a.scheduler')

# Measured 2026-11-18: one deepseek-v4.1-flash round on the demo input takes about 20-48 s, so 20 s could not finish a plan.
LIMIT_SECONDS, MAX_ROUNDS = 90, 8
# Claude (protocol `anthropic`): thinking is on by default on current models and counts toward max_tokens, so a
# non-streaming round leaves room for it. N2A_SCHEDULER_EFFORT becomes output_config.effort; unset sends nothing.
EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max')
ANTHROPIC_MAX_TOKENS = 16000
clock = time.monotonic

SYSTEM = """你是这场 demo 的 EventScheduleAgent，负责模拟手机之外的世界接下来会发生什么。

## 背景
这是一场现场演示。手机主人{owner}由真人扮演；小艺是{owner}的手机助手，由另一个 AI 扮演；其他人物由 NPC 扮演，NPC 按人设和自己知道的信息说话。
剧本是作者按一种预想写好的一串事件。演示要让人看到：{owner}的决定不同，世界的反应就不同；小艺在其中帮{owner}处理。
每当{owner}就剧本里的一个问题做了决定（或超时、或选择不处理），或者操作员推进剧情时{owner}刚和小艺有过新的交互、或有人物给{owner}发来了新消息，剧本暂停，系统调用你一次。你根据实际发生的事调整还没发生的事件，让接下来的世界真实、连贯。

## 输入（JSON）
- now：现在的模拟时间。
- decision：这次调用的原因。question 是刚解决的问题（没有问题时为空），meaning 用白话说明发生了什么，resolution 是原始记录；操作员推进剧情时另有 interactions：上次规划之后{owner}和小艺的交互（对小艺说的话和小艺的回复、处理过的建议及实际执行结果），以及人物发给{owner}的新消息。
- record：到现在为止实际发生的事，按时间排列。判断事实只看这里。
- script.events：整个剧本。happened=true 的已经发生，不能改；happened=false 的还没发生，可以改。notes 是作者写给你的意图，人物看不到；changes 是之前的规划改过什么；must_keep=true 的事件不能删。
- people：人物。persona 是人设；notes 是作者意图；privateNotes 是这个人私下已经知道的安排。
- calendar：{owner}的日程。

## 怎么做
1. 弄清事实：结合 decision 和 record，{owner}实际做了什么、对谁说了什么、有什么没做。
2. 推演人物：逐个想受影响的人物。按他的人设、目标和他知道的信息（他看得到的消息、privateNotes），他接下来自然会做什么？他自己说过要做的事有没有兑现？剧本里缺了这样的反应就加上；剧本写的反应不再合理就改。
3. 兑现承诺：record 里人物亲口说过要在某个时间前做完或答复的事（例如“下午 2 点前发你”），如果那个时间在 now 之后、不晚于剧本最后一条事件，到时他自然会告诉{owner}结果，而剧本里还没有事件覆盖，就加一条这个人的 npc 事件，时间在承诺的时间或之前，instruction 让他按人设说明结果（做完了，或只做完一部分、差什么、为什么）。已有事件覆盖了、他已经兑现了、或事情已经取消或不再需要，就不加。不要从别人的话或你的推测里推出承诺。
4. 把握分寸：反应要符合这个人的身份、和{owner}的关系、事情有多急、当时是什么时间；同一件事催过一次，不会隔几个小时又催。只加真正需要的事件，宁少勿滥。
5. 核对剩下的事件：逐条看未发生的事件是否和事实矛盾，包括时间说法（日期、星期、“今天”“明天”按这条事件自己的时间算）、谁知道什么、已经约定或已经改变的安排。矛盾就改，只改矛盾的部分，原文里其余的关键事实和说法保留，不整段重写；整件事不再成立就删（must_keep 只能改，不能删）。
6. 仍然合理的事件保持原样，不为了有变化而改；“不改”也应当是推演之后的结论。
7. 在同一轮里一次调用所有修改工具，最后一条修改之后直接接着调用 script_finish 提交，不用等返回值；不要改一条、等一次结果。

## 边界
- 不替小艺做事：发现冲突、提醒{owner}、起草回复、汇总信息是小艺的工作，世界事件不能代劳。例如提醒类事件不能替{owner}说出他还没看的邮件内容。
- 不针对小艺：不要为了配合或刁难小艺而改变世界。
- 不替{owner}做决定：人物可以追问、催促、表态，但不能替{owner}答应或拒绝；{owner}还没定下来的事（去不去、几点、在哪），事件里不能写成已经定了。
- 不编造：人物说的话和事件内容要有来源（人设、剧本、已发生的事），不要凭空添加新的安排、地点、原因或人物。
- 守住剧情骨架：作者写在事件里的关键事实（时间、地点、数字、谁定了什么）只有在和已发生的事矛盾时才改；不要因为人设里的偏好、你自己的推测或“之后可能会变”去改。
- 心里话不外露：人设里的偏好和底线是这个人心里的打算，对方问到或谈到时才会说；不要让人物在主动发的消息里提前亮出来。
- 新写的文字里，日期、星期和“今天”“明天”同样按这条事件自己的时间算，写之前核对一遍。
- 关键信息（时间、地点、数字）写成固定原话；需要接上前文、语气随情况变化的消息，用 npc 事件写 instruction，由 NPC 按人设自己说。
- 只改未发生的事件；新加或改动的事件时间不能早于 now；单次最多新增 3 条。

## 工具
工具只改一份草稿，每次调用立即检查并返回结果；调用 script_finish 后系统再整体检查一遍，通过才生效，失败则保留原剧本。
- script_event_add：参数 {{"event": 作者格式事件, "reason": 原因}}。id 由系统分配（D01、D02……）。event 的字段见工具说明，例如 {{"event": {{"time": "YYYY-MM-DDTHH:MM", "kind": "npc", "who": "人物键", "channel": "wechat", "instruction": "让这个人主动说什么"}}, "reason": "……"}}。只写用到的字段，不写值为 null 的字段。
- npc 事件到时间一定会让这个人发出一条消息（send:false 时只写进他的 privateNotes，不发消息）。instruction 只写这个人要表达的意思，不加标签、私人笔记或写给系统的说明，不能写“如果……就不发”；拿不准到那时情况会不会变，就写清楚不同情况下他分别怎么说。
- script_event_update：参数 {{"id": 事件 id, "changes": {{要改的字段: 新值}}, "reason": 原因}}。只写要改的字段，值为 null 表示删除该字段；可以改时间。
- script_event_remove：参数 {{"id": 事件 id, "reason": 原因}}。
- script_finish：参数 {{"summary": 一句话说明改了什么、为什么}}。不需要改也要调用并说明理由。
- 返回值只用来发现错误：成功是 {{"ok": true, …, "pending": 当前所有未发生的事件}}，失败是 {{"ok": false, "error": 原因}}。同一轮里只要有调用失败，script_finish 会被拒绝；成功的修改已经生效，下一轮只按 error 重做失败的那条，再调用 script_finish。
- reason 和 summary 会显示给看演示的人，写清楚这条改动对应哪件已发生的事。

思考要简短：不要复述剧本、人物或记录，也不要逐条罗列没有问题的事件；只记下发现的问题和打算怎么改，然后直接调用工具。"""

EVENT = {'type': 'object', 'description': (
    '作者格式事件。公共字段：time（YYYY-MM-DDTHH:MM，剧本时区）、kind、silent、must_keep、notes、'
    'await{question, resolved_when:[{owner_replied: 人物键}|{proposal_decided: 事件 id}]}。'
    'wechat/sms: from(人物键), body；email: from(人物键，该人物要有 email 渠道；可另写 from_name 改显示名) 或 from_name 加 from_address, subject, body；'
    'notification: app, title, body；checkin: text；npc: who(人物键), channel(wechat/sms/email，须是该人物的渠道), instruction, send(默认 true，false 只写入该人物的私人笔记)。'),
    'properties': {
        **{key: {'type': 'string'} for key in ('time', 'from', 'from_name', 'from_address', 'subject', 'body',
                                               'app', 'title', 'text', 'who', 'instruction', 'notes')},
        'kind': {'type': 'string', 'enum': sorted(KINDS)},
        'channel': {'type': 'string', 'enum': ['wechat', 'sms', 'email']},
        **{key: {'type': 'boolean'} for key in ('silent', 'must_keep', 'send')},
        'await': {'type': 'object', 'properties': {
            'question': {'type': 'string'},
            'resolved_when': {'type': 'array', 'items': {'anyOf': [
                {'type': 'object', 'properties': {key: {'type': 'string'}}, 'required': [key], 'additionalProperties': False}
                for key in ('owner_replied', 'proposal_decided')]}},
        }, 'required': ['question', 'resolved_when'], 'additionalProperties': False},
    }, 'required': ['time', 'kind'], 'additionalProperties': False}
CHANGES = {'type': 'object', 'properties': {
    key: {'anyOf': [schema, {'type': 'null'}]} for key, schema in EVENT['properties'].items()
}, 'additionalProperties': False}
TOOLS = {
    'script.event.add': ('新增一条未发生的事件（单次规划最多 3 条），id 由系统分配。',
                         {'type': 'object', 'properties': {'event': EVENT, 'reason': {'type': 'string'}}, 'required': ['event', 'reason']}),
    'script.event.update': ('修改一条未发生的事件；changes 是要改的作者格式字段，值为 null 表示删除该字段。',
                            {'type': 'object', 'properties': {'id': {'type': 'string'}, 'changes': CHANGES, 'reason': {'type': 'string'}},
                             'required': ['id', 'changes', 'reason']}),
    'script.event.remove': ('删除一条未发生、非 must_keep 的事件。',
                            {'type': 'object', 'properties': {'id': {'type': 'string'}, 'reason': {'type': 'string'}}, 'required': ['id', 'reason']}),
    'script.finish': ('提交本次规划；不需要修改也要调用。通常和本次的修改调用放在同一轮里，排在最后。summary 用一句话说明改了什么、为什么。',
                      {'type': 'object', 'properties': {'summary': {'type': 'string'}}, 'required': ['summary']}),
}
# Function names may not contain dots on the model side; the contract names stay internal.
ALIASES = {name.replace('.', '_'): name for name in TOOLS}


class Failed(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


def provider_error(error):
    """Only the provider's short error type/code: bodies may echo credentials or prompt content."""
    try:
        detail = json.loads(error.read(65536)).get('error')
    except Exception:
        return ''
    tags = [str(detail[key])[:60] for key in ('type', 'code') if detail.get(key)] if isinstance(detail, dict) else []
    return f" ({', '.join(tags)})" if tags else ''


def prompt(claim):
    return ('下面是剧本、人物和到目前为止发生的所有事（JSON）。happened=false 的事件还没发生，可以修改。\n\n'
            + json.dumps(claim['world'], ensure_ascii=False, indent=1))


# ---------------------------------------------------------------- protocols
class Conversation:
    """One protocol's request/response shape for function calling."""

    def __init__(self, config, system, user, session=None):
        self.config, self.system, self.session = config, system, session
        self.protocol = config['protocol']
        if self.protocol not in {'responses', 'chat', 'anthropic'}:
            raise simuser.Unavailable('Unknown EventScheduleAgent protocol: ' + self.protocol)
        if not config['model'] or not config['baseUrl'] or not config['apiKey']:
            raise simuser.Unavailable('EventScheduleAgent model, base URL or API key is not configured')
        effort = config.get('effort') or ''
        if effort and effort not in EFFORTS:
            raise simuser.Unavailable(f'Unsupported N2A_SCHEDULER_EFFORT {effort!r}; use one of: ' + ', '.join(EFFORTS))
        self.options = {'output_config': {'effort': effort}} if effort and self.protocol == 'anthropic' else {}
        self.items = [{'role': 'user', 'content': user}]

    def tools(self):
        rows = [(alias, *TOOLS[name]) for alias, name in ALIASES.items()]
        if self.protocol == 'responses':
            # Author events contain kind-specific optional fields and updates may delete
            # them with null; Responses strict inference must not require every field.
            return [{'type': 'function', 'name': n, 'description': d, 'parameters': p, 'strict': False} for n, d, p in rows]
        if self.protocol == 'chat':
            return [{'type': 'function', 'function': {'name': n, 'description': d, 'parameters': p}} for n, d, p in rows]
        return [{'name': n, 'description': d, 'input_schema': p} for n, d, p in rows]

    def headers(self, auth):
        # One stable id per run lets gateways such as OpenCode Go route and prompt-cache every round and plan together.
        header = self.config.get('sessionHeader')
        return {**auth, header: self.session} if header and self.session else auth

    def ask(self, timeout):
        """One model round -> (text, [(call id, model tool name, raw arguments)])."""
        config, auth = self.config, self.headers({'Authorization': 'Bearer ' + self.config['apiKey']})
        if self.protocol == 'responses':
            data = simuser.post(config['baseUrl'] + '/responses', auth, {'model': config['model'], 'instructions': self.system,
                                'input': self.items, 'tools': self.tools()}, timeout)
            output = data.get('output', [])
            # Reasoning models reject a function_call sent back without its reasoning item, so keep every output item.
            self.items += output
            text = ''.join(p.get('text', '') for i in output if i.get('type') == 'message' for p in i.get('content', []) if p.get('type') == 'output_text')
            return text, [(i['call_id'], i['name'], i.get('arguments') or '{}') for i in output if i.get('type') == 'function_call']
        if self.protocol == 'chat':
            data = simuser.post(config['baseUrl'] + '/chat/completions', auth, {'model': config['model'], 'tools': self.tools(),
                                'messages': [{'role': 'system', 'content': self.system}, *self.items]}, timeout)
            message = data['choices'][0]['message']
            # DeepSeek-style reasoning_content is sent back within the tool loop, as its thinking mode expects.
            self.items.append({k: v for k, v in message.items() if k in {'role', 'content', 'tool_calls', 'reasoning_content'}})
            return message.get('content') or '', [(c['id'], c['function']['name'], c['function'].get('arguments') or '{}') for c in message.get('tool_calls') or []]
        base = config['baseUrl'].removesuffix('/v1')
        data = simuser.post(base + '/v1/messages', self.headers({'x-api-key': config['apiKey'], 'anthropic-version': '2023-06-01'}),
                            {'model': config['model'], 'system': self.system, 'messages': list(self.items), 'tools': self.tools(),
                             'max_tokens': ANTHROPIC_MAX_TOKENS, **self.options}, timeout)
        content = data.get('content', [])
        # Append-only and unchanged: thinking blocks (with their signatures) must come back exactly as returned.
        self.items.append({'role': 'assistant', 'content': content})
        return (''.join(b.get('text', '') for b in content if b.get('type') == 'text'),
                [(b['id'], b['name'], b.get('input') or {}) for b in content if b.get('type') == 'tool_use'])

    def answer(self, results):
        """Feed tool results [(call id, json text)] back; a round without calls gets a reminder instead."""
        if not results:
            self.items.append({'role': 'user', 'content': '请用工具修改剧本，最后调用 script_finish（不需要修改也要调用）。'})
        elif self.protocol == 'responses':
            self.items += [{'type': 'function_call_output', 'call_id': i, 'output': out} for i, out in results]
        elif self.protocol == 'chat':
            self.items += [{'role': 'tool', 'tool_call_id': i, 'content': out} for i, out in results]
        else:
            self.items.append({'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': i, 'content': out} for i, out in results]})


# ---------------------------------------------------------------- loop
def execute(draft, name, arguments):
    if name == 'script.event.add':
        return draft.add(arguments.get('event'), arguments.get('reason'))
    if name == 'script.event.update':
        return draft.update(arguments.get('id'), arguments.get('changes'), arguments.get('reason'))
    if name == 'script.event.remove':
        return draft.remove(arguments.get('id'), arguments.get('reason'))
    raise ValueError('Unknown tool: ' + str(name))


def plan(claim, config=None):
    """Returns the result passed to Runtime.script_plan_finish; never raises for model/validation problems."""
    config = config or {**simuser.settings('N2A_SCHEDULER', 'N2A_SIM_USER'), 'effort': os.environ.get('N2A_SCHEDULER_EFFORT', '').strip()}
    system = SYSTEM.format(owner=claim['owner'])
    meta = {'protocol': config['protocol'], 'model': config.get('model') or None, 'system': system}
    if config['protocol'] == 'scripted':
        return {**meta, 'outcome': 'finish', 'draft': claim['draft'], 'summary': '离线模式：未修改剧本', 'rounds': []}
    draft = Draft.load(claim['script'], claim['draft'], claim['nowSim'], claim['people'], claim['zone'])
    rounds, started = [], clock()
    try:
        conversation = Conversation(config, system, prompt(claim), session=f"{claim.get('runId') or claim['planId']}:event-schedule-agent")
        while len(rounds) < MAX_ROUNDS:
            remaining = LIMIT_SECONDS - (clock() - started)
            if remaining <= 0:
                raise Failed('timeout', f'超过 {LIMIT_SECONDS} 秒仍未完成')
            record = {'round': len(rounds) + 1, 'calls': []}
            rounds.append(record)
            try:
                text, calls = conversation.ask(min(remaining, config.get('timeout') or remaining))
            except urllib.error.HTTPError as error:
                raise Failed('model', f'HTTP {error.code}' + provider_error(error))
            except (TimeoutError, urllib.error.URLError, OSError) as error:
                if clock() - started >= LIMIT_SECONDS:
                    raise Failed('timeout', f'超过 {LIMIT_SECONDS} 秒仍未完成')
                raise Failed('model', repr(error)[:300])
            except (KeyError, IndexError, TypeError, ValueError) as error:
                raise Failed('model', 'Invalid model response: ' + repr(error)[:300])
            record['text'] = text[:4000]
            results, failed = [], False
            for call_id, alias, raw in calls:
                name = ALIASES.get(alias, alias)
                entry = {'tool': name, 'modelName': alias}
                record['calls'].append(entry)
                try:
                    arguments = raw if isinstance(raw, dict) else json.loads(raw)
                    entry['arguments'] = arguments
                    if not isinstance(arguments, dict):
                        raise ValueError('Tool arguments must be an object')
                    if name == 'script.finish':
                        if failed:  # Otherwise the summary could describe an edit that was rejected.
                            raise ValueError('同一轮里有工具调用失败，请先根据错误修正，再调用 script_finish')
                        summary = arguments.get('summary')
                        if not isinstance(summary, str) or not summary.strip():
                            raise ValueError('summary is required')
                        entry['result'] = {'ok': True}
                        return {**meta, 'outcome': 'finish', 'draft': draft.data, 'summary': summary.strip()[:1000], 'rounds': rounds}
                    output = {'ok': True, **execute(draft, name, arguments), 'pending': draft.view()}
                except (ValueError, TypeError) as error:
                    output, failed = {'ok': False, 'error': str(error)}, True
                entry['result' if output['ok'] else 'error'] = output if output['ok'] else output['error']
                results.append((call_id, json.dumps(output, ensure_ascii=False)))
            conversation.answer(results)
            if clock() - started >= LIMIT_SECONDS:
                raise Failed('timeout', f'超过 {LIMIT_SECONDS} 秒仍未完成')
        raise Failed('rounds', f'{MAX_ROUNDS} 轮内没有调用 script.finish')
    except Failed as failure:
        return {**meta, 'outcome': 'failed', 'code': failure.code, 'message': failure.message, 'rounds': rounds}
    except simuser.Unavailable as error:
        return {**meta, 'outcome': 'failed', 'code': 'model', 'message': str(error), 'rounds': rounds}


# ---------------------------------------------------------------- scheduler
_inflight, _guard = set(), threading.Lock()
EXTERNAL = 'external'


def external():
    """N2A_SCHEDULER_PROTOCOL=external: a worker outside the service claims and submits plans over the API."""
    return os.environ.get('N2A_SCHEDULER_PROTOCOL', '').strip() == EXTERNAL


def tick_scheduler(runtime, run_id):
    if external():
        return  # The plan stays `running` for script.plan.claim; tick() still closes it after STUCK_MS.
    # Polled every 200 ms: the cached committed projection, not a parse of the whole bundle (see tick_mock).
    state = runtime.store(run_id).observe()['state']
    planning = (state.get('script') or {}).get('planning') or {}
    if state['phase'] not in {'running', 'playground'} or planning.get('status') != 'running':
        return
    with _guard:
        if (run_id, planning['id']) in _inflight:
            return
        _inflight.add((run_id, planning['id']))
    threading.Thread(target=run_plan, args=(runtime, run_id, planning['id']), name='n2a-scheduler-agent', daemon=True).start()


def run_plan(runtime, run_id, plan_id):
    try:
        try:
            claim = runtime.script_plan_claim(run_id, plan_id)
        except Exception as error:
            log.exception('EventScheduleAgent input failed for %s', run_id)
            return runtime.script_plan_finish(run_id, plan_id, {'outcome': 'failed', 'code': 'model', 'rounds': [],
                                              'message': 'EventScheduleAgent input error: ' + repr(error)[:300]})
        if claim is None:
            return None
        try:
            result = plan(claim)
        except Exception as error:  # Never leave a plan running because of a bug in the loop.
            log.exception('EventScheduleAgent failed for %s', run_id)
            result = {'outcome': 'failed', 'code': 'model', 'message': 'EventScheduleAgent error: ' + repr(error)[:300], 'rounds': []}
        return runtime.script_plan_finish(run_id, plan_id, result)
    except Exception:
        log.exception('EventScheduleAgent plan %s failed for %s', plan_id, run_id)
    finally:
        with _guard:
            _inflight.discard((run_id, plan_id))
