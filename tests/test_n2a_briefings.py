from copy import deepcopy
import unittest
from n2a_service import briefings


class BriefingTests(unittest.TestCase):
    def setUp(self):
        self.state = {'time':1793952000000, 'calendarEvents':[{'id':'c','title':'Meeting','startTs':10,'endTs':20}], 'followups':[]}
        self.turn = {'id':'t'}
        self.params = dict(key='meeting', expectedVersion=0, domain='work', title='Meeting', conclusion='A plan', basis='Calendar', next='Await reply', validUntil='2026-11-06T23:00:00+08:00', sources=[{'kind':'calendar','id':'c'}])

    def test_idempotent_and_version_guarded(self):
        a = briefings.upsert(self.state,self.turn,self.params)
        self.assertEqual(briefings.upsert(self.state,self.turn,self.params),a)
        with self.assertRaisesRegex(ValueError,'version changed'):
            briefings.upsert(self.state,self.turn,{**self.params,'conclusion':'Changed'})
        b = briefings.upsert(self.state,self.turn,{**self.params,'expectedVersion':1,'conclusion':'Changed'})
        self.assertEqual(b['version'],2)

    def test_sources_and_expiry_invalidate_without_rewriting(self):
        briefings.upsert(self.state,self.turn,self.params)
        before=deepcopy(self.state['briefings'])
        self.assertFalse(briefings.project(self.state)[0]['stale'])
        self.state['calendarEvents'][0]['startTs']=11
        self.assertTrue(briefings.project(self.state)[0]['stale'])
        self.assertEqual(self.state['briefings'],before)
        self.state['calendarEvents'][0]['startTs']=10
        self.state['time']=before[0]['validUntil']+1
        self.assertTrue(briefings.project(self.state)[0]['stale'])

    def test_missing_sources_and_invented_followup_rejected_atomically(self):
        before=deepcopy(self.state)
        for update in [{'sources':[{'kind':'calendar','id':'missing'}]}, {'followupId':'invented'}, {'expectedVersion':True}]:
            with self.assertRaises(ValueError):
                briefings.upsert(self.state,self.turn,{**self.params,**update})
            self.assertEqual(self.state,before)

    def test_no_action_or_notification_side_effects(self):
        before=deepcopy(self.state)
        briefings.upsert(self.state,self.turn,self.params)
        self.assertEqual({k:v for k,v in self.state.items() if k!='briefings'},before)


if __name__=='__main__': unittest.main()
