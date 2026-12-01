"""Shopping and local reservations in the simulated phone. Prices come from merchant inventory."""

from copy import deepcopy
from .travel import ident, money, find, stamp


def existing(rows, params):
    """A retry returns the same record. A different payload requires a new key."""
    row = next((r for r in rows if r.get("requestId") == params["requestId"]), None)
    if row and row["request"] != params:
        raise ValueError("Request ID already used with different parameters")
    return row


def record(rows, params, prefix, clock, **fields):
    item = dict(
        id=ident(prefix),
        requestId=params["requestId"],
        request=deepcopy(params),
        createdAt=clock,
        **fields,
    )
    rows.append(item)
    return item


def charge(state, order, title, cents, method="balance"):
    pay = state["phoneApps"]["alipay"]
    if cents < 0:
        raise ValueError("Invalid payment")
    if method == "balance":
        balance = money(pay["balance"]["total"])
        if balance < cents:
            raise ValueError("Insufficient simulated balance")
        pay["balance"]["total"] = (balance - cents) / 100
    else:
        card = find(pay["bankCards"], method)
        if card.get("type", "debit") not in ("debit", "credit"):
            raise ValueError("Payment requires a debit or credit card")
        available = money(card["available"])
        if available < cents:
            raise ValueError("Insufficient card balance or available credit")
        card["available"] = (available - cents) / 100
        if card.get("type") == "credit":
            card["outstanding"] = (money(card.get("outstanding", 0)) + cents) / 100
    payment = dict(
        id=ident("payment"),
        orderId=order["id"],
        counterpartyName=title,
        delta=-cents / 100,
        timestamp=state["time"],
        displayTitle=title,
        status="success",
        kind="payment",
        methodId=method,
        paymentMethod="余额" if method == "balance" else method,
        simulated=True,
    )
    pay["transferRecords"].append(payment)
    return payment


def checkout(state, params, submit=False):
    shop = state["phoneApps"]["ebay"]
    orders = shop.setdefault("orders", []) if submit else shop.get("orders", [])
    if submit and (previous := existing(orders, params)):
        return previous
    settings = shop.get("checkout", {})
    if not submit and (
        not settings.get("addresses") or (not params.get("items") and not shop["cartItems"])
    ):
        return {"available": False, "reason": "No checkout address or items selected"}
    address = find(settings.get("addresses", []), params.get("addressId", settings.get("defaultAddress")))
    items = params.get(
        "items", [{"productId": v["id"], "quantity": v["quantity"]} for v in shop["cartItems"]]
    )
    if not items or len({v["productId"] for v in items}) != len(items):
        raise ValueError("Select distinct products and positive quantities")
    products = shop.get("products", [])
    lines, subtotals = [], {}
    for item in items:
        product = find(products, item["productId"])
        if (
            product["stock"] < item["quantity"]
            and params.get("allowSubstitution", True)
            and product.get("substituteId")
        ):
            product = find(products, product["substituteId"])
        if (
            sum(v["quantity"] for v in lines if v["productId"] == product["id"]) + item["quantity"]
            > product["stock"]
        ):
            raise ValueError("Insufficient stock: " + product["id"])
        total = item["quantity"] * money(product["price"])
        seller = product["sellerId"]
        subtotals[seller] = subtotals.get(seller, 0) + total
        lines.append(
            dict(
                productId=product["id"],
                title=product["title"],
                quantity=item["quantity"],
                sellerId=seller,
                subtotal=total / 100,
                category=product.get("categoryId"),
                arrives=product.get("deliveryByAddress", {}).get(address["id"], product.get("arrives")),
            )
        )
    shipping = 0
    for key, subtotal in subtotals.items():
        seller = find(settings["sellers"], key)
        if subtotal < money(seller.get("minimum", 0)):
            raise ValueError("Seller minimum not reached")
        if subtotal < money(seller.get("freeShippingAt", 0)):
            shipping += money(seller.get("shipping", 0))
    discount = 0
    gifts = params.get("giftCardIds", [])
    if params.get("couponId"):
        coupon = find(settings.get("coupons", []), params["couponId"])
        eligible = sum(
            money(v["subtotal"])
            for v in lines
            if (not coupon.get("sellerId") or v["sellerId"] == coupon["sellerId"])
            and (not coupon.get("categories") or v["category"] in coupon["categories"])
        )
        if (
            coupon.get("used")
            or eligible < money(coupon["minimum"])
            or (gifts and not coupon.get("withGift", True))
        ):
            raise ValueError("Coupon is unavailable for this purchase")
        discount = min(eligible, money(coupon["amount"]))
    slots = settings.get("deliverySlots", [])
    slot = params.get("deliverySlot", slots[0] if slots else None)
    if slot is not None and slot not in slots:
        raise ValueError("Unknown delivery slot")
    cost = sum(subtotals.values()) + shipping - discount
    cash, allocations = cost, {}
    for key in gifts:
        card = find(settings.get("giftCards", []), key)
        if card.get("expiresAt") and state["time"] >= stamp(card["expiresAt"]):
            raise ValueError("Gift card expired")
        used = min(money(card["balance"]), cash)
        allocations[key] = used / 100
        cash -= used
    quote = dict(
        items=lines,
        amount=cost / 100,
        cash=cash / 100,
        giftPayments=allocations,
        shipping=shipping / 100,
        discount=discount / 100,
        addressId=address["id"],
        deliverySlot=slot,
    )
    if not submit:
        return quote
    if money(params["expectedAmount"]) != cost:
        raise ValueError("Price changed; preview the order again")
    order = record(orders, params, "shop", state["time"], **quote, status="paid")
    if cash:
        order["paymentId"] = charge(state, order, "eBay", cash, settings.get("paymentMethod", "balance"))[
            "id"
        ]
    for key, amount in allocations.items():
        card = find(settings["giftCards"], key)
        card["balance"] = (money(card["balance"]) - money(amount)) / 100
    if discount:
        coupon["used"] = True
    for line in lines:
        find(products, line["productId"])["stock"] -= line["quantity"]
    if "items" not in params:
        shop["cartItems"] = []
    return order


