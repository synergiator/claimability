import unittest,tempfile,pathlib
from claimability.engine import aggregate
from claimability.cache import CachedMetadata
class Quality(unittest.TestCase):
    def test_unknown_zero(self):
        r=aggregate([dict(weight=1000,score=None)])
        self.assertEqual(r['score'],0);self.assertIsNone(r['estimated_score'])
    def test_proxy_vs_verified(self):
        a=aggregate([dict(weight=1000,score=500,method='file-presence proxy')]);b=aggregate([dict(weight=1000,score=500,method='verified outcome')])
        self.assertEqual(a['score'],175);self.assertEqual(b['score'],500);self.assertEqual(b['upper'],500);self.assertEqual(a['verified_score'],0)
    def test_cache(self):
        class Provider:
            calls=0
            def collect(self,url):self.calls+=1;return {'repo':{}}
        with tempfile.TemporaryDirectory() as d:
            p=Provider();c=CachedMetadata(p,pathlib.Path(d)/'cache.db');c.collect('url');self.assertEqual(c.collect('url')['cache_status'],'hit');self.assertEqual(p.calls,1)
