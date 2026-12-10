"""Fixture observations are versioned sources, never execution permissions."""
from copy import deepcopy
from datetime import datetime, timezone
import json
from pathlib import Path
import unittest

from n2a_service import observations, briefings
import test_n2a_service as base

ROOT = Path(__file__).resolve().parents[1]


def iso(value):
    return datetime.fromtimestamp(value / 1000, timezone.utc).isoformat()


def build(at):
    return {'id': 'ci', 'kind': 'build', 'appId': 'github', 'title': 'Build status',
            'observedAt': iso(at), 'validUntil': iso(at + 60000), 'provenance': 'fixture',
            'data': {'project': 'demo', 'environment': 'test', 'commit': 'abc123',
                     'passed': 48, 'total': 52, 'status': 'running', 'owner': 'Build bot',
                     'artifact': 'test-report', 'next': 'Complete the remaining checks'}}


class ObservationContractTests(unittest.TestCase):
    setUp = base.RuntimeTests.setUp
    call = base.RuntimeTests.call
    state = base.RuntimeTests.state

    def test_empty_optional_source_keeps_existing_run_behavior(self):
        self.assertEqual(self.call('context.observations.list'), [])
        self.assertEqual(self.call('agent.briefings.list'), [])
        self.assertEqual(self.state()['proposals'], [])
        self.assertEqual(self.state()['notifications'], [])

    def test_event_uses_fixture_source_and_does_not_authorize_actions(self):
        self.run = self.runtime.create('meeting-task', debug=True)['runId']
        at = self.state()['time']
        receipt = self.call('debug.event', {'event': {'type': 'observation.receive', 'mode': 'notify',
                           'data': {'body': '48 of 52 checks passed', 'snapshot': build(at)}}})
        turn = self.call('agent.turn.next')
        rows = self.call('context.observations.list', {}, turn['turnId'], 'agent')
        self.assertEqual((rows[0]['version'], rows[0]['provenance']), (1, 'fixture'))
        self.assertEqual(turn['notification']['observationId'], rows[0]['id'])
        self.assertEqual(receipt['turnId'], turn['turnId'])
        before = deepcopy(self.state()['chats'])
        with self.assertRaises(PermissionError):
            self.call('wechat.messages.send', {'wxid': 'wxid_zhangwei', 'content': 'unapproved'}, turn['turnId'], 'agent')
        self.assertEqual(self.state()['chats'], before)
        self.assertEqual(self.state()['proposals'], [])

    def test_source_expiry_invalidates_brief_without_changing_it(self):
        at = self.state()['time']
        state = {'time': at, 'observations': observations.initial([build(at)], at)}
        briefings.upsert(state, {'id': 'turn'}, {'key': 'build', 'domain': 'work', 'expectedVersion': 0,
            'title': 'Build', 'conclusion': 'Checks remain', 'basis': '48 / 52', 'next': 'Wait for completion',
            'validUntil': iso(at + 120000), 'sources': [{'kind': 'observation', 'id': 'ci'}]})
        before = deepcopy(state['briefings'])
        state['time'] += 60000
        self.assertTrue(observations.project(state)[0]['stale'])
        self.assertTrue(briefings.project(state)[0]['stale'])
        self.assertEqual(state['briefings'], before)

    def test_invalid_or_older_snapshots_are_atomic(self):
        at = self.state()['time']
        state = {'time': at, 'observations': observations.initial([build(at)], at)}
        before = deepcopy(state)
        invalid = build(at)
        invalid['data']['passed'] = 53
        with self.assertRaises(ValueError): observations.receive(state, invalid)
        with self.assertRaises(ValueError): observations.receive(state, build(at))
        self.assertEqual(state, before)
        state['time'] += 1000
        self.assertEqual(observations.receive(state, build(at + 1000))['version'], 2)

    def test_inlined_schemas_match_canonical(self):
        from n2a_service.package import SCHEMAS
        schemas = SCHEMAS
        canonical = json.loads((schemas / 'observations.schema.json').read_text())['$defs']['snapshot']
        initial = json.loads((schemas / 'initial-state.schema.json').read_text())
        scenario = json.loads((schemas / 'scenario.schema.json').read_text())
        self.assertEqual(initial['properties']['observations']['items'], canonical)
        event = next(v for v in scenario['properties']['events']['items']['oneOf']
                     if v['properties']['type'].get('const') == 'observation.receive')
        self.assertEqual(event['properties']['data']['properties']['snapshot'], canonical)
