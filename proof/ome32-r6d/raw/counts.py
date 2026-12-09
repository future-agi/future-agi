import json,sys,re
# extract per-run work-count lines from go test -json outputs
rows={}
for r,p in enumerate(sys.argv[1:],1):
    out=[]
    for line in open(p):
        if not line.startswith('{'): continue
        e=json.loads(line)
        if e.get('Test')=='TestRedactSecretEchoesWorkIsLinearInTheInput' and e.get('Action')=='output':
            m=re.search(r'replacer (\S+) at (\d+) bytes: work (\d+) \(steps (\d+), probes (\d+), probe bytes (\d+)\), (\w+)',e['Output'])
            if m: out.append(m.groups())
            m=re.search(r'replacer (\S+): work ratio ([\d.]+)',e['Output'])
            if m: out.append(('ratio',)+m.groups())
        if e.get('Test')=='TestRedactSecretEchoesWorkIsLinearInTheInput' and e.get('Action') in ('pass','fail'):
            out.append(('result',e['Action']))
    rows[r]=out
first=rows[1]
print('runs',len(rows),'identical counts across runs:',all(v==first for v in rows.values()))
for t in first: print(' '.join(t))
