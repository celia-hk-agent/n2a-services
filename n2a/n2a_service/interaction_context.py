"""Bounded client observations resolved against the current run, never authority."""
from copy import deepcopy


def capture_interaction(state, value):
    if not isinstance(value, dict) or set(value) - {'version', 'surface', 'modality', 'visibleNotificationIds', 'focusNotificationId', 'replyToTurnId'}:
        raise ValueError('Invalid interaction context')
    if type(value.get('version')) is not int or value['version'] != 1:
        raise ValueError('Unsupported interaction context version')
    if value.get('surface') not in {'lock_screen', 'notification_center', 'overview'}:
        raise ValueError('Invalid interaction surface')
    if value.get('modality') not in {'text', 'voice_transcription'}:
        raise ValueError('Invalid interaction modality')
    ids = value.get('visibleNotificationIds', [])
    if not isinstance(ids, list) or len(ids) > 12 or any(not isinstance(i, str) or not i or len(i) > 128 for i in ids) or len(ids) != len(set(ids)):
        raise ValueError('Invalid visible notification IDs')
    focus = value.get('focusNotificationId')
    if focus is not None and (not isinstance(focus, str) or not focus or len(focus) > 128):
        raise ValueError('Invalid focused notification')
    notes = {n['id']: n for n in state['notifications']}
    if any(i not in notes for i in ids) or focus is not None and focus not in notes:
        raise ValueError('Interaction source changed; review the screen and resend')
    captured = {'version': 1, 'surface': value['surface'], 'modality': value['modality'],
                'provenance': 'client_observation_not_authority', 'capturedAt': state['time'],
                'visibleNotifications': [deepcopy(notes[i]) for i in ids],
                'focusNotification': deepcopy(notes[focus]) if focus else None}
    parent = value.get('replyToTurnId')
    if parent is not None:
        if not isinstance(parent, str) or not parent or len(parent) > 128:
            raise ValueError('Invalid replyToTurnId')
        turn = next((t for t in state['turns'] if t['id'] == parent), None)
        entry = next((i for i in state['inbox'] if turn and i['id'] == turn.get('inputId') and i['kind'] == 'user_message'), None)
        if turn is None or entry is None:
            raise ValueError('Reply must reference a user-message turn in this run')
        captured['replyToTurnId'] = parent
        captured['replyTo'] = {'inputId': entry['id'], 'content': entry['content'], 'status': turn['status'],
                               'finalResponse': turn.get('finalResponse', ''),
                               'interactionResponse': deepcopy(turn.get('interactionResponse'))}
    return captured


def respond(state, turn, params):
    """A model-declared conversational disposition, not an execution receipt."""
    if set(params) != {'kind', 'text'} or params.get('kind') not in {'answer', 'clarification', 'waiting'}:
        raise ValueError('Invalid interaction response')
    text = params.get('text')
    if not isinstance(text, str) or not text.strip() or len(text) > 1000:
        raise ValueError('Interaction response must contain 1–1000 characters')
    entry = next((i for i in state['inbox'] if i['id'] == turn.get('inputId')), None)
    if not entry or entry['kind'] != 'user_message':
        raise ValueError('Interaction response requires a user-message turn (input.kind=user_message). For notification, user_decision, follow_up or checkin turns, use the final response; use agent.briefings.upsert for source-linked findings. No response was saved.')
    turn['interactionResponse'] = {'kind': params['kind'], 'text': text.strip()}
    return deepcopy(turn['interactionResponse'])
