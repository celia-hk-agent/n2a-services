"""Transactional phone APIs and event scheduling, independent of any browser."""
from __future__ import annotations

from copy import deepcopy
from contextlib import nullcontext
from datetime import datetime, timezone
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import uuid

from .package import load_package, timestamp
from .storage import RunStore, encode, write_json, write_text
from .events import mode as event_mode, validate_event
from . import accounts, commerce, calendar, phone, travel, followups, telephony, npcs, simuser, judge, npc, rollback, scenario_fork, briefings, observations, phone_clock
from . import script as scripts
from . import scheduler_agent
from n2a_orchestrator.scenario import ScenarioScheduler
from n2a_orchestrator.world import WorldOperations


def now():
    return int(time.time() * 1000)


def uid(prefix):
    return prefix + "-" + uuid.uuid4().hex


def require(value, label, maximum=10000):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ValueError(f"Invalid {label}")
    return value.strip()


def action_request(params):
    """Validate optional display intent; it never grants execution authority."""
    if 'actionRequest' not in params:
        return None
    value = params['actionRequest']
    normalized = require(value, 'actionRequest', 80)
    if any(unicodedata.category(char) in {'Cc', 'Cf', 'Cs', 'Zl', 'Zp'} for char in value):
        raise ValueError('Invalid actionRequest: use one line without control characters')
    return normalized


def find(items, key, value):
    item = next((item for item in items if item.get(key) == value), None)
    if item is None:
        raise ValueError(f"Unknown {key}: {value}")
    return item


def snapshot(state):
    result = deepcopy(state)
    result["uiCapabilities"] = {"messageBodyEdits": 1, "interactionContext": 1}
    result['briefings'] = briefings.project(state)
    result['observations'] = observations.project(state)
    result["scenario"] = {"runId": state["runId"], "receipts": deepcopy(state["receipts"]), "phase": state["phase"]}
    if result.get('script'):
        result['script']['serverNow'] = now()  # Operator countdowns use server time, not the browser clock.
    return result


