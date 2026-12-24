"""Opt-in persistent metadata cache; scope by credential digest, never store credentials."""
import hashlib,json,os,sqlite3,time
class CachedMetadata:
    def __init__(self, provider, path, ttl=3600):
        self.provider=provider; self.path=path; self.ttl=ttl
    def collect(self,url):
        key=hashlib.sha256((type(self.provider).__module__+':'+type(self.provider).__qualname__+'\0'+url+'\0'+os.getenv('GITHUB_TOKEN','')).encode()).hexdigest()
        with sqlite3.connect(self.path) as db:
            db.execute('create table if not exists metadata (key text primary key, ts real, payload text)')
            row=db.execute('select ts,payload from metadata where key=?',(key,)).fetchone()
            if row and 0<=time.time()-row[0]<self.ttl:
                return dict(json.loads(row[1]),cache_status='hit')
            data=self.provider.collect(url)
            if data and not data.get('errors'):
                db.execute('insert or replace into metadata values (?,?,?)',(key,time.time(),json.dumps(data)))
            return dict(data,cache_status='miss')
