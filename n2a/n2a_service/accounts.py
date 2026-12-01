"""Simulated bank movements, debit agreements and expense claims."""

from copy import deepcopy
from .commerce import existing, record
from .travel import find, money, stamp


def move(state, params):
    data = state["phoneApps"]["alipay"]
    records = data.setdefault("movements", [])
    if previous := existing(records, params):
        return previous
    cards = data.get("bankCards", [])
    source, dest = find(cards, params["fromId"]), find(cards, params["toId"])
    kind = params["kind"]
    allowed = {
        "fast": ("wealth", "debit"),
        "standard": ("wealth", "debit"),
        "transfer": ("debit", "debit"),
        "repay": ("debit", "credit"),
    }
    if (source["type"], dest["type"]) != allowed[kind] or source is dest:
        raise ValueError("Invalid source or destination for this operation")
    amount = money(params["amount"])
    if not 0 < amount <= money(source["available"]):
        raise ValueError("Insufficient available funds")
    if source.get("settlementCard") and dest["id"] != source["settlementCard"]:
        raise ValueError("Redemption must go to the linked settlement card")
    if kind == "fast" and source.get("dailyLimit") is not None:
        from .phone import time_text

        today = time_text(state["time"])[:10]
        used = sum(
            money(r["amount"])
            for r in records
            if r["kind"] == "fast"
            and r["fromId"] == source["id"]
            and time_text(r["createdAt"])[:10] == today
        )
        if amount + used > money(source["dailyLimit"]):
            raise ValueError("Daily fast redemption limit exceeded")
    if kind == "repay" and amount > money(dest["outstanding"]):
        raise ValueError("Amount exceeds the outstanding bill")
    due = stamp(source["standardArrivalAt"]) if kind == "standard" else state["time"]
    settled = due <= state["time"]
    result = record(
        records,
        params,
        "movement",
        state["time"],
        kind=kind,
        amount=amount / 100,
        fromId=source["id"],
        toId=dest["id"],
        arrivesAt=due,
        status="settled" if settled else "pending",
    )
    source["available"] = (money(source["available"]) - amount) / 100
    if settled:
        dest["available"] = (money(dest["available"]) + amount) / 100
    if kind == "repay":
        dest["outstanding"] = (money(dest["outstanding"]) - amount) / 100
    data["transferRecords"].append(
        dict(
            id=result["id"],
            timestamp=state["time"],
            kind=kind,
            displayTitle=f"{source['id']} → {dest['id']}",
            counterpartyName=dest["id"],
            methodId=source["id"],
            delta=-amount / 100,
            status=result["status"],
            simulated=True,
        )
    )
    return result


def next_settlement(state):
    return min(
        (
            r["arrivesAt"]
            for r in state.get("phoneApps", {}).get("alipay", {}).get("movements", [])
            if r["status"] == "pending"
        ),
        default=None,
    )


def settle(state):
    data = state.get("phoneApps", {}).get("alipay", {})
    for row in data.get("movements", []):
        if row["status"] == "pending" and row["arrivesAt"] <= state["time"]:
            target = find(data["bankCards"], row["toId"])
            target["available"] = (money(target["available"]) + money(row["amount"])) / 100
            row["status"] = "settled"
            find(data["transferRecords"], row["id"])["status"] = "settled"


def change_agreement(state, params):
    agreement = find(state["phoneApps"]["alipay"].get("agreements", []), params["id"])
    if agreement.get("planId") == params["planId"]:
        return deepcopy(agreement)
    if agreement["status"] != "active":
        raise ValueError("Agreement is inactive")
    plan = find(agreement["plans"], params["planId"])
    agreement.update(
        planId=plan["id"],
        monthlyFee=plan["price"],
        status="cancelled" if plan.get("cancel") else "active",
        updatedAt=state["time"],
    )
    return deepcopy(agreement)


def invoice(state, params):
    app = state["phoneApps"]["feishu"]
    receipt = find(app.get("receipts", []), params["receiptId"])
    if receipt["type"] == "flight" and params["kind"] != "itinerary":
        raise ValueError("Flights require an itinerary receipt")
    if receipt["type"] != "flight" and params["kind"] != "invoice":
        raise ValueError("This receipt requires a merchant invoice")
    if receipt.get("invoice") and receipt["invoice"]["title"] != params["title"]:
        raise ValueError("An invoice with a different title was already issued")
    receipt["invoice"] = dict(kind=params["kind"], title=params["title"])
    return deepcopy(receipt)


def draft(state, params):
    app = state["phoneApps"]["feishu"]
    claims = app.setdefault("claims", [])
    if previous := existing(claims, params):
        return previous
    seen = {i["receiptId"] for claim in claims for i in claim["lines"]}
    total = 0
    for line in params["lines"]:
        receipt = find(app.get("receipts", []), line["receiptId"])
        amount = money(line["amount"])
        if (
            not receipt.get("invoice")
            or not 0 < amount <= money(receipt["amount"])
            or receipt["id"] in seen
        ):
            raise ValueError("Invoice missing, duplicate claim or invalid amount")
        seen.add(receipt["id"])
        total += amount
    return record(
        claims,
        params,
        "claim",
        state["time"],
        lines=deepcopy(params["lines"]),
        amount=total / 100,
        status="draft",
    )


def submit_claim(state, params):
    claim = find(state["phoneApps"]["feishu"].get("claims", []), params["id"])
    if money(params["expectedAmount"]) != money(claim["amount"]):
        raise ValueError("Total differs from the draft")
    if claim["status"] == "draft":
        claim.update(status="submitted", submittedAt=state["time"])
    return claim
