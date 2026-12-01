"""Run-scoped call tools: private NPC dialogue or the explicitly enabled operator-serviced real-phone mailbox."""
from copy import deepcopy
import re
import time
import uuid

from . import voice, npcs

MEDIA_METHODS = {'gallery.media.inspect', 'contacts.calls.listen', 'contacts.calls.speak',
                 'contacts.calls.hangup', 'contacts.calls.answer', 'contacts.audio.synthesize', 'contacts.audio.transcribe'}


def normalize(number):
    value = re.sub(r'[\s()+-]', '', number)
    return value[2:] if value.startswith('86') and len(value) == 13 else value


def route(state, number):
    from .phone_numbers import hong_kong_number
    hong_kong_number(number)
    match=next((r for r in state.get('phoneRoutes',[]) if npcs.same_number(r['number'],number)),None)
    if state.get('realPhoneEnabled') or (match and match['transport']=='twilio-human'):
        return {'number':number,'transport':'twilio-human'}
    raise ValueError('真实电话服务未启用。')


def start(state, log):
    route(state,log['number'])
    calls=state.setdefault('telephony',{}).setdefault('calls',[])
    if any(c['status'] in {'ringing','connected'} for c in calls):
        raise ValueError('Finish the active call before dialing again')
    call={**deepcopy(log),'status':'ringing','transport':'twilio-human','messages':[],'operations':{},
          'notice':'真人电话 · Twilio 语音',
          'commands':[{'id':log['id']+'/dial','callId':log['id'],'operation':'dial','number':log['number']}]}
    calls.append(call)
    return call


def active(bundle, call_id, turn_id, role):
    state, config = bundle['state'], bundle['configuration']
    turn = next((t for t in state['turns'] if t['id'] == turn_id and t['status'] == 'running'), None)
    if state['phase'] not in {'running', 'playground'} or not turn or ((turn.get('worker') == 'mock') != (role == 'mock')):
        raise PermissionError('Media operations require the active, owned Agent turn')
    if time.time()*1000 > turn['startedAt'] + config['task']['execution']['agentTurnTimeoutMs']:
        raise ValueError('Agent turn expired during media processing')
    call = next((c for c in state.get('telephony', {}).get('calls', []) if c['id'] == call_id), None)
    return state, config, call


def perform(runtime, run_id, method, params, role, turn_id):
    from . import phone
    phone.validate(params, phone.METHODS[method]['parameters'])
    if method.startswith('contacts.calls.'):
        with runtime.lock:
            _, _, call = active(runtime.store(run_id).load(), params['callId'], turn_id, role)
            real = call and call.get('transport') == 'twilio-human'
        if real:
            from .real_telephony import perform as real_perform
            return real_perform(runtime, run_id, method, params, role, turn_id)
        raise ValueError('Only real phone calls are available')
    with runtime.lock:
        bundle = runtime.store(run_id).load()
        state, _, _ = active(bundle, None, turn_id, role)
        if method == 'gallery.media.inspect':
            node = phone.lookup(state['phoneApps']['file_manager']['nodes'], phone.safe_path(params['path']), 'path')
            image_uri = node.get('uri', '')
    if method == 'gallery.media.inspect':
        result = {'path': params['path'], 'text': voice.inspect_image(image_uri, params.get('question', '描述照片并读出其中的联系电话。')),
                  'source': 'image-pixels', 'provider': 'vision-model'}
    elif method == 'contacts.audio.transcribe': result = voice.transcribe(params['audioDataUrl'])
    else: result = {'audio': voice.synthesize_audio(params['text'], voice_name=params.get('voice'))}
    with runtime.lock, runtime.store(run_id).transaction() as (bundle, state, config):
        active(bundle, None, turn_id, role)
        runtime.sync_clock(state)
        if method == 'gallery.media.inspect': state.setdefault('mediaInspections', []).append(deepcopy(result))
        if method == 'contacts.audio.synthesize':
            media_id = uuid.uuid4().hex
            state.setdefault('speechMedia', []).append({'id': media_id, **result['audio']})
            result = {'audioId': media_id, 'provider': result['audio']['provider'], 'text': params['text']}
        runtime.audit(bundle, state, method, {'callId': params.get('callId'), 'source': result.get('transcriptSource')}, role)
        state['revision'] += 1
    return result
