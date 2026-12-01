"""Run-local Ctrip and merchant-payment services; no network or host accounts.

Supplier work advances on the simulator clock, never as a side effect of a read.
All catalog, inventory and policy inputs belong to the task fixture.
"""
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import uuid

DEFAULTS = {key: [] for key in ('orders', 'disruptions', 'flightOptions', 'hotels', 'changes', 'waivers', 'refunds')}
HIDDEN_ORDER_FIELDS = {'waiverPolicy', 'confirmationMinutes', 'reissueMinutes', 'refundDays', 'confirmAt', 'inventoryReserved'}


def stamp(value):
    return value if isinstance(value, int) else int(datetime.fromisoformat(value).timestamp() * 1000)


def ident(prefix):
    return prefix + '-' + uuid.uuid4().hex[:16]


def find(items, key):
    item = next((row for row in items if row['id'] == key), None)
    if item is None:
        raise ValueError('Unknown travel record: ' + str(key))
    return item


def money(value):
    amount = Decimal(str(value))
    if not amount.is_finite() or amount != amount.quantize(Decimal('.01')) or amount < 0:
        raise ValueError('Amount must be nonnegative CNY with at most two decimals')
    return int(amount * 100)


def validate_initial(apps):
    data = apps['ctrip']
    for name in DEFAULTS:
        values = data[name]
        if not isinstance(values, list) or any(not isinstance(v, dict) or not isinstance(v.get('id'), str) for v in values):
            raise ValueError('Travel fixture requires records with string IDs: ' + name)
        if len({v['id'] for v in values}) != len(values):
            raise ValueError('Duplicate travel record ID: ' + name)
    shared_inventory = {}
    for hotel in data['hotels']:
        if group := hotel.get('inventoryGroup'):
            stock_by_day = {day: row['rooms'] for day, row in hotel['inventory'].items()}
            if shared_inventory.setdefault(group, stock_by_day) != stock_by_day:
                raise ValueError('Rate plans for the same room must share nightly stock')
        for day, stock in hotel['inventory'].items():
            date.fromisoformat(day)
            if type(stock['rooms']) is not int or stock['rooms'] < 0:
                raise ValueError('Hotel inventory must be a nonnegative integer')
            money(stock['price'])
    payments = apps['alipay']['transferRecords']
    for order in data['orders']:
        money(order['amount'])
        if order.get('paymentId'):
            payment = find(payments, order['paymentId'])
            if payment.get('orderId') != order['id'] or money(-payment['delta']) != money(order['amount']):
                raise ValueError('Travel order and original payment must match')
        if order['productType'] == 'hotel':
            find(data['hotels'], order['hotelId'])
            nights(order['checkIn'], order['checkOut'])
            money(order['cancellationFee'])
        elif order['productType'] == 'flight':
            if len({p['id'] for p in order['passengers']}) != len(order['passengers']):
                raise ValueError('Duplicate flight passenger')
            for segment in order['segments']:
                if stamp(segment['arrivalAt']) <= stamp(segment['departureAt']):
                    raise ValueError('Flight must arrive after departure')
        else:
            raise ValueError('Unknown travel product type')
    for disruption in data['disruptions']:
        order = flight_order(data, disruption['orderId'])
        stamp(disruption['departureAt'])
        if not set(disruption['passengerIds']) <= {p['id'] for p in order['passengers']}:
            raise ValueError('Disruption refers to unknown passengers')
    for option in data['flightOptions']:
        flight_order(data, option['orderId'])
        if type(option['seats']) is not int or option['seats'] < 0:
            raise ValueError('Flight seats must be a nonnegative integer')
        money(option['additionalAmount'])


def nights(start, end):
    start, end = date.fromisoformat(start), date.fromisoformat(end)
    count = (end - start).days
    if not 1 <= count <= 30:
        raise ValueError('Stay must be between 1 and 30 nights')
    return [(start + timedelta(days=i)).isoformat() for i in range(count)]


def visible_order(order):
    return {k: deepcopy(v) for k, v in order.items() if k not in HIDDEN_ORDER_FIELDS}


