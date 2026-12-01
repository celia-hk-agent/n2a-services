"""Fixture-backed external observations.
No network access, trading, background scanner or inferred execution authority.
"""
from copy import deepcopy
from datetime import datetime
from pathlib import Path
import json
import math
from jsonschema import Draft202012Validator, FormatChecker

SCHEMA = Path(__file__).resolve().parents[1] / 'task_packages/schemas/observations.schema.json'

def ts(value):
    return int(datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()*1000)

def validate_snapshot(row, now):
    Draft202012Validator(json.loads(SCHEMA.read_text())['$defs']['snapshot'], format_checker=FormatChecker()).validate(row)
    if ts(row['observedAt']) > now or ts(row['validUntil']) <= ts(row['observedAt']):
        raise ValueError('Observation dates are inconsistent')
    d=row['data']
    if row['kind']=='portfolio':
        if any(not math.isfinite(float(v)) for p in d['positions'] for v in (p['value'],p['previousValue'])):
            raise ValueError('Portfolio values must be finite')
        if len({p['id'] for p in d['positions']})!=len(d['positions']):
            raise ValueError('Duplicate portfolio position')
    if row['kind']=='news' and len({item['id'] for g in d['lists'] for item in g['items']}) != sum(len(g['items']) for g in d['lists']):
        raise ValueError('News stories require unique IDs across lists')
    if row['kind']=='build' and d['passed']>d['total']:
        raise ValueError('Passed tests exceed total')
    return deepcopy(row)

def receive(state,row):
    value=validate_snapshot(row,state['time'])
    previous=next((x for x in state.get('observations',[]) if x['id']==row['id']),None)
    if previous and ts(value['observedAt'])<=ts(previous['observedAt']):
        raise ValueError('Observation must be newer than the previous version')
    value['version']=(previous['version'] if previous else 0)+1
    if previous: previous.clear();previous.update(value)
    else: state.setdefault('observations',[]).append(value)
    return value

def initial(rows,now):
    state={'time':now,'observations':[]}
    if len({r['id'] for r in rows})!=len(rows): raise ValueError('Duplicate observation IDs')
    for row in rows: receive(state,row)
    return state['observations']

def project(state):
    return [{**deepcopy(r),'stale':state['time']>=ts(r['validUntil'])} for r in state.get('observations',[])]
