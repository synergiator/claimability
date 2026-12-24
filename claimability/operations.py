"""Operational evidence and conservative explicit eligibility decisions."""
import subprocess, pathlib, os, json

def revision(path):
    def git(*args):
        return subprocess.check_output(['git','-C',str(path),*args],timeout=30,text=True).strip()
    return {'commit':git('rev-parse','HEAD'),'dirty':bool(git('status','--porcelain','--untracked-files=normal'))}

def eligibility(metadata):
    repo=metadata.get('repo',{}); policy=metadata.get('verified_policy',{})
    # Only trusted metadata providers may supply reviewed policy decisions.
    checks={'active':False if repo.get('archived') or repo.get('disabled') else True if repo.get('archived') is False and repo.get('disabled') is False else None}
    for key in ('acceptable_license','external_contributions','ai_assistance','public_evidence'):
        item=policy.get(key,{})
        checks[key]=item['allowed'] if type(item.get('allowed')) is bool and item.get('evidence') else None
    return {'checks':checks,'status':'failed' if False in checks.values() else 'passed' if all(v is True for v in checks.values()) else 'unverified','failures':[k for k,v in checks.items() if v is False]}

def opportunities(metadata):
    result=[]
    for issue in metadata.get('issues',[]):
        if 'pull_request' in issue or issue.get('assignees'): continue
        labels={x.get('name','').lower() for x in issue.get('labels',[])}
        body=issue.get('body') or ''; signals={'bug_label':any('bug' in x for x in labels),'reproduction_hint':any(x in body.lower() for x in ('steps to reproduce','reproducer','minimal reproduction')),'help_wanted':'help wanted' in labels}
        if not any(signals.values()): continue
        result.append({'url':issue.get('html_url'),'title':issue.get('title'),'triage_score':40*signals['bug_label']+35*signals['reproduction_hint']+25*signals['help_wanted'],'signals':signals,'verified':False})
    return sorted(result,key=lambda x:-x['triage_score'])[:20]

class CommandSource:
    def acquire(self,url):
        command=os.environ['SYNERGIATOR_SOURCE_ADAPTER']
        response=subprocess.run([command],input=json.dumps({'url':url}),text=True,capture_output=True,check=True,timeout=300)
        path=pathlib.Path(json.loads(response.stdout)['path']).resolve()
        revision(path)
        return path