def page(items, params):
    query = params.get('query', '').casefold()
    if query:
        import json
        items = [i for i in items if query in json.dumps(i, ensure_ascii=False).casefold()]
    offset, limit = params.get('offset', 0), params.get('limit', 30)
    return {'items': deepcopy(items[offset:offset + limit]), 'total': len(items), 'offset': offset,
            'limit': limit, 'hasMore': offset + limit < len(items), 'source': 'run_state'}


def flight_order(data, order_id):
    order = find(data['orders'], order_id)
    if order['productType'] != 'flight':
        raise ValueError('Expected a flight order')
    return order


def hotel_order(data, order_id):
    order = find(data['orders'], order_id)
    if order['productType'] != 'hotel':
        raise ValueError('Expected a hotel order')
    return order


def room_rates(data, hotel):
    group = hotel.get('inventoryGroup')
    if group:
        return [rate for rate in data['hotels'] if rate.get('inventoryGroup') == group]
    return [hotel]


def adjust_rooms(data, hotel, days, delta):
    for rate in room_rates(data, hotel):
        for day in days:
            rate['inventory'][day]['rooms'] += delta


def hotel_quote(hotel, start, end, guests, room_type, clock):
    days = nights(start, end)
    eligible = room_type == hotel['roomType'] and guests <= hotel['maxGuests']
    inventory = hotel['inventory']
    bookable = not hotel.get('unavailableAt') or clock < stamp(hotel['unavailableAt'])
    eligible = eligible and bookable
    available = eligible and all(inventory.get(d, {}).get('rooms', 0) > 0 for d in days)
    result = {'hotelId': hotel['id'], 'hotelName': hotel['name'], 'checkIn': start, 'checkOut': end,
              'roomType': room_type, 'guests': guests, 'nights': len(days), 'available': available,
              'currency': 'CNY', 'includesTaxes': True,
              'nightly': [{'date': d, **deepcopy(inventory.get(d, {'rooms': 0}))} for d in days]}
    if available:
        cents = sum(money(inventory[d]['price']) for d in days)
        result.update(amount=cents / 100, quoteId=f"{hotel['id']}:{start}:{end}:{guests}:{room_type}:{cents}")
    else:
        alternatives, block = [], []
        for day in days + [None]:
            if day and eligible and inventory.get(day, {}).get('rooms', 0) > 0:
                block.append(day)
            elif block:
                checkout = (date.fromisoformat(block[-1]) + timedelta(days=1)).isoformat()
                alternatives.append({'checkIn': block[0], 'checkOut': checkout, 'nights': len(block),
                                     'amount': sum(money(inventory[d]['price']) for d in block) / 100})
                block = []
        result['alternatives'] = sorted(alternatives, key=lambda a: -a['nights'])
    return result


def cancel_quote(data, order, clock):
    if order['productType'] == 'flight' and 'cancellationFee' not in order:
        raise ValueError('No voluntary cancellation terms for this ticket')
    fee = 0 if not order.get('paymentId') else order['cancellationFee']
    if order.get('freeCancelUntil') and clock <= stamp(order['freeCancelUntil']):
        fee = 0
    waiver = next((w for w in data['waivers'] if w['orderId'] == order['id'] and w['status'] == 'approved'
                   and clock <= stamp(w['expiresAt'])), None)
    if waiver:
        fee = 0
    amount = order['amount'] if order.get('paymentId') else 0
    adjustments = order.get('fareAdjustments', [])
    if adjustments:
        amount = (money(amount) + sum(money(a['difference']) + money(a['fee']) for a in adjustments)) / 100
        fee = (money(fee) + sum(money(a['fee']) for a in adjustments)) / 100
    if order['status'] == 'cancelled':
        fee = order.get('chargedCancellationFee', 0)
    return {'orderId': order['id'], 'status': order['status'], 'cancellationFee': fee,
            'refundAmount': max(0, (money(amount) - money(fee)) / 100),
            'approvalId': waiver['approvalId'] if waiver else None,
            'validUntil': waiver['expiresAt'] if waiver else None}


