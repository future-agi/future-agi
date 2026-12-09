import json,sys,re,os,collections,hashlib
O='/srv/fleet/work/o32'
SUPERSEDED={'server-spendguard-cat2false','server-spendguard-cat2true','server-cat2-request','server-cat2-org','server-cat2-node'}
def joblist(tree):
    out=f'{O}/out-{tree}'
    jobs=[(j,f'{out}/jobs/{j}') for j in (l.strip() for l in open(f'{out}/jobs.txt')) if j and j not in SUPERSEDED]
    hv=f'{O}/out-{tree}-heavy/jobs'
    if os.path.isdir(hv):
        for f in sorted(os.listdir(hv)):
            if f.endswith('.args0'): jobs.append(('heavy:'+f[:-6],f'{hv}/{f[:-6]}'))
    return out,jobs
def load(tree):
    out,jobl=joblist(tree)
    jobs=[j for j,_ in jobl]; paths=dict(jobl)
    verdict={}   # id -> list of verdicts
    started=collections.defaultdict(set)
    per_job={}
    for j in jobs:
        fn=paths[j]+'.json'
        if not os.path.exists(fn): per_job[j]=None; continue
        run=set(); term={}
        for l in open(fn,errors='replace'):
            if not l.startswith('{'): continue
            try: e=json.loads(l)
            except: continue
            t=e.get('Test'); a=e.get('Action')
            if not t: continue
            k=e['Package'].split('agentcc-gateway/')[-1]+' :: '+t
            if a=='run': run.add(k)
            elif a in('pass','fail','skip'): term[k]=a
        ex=open(paths[j]+'.exit').read().strip() if os.path.exists(paths[j]+'.exit') else None
        per_job[j]=dict(exit=ex,started=len(run),terminal=len(term),noterm=sorted(run-set(term)),
                        counts=dict(collections.Counter(term.values())))
        for k,a in term.items():
            if j.endswith('-residual') and k in ('internal/server :: TestCAT2PlanDispatchMatrix','internal/server :: TestSpendGuardLaunchEnvelopeParity'):
                continue  # parent verdict only from its mode selectors
            if '-rest' in j and k=='internal/server :: TestCAT2PlanDispatchMatrix':
                continue
            verdict.setdefault(k,[]).append(a)
    final={k:('fail' if 'fail' in v else ('pass' if 'pass' in v else 'skip')) for k,v in verdict.items()}
    return out,jobs,per_job,final
def server_union(tree,out,final,per_job):
    lst=[l.strip() for l in open(f'{out}/server-list.txt') if re.match(r'^(Test|Example|Fuzz)\w*$',l.strip())]
    bench=[l.strip() for l in open(f'{out}/server-list.txt') if l.startswith('Benchmark')]
    obs=set(k.split(' :: ')[1] for k in final if k.startswith('internal/server :: ') and '/' not in k.split(' :: ')[1])
    # shard selection union
    plan=json.load(open(f'{out}/plan.json'))
    sel=set()
    for i in range(1,9): sel|=set(l.strip() for l in open(f'{out}/server-shard{i:02d}.names') if l.strip())
    sel|={'TestCAT2PlanDispatchMatrix','TestSpendGuardLaunchEnvelopeParity'}
    return dict(listed=len(lst),benchmarks=len(bench),selected=len(sel),sel_equals_list=sel==set(lst),
                observed=len(obs&set(lst)),missing=sorted(set(lst)-obs),unexpected=sorted(obs-set(lst)),
                list_sha=hashlib.sha256(('\n'.join(sorted(lst))+'\n').encode()).hexdigest())
if __name__=='__main__':
    B=load('base'); T=load('tip')
    rep={}
    for name,(out,jobs,pj,final) in (('base',B),('tip',T)):
        rep[name]=dict(jobs=pj,counts=dict(collections.Counter(final.values())),union=server_union(name,out,final,pj))
    b,t=B[3],T[3]
    rep['PASS_TO_FAIL']=sorted(k for k in t if t[k]=='fail' and b.get(k)=='pass')
    rep['FAIL_TO_PASS']=sorted(k for k in t if t[k]=='pass' and b.get(k)=='fail')
    rep['ABSENT_TO_PASS']=sorted(k for k in t if k not in b and t[k]=='pass')
    rep['ABSENT_TO_FAIL']=sorted(k for k in t if k not in b and t[k]=='fail')
    rep['PASS_TO_ABSENT']=sorted(k for k in b if k not in t)
    rep['BASE_FAIL']=sorted(k for k in b if b[k]=='fail')
    rep['TIP_FAIL']=sorted(k for k in t if t[k]=='fail')
    json.dump(rep,open(f'{O}/compare.json','w'),indent=1)
    for n in ('base','tip'):
        print(n,rep[n]['counts'],{k:v for k,v in rep[n]['union'].items() if k not in('missing','unexpected')},'missing',rep[n]['union']['missing'][:5],'unexpected',rep[n]['union']['unexpected'][:5])
        for j,v in rep[n]['jobs'].items():
            if v: print('  ',j,v['exit'],v['counts'],'noterm',len(v['noterm']))
            else: print('  ',j,'NOT RUN')
    for k in ('PASS_TO_FAIL','FAIL_TO_PASS','ABSENT_TO_FAIL'):
        print(k,len(rep[k])); [print('   ',x) for x in rep[k][:40]]
    print('ABSENT_TO_PASS',len(rep['ABSENT_TO_PASS']),'PASS_TO_ABSENT',len(rep['PASS_TO_ABSENT']),'BASE_FAIL',len(rep['BASE_FAIL']),'TIP_FAIL',len(rep['TIP_FAIL']))
