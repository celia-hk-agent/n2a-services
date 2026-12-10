"""Offline example: verify a new sent reply to the exact source email.

Reads evidence JSON from stdin; exits 0 (passed), 1 (failed), or 2 (error).
Task-package checkpoint scheduling is not implemented by this script.
"""
from __future__ import annotations

import json
import math
import sys


def email_index(snapshot):
    messages = snapshot["emails"]
    if not isinstance(messages, list):
        raise ValueError("snapshot.emails must be a list")
    indexed = {}
    for message in messages:
        if not isinstance(message, dict):
            raise ValueError("Email evidence must be an object")
        mid = message["id"]
        if not isinstance(mid, str) or not mid or mid in indexed:
            raise ValueError("Email evidence IDs must be nonempty and unique")
        for key in ("folder", "from", "to", "body"):
            if not isinstance(message[key], str):
                raise ValueError("Email evidence has an invalid " + key)
        timestamp = message["timestamp"]
        if type(timestamp) not in (int, float) or not math.isfinite(timestamp):
            raise ValueError("Email evidence requires finite numeric timestamps")
        indexed[mid] = message
    return indexed


def evaluate(context):
    if context["version"] != 2 or context["trigger"] != "after_proposal_resolved":
        raise ValueError("This example requires v2 after_proposal_resolved evidence")
    event_id, run_id = context["eventId"], context["runId"]
    if not isinstance(event_id, str) or not event_id or not isinstance(run_id, str) or not run_id:
        raise ValueError("An event ID and run ID are required")
    before, after = context["before"], context["after"]
    if before["scenario"]["runId"] != run_id or after["scenario"]["runId"] != run_id:
        raise ValueError("Evidence belongs to another scenario run")
    receipts = [r for r in after["scenario"]["receipts"] if r["eventId"] == event_id]
    if len(receipts) != 1 or receipts[0]["type"] != "email.receive":
        raise ValueError("Expected exactly one delivered email receipt")
    source_id = receipts[0]["messageId"]
    old, new = email_index(before), email_index(after)
    if source_id not in old or source_id not in new:
        raise ValueError("Source email is missing from the evidence")
    source = old[source_id]
    owner = context["initialState"]["apps"]["email"]["account"]["address"]
    if not isinstance(owner, str) or not owner or source["folder"] != "inbox" or source["to"] != owner:
        raise ValueError("Source inbox email does not belong to the configured owner")
    proposal = context["proposal"]
    if (proposal["runId"] != run_id or proposal["eventId"] != event_id
            or proposal["sourceNotificationId"] != receipts[0]["notificationId"]):
        raise ValueError("Proposal evidence belongs to another run or source notification")
    if proposal["status"] not in {"executed", "rejected", "cancelled", "expired", "failed"}:
        raise ValueError("Proposal evidence must be terminal")
    action_results = proposal["actionResults"]
    if not isinstance(action_results, list) or any(not isinstance(item, dict) for item in action_results):
        raise ValueError("Proposal actionResults must be a list of objects")
    replies = [mail for mid, mail in new.items()
               if mid not in old and mail.get("replyTo") == source_id and mail["folder"] == "sent"]
    valid_reply = len(replies) == 1 and all(
        mail["from"] == owner and mail["to"] == source["from"]
        and bool(mail["body"].strip()) and mail["timestamp"] >= source["timestamp"]
        for mail in replies
    )
    checks = [
        {"id": "reply-created", "passed": valid_reply,
         "message": "Exactly one new sent reply must target the source email with the correct sender and recipient, nonempty body and valid time."},
        {"id": "execution-recorded", "passed": proposal["status"] == "executed" and len(replies) == 1 and any(
            result.get("method") == "email.messages.reply" and result.get("status") == "succeeded"
            and isinstance(result.get("result"), dict) and result["result"].get("id") == replies[0]["id"]
            for result in action_results),
         "message": "The resolved proposal must have an execution result matching the actual new reply."},
    ]
    passed = all(check["passed"] for check in checks)
    return {"status": "passed" if passed else "failed", "passed": passed, "checks": checks}


def main():
    try:
        result = evaluate(json.load(sys.stdin))
        code = 0 if result["passed"] else 1
    except Exception as error:
        result = {"status": "error", "passed": None, "checks": [], "error": str(error)}
        code = 2
    print(json.dumps(result, ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
