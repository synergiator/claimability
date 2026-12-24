import unittest
from claimability.operations import eligibility,opportunities
class Operations(unittest.TestCase):
    def test_unknown(self): self.assertEqual(eligibility({})['status'],'unverified')
    def test_explicit_denial(self): self.assertEqual(eligibility({'verified_policy':{'ai_assistance':{'allowed':False,'evidence':'reviewed policy'}}})['status'],'failed')
    def test_no_evidence(self): self.assertEqual(eligibility({'verified_policy':{'ai_assistance':{'allowed':False}}})['status'],'unverified')
    def test_triage(self):
        r=opportunities({'issues':[{'labels':[{'name':'bug'}],'body':'steps to reproduce','title':'Example'}]});self.assertEqual(r[0]['triage_score'],75);self.assertFalse(r[0]['verified'])
