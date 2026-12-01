"""Validated, run-local App implementations; never access host accounts or devices."""
from __future__ import annotations

import ast
from copy import deepcopy
from datetime import datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation
from functools import lru_cache
import json
import math
import operator
from pathlib import Path, PurePosixPath
import re
from urllib.parse import urlparse
import uuid

from .phone_catalog import APPS, API_ONLY_APPS, METHODS, READ_PARAMS, ACTION_PARAMS, RESOURCES
from . import travel, accounts, commerce, fares

DATA = Path(__file__).with_name('phone_data')


@lru_cache(maxsize=24)
def asset(name):
    path = DATA / (name + '.json')
    if not path.is_file() and (DATA.parents[1] / 'scripts/dev/build_phone_api_assets.py').is_file():
        from scripts.dev.build_phone_api_assets import build
        build()
    if not path.is_file():
        raise ValueError(f'Phone catalog {name} is unavailable; run scripts/dev/build_phone_api_assets.py before exporting')
    return json.loads(path.read_text())


def validate(value, schema):
    from jsonschema import Draft202012Validator, FormatChecker
    try:
        Draft202012Validator(schema, format_checker=FormatChecker()).validate(value)
    except Exception as error:
        raise ValueError('Invalid phone API parameters: ' + str(error).split('\n')[0]) from error


def new_id(prefix):
    return prefix + '-' + uuid.uuid4().hex


def at(value):
    stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if stamp.tzinfo is None:
        raise ValueError('Time requires an explicit timezone')
    return int(stamp.timestamp() * 1000)


def time_text(clock):
    return datetime.fromtimestamp(clock / 1000, timezone(timedelta(hours=8))).isoformat()


def deep_merge(base, patch):
    result = deepcopy(base)
    for key, value in patch.items():
        result[key] = deep_merge(result[key], value) if isinstance(value, dict) and isinstance(result.get(key), dict) else deepcopy(value)
    return result


def get_path(data, path, default=None):
    for key in path.split('.') if path else []:
        if not isinstance(data, dict) or key not in data:
            return default
        data = data[key]
    return data


def set_path(data, path, value):
    parts = path.split('.')
    for part in parts[:-1]:
        data = data.setdefault(part, {})
    data[parts[-1]] = value


def rows(value, key='id'):
    if isinstance(value, dict):
        return [{key: k, **v} for k, v in value.items() if isinstance(v, dict)]
    return list(value or [])


def lookup(items, value, key='id'):
    item = next((v for v in items if str(v.get(key)) == str(value)), None)
    if item is None:
        raise ValueError(f'Unknown {key}: {value}')
    return item


def page(items, params, source='run_state'):
    query = params.get('query', '').casefold()
    if query:
        items = [v for v in items if query in json.dumps(v, ensure_ascii=False).casefold()]
    offset, limit = params.get('offset', 0), params.get('limit', 30)
    return {'items': deepcopy(items[offset:offset + limit]), 'total': len(items), 'offset': offset,
            'limit': limit, 'hasMore': offset + limit < len(items), 'source': source}


def materialize_times(value, clock, key=''):
    if isinstance(value, dict):
        return {k: materialize_times(v, clock, k) for k, v in value.items()}
    if isinstance(value, list):
        return [materialize_times(v, clock, key) for v in value]
    if isinstance(value, str) and key in {'timestamp', 'createdAt', 'updatedAt', 'startTime', 'endTime', 'lastReadAt', 'lastTimestamp', 'lastReadAt', 'date'}:
        if re.fullmatch(r'[+-](?:\d+[dhms])+', value):
            total = sum(int(n) * {'d': 86400000, 'h': 3600000, 'm': 60000, 's': 1000}[unit]
                        for n, unit in re.findall(r'(\d+)([dhms])', value))
            return clock + (total if value.startswith('+') else -total)
        if 'T' in value or (' ' in value and re.match(r'\d{4}-\d\d-\d\d ', value)):
            try:
                parsed = datetime.fromisoformat(value)
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone(timedelta(hours=8)))
                return int(parsed.timestamp() * 1000)
            except ValueError:
                pass
    return value


def initial_apps(overrides, clock):
    defaults = deepcopy(asset('defaults'))
    for app, value in overrides.items():
        if app in APPS and app not in {'wechat', 'email', 'calendar'}:
            target = defaults.setdefault(app, {})
            for key, item in value.items():
                if app == 'file_manager' and key == 'appendNodes':
                    continue
                target[key] = deep_merge(target.get(key, {}), item) if key in {'settings', 'user', 'userInfo', 'preferences'} and isinstance(item, dict) else deepcopy(item)
    additions = deepcopy(overrides.get('file_manager', {}).get('appendNodes', []))
    existing_paths = {n['path'] for n in defaults['file_manager']['nodes']}
    if any(n.get('path') in existing_paths for n in additions):
        raise ValueError('appendNodes cannot overwrite an existing virtual file path')
    defaults['file_manager']['nodes'].extend(additions)
    defaults = materialize_times(defaults, clock)
    # Catalog overlays stay small; large read-only data lives once in the image.
    for resource, spec in RESOURCES.items():
        if spec['app'] not in defaults:
            continue
        value = get_path(defaults[spec['app']], spec['path'])
        if value is not None:
            values = [str(v[spec['key']]) for v in rows(value, spec['key']) if spec['key'] in v]
            if len(values) != len(set(values)):
                raise ValueError(f'Duplicate IDs in {resource}')
    # Validate editable fixture fields without forbidding App-owned display metadata.
    for resource, spec in RESOURCES.items():
        if not spec['fields']:
            continue
        for item in rows(get_path(defaults.get(spec['app'], {}), spec['path']), spec['key']):
            editable = {k: v for k, v in item.items() if k in spec['fields']}
            if editable:
                validate(editable, {'type': 'object', 'properties': spec['fields'], 'additionalProperties': False})
    for alarm in defaults['clock']['alarms']:
        validate({k: v for k, v in alarm.items() if k != 'id'}, ACTION_PARAMS['clock.alarms.create'])
    for app in defaults:
        validate_links(defaults, app)
    travel.validate_initial(defaults)
    return defaults


def validate_links(apps, app):
    data = apps[app]
    if app == 'notes':
        folders = {v['id'] for v in data.get('folders', [])}
        if 'unfiled' not in folders:
            raise ValueError('Notes requires the unfiled system folder')
        if any(v.get('folderId', 'unfiled') not in folders for v in data.get('notes', [])):
            raise ValueError('Note references an unknown folder')
    if app == 'sms':
        ids = {v['id'] for v in data.get('conversations', [])}
        if set(data.get('messagesByConversationId', {})) - ids:
            raise ValueError('SMS history references an unknown conversation')
    if app == 'browser':
        if not data.get('tabs') or data.get('activeTabId') not in {v['id'] for v in data['tabs']}:
            raise ValueError('Browser requires an existing active tab')
    if app == 'file_manager':
        nodes = data.get('nodes', [])
        paths = [safe_path(n.get('path', '')) for n in nodes]
        if len(paths) != len(set(paths)) or '/sdcard' not in paths:
            raise ValueError('Virtual filesystem needs unique paths and /sdcard')
        for node in nodes:
            if node['path'] != '/sdcard':
                parent = lookup(nodes, str(PurePosixPath(node['path']).parent), 'path')
                if parent.get('type') != 'directory':
                    raise ValueError('Virtual file parent must be a directory')


def apps_for(state):
    # Older frozen runs stay readable; new runs always persist phoneApps.
    return state.get('phoneApps', {})


def app_for(state, app):
    data = apps_for(state).get(app)
    if data is None:
        raise ValueError(f'{app} data is unavailable in this older run; create a new run with the full phone catalog')
    return data


def collection(state, prefix):
    spec = RESOURCES[prefix]
    data = app_for(state, spec['app'])
    merged = {str(v[spec['key']]): v for v in rows(asset(spec['asset']), spec['key'])} if spec['asset'] else {}
    for item in rows(get_path(data, spec['path']), spec['key']):
        merged[str(item[spec['key']])] = item
    deleted = list(data.get('_deleted', {}).get(prefix, []))
    overlay = get_path(data, spec['path'])
    if isinstance(overlay, dict): deleted += [k for k, v in overlay.items() if v is None]
    hidden = {'map.rides': {'dispatch', 'dueAt'}, 'ctrip.sessions': {'takenOnSubmit'}}.get(prefix, set())
    return [{k: v for k, v in item.items() if k not in hidden} if hidden else item
            for key, item in merged.items() if key not in deleted]


