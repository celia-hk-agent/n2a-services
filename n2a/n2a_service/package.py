"""Validate and freeze all task inputs before creating any experiment state."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime
import hashlib
import json
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker
from .events import mode
from .calendar import normalize_event
from . import judge, npc, phone, simuser, npcs, observations, script as scripts

SCHEMAS = Path(__file__).resolve().parents[1] / "task_packages/schemas"


def timestamp(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("Timestamp requires a timezone")
    return int(parsed.timestamp() * 1000)


def unique(items, key, label):
    values = [item[key] for item in items]
    if len(set(values)) != len(values):
        raise ValueError(f"Duplicate {label}")
    return set(values)


def migrate_feishu_seed(initial, clock):
    """Import the old fixture shape once; new state has only phoneApps.feishu."""
    legacy = initial.pop('feishu', None)
    if legacy is None:
        return
    apps = initial.setdefault('apps', {})
    if 'feishu' in apps:
        raise ValueError('Feishu seed must have one authoritative source')
    owner = legacy['selfId']
    owner_name = apps.get('wechat', {}).get('user', {}).get('name', '我')
    chats = []
    ids = set()
    message_ids = set()
    for chat in legacy['chats']:
        if chat['id'] in ids:
            raise ValueError('Duplicate Feishu chat')
        ids.add(chat['id'])
        messages = []
        for message in chat['messages']:
            at = timestamp(message['at'])
            if at > clock or message['id'] in message_ids:
                raise ValueError('Invalid Feishu history')
            message_ids.add(message['id'])
            messages.append({'id': message['id'], 'senderId': message['senderId'],
                             'senderName': message['sender'], 'content': message['content'],
                             'timestamp': at, 'isSelf': message['senderId'] == owner})
        chats.append({'id': chat['id'], 'title': chat['name'], 'messages': messages, 'unread': 0})
    apps['feishu'] = {'user': {'id': owner, 'name': owner_name}, 'chats': chats}


def load_package(entry: Path):
    entry = entry.resolve()
    root = entry.parent
    files = {"task.json": entry.read_bytes()}
    task = json.loads(files["task.json"])

    def read(relative):
        path = (root / relative).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError(f"Task reference escapes package or does not exist: {relative}")
        content = path.read_bytes()
        if len(content) > 8 * 1024 * 1024:
            raise ValueError("Task file is too large")
        files[relative] = content
        return content

    def validate(value, schema):
        spec = json.loads((SCHEMAS / schema).read_text())
        Draft202012Validator(spec, format_checker=FormatChecker()).validate(value)

    validate(task, "task.schema.json")
    initial = json.loads(read(task["environment"]["initialState"]))
    raw_scenario = read(task["script"] if task.get("script") else task["scenario"])
    if len(raw_scenario) > 65536:
        raise ValueError("Scenario exceeds 64 KiB")
    # Older uploaded packages may retain the removed calendar account field.
    for event in initial.get("apps", {}).get("calendar", {}).get("events", []):
        event.pop("calendarAccount", None)
    migrate_feishu_seed(initial, timestamp(task["environment"]["initialTime"]))
    validate(initial, "initial-state.schema.json")
    script = None
    if task.get("script"):
        # Dynamic demo script: author YAML compiles to an ordinary v2 scenario plus frozen script config.
        import yaml
        try:
            document = yaml.safe_load(raw_scenario.decode("utf-8"))
        except yaml.YAMLError as error:
            raise ValueError(f"Invalid script YAML: {error}") from error
        contacts = initial["apps"].get("wechat", {}).get("contacts", [])
        scenario, script, people = scripts.compile_script(document, contacts, timestamp(task["environment"]["initialTime"]))
        if {a["id"] for a in initial.get("npcs", [])} & {a["id"] for a in people}:
            raise ValueError("Script people duplicate initial_state NPC ids")
        initial["npcs"] = initial.get("npcs", []) + people
    else:
        scenario = json.loads(raw_scenario)
    validate(scenario, "scenario.schema.json")
    npcs.validate(initial, scenario)
    context = {key: read(task["agentContext"][key]).decode("utf-8") for key in ("user", "memory")}
    simulated = None
    if task.get("simulatedUser"):
        # Private owner brief: frozen with the run, never part of the Agent context.
        simulated = {"brief": simuser.validate_brief(json.loads(read(task["simulatedUser"]["brief"])),
                                                       [event["id"] for event in scenario["events"]])}
    # Private judge spec (deciding facts), likewise never part of the Agent context.
    judge_spec = judge.validate_spec(json.loads(read(task["judge"]["spec"]))) if task.get("judge") else None
    if task.get("evaluation"):
        read(task["evaluation"]["script"])
        evaluator_dir = (root / task["evaluation"]["script"]).parent
        for module in sorted(evaluator_dir.glob('*.py')):
            read(str(module.relative_to(root)))

    initial_time = timestamp(task["environment"]["initialTime"])
    seen = set()
    previous = initial_time
    for event in scenario["events"]:
        if event["id"] in seen or not set(event.get("dependsOn", [])) <= seen:
            raise ValueError("Event IDs must be unique and dependencies must refer to earlier events")
        current = timestamp(event["at"])
        if current < previous:
            raise ValueError("Event times must not precede initialization or earlier events")
        if event['type'] == 'user.proposal.decide' and event['data']['target']['eventId'] not in seen:
            raise ValueError('Decision target must reference an earlier event')
        for value in event["data"].values():
            if isinstance(value, str) and not value.strip():
                raise ValueError("Event data cannot contain blank strings")
        if event["type"] == "wechat.receive" and event["data"].get("wxid") in {
                c["wxid"] for c in initial["apps"].get("wechat", {}).get("contacts", []) if "members" in c}:
            raise ValueError("Scenario messages into a WeChat group are not supported yet")
        previous = current
        seen.add(event["id"])
    execution = task.setdefault("execution", {})
    execution.setdefault("replyMode", "approval")
    execution.setdefault("timeoutMs", 300000)
    execution.setdefault("agentTurnTimeoutMs", 60000)
    execution.setdefault("waitForPendingProposals", True)
    execution.setdefault('decisionFeedback', True)
    execution.setdefault("completionEventIds", [e["id"] for e in scenario["events"] if mode(e) != 'silence'])
    if not set(execution["completionEventIds"]) <= seen:
        raise ValueError("completionEventIds references an unknown event")
    if not set(task.get("evaluation", {}).get("eventIds", [])) <= seen:
        raise ValueError("evaluation.eventIds references an unknown event")

    apps = initial["apps"]
    wc = apps.get("wechat", {"user": {"wxid": "owner", "name": "User"}, "contacts": [], "chats": [], "moments": []})
    people = unique(wc["contacts"], "wxid", "contact")
    owner = wc["user"]["wxid"]
    if owner in people:
        raise ValueError("Owner must not also be a contact")
    people.add(owner)
    unique(wc["chats"], "id", "chat")
    groups = {}
    for contact in wc["contacts"]:
        if "members" in contact:
            members = {m["wxid"]: m["name"] for m in contact["members"]}
            if len(members) != len(contact["members"]) or owner in members or contact["wxid"] in members:
                raise ValueError("Group members must be unique and exclude the owner and the group itself")
            groups[contact["wxid"]] = members
    message_ids = []
    dated = []
    for chat in wc["chats"]:
        if chat["id"] not in people - {owner}:
            raise ValueError("Chat references unknown contact")
        for message in chat["messages"]:
            if message["senderId"] not in {owner, *groups.get(chat["id"], {chat["id"]: None})}:
                raise ValueError("Message sender does not belong to the chat")
            message_ids.append(message)
            dated.append(message)
    unique(message_ids, "id", "message")
    unique(wc["moments"], "id", "moment")
    comments = []
    for moment in wc["moments"]:
        if moment["wxid"] not in people or not set(moment.get("likedBy", [])) <= people:
            raise ValueError("Moment references unknown person")
        dated.append(moment)
        for comment in moment.get("comments", []):
            if comment["wxid"] not in people or timestamp(comment["at"]) < timestamp(moment["at"]):
                raise ValueError("Invalid moment comment")
            comments.append(comment)
            dated.append(comment)
    unique(comments, "id", "comment")
    email = apps.get("email", {"account": {"name": wc["user"]["name"], "address": "owner@example.com"}, "messages": []})
    unique(email["messages"], "id", "email")
    emails = {mail["id"]: mail for mail in email["messages"]}
    for mail in emails.values():
        if mail["folder"] == "inbox" and mail["to"] != email["account"]["address"]:
            raise ValueError("Inbox recipient differs from owner")
        if mail["folder"] == "sent" and mail["from"] != email["account"]["address"]:
            raise ValueError("Sent email sender differs from owner")
        trail = {mail["id"]}
        cursor = mail
        while cursor.get("replyTo"):
            parent = cursor["replyTo"]
            if parent not in emails or parent in trail or timestamp(cursor["at"]) < timestamp(emails[parent]["at"]):
                raise ValueError("Invalid or cyclic email replyTo")
            trail.add(parent)
            cursor = emails[parent]
        dated.append(mail)
    for item in dated:
        if timestamp(item["at"]) > initial_time:
            raise ValueError("Historical content is later than initialization")

    calendar = apps.get('calendar', {'events': []})
    unique(calendar['events'], 'id', 'calendar event')
    calendar_events = [normalize_event(event) for event in calendar['events']]

    state = {"observations":observations.initial(initial.get('observations',[]), initial_time), "user": deepcopy(wc["user"]), "contacts": deepcopy(wc["contacts"]),
             "chats": deepcopy(wc["chats"]), "moments": deepcopy(wc["moments"]),
             "account": deepcopy(email["account"]), "emails": deepcopy(email["messages"]),
             "calendarEvents": calendar_events,
             "phoneApps": phone.initial_apps(apps, initial_time),
             "os": deepcopy(initial.get("os", {})), "time": initial_time, "notifications": [],
             "proposals": [], "turns": [], "receipts": [], "evaluations": [], "inbox": [],
             "phase": "ready", "index": 0, "revision": 0, "auto": False,
             "createdAt": None, "startedAt": None, "lastDeliveryAt": None}
    state.update(callingEnabled=True, telephony={'calls': []}, phoneRoutes=npcs.routes(initial))
    real_routes=[r for r in state['phoneRoutes'] if r['transport']=='twilio-human']
    if real_routes:state.update(callTransport='twilio-human',callTargetNumber=real_routes[0]['number'])
    for actor in initial.get('npcs',[]):
        if 'wechat' in npcs.channels(actor):
            if actor['wxid']==state['user']['wxid']:raise ValueError('NPC cannot impersonate the phone owner')
            if not any(c['wxid']==actor['wxid'] for c in state['contacts']):
                state['contacts'].append({'wxid':actor['wxid'],'name':actor['name']})
    if simulated:
        state["simulatedUser"] = simuser.initial_state()
    # Private NPC personas: other people who answer the Agent's WeChat messages.
    npc_spec = npc.validate_spec(json.loads(read(task["npcs"]["spec"])), state["contacts"]) if task.get("npcs") else None
    if npc_spec:
        state["npcs"] = npc.initial_state()
    for collection in [*[chat["messages"] for chat in state["chats"]], state["moments"], state["emails"]]:
        for item in collection:
            item["timestamp"] = timestamp(item.pop("at"))
            for comment in item.get("comments", []):
                comment["timestamp"] = timestamp(comment.pop("at"))
        collection.sort(key=lambda item: item["timestamp"])
    for chat in state["chats"]:
        chat.setdefault("isMuted", False)
        if chat["id"] in groups:
            # Readable sender names for group history; members need not be contacts.
            names = {**groups[chat["id"]], owner: wc["user"]["name"]}
            for message in chat["messages"]:
                message["senderName"] = names[message["senderId"]]
    for moment in state["moments"]:
        moment.setdefault("likedBy", [])
        moment.setdefault("comments", [])
    hashes = {name: hashlib.sha256(content).hexdigest() for name, content in files.items()}
    return {"task": task, "initial": initial, "scenario": scenario, "context": context,
            "files": files, "hashes": hashes, "state": state, "simulatedUser": simulated, "judge": judge_spec, "npcs": npc_spec, "script": script}
