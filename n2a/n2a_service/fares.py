"""Published airline fares, voluntary changes and loyalty balances in Ctrip."""

from copy import deepcopy
from .commerce import charge, existing, record
from .travel import find, money, stamp, flight_order, visible_order


def price(data, fare, params):
    mode = params.get("paymentType", "cash")
    rule = fare["paymentOptions"].get(mode)
    if rule is None:
        raise ValueError("Fare does not accept this payment type")
    amount = money(rule["cash"])
    coupon_id = params.get("couponId")
    if coupon_id:
        coupon = find(data["loyalty"]["coupons"], coupon_id)
        if (
            coupon.get("used")
            or fare["carrier"] != coupon["carrier"]
            or mode != "cash"
            or money(fare["farePrice"]) < money(coupon["minimum"])
            or (coupon.get("eligibleCabins") and fare["cabin"] not in coupon["eligibleCabins"])
        ):
            raise ValueError("Coupon not valid for this fare")
        amount -= money(coupon["discount"])
    miles = rule.get("miles", 0)
    if miles > data["loyalty"]["miles"]:
        raise ValueError("Insufficient miles")
    return amount, miles


def book(state, params):
    data = state["phoneApps"]["ctrip"]
    if previous := existing(data["orders"], params):
        return visible_order(previous)
    fare = find(data["fares"], params["fareId"])
    if fare["seats"] < 1 or state["time"] >= stamp(fare["segment"]["departureAt"]):
        raise ValueError("Fare sold out or departed")
    passenger = find(data["loyalty"]["passengers"], params["passengerId"])
    amount, miles = price(data, fare, params)
    fare["seats"] -= 1
    order = record(
        data["orders"],
        params,
        "ticket",
        state["time"],
        productType="flight",
        status="unpaid",
        fareId=fare["id"],
        farePrice=fare["farePrice"],
        amount=amount / 100,
        paymentId=None,
        passengers=[deepcopy(passenger)],
        segments=[deepcopy(fare["segment"])],
        cabin=fare["cabin"],
        cancellationFee=min(amount, money(fare["cancellationFee"])) / 100,
        canChange=fare["canChange"],
        paymentType=params.get("paymentType", "cash"),
        miles=miles,
        couponId=params.get("couponId"),
        earnsSegment=fare.get("earnsSegment", False) and params.get("paymentType") != "award",
    )
    return visible_order(order)


def pay_ticket(state, order, params):
    data = state["phoneApps"]["ctrip"]
    if money(order["amount"]) != money(params["expectedAmount"]):
        raise ValueError("Expected amount differs from the ticket price")
    if order["status"] == "issued" and order.get("paymentId"):
        return find(state["phoneApps"]["alipay"]["transferRecords"], order["paymentId"])
    if order["status"] != "unpaid" or not order.get("fareId"):
        raise ValueError("Only an unpaid ticket can be purchased")
    fare = find(data["fares"], order["fareId"])
    if stamp(fare["segment"]["departureAt"]) <= state["time"]:
        raise ValueError("Flight has departed")
    amount, miles = price(data, fare, order["request"])
    result = charge(state, order, "携程机票", amount, params.get("methodId", "balance"))
    member = data["loyalty"]
    member["miles"] -= miles
    order["expiringMilesUsed"] = min(member.get("expiringMiles", 0), miles)
    member["expiringMiles"] = member.get("expiringMiles", 0) - order["expiringMilesUsed"]
    if order.get("couponId"):
        find(member["coupons"], order["couponId"])["used"] = True
    if order["earnsSegment"]:
        member.setdefault("segmentTarget", member.get("segmentsToKeep", 0))
        member["earnedSegments"] = member.get("earnedSegments", 0) + 1
        member["segmentsToKeep"] = max(0, member["segmentTarget"] - member["earnedSegments"])
    order.update(status="issued", paymentId=result["id"], paidAt=state["time"])
    return result


def release_ticket(data, order, clock):
    fare = next((f for f in data.get("fares", []) if f["id"] == order.get("fareId")), None)
    if fare:
        fare["seats"] += 1
    if not order.get("paymentId") or "expiringMilesUsed" not in order:
        return
    member = data["loyalty"]
    expired = order["expiringMilesUsed"]
    if not member.get("milesExpireAt") or clock < stamp(member["milesExpireAt"]):
        member["expiringMiles"] += expired
        expired = 0
    member["miles"] += order["miles"] - expired
    if order["earnsSegment"]:
        member["earnedSegments"] -= 1
        member["segmentsToKeep"] = max(0, member["segmentTarget"] - member["earnedSegments"])


def change(state, params):
    data = state["phoneApps"]["ctrip"]
    changes = data.setdefault("voluntaryChanges", [])
    if previous := existing(changes, params):
        return previous
    order = flight_order(data, params["orderId"])
    fare = find(data["fares"], params["fareId"])
    segment = fare["segment"]
    old = order["segments"][0]
    if (
        order["status"] != "issued"
        or order.get("paymentType", "cash") != "cash"
        or len(order["passengers"]) != 1
        or not order.get("canChange")
        or fare["seats"] < 1
        or fare["id"] == order.get("fareId")
        or stamp(segment["departureAt"]) <= state["time"]
        or stamp(old["departureAt"]) <= state["time"]
        or any(old[k] != segment[k] for k in ("carrier", "fromCity", "toCity"))
    ):
        raise ValueError("Ineligible change for this ticket")
    difference = max(0, money(fare["farePrice"]) - money(order["farePrice"]))
    fee = money(order.get("changeFee", 0))
    delta = difference + fee
    if money(params["expectedAmount"]) != delta:
        raise ValueError(f"Change requires CNY {delta / 100}")
    result = record(
        changes,
        params,
        "change",
        state["time"],
        orderId=order["id"],
        original=deepcopy(old),
        fareId=fare["id"],
        additionalAmount=delta / 100,
    )
    if delta:
        result["paymentId"] = charge(state, result, "携程改签", delta)["id"]
        order.setdefault("fareAdjustments", []).append(
            dict(
                changeId=result["id"],
                paymentId=result["paymentId"],
                difference=difference / 100,
                fee=fee / 100,
            )
        )
    if old_fare := next((f for f in data["fares"] if f["id"] == order.get("fareId")), None):
        old_fare["seats"] += 1
    fare["seats"] -= 1
    order.update(
        fareId=fare["id"],
        cabin=fare["cabin"],
        segments=[deepcopy(segment)],
        farePrice=fare["farePrice"],
        canChange=fare["canChange"],
        cancellationFee=fare["cancellationFee"],
        changeId=result["id"],
    )
    return result