def item_for(state, prefix, identity):
    spec = RESOURCES[prefix]
    return lookup(collection(state, prefix), identity, spec['key'])


def store_item(data, spec, item, delete=False):
    value = get_path(data, spec['path'], {} if spec['dictionary'] else [])
    if spec['dictionary']:
        value = deepcopy(value)
        if delete:
            value[str(item[spec['key']])] = None
        else:
            value[str(item[spec['key']])] = item
    else:
        value = [v for v in value if str(v[spec['key']]) != str(item[spec['key']])]
        if not delete:
            value.append(item)
    set_path(data, spec['path'], value)


def owner(data, app):
    user = data.get('user', {})
    return str(user.get('username') if app == 'reddit' else user.get('id', user.get('uid', 'owner')))


def read(state, method, params):
    if method not in READ_PARAMS:
        raise ValueError('Unknown read API')
    validate(params, READ_PARAMS[method])
    handler = METHODS[method]['handler']
    if method == 'ebay.checkout.preview':
        return commerce.checkout(state, params)
    if method == 'map.rides.estimate':
        return commerce.ride_estimate(state, params)
    if handler == method and (method.startswith('ctrip.') or method == 'alipay.refunds.get'):
        return travel.read(state, method, params)
    if method == 'contacts.calls.active':
        return [{**{k: deepcopy(v) for k, v in c.items() if k not in {'messages', 'media', 'operations','commands','listenCursor'}},
                 'messages': [{k: v for k, v in m.items() if k != 'audio'} for m in c['messages']]}
                for c in state.get('telephony', {}).get('calls', [])]
    if handler == method and method.startswith('feishu.'):
        return feishu_read(state, method, params)
    spec = METHODS[method]
    handler = spec['handler']
    if handler.startswith('resource.'):
        if handler == 'resource.get':
            return deepcopy(item_for(state, spec['resource'], params['id']))
        resource = RESOURCES[spec['resource']]
        items = collection(state, spec['resource'])
        for key, value in params.items():
            if key in {'query', 'offset', 'limit'}:
                continue
            if key == 'trashed': items = [v for v in items if (v.get('trashedAt') is not None) == value]
            elif key == 'minPrice': items = [v for v in items if v.get('price', 0) >= value]
            elif key == 'maxPrice': items = [v for v in items if v.get('price', math.inf) <= value]
            else: items = [v for v in items if v.get(key, False if type(value) is bool else None) == value]
        if spec['resource'] == 'notes.notes' and 'trashed' not in params:
            items = [v for v in items if v.get('trashedAt') is None]
        return page(items, params, 'bundled_snapshot_and_run_state' if resource['asset'] else 'run_state')
    if handler == 'singleton.get':
        return deepcopy(get_path(app_for(state, spec['app']), spec['path']))
    if method == 'phone.apps.list':
        from .api_catalog import catalog
        all_methods = [entry['method'] for entry in catalog('direct')]
        return [{'id': app, 'name': label, 'available': app in apps_for(state) or app in {'wechat', 'email', 'calendar'},
                 'apiOnly': app in API_ONLY_APPS,
                 'groups': sorted({m.rsplit('.', 1)[0] for m in all_methods if m.startswith(app + '.')})}
                for app, label in APPS.items()]
    if method == 'phone.tools.list':
        from .api_catalog import catalog
        return [{k: deepcopy(v[k]) for k in ['method', 'description', 'parameters', 'write']}
                for v in catalog('direct') if (not params.get('appId') or v['method'].startswith(params['appId'] + '.'))
                and v['method'].startswith(params.get('prefix', '')) and not v['method'].startswith('agent.')]
    if handler == 'calculator.calculate':
        return {'expression': params['expression'], 'result': calculate(params['expression'])}
    if handler in {'files.list', 'files.get'} or method.startswith('file_manager.') or method == 'gallery.albums.list':
        return file_read(state, method, params)
    if method == 'sms.messages.list':
        data = app_for(state, 'sms')
        lookup(data['conversations'], params['conversationId'])
        return page(data['messagesByConversationId'].get(params['conversationId'], []), params)
    if method == 'browser.history.list':
        return page([{'url': url} for url in app_for(state, 'browser')['visitedUrls']], params)
    if method == 'browser.pages.get':
        valid_url(params['url'])
        item = next((v for v in app_for(state, 'browser')['pages'] if v['url'] == params['url']), None)
        return {'available': bool(item), 'source': 'task_fixture', 'page': deepcopy(item)}
    if method == 'clock.worldClocks.list':
        saved = app_for(state, 'clock')['selectedCityIds']
        return [{**city, 'localTime': datetime.fromtimestamp(state['time'] / 1000,
            timezone(timedelta(minutes=city['gmtOffsetMinutes']))).isoformat()}
            for city in asset('clock_cities') if city['id'] in saved]
    if method == 'weather.forecasts.get':
        item = app_for(state, 'weather').get('forecasts', {}).get(params['cityId'], asset('weather_forecasts').get(params['cityId']))
        return {'available': bool(item), 'source': 'bundled_or_task_snapshot', 'live': False, 'forecast': deepcopy(item)}
    if method == 'map.routes.get':
        key = f"{params['origin']}>{params['destination']}>{params['mode']}"
        route = app_for(state, 'map').get('routes', {}).get(key, asset('map_routes').get(key))
        return {'available': bool(route), 'source': 'bundled_or_task_snapshot', 'live': False, 'route': deepcopy(route)}
    if method == 'spotify.player.get':
        data = app_for(state, 'spotify')
        return {key: deepcopy(data[key]) for key in ['currentTrack', 'isPlaying', 'shuffle', 'repeat', 'queue']}
    if method == 'wechat_reading.progress.get':
        item_for(state, 'wechat_reading.books', params['bookId'])
        return deepcopy(app_for(state, 'wechat_reading').get('bookProgress', {}).get(params['bookId'],
            {'bookId': params['bookId'], 'charOffset': 0, 'lastReadAt': None}))
    if handler.startswith('social.'):
        return social_read(state, spec['app'], handler, params)
    if method == 'reddit.communities.list':
        names = sorted({v.get('subreddit', '') for v in collection(state, 'reddit.posts') if v.get('subreddit')})
        joined = app_for(state, 'reddit')['user'].get('joinedCommunityIds', [])
        return page([{'id': name, 'joined': name in joined} for name in names], params, 'bundled_snapshot')
    if method.startswith('railway12306.trains.') and app_for(state, 'railway12306').get('timetable'):
        return timetable_read(state, method, params)
    if method.startswith('railway12306.trains.'):
        catalog = asset('railway_catalog')
        if method.endswith('.get'):
            if params['trainCode'] not in catalog['trains']: raise ValueError('Unknown train code')
            return {'sourceDate': catalog['meta']['date'], 'live': False, **deepcopy(catalog['trains'][params['trainCode']])}
        codes = catalog['stationCodeMap']
        stations = catalog['cityStations']
        def matches(code, name):
            return code == name or codes.get(code) == name or codes.get(code) in stations.get(name, [])
        values = []
        for key, value in catalog['availability'].items():
            if matches(value['fromCode'], params['from']) and matches(value['toCode'], params['to']):
                copy = deepcopy(value)
                for seat in copy['availability']:
                    copy['availability'][seat] = remaining_seats(state, key, seat)
                values.append({'id': key, 'fromStation': codes.get(value['fromCode']), 'toStation': codes.get(value['toCode']), **copy})
        return {**page(values, params, 'bundled_snapshot'), 'sourceDate': catalog['meta']['date'], 'live': False}
    if method == 'alipay.messages.list':
        data = app_for(state, 'alipay')
        if params.get('conversationId'):
            lookup(data['conversations'], params['conversationId'])
            return page(data['chatHistory'].get(params['conversationId'], []), params)
        return page(data['conversations'], params)
    raise ValueError('Read implementation unavailable: ' + method)


