import json,sys,collections
def load(paths):
    st={}
    for p in paths:
        for line in open(p):
            line=line.strip()
            if not line.startswith('{'): continue
            e=json.loads(line)
            if e.get('Action') in ('pass','fail','skip') and e.get('Test'):
                st[(e['Package'],e['Test'])]=e['Action']
            elif e.get('Action') in ('pass','fail','skip') and not e.get('Test'):
                st[(e['Package'],'')]=e['Action']
    return st
base=load(sys.argv[1].split(',')); tip=load(sys.argv[2].split(','))
def cnt(s):
    c=collections.Counter(v for k,v in s.items() if k[1]); p=collections.Counter(v for k,v in s.items() if not k[1]); return dict(c),dict(p)
print('base tests',cnt(base)[0],'packages',cnt(base)[1])
print('tip  tests',cnt(tip)[0],'packages',cnt(tip)[1])
p2f=sorted(k for k,v in base.items() if v=='pass' and tip.get(k)=='fail')
print('PASS_TO_FAIL',len(p2f)); [print(' ',k) for k in p2f]
f2p=sorted(k for k,v in base.items() if v=='fail' and tip.get(k)=='pass'); print('FAIL_TO_PASS',len(f2p)); [print(' ',k) for k in f2p]
fails=sorted(k for k,v in tip.items() if v=='fail'); print('tip fails',len(fails)); [print(' ',k) for k in fails]
bf=sorted(k for k,v in base.items() if v=='fail'); print('base fails',len(bf)); [print(' ',k) for k in bf]
new=sorted(k for k in tip if k not in base and k[1]); print('new at tip',len(new)); [print(' ',k,tip[k]) for k in new]
gone=sorted(k for k in base if k not in tip and k[1]); print('missing at tip',len(gone)); [print(' ',k,base[k]) for k in gone]
