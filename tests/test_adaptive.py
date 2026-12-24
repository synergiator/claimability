import unittest
from claimability.adaptive import acquire
from claimability.engine import aggregate
class Index:
    def search(self,path,q): return [{'path':'CONTRIBUTING.md','text':'Example policy'}]
class Model:
    def evaluate(self,prompt): return {'result':{'fraction':.5,'evidence_index':0,'reason':'fixture'}}
class Tests(unittest.TestCase):
    def fixture(self): return aggregate([dict(id='A05',name='AI policy',weight=30,score=None),dict(id='B02',name='Reproduction',weight=30,score=None),dict(id='X',weight=940,score=580)])
    def test_budget(self):
        r=acquire(self.fixture(),'.',Index(),Model(),budget=0);self.assertEqual(r['llm_calls'],0)
    def test_scoring(self):
        r=acquire(self.fixture(),'.',Index(),Model(),max_calls=1);self.assertEqual(r['llm_calls'],1);self.assertEqual(r['lower'],296.75)
    def test_invalid(self):
        class Bad:
            def evaluate(self,prompt):return {'result':{'fraction':2,'evidence_index':0,'reason':'bad'}}
        r=acquire(self.fixture(),'.',Index(),Bad(),max_calls=1);self.assertEqual(r['lower'],290)
    def test_rejected(self):
        r=self.fixture();r['status']='rejected';self.assertEqual(acquire(r,'.',Index(),Model())['llm_calls'],0)