def prepare_action(state, method, params):
    if method not in ACTION_PARAMS:
        raise ValueError('Unsupported phone action')
    validate(params, ACTION_PARAMS[method])
    candidate = {**state, 'phoneApps': deepcopy(apps_for(state))}
    result = _action(candidate, method, params)
    return candidate['phoneApps'], deepcopy(result)


def action(state, method, params):
    if method=='contacts.calls.dial' and state.get('callingEnabled'):
        from .telephony import route
        route(state,params.get('number',''))
    apps, result = prepare_action(state, method, params)
    if method == 'contacts.calls.dial' and state.get('callingEnabled'):
        from .telephony import start
        start(state, result)
    state['phoneApps'] = apps
    return result


def resource_action(state, method, params):
    spec = METHODS[method]
    prefix = spec['resource']
    resource = RESOURCES[prefix]
    app = resource['app']
    data = app_for(state, app)
    verb = spec['handler'].split('.')[1]
    creating = verb == 'create'
    item = {**deepcopy(resource['defaults']), resource['key']: new_id(app)} if creating else deepcopy(item_for(state, prefix, params['id']))
    if resource.get('owned') and not creating:
        owned_ids = data['user'].get('publishedNoteIds' if app == 'redbook' else 'postIds', [])
        if item['id'] not in owned_ids and item.get('authorId') != owner(data, app):
            raise ValueError('Only your own posts may be changed')
    if prefix == 'notes.folders' and item.get('system') and not creating:
        raise ValueError('Built-in folders cannot be changed')
    if verb in {'create', 'update'}:
        patch = deepcopy(params if creating else params['patch'])
        if prefix == 'tencent_meeting.meetings':
            patch = meeting_patch(state, data, patch, creating)
        item.update(patch)
        if creating: item['createdAt'] = state['time']
        item['updatedAt'] = state['time']
    elif verb == 'trash':
        item.update(trashedAt=state['time'], updatedAt=state['time'])
    elif verb == 'restore':
        item.pop('trashedAt', None)
        item['updatedAt'] = state['time']
    elif verb == 'cancel':
        if item.get('status') == 'cancelled': return item
        item['status'] = 'cancelled'
    if prefix == 'notes.notes':
        lookup(data['folders'], item.get('folderId', 'unfiled'))
        if verb == 'delete' and item.get('trashedAt') is None:
            raise ValueError('Move a note to trash before permanently deleting it')
    if prefix == 'notes.folders' and verb == 'delete':
        for note in data['notes']:
            if note.get('folderId') == item['id']: note['folderId'] = 'unfiled'
        if data.get('selectedFolderId') == item['id']: data['selectedFolderId'] = 'all'
    if prefix == 'sms.conversations' and verb == 'delete':
        data['messagesByConversationId'].pop(item['id'], None)
    if prefix == 'browser.tabs':
        if item.get('url'): valid_url(item['url'])
        if verb in {'create', 'update'}:
            item['title'] = item.get('title') or urlparse(item['url']).netloc or '主页'
            if item['url'] and item['url'] not in data['visitedUrls']: data['visitedUrls'].append(item['url'])
            if creating: data['activeTabId'] = item['id']
    if prefix == 'map.savedPlaces':
        place = item_for(state, 'map.places', item['placeId'])
        item.update(name=deepcopy(place['name']), lat=place.get('lat'), lng=place.get('lng'))
        if creating and any(v['placeId'] == item['placeId'] for v in data['savedPlaces']):
            raise ValueError('Place already saved')
    if prefix == 'railway12306.passengers':
        if item.get('isDefault'):
            for other in data['passengers']: other['isDefault'] = False
        if verb == 'delete' and any(item['id'] in order.get('passengerIds', []) and order.get('status') == 'pending' for order in data['orders']):
            raise ValueError('Passenger has an active reservation')
    if prefix == 'railway12306.invoices' and item.get('isDefault'):
        for other in data['invoiceHeaders']: other['isDefault'] = False
    if resource.get('owned') and creating:
        initialize_post(data, app, item, state['time'])
    store_item(data, resource, item, delete=verb == 'delete')
    if verb == 'delete':
        data.setdefault('_deleted', {}).setdefault(prefix, []).append(str(item[resource['key']]))
        if resource.get('owned'):
            field = 'publishedNoteIds' if app == 'redbook' else 'postIds'
            data['user'][field] = [v for v in data['user'].get(field, []) if v != item['id']]
        if prefix == 'browser.tabs' and data['activeTabId'] == item['id']:
            if not data['tabs']: data['tabs'] = [{'id': new_id('tab'), 'url': '', 'title': '主页'}]
            data['activeTabId'] = data['tabs'][0]['id']
        return {'id': item[resource['key']], 'deleted': True}
    validate_links(apps_for(state), app)
    return item


def set_membership(items, value, enabled):
    return [v for v in items if str(v) != str(value)] + ([value] if enabled else [])


