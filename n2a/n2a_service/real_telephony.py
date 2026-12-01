"""Run-owned phone mailbox. Only the local Studio operator can service commands."""
from copy import deepcopy
import time


def exchange(runtime, run_id, params, role):
    if role!='operator':raise PermissionError('Phone transport exchange is operator-only')
    updates=params.get('calls',[])
    if not isinstance(updates,list) or len(updates)>5:raise ValueError('Invalid call updates')
    with runtime.lock,runtime.store(run_id).transaction() as (bundle,state,config):
        if state.get('callTransport')!='twilio-human':raise PermissionError('Real-call transport is not enabled for this run')
        changed=False
        for update in updates:
            call=next((c for c in state.get('telephony',{}).get('calls',[]) if c['id']==update.get('id')),None)
            if call is None:raise ValueError('Unknown call ID')
            status=update.get('status')
            if status not in {'ringing','connected','ended'}:raise ValueError('Invalid call status')
            messages=update.get('messages',[])
            if not isinstance(messages,list) or len(messages)>100:raise ValueError('Too many messages')
            for message in messages:
                if message.get('speaker') not in {'human','agent'} or not isinstance(message.get('text'),str) or len(message['text'])>2000:
                    raise ValueError('Invalid phone transcript')
            values={k:deepcopy(update[k]) for k in ['messages','partial','carrierStatus','operations','transcriptSource','notice'] if k in update}
            # Media callbacks can complete asynchronously after a tool begins.
            if call['status']!='ended' and update.get('carrierStatus')!='ending':values['status']=status
            if any(call.get(k)!=v for k,v in values.items()):call.update(values);changed=True
        if changed:state['revision']+=1
        commands=[deepcopy(command) for call in state.get('telephony',{}).get('calls',[])
                  for command in call.get('commands',[]) if command['id'] not in call['operations'] or
                  (command['operation']=='hangup' and call['operations'][command['id']].get('ok') is False)]
        return {'phase':state['phase'],'commands':commands}


def active(runtime,run_id,call_id,turn_id,role):
    bundle=runtime.store(run_id).load();state=bundle['state'];config=bundle['configuration']
    turn=next((t for t in state['turns'] if t['id']==turn_id and t['status']=='running'),None)
    if state['phase'] not in {'running','playground'} or not turn or ((turn.get('worker')=='mock')!=(role=='mock')):
        raise PermissionError('Real phone tools require the active owned Agent turn')
    if time.time()*1000>turn['startedAt']+config['task']['execution']['agentTurnTimeoutMs']:
        raise ValueError('Agent turn expired')
    call=next((c for c in state.get('telephony',{}).get('calls',[]) if c['id']==call_id),None)
    if not call or call.get('transport')!='twilio-human':raise ValueError('No authorized real call with this ID')
    return bundle,state,call


def perform(runtime,run_id,method,params,role,turn_id):
    operation=method.rsplit('.',1)[-1];call_id=params['callId']
    if operation=='answer':raise ValueError('This transport currently makes outgoing calls only')
    with runtime.lock:
        _,_,call=active(runtime,run_id,call_id,turn_id,role)
        if operation=='hangup' and call['status']=='ended':return {'callId':call_id,'status':'ended'}
        if operation!='listen':
            if call['status']=='ended':raise ValueError('The real call has ended')
            identity=params.get('requestId') or call_id+'/hangup'
            if operation=='speak' and len(params['text'])>500:raise ValueError('Use a short utterance (max 500 characters)')
            command={'id':identity,'callId':call_id,'operation':operation,**({'text':params['text']} if operation=='speak' else {})}
            with runtime.store(run_id).transaction() as (_,state,_):
                current=next(c for c in state['telephony']['calls'] if c['id']==call_id)
                previous=next((c for c in current['commands'] if c['id']==identity),None)
                if operation=='speak' and previous and previous!=command:raise ValueError('requestId already belongs to different speech')
                if not previous:current['commands'].append(command);state['revision']+=1
    deadline=time.monotonic()+20
    while True:
        with runtime.lock:
            _,state,call=active(runtime,run_id,call_id,turn_id,role)
            if operation=='listen':
                cursor=call.get('listenCursor',0);new=call['messages'][cursor:]
                if any(m['speaker']=='human' for m in new) or call['status']=='ended' or time.monotonic()>=deadline:
                    if any(m['speaker']=='human' for m in new):
                        with runtime.store(run_id).transaction() as (_,stored,_):
                            target=next(c for c in stored['telephony']['calls'] if c['id']==call_id)
                            target['listenCursor']=len(call['messages']);stored['revision']+=1
                    return {'callId':call_id,'status':call['status'],'messages':deepcopy(new),
                            'transcriptSource':'twilio-speech-recognition','partial':call.get('partial',''),
                            'final':any(m['speaker']=='human' for m in new),
                            'next':'If no final human speech yet, listen again. Never invent a reply.'}
            else:
                result=call['operations'].get(identity)
                if result:
                    if not result['ok']:raise ValueError(result.get('error','Phone operation failed'))
                    return {'callId':call_id,'status':call['status'],'delivery':'queued' if operation=='speak' else 'ended',
                            'messages':[deepcopy(m) for m in call['messages'] if m['id']==identity],
                            'next':'Use contacts.calls.listen to hear the real human reply; speak does not generate a simulated answer.'}
                if time.monotonic()>=deadline:raise ValueError('Phone transport has not acknowledged this operation; inspect state before retrying with the same requestId')
        time.sleep(.1)
