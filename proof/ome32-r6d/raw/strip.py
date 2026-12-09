# Keep only test status events, plus the two echo tests' own log lines; mask
# any SYNTH... value that appears inside a subtest name with a short hash.
import json,sys,re,hashlib
KEEP={'TestRedactSecretEchoesWorkIsLinearInTheInput','TestRedactSecretEchoesTimeIsLinearInTheInput'}
mask=lambda s: re.sub(r'SYNTH[A-Za-z0-9]+', lambda m: 'SYNTH#'+hashlib.sha256(m.group(0).encode()).hexdigest()[:8], s)
for l in open(sys.argv[1]):
    if not l.startswith('{'): continue
    e=json.loads(l)
    if e.get('Action') in ('pass','fail','skip') or (e.get('Action')=='output' and e.get('Test') in KEEP):
        if e.get('Test'): e['Test']=mask(e['Test'])
        if e.get('Output'): e['Output']=mask(e['Output'])
        sys.stdout.write(json.dumps(e)+'\n')