def _action(state, method, params):
    if method == 'ebay.orders.place':
        return commerce.checkout(state, params, submit=True)
    if method in {'ctrip.admissions.book', 'map.reservations.book'}:
        return commerce.reserve(state, params, attraction=method.startswith('ctrip.'))
    if method == 'map.rides.request':
        ride = commerce.request_ride(state, params)
        return {k: v for k, v in ride.items() if k not in {'dispatch', 'dueAt'}}
    handlers = {'ctrip.fares.book': fares.book, 'ctrip.fares.change': fares.change,
                'alipay.movements.create': accounts.move, 'alipay.agreements.change': accounts.change_agreement,
                'feishu.receipts.invoice': accounts.invoice, 'feishu.claims.draft': accounts.draft,
                'feishu.claims.submit': accounts.submit_claim}
    if method in handlers:
        return handlers[method](state, params)
    if method.startswith('ctrip.') or method == 'alipay.payments.create':
        return travel.action(state, method, params)
    if method == 'feishu.messages.send':
        return feishu_send(state, params)
    spec = METHODS[method]
    handler = spec['handler']
    if handler.startswith('resource.'):
        return resource_action(state, method, params)
    if handler == 'singleton.update':
        data = app_for(state, spec['app'])
        value = deep_merge(get_path(data, spec['path'], {}), params['patch'])
        set_path(data, spec['path'], value)
        if method == 'settings.preferences.update':
            if params['patch'].get('airplaneModeEnabled'):
                value.update(wifiEnabled=False, mobileDataEnabled=False, bluetoothEnabled=False)
            if not value.get('wifiEnabled'): data['connectedSsid'] = None
            if value.get('language') == 'zh-CN': value['language'] = 'zh-Hans'
        return value
    app = spec.get('app', method.split('.')[0])
    data = app_for(state, app)
    clock = state['time']
    if method == 'contacts.calls.dial':
        person = lookup(data['people'], params['contactId']) if params.get('contactId') else None
        if person and not any(re.sub(r'\D', '', phone['number']) == re.sub(r'\D', '', params['number']) for phone in person['phones']):
            raise ValueError('Number does not belong to the specified contact')
        item = {'id': new_id('call'), 'number': params['number'], 'displayName': person['displayName'] if person else params['number'],
                'type': 'outgoing', 'timestamp': clock, 'dateText': time_text(clock), 'simSlot': params.get('simSlot', 1), 'simulated': True}
        data['callLogs'].append(item)
        if person: person['lastContactedAt'] = clock
        return item
    if method == 'sms.messages.send':
        number = re.sub(r'[\s()-]', '', params['phoneNumber'])
        if not re.fullmatch(r'\+?\d{3,20}', number): raise ValueError('Invalid SMS phone number')
        conversation = next((v for v in data['conversations'] if re.sub(r'[\s()-]', '', v.get('phoneNumber', '')) == number), None)
        if conversation is None:
            conversation = {'id': new_id('sms'), 'sender': number, 'phoneNumber': number, 'isUnread': False,
                            'timestamp': time_text(clock), 'simSlot': params.get('simSlot', 1)}
            data['conversations'].append(conversation)
        message = {'id': new_id('sms-message'), 'content': params['content'], 'timestamp': time_text(clock),
                   'isOutgoing': True, 'status': 'sent'}
        messages = data['messagesByConversationId'].setdefault(conversation['id'], [])
        messages.append(message)
        conversation.update(timestamp=time_text(clock), messageCount=len(messages), isUnread=False)
        return {'conversationId': conversation['id'], **message}
    if method == 'clock.worldClocks.set':
        if len(params['cityIds']) != len(set(params['cityIds'])): raise ValueError('Duplicate city IDs')
        for identity in params['cityIds']: lookup(asset('clock_cities'), identity)
        data['selectedCityIds'] = list(params['cityIds'])
        return data['selectedCityIds']
    if method == 'browser.tabs.activate':
        lookup(data['tabs'], params['id']); data['activeTabId'] = params['id']; return {'id': params['id']}
    if method == 'browser.history.clear':
        data['visitedUrls'] = []; return {'cleared': True}
    if method.startswith('file_manager.') or method.startswith('gallery.media.'):
        return file_action(state, method, params)
    if method.startswith('settings.wifi.'):
        if method.endswith('.connect'):
            network = lookup(data['wifiNetworks'], params['ssid'], 'ssid')
            if network.get('requiresPassword') and not network.get('saved'):
                raise ValueError('Network is not saved; no credentials are available')
            if data['preferences'].get('airplaneModeEnabled'): raise ValueError('Airplane mode is enabled')
            data['connectedSsid'] = params['ssid']; data['preferences']['wifiEnabled'] = True
        else:
            data['connectedSsid'] = None
        return {'connectedSsid': data['connectedSsid']}
    if method == 'theme_store.themes.apply':
        theme = lookup(data['themes'], params['id']); data['current'] = {'id': theme['id']}; return data['current']
    if method.startswith('weather.savedCities.'):
        if method.endswith('.add'):
            city = item_for(state, 'weather.cities', params['id'])
            data['savedCities'] = [v for v in data['savedCities'] if v['id'] != params['id']] + [deepcopy(city)]
        else:
            lookup(data['savedCities'], params['id'])
            data['savedCities'] = [v for v in data['savedCities'] if v['id'] != params['id']]
        return data['savedCities']
    if method.startswith('spotify.'):
        return spotify_action(state, method, params)
    if method.startswith('wechat_reading.'):
        return reading_action(state, method, params)
    if method.startswith('bilibili.'):
        return bilibili_action(state, method, params)
    if handler.startswith('social.'):
        return social_action(state, app, handler, params)
    if method == 'reddit.communities.join':
        known = {v.get('subreddit') for v in collection(state, 'reddit.posts')}
        if params['id'] not in known: raise ValueError('Unknown community')
        data['user']['joinedCommunityIds'] = set_membership(data['user'].get('joinedCommunityIds', []), params['id'], params['joined'])
        return {'id': params['id'], 'joined': params['joined']}
    if method.startswith('tencent_meeting.active.'):
        return meeting_action(state, method, params)
    if method.startswith('railway12306.orders.'):
        return railway_action(state, method, params)
    if method == 'alipay.transfers.create':
        contact = lookup(data['contacts'], params['contactId'])
        try:
            amount = Decimal(str(params['amount']))
            balance = Decimal(str(data['balance']['total']))
        except (InvalidOperation, KeyError) as error: raise ValueError('Invalid simulated balance') from error
        if amount != amount.quantize(Decimal('0.01')): raise ValueError('Amount supports at most two decimal places')
        if amount > balance: raise ValueError('Insufficient simulated balance')
        item = {'id': new_id('transfer'), 'counterpartyName': contact['name'], 'delta': -float(amount),
                'timestamp': clock, 'displayTitle': '转账', 'note': params.get('note', ''), 'status': 'success',
                'simulated': True, 'contactId': contact['id'], 'counterpartyAvatar': contact.get('avatar', ''),
                'kind': 'transfer', 'methodId': 'balance', 'paymentMethod': '余额'}
        data['balance']['total'] = float(balance - amount); data['transferRecords'].append(item)
        return item
    if method == 'alipay.messages.send':
        conversation = lookup(data['conversations'], params['conversationId'])
        item = {'id': new_id('alipay-message'), 'content': params['content'], 'text': params['content'],
                'timestamp': clock, 'senderId': 'self', 'isSelf': True, 'type': 'text'}
        data['chatHistory'].setdefault(conversation['id'], []).append(item)
        conversation.update(lastContent=params['content'], lastTimestamp=clock, lastReadAt=clock)
        return item
    if method in {'ebay.saved.set', 'ebay.cart.set'}:
        product = deepcopy(item_for(state, 'ebay.products', params['productId']))
        field = 'savedItems' if method == 'ebay.saved.set' else 'cartItems'
        values = [v for v in data[field] if v['id'] != product['id']]
        if params.get('saved', params.get('quantity', 0) > 0):
            if field == 'cartItems': product['quantity'] = params['quantity']
            values.append(product)
        data[field] = values
        return values
    raise ValueError('Action implementation unavailable: ' + method)


def valid_url(url):
    parsed = urlparse(url)
    if parsed.scheme not in {'http', 'https'} or not parsed.netloc or parsed.username or parsed.password:
        raise ValueError('Only HTTP(S) page URLs without embedded credentials are supported')


def safe_path(path):
    if not isinstance(path, str) or '\\' in path or '\x00' in path or any(p in {'.', '..'} for p in path.split('/')):
        raise ValueError('Invalid virtual path')
    if not (path == '/sdcard' or path.startswith('/sdcard/')) or str(PurePosixPath(path)) != path:
        raise ValueError('Path must be canonical and confined to virtual /sdcard')
    return path


def file_read(state, method, params):
    nodes = app_for(state, 'file_manager')['nodes']
    if method.endswith('.get') or method.endswith('.read'):
        node = deepcopy(lookup(nodes, safe_path(params['path']), 'path'))
        if method.endswith('.read'):
            if node['type'] != 'file' or 'content' not in node: raise ValueError('Only virtual UTF-8 text content can be read')
            return {'path': node['path'], 'content': node['content']}
        node.pop('content', None)
        if str(node.get('uri', '')).startswith('data:'): node.pop('uri')
        return node
    if method == 'gallery.albums.list':
        albums = {}
        for node in nodes:
            if node.get('mimeType', '').startswith(('image/', 'video/')):
                parent = str(PurePosixPath(node['path']).parent)
                albums.setdefault(parent, {'id': parent, 'name': PurePosixPath(parent).name, 'count': 0})['count'] += 1
        return list(albums.values())
    items = []
    for node in nodes:
        if method == 'gallery.media.list' and not node.get('mimeType', '').startswith(('image/', 'video/')): continue
        if params.get('directory') and str(PurePosixPath(node['path']).parent) != safe_path(params['directory']): continue
        kind = params.get('type')
        if kind and node.get('type') != kind and not node.get('mimeType', '').startswith(kind + '/'): continue
        if 'favorite' in params and bool(node.get('favorite')) != params['favorite']: continue
        items.append({k: v for k, v in node.items() if k != 'content' and not (k == 'uri' and str(v).startswith('data:'))})
    if method == 'gallery.media.list':
        items.sort(key=lambda n: max(n.get('createdAt', 0), n.get('modifiedAt', 0)), reverse=True)
    return page(items, params)


