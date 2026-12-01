"""Calendar fixtures and unified operations on the authoritative phone state."""
from copy import deepcopy
from datetime import datetime, timezone
import uuid


def obj(properties, required=()):
    return {'type': 'object', 'properties': properties, 'required': list(required), 'additionalProperties': False}


IDENTITY = {'type': 'string', 'minLength': 1, 'maxLength': 200, 'pattern': r'\S'}
DATE_TIME = {'type': 'string', 'format': 'date-time'}
FIELDS = {
    'title': {'type': 'string', 'minLength': 1, 'maxLength': 300, 'pattern': r'\S'},
    'type': {'enum': ['event', 'birthday', 'anniversary', 'countdown']},
    'description': {'type': 'string', 'maxLength': 10000},
    'location': {'type': 'string', 'maxLength': 1000},
    'allDay': {'type': 'boolean'},
    'startAt': DATE_TIME,
    'endAt': DATE_TIME,
    'reminderMinutesBefore': {'type': ['integer', 'null'], 'minimum': 0, 'maximum': 10080},
    'alarmEnabled': {'type': 'boolean'},
    'color': {'type': 'string', 'maxLength': 100},
}
EVENT_SCHEMA = obj({'id': IDENTITY, **FIELDS}, ['id', 'title', 'startAt', 'endAt'])
ACTION_PARAMS = {
    'calendar.events.create': obj(FIELDS, ['title', 'startAt', 'endAt']),
    'calendar.events.update': obj({'id': IDENTITY,
                                  'patch': {**obj(FIELDS), 'minProperties': 1}},
                                 ['id', 'patch']),
}
READ_PARAMS = {
    'calendar.events.list': obj({'startAt': DATE_TIME, 'endAt': DATE_TIME}),
    'calendar.events.get': obj({'id': IDENTITY}, ['id']),
}


def validate(value, schema):
    # Metadata is also imported by the model-side plugin, which never validates phone state.
    from jsonschema import Draft202012Validator, FormatChecker, ValidationError
    try:
        Draft202012Validator(schema, format_checker=FormatChecker()).validate(value)
    except ValidationError as error:
        raise ValueError('Invalid calendar parameters: ' + error.message) from error


def timestamp(value):
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        raise ValueError('Calendar times require a timezone')
    return int(parsed.timestamp() * 1000)


def normalize_event(event):
    validate(event, EVENT_SCHEMA)
    result = deepcopy(event)
    # Legacy task packages may contain this metadata; the phone has one calendar.
    result.pop('calendarAccount', None)
    result['startTs'] = timestamp(result.pop('startAt'))
    result['endTs'] = timestamp(result.pop('endAt'))
    if result['endTs'] <= result['startTs']:
        raise ValueError('Calendar end must be after start')
    result.setdefault('type', 'event')
    result.setdefault('allDay', False)
    return result


def find_event(state, params):
    event = next((event for event in state.get('calendarEvents', [])
                  if event['id'] == params['id']), None)
    if event is None:
        raise ValueError('Calendar event not found')
    return event


def read(state, method, params):
    validate(params, READ_PARAMS[method])
    if method == 'calendar.events.get':
        return deepcopy(find_event(state, params))
    start = timestamp(params['startAt']) if 'startAt' in params else None
    end = timestamp(params['endAt']) if 'endAt' in params else None
    if start is not None and end is not None and end <= start:
        raise ValueError('Calendar query end must be after start')
    events = [event for event in state.get('calendarEvents', [])
              if (start is None or event['endTs'] > start)
              and (end is None or event['startTs'] < end)]
    return deepcopy(sorted(events, key=lambda event: (event['startTs'], event['id'])))


def prepare_action(state, method, params):
    """Validate both at proposal time and again against current state at execution."""
    validate(params, ACTION_PARAMS[method])
    if method == 'calendar.events.create':
        return normalize_event({'id': 'new-event', **params})
    event = deepcopy(find_event(state, params))
    for source, target in [('startTs', 'startAt'), ('endTs', 'endAt')]:
        event[target] = datetime.fromtimestamp(event.pop(source) / 1000, timezone.utc).isoformat()
    event.update(deepcopy(params['patch']))
    return normalize_event(event)


def action(state, method, params):
    event = prepare_action(state, method, params)
    if method == 'calendar.events.create':
        event['id'] = 'calendar-' + uuid.uuid4().hex
        state.setdefault('calendarEvents', []).append(event)
    else:
        current = find_event(state, params)
        current.clear()
        current.update(event)
    return deepcopy(event)