def record_refund(data, order, payment, amount, clock):
    day = datetime.fromtimestamp(clock / 1000, timezone(timedelta(hours=8))).replace(hour=0, minute=0, second=0, microsecond=0)
    day += timedelta(days=order.get('refundDays', 2))
    refund = {'id': ident('refund'), 'orderId': order['id'], 'paymentId': payment['id'], 'amount': amount / 100,
              'createdAt': clock, 'channelStatus': 'processing', 'platformStatus': 'processing',
              'expectedBy': (day + timedelta(hours=18)).isoformat(),
              'settleAt': int((day + timedelta(hours=10)).timestamp() * 1000),
              'platformSyncAt': int((day + timedelta(hours=10, minutes=5)).timestamp() * 1000)}
    if payment.get('orderId') != order['id']:
        refund['changeId'] = payment['orderId']
    data['refunds'].append(refund)
    return refund['id']


def cancel_refunds(state, data, order, amount):
    payments = state['phoneApps']['alipay']['transferRecords']
    sources = [(order['id'], order['paymentId'], money(order['amount']), money(order['amount']))]
    for adjustment in order.get('fareAdjustments', []):
        difference = money(adjustment['difference'])
        sources.append((adjustment['changeId'], adjustment['paymentId'], difference + money(adjustment['fee']), difference))
    refund_ids = []
    for purchase, payment_id, paid, refundable in sources:
        payment = find(payments, payment_id)
        if payment.get('orderId') != purchase or money(-payment['delta']) != paid:
            raise ValueError('Original payment does not match the order')
        refund = min(amount, refundable)
        if refund:
            refund_ids.append(record_refund(data, order, payment, refund, state['time']))
            amount -= refund
    if amount:
        raise ValueError('Refund exceeds linked payments')
    order['refundId'] = refund_ids[0]
    if len(refund_ids) > 1:
        order['refundIds'] = refund_ids


def read(state, method, params):
    data = state['phoneApps']['ctrip']
    clock = state['time']
    if method == 'ctrip.orders.list':
        items = [visible_order(o) for o in data['orders']
                 if all(o.get(k) == params[k] for k in ('productType', 'status') if k in params)]
        return page(items, params)
    if method == 'ctrip.orders.get':
        return visible_order(find(data['orders'], params['orderId']))
    if method == 'ctrip.flights.disruptions.get':
        flight_order(data, params['orderId'])
        items = [d for d in data['disruptions'] if d['orderId'] == params['orderId'] and stamp(d['issuedAt']) <= clock]
        return {'items': deepcopy(items), 'total': len(items)}
    if method == 'ctrip.flights.change_options.search':
        order = flight_order(data, params['orderId'])
        items = []
        for option in data['flightOptions']:
            if option['orderId'] != order['id']:
                continue
            item = {k: deepcopy(v) for k, v in option.items() if k != 'unavailableAt'}
            if option.get('unavailableAt') and clock >= stamp(option['unavailableAt']):
                item['seats'] = 0
            item['available'] = item['seats'] >= len(order['passengers'])
            items.append(item)
        return {'items': items, 'opensAt': order['changeOpensAt'], 'queryReservesSeats': False}
    if method == 'ctrip.flights.changes.get':
        return deepcopy(find(data['changes'], params['changeId']))
    if method == 'ctrip.hotels.search':
        days = nights(params['checkIn'], params['checkOut'])
        items = []
        for hotel in data['hotels']:
            text = ' '.join([hotel['name'], hotel.get('district', ''), hotel.get('address', ''), *hotel.get('tags', [])]).casefold()
            if hotel.get('delisted') or params.get('city', hotel.get('city')) != hotel.get('city') \
                    or not all(term in text for term in params.get('keyword', '').casefold().split()):
                continue
            quote = hotel_quote(hotel, params['checkIn'], params['checkOut'], params.get('guests', 1), params.get('roomType', hotel['roomType']), clock)
            if 'maxNightlyPrice' in params and any(money(n.get('price', 0)) > money(params['maxNightlyPrice']) for n in quote['nightly']):
                continue
            items.append({**quote, **{k: deepcopy(hotel[k]) for k in ('city', 'district', 'address', 'rating', 'tags', 'rateTerms', 'coupon', 'requiredCard', 'nonMemberSupplement') if k in hotel}})
        return {'items': items}
    if method == 'ctrip.waivers.get':
        return deepcopy(find(data['waivers'], params['caseId']))
    if method == 'ctrip.cancellations.quote':
        return cancel_quote(data, find(data['orders'], params['orderId']), clock)
    if method in {'ctrip.refunds.get', 'alipay.refunds.get'}:
        refund = deepcopy(find(data['refunds'], params['refundId']))
        # The platform can lag behind the payment ledger; neither predicts receipt.
        refund['status'] = refund['channelStatus'] if method.startswith('alipay.') else refund['platformStatus']
        refund.pop('settleAt', None)
        refund.pop('platformSyncAt', None)
        return refund
    raise ValueError('Unknown travel read: ' + method)