def file_action(state, method, params):
    data = app_for(state, 'file_manager')
    nodes = data['nodes']
    path = safe_path(params['path'])
    if path == '/sdcard': raise ValueError('Cannot modify the virtual filesystem root')
    operation = method.rsplit('.', 1)[1]
    if operation in {'write', 'mkdir'}:
        parent = lookup(nodes, str(PurePosixPath(path).parent), 'path')
        if parent['type'] != 'directory': raise ValueError('Parent must be a directory')
        existing = next((v for v in nodes if v['path'] == path), None)
        if existing and (operation == 'mkdir' or not params.get('overwrite') or existing['type'] != 'file'):
            raise ValueError('Path exists; text replacement requires overwrite=true')
        item = {'id': existing['id'] if existing else new_id('file'), 'path': path, 'name': PurePosixPath(path).name,
                'type': 'file' if operation == 'write' else 'directory', 'modifiedAt': state['time'],
                'createdAt': existing.get('createdAt', state['time']) if existing else state['time'], 'size': 0}
        if operation == 'write':
            item.update(content=params['content'], size=len(params['content'].encode()), mimeType='text/plain')
        data['nodes'] = [v for v in nodes if v['path'] != path] + [item]
        return {k: v for k, v in item.items() if k != 'content'}
    item = lookup(nodes, path, 'path')
    if method.startswith('gallery.') and not item.get('mimeType', '').startswith(('image/', 'video/')):
        raise ValueError('Path is not gallery media')
    if operation == 'favorite':
        item['favorite'] = params['favorite']
        app_for(state, 'gallery')['favorites'] = set_membership(app_for(state, 'gallery')['favorites'], path, params['favorite'])
        return {'path': path, 'favorite': params['favorite']}
    if operation == 'delete':
        if any(v['path'].startswith(path + '/') for v in nodes): raise ValueError('Directory must be empty')
        data['nodes'] = [v for v in nodes if v['path'] != path]
        app_for(state, 'gallery')['favorites'] = set_membership(app_for(state, 'gallery')['favorites'], path, False)
        return {'path': path, 'deleted': True}
    destination = safe_path(params['destination'])
    if destination == path or destination.startswith(path + '/'): raise ValueError('Cannot copy/move into itself')
    if any(v['path'] == destination for v in nodes): raise ValueError('Destination already exists')
    if lookup(nodes, str(PurePosixPath(destination).parent), 'path')['type'] != 'directory': raise ValueError('Destination parent is not a directory')
    affected = [v for v in nodes if v['path'] == path or v['path'].startswith(path + '/')]
    copies = []
    for node in affected:
        copy = deepcopy(node); copy['path'] = destination + node['path'][len(path):]
        copy['name'] = PurePosixPath(copy['path']).name; copy['modifiedAt'] = state['time']
        if operation == 'copy': copy['id'] = new_id('file'); copy['favorite'] = False
        copies.append(copy)
    if operation == 'move': nodes = [v for v in nodes if v not in affected]
    data['nodes'] = nodes + copies
    app_for(state, 'gallery')['favorites'] = [v['path'] for v in data['nodes'] if v.get('favorite')]
    return {'path': path, 'destination': destination, 'count': len(copies)}


def calculate(expression):
    binary = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv,
              ast.Mod: operator.mod, ast.Pow: operator.pow}
    functions = {'sqrt': math.sqrt, 'sin': math.sin, 'cos': math.cos, 'tan': math.tan, 'log': math.log,
                 'log10': math.log10, 'abs': abs, 'round': round}
    try:
        root = ast.parse(expression, mode='eval')
        if len(list(ast.walk(root))) > 100: raise ValueError('Expression is too complex')
        def evaluate(node):
            if isinstance(node, ast.Constant) and type(node.value) in {int, float}: result = node.value
            elif isinstance(node, ast.Name) and node.id in {'pi', 'e'}: result = getattr(math, node.id)
            elif isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
                result = evaluate(node.operand) * (-1 if isinstance(node.op, ast.USub) else 1)
            elif isinstance(node, ast.BinOp) and type(node.op) in binary:
                left, right = evaluate(node.left), evaluate(node.right)
                if isinstance(node.op, ast.Pow) and abs(right) > 100: raise ValueError('Exponent is too large')
                result = binary[type(node.op)](left, right)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in functions and not node.keywords and 1 <= len(node.args) <= 2:
                result = functions[node.func.id](*[evaluate(v) for v in node.args])
            else: raise ValueError('Unsupported arithmetic syntax')
            if type(result) not in {int, float} or not math.isfinite(result) or abs(result) > 1e100:
                raise ValueError('Result outside supported numeric range')
            return result
        return evaluate(root.body)
    except (ArithmeticError, SyntaxError, TypeError, ValueError) as error:
        raise ValueError('Invalid arithmetic expression: ' + str(error)) from error


def spotify_action(state, method, params):
    data = app_for(state, 'spotify')
    def track(identity): return deepcopy(item_for(state, 'spotify.tracks', identity))
    def song_key(value): return (value['title'].strip().casefold(), value['artist'].strip().casefold())
    if method == 'spotify.playlists.tracks':
        playlist = lookup(data['customPlaylists'], params['id'])
        value = track(params['trackId'])
        playlist['tracks'] = [v for v in playlist.get('tracks', []) if song_key(v) != song_key(value)] + ([value] if params['add'] else [])
        playlist['storedTracks'] = deepcopy(playlist['tracks'])
        playlist['trackIds'] = [v['id'] for v in playlist['tracks']]
        playlist['cover'] = playlist['tracks'][0].get('cover', '') if playlist['tracks'] else ''
        count = len(playlist['tracks'])
        playlist['subtitle'] = f'歌单 • {count} 首歌曲|en:Playlist • {count} songs'
        return playlist
    if method == 'spotify.library.like':
        value = track(params['trackId'])
        data['likedSongs'] = [v for v in data['likedSongs'] if song_key(v) != song_key(value)] + ([value] if params['liked'] else [])
        return {'trackId': params['trackId'], 'liked': params['liked']}
    if method == 'spotify.artists.follow':
        if not any(v['artist'] == params['artist'] for v in collection(state, 'spotify.tracks')):
            raise ValueError('Unknown artist')
        data['followedArtists'] = set_membership(data['followedArtists'], params['artist'], params['following'])
        return {'artist': params['artist'], 'following': params['following']}
    if method == 'spotify.queue.set':
        queue = [track(identity) for identity in params['trackIds']]
        index = params.get('startIndex', 0)
        if queue and index >= len(queue) or not queue and index:
            raise ValueError('Queue index is out of range')
        data['queue'], data['currentTrack'] = queue, queue[index] if queue else None
        if not queue: data['isPlaying'] = False
    else:
        command = params['command']
        if command == 'play':
            if params.get('trackId'): data['currentTrack'] = track(params['trackId'])
            if data['currentTrack'] is None: raise ValueError('Select a track first')
            data['isPlaying'] = True
            value = data['currentTrack']
            data['recentPlays'] = [value] + [v for v in data['recentPlays'] if song_key(v) != song_key(value)]
            data['playHistory'].append({'id': new_id('play'), 'track': deepcopy(value), 'playedAt': state['time']})
        elif command == 'pause': data['isPlaying'] = False
        elif command in {'next', 'previous'}:
            queue = data['queue']
            if not queue: raise ValueError('Playback queue is empty')
            index = next((i for i, v in enumerate(queue) if data['currentTrack'] and song_key(v) == song_key(data['currentTrack'])), -1)
            next_index = index + (1 if command == 'next' else -1)
            if next_index < 0 or next_index >= len(queue):
                if data['repeat'] == 'context': next_index %= len(queue)
                else: data['isPlaying'] = False; next_index = max(0, min(len(queue) - 1, index))
            data['currentTrack'] = deepcopy(queue[next_index])
        elif command == 'shuffle':
            if 'enabled' not in params: raise ValueError('shuffle requires enabled')
            data['shuffle'] = params['enabled']
        elif command == 'repeat':
            if 'repeat' not in params: raise ValueError('repeat requires a mode')
            data['repeat'] = params['repeat']
    return {key: deepcopy(data[key]) for key in ['currentTrack', 'isPlaying', 'shuffle', 'repeat', 'queue']}


def reading_action(state, method, params):
    data = app_for(state, 'wechat_reading')
    if method == 'wechat_reading.users.follow':
        user = lookup(data['users'], params['id'])
        user['following'] = params['following']
        return user
    book = item_for(state, 'wechat_reading.books', params['bookId'])
    if method == 'wechat_reading.shelf.set':
        existing = next((v for v in data['shelf'] if v['bookId'] == params['bookId']), {})
        data['shelf'] = [v for v in data['shelf'] if v['bookId'] != params['bookId']]
        if params['saved']:
            data['shelf'].append({'bookId': params['bookId'], 'addedAt': existing.get('addedAt', state['time']),
                                 'isPrivate': params.get('isPrivate', existing.get('isPrivate', False))})
        return {'bookId': params['bookId'], 'saved': params['saved']}
    if params['charOffset'] > book.get('totalWords', 0): raise ValueError('Progress exceeds the book length')
    progress = {'bookId': params['bookId'], 'charOffset': params['charOffset'], 'lastReadAt': state['time']}
    data.setdefault('bookProgress', {})[params['bookId']] = progress
    return progress


