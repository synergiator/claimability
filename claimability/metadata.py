"""Bounded, optional GitHub REST metadata collection; no repository code execution."""
import json, os, re, urllib.request, urllib.parse
class GitHubMetadata:
    def collect(self,url):
        m=re.fullmatch(r'https://github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?/?',url)
        if not m: return {}
        base='https://api.github.com/repos/'+ '/'.join(m.groups())
        headers={'Accept':'application/vnd.github+json','User-Agent':'synergiator-claimability'}
        if os.getenv('GITHUB_TOKEN'): headers['Authorization']='Bearer '+os.environ['GITHUB_TOKEN']
        out={}; errors={}
        for key,suffix in [('repo',''),('pulls','/pulls?state=closed&per_page=100'),('issues','/issues?state=open&per_page=100'),('releases','/releases?per_page=10')]:
            try:
                with urllib.request.urlopen(urllib.request.Request(base+suffix,headers=headers),timeout=15) as r: out[key]=json.load(r)
            except Exception as e: errors[key]=str(e)
        out['errors']=errors; return out