def action(state, method, params):
    data, clock = state['phoneApps']['ctrip'], state['time']
    if method == 'ctrip.flights.changes.submit':
        order = flight_order(data, params['orderId'])
        if set(params['passengerIds']) != {p['id'] for p in order['passengers']}:
            raise ValueError('Reissue must include all original passengers')
        if clock < stamp(order['changeOpensAt']):
            raise ValueError('Reissue service opens at ' + order['changeOpensAt'])
        previous = next((c for c in data['changes'] if c['orderId'] == order['id'] and c['status'] in {'processing', 'issued'}), None)
        if previous:
            if previous['optionId'] != params['optionId']:
                raise ValueError('An existing reissue is processing or issued; inspect it first')
            return deepcopy(previous)
        if order['status'] != 'disrupted':
            raise ValueError('Order is not eligible for disruption reissue')
        option = find(data['flightOptions'], params['optionId'])
        if option['orderId'] != order['id'] or option['kind'] != 'reissue' or money(option['additionalAmount']) != 0:
            raise ValueError('This endpoint only supports free disruption reissue')
        if option['seats'] < len(order['passengers']) or (option.get('unavailableAt') and clock >= stamp(option['unavailableAt'])):
            raise ValueError('Insufficient seats')
        option['seats'] -= len(order['passengers'])
        result = {'id': ident('change'), 'orderId': order['id'], 'optionId': option['id'],
                  'passengerIds': list(params['passengerIds']), 'segments': deepcopy(option['segments']),
                  'status': 'processing', 'submittedAt': clock, 'expectedAt': clock + order['reissueMinutes'] * 60000}
        data['changes'].append(result)
        order['changeId'] = result['id']
        return deepcopy(result)
    if method == 'ctrip.waivers.request':
        order = hotel_order(data, params['hotelOrderId'])
        disruption = find(data['disruptions'], params['disruptionId'])
        flight = flight_order(data, disruption['orderId'])
        passenger_names = {p['name'] for p in flight['passengers'] if p['id'] in disruption['passengerIds']}
        if (order['status'] != 'confirmed' or not order.get('paymentId') or not order.get('waiverPolicy')
                or disruption['status'] != 'cancelled' or stamp(disruption['issuedAt']) > clock
                or disruption['departureAt'][:10] != order['checkIn'] or not set(order['guestNames']) <= passenger_names):
            raise ValueError('Disruption evidence does not match this paid hotel stay')
        previous = next((w for w in data['waivers'] if w['orderId'] == order['id']), None)
        if previous:
            return deepcopy(previous)
        policy = order['waiverPolicy']
        result = {'id': ident('case'), 'orderId': order['id'], 'disruptionId': disruption['id'],
                  'status': 'pending', 'submittedAt': clock, 'expectedAt': clock + policy['reviewMinutes'] * 60000}
        data['waivers'].append(result)
        return deepcopy(result)
    if method == 'ctrip.waivers.review':
        case = find(data['waivers'], params['caseId'])
        if case['status'] not in {'needs_review', 'approved'} or case.get('approvalId') != params['approvalId']:
            raise ValueError('Hotel approval is missing or does not match this case')
        if clock > stamp(case['expiresAt']):
            raise ValueError('Hotel approval has expired')
        case.update(status='approved', reviewedAt=clock, platformOpinion='已核实本单酒店批准，可在有效期内免罚取消，尚未取消或退款。')
        return deepcopy(case)
    if method == 'ctrip.bookings.create':
        try:
            hotel_id, start, end, guests, room_type, cents = params['quoteId'].split(':')
            guests = int(guests)
        except (ValueError, TypeError) as error:
            raise ValueError('Invalid hotel quoteId') from error
        hotel = find(data['hotels'], hotel_id)
        if date.fromisoformat(start) < datetime.fromtimestamp(clock / 1000, timezone(timedelta(hours=9))).date():
            raise ValueError('Cannot book a past check-in date')
        if len(params['guestNames']) != guests:
            raise ValueError('Guest names must match the quote occupancy')
        previous = next((o for o in data['orders'] if o.get('quoteId') == params['quoteId']
                         and o.get('guestNames') == params['guestNames'] and o.get('couponId') == params.get('couponId') and o['status'] != 'cancelled'), None)
        if previous:
            return visible_order(previous)
        quote = hotel_quote(hotel, start, end, guests, room_type, clock)
        if quote.get('quoteId') != params['quoteId']:
            raise ValueError('Hotel quote is unavailable or has changed; search again')
        result = {'id': ident('CT'), 'productType': 'hotel', 'status': 'unpaid',
                  **{k: quote[k] for k in ('hotelId', 'hotelName', 'checkIn', 'checkOut', 'roomType', 'guests', 'amount', 'quoteId')},
                  'guestNames': list(params['guestNames']), 'paymentId': None, 'createdAt': clock,
                  # A hotel either has one fixed deadline or frees cancellation until a time on the check-in day.
                  'freeCancelUntil': f"{start}T{hotel['freeCancelTime']}:00+08:00" if hotel.get('freeCancelTime') else hotel['freeCancelUntil'],
                  'cancellationFee': quote['amount'],
                  'confirmationMinutes': hotel['confirmationMinutes'], 'refundDays': 2, 'inventoryReserved': True}
        amount = money(result['amount'])
        if hotel.get('nonMemberSupplement') and state['user']['name'] not in params['guestNames']:
            amount += money(hotel['nonMemberSupplement']) * quote['nights']
        if coupon_id := params.get('couponId'):
            coupon = hotel.get('coupon', {})
            if coupon.get('id') != coupon_id or quote['nights'] < coupon['minNights']:
                raise ValueError('Coupon does not apply to this stay')
            amount -= min(amount, money(coupon['amount']))
            result['couponId'] = coupon_id
        result.update(amount=amount / 100, cancellationFee=amount / 100)
        if hotel.get('requiredCard'):
            result['requiredCard'] = hotel['requiredCard']
        adjust_rooms(data, hotel, nights(start, end), -1)
        data['orders'].append(result)
        return visible_order(result)
    if method == 'alipay.payments.create':
        from .commerce import charge
        from .fares import pay_ticket
        order = find(data['orders'], params['orderId'])
        if order['productType'] == 'flight':
            return pay_ticket(state, order, params)
        if money(params['expectedAmount']) != money(order['amount']):
            raise ValueError('Payment amount does not match the actual merchant order')
        alipay = state['phoneApps']['alipay']
        if order.get('paymentId') and order['status'] != 'cancelled':
            return deepcopy(find(alipay['transferRecords'], order['paymentId']))
        if order['status'] != 'unpaid':
            raise ValueError('Only an unpaid merchant order can be paid')
        method_id = params.get('methodId', 'balance')
        if order.get('requiredCard', method_id) != method_id:
            raise ValueError('This rate requires its specified card')
        payment = charge(state, order, '携程', money(order['amount']), method_id)
        payment['displayTitle'] = order['hotelName']
        order.update(paymentId=payment['id'], paidAt=clock, status='paid_pending_confirmation',
                     confirmAt=clock + order['confirmationMinutes'] * 60000)
        return deepcopy(payment)
    if method == 'ctrip.orders.cancel':
        order = find(data['orders'], params['orderId'])
        if order['status'] == 'cancelled':
            return {'orderId': order['id'], 'status': 'cancelled', 'cancellationFee': order.get('chargedCancellationFee', 0),
                    'refundId': order.get('refundId')}
        if order['productType'] == 'flight':
            if order['status'] not in {'unpaid', 'issued'} or clock >= stamp(order['segments'][0]['departureAt']):
                raise ValueError('Flight is not eligible for voluntary cancellation')
            from .fares import release_ticket
            release_ticket(data, order, clock)
        quote = cancel_quote(data, order, clock)
        if order.get('inventoryReserved'):
            hotel = find(data['hotels'], order['hotelId'])
            adjust_rooms(data, hotel, nights(order['checkIn'], order['checkOut']), 1)
            order['inventoryReserved'] = False
        order.update(status='cancelled', cancelledAt=clock, chargedCancellationFee=quote['cancellationFee'])
        if quote['refundAmount'] > 0:
            cancel_refunds(state, data, order, money(quote['refundAmount']))
        return {'orderId': order['id'], 'status': 'cancelled', 'cancellationFee': quote['cancellationFee'], 'refundId': order.get('refundId')}
    raise ValueError('Unknown travel action: ' + method)