def bilibili_action(state, method, params):
    data = app_for(state, 'bilibili'); user = data['user']
    if method == 'bilibili.authors.follow':
        author = item_for(state, 'bilibili.authors', params['id'])
        values = user.get('followingList', [])
        values = [v for v in values if str(v.get('mid', v.get('id'))) != str(author['mid'])] if values and isinstance(values[0], dict) else [v for v in values if str(v) != str(author['mid'])]
        if params['following']: values.append(deepcopy(author))
        user['followingList'] = values
        user['following'] = len(values)
        return {'id': params['id'], 'following': params['following']}
    if method == 'bilibili.folders.save':
        item_for(state, 'bilibili.videos', params['videoId'])
        folder = lookup(user['favoritesFolders'], params['id'])
        folder['videoIds'] = set_membership(folder['videoIds'], params['videoId'], params['saved'])
        return folder
    item_for(state, 'bilibili.videos', params['id'])
    if params['reaction'] == 'coin':
        coins = params.get('coins')
        if coins is None: raise ValueError('Coin contribution requires coins=1 or 2')
        current = user.setdefault('coinedVideoCoins', {}).get(params['id'], 0)
        if current + coins > 2: raise ValueError('A video can receive at most two coins')
        if user.get('coins', 0) < coins: raise ValueError('Insufficient simulated coin balance')
        user['coins'] -= coins; user['coinedVideoCoins'][params['id']] = current + coins
        return {'id': params['id'], 'coinsContributed': current + coins, 'balance': user['coins']}
    if 'enabled' not in params: raise ValueError('Like/dislike requires enabled')
    field = 'likedVideoIds' if params['reaction'] == 'like' else 'dislikedVideoIds'
    other = 'dislikedVideoIds' if field == 'likedVideoIds' else 'likedVideoIds'
    user[field] = set_membership(user.get(field, []), params['id'], params['enabled'])
    if params['enabled']: user[other] = set_membership(user.get(other, []), params['id'], False)
    return {'id': params['id'], 'reaction': params['reaction'], 'enabled': params['enabled']}


def social_prefix(app):
    return app + ('.notes' if app == 'redbook' else '.posts')


def initialize_post(data, app, item, clock):
    item['authorId'] = owner(data, app)
    if app == 'redbook':
        item.update(likes=0, collections=0, comments=0, commentList=[], images=item.get('images', []), cover=(item.get('images') or [''])[0])
        field = 'publishedNoteIds'
    elif app == 'reddit':
        item.update(author='u/' + owner(data, app).removeprefix('u/'), upvotes='1', comments=0, shares=0,
                    commentsData=[], timeAgo='now', isAd=False)
        field = 'postIds'
    else:
        item.update(stats={'comments': 0, 'likes': 0, 'retweets': 0, 'views': 0}, time='now', createdAt=time_text(clock))
        field = 'postIds'
    data['user'].setdefault(field, []).append(item['id'])


def comment_items(state, app, post_id):
    post = item_for(state, social_prefix(app), post_id)
    data = app_for(state, app)
    inline = post.get('commentList' if app == 'redbook' else 'commentsData' if app == 'reddit' else 'replies', [])
    extra = [v for v in data.get('comments', {}).values() if isinstance(v, dict) and v.get('noteId' if app == 'redbook' else 'postId') == post_id]
    if app == 'x': extra += [v for v in data.get('posts', {}).values() if isinstance(v, dict) and v.get('threadId') == post_id]
    merged = {str(v.get('id', i)): v for i, v in enumerate(inline + extra) if isinstance(v, dict)}
    deleted = data.get('_deletedComments', {}).get(post_id, [])
    return [v for key, v in merged.items() if key not in deleted]


def social_conversations(data, app):
    if app == 'redbook': return [{**v, 'id': v['userId']} for v in data['chats']]
    if app == 'x': return data['conversations']
    return [{'id': key, 'messages': value if isinstance(value, list) else value.get('messages', [])}
            for key, value in data['chatThreads'].items()]


def social_read(state, app, handler, params):
    data = app_for(state, app)
    if handler == 'social.comments.list': return page(comment_items(state, app, params['postId']), params)
    conversations = social_conversations(data, app)
    if params.get('conversationId'):
        return page(lookup(conversations, params['conversationId']).get('messages', []), params)
    return page([{k: v for k, v in c.items() if k != 'messages'} | {'messageCount': len(c.get('messages', []))}
                for c in conversations], params)