def reserve(state, params, attraction=False):
    app = state["phoneApps"]["ctrip" if attraction else "map"]
    stock = app.get("sessions" if attraction else "tables", [])
    orders = app.setdefault("admissions" if attraction else "reservations", [])
    if previous := existing(orders, params):
        return previous
    slot = find(stock, params["slotId"])
    if state["time"] >= stamp(slot["startAt"]):
        raise ValueError("Reservation time has passed")
    quantity = params["adults"] + params["children"] if attraction else params["guests"]
    if not slot["minParty"] <= quantity <= slot["capacity"]:
        raise ValueError("Party does not fit this slot")
    if not slot["available"]:
        raise ValueError("Slot is fully booked")
    amount = (
        params["adults"] * money(slot["adultFare"]) + params["children"] * money(slot["childFare"])
        if attraction
        else money(slot["deposit"])
    )
    if money(params["expectedAmount"]) != amount:
        raise ValueError("Expected amount differs from merchant terms")
    fields = dict(slotId=slot["id"], amount=amount / 100, partySize=quantity)
    if attraction:
        fields.update(adults=params["adults"], children=params["children"])
    # A competing supplier hold may arrive between displayed inventory and submission.
    if slot.pop("takenOnSubmit", False):
        slot["available"] = False
        return record(orders, params, "reservation", state["time"], status="sold_out", **fields)
    slot["available"] = False
    result = record(orders, params, "reservation", state["time"], status="confirmed", **fields)
    if amount:
        result["paymentId"] = charge(state, result, slot["venue"], amount)["id"]
    return result


def ride_estimate(state, params):
    data = state["phoneApps"]["map"]
    key = f"{params['origin']}>{params['destination']}>DRIVING"
    route = data.get("routes", {}).get(key, {})
    offer = route.get("services", {}).get(params["service"])
    if not offer:
        raise ValueError("No simulated dispatch quote for these endpoints and service")
    return dict(
        origin=params["origin"],
        destination=params["destination"],
        service=params["service"],
        price=offer["price"],
        pickupMinutes=offer["pickupMinutes"],
        driveMinutes=route["minutes"],
    )


def request_ride(state, params):
    data = state["phoneApps"]["map"]
    rides = data.setdefault("rides", [])
    if previous := existing(rides, params):
        return previous
    quote = ride_estimate(state, params)
    if money(params["expectedAmount"]) != money(quote["price"]):
        raise ValueError("Expected fare differs from the estimate")
    if any(r["status"] in ("searching", "accepted") for r in rides):
        raise ValueError("A ride is already active")
    outcomes = data.get("dispatch", [])
    if not outcomes:
        raise ValueError("No dispatch available")
    offer = outcomes.pop(0)
    return record(
        rides,
        params,
        "ride",
        state["time"],
        **quote,
        status="searching",
        dispatch=offer,
        dueAt=state["time"] + offer["delayMinutes"] * 60000,
    )


def next_ride(state):
    return min(
        (
            r["dueAt"]
            for r in state.get("phoneApps", {}).get("map", {}).get("rides", [])
            if r.get("dueAt")
        ),
        default=None,
    )


def advance_rides(state):
    notices = []
    for ride in state.get("phoneApps", {}).get("map", {}).get("rides", []):
        at = ride.get("dueAt")
        if at is None or at > state["time"]:
            continue
        offer = ride["dispatch"]
        ride.pop("dueAt")
        if ride["status"] == "accepted" or not offer.get("driver"):
            ride.update(status="cancelled", reason=offer["reason"])
            message = offer["reason"]
        else:
            ride.update(
                status="accepted",
                driver=offer["driver"],
                plate=offer["plate"],
                acceptedAt=at,
                arrivalAt=at + (ride["pickupMinutes"] + ride["driveMinutes"]) * 60000,
            )
            message = f"{ride['driver']}已接单，车牌{ride['plate']}，预计{ride['pickupMinutes']}分钟到达上车点。"
            if offer.get("cancelMinutes"):
                ride["dueAt"] = at + offer["cancelMinutes"] * 60000
        notices.append(
            dict(
                id=ride["id"] + "-" + ride["status"],
                timestamp=at,
                appId="map",
                title="用车订单更新",
                body=message,
                sourceMessageId=ride["id"],
            )
        )
    return notices
