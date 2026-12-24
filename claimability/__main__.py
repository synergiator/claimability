import argparse,json,importlib,os,pathlib
from .providers import GitSource,GrepAIIndex,OpenAIInference
from .engine import assess
from .adaptive import acquire
from .metadata import GitHubMetadata
from .cache import CachedMetadata
from .operations import revision,eligibility,opportunities,CommandSource

def load(spec,default):
    if not spec:return default
    module,name=spec.split(':',1);return getattr(importlib.import_module(module),name)()
def main():
    p=argparse.ArgumentParser();p.add_argument('url');p.add_argument('--cache',default='.repos');p.add_argument('--refresh',action='store_true');p.add_argument('--source-provider');p.add_argument('--index-provider');p.add_argument('--index',action=argparse.BooleanOptionalAction,default=True);p.add_argument('--offline',action='store_true');p.add_argument('--metadata-provider');p.add_argument("--semantic",action="store_true");p.add_argument("--budget",type=int,default=4000);p.add_argument("--max-calls",type=int,default=3);p.add_argument("--inference-provider");p.add_argument("--metadata-cache");p.add_argument("--cache-ttl",type=int,default=3600);a=p.parse_args()
    if a.budget<0 or a.max_calls<0: p.error("budgets must be nonnegative")
    if a.offline and a.semantic: p.error("semantic inference unavailable in offline mode")
    if a.offline and (not pathlib.Path(a.url).is_dir() or a.source_provider or a.refresh): p.error("offline requires an existing local checkout and no external source or refresh")
    if a.offline: a.index=False
    source=CommandSource() if os.getenv("SYNERGIATOR_SOURCE_ADAPTER") and not a.offline else GitSource(a.cache,refresh=a.refresh)
    path=load(a.source_provider,source).acquire(a.url)
    rev=revision(path)
    provider=load(a.metadata_provider,GitHubMetadata())
    if a.metadata_cache: provider=CachedMetadata(provider,a.metadata_cache,a.cache_ttl)
    metadata={} if a.offline else provider.collect(a.url)
    result=assess(path,metadata=metadata);result['local_path']=str(path);result['metadata_cache_status']=metadata.get('cache_status','disabled')
    gate=eligibility(metadata);result['eligibility']=gate;result['gate_status']=gate['status'];result['gate_failures']=gate['failures'];result['revision']=rev;result['opportunities']=opportunities(metadata)
    if gate['status']=='failed': result['status']='rejected'
    if a.index and result['status'] not in ('rejected','below_threshold'):
        try:
            index=load(a.index_provider,GrepAIIndex());index.prepare(path);result['index_status']='ready'
            if a.semantic: acquire(result,path,index,load(a.inference_provider,OpenAIInference()),budget=a.budget,max_calls=a.max_calls)
        except Exception as e:result['index_status']='unavailable';result['index_error']=str(e)
    if revision(path)!=rev: raise RuntimeError("Repository changed during assessment")
    result["evidence_scope"]="working tree; not commit-pinned" if rev["dirty"] else "clean checkout at recorded commit; remote metadata is time-dependent"
    print(json.dumps(result,indent=2))
if __name__=='__main__':main()