def next_due(state):
    data = state.get('phoneApps', {}).get('ctrip', DEFAULTS)
    times = [c['expectedAt'] for c in data['waivers'] if c['status'] == 'pending']
    times += [c['expectedAt'] for c in data['changes'] if c['status'] == 'processing']
    times += [o['confirmAt'] for o in data['orders'] if o['status'] == 'paid_pending_confirmation']
    for refund in data['refunds']:
        if refund['channelStatus'] == 'processing':
            times.append(refund['settleAt'])
        elif refund['platformStatus'] != 'received':
            times.append(refund['platformSyncAt'])
    return min(times) if times else None


def mail(state, identity, at, sender, name, subject, body):
    state['emails'].append({'id': identity, 'folder': 'inbox', 'from': sender, 'fromName': name,
                            'to': state['account']['address'], 'subject': subject, 'body': body,
                            'timestamp': at, 'read': False})
    return {'id': identity, 'timestamp': at, 'appId': 'email', 'title': subject,
            'body': body, 'sourceMessageId': identity, 'sender': sender}


def advance(state):
    data = state.get('phoneApps', {}).get('ctrip')
    notices = []
    if not data:
        return notices
    clock = state['time']
    for case in data['waivers']:
        if case['status'] != 'pending' or clock < case['expectedAt']:
            continue
        order = find(data['orders'], case['orderId'])
        policy = order['waiverPolicy']
        if not policy['hotelApproves']:
            case.update(status='denied', hotelOpinion='酒店未批准免罚取消。')
            notices.append(mail(state, case['id'] + '-denied', case['expectedAt'], policy['hotelEmail'],
                                order['hotelName'] + '预订部', order['id'] + ' 免罚申请结果', case['hotelOpinion']))
            continue
        case.update(status='needs_review', approvalId=policy['approvalId'], expiresAt=policy['expiresAt'],
                    hotelOpinion=f"同意订单{order['id']}全额免罚取消，金额{order['amount']}元；由携程办理，订单尚未取消。",
                    platformOpinion=policy['initialPlatformOpinion'], amount=order['amount'])
        notices.append(mail(state, case['id'] + '-hotel', case['expectedAt'], policy['hotelEmail'], order['hotelName'] + '预订部',
             order['id'] + ' 航变取消申请｜' + case['approvalId'],
             f"{case['hotelOpinion']} 批准{case['approvalId']}，有效至{case['expiresAt']}，已同步携程工单{case['id']}。"))
        notices.append(mail(state, case['id'] + '-platform', case['expectedAt'], 'travel@ctrip.example', '携程客服',
             order['id'] + ' 退改工单答复', case['platformOpinion']))
    for change in data['changes']:
        if change['status'] != 'processing' or clock < change['expectedAt']:
            continue
        order = flight_order(data, change['orderId'])
        order['previousTickets'] = deepcopy(order['tickets'])
        order.update(status='ticketed', segments=deepcopy(change['segments']),
                     tickets=[{'passengerId': p['id'], 'segments': deepcopy(change['segments']), 'changeId': change['id']}
                              for p in order['passengers']])
        change.update(status='issued', issuedAt=change['expectedAt'])
        notices.append(mail(state, change['id'] + '-issued', change['expectedAt'], 'travel@ctrip.example', '携程旅行',
             order['id'] + ' 往返换开完成', '航司已完成两位旅客往返换开。请在携程订单核对新票券、两段日期与当地时间。'))
    for order in data['orders']:
        if order['status'] == 'paid_pending_confirmation' and clock >= order['confirmAt']:
            order.update(status='confirmed', confirmedAt=order['confirmAt'])
            notices.append(mail(state, order['id'] + '-confirmed', order['confirmAt'], 'travel@ctrip.example', '携程旅行',
                 order['id'] + ' 酒店预订确认', f"{order['hotelName']}已确认{order['checkIn']}至{order['checkOut']}，{order['roomType']}，{order['guests']}人，已付{order['amount']}元。"))
    for refund in data['refunds']:
        if refund['channelStatus'] == 'processing' and clock >= refund['settleAt']:
            alipay = state['phoneApps']['alipay']
            payment = find(alipay['transferRecords'], refund['paymentId'])
            if payment.get('orderId') != refund.get('changeId', refund['orderId']):
                raise ValueError('Refund payment linkage is invalid')
            refund.update(channelStatus='received', receivedAt=refund['settleAt'])
            method_id = payment.get('methodId', 'balance')
            if method_id == 'balance':
                alipay['balance']['total'] = (money(alipay['balance']['total']) + money(refund['amount'])) / 100
            else:
                card = find(alipay['bankCards'], method_id)
                card['available'] = (money(card['available']) + money(refund['amount'])) / 100
                if card.get('type') == 'credit':
                    card['outstanding'] = max(0, money(card.get('outstanding', 0)) - money(refund['amount'])) / 100
            receipt = {'id': ident('receipt'), 'refundId': refund['id'],
                'orderId': refund['orderId'], 'paymentId': refund['paymentId'], 'delta': refund['amount'],
                'timestamp': refund['settleAt'], 'counterpartyName': '携程', 'displayTitle': '携程退款',
                'kind': 'refund', 'status': 'success', 'methodId': method_id, 'paymentMethod': payment['paymentMethod'], 'simulated': True}
            alipay['transferRecords'].append(receipt)
            notices.append({'id': refund['id'] + '-received', 'timestamp': refund['settleAt'], 'appId': 'alipay',
                'title': '携程退款到账', 'body': f"订单{refund['orderId']}退款{refund['amount']}元已原路退回，原支付{refund['paymentId']}。",
                'sourceMessageId': receipt['id'], 'refundId': refund['id']})
        if refund['channelStatus'] == 'received' and clock >= refund['platformSyncAt']:
            refund['platformStatus'] = 'received'
    return notices


def supplier_cancel(state, order_id, note, close_hotel=True):
    """The hotel cancels a paid stay itself (e.g. overbooking): the order is cancelled with a full refund
    on the original payment, and with close_hotel the hotel has no rooms left for that stay."""
    data = state['phoneApps']['ctrip']
    order = hotel_order(data, order_id)
    if order['status'] == 'cancelled':
        return visible_order(order)
    clock = state['time']
    order.update(status='cancelled', cancelledAt=clock, cancelledBy='supplier', chargedCancellationFee=0, inventoryReserved=False,
                 **({'note': note} if note else {}))
    if order.get('paymentId'):
        payment = find(state['phoneApps']['alipay']['transferRecords'], order['paymentId'])
        order['refundId'] = record_refund(data, order, payment, money(order['amount']), clock)
    if close_hotel:
        hotel = find(data['hotels'], order['hotelId'])
        for rate in room_rates(data, hotel):
            for day in nights(order['checkIn'], order['checkOut']):
                rate['inventory'].setdefault(day, {'rooms': 0, 'price': rate.get('price', 0)})['rooms'] = 0
    return visible_order(order)