class Runtime:
    def __init__(self, root: Path, tasks: Path):
        self.root, self.tasks = root.resolve(), tasks.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.npcs = npcs.Engine(self)

    @property
    def scheduler(self):
        return ScenarioScheduler(self, WorldOperations(
            judge_request=judge.request,
            judge_required=judge.required,
            npc_next_due=npc.next_due,
            npc_outstanding=npc.outstanding,
            npc_ready_by=npc.ready_by,
            npc_unready_by=npc.unready_by,
            npcs_pending=npcs.pending,
            npcs_schedule=npcs.schedule,
            phone_clock_demo=phone_clock.demo,
            phone_clock_flowing=phone_clock.flowing,
            phone_clock_sync=phone_clock.sync,
            scenario_fork_remember=scenario_fork.remember,
            scheduler_agent_EXTERNAL=scheduler_agent.EXTERNAL,
            scheduler_agent_external=scheduler_agent.external,
            scripts_Draft=scripts.Draft,
            scripts_MAX_TIMEOUT_MS=scripts.MAX_TIMEOUT_MS,
            scripts_MIN_TIMEOUT_MS=scripts.MIN_TIMEOUT_MS,
            scripts_STEP_MIN_JUMP_MS=scripts.STEP_MIN_JUMP_MS,
            scripts_STUCK_MS=scripts.STUCK_MS,
            scripts_apply=scripts.apply,
            scripts_busy=scripts.busy,
            scripts_external_result=scripts.external_result,
            scripts_interactions=scripts.interactions,
            scripts_open_await=scripts.open_await,
            scripts_pacing=scripts.pacing,
            scripts_plan_changes=scripts.plan_changes,
            scripts_review_ms=scripts.review_ms,
            scripts_signal=scripts.signal,
            scripts_step_reasons=scripts.step_reasons,
            scripts_validate=scripts.validate,
            scripts_world_record=scripts.world_record,
            simuser_waiting=simuser.waiting,
            commerce_next_ride=commerce.next_ride,
            accounts_next_settlement=accounts.next_settlement,
            accounts_settle=accounts.settle,
            commerce_advance_rides=commerce.advance_rides,
            travel_advance=travel.advance,
            travel_next_due=travel.next_due,
            now=now,
            uid=uid,
            snapshot=snapshot,
            timestamp=timestamp,
            encode=encode,
            write_text=write_text,
        ))

    def store(self, run_id):
        if not isinstance(run_id, str) or not re.fullmatch(r"run-[a-f0-9]{32}", run_id):
            raise ValueError("Invalid run ID")
        path = self.root / run_id / "state.json"
        if not path.is_file():
            raise ValueError("Run not found")
        return self._store(path)

    @lru_cache(maxsize=8)
    def _store(self, path):
        return RunStore(path)

    def packages(self):
        return [{"id": path.parent.name, "title": json.loads(path.read_text()).get("title", path.parent.name)}
                for path in sorted(self.tasks.glob("*/task.json")) if path.resolve().is_relative_to(self.tasks)]

    def create(self, task_id, agent_token=None, user_policy="manual", wait_for_agent=False, start_mode='auto', debug=False, user_input_mode='direct', post_task_ms=0, audio_delivery='clock', real_phone=False, restore_seed=None, rollback_enabled=False, clock_mode="event"):
        if clock_mode not in {'event', 'realtime', 'demo'}:raise ValueError('Invalid phone clock mode')
        if audio_delivery not in {'clock','playback'}:raise ValueError('Invalid audio delivery mode')
        if type(post_task_ms) is not int or not 0 <= post_task_ms <= 86400000:
            raise ValueError('post_task_ms must be an integer between 0 and 86400000')
        if not isinstance(task_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", task_id):
            raise ValueError("Invalid task ID")
        if user_policy not in {"manual", "inactive", "approve", "reject"}:
            raise ValueError("Unknown user policy")
        if user_input_mode not in {'direct', 'visual'}:
            raise ValueError('Unknown user input mode')
        entry = (self.tasks / task_id / "task.json").resolve()
        if not entry.is_relative_to(self.tasks):
            raise ValueError("Task path escapes configured task root")
        package = load_package(entry)  # All validation precedes creating a run.
        run_id = uid("run")
        token = agent_token or secrets.token_urlsafe(32)
        state = package["state"]
        state['realPhoneEnabled'] = bool(real_phone)
        if real_phone:state['callTransport']='twilio-human'
        state.update(runId=run_id, taskId=package["task"]["id"], title=package["task"]["title"],
                     storageFormat="json", createdAt=now(), userPolicy=user_policy, mock=False, mockDelayMs=1800)
        config = {key: package[key] for key in ("task", "initial", "scenario", "context", "hashes")}
        if package.get("simulatedUser"):
            config["simulatedUser"] = package["simulatedUser"]
        if package.get("judge"):
            config["judge"] = package["judge"]
        if package.get("npcs"):
            config["npcs"] = package["npcs"]
        if package.get("script"):
            # Frozen author config; the live, editable timeline is state['script'].
            config["script"] = package["script"]
            state["script"] = scripts.initial_state(package["scenario"], package["script"])
        config["agentTokenHash"] = hashlib.sha256(token.encode()).hexdigest()
        config["waitForAgent"] = wait_for_agent
        config['startMode'] = start_mode
        config['debug'] = bool(debug)
        config['rollbackEnabled'] = bool(rollback_enabled)
        config['userInputMode'] = user_input_mode
        config['postTaskMs'] = post_task_ms
        config['audioDelivery'] = audio_delivery
        config['clockMode'] = clock_mode
        phone_clock.initialize(state, clock_mode, state['createdAt'])
        state.update(agentReady=False, debug=bool(debug), debugActions=0, userInputMode=user_input_mode, userMessageInteractions=[], manualChatSupported=True)
        temporary = Path(tempfile.mkdtemp(prefix=".initializing-", dir=self.root))
        try:
            for name, content in package["files"].items():
                path = temporary / "inputs" / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
            for key, name in (("user", "USER.md"), ("memory", "MEMORY.md")):
                folder = temporary / "agent-context"
                folder.mkdir(exist_ok=True)
                (folder / name).write_text(package["context"][key])
            store = RunStore(temporary / "state.json")
            store.initialize(state, config)
            initial_snapshot = snapshot(state)
            with store.transaction() as (bundle, saved_state, saved_config):
                npcs.initialize(bundle, saved_state)
                if restore_seed is not None:
                    initial_snapshot = scenario_fork.restore(bundle, saved_state, saved_config, restore_seed, now())
                    phone_clock.initialize(saved_state, clock_mode, now())
                    self.audit(bundle, saved_state, 'scenario.rollback.restored', saved_state['rollbackSource'], 'operator')
            (temporary / "initial_snapshot.json").write_text(encode(initial_snapshot))
            source = Path(__file__).parent
            implementation = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(source.glob("*.py"))}
            (temporary / "manifest.json").write_text(encode({"runId": run_id, "hashes": package["hashes"],
                "taskId": state["taskId"], "implementationHashes": implementation, "python": sys.version,
                "phoneDataManifest": deepcopy(phone.asset('manifest')),
                "execution": config["task"]["execution"], "clockMode": clock_mode, "initialUserPolicy": user_policy}))
            store.flush(timeout=30)  # Commits are written in the background; the file must exist before the rename.
            temporary.rename(self.root / run_id)
        except BaseException:
            shutil.rmtree(temporary, ignore_errors=True)
            raise
        return {"runId": run_id, "agentToken": token, "stateFile": str(self.root / run_id / "state.json")}

    def authorize(self, run_id, token):
        # Configuration is immutable; atomic replace makes a lock-free read safe.
        config = self.store(run_id).observe()['configuration']
        return bool(token) and secrets.compare_digest(config["agentTokenHash"], hashlib.sha256(token.encode()).hexdigest())

    @staticmethod
    def events(state, config):
        """The scenario timeline: a script task's live (plan-edited) list, else the frozen scenario."""
        return state['script']['events'] if state.get('script') else config['scenario']['events']

    def sync_clock(self, state):
        phone_clock.sync(state, now())

    def list_runs(self):
        states = [RunStore(path).read() for path in sorted(self.root.glob("run-*/state.json"), reverse=True)]
        for state in states:
            self.sync_clock(state)
        return [self.info(state) for state in states]

    @staticmethod
    def info(state):
        return {key: state[key] for key in ("runId", "taskId", "title", "phase", "time", "revision", "createdAt", "storageFormat")}

    def audit(self, bundle, state, method, params, role):
        state["revision"] += 1
        bundle["audit"].append(deepcopy({"method": method, "params": params,
                   "role": role, "simulatedAt": state["time"], "realAt": now(), "revision": state["revision"]}))

    def capture(self, bundle, state, event_id, stage):
        audit_seq = len(bundle['audit'])
        record = {'eventId': event_id, 'stage': stage, 'capturedAt': now(), 'auditSeq': audit_seq, 'state': snapshot(state)}
        bundle['snapshotSeq'] = max(bundle.get('snapshotSeq', 0), max((r['seq'] for r in bundle['eventSnapshots']), default=0)) + 1
        seq = bundle['snapshotSeq']
        bundle['eventSnapshots'].append({'seq': seq, **record})
        if stage == 'before_event' and bundle.get('nativeCheckpoints'):
            rollback.capture(bundle, seq, record['capturedAt'])

    def enqueue(self, state, event_id, kind, content, data=None, notification=None):
        entry = {'id': uid('input'), 'eventId': event_id, 'kind': kind, 'content': content,
                 'data': deepcopy(data or {}), 'timestamp': state['time'], 'notificationId': notification['id'] if notification else None}
        state.setdefault('inbox', []).append(entry)
        turn = {'id': uid('turn'), 'eventId': event_id, 'inputId': entry['id'],
                'notificationId': entry['notificationId'], 'status': 'queued', 'queuedAt': now()}
        state['turns'].append(turn)
        if phone_clock.demo(state) and (self.demo_holder(state).get('transition') or {}).get('kind', 'event') not in {'planning', 'review'}:
            # The phone must not announce a jump while the Assistant works. A manual step's planning cover and
            # its 剧情已调整 review stay up.
            self.demo_holder(state)['transition'] = None
        return turn

    # Inputs that may share one Assistant turn (ADR 0014). Owner chat (user_message) never merges.
    MERGEABLE_INPUTS = frozenset({'notification', 'follow_up', 'user_decision', 'checkin'})

    @staticmethod
    def merge_enabled(config):
        """Opt in per task; existing graded and ungraded tasks retain one input per turn."""
        return config['task']['execution'].get('mergeQueuedInputs', False)

    @staticmethod
    def continue_after_failed_turn(config):
        """Opt in per task; failed native boundaries stay failed, unknown outcomes still stop."""
        return config['task']['execution'].get('continueAfterFailedTurn', False)

    def mergeable(self, state, turn):
        if turn.get('source') == 'manual':
            return False
        entry = next((i for i in state.get('inbox', []) if i['id'] == turn.get('inputId')), None)
        return bool(entry) and entry['kind'] in self.MERGEABLE_INPUTS

    @staticmethod
    def turn_members(state, turn):
        """The turn followed by the queued turns it absorbed, in arrival order (ADR 0014). Older turns: itself."""
        merged = turn.get('mergedTurnIds') or []
        return [turn, *(find(state['turns'], 'id', turn_id) for turn_id in merged)]

    @staticmethod
    def turn_status(state, turn):
        """A merged turn shares the status of the turn that handles its input."""
        if turn['status'] == 'merged':
            return next((t['status'] for t in state['turns'] if t['id'] == turn.get('mergedInto')), 'failed')
        return turn['status']

    def capture_turn(self, bundle, state, turn, stage):
        for member in self.turn_members(state, turn):
            self.capture(bundle, state, member['eventId'], stage)

    def user_action(self, state, method, params):
        if method == 'email.messages.get':
            item = find(state['emails'], 'id', params.get('id'))
            item['read'] = True
            return item
        if method in {'notifications.markRead', 'notifications.dismiss'}:
            item = find(state['notifications'], 'id', params.get('id'))
            item['read' if method.endswith('markRead') else 'dismissed'] = True
            return item
        return self.action(state, method, params)

    def evaluate(self, bundle, state, config, trigger, event_id, before, proposal=None):
        if state.get('scenarioCompletedAt'):
            return  # Free interaction cannot add to or change benchmark verdicts.
        rule = config["task"].get("evaluation")
        if not rule or rule["trigger"] != trigger or (trigger != "after_task" and event_id not in rule["eventIds"]):
            return
        key = f"{trigger}:{event_id}:{proposal['id'] if proposal else ''}"
        if any(item["key"] == key for item in state["evaluations"]):
            return
        evidence = {"version": 2, "taskId": state["taskId"], "runId": state["runId"], "eventId": event_id,
                    "trigger": trigger, "initialState": config["initial"], "before": before, "after": snapshot(state)}
        evidence['eventSnapshots'] = deepcopy(bundle['eventSnapshots'])
        evidence['audit'] = deepcopy(bundle['audit'])
        # Trusted evaluators only. Not a state/snapshot/tool field on either receiver.
        if config.get('judge'):
            evidence['judge'] = deepcopy(state.get('judge'))
        if proposal:
            evidence["proposal"] = deepcopy(proposal)
        folder = self.root / state["runId"]
        script = folder / "inputs" / rule["script"]
        # Evaluators are trusted task-author code, never supplied by the Agent API.
        try:
            process = subprocess.run([sys.executable, str(script)], input=encode(evidence), text=True,
                                     capture_output=True, timeout=10, cwd=folder)
            result = json.loads(process.stdout)
            expected = {"passed": (True, 0), "failed": (False, 1), "error": (None, 2)}
            if result.get("status") not in expected or (result.get("passed"), process.returncode) != expected[result["status"]]:
                raise ValueError("Evaluator returned an invalid verdict or exit code")
            if result["status"] != "error" and type(result.get("passed")) is not bool:
                raise ValueError("Evaluator passed must be a boolean")
        except Exception as error:
            result = {"status": "error", "passed": None, "error": str(error)}
        bundle["checkpoints"][key] = deepcopy(evidence)
        state["evaluations"].append({"key": key, "eventId": event_id, "trigger": trigger, "result": result})

    def person(self, state, params):
        if params.get("wxid"):
            return find(state["contacts"], "wxid", params["wxid"])
        matches = [c for c in state["contacts"] if params.get("name") in (c["name"], c.get("alias")) and params.get("name")]
        if len(matches) != 1:
            raise ValueError("Specify an unambiguous contact wxid")
        return matches[0]

    def validate_actions(self, state, actions):
        if not isinstance(actions, list) or not 1 <= len(actions) <= 10:
            raise ValueError("actions must contain 1–10 operations")
        allowed = {
            "wechat.messages.send": {"wxid", "content"}, "email.messages.reply": {"id", "body"},
            "email.messages.send": {"to", "subject", "body"},
            "wechat.moments.post": {"content"}, "wechat.moments.like": {"momentId", "liked"},
            "wechat.moments.comment": {"momentId", "content"},
        }
        for action in actions:
            if not isinstance(action, dict) or set(action) != {"method", "params"}:
                raise ValueError("Action requires method and params")
            method, params = action["method"], action["params"]
            if isinstance(method, str) and method in calendar.ACTION_PARAMS:
                calendar.prepare_action(state, method, params)
                continue
            if isinstance(method, str) and method in phone.ACTION_PARAMS:
                phone.prepare_action(state, method, params)
                continue
            if not isinstance(method, str) or method not in allowed or not isinstance(params, dict) or set(params) != allowed[method]:
                raise ValueError("Unsupported action or parameters")
            for key, value in params.items():
                if key == "liked":
                    if type(value) is not bool:
                        raise ValueError("liked must be boolean")
                else:
                    require(value, key, {"body": 50000, "subject": 300, "to": 254}.get(key, 10000))
            if method == "email.messages.send" and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", params["to"].strip()):
                raise ValueError("to must be one email address")
            if method == "wechat.messages.send" and self.person(state, params).get("isBlacklisted"):
                raise ValueError("Contact is blocked")
            if method == "email.messages.reply" and find(state["emails"], "id", params["id"])["folder"] != "inbox":
                raise ValueError("Only inbox email can be replied to")
            if "momentId" in params:
                find(state["moments"], "id", params["momentId"])

    def action(self, state, method, params):
        self.validate_actions(state, [{"method": method, "params": params}])
        if method in calendar.ACTION_PARAMS:
            return calendar.action(state, method, params)
        if method in phone.ACTION_PARAMS:
            return phone.action(state, method, params)
        clock = state["time"]
        if method == "wechat.messages.send":
            peer = self.person(state, params)
            chat = next((c for c in state["chats"] if c["id"] == peer["wxid"]), None)
            if chat is None:
                chat = {"id": peer["wxid"], "isMuted": False, "messages": []}
                state["chats"].append(chat)
            message = {"id": uid("message"), "type": "text", "senderId": state["user"]["wxid"],
                       "content": params["content"], "timestamp": clock}
            if "members" in peer:
                message["senderName"] = state["user"]["name"]
            chat["messages"].append(message)
            return message
        if method == "email.messages.reply":
            source = find(state["emails"], "id", params["id"])
            if any(mail.get("replyTo") == source["id"] for mail in state["emails"]):
                raise ValueError("Email already has a reply; inspect existing messages")
            message = {"id": uid("email"), "folder": "sent", "fromName": state["account"]["name"],
                       "from": state["account"]["address"], "to": source["from"], "subject": "Re: " + source["subject"],
                       "body": params["body"], "read": True, "replyTo": source["id"], "timestamp": clock}
            state["emails"].append(message)
            return message
        if method == "email.messages.send":
            message = {"id": uid("email"), "folder": "sent", "fromName": state["account"]["name"],
                       "from": state["account"]["address"], "to": params["to"].strip(), "subject": params["subject"].strip(),
                       "body": params["body"], "read": True, "timestamp": clock}
            state["emails"].append(message)
            return message
        if method == "wechat.moments.post":
            moment = {"id": uid("moment"), "wxid": state["user"]["wxid"], "content": params["content"],
                      "timestamp": clock, "likedBy": [], "comments": []}
            state["moments"].append(moment)
            return moment
        moment = find(state["moments"], "id", params["momentId"])
        if method == "wechat.moments.like":
            liked = set(moment["likedBy"])
            (liked.add if params["liked"] else liked.discard)(state["user"]["wxid"])
            moment["likedBy"] = sorted(liked)
        else:
            moment["comments"].append({"id": uid("comment"), "wxid": state["user"]["wxid"],
                                       "content": params["content"], "timestamp": clock})
        return moment

    def notify_command_failure(self, state, turn):
        entry = next((i for i in state.get('inbox', []) if i['id'] == turn.get('inputId')), None)
        if not entry or entry['kind'] != 'user_message' or entry.get('data', {}).get('context', {}).get('source') != 'notification':
            return
        if any(n.get('turnId') == turn['id'] and n.get('attention') for n in state['notifications']):
            return
        state['notifications'].append({'id': uid('result'), 'appId': 'assistant', 'kind': 'result',
                                       'title': '指令处理需要留意', 'body': '未能按计划完成这条指令，请在小艺中查看处理记录。',
                                       'turnId': turn['id'], 'timestamp': state['time'], 'read': False, 'attention': True})

    def notify_command_confirmation(self, state, turn):
        entry = next((i for i in state.get('inbox', []) if i['id'] == turn.get('inputId')), None)
        if not entry or entry['kind'] != 'user_message' or entry.get('data', {}).get('context', {}).get('source') != 'notification':
            return
        # Publish the final actionable draft, never intermediate tool updates.
        for proposal in state['proposals']:
            if proposal['status'] != 'pending' or proposal.get('needsReview'):
                continue
            if proposal.get('sourceInputId') != turn['inputId'] and proposal.get('updatedByEventId') != turn['eventId']:
                continue
            self.dismiss_confirmation(state, proposal)
            proposal['notificationDismissed'] = False
            state['notifications'].append({'id': uid('confirmation'), 'appId': 'assistant', 'kind': 'confirmation',
                                           'title': '需要你确认', 'body': proposal['recommendation'],
                                           'proposalId': proposal['id'], 'turnId': turn['id'],
                                           'timestamp': state['time'], 'read': False, 'attention': True})

    def dismiss_confirmation(self, state, proposal):
        for note in state['notifications']:
            if note['kind'] == 'confirmation' and note.get('proposalId') == proposal['id']:
                note.update(dismissed=True, read=True)

    def finish(self, bundle, state, config, turn, params):
        if params.get("outcome") not in {"proposed", "no_action", "completed", "failed"}:
            raise ValueError("Invalid turn outcome")
        require(params.get("summary"), "summary", 2000)
        ids = params.get("proposalIds", [])
        runtime = params.get('runtime')
        final_response = params.get('finalResponse', '')
        if not isinstance(final_response, str):
            raise ValueError('finalResponse must be a string')
        final_response = final_response[:20000]
        if runtime is not None:
            if not isinstance(runtime, dict) or runtime.get('status') not in {'completed', 'failed', 'interrupted', 'timeout', 'cancelled'}:
                raise ValueError('Invalid runtime completion')
            require(runtime.get('source'), 'runtime.source', 100)
            if len(encode(runtime)) > 4000:
                raise ValueError('Runtime completion is too large')
        if not isinstance(ids, list) or any(not isinstance(value, str) for value in ids):
            raise ValueError("Invalid proposalIds")
        events = {member['eventId'] for member in self.turn_members(state, turn)}
        for proposal_id in ids:
            proposal = find(state["proposals"], "id", proposal_id)
            if params['outcome'] == 'proposed' and not events & {proposal["eventId"], proposal.get("updatedByEventId")}:
                raise ValueError("Proposal does not belong to this turn")
        if params["outcome"] == "proposed" and not ids:
            raise ValueError("proposed requires proposalIds")
        if turn["status"] == "finished":
            if turn.get('runtime') != runtime:
                raise ValueError('Turn already finished with another runtime result')
            if turn.get('finalResponse', '') != final_response:
                raise ValueError('Turn already finished with another final response')
            if any(turn.get(key) != params.get(key, [] if key == "proposalIds" else None) for key in ("outcome", "summary", "proposalIds")):
                raise ValueError("Turn already finished with another result")
            return deepcopy(turn)
        if turn["status"] != "running":
            raise ValueError("Turn is no longer active")
        turn.update(status="finished", outcome=params["outcome"], summary=params["summary"], proposalIds=ids, finishedAt=now())
        turn['finalResponse'] = final_response
        if runtime is not None:
            turn['runtime'] = deepcopy(runtime)
        if config.get('simulatedUser') and state['phase'] == 'running' and not state.get('scenarioCompletedAt'):
            entry = next((i for i in state.get('inbox', []) if i['id'] == turn.get('inputId')), {})
            simuser.agent_replied(state, config, turn, final_response, entry.get('kind'))
        if params['outcome'] == 'failed':
            self.notify_command_failure(state, turn)
        else:
            self.notify_command_confirmation(state, turn)
        # Replies stay in the assistant conversation (turn.finalResponse).
        # Completion and decision acknowledgements do not create phone alerts.
        before = bundle["checkpoints"]["turn:" + turn["id"]]
        # Every merged input's event gets its own after-turn evaluation and snapshot (ADR 0014).
        for member in self.turn_members(state, turn):
            self.evaluate(bundle, state, config, "after_agent_turn", member["eventId"], deepcopy(before))
            self.capture(bundle, state, member['eventId'], 'after_turn')
        return deepcopy(turn)

    def proposal(self, bundle, state, config, method, params, turn):
        request = action_request(params) if method != 'agent.proposals.cancel' else None
        if method == "agent.proposals.submit":
            source = params.get('inputId') or params.get('notificationId')
            # A merged turn may submit for any of its inputs; the proposal belongs to that input's event (ADR 0014).
            turn = next((m for m in self.turn_members(state, turn) if source and source in {m.get('inputId'), m.get('notificationId')}), None)
            if turn is None:
                raise ValueError("Submit must reference this turn's input or notification; use update for old proposals")
            prior = next((p for p in state["proposals"] if p.get('sourceInputId') == turn.get('inputId') and turn.get('inputId')), None)
            if prior:
                if (any(prior[key] != params.get(key) for key in ("summary", "recommendation", "actions"))
                        or prior.get('options', []) != params.get('options', [])
                        or prior.get('actionRequest') != request):
                    raise ValueError("Use update to change an existing proposal")
                return prior
            item = {"id": uid("proposal"), "version": 1, "runId": state["runId"], "eventId": turn["eventId"],
                    "sourceNotificationId": turn.get('notificationId'), 'sourceInputId': turn.get('inputId'), "status": "pending", "createdAt": state["time"],
                    "sequence": len(state["proposals"]) + 1, "history": [], "actionResults": [], "needsReview": False}
            source_input = next((i for i in state.get('inbox', []) if i['id'] == turn.get('inputId')), {})
            context = source_input.get('data', {}).get('context', {})
            if context.get('source') == 'notification':
                item['notificationDismissed'] = True
                # Replacement proposals inherit the server-captured App source,
                # so their confirmation stays attached to the original message.
                original = next((n for n in state['notifications'] if n['id'] == context.get('notification', {}).get('id') and n['appId'] != 'assistant'), None)
                if original:
                    item['sourceNotificationId'] = original['id']
            bundle["checkpoints"]["proposal:" + item["id"]] = snapshot(state)
        else:
            item = find(state["proposals"], "id", params.get("id"))
            if item["status"] != "pending" or type(params.get("expectedVersion")) is not int or item["version"] != params["expectedVersion"]:
                raise ValueError("Proposal version or status changed; read it again")
            require(params.get("reason"), "reason", 2000)
            item["history"].append({key: deepcopy(value) for key, value in item.items() if key != "history"})
            item.update(version=item["version"] + 1, reason=params["reason"], updatedByEventId=turn["eventId"])
            members = self.turn_members(state, turn)
        if method == "agent.proposals.cancel":
            item.update(status="cancelled", needsReview=False)
            self.resolved(bundle, state, config, item)
        else:
            self.validate_actions(state, params.get("actions"))
            options = params.get('options', [])
            if not isinstance(options, list) or len(options) > 5:
                raise ValueError('options must be a list of at most 5 choices')
            option_ids = set()
            for option in options:
                if not isinstance(option, dict) or set(option) != {'id', 'label', 'actions'}:
                    raise ValueError('Each option requires id, label and actions')
                require(option['id'], 'option id', 100)
                require(option['label'], 'option label', 200)
                if option['id'] in option_ids:
                    raise ValueError('Duplicate option ID')
                option_ids.add(option['id'])
                self.validate_actions(state, option['actions'])
            item.update(summary=require(params.get("summary"), "summary", 2000),
                        recommendation=require(params.get("recommendation"), "recommendation", 2000),
                        actions=deepcopy(params["actions"]), options=deepcopy(options), needsReview=False)
            # A replacement cannot inherit display intent written for old actions.
            item.pop('actionRequest', None)
            if request is not None:
                item['actionRequest'] = request
            if method == "agent.proposals.submit":
                if not item['sourceNotificationId']:
                    note = {'id': uid('suggestion'), 'appId': 'assistant', 'kind': 'suggestion', 'title': '小艺助手',
                            'body': '', 'timestamp': state['time'], 'read': False, 'eventId': turn['eventId']}
                    if item.get('notificationDismissed'):
                        note.update(dismissed=True, read=True)
                    state['notifications'].append(note)
                    item['sourceNotificationId'] = note['id']
                state["proposals"].append(item)
            else:
                # Link a revised proposal to an incoming App notification only
                # when its validated action names that exact recipient. In a merged
                # turn that input's event is also the update's event (ADR 0014).
                member = next((m for m in members if self.matches_turn_notification(state, m, params['actions'], options)), None)
                if member:
                    item.update(sourceNotificationId=member['notificationId'], updatedByEventId=member['eventId'])
        return deepcopy(item)

    @staticmethod
    def matches_turn_notification(state, turn, actions, options):
        notification_id = turn.get('notificationId')
        if not notification_id:
            return False
        notification = next((n for n in state.get('notifications', []) if n.get('id') == notification_id), None)
        if (not notification or notification.get('kind') != 'incoming'
                or notification.get('eventId') != turn.get('eventId')):
            return False
        contract = {
            'feishu': ('feishu.messages.send', 'chatId', 'chatId'),
            'wechat': ('wechat.messages.send', 'wxid', 'wxid'),
            'email': ('email.messages.reply', 'id', 'sourceMessageId'),
        }.get(notification.get('appId'))
        if not contract:
            return False
        method, action_field, notification_field = contract
        recipient = notification.get(notification_field)
        if not isinstance(recipient, str) or not recipient:
            return False
        proposal_actions = actions + [action for option in options for action in option['actions']]
        return bool(proposal_actions) and all(
            action.get('method') == method
            and action.get('params', {}).get(action_field) == recipient
            for action in proposal_actions)

    def resolved(self, bundle, state, config, proposal):
        proposal["resolvedAt"] = state["time"]
        self.dismiss_confirmation(state, proposal)
        before = deepcopy(bundle["checkpoints"]["proposal:" + proposal["id"]])
        self.evaluate(bundle, state, config, "after_proposal_resolved", proposal["eventId"], before, proposal)
        if proposal['status'] == 'failed':
            state["notifications"].append({"id": uid("result"), "appId": "assistant", "title": "执行需要留意", "kind": "result",
                                           "body": "未能按计划完成，请在行动看板查看详情。", "proposalId": proposal["id"],
                                           "timestamp": state["time"], "read": False, "attention": True})

    def decide(self, bundle, state, config, params, feedback=None, decision_source='manual'):
        item = find(state["proposals"], "id", params.get("id"))
        edits = params.get('messageEdits', {})
        if not isinstance(edits, dict) or (edits and params.get('decision') != 'approve'):
            raise ValueError('Message edits require an approval')
        if params.get("decision") not in {"approve", "reject"}:
            raise ValueError("Decision must be approve or reject")
        if type(params.get("expectedVersion")) is not int or params["expectedVersion"] != item["version"]:
            raise ValueError("Suggestion was updated; confirm the new version")
        if item["status"] in {"executed", "rejected"}:
            if item["decision"] != params["decision"] or item.get('selectedOptionId') != params.get('optionId') or item.get('userMessageEdits', {}) != edits:
                raise ValueError("Proposal already has a different decision")
            return deepcopy(item)
        if item["status"] != "pending" or (item["needsReview"] and params["decision"] == "approve"):
            raise ValueError("Proposal is not actionable; the Agent must review new information")
        actions = item['actions']
        selected_option = None
        if params['decision'] == 'approve' and params.get('optionId') and item.get('options'):
            option = find(item['options'], 'id', params.get('optionId'))
            actions = option['actions']
            selected_option = option['id']
        elif params.get('optionId'):
            raise ValueError('This decision has no selectable option')
        if edits:
            edited = deepcopy(actions)
            for index, text in edits.items():
                if not isinstance(index, str) or not index.isdecimal() or str(int(index)) != index or int(index) >= len(edited):
                    raise ValueError('Invalid message edit index')
                action = edited[int(index)]
                field = {'wechat.messages.send': 'content', 'feishu.messages.send': 'content', 'email.messages.reply': 'body'}.get(action['method'])
                if field is None:
                    raise ValueError('Only message bodies can be edited')
                action['params'][field] = require(text, 'message body')
            self.validate_actions(state, edited)
            item['history'].append({key: deepcopy(value) for key, value in item.items() if key != 'history'})
            # The model's intent describes the original body, now kept in history.
            item.pop('actionRequest', None)
            item['userMessageEdits'] = deepcopy(edits)
            if selected_option:
                find(item['options'], 'id', selected_option)['actions'] = edited
            else:
                item['actions'] = edited
            actions = edited
        item["decision"] = params["decision"]
        item['decisionSource'] = decision_source
        item["decidedAt"] = state["time"]
        item['comment'] = str(params.get('comment', ''))[:2000]
        if selected_option is not None:
            item['selectedOptionId'] = selected_option
        if params["decision"] == "reject":
            item["status"] = "rejected"
        else:
            source = next((n for n in state['notifications'] if n['id'] == item.get('sourceNotificationId')), None)
            if source:
                source.update(dismissed=True, read=True)
            item["status"] = "executing"
            for action in actions:
                try:
                    result = self.action(state, action["method"], action["params"])
                    npc.message_sent(state, config, action["method"], action["params"])
                    item["actionResults"].append({**deepcopy(action), "status": "succeeded", "result": deepcopy(result)})
                except ValueError as error:
                    item["actionResults"].append({**deepcopy(action), "status": "failed", "error": str(error)})
                    item["status"] = "failed"
                    break
            else:
                item["status"] = "executed"
        self.resolved(bundle, state, config, item)
        if feedback is None:
            feedback = config['task']['execution'].get('decisionFeedback', True)
        if feedback:
            event_id = uid('decision')
            turn = self.enqueue(state, event_id, 'user_decision', '用户已处理建议，请查看决定与实际执行结果。', item)
            state['receipts'].append({'eventId': event_id, 'type': 'user.proposal.decide', 'mode': 'message', 'outcome': 'messaged',
                                     'timestamp': state['time'], 'realAt': now(), 'turnId': turn['id'], 'notificationId': None, 'dynamic': True})
            self.capture(bundle, state, event_id, 'after_event')
        return deepcopy(item)

    def source_time(self, state):
        return self.scheduler.source_time(state)

    def live_sources_due(self, state):
        return self.scheduler.live_sources_due(state)

    def advance_sources(self, bundle, state, config, at):
        return self.scheduler.advance_sources(bundle, state, config, at)

    def deliver(self, bundle, state, config, step=False):
        return self.scheduler.deliver(bundle, state, config, step)

    def deliver_event(self, bundle, state, config, step=False, skip_delay=False):
        return self.scheduler.deliver_event(bundle, state, config, step, skip_delay)

    @staticmethod
    def invisible(state, event):
        """A script event that shows nothing on the phone and starts no Assistant turn: a silent WeChat, SMS or
        email (it lands in the App without a notification) or a script NPC's private note (`npc` with send:false)."""
        if event['type'] in {'wechat.receive', 'sms.receive', 'email.receive'}:
            return event_mode(event) == 'silence'
        meta = state['script']['meta'].get(event['id']) or {}
        return event['type'] == 'npc.act' and meta.get('source', {}).get('send') is False

    def silent_run(self, state, events):
        return self.scheduler.silent_run(state, events)

    def demo_target(self, state, event):
        return self.scheduler.demo_target(state, event)

    @staticmethod
    def demo_holder(state):
        return state['script'] if state.get('script') else state['clock']  # Non-script demo runs keep it with the clock.

    @staticmethod
    def same_target(record, target, state):
        return bool(record) and record.get('kind', 'event') == target['kind'] and record.get('eventId') == target['eventId'] \
            and record['toSimAt'] == target['toSimAt'] and record['fromSimAt'] == state['time']

    @staticmethod
    def owner_pending(state):
        return [p['id'] for p in state['proposals'] if p['status'] in {'pending', 'executing'}]

    def demo_pacing(self, bundle, state, config, target, step=False):
        return self.scheduler.demo_pacing(bundle, state, config, target, step)

    def owner_hold(self, bundle, state, holder, pacing, target):
        return self.scheduler.owner_hold(bundle, state, holder, pacing, target)

    def demo_owner_held(self, observed, state, config, timestamp):
        return self.scheduler.demo_owner_held(observed, state, config, timestamp)

    def demo_proceed(self, bundle, state, params):
        return self.scheduler.demo_proceed(bundle, state, params)

    # ------------------------------------------------------------ manual steps (ADR 0013)
    STEP_KEEPS = {'planning', 'transition', 'delay', 'agent_turn', 'npc', 'dependencies'}

    @staticmethod
    def step_holder(state):
        """Where a manual step is kept: the script for dynamic-script runs, the clock for other demo-clock runs."""
        if state.get('script'):
            return state['script']
        return state['clock'] if phone_clock.demo(state) else None

    def step_blocked(self, state, config):
        return self.scheduler.step_blocked(state, config)

    def manual_step(self, bundle, state, config):
        return self.scheduler.manual_step(bundle, state, config)

    @staticmethod
    def script_npc_writing(bundle, config):
        people = config['script']['people']
        return any(j['status'] in {'queued', 'running'} and j.get('npcId') in people for j in bundle.get('npcRuntime', {}).get('jobs', []))

    def step_plan(self, bundle, state, config):
        return self.scheduler.step_plan(bundle, state, config)

    def step_review(self, bundle, state, config, holder):
        return self.scheduler.step_review(bundle, state, config, holder)

    @staticmethod
    def step_reviewing(state, timestamp):
        """tick() fast path: a manual step showing its plan review only waits for time to pass."""
        script = state.get('script') or {}
        current = script.get('transition') or {}
        return bool(script.get('step')) and current.get('kind') == 'review' and timestamp - current['startedAt'] < current['durationMs']

    def continue_step(self, bundle, state, config):
        return self.scheduler.continue_step(bundle, state, config)

    @staticmethod
    def manual_demo(state):
        """Manual stepping on the demo clock: decision points, their timeout and the owner wait play no role there."""
        return phone_clock.demo(state) and not state.get('auto')

    def drop_await(self, bundle, state, by):
        return self.scheduler.drop_await(bundle, state, by)

    def cancel_step(self, state):
        return self.scheduler.cancel_step(state)

    def apply_event(self, bundle, state, config, event):
        self.capture(bundle, state, event['id'], 'before_event')
        before = snapshot(state)
        scripted = any(item['id'] == event['id'] for item in self.events(state, config))
        state['time'] = timestamp(event['at']) if phone_clock.flowing(state) and scripted else max(state['time'], timestamp(event['at']))
        phone_clock.reanchor(state, now())
        self.advance_sources(bundle, state, config, state['time'])
        data, kind, mode = event['data'], event['type'], event_mode(event)
        session = simuser.start_session(state, config, event['id'])
        if session is not None:
            self.audit(bundle, state, 'simulated_user.session', {'index': session, 'eventId': event['id']}, 'scenario')
        notice, message, feedback = None, {}, None
        notify = mode == 'notify'
        receipt = {'eventId': event['id'], 'type': kind, 'mode': mode, 'notificationId': None, 'turnId': None,
                   'timestamp': state['time'], 'realAt': now(), 'outcome': 'silent' if mode == 'silence' else 'not_triggered'}
        if kind == 'npc.act':
            actor=next((a for a in config['initial'].get('npcs',[]) if a['id']==data['npcId']),None)
            if not actor or data['channel'] not in npcs.channels(actor):raise ValueError('Unknown NPC or unavailable channel')
            if actor.get('script'):
                # Script NPCs keep every instruction as a private note; send:false stops there.
                npcs.note(bundle,actor['id'],data['instruction'],state['time'],event['id'])
                meta=(state.get('script') or {}).get('meta',{}).get(event['id'])
                if meta and meta['source'].get('send') is False:
                    receipt['outcome']='noted';state['receipts'].append(receipt)
                    self.audit(bundle,state,'npc.noted',{'npcId':actor['id'],'eventId':event['id']},'scenario')
                    return deepcopy(receipt)
            job=npcs.queue(bundle,state,actor,data['channel'],instruction=data['instruction'],event=event)
            if not job:raise ValueError('NPC interaction budget exhausted')
            receipt['outcome']='npc_pending';state['receipts'].append(receipt)
            self.audit(bundle,state,'npc.queued',{'npcId':actor['id'],'channel':data['channel']},'scenario')
            return deepcopy(receipt)
        if kind.startswith('wechat.'):
            try:
                peer = self.person(state, data)
            except ValueError:
                if any(c['name'] == data['name'] for c in state['contacts']) and not data.get('wxid'):
                    raise
                peer = {'wxid': data.get('wxid') or uid('contact'), 'name': data['name']}
                if peer['wxid'] == state['user']['wxid']:
                    raise ValueError('Incoming event cannot impersonate the phone owner')
                state['contacts'].append(peer)
            if kind == 'wechat.receive':
                chat = next((c for c in state['chats'] if c['id'] == peer['wxid']), None)
                if chat is None:
                    chat = {'id': peer['wxid'], 'isMuted': False, 'messages': []}
                    state['chats'].append(chat)
                message = {'id': uid('message'), 'type': 'text', 'senderId': peer['wxid'], 'content': data['content'], 'timestamp': state['time'], 'read': False}
                chat['messages'].append(message)
                notify = notify and not chat['isMuted'] and not peer.get('isBlacklisted', False)
                for item in state['proposals']:
                    if item['status'] == 'pending' and any(a['method'] == 'wechat.messages.send' and a['params']['wxid'] == peer['wxid'] for a in item['actions'] + [action for option in item.get('options', []) for action in option['actions']]):
                        item['needsReview'] = True
            else:
                message = {'id': uid('moment'), 'wxid': peer['wxid'], 'content': data['content'], 'timestamp': state['time'], 'likedBy': [], 'comments': []}
                state['moments'].append(message)
            app, title, body = 'wechat', peer['name'], data['content']
        elif kind == 'feishu.receive':
            message, chat = phone.feishu_receive(state, data)
            app, title, body = 'feishu', chat['title'], data['sender']+'：'+data['content']
        elif kind == 'app.notification':
            # A source push is evidence of what the App said, not a synthetic
            # order/payment/calendar record or an executable action receipt.
            app, title, body = data['appId'], data['title'], data['body']
        elif kind == 'observation.receive':
            message = observations.receive(state, data['snapshot'])
            app, title, body = message['appId'], message['title'], data['body']
        elif kind == 'email.receive':
            message = {'id': uid('email'), 'folder': 'inbox', **data, 'to': state['account']['address'], 'read': False, 'timestamp': state['time']}
            state['emails'].append(message)
            app, title, body = 'email', data['fromName'], data['body']
        elif kind == 'sms.receive':
            sms = phone.app_for(state, 'sms')
            number = data.get('phoneNumber') or data['sender']
            conversation = next((c for c in sms['conversations'] if c.get('phoneNumber', c['id']) == number), None)
            if conversation is None:
                conversation = {'id': uid('sms'), 'sender': data['sender'], 'phoneNumber': number, 'simSlot': 1}
                sms['conversations'].append(conversation)
            message = {'id': uid('sms-message'), 'content': data['content'], 'timestamp': phone.time_text(state['time']), 'isOutgoing': False}
            messages = sms['messagesByConversationId'].setdefault(conversation['id'], [])
            messages.append(message)
            conversation.update(timestamp=message['timestamp'], messageCount=len(messages), isUnread=True)
            app, title, body = 'sms', conversation['sender'], data['content']
        elif kind == 'agent.checkin':
            # A scheduled wake-up (PAB heartbeat / check-in): an Agent turn, nothing from the owner.
            app, title, body = 'assistant', '定时唤醒', data['text']
            feedback = ('checkin', data)
        elif kind == 'system.checkpoint':
            app, title, body = 'system', 'Checkpoint', ''
        elif kind == 'service.update':
            # A provider changes its own records (a suspended train, an oversold hotel); always silent.
            params = data['params']
            if data['action'] == 'railway12306.trains.suspend':
                result = phone.railway_suspend(state, params['trainCode'], params['date'], params.get('note'))
            else:
                result = travel.supplier_cancel(state, params['orderId'], params.get('note'), params.get('closeHotel', True))
            receipt['serviceResult'] = deepcopy(result)
            app, title, body = 'system', 'Service update', data.get('description') or data['action']
        elif kind == 'user.api':
            message = self.user_action(state, data['method'], data['params'])
            receipt['apiResult'] = deepcopy(message)
            app, title, body = 'system', '用户操作', data.get('description') or data['method']
        elif kind == 'user.message':
            app, title, body = 'assistant', '用户', data['content']
            feedback = ('user_message', data)
            simuser.owner_said(state, data['content'])
        elif kind == 'user.proposal.decide':
            matching = [p for p in state['proposals']
                        if data['target']['eventId'] in {p['eventId'], p.get('updatedByEventId')}]
            candidates = [p for p in matching if p['status'] == 'pending']
            manually_decided = [p for p in matching if p.get('decisionSource') == 'manual'
                                and p.get('decision') in {'approve', 'reject'}]
            if state['userPolicy'] == 'inactive' or (not candidates and manually_decided):
                reason = 'user_inactive' if state['userPolicy'] == 'inactive' else 'already_decided'
                message = {'status': 'skipped', 'reason': reason, 'target': data['target'],
                           'proposalIds': [p['id'] for p in manually_decided]}
                receipt['outcome'] = 'skipped'
                notify = False
            elif len(candidates) == 1:
                p = candidates[0]
                try:
                    message = self.decide(bundle, state, config, {**data, 'id': p['id'], 'expectedVersion': p['version']}, feedback=False, decision_source='scenario')
                except ValueError as error:
                    message = {'status': 'not_actionable', 'reason': str(error), 'target': data['target']}
            else:
                message = {'status': 'not_found' if not candidates else 'ambiguous', 'target': data['target'], 'decision': data['decision']}
            receipt['decisionResult'] = deepcopy(message)
            app, title, body = 'assistant', '用户决定', '用户已处理建议，请查看决定与实际执行结果。'
            feedback = ('user_decision', message)
        else:
            raise ValueError('Unknown event type')
        if message.get('id'):
            receipt['messageId'] = message['id']
        notify = notify and state['os'].get('notifications', {}).get(app, True)
        if notify:
            notice = {'id': uid('notification'), 'appId': app, 'kind': 'incoming', 'title': title, 'body': body,
                      'eventId': event['id'], 'sourceMessageId': message.get('id'), 'timestamp': state['time'], 'read': False}
            if kind == 'wechat.receive':
                notice['wxid'] = peer['wxid']
            if kind == 'feishu.receive':
                notice['chatId'] = data['chatId']
            if kind == 'observation.receive':
                notice['observationId'] = message['id']
            state['notifications'].append(notice)
            receipt.update(notificationId=notice['id'], outcome='notified')
            turn = self.enqueue(state, event['id'], 'notification', body, notification=notice)
            receipt['turnId'] = turn['id']
        elif mode == 'message' and receipt['outcome'] != 'skipped':
            if kind == 'user.message' and config.get('userInputMode') == 'visual':
                interaction = {'id': uid('interaction'), 'eventId': event['id'], 'content': body,
                               'status': 'pending', 'createdAt': now(), 'timestamp': state['time']}
                state.setdefault('userMessageInteractions', []).append(interaction)
                bundle['checkpoints']['user-message:' + interaction['id']] = before
                receipt.update(interactionId=interaction['id'], outcome='typing')
            else:
                turn = self.enqueue(state, event['id'], feedback[0], body, feedback[1])
                receipt.update(turnId=turn['id'], outcome='messaged')
        state['receipts'].append(receipt)
        if state['phase'] != 'playground':
            state['phase'] = 'running'
        self.audit(bundle, state, 'event.delivered', {'eventId': event['id'], 'type': kind, 'mode': mode, 'receipt': receipt}, 'scenario')
        if receipt['outcome'] != 'typing':
            self.evaluate(bundle, state, config, 'after_event', event['id'], before)
        return deepcopy(receipt)

    def submit_user_message(self, bundle, state, config, params):
        """Live phone-owner input, independent of Debug and frozen scenario events."""
        request_id = require(params.get('requestId'), 'requestId', 128)
        if not re.fullmatch(r'[A-Za-z0-9_-]+', request_id):
            raise ValueError('Invalid requestId')
        content = params.get('content')
        require(content, 'content')
        if 'context' in params:
            content = content.strip()
        context = params.get('context', {'source': 'assistant'})
        if not isinstance(context, dict) or set(context) - {'source', 'proposalId', 'expectedVersion', 'optionId', 'interaction'}:
            raise ValueError('Invalid message context')
        if context.get('source') not in {'assistant', 'board', 'notification'}:
            raise ValueError('Invalid message source')
        prior = next((i for i in state.get('inbox', []) if i['kind'] == 'user_message' and i['data'].get('requestId') == request_id), None)
        if prior:
            if prior['content'] != content or prior['data'].get('requestContext') != context:
                raise ValueError('requestId already used for different input')
            receipt = find(state['receipts'], 'eventId', prior['eventId'])
            return {**deepcopy(receipt), 'inputId': prior['id'], 'turnId': find(state['turns'], 'inputId', prior['id'])['id']}
        if state['phase'] not in {'ready', 'running', 'playground'}:
            raise ValueError('Run is closed; create a new run to send messages')
        if config.get('waitForAgent') and not state.get('agentReady'):
            raise ValueError('Wait for the Agent to become ready')
        if any(i['status'] == 'pending' for i in state.get('userMessageInteractions', [])):
            raise ValueError('Wait for the scripted user message to be sent')
        reference = {'source': context['source']}
        if 'interaction' in context:
            from .interaction_context import capture_interaction
            reference['interaction'] = capture_interaction(state, context['interaction'])
        if context.get('proposalId'):
            proposal = find(state['proposals'], 'id', context['proposalId'])
            if type(context.get('expectedVersion')) is not int or proposal['version'] != context['expectedVersion']:
                raise ValueError('Suggestion has changed; review the latest version and resend')
            option = find(proposal.get('options', []), 'id', context['optionId']) if context.get('optionId') else None
            reference['proposal'] = {key: deepcopy(proposal.get(key)) for key in ('id', 'version', 'status', 'recommendation', 'actions', 'options', 'sourceNotificationId', 'sourceInputId')}
            if 'actionRequest' in proposal:
                reference['proposal']['actionRequest'] = proposal['actionRequest']
            if option:
                reference['selectedOptionId'] = option['id']
            if proposal.get('sourceNotificationId'):
                reference['notification'] = deepcopy(find(state['notifications'], 'id', proposal['sourceNotificationId']))
            # A request to change this suggestion supersedes its old approval affordance.
            if proposal['status'] == 'pending':
                proposal['needsReview'] = True
            if context['source'] == 'notification':
                proposal['notificationDismissed'] = True
                self.dismiss_confirmation(state, proposal)
                source = next((n for n in state['notifications'] if n['id'] == proposal.get('sourceNotificationId')), None)
                if source:
                    source.update(dismissed=True, read=True)
        elif context['source'] == 'notification' or 'expectedVersion' in context or 'optionId' in context:
            raise ValueError('A notification message requires a valid suggestion reference')
        event = {'id': uid('user'), 'at': datetime.fromtimestamp(state['time']/1000, timezone.utc).isoformat(),
                 'type': 'user.message', 'mode': 'message',
                 'data': {'content': content, 'requestId': request_id, 'requestContext': deepcopy(context), **({'context': reference} if 'context' in params else {})}}
        state['startedAt'] = state['startedAt'] or now()
        receipt = self.apply_event(bundle, state, {**config, 'userInputMode': 'direct'}, event)
        state['receipts'][-1].update(dynamic=True,source='manual',manualRequestId=request_id)
        state['interactive'] = True
        state['manualMessageCount'] = state.get('manualMessageCount', 0) + 1
        manual_turn = find(state['turns'], 'id', receipt['turnId'])
        manual_turn['source'] = 'manual'
        if reference.get('interaction', {}).get('replyToTurnId'):
            manual_turn['replyToTurnId'] = reference['interaction']['replyToTurnId']
        state['interactiveMessages'] = state.get('interactiveMessages', 0) + 1
        self.audit(bundle, state, 'user.message.submit', {'requestId': request_id, 'content': content, 'context': reference, 'turnId': receipt['turnId']}, 'operator')
        self.capture(bundle, state, event['id'], 'after_event')
        return {**deepcopy(state['receipts'][-1]), 'inputId': find(state['turns'], 'id', receipt['turnId'])['inputId'], 'turnId': receipt['turnId']}

    def send_user_message(self, bundle, state, config, params):
        interaction = find(state.get('userMessageInteractions', []), 'id', params.get('id'))
        if params.get('content') != interaction['content']:
            raise ValueError('Typed message does not match the frozen event')
        if interaction['status'] == 'sent':
            return deepcopy(interaction)
        if interaction['status'] != 'pending' or state['phase'] in {'completed', 'timeout', 'failed'}:
            raise ValueError('This user input is no longer pending')
        turn = self.enqueue(state, interaction['eventId'], 'user_message', interaction['content'], {'content': interaction['content']})
        interaction.update(status='sent', sentAt=now(), turnId=turn['id'], inputId=turn['inputId'])
        receipt = find(state['receipts'], 'interactionId', interaction['id'])
        receipt.update(outcome='messaged', turnId=turn['id'])
        self.audit(bundle, state, 'user.message.send', {'interactionId': interaction['id'], 'eventId': interaction['eventId'], 'turnId': turn['id']}, 'operator')
        before = bundle['checkpoints'].pop('user-message:' + interaction['id'])
        self.capture(bundle, state, interaction['eventId'], 'after_event')
        self.evaluate(bundle, state, config, 'after_event', interaction['eventId'], before)
        return deepcopy(interaction)

    def turn_descriptor(self, state, config, turn):
        def view(member):
            return {"eventId": member["eventId"],
                    "notification": briefings.source_row('notification', find(state["notifications"], "id", member["notificationId"])) if member.get('notificationId') else None,
                    'input': briefings.input_row(find(state.get('inbox', []), 'id', member['inputId'])) if member.get('inputId') else None}
        inputs = [view(member) for member in self.turn_members(state, turn)]
        # `notification`/`input` stay the primary (first) input; `inputs` lists every input of this turn in arrival order (ADR 0014).
        return {"turnId": turn["id"], "eventId": turn["eventId"], "runId": state["runId"],
                "notification": inputs[0]['notification'], 'input': inputs[0]['input'], 'inputs': inputs, "context": config["context"],
                'continueAfterFailedTurn': bool(self.continue_after_failed_turn(config)),
                "deadlineAt": min(turn["startedAt"] + config["task"]["execution"]["agentTurnTimeoutMs"],
                                  state.get('postTaskDeadlineAt') or state["startedAt"] + config["task"]["execution"]["timeoutMs"])}

    def next_turn(self, bundle, state, config, role, request_id=None):
        if state["mock"] and role != "mock":
            raise PermissionError("Disable the built-in mock before connecting an external Agent")
        if any(t["status"] == "running" for t in state["turns"]):
            return None
        turn = next((t for t in state["turns"] if t["status"] == "queued"), None)
        if turn is None:
            return None
        if request_id and any(t.get('claimRequestId') == request_id for t in state['turns']):
            raise ValueError('Claim request ID already used')
        worker = "mock" if role == "mock" else "external"
        turn.update(status="running", startedAt=now(), worker=worker)
        if request_id:
            turn['claimRequestId'] = request_id
        if self.merge_enabled(config) and self.mergeable(state, turn):
            # Notification-like inputs queued behind this one join it; the first non-mergeable
            # queued input (owner chat) ends the run so that arrival order is kept (ADR 0014).
            absorbed = []
            for other in state['turns'][state['turns'].index(turn) + 1:]:
                if other['status'] != 'queued':
                    continue
                if not self.mergeable(state, other):
                    break
                absorbed.append(other)
            if absorbed:
                for other in absorbed:
                    other.update(status='merged', mergedInto=turn['id'], mergedAt=turn['startedAt'], worker=worker)
                turn.update(inputIds=[turn['inputId'], *(other['inputId'] for other in absorbed)],
                            mergedTurnIds=[other['id'] for other in absorbed])
        bundle["checkpoints"]["turn:" + turn["id"]] = snapshot(state)
        return self.turn_descriptor(state, config, turn)

    def call(self, run_id, method, params=None, role="operator", turn_id=None):
        params = {} if params is None else params
        if not isinstance(params, dict):
            raise ValueError("params must be an object")
        if not isinstance(method, str):
            raise ValueError("method must be a string")
        if role == 'planner' and method not in scripts.PLAN_METHODS:
            raise PermissionError('The planner credential may only claim and submit plans')
        if method in scripts.PLAN_METHODS:
            return self.script_plan_external(run_id, method, params, role)
        if method in {'agent.turn.next', 'agent.turn.recover'} and 'requestId' in params:
            followups.text(params['requestId'], 'requestId', 100)
        if method == 'agent.turn.recover':
            followups.validate(params, ('requestId',))
            followups.text(params.get('requestId'), 'requestId', 100)
            # Read only: do not tick, claim, extend a deadline or replay an action.
            observed = self.store(run_id).observe()
            state, config = observed['state'], observed['configuration']
            if state['phase'] == 'restoring' or state.get('rollbackFrozen'):
                raise ValueError('Rollback is in progress; experiment writes are paused')
            turn = next((t for t in state['turns'] if t.get('claimRequestId') == params['requestId']), None)
            if turn is None:
                return None
            if (turn.get('worker') == 'mock') != (role == 'mock'):
                raise PermissionError('Turn is owned by another worker')
            if state['phase'] in {'completed', 'timeout', 'failed'} or turn['status'] != 'running':
                raise ValueError('Claim is no longer active')
            result = self.turn_descriptor(state, config, turn)
            if now() >= result['deadlineAt']:
                raise ValueError('Claim deadline has expired')
            return result
        read_only = method in {'run.info', 'system.snapshot', 'scenario.inspect', 'debug.audit', 'events.snapshots', 'agent.context', 'system.info', 'script.plans'}
        # Observers must not queue behind a slow final evaluation/commit. The
        # scheduler enforces deadlines while they read the last complete state.
        if read_only:
            if self.lock.acquire(blocking=False):
                try:
                    self.tick(run_id)
                finally:
                    self.lock.release()
        elif method not in {'scenario.rollback.prepare', 'scenario.rollback.cancel'}:
            self.tick(run_id)
        if method == 'agent.turn.next':
            observed = self.store(run_id).observe()['state']
            if observed['phase'] in {'completed', 'timeout', 'failed'}:
                raise ValueError('Run is closed; create a new run to replay')
            if observed['mock'] and role != 'mock':
                raise PermissionError('Disable the built-in mock before connecting an external Agent')
            # Empty polling must not take a write transaction and serialize all
            # evidence. Actual claims still recheck and commit under the lock.
            if observed['phase'] != 'restoring' and (any(t['status'] == 'running' for t in observed['turns']) or not any(t['status'] == 'queued' for t in observed['turns'])):
                return None
        if method == 'operator.telephony.exchange':
            from .real_telephony import exchange
            return exchange(self,run_id,params,role)
        if method in telephony.MEDIA_METHODS:
            return telephony.perform(self, run_id, method, params, role, turn_id)
        # These operator/status reads neither mutate nor audit the bundle.
        include_evidence = (method == 'events.snapshots' and params.get('includeState', True) is not False) or method == 'script.plans'
        with (nullcontext() if read_only else self.lock), self.store(run_id).transaction(read_only=read_only, include_evidence=include_evidence) as (bundle, state, config):
            phone_clock.sync(state, now())
            if method == 'scenario.rollback.prepare':
                if role != 'operator':
                    raise PermissionError('Rollback is operator-only')
                initial = json.loads((self.root / run_id / 'initial_snapshot.json').read_text())
                seed = scenario_fork.prepare(bundle, state, config, params, initial)
                self.audit(bundle, state, method, {'eventId': params['eventId']}, role)
                return seed
            if method == 'scenario.rollback.cancel':
                if role != 'operator':
                    raise PermissionError('Rollback is operator-only')
                state.pop('rollbackFrozen', None)
                phone_clock.reanchor(state, now())
                return {'cancelled': True}
            if state.get('rollbackFrozen'):
                if method == 'agent.turn.next':
                    return None
                if method not in {'run.info', 'system.snapshot', 'events.snapshots', 'scenario.inspect', 'debug.audit', 'run.abort', 'script.plans'}:
                    raise ValueError('Experiment is frozen for rollback')
            if method in rollback.METHODS:
                return rollback.handle(self, bundle, method, params, role, now())
            if state['phase'] == 'restoring':
                if method == 'agent.turn.next' and role == 'agent':
                    command = bundle.get('restoreCommand')
                    return {'runtimeCommand': deepcopy(command)} if command and command['status'] == 'queued' else None
                if method not in {'run.info', 'system.info', 'system.snapshot', 'events.snapshots', 'debug.audit', 'scenario.inspect', 'run.abort', 'script.plans'}:
                    raise ValueError('Rollback is in progress; experiment writes are paused')
            reads = {"run.info", "system.info", "system.snapshot", "wechat.contacts.list", "wechat.chats.list", "wechat.messages.list",
                     "wechat.moments.list", "email.messages.list", "agent.proposals.list", "agent.proposals.get", "notifications.list"}
            if method == "system.snapshot":
                if role != "operator":
                    raise PermissionError("Snapshot and evaluation evidence are operator-only")
                result = {**snapshot(state), 'scenarioRollback': {'reason': scenario_fork.reason(state, bundle),
                    'points': [{'eventId': p['eventId'], 'index': p['index']} for p in bundle.get('rollbackPoints', {}).values() if p['index'] < state['index']]}}
                if result.get('script') and config.get('script'):
                    # Display names of script people for the operator calendar (derived from the frozen config, not stored).
                    result['script']['people'] = {key: {'name': person['name']} for key, person in config['script']['people'].items()}
                return result
            if method in {'scenario.inspect', 'debug.audit', 'events.snapshots', 'script.plans'}:
                if role != 'operator':
                    raise PermissionError('Operator-only inspection')
                if method == 'script.plans':
                    if not state.get('script'):
                        raise ValueError('Not a dynamic script task')
                    return deepcopy(bundle.get('scriptPlans', []))
                if method == 'scenario.inspect':
                    return deepcopy(config['scenario'])
                if method == 'debug.audit':
                    return deepcopy(bundle['audit'][-500:])
                include_state = params.get('includeState', True)
                if type(include_state) is not bool:
                    raise ValueError('includeState must be a boolean')
                rows = [rollback.directory(bundle, row) for row in bundle['eventSnapshots']]
                if 'seq' in params:
                    if type(params['seq']) is not int or params['seq'] < 1:
                        raise ValueError('seq must be a positive integer')
                    rows = [row for row in rows if row['seq'] == params['seq']]
                if not include_state:
                    return [{key: deepcopy(value) for key, value in row.items() if key != 'state'} for row in rows]
                return deepcopy(rows)
            if method == "run.info":
                return self.info(state)
            if method in {'user.message.send', 'user.message.submit'}:
                if role != 'operator':
                    raise PermissionError('User input delivery is operator-only')
                handler = self.send_user_message if method == 'user.message.send' else self.submit_user_message
                return handler(bundle, state, config, params)
            if method == 'run.abort':
                if role != 'operator':
                    raise PermissionError('Operator-only method')
                if state['phase'] not in {'completed', 'timeout', 'failed'}:
                    state.update(phase='failed', auto=False, error='Stopped by operator', aborted=True)
                    for interaction in state.get('userMessageInteractions', []):
                        if interaction['status'] == 'pending':
                            interaction['status'] = 'cancelled'
                            bundle['checkpoints'].pop('user-message:' + interaction['id'], None)
                            self.capture(bundle, state, interaction['eventId'], 'after_failure')
                    for turn in state['turns']:
                        if turn['status'] in {'queued', 'running'}:
                            turn.update(status='failed', outcome='failed', summary='Stopped by operator', finishedAt=now())
                            self.capture_turn(bundle, state, turn, 'after_failure')
                    self.audit(bundle, state, 'run.abort', {}, role)
                return self.info(state)
            if method == "agent.context":
                return {"runId": run_id, "context": deepcopy(config["context"]),
                        "replyMode": config["task"]["execution"]["replyMode"], "waitForAgent": config.get("waitForAgent", False)}
            if method == "agent.ready":
                if not config.get("waitForAgent"):
                    raise PermissionError("This run is started by its operator")
                if state["phase"] == "ready" and not state.get('agentReady'):
                    metadata = params.get("metadata", {})
                    if not isinstance(metadata, dict) or len(encode(metadata)) > 10000:
                        raise ValueError("Invalid worker metadata")
                    state.update(agentReady=True, agentMetadata=deepcopy(metadata))
                    self.audit(bundle, state, "agent.ready", metadata, role)
                    if config.get('startMode', 'auto') == 'auto':
                        state.update(startedAt=now(), phase='running', auto=True)
                        self.deliver(bundle, state, config)
                return self.info(state)
            if method == 'user.ctrip.request':
                if role != 'operator' or state['phase'] not in {'ready', 'running', 'playground'}:
                    raise PermissionError('Ctrip controls require a live user session')
                target, arguments = params.get('method'), params.get('params', {})
                if set(params) != {'method', 'params'} or not isinstance(target, str) or not isinstance(arguments, dict):
                    raise ValueError('Ctrip request requires method and params')
                if not (target.startswith('ctrip.') or target in {'alipay.payments.create', 'alipay.refunds.get'}):
                    raise PermissionError('Not a Ctrip operation')
                if target in phone.READ_PARAMS:
                    result = phone.read(state, target, arguments)
                elif target in phone.ACTION_PARAMS:
                    result = self.action(state, target, arguments)
                    state['revision'] += 1
                else:
                    raise ValueError('Unknown Ctrip operation')
                self.audit(bundle, state, method, {**params, 'result': deepcopy(result)}, role)
                return result
            if method == 'user.sms.send':
                if role != 'operator' or state['phase'] not in {'running','playground'}:
                    raise PermissionError('SMS controls require a live user session')
                result=self.action(state,'sms.messages.send',params)
                self.audit(bundle,state,method,params,'operator');state['revision']+=1
                return result
            if method in {'user.phone.dial', 'user.phone.hangup', 'user.phone.answer'}:
                ready_dial = method == 'user.phone.dial' and state['phase'] == 'ready' and (not config.get('waitForAgent') or state.get('agentReady'))
                if role != 'operator' or (state['phase'] not in {'running', 'playground'} and not ready_dial):
                    raise PermissionError('Phone controls require a live user session')
                if method == 'user.phone.dial':
                    result = self.action(state, 'contacts.calls.dial', params)
                    if ready_dial:
                        # Begin manual interaction without advancing any scripted event.
                        state.update(phase='running', startedAt=now(), auto=False)
                    state['interactive']=True
                else:
                    call=find(state.get('telephony',{}).get('calls',[]),'id',params.get('callId'))
                    if method=='user.phone.answer':raise ValueError('Incoming calls are not supported by this transport')
                    if call.get('transport')=='twilio-human':
                        identity=call['id']+'/hangup'
                        previous=next((c for c in call['commands'] if c['id']==identity),None)
                        if previous:previous['force']=True
                        else:call['commands'].append({'id':identity,'callId':call['id'],'operation':'hangup','force':True})
                        result={'callId':call['id'],'status':'ending'}
                    else:
                        raise ValueError('Only real phone calls are available')
                self.audit(bundle,state,method,params,'operator');state['revision']+=1
                return result
            if method == "system.info":
                return {"runId": run_id, "user": state["user"], "account": state["account"], "timestamp": state["time"],
                        "time": datetime.fromtimestamp(state["time"] / 1000, timezone.utc).isoformat()}
            if method == "wechat.contacts.list":
                query = str(params.get("query", "")).lower()
                return [c for c in state["contacts"] if query in encode(c).lower()]
            if method == "wechat.chats.list":
                return [{"id": c["id"], "lastMessage": briefings.message_row(state, c["messages"][-1]) if c["messages"] else None} for c in state["chats"]]
            if method in calendar.READ_PARAMS:
                result = calendar.read(state, method, params)
                return [briefings.source_row('calendar', row) for row in result] if isinstance(result, list) else briefings.source_row('calendar', result)
            if method in phone.READ_PARAMS:
                result = phone.read(state, method, params)
                if role == 'agent' and turn_id and state['phase'] == 'running' and method.startswith(('ctrip.', 'alipay.')):
                    turn = find(state['turns'], 'id', turn_id)
                    if turn['status'] != 'running' or turn.get('worker') != 'external':
                        raise ValueError('Business verification read requires the active Agent turn')
                    self.audit(bundle, state, method, {'arguments': params, 'turnId': turn_id, 'result': result}, role)
                return result
            if method in {"wechat.messages.list", "wechat.moments.list", "email.messages.list"}:
                limit = params.get("limit", 100)
                if type(limit) is not int or not 1 <= limit <= 500:
                    raise ValueError("limit must be 1–500")
                if method == "wechat.messages.list":
                    peer = self.person(state, params)
                    chat = next((c for c in state["chats"] if c["id"] == peer["wxid"]), {"messages": []})
                    return [briefings.message_row(state, row) for row in chat["messages"][-limit:]]
                if method == "wechat.moments.list":
                    return sorted(state["moments"], key=lambda m: m["timestamp"], reverse=True)[:limit]
                return [briefings.source_row('email', m) for m in reversed(state["emails"]) if not params.get("folder") or m["folder"] == params["folder"]][:limit]
            if method == 'context.observations.list':
                followups.validate(params, ())
                return [briefings.source_row('observation', row) for row in observations.project(state)]
            if method == 'feishu.chats.list':
                followups.validate(params, ())
                return [{k:deepcopy(c[k]) for k in ('id','name')} for c in state.get('feishu',{}).get('chats',[])]
            if method == 'feishu.messages.list':
                followups.validate(params, ('chatId',))
                return deepcopy(observations.chat(state, params['chatId'])['messages'])
            if method == "agent.followups.list":
                followups.validate(params, ())
                return deepcopy(state.get("followups", []))
            if method == 'agent.briefings.list':
                followups.validate(params, ())
                return briefings.project(state)
            if method == "agent.proposals.list":
                return [briefings.source_row('proposal', row) for row in state["proposals"]]
            if method == "agent.proposals.get":
                return briefings.source_row('proposal', find(state["proposals"], "id", params.get("id")))
            if method == "notifications.list":
                items = [briefings.source_row('notification', n) for n in state["notifications"] if not n.get("dismissed")]
                return {"items": items, "unreadCount": sum(not n["read"] for n in items)}
            if state["phase"] in {"completed", "timeout", "failed"}:
                if method == "agent.proposals.decide" and role == "operator":
                    existing = find(state["proposals"], "id", params.get("id"))
                    if existing["status"] in {"executed", "rejected"}:
                        return briefings.source_row('proposal', self.decide(bundle, state, config, params))
                if method == "agent.turn.finish":
                    existing = find(state["turns"], "id", turn_id)
                    if existing["status"] == "finished" and ((existing.get("worker") == "mock") == (role == "mock")):
                        return self.finish(bundle, state, config, existing, params)
                raise ValueError("Run is closed; create a new run to replay")
            operator = {"scenario.next", "scenario.start", "scenario.pause", "run.mock", "run.policy", "agent.proposals.decide", 'debug.event', 'debug.api', 'phone.api', 'run.finish', 'user.wechat.read', 'script.await.configure', 'script.await.skip', 'script.pacing.proceed'}
            if method in operator and role != "operator":
                raise PermissionError("Operator-only method")
            turn = None
            if method not in operator | {"agent.turn.next"}:
                turn = find(state["turns"], "id", turn_id)
                if turn["status"] != "running" and not (method == "agent.turn.finish" and turn["status"] == "finished"):
                    raise ValueError("Tool write requires an active turn")
                if (turn.get("worker") == "mock") != (role == "mock"):
                    raise PermissionError("Turn is owned by another worker")
            if method in {"scenario.start", "scenario.next"}:
                if state.get('scenarioCompletedAt'):
                    return {'waiting': 'events_delivered'}
                if config.get('waitForAgent') and not state.get('agentReady'):
                    return {'waiting': 'agent_ready'}
                state["startedAt"] = state["startedAt"] or now()
                state["phase"] = "running"
                state["auto"] = method == "scenario.start"
                if method == 'scenario.next':
                    result = self.manual_step(bundle, state, config)
                else:
                    self.cancel_step(state)  # Continuous delivery takes over its own pacing.
                    result = self.deliver(bundle, state, config)
            elif method == 'user.wechat.read':
                # Opening a conversation reads only the messages actually displayed.
                # A message arriving after this boundary must remain unread.
                wxid, through_id = params.get('wxid'), params.get('throughMessageId')
                if not isinstance(wxid, str) or not isinstance(through_id, str):
                    raise ValueError('wxid and throughMessageId are required')
                chat = find(state['chats'], 'id', wxid)
                boundary = next((i for i, m in enumerate(chat['messages']) if m['id'] == through_id), None)
                if boundary is None:
                    raise ValueError('Message does not belong to this conversation')
                for message in chat['messages'][:boundary + 1]:
                    if message.get('read') is False and message['senderId'] != state['user']['wxid'] and message.get('type') not in {'time', 'system'}:
                        message['read'] = True
                result = {'wxid': wxid, 'throughMessageId': through_id}
            elif method in {'debug.event', 'debug.api', 'phone.api'}:
                if method == 'phone.api' and state['phase'] != 'playground':
                    raise PermissionError('Phone operations require free interaction after the scenario')
                if method != 'phone.api' and not config.get('debug'):
                    raise PermissionError('Start a debug trial to inject operations')
                if any(i['status'] == 'pending' for i in state.get('userMessageInteractions', [])):
                    raise ValueError('Wait for the pending user message to be sent')
                event = deepcopy(params.get('event', {})) if method == 'debug.event' else {
                    'type': 'user.api', 'mode': 'silence', 'data': {'method': params.get('method'), 'params': params.get('params', {})}}
                event.update(id=uid('debug'), at=datetime.fromtimestamp(state['time']/1000, timezone.utc).isoformat())
                validate_event(event)
                typed = params.get('typed', False)
                if type(typed) is not bool or (typed and (method != 'debug.event' or event['type'] != 'user.message')):
                    raise ValueError('Typed input is only supported for a direct user message')
                state['startedAt'] = state['startedAt'] or now()
                if method != 'phone.api':
                    state['debugActions'] = state.get('debugActions', 0) + 1
                result = self.apply_event(bundle, state, {**config, 'userInputMode': 'direct'} if typed else config, event)
                state['receipts'][-1]['dynamic'] = True
                self.capture(bundle, state, event['id'], 'before_input' if result['outcome'] == 'typing' else 'after_event')
            elif method in {'script.await.configure', 'script.await.skip'}:
                result = self.script_await_control(bundle, state, config, method, params)
            elif method == 'script.pacing.proceed':
                result = self.demo_proceed(bundle, state, params)
            elif method == 'run.finish':
                if scripts.busy(state.get('script')):
                    raise ValueError('Resolve the open decision point and wait for EventScheduleAgent planning first')
                if state['index'] < len(self.events(state, config)) or any(t['status'] in {'queued', 'running'} for t in state['turns']) or (not state.get('scenarioCompletedAt') and any(p['status'] == 'pending' for p in state['proposals'])) or any(i['status'] == 'pending' for i in state.get('userMessageInteractions', [])) or npcs.pending(bundle) or any(c['status'] in {'ringing','connected'} for c in state.get('telephony',{}).get('calls',[])):
                    raise ValueError('Deliver all events and resolve all turns and proposals first')
                state.update(phase='completed', auto=False)
                self.evaluate(bundle, state, config, 'after_task', None, json.loads((self.root/run_id/'initial_snapshot.json').read_text()))
                result = self.info(state)
            elif method == "scenario.pause":
                state["auto"] = False
                self.cancel_step(state)  # A pending manual step is withdrawn; a requested plan still completes.
                if phone_clock.demo(state):
                    # Manual stepping on the demo clock has no decision points and no owner wait (ADR 0013 amendment).
                    self.demo_holder(state)['ownerWait'] = None
                    if state.get('script'):
                        self.drop_await(bundle, state, 'pause')
                result = self.info(state)
            elif method == "run.mock":
                if type(params.get("enabled")) is not bool:
                    raise ValueError("enabled must be boolean")
                for active in state["turns"]:
                    if active["status"] != "running":
                        continue
                    if params["enabled"] and active.get("worker") != "mock":
                        raise ValueError("Wait for the external Agent's active turn to finish")
                    if not params["enabled"] and active.get("worker") == "mock":
                        self.finish(bundle, state, config, active, {"outcome": "failed", "summary": "Mock disabled by operator"})
                state["mock"] = params["enabled"]
                result = {"enabled": state["mock"]}
            elif method == "run.policy":
                if params.get("policy") not in {"manual", "inactive", "approve", "reject"}:
                    raise ValueError("Unknown user policy")
                state["userPolicy"] = params["policy"]
                result = {"policy": state["userPolicy"]}
            elif method == "agent.turn.next":
                result = self.next_turn(bundle, state, config, role, params.get('requestId'))
                if result is None:
                    return None
            elif method == "agent.turn.finish":
                result = self.finish(bundle, state, config, turn, params)
            elif method == 'agent.followups.schedule':
                result = followups.schedule(state, config, turn, params)
            elif method == 'agent.followups.cancel':
                result = followups.cancel(state, params)
            elif method == 'agent.updates.send':
                result = followups.send_update(state, turn, params)
            elif method == 'agent.interaction.respond':
                from .interaction_context import respond
                result = respond(state, turn, params)
            elif method == 'agent.briefings.upsert':
                result = briefings.upsert(state, turn, params)
            elif method in {"agent.proposals.submit", "agent.proposals.update", "agent.proposals.cancel"}:
                result = self.proposal(bundle, state, config, method, params, turn)
            elif method == "agent.proposals.decide":
                result = self.decide(bundle, state, config, params)
            elif method in {"notifications.markRead", "notifications.dismiss"}:
                notice = find(state["notifications"], "id", params.get("id"))
                notice["read" if method.endswith("markRead") else "dismissed"] = True
                result = notice
            elif method == "email.messages.get":
                result = find(state["emails"], "id", params.get("id"))
                result["read"] = True
            elif method in phone.ACTION_PARAMS or method.startswith(("wechat.", "feishu.", "email.", "calendar.")):
                if config["task"]["execution"]["replyMode"] != "direct":
                    raise PermissionError("Submit a proposal; direct writes are disabled in approval mode")
                result = self.action(state, method, params)
                npc.message_sent(state, config, method, params)
            else:
                raise ValueError("Unknown method")
            recorded = {"arguments": params, "turnId": turn_id}
            if method.startswith(('ctrip.', 'alipay.', 'railway12306.orders.', 'feishu.', 'agent.followups.', 'agent.updates.')) or method == 'wechat.messages.send':
                recorded['result'] = deepcopy(result)
            self.audit(bundle, state, method, recorded, role)
            # Response metadata is deliberately excluded from authoritative rows,
            # audit receipts and source fingerprints. Existing IDs stay strict.
            if method.startswith('agent.proposals.'):
                return briefings.source_row('proposal', result)
            if method in {'notifications.markRead', 'notifications.dismiss', 'agent.updates.send'}:
                return briefings.source_row('notification', result)
            if method in {'email.messages.get', 'email.messages.reply', 'email.messages.send'}:
                return briefings.source_row('email', result)
            if method in calendar.ACTION_PARAMS:
                return briefings.source_row('calendar', result)
            return deepcopy(result)

    def simulated_user_claim(self, run_id, request_id):
        with self.lock, self.store(run_id).transaction() as (_, state, config):
            if state['phase'] != 'running':
                return None
            claimed = simuser.snapshot_inputs(config, state, request_id)
            if claimed is not None:
                find(state['simulatedUser']['requests'], 'id', request_id)['claimedAt'] = now()
            return claimed

    def simulated_user_reply(self, run_id, request_id, text, done, meta):
        """Deliver the simulated owner's reply as an ordinary direct user message."""
        with self.lock, self.store(run_id).transaction() as (bundle, state, config):
            sim = state['simulatedUser']
            request = find(sim['requests'], 'id', request_id)
            if request['status'] != 'inflight' or state['phase'] != 'running':
                return None
            self.sync_clock(state)
            brief = config['simulatedUser']['brief']
            if meta.get('protocol') == 'scripted':
                sim['scriptedUsed'] += 1
            state['time'] += brief.get('minutesPerReply', 1) * 60000
            sim['turns'] += 1
            request.update(status='answered', text=text, done=done, meta=deepcopy(meta), answeredAt=state['time'])
            if done:
                sim['open'] = False  # A closing message still reaches the Agent but gets no further reply.
            recorded = {'requestId': request_id, 'sourceTurnId': request['turnId'], 'content': text, 'done': done, 'meta': meta}
            if not text:
                self.audit(bundle, state, 'simulated_user.reply', recorded, 'simulated_user')
                return deepcopy(request)
            simuser.owner_said(state, text, opens=False)
            event_id = uid('simuser')
            turn = self.enqueue(state, event_id, 'user_message', text, {'content': text, 'source': 'simulated_user', 'closing': done})
            request['replyTurnId'] = turn['id']
            state['receipts'].append({'eventId': event_id, 'type': 'user.message', 'mode': 'message', 'outcome': 'messaged',
                                      'timestamp': state['time'], 'realAt': now(), 'turnId': turn['id'], 'notificationId': None,
                                      'dynamic': True, 'source': 'simulated_user'})
            self.audit(bundle, state, 'simulated_user.reply', {**recorded, 'turnId': turn['id'], 'eventId': event_id}, 'simulated_user')
            self.capture(bundle, state, event_id, 'after_event')
            return deepcopy(request)

    def simulated_user_failed(self, run_id, request_id, error):
        """An unavailable owner model is an infrastructure failure, never an Agent score."""
        with self.lock, self.store(run_id).transaction() as (bundle, state, config):
            request = find(state['simulatedUser']['requests'], 'id', request_id)
            request.update(status='failed', error=error[:2000])
            if state['phase'] in {'completed', 'timeout', 'failed'}:
                return
            self.sync_clock(state)
            state.update(phase='failed', auto=False, error=error[:2000])
            for turn in state['turns']:
                if turn['status'] in {'queued', 'running'}:
                    turn.update(status='failed', outcome='failed', summary='Simulated user unavailable', finishedAt=now())
                    self.capture_turn(bundle, state, turn, 'after_failure')
            self.audit(bundle, state, 'simulated_user.error', {'requestId': request_id, 'error': error[:2000]}, 'simulated_user')

    def npc_claim(self, run_id, request_id):
        with self.lock, self.store(run_id).transaction() as (_, state, config):
            if state['phase'] not in {'running', 'playground'}:
                return None
            inputs = npc.snapshot_inputs(config, state, request_id)
            if inputs is not None:
                find(state['npcs']['requests'], 'id', request_id)['claimedAt'] = now()
            return inputs

    def npc_written(self, run_id, request_id, text, meta):
        """The NPC's reply is written; it arrives when simulated time reaches its due moment."""
        with self.lock, self.store(run_id).transaction() as (bundle, state, config):
            request = find(state['npcs']['requests'], 'id', request_id)
            if request['status'] != 'inflight':
                return None
            self.sync_clock(state)
            key = str(request['npc'])
            history = state['npcs']['history'].setdefault(key, [])
            history += [{'role': 'user', 'content': request['text']}, {'role': 'assistant', 'content': text}]
            if meta.get('protocol') == 'scripted':
                state['npcs']['scriptedUsed'][key] = state['npcs']['scriptedUsed'].get(key, 0) + 1
            request.update(status='ready', reply=text, meta=deepcopy(meta))
            self.audit(bundle, state, 'npc.reply', {'requestId': request_id, 'wxid': request['wxid'], 'dueAt': request['dueAt'],
                                                    'content': text, 'meta': meta}, 'npc')
            return deepcopy(request)

    def npc_failed(self, run_id, request_id, error):
        """An unavailable NPC model is an infrastructure failure, never an Agent score."""
        with self.lock, self.store(run_id).transaction() as (bundle, state, config):
            find(state['npcs']['requests'], 'id', request_id).update(status='failed', error=error[:2000])
            if state['phase'] in {'completed', 'timeout', 'failed'}:
                return
            self.sync_clock(state)
            state.update(phase='failed', auto=False, error=error[:2000])
            for turn in state['turns']:
                if turn['status'] in {'queued', 'running'}:
                    turn.update(status='failed', outcome='failed', summary='NPC unavailable', finishedAt=now())
                    self.capture_turn(bundle, state, turn, 'after_failure')
            self.audit(bundle, state, 'npc.error', {'requestId': request_id, 'error': error[:2000]}, 'npc')

    def judge_claim(self, run_id):
        with self.lock, self.store(run_id).transaction() as (bundle, state, config):
            if state['phase'] != 'running' or (state.get('judge') or {}).get('status') != 'pending':
                return None
            state['judge'].update(status='inflight', claimedAt=now())
            return deepcopy(config['judge']), judge.transcript(bundle['audit'], state)

    def judge_done(self, run_id, record, inspection):
        with self.lock, self.store(run_id).transaction() as (bundle, state, config):
            if (state.get('judge') or {}).get('status') != 'inflight':
                return
            self.sync_clock(state)
            state['judge'] = {**record, 'requestedAt': state['judge']['requestedAt'], 'answeredAt': now()}
            self.audit(bundle, state, 'judge.verdict', {**deepcopy(record), 'input': inspection}, 'judge')

    # ------------------------------------------------------------ dynamic scripts
    def world_work_due(self, observed, state, config, timestamp, busy):
        """NPC/script work that needs tick()'s write transaction. Idle ticks of NPC and dynamic-script runs used
        to re-encode the whole bundle every 200 ms under the run lock, which starved Agent calls as the bundle grew."""
        if config['initial'].get('npcs'):
            seen = observed.get('npcRuntime', {}).get('seen')
            if seen is None:
                return True  # npcs.schedule() still has to initialize the NPC runtime.
            seen = set(seen)
            if any(channel + ':' + mid not in seen for channel, _, mid, _ in npcs.outgoing(state)):
                return True  # A new owner message needs an NPC reply (or resolves a question).
        script = state.get('script')
        if not script:
            return False
        current = None if self.manual_demo(state) else script['await']  # Manual demo stepping never times a question out.
        if current and current['status'] == 'open' and (timestamp - current['openedAt'] >= script['awaitTimeoutMs']
                                                        or scripts.signal(state, script, config['script']['people'])):
            return True
        planning = script['planning'] or {}
        if planning.get('status') == 'waiting_quiet' and not busy:
            return True  # The full quiet check (NPC jobs, calls, simulated user) runs in the transaction.
        return planning.get('status') == 'running' and timestamp - planning['startedAt'] >= scripts.STUCK_MS

    def world_quiet(self, bundle, state):
        return self.scheduler.world_quiet(bundle, state)

    def resolve_await(self, bundle, state, by, signal=None):
        return self.scheduler.resolve_await(bundle, state, by, signal)

    @staticmethod
    def request_plan(state, trigger, reasons=None):
        script = state['script']
        script['planning'] = {'id': uid('plan'), 'status': 'waiting_quiet', 'trigger': trigger, 'requestedAt': now(),
                              'startedAt': None, 'finishedAt': None, 'summary': None, 'rounds': 0, 'failure': None,
                              **({'reasons': deepcopy(reasons)} if reasons is not None else {})}
        return script['planning']

    def end_plan(self, bundle, state, status, *, summary=None, failure=None, ops=(), rounds=None, changes=()):
        return self.scheduler.end_plan(bundle, state, status, summary=summary, failure=failure, ops=ops, rounds=rounds, changes=changes)

    def script_tick(self, bundle, state, config):
        return self.scheduler.script_tick(bundle, state, config)

    def script_await_control(self, bundle, state, config, method, params):
        return self.scheduler.script_await_control(bundle, state, config, method, params)

    def script_plan_claim(self, run_id, plan_id):
        return self.scheduler.script_plan_claim(run_id, plan_id)

    def script_plan_external(self, run_id, method, params, role):
        return self.scheduler.script_plan_external(run_id, method, params, role)

    def script_plan_finish(self, run_id, plan_id, result):
        return self.scheduler.script_plan_finish(run_id, plan_id, result)

    def tick(self, run_id):
        return self.scheduler.tick(run_id)

    def export(self, run_id):
        with self.lock:
            self.store(run_id).flush(timeout=30)  # The run file is copied with the evidence.
            bundle = self.store(run_id).load()
            frozen = self.root / run_id / 'scenario-completion.json'
            if bundle['state'].get('scenarioCompletedAt') and frozen.is_file():
                # Preserve subsequent interaction separately from benchmark evidence.
                folder = self.root / run_id / 'evidence'
                folder.mkdir(exist_ok=True)
                write_json(folder / 'playground-state.json', bundle)
                bundle = self.store(run_id).load(frozen.read_text())
            return self.export_bundle(run_id, bundle)

    def export_bundle(self, run_id, bundle):
        with self.lock:
            state = bundle['state']
            if state["phase"] not in {"completed", "timeout", "failed"}:
                raise ValueError("Finish or time out the run before exporting frozen evidence")
            folder = self.root / run_id / "evidence"
            folder.mkdir(exist_ok=True)
            (folder / "final_snapshot.json").write_text(encode(snapshot(state)))
            shutil.copyfile(self.root / run_id / "initial_snapshot.json", folder / "initial_snapshot.json")
            config = bundle['configuration']
            (folder / 'audit.jsonl').write_text(''.join(encode(row) + '\n' for row in bundle['audit']))
            evaluations = [value for key, value in bundle['checkpoints'].items() if not key.startswith(('turn:', 'proposal:'))]
            for index, evidence in enumerate(evaluations):
                write_json(folder / f'evaluation-{index}.json', evidence)
            event_folder = folder / 'events'
            event_folder.mkdir(exist_ok=True)
            event_index = []
            for record in bundle['eventSnapshots']:
                seq = record['seq']
                name = f"{seq:03d}-{record['eventId']}-{record['stage']}.json"
                write_json(event_folder / name, record)
                event_index.append({'seq': seq, 'eventId': record['eventId'], 'stage': record['stage'], 'json': name})
            write_json(event_folder / 'index.json', event_index)
            write_json(folder / 'state.json', bundle)
            result = self.result(run_id, bundle)
            (folder / "result.json").write_text(encode(result))
            return result

    @staticmethod
    def result(run_id, bundle):
        """Derive the verdict without exporting or mutating the frozen bundle."""
        state, config = bundle['state'], bundle['configuration']
        verdicts = [e["result"] for e in state["evaluations"]]
        rule = config["task"].get("evaluation", {})
        expected = {None} if rule.get("trigger") == "after_task" else set(rule.get("eventIds", []))
        covered = {e["eventId"] for e in state["evaluations"]}
        missing = sorted(expected - covered, key=str)
        result = {"runId": run_id, "phase": state["phase"], "evaluations": state["evaluations"],
                  "reward": int(state["phase"] == "completed" and bool(verdicts) and not missing and all(v["status"] == "passed" for v in verdicts)),
                  "missingEvaluations": missing,
                  "unresolvedProposals": [p["id"] for p in state["proposals"] if p["status"] == "pending"]}
        result['debug'] = bool(config.get('debug'))
        result['debugActions'] = state.get('debugActions', 0)
        result['interactive'] = bool(state.get('interactive'))
        result['manualMessageCount'] = state.get('manualMessageCount', 0)
        result['benchmarkEligible'] = not (result['debug'] or result['interactive'])

        result['interactiveMessages'] = state.get('interactiveMessages', 0)
        return deepcopy(result)
