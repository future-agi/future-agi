import json, sys, glob, os, collections
RANK = {'fail': 3, 'pass': 2, 'skip': 1}
def load(d):
    res, pkg, started, outputs = {}, {}, set(), collections.defaultdict(list)
    buildfail = set()
    for f in sorted(glob.glob(os.path.join(d, 'jobs', '*.json'))):
        for l in open(f, errors='replace'):
            l = l.strip()
            if not l.startswith('{'): continue
            try: e = json.loads(l)
            except Exception: continue
            a = e.get('Action')
            if a == 'build-fail' or (a == 'build-output' and False):
                buildfail.add(e.get('ImportPath', '').split(' ')[0]); continue
            p = e.get('Package'); t = e.get('Test')
            if not p: continue
            started.add(p)
            if a in RANK:
                k = (p, t) if t else p
                tgt = res if t else pkg
                if RANK[a] > RANK.get(tgt.get(k), 0): tgt[k] = a
            if a == 'output' and t and ('panic:' in e.get('Output', '') or 'DATA RACE' in e.get('Output', '')):
                outputs[(p, t)].append(e['Output'].strip()[:160])
    return res, pkg, started, buildfail, outputs
def short(p): return p.replace('github.com/futureagi/agentcc-gateway', '.') or '.'
def main(bd, td):
    rb, pb, sb, bfb, ob = load(bd); rt, pt, st, bft, ot = load(td)
    def per(res):
        c = collections.defaultdict(collections.Counter)
        for (p, t), a in res.items():
            c[p][a] += 1
            if '/' not in t: c[p]['top_' + a] += 1
        return c
    cb, ct = per(rb), per(rt)
    pkgs = sorted(set(sb) | set(st))
    print('| package | base result | base total/pass/fail/skip (top-level) | tip result | tip total/pass/fail/skip (top-level) | note |')
    print('|---|---|---|---|---|---|')
    T = {'b': collections.Counter(), 't': collections.Counter()}
    flags = []
    for p in pkgs:
        row = []
        for side, c, pr in (('b', cb, pb), ('t', ct, pt)):
            x = c.get(p, collections.Counter())
            tot = x['pass'] + x['fail'] + x['skip']; top = x['top_pass'] + x['top_fail'] + x['top_skip']
            T[side].update({'total': tot, 'pass': x['pass'], 'fail': x['fail'], 'skip': x['skip'], 'top': top})
            row.append((pr.get(p, 'NONE'), f"{tot}/{x['pass']}/{x['fail']}/{x['skip']} ({top})", tot))
        note = []
        if row[0][2] and row[1][2] < 0.9 * row[0][2]: note.append('DRIFT>10%'); flags.append(p)
        if row[1][2] == 0 and row[1][0] == 'pass': note.append('0 tests')
        if row[1][0] not in ('pass', 'skip') or row[0][0] not in ('pass', 'skip'): note.append('pkg not pass')
        print(f"| {short(p)} | {row[0][0]} | {row[0][1]} | {row[1][0]} | {row[1][1]} | {' '.join(note)} |")
    b, t = T['b'], T['t']
    print(f"| **TOTAL ({len(pkgs)} pkgs)** | | {b['total']}/{b['pass']}/{b['fail']}/{b['skip']} ({b['top']}) | | {t['total']}/{t['pass']}/{t['fail']}/{t['skip']} ({t['top']}) | |")
    p2f = sorted(k for k, a in rt.items() if a == 'fail' and rb.get(k) == 'pass')
    newfail = sorted(k for k, a in rt.items() if a == 'fail' and k not in rb)
    gone = sorted(k for k, a in rb.items() if k not in rt)
    added = sorted(k for k in rt if k not in rb)
    print('\nP2F (pass at base, fail at tip):', len(p2f)); [print('  ', short(p), t) for p, t in p2f]
    print('NEW failing tests absent at base:', len(newfail)); [print('  ', short(p), t) for p, t in newfail]
    print('Fail at base:', sum(1 for a in rb.values() if a == 'fail'), ' Fail at tip:', sum(1 for a in rt.values() if a == 'fail'))
    for name, r in (('base', rb), ('tip', rt)):
        fl = sorted(k for k, a in r.items() if a == 'fail')
        print(f'Failing at {name}:', len(fl)); [print('  ', short(p), t) for p, t in fl[:80]]
    print('Tests at base missing at tip:', len(gone)); [print('  ', short(p), t) for p, t in gone[:40]]
    print('Tests added at tip:', len(added), sorted(set(short(p) for p, t in added)))
    print('Build failures base:', sorted(bfb), ' tip:', sorted(bft))
    print('Packages not pass/skip base:', [(short(p), pb.get(p, 'NONE')) for p in sorted(sb) if pb.get(p) not in ('pass', 'skip')])
    print('Packages not pass/skip tip:', [(short(p), pt.get(p, 'NONE')) for p in sorted(st) if pt.get(p) not in ('pass', 'skip')])
    print('Count drift >10% below base:', [short(p) for p in flags])
    print('DATA RACE / panic lines base:', sum(len(v) for v in ob.values()), ' tip:', sum(len(v) for v in ot.values()))
    for k, v in list(ot.items())[:10]: print('  tip', short(k[0]), k[1], v[:2])
if __name__ == '__main__': main(sys.argv[1], sys.argv[2])
