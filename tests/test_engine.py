import unittest,json
from claimability.engine import aggregate,CRITERIA
class Test(unittest.TestCase):
    def test_weights(self): self.assertEqual(sum(r['weight'] for r in json.loads(CRITERIA.read_text())),1000)
    def test_unknown(self):
        r=aggregate([dict(weight=1000,score=None)])
        self.assertEqual((r['lower'],r['upper'],r['coverage']),(0,1000,0))
    def test_bounds(self):
        r=aggregate([dict(weight=800,score=100),dict(weight=200,score=None)])
        self.assertEqual((r['lower'],r['upper'],r['status']),(50,650,'unresolved'))
    def test_local_and_gate(self):
        import tempfile,subprocess,pathlib
        from claimability.engine import assess
        with tempfile.TemporaryDirectory() as d:
            subprocess.run(['git','init','-q',d],check=True)
            pathlib.Path(d,'CONTRIBUTING.md').write_text('test')
            subprocess.run(['git','-C',d,'add','.'],check=True)
            subprocess.run(['git','-C',d,'-c','user.name=Test','-c','user.email=test@example.com','commit','-qm','fixture'],check=True)
            r=assess(d,metadata={'repo':{'archived':True}})
            self.assertEqual(r['status'],'rejected')
            self.assertEqual(next(x for x in r['criteria'] if x['id']=='A07')['score'],7.5)
