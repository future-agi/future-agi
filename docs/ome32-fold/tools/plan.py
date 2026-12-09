import json, re, sys
out = sys.argv[1]
names = [l.strip() for l in open(out + '/server-list.txt') if re.match(r'^(Test|Example|Fuzz)\w*$', l.strip())]
special = {'TestCAT2PlanDispatchMatrix', 'TestSpendGuardLaunchEnvelopeParity'}
rest = sorted(n for n in names if n not in special)
K = 8
shards = [rest[i::K] for i in range(K)]
pk = [l.strip() for l in open(out + '/packages.txt') if l.strip()]
srv = [p for p in pk if p.endswith('/internal/server')]
cmd = [p for p in pk if '/cmd/' in p or p.endswith('/internal/security/e2e')]
state = [p for p in pk if p not in srv and p not in cmd and re.search(r'/internal/(mcp|redisstate|plugins|video)(/|$)', p)]
other = [p for p in pk if p not in srv and p not in cmd and p not in state]
jobs = []
for s in ['request', 'org', 'node']:
    jobs.append((f'server-cat2-{s}', ['-p=1', '-parallel=4', '-run', f'^TestCAT2PlanDispatchMatrix$/^source={s}$', './internal/server']))
jobs.append(('server-spendguard-cat2false', ['-p=1', '-parallel=8', '-run', '^TestSpendGuardLaunchEnvelopeParity$/^cat2=false$', './internal/server']))
jobs.append(('server-spendguard-cat2true', ['-p=1', '-parallel=8', '-run', '^TestSpendGuardLaunchEnvelopeParity$/^cat2=true$', './internal/server']))
jobs.append(('lane-state', ['-p=1', '-parallel=4'] + state))
for i, sh in enumerate(shards):
    jobs.append((f'server-shard{i+1:02d}', ['-p=1', '-parallel=4', '-run', '^(' + '|'.join(sh) + ')$', './internal/server']))
    open(f'{out}/server-shard{i+1:02d}.names', 'w').write('\n'.join(sh) + '\n')
jobs.append(('lane-other', ['-p=4', '-parallel=4'] + other))
jobs.append(('lane-cmd', ['-p=1', '-parallel=4'] + cmd))
jobs.append(('server-cat2-residual', ['-p=1', '-parallel=4', '-run', '^TestCAT2PlanDispatchMatrix$', '-skip', '^TestCAT2PlanDispatchMatrix$/^source=(request|org|node)$', './internal/server']))
jobs.append(('server-spendguard-residual', ['-p=1', '-parallel=4', '-run', '^TestSpendGuardLaunchEnvelopeParity$', '-skip', '^TestSpendGuardLaunchEnvelopeParity$/^cat2=(false|true)$', './internal/server']))
json.dump({'lanes': {'server': srv, 'cmd': cmd, 'state': state, 'other': other}, 'server_tests': len(names), 'jobs': jobs}, open(out + '/plan.json', 'w'), indent=1)
open(out + '/jobs.txt', 'w').write(''.join(n + '\n' for n, a in jobs))
