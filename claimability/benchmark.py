"""Reproducible offline calibration controls; live runner uses existing CLI."""
import argparse,json,subprocess,sys,tempfile,pathlib
from .engine import assess
POOL={'cloudstack':'apache/cloudstack','kubernetes':'kubernetes/kubernetes','nova':'openstack/nova','airflow':'apache/airflow','opentofu':'opentofu/opentofu','ansible':'ansible/ansible','proxmox':'proxmox/pve-manager'}
POOL.update({r.split("/")[-1]:r for r in ["apache/ozone","apache/hadoop","apache/beam","apache/kafka","prometheus/prometheus","grafana/grafana","etcd-io/etcd","containerd/containerd","helm/helm","cilium/cilium","rook/rook","ceph/ceph","openstack/neutron","openstack/cinder","argoproj/argo-cd","fluxcd/flux2","kubevirt/kubevirt"]})
def controls():
    with tempfile.TemporaryDirectory() as d:
        p=pathlib.Path(d)
        subprocess.run(['git','init','-q',d],check=True)
        (p/'README.md').write_text('Synthetic control, not a real project')
        subprocess.run(['git','-C',d,'add','.'],check=True)
        subprocess.run(['git','-C',d,'-c','user.name=Fixture','-c','user.email=fixture@example.invalid','commit','-qm','fixture'],check=True)
        sparse=assess(p)
        for name in ['CONTRIBUTING.md','Dockerfile','LICENSE','tests/test_example.py','.github/workflows/test.yml']:
            f=p/name;f.parent.mkdir(parents=True,exist_ok=True);f.write_text('fixture only')
        subprocess.run(['git','-C',d,'add','.'],check=True)
        rich=assess(p); archived=assess(p,metadata={'repo':{'archived':True}})
        return {'sparse':summary(sparse),'file_presence':summary(rich),'archived':summary(archived)}
def summary(r):
    return {k:r.get(k) for k in ('score','verified_score','estimated_score','lower','upper','coverage','confidence','status','gate_status','llm_calls','metadata_errors')}
def main():
    p=argparse.ArgumentParser();p.add_argument('--live',action='store_true');p.add_argument('--timeout',type=int,default=300);a=p.parse_args()
    out={'synthetic_controls':controls(),'live':{}}
    if a.live:
        for name,repo in POOL.items():
            if name=='archived':continue # synthetic negative control avoids unverified archive status
            try:
                r=subprocess.run([sys.executable,'-m','claimability','https://github.com/'+repo+'.git','--no-index'],capture_output=True,text=True,timeout=a.timeout,check=True)
                out['live'][name]=summary(json.loads(r.stdout))
            except Exception as e:out['live'][name]={'status':'unavailable','error':str(e)}
    print(json.dumps(out,indent=2))
if __name__=='__main__':main()
