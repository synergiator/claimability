import pathlib,json,subprocess,datetime,statistics
CRITERIA=pathlib.Path(__file__).parent.parent/'config/criteria.json'
def assess(path,criteria=None,metadata=None):
    criteria=criteria or json.loads(CRITERIA.read_text()); metadata=metadata or {}
    def git(*args): return subprocess.check_output(['git','-C',str(path),*args],timeout=30).decode(errors='replace')
    names=[x.lower() for x in git('ls-files','-z').split('\0') if x]; evidence={}
    def put(key,fraction,detail,method='deterministic proxy'):
        evidence[key]=(max(0,min(1,fraction)),detail,method)
    def presence(key,predicate):
        matches=[x for x in names if predicate(x)]
        if matches: put(key,.5,matches[:5],'file-presence proxy')
    presence('A07',lambda x:x.split('/')[-1].startswith('contributing'))
    presence('C01',lambda x:x.endswith(('dockerfile','flake.lock','gradlew','mvnw','package-lock.json','uv.lock')))
    presence('C02',lambda x:x.startswith(('tests/','test/')) or '/src/test/' in x or x.endswith('_test.go'))
    presence('C04',lambda x:'mutation' in x or 'pitest' in x)
    presence('C05',lambda x:'integration-test' in x or 'tests/integration/' in x)
    presence('C06',lambda x:x.startswith('.github/workflows/') or x in ('.gitlab-ci.yml','jenkinsfile'))
    presence('C07',lambda x:'provenance' in x or 'attestation' in x)
    presence('D04',lambda x:x.endswith(('.proto','.graphql')) or 'openapi.' in x)
    presence('D07',lambda x:x.startswith('docs/') or x=='readme.md')
    presence('G04',lambda x:x.endswith(('dockerfile','flake.lock','package-lock.json','uv.lock')))
    presence('H04',lambda x:x.split('/')[-1].startswith('governance'))
    presence('H05',lambda x:x.split('/')[-1] in ('license','license.md','license.txt','copying'))
    now=datetime.datetime.now(datetime.timezone.utc)
    def date(s): return datetime.datetime.fromisoformat(s.replace('Z','+00:00'))
    try:
        age=max(0,(now-date(git('log','-1','--format=%cI').strip())).days); put('H01',max(0,1-age/365),{'commit_age_days':age})
    except (ValueError,subprocess.SubprocessError): pass
    repo=metadata.get('repo',{}); gates=[]
    if repo.get('archived') or repo.get('disabled'): gates.append('archived_or_disabled')
    license_id=(repo.get('license') or {}).get('spdx_id')
    if license_id and license_id!='NOASSERTION': put('H05',1,{'spdx':license_id},'GitHub licence identification; not legal approval')
    pulls=[p for p in metadata.get('pulls',[]) if p.get('author_association') in ('NONE','FIRST_TIMER','FIRST_TIME_CONTRIBUTOR','CONTRIBUTOR') and p.get('user',{}).get('type')!='Bot' and not p.get('user',{}).get('login','').endswith('[bot]')]
    if len(pulls)>=10:
        merged=[p for p in pulls if p.get('merged_at')]; put('A01',len(merged)/len(pulls),{'merged':len(merged),'sample':len(pulls)},'closed external PR sample')
        if merged:
            days=statistics.median((date(p['merged_at'])-date(p['created_at'])).total_seconds()/86400 for p in merged); put('A03',1/(1+days/14),{'median_days':days,'sample':len(merged)})
    issues=[i for i in metadata.get('issues',[]) if 'pull_request' not in i]
    bugs=[i for i in issues if not i.get('assignees') and any('bug' in l.get('name','').lower() for l in i.get('labels',[]))]
    if bugs: put('B01',min(.7,len(bugs)/20),{'candidate_count':len(bugs),'urls':[i.get('html_url') for i in bugs[:5]]},'unassigned bug candidates, actionability unverified')
    if metadata.get('releases'):
        age=max(0,(now-date(metadata['releases'][0]['published_at'])).days); put('H02',max(0,1-age/365),{'latest_release_age_days':age})
    rows=[]
    for c in criteria:
        e=evidence.get(c['id']); rows.append(dict(c,score=round(c['weight']*e[0],3) if e else None,evidence=e[1] if e else [],method=e[2] if e else 'unresolved'))
    result=aggregate(rows); result.update(gate_status='failed' if gates else 'unverified',gate_failures=gates,metadata_errors=metadata.get('errors',{}))
    if gates: result['status']='rejected'
    return result

QUALITY = {'file-presence proxy': .35, 'deterministic proxy': .60,
           'closed external PR sample': .70, 'semantic estimate': .45,
           'unassigned bug candidates, actionability unverified': .45,
           'GitHub licence identification; not legal approval': .85,
           'verified outcome': 1.0}

def aggregate(rows):
    """Conservative evidence credit; bounds are policy envelopes, not statistical CIs."""
    import math
    total=sum(r['weight'] for r in rows)
    if total<=0: raise ValueError('positive total weight required')
    low=upper=observed=covered=quality_weight=verified=0
    enriched=[]
    for row in rows:
        r=dict(row); w=r['weight']; x=r['score']
        if w<=0: raise ValueError('positive criterion weight required')
        q=0 if x is None else QUALITY.get(r.get('method'), .5)
        if x is not None:
            if not math.isfinite(x) or not 0<=x<=w: raise ValueError('invalid criterion score')
            covered+=w; observed+=x; quality_weight+=w*q
            if q==1: verified+=x
        credit=(x or 0)*q; ceiling=credit+w*(1-q)
        low+=credit; upper+=ceiling
        r.update(quality=q,credited_score=credit,possible_upper=ceiling); enriched.append(r)
    estimate=observed/covered*total if covered else None
    return dict(score=round(low,3),verified_score=verified,estimated_score=round(estimate,3) if estimate is not None else None,
                lower=round(low,3),upper=round(upper,3),coverage=covered/total,confidence=quality_weight/total,
                status='below_threshold' if upper<.6*total else 'unresolved',criteria=enriched,gate_status='unverified',llm_calls=0,
                scoring_version='0.5',estimate_method='observed-weight extrapolation; not calibrated')
