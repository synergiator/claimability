"""Adapters deliberately avoid assuming undocumented grepai CLI contracts."""
import subprocess, pathlib, json, os, urllib.request
from typing import Protocol
class Source(Protocol):
    def acquire(self,url:str)->pathlib.Path: ...
class Index(Protocol):
    def prepare(self,path:pathlib.Path)->None: ...
    def search(self,path:pathlib.Path,query:str)->list: ...
class Inference(Protocol):
    def evaluate(self,prompt:str)->dict: ...
class GitSource:
    def __init__(self,root,refresh=False): self.root=pathlib.Path(root); self.refresh=refresh
    def acquire(self,url):
        import hashlib
        local=pathlib.Path(url)
        if local.is_dir(): return local.resolve()
        if not url.startswith('https://'): raise ValueError('Only HTTPS URLs or local paths supported')
        target=self.root/hashlib.sha256(url.encode()).hexdigest()[:20]
        self.root.mkdir(parents=True,exist_ok=True)
        if not target.exists(): subprocess.run(['git','clone','--depth=1','--no-tags','--',url,str(target)],check=True,timeout=300)
        elif self.refresh:
            if subprocess.check_output(["git","-C",str(target),"status","--porcelain"],timeout=30).strip(): raise RuntimeError("Refusing to refresh dirty checkout")
            subprocess.run(["git","-C",str(target),"pull","--ff-only"],check=True,timeout=300)
        return target.resolve()
class GrepAIIndex:
    def __init__(self):
        self.command=os.getenv('GREPAI_ADAPTER')
    def call(self,action,path,query=''):
        if not self.command: raise RuntimeError('Configure GREPAI_ADAPTER executable implementing JSON stdin/stdout protocol')
        r=subprocess.run([self.command],input=json.dumps(dict(action=action,path=str(path),query=query)),text=True,capture_output=True,check=True,timeout=60)
        return json.loads(r.stdout)
    def prepare(self,path): self.call('index',path)
    def search(self,path,query): return self.call('search',path,query)['results']
class OpenAIInference:
    def evaluate(self,prompt):
        # Conservative byte-based input bound; no automatic retries.
        if len(prompt.encode())>4000: raise ValueError('Input budget exceeded')
        body=dict(model=os.environ['OPENAI_MODEL'],messages=[dict(role='user',content=prompt)],max_completion_tokens=500,response_format={'type':'json_object'})
        req=urllib.request.Request('https://api.openai.com/v1/chat/completions',data=json.dumps(body).encode(),headers={'Authorization':'Bearer '+os.environ['OPENAI_API_KEY'],'Content-Type':'application/json'})
        with urllib.request.urlopen(req,timeout=60) as r: result=json.load(r)
        return dict(result=json.loads(result['choices'][0]['message']['content']),usage=result.get('usage',{}))