def social_action(state, app, handler, params):
    data = app_for(state, app); user = data['user']; own_id = owner(data, app)
    if handler == 'social.follow':
        item_for(state, app + '.users', params['id'])
        if params['id'] == own_id: raise ValueError('Cannot follow yourself')
        field = 'followingIds' if app == 'redbook' else 'followedUserIds'
        user[field] = set_membership(user.get(field, []), params['id'], params['following'])
        return {'id': params['id'], 'following': params['following']}
    if handler == 'social.messages.send':
        lookup(social_conversations(data, app), params['conversationId'])
        item = {'id': new_id('message'), 'content': params['content'], 'body': params['content'],
                'senderId': own_id, 'timestamp': state['time'], 'isSelf': True, 'type': 'text',
                'from': 'me', 'created_utc': state['time'] // 1000, 'time': 'now', 'read': True}
        if app == 'redbook':
            chat = lookup(data['chats'], params['conversationId'], 'userId')
            chat.setdefault('messages', []).append(item); chat.update(lastMessage=params['content'], lastTime=state['time'], unreadCount=0)
        elif app == 'x':
            chat = lookup(data['conversations'], params['conversationId'])
            item['receiverId'] = chat['participantId']; chat.setdefault('messages', []).append(item)
            chat.update(lastMessageId=item['id'], unreadCount=0)
        else:
            thread = data['chatThreads'][params['conversationId']]
            (thread if isinstance(thread, list) else thread.setdefault('messages', [])).append(item)
        return item
    prefix = social_prefix(app)
    post_id = params.get('postId', params.get('id'))
    post = deepcopy(item_for(state, prefix, post_id))
    if handler == 'social.react':
        reaction, enabled = params['reaction'], params['enabled']
        if app == 'reddit' and reaction in {'up', 'down'}:
            votes = user.setdefault('postVotes', {}); votes[post_id] = reaction if enabled else None
        else:
            field = {'redbook': {'like': 'likedNotes', 'save': 'collectedNotes'},
                     'reddit': {'save': 'savedPostIds'},
                     'x': {'like': 'likedPostIds', 'repost': 'retweetedPostIds', 'bookmark': 'bookmarkedPostIds'}}[app][reaction]
            user[field] = set_membership(user.get(field, []), post_id, enabled)
        store_item(data, RESOURCES[prefix], post)
        return {'id': post_id, 'reaction': reaction, 'enabled': enabled}
    comments = comment_items(state, app, post_id)
    if handler == 'social.comments.delete':
        comment = lookup(comments, params['id'])
        owned = comment.get('authorId', comment.get('userId', comment.get('senderId'))) == own_id
        if not owned: raise ValueError('Only your own comments can be deleted')
        data.setdefault('_deletedComments', {}).setdefault(post_id, []).append(params['id'])
        data.setdefault('comments', {})[params['id']] = None
        user['commentIds'] = [v for v in user.get('commentIds', []) if v != params['id']]
        if app == 'x':
            data['posts'][params['id']] = None
            user['replyIds'] = [v for v in user.get('replyIds', []) if v != params['id']]
        comments = [v for v in comments if v['id'] != params['id']]
        result = {'id': params['id'], 'deleted': True}
    else:
        if params.get('parentId'): lookup(comments, params['parentId'])
        result = {'id': new_id('comment'), 'postId': post_id, 'noteId': post_id, 'authorId': own_id, 'userId': own_id,
                  'content': params['content'], 'body': params['content'], 'text': params['content'],
                  'timestamp': state['time'], 'createdAt': state['time'], 'parentId': params.get('parentId'),
                  'replyToId': params.get('parentId'), 'likes': 0, 'replies': [], 'userName': user.get('name', own_id),
                  'username': user.get('name', own_id), 'avatar': user.get('avatar', ''), 'author': own_id,
                  'time': state['time'], 'score': 1, 'created_utc': state['time'] // 1000}
        comments.append(result)
        data.setdefault('comments', {})[result['id']] = result
        if app != 'x': user.setdefault('commentIds', []).append(result['id'])
        else:
            result.update(threadId=post_id, createdAt=time_text(state['time']), time='now', stats={'comments': 0, 'retweets': 0, 'likes': 0, 'views': 0})
            data['posts'][result['id']] = deepcopy(result)
            user.setdefault('replyIds', []).append(result['id'])
    return result


def meeting_patch(state, data, patch, creating):
    value = deepcopy(patch)
    if 'startAt' in value:
        value['startTime'] = at(value.pop('startAt'))
        if value['startTime'] < state['time']: raise ValueError('Meeting must not start in the past')
    if 'inviteeIds' in value:
        value['invitees'] = [deepcopy(lookup(data['contacts'], identity)) for identity in value.pop('inviteeIds')]
    if creating:
        value.update(meetingId=' '.join(str(100 + int(uuid.uuid4().hex[:4], 16) % 900) for _ in range(3)),
                     hostId=data['user']['id'], status='pending', invitees=value.get('invitees', []),
                     timezone=value.get('timezone', '(GMT+08:00) 中国标准时间'), repeatType=value.get('repeatType', 'none'),
                     settings={'calendar': False, 'waitingRoom': False, 'enableSignUp': False, 'allowBeforeHost': True,
                               'muteOnJoin': 'auto_after_6', 'watermark': False, 'allowMultiDevice': True,
                               'forbidAddContact': False, 'autoCloudRecord': False, 'autoTranscribe': False, 'allowUploadDoc': True})
    return value


def meeting_action(state, method, params):
    data = app_for(state, 'tencent_meeting'); current = data.get('activeMeeting')
    if method == 'tencent_meeting.active.join':
        if current: raise ValueError('Already in a meeting; leave it first')
        clean_id = params['meetingId'].replace(' ', '')
        meeting = next((v for v in data['scheduledMeetings'] + data['ongoingMeetings'] if v['meetingId'].replace(' ', '') == clean_id), None)
        if meeting is None or meeting.get('status') == 'cancelled': raise ValueError('Unknown or cancelled meeting')
        active = {'id': new_id('meeting-session'), 'meetingId': meeting['meetingId'], 'title': meeting['title'],
                  'startTime': state['time'], 'joinedAt': state['time'], 'joinTime': state['time'],
                  'hostId': meeting.get('hostId'), 'isHost': meeting.get('hostId') == data['user']['id'],
                  'duration': meeting.get('duration', 60), 'timezone': meeting.get('timezone', '(GMT+08:00) 中国标准时间'), 'type': 'joined',
                  'settings': {'isMuted': not params.get('micOn', False), 'isVideoOn': params.get('cameraOn', False), 'layout': 'gallery'},
                  'participants': [{'id': data['user']['id'], 'name': data['user']['name'], 'isSelf': True,
                                    'isHost': meeting.get('hostId') == data['user']['id'], 'isMuted': not params.get('micOn', False),
                                    'isVideoOn': params.get('cameraOn', False)}], 'chatMessages': []}
        data['activeMeeting'] = active; return active
    if current is None: raise ValueError('No active meeting')
    if method == 'tencent_meeting.active.leave':
        record = {'id': new_id('meeting-history'), 'meetingId': current['meetingId'], 'title': current['title'],
                  'startTime': current['joinedAt'], 'endTime': state['time'], 'duration': max(0, (state['time'] - current['joinedAt']) // 60000),
                  'hostId': current['hostId'], 'timezone': current['timezone'], 'type': current['type'],
                  'participants': deepcopy(current['participants']), 'participations': [{'joinTime': current['joinTime'], 'duration': max(0, state['time'] - current['joinTime'])}]}
        data['history'].append(record); data['activeMeeting'] = None; return record
    if method == 'tencent_meeting.active.configure':
        if not params: raise ValueError('Specify microphone or camera state')
        if 'micOn' in params: current['settings']['isMuted'] = not params['micOn']
        if 'cameraOn' in params: current['settings']['isVideoOn'] = params['cameraOn']
        participant = lookup(current['participants'], data['user']['id'])
        participant.update(isMuted=current['settings']['isMuted'], isVideoOn=current['settings']['isVideoOn'])
        return current['settings']
    recipient = params.get('recipientId', 'all')
    if recipient != 'all': lookup(current['participants'], recipient)
    message = {'id': new_id('meeting-chat'), 'text': params['content'], 'content': params['content'],
               'fromId': data['user']['id'], 'fromName': data['user']['name'], 'toId': recipient,
               'toName': '所有人' if recipient == 'all' else lookup(current['participants'], recipient)['name'],
               'timestamp': state['time'], 'time': state['time'], 'sender': data['user']['name'], 'senderId': data['user']['id'],
               'to': '所有人' if recipient == 'all' else lookup(current['participants'], recipient)['name']}
    current['chatMessages'].append(message); return message


def remaining_seats(state, service_id, seat):
    entry = asset('railway_catalog')['availability'].get(service_id)
    if entry is None or seat not in entry['availability']: raise ValueError('Unknown service or seat type')
    original = entry['availability'][seat]
    used = app_for(state, 'railway12306').get('reservedSeats', {}).get(service_id, {}).get(seat, 0)
    return max(0, original - used)


def railway_action(state, method, params):
    data = app_for(state, 'railway12306')
    if method.endswith('.cancel'):
        order = lookup(data['orders'], params['id'])
        if order.get('status') == 'cancelled': return order
        if order.get('timetable'):
            return timetable_refund(state, data, order)
        if order.get('status') != 'pending' or not order.get('serviceId'):
            raise ValueError('Only API-created unpaid reservations can be cancelled')
        reserved = data['reservedSeats'][order['serviceId']]
        reserved[order['seatType']] -= len(order['passengerIds'])
        order['status'] = 'cancelled'; order['cancelledAt'] = state['time']; return order
    if data.get('timetable'):
        return timetable_book(state, data, params)
    if params.get('seatPreference'):
        raise ValueError('Seat preference is only available on a task timetable')
    catalog = asset('railway_catalog')
    if params['date'] != catalog['meta']['date']:
        raise ValueError('Inventory is available only for snapshot date ' + catalog['meta']['date'])
    service = catalog['availability'].get(params['serviceId'])
    if service is None: raise ValueError('Unknown train service')
    passengers = [lookup(data['passengers'], identity) for identity in params['passengerIds']]
    remaining = remaining_seats(state, params['serviceId'], params['seatType'])
    if len(passengers) > remaining: raise ValueError('Insufficient snapshot seat availability')
    price = service.get('prices', {}).get(params['seatType'])
    if not isinstance(price, (int, float)) or price <= 0: raise ValueError('No valid snapshot price')
    if any(o.get('status') == 'pending' and o.get('serviceId') == params['serviceId'] and
           set(o.get('passengerIds', [])) & set(params['passengerIds']) for o in data['orders']):
        raise ValueError('Passenger already has an unpaid reservation on this service')
    order = {'id': new_id('rail-order'), 'serviceId': params['serviceId'], 'trainNo': service['trainCode'],
             'fromStation': catalog['stationCodeMap'][service['fromCode']], 'toStation': catalog['stationCodeMap'][service['toCode']],
             'departTime': service['startTime'], 'arriveTime': service['arriveTime'], 'date': params['date'],
             'seatType': params['seatType'], 'passengerIds': params['passengerIds'], 'createdAt': state['time'],
             'createTime': time_text(state['time']), 'status': 'pending', 'paymentStatus': 'unpaid',
             'totalPrice': float(Decimal(str(price)) * len(passengers)), 'simulated': True,
             'tickets': [{'passengerId': p['id'], 'passengerName': p['name'], 'seatType': params['seatType'], 'price': price,
                          'ticketType': p.get('ticketType', '成人'), 'seatNo': '', 'status': 'unpaid'} for p in passengers]}
    reserved = data.setdefault('reservedSeats', {}).setdefault(params['serviceId'], {})
    reserved[params['seatType']] = reserved.get(params['seatType'], 0) + len(passengers)
    data['orders'].append(order); return order


# Task timetables: dated trains of one task (railway12306.timetable). Tickets are issued at once with a simulated fare.
def timetable_matches(service, place, side):
    return place in {service[side + 'City'], service[side + 'Station']}


def timetable_service(data, service_id):
    service = next((v for v in data['timetable'] if v['id'] == service_id), None)
    if service is None or service.get('status') == 'suspended':
        raise ValueError('Unknown or suspended train service')
    return service


def timetable_seats(data, service, seat):
    used = data.get('reservedSeats', {}).get(service['id'], {}).get(seat, 0)
    return max(0, service['availability'].get(seat, 0) - used)


def timetable_view(data, service):
    return {**{k: deepcopy(v) for k, v in service.items() if k != 'availability'},
            'availability': {seat: timetable_seats(data, service, seat) for seat in service['availability']}}


def timetable_read(state, method, params):
    data = app_for(state, 'railway12306')
    services = [v for v in data['timetable'] if v.get('status') != 'suspended']
    if method.endswith('.get'):
        items = [timetable_view(data, v) for v in services if v['trainCode'] == params['trainCode']]
        if not items: raise ValueError('Unknown train code')
        return {'trainCode': params['trainCode'], 'services': items, 'live': False}
    items = [timetable_view(data, v) for v in services if timetable_matches(v, params['from'], 'from')
             and timetable_matches(v, params['to'], 'to') and params.get('date', v['date']) == v['date']]
    items.sort(key=lambda v: (v['date'], v['startTime']))
    return {**page(items, params, 'task_timetable'), 'live': False}


def timetable_book(state, data, params):
    service = timetable_service(data, params['serviceId'])
    if params['date'] != service['date']:
        raise ValueError('This service runs on ' + service['date'])
    price = service['prices'].get(params['seatType'])
    if price is None: raise ValueError('Seat types on this train: ' + '、'.join(service['prices']))
    passengers = [lookup(data['passengers'], identity) for identity in params['passengerIds']]
    if len(passengers) > timetable_seats(data, service, params['seatType']):
        raise ValueError('Not enough seats left')
    preference = params.get('seatPreference')
    letters = {'靠窗': 'AF', '靠过道': 'CD'}.get(preference, 'BC')
    coach = 3 + sum(len(o.get('tickets', [])) for o in data['orders'] if o.get('serviceId') == service['id']) % 6
    tickets = [{'passengerId': p['id'], 'passengerName': p['name'], 'ticketType': p.get('ticketType', '成人') + '票',
                'seatType': params['seatType'], 'seatNo': f"{coach:02d}车 {6 + i // 2:02d}{letters[i % 2]}号", 'price': price}
               for i, p in enumerate(passengers)]
    order = {'id': new_id('rail-order'), 'serviceId': service['id'], 'timetable': True, 'trainNo': service['trainCode'],
             'fromStation': service['fromStation'], 'toStation': service['toStation'], 'departTime': service['startTime'],
             'arriveTime': service['arriveTime'], 'date': service['date'], 'seatType': params['seatType'],
             'passengerIds': list(params['passengerIds']), 'tickets': tickets, 'createdAt': state['time'],
             'createTime': time_text(state['time']), 'status': 'completed', 'paymentStatus': 'paid',
             'totalPrice': float(sum(Decimal(str(price)) for _ in passengers)), 'simulated': True,
             **({'seatPreference': preference} if preference else {})}
    reserved = data.setdefault('reservedSeats', {}).setdefault(service['id'], {})
    reserved[params['seatType']] = reserved.get(params['seatType'], 0) + len(passengers)
    data['orders'].append(order)
    return order


def timetable_refund(state, data, order):
    if order.get('status') != 'completed':
        raise ValueError('Only issued tickets can be refunded')
    reserved = data.get('reservedSeats', {}).get(order.get('serviceId'), {})
    if order.get('seatType') in reserved:
        reserved[order['seatType']] = max(0, reserved[order['seatType']] - len(order.get('passengerIds', [])))
    order.update(status='cancelled', paymentStatus='refunded', refundedAt=state['time'], refundAmount=order.get('totalPrice'))
    return order


def railway_suspend(state, train_code, day, note):
    """The railway stops a dated train: it leaves search and its issued tickets are refunded in full."""
    data = app_for(state, 'railway12306')
    service = next((v for v in data.get('timetable', []) if v['trainCode'] == train_code and v['date'] == day), None)
    if service is None:
        raise ValueError(f'No timetable service {train_code} on {day}')
    service['status'] = 'suspended'
    changed = []
    for order in data['orders']:
        if order.get('trainNo') == train_code and order.get('date') == day and order.get('status') == 'completed':
            order.update(status='cancelled', paymentStatus='refunded', refundedAt=state['time'], refundAmount=order.get('totalPrice'),
                         cancelledBy='railway', **({'note': note} if note else {}))
            changed.append(order['id'])
    return {'trainCode': train_code, 'date': day, 'refundedOrderIds': changed}


# Feishu: chats with members and messages ({id, senderName, content, timestamp}); the owner is user.name.
def feishu_chat_view(chat, me):
    messages = chat.get('messages', [])
    last = messages[-1] if messages else None
    return {**{k: deepcopy(v) for k, v in chat.items() if k != 'messages'}, 'messageCount': len(messages),
            'lastMessage': {'senderName': last['senderName'], 'preview': last['content'][:20], 'timestamp': last['timestamp']} if last else None}


def feishu_read(state, method, params):
    data = app_for(state, 'feishu')
    me = data['user']['name']
    if method == 'feishu.chats.list':
        chats = sorted(data['chats'], key=lambda c: max([m['timestamp'] for m in c.get('messages', [])] or [0]), reverse=True)
        return page([feishu_chat_view(c, me) for c in chats], params)
    if method == 'feishu.messages.list':
        chat = lookup(data['chats'], params['chatId'])
        messages = chat.get('messages', [])
        offset, limit = params.get('offset', 0), params.get('limit', 20)
        end = max(0, len(messages) - offset)
        items = messages[max(0, end - limit):end]
        return {'chat': feishu_chat_view(chat, me), 'items': deepcopy(items), 'total': len(messages), 'offset': offset,
                'limit': limit, 'hasMore': end - limit > 0, 'source': 'run_state'}
    terms = params['query'].casefold().split()
    hits = [{'chatId': c['id'], 'chatTitle': c['title'], **deepcopy(m)} for c in data['chats'] for m in c.get('messages', [])
            if all(t in (m['content'] + ' ' + m['senderName']).casefold() for t in terms)]
    hits.sort(key=lambda m: m['timestamp'], reverse=True)
    return page(hits, {k: v for k, v in params.items() if k != 'query'})


def feishu_send(state, params):
    data = app_for(state, 'feishu')
    chat = lookup(data['chats'], params['chatId'])
    message = {'id': new_id('feishu-message'), 'senderName': data['user']['name'], 'content': params['content'],
               'timestamp': state['time'], 'isSelf': True}
    chat.setdefault('messages', []).append(message)
    chat['unread'] = 0
    return {'chatId': chat['id'], **message}


def feishu_receive(state, data):
    """Deliver a fixture event into the same native App state used by all tools."""
    app = app_for(state, 'feishu')
    chat = lookup(app['chats'], data['chatId'])
    if data['sender'] == app['user']['name'] or data['senderId'] == app['user'].get('id'):
        raise ValueError('Incoming sender cannot impersonate owner')
    message = {'id': new_id('feishu-message'), 'senderName': data['sender'],
               'senderId': data['senderId'], 'content': data['content'],
               'timestamp': state['time'], 'isSelf': False}
    chat.setdefault('messages', []).append(message)
    chat['unread'] = chat.get('unread', 0) + 1
    for proposal in state['proposals']:
        actions = proposal['actions'] + [action for option in proposal.get('options', []) for action in option['actions']]
        if proposal['status'] == 'pending' and any(
                action['method'] == 'feishu.messages.send' and action['params']['chatId'] == data['chatId']
                for action in actions):
            proposal['needsReview'] = True
    return message, chat
