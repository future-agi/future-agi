import { test, expect } from '@playwright/test';
import { capabilityEnvelope, withheldHostedViolations, envelopesAgree, HOSTED_WITHHELD,
  type CapabilityFeatures } from '../lib/census-capability-envelope';
import { engineSwitches, engineImagePresence, engineProcessCensus, engineViolations, readEngineInventory,
  ENGINE_SWITCHES, ENGINE_IMAGES } from '../lib/census-engine-inventory';

const denied = (reason = 'PRODUCT_NOT_ADMITTED') => ({ allowed: false, reason_code: reason });
const withheld = (): CapabilityFeatures => Object.fromEntries(HOSTED_WITHHELD.map(name => [name, denied()]));

test.describe('J00.L6 capability envelope', () => {
  test('a withheld envelope has no violation and is asserted per name, never assumed', () => {
    const rows = capabilityEnvelope(withheld());
    expect(rows.map(r => r.name)).toEqual([...HOSTED_WITHHELD]);
    expect(withheldHostedViolations(rows)).toEqual([]);
  });
  test('an admitted withheld capability is a violation', () => {
    const features = withheld();
    features.hosted_sandboxes = { allowed: true, reason_code: null };
    expect(withheldHostedViolations(capabilityEnvelope(features))).toEqual(['hosted_sandboxes:admitted']);
  });
  test('a declared hosted capability that is missing, or denied without a reason, is a violation', () => {
    const features = withheld();
    delete features.hosted_deployments;
    features.hosted_sandboxes = { allowed: false, reason_code: null };
    expect(withheldHostedViolations(capabilityEnvelope(features)).sort())
      .toEqual(['hosted_deployments:undeclared', 'hosted_sandboxes:no-reason']);
  });
  test('an omega_* capability present anywhere in the envelope must be denied', () => {
    const features = { ...withheld(), omega_console: { allowed: true, reason_code: null } };
    expect(withheldHostedViolations(capabilityEnvelope(features))).toEqual(['omega_console:admitted']);
  });
  test('both orgs and members must receive the same envelope', () => {
    const a = capabilityEnvelope(withheld());
    expect(envelopesAgree([a, capabilityEnvelope(withheld())])).toBe(true);
    const other = withheld();
    other.hosted_deployments = denied('SERVICE_UNAVAILABLE');
    expect(envelopesAgree([a, capabilityEnvelope(other)])).toBe(true);
    delete other.hosted_deployments;
    expect(envelopesAgree([a, capabilityEnvelope(other)])).toBe(false);
  });
  test('the envelope row carries names and decisions only, never values', () => {
    const rows = capabilityEnvelope({ ...withheld(), hosted_sandboxes: { allowed: false, reason_code: 'X', reason: 'secret text' } as never });
    expect(JSON.stringify(rows)).not.toContain('secret text');
  });
});

const env = (...pairs: string[]) => pairs;
test.describe('J00.L7 engine inventory', () => {
  test('switches classify on/off/unset and never carry a raw value', () => {
    const rows = engineSwitches(env('OMEGA_WORKSPACE_DEPLOY_NETNS=1', 'OMEGA_WORKSPACE_SANDBOX_NETNS=false', 'TOKEN=hunter2'));
    expect(rows).toEqual([{ name: 'OMEGA_WORKSPACE_DEPLOY_NETNS', state: 'on' }, { name: 'OMEGA_WORKSPACE_SANDBOX_NETNS', state: 'off' }]);
    expect(JSON.stringify(rows)).not.toContain('hunter2');
    expect(engineSwitches(env('PATH=/bin')).map(r => r.state)).toEqual(['unset', 'unset']);
  });
  test('an unrecognised switch value is not treated as on', () => {
    expect(engineSwitches(env('OMEGA_WORKSPACE_DEPLOY_NETNS=maybe')).find(r => r.name === 'OMEGA_WORKSPACE_DEPLOY_NETNS')!.state).toBe('unset');
  });
  test('helper image presence is read per exact tag', () => {
    const rows = engineImagePresence(['omega-deployment-egress:netns-v1'], ENGINE_IMAGES);
    expect(rows).toEqual([{ image: 'omega-deployment-egress:netns-v1', present: true }, { image: 'omega-sandbox-egress:local', present: false }]);
  });
  test('violations name each unmet default', () => {
    expect(engineViolations({ switches: engineSwitches(env('OMEGA_WORKSPACE_DEPLOY_NETNS=1', 'OMEGA_WORKSPACE_SANDBOX_NETNS=0')),
      images: engineImagePresence(['omega-deployment-egress:netns-v1'], ENGINE_IMAGES) }).sort())
      .toEqual(['image:omega-sandbox-egress:local:absent', 'switch:OMEGA_WORKSPACE_SANDBOX_NETNS:off']);
    expect(engineViolations({ switches: engineSwitches(env('OMEGA_WORKSPACE_DEPLOY_NETNS=1', 'OMEGA_WORKSPACE_SANDBOX_NETNS=1')),
      images: engineImagePresence([...ENGINE_IMAGES], ENGINE_IMAGES) })).toEqual([]);
  });
  test('absence needs a process census: an engine process is found by its command, arguments ignored', () => {
    const top = 'UID PID PPID C STIME TTY TIME CMD\nroot 1 0 0 10:00 ? 00:00:01 /usr/bin/omega-sandbox-engine --token=s3cret\nroot 9 1 0 10:00 ? 00:00:00 sleep 1';
    expect(engineProcessCensus(top)).toEqual({ processes: 2, engines: ['omega-sandbox-engine'] });
    expect(JSON.stringify(engineProcessCensus(top))).not.toContain('s3cret');
    expect(engineProcessCensus('UID PID PPID C STIME TTY TIME CMD')).toEqual({ processes: 0, engines: [] });
  });
  test('the reader only issues read-only docker verbs and refuses compose config', () => {
    const calls: string[][] = [];
    const docker = (...args: string[]) => { calls.push(args); return args[0] === 'inspect' ? JSON.stringify([{ Config: { Env: ['OMEGA_WORKSPACE_DEPLOY_NETNS=1'] } }]) : args[0] === 'top' ? 'UID PID CMD\n' : '[]'; };
    readEngineInventory(docker, 'engine-container');
    expect(calls.map(c => c[0]).every(verb => ['inspect', 'image', 'top'].includes(verb))).toBe(true);
    expect(() => readEngineInventory((...args: string[]) => { if (args[0] === 'compose') throw new Error('x'); return docker(...args); }, 'c')).not.toThrow();
    expect(() => readEngineInventory(docker, 'bad name; rm -rf /')).toThrow(/container/);
  });
  test('the container Env never leaves the reader: not in an error, a stack or a receipt', () => {
    const SENTINEL = 'ZZ-SENTINEL-ENV-VALUE-91';
    const good = [`OMEGA_WORKSPACE_DEPLOY_NETNS=1`, `OMEGA_WORKSPACE_SANDBOX_NETNS=${SENTINEL}`, `API_KEY=${SENTINEL}`];
    const inspects: Record<string, () => string> = {
      ok: () => JSON.stringify([{ Config: { Env: good } }]),
      truncated: () => JSON.stringify([{ Config: { Env: good } }]).slice(0, 60),
      trailing: () => `${JSON.stringify([{ Config: { Env: good } }])} ${SENTINEL}`,
      envNotArray: () => JSON.stringify([{ Config: { Env: SENTINEL } }]),
      envMixed: () => JSON.stringify([{ Config: { Env: [SENTINEL, 7, null, { k: SENTINEL }] } }]),
      notJson: () => `Env: ${SENTINEL}`,
      dockerFails: () => { throw new Error(`docker exited 1: ${JSON.stringify(good)}`); },
    };
    for (const [name, inspect] of Object.entries(inspects)) {
      const docker = (...args: string[]) => (args[0] === 'inspect' && args.length === 2 ? inspect() : args[0] === 'top' ? 'UID PID CMD\n' : '[]');
      const seen: string[] = [];
      try { seen.push(JSON.stringify(readEngineInventory(docker, 'engine-container'))); }
      catch (error) { seen.push(String(error), (error as Error).message, (error as Error).stack ?? '', JSON.stringify(error, Object.getOwnPropertyNames(error))); }
      for (const text of seen) expect(text, `case ${name}`).not.toContain(SENTINEL);
    }
    // Only the classification leaves the parser.
    expect(engineSwitches(good)).toEqual([{ name: 'OMEGA_WORKSPACE_DEPLOY_NETNS', state: 'on' }, { name: 'OMEGA_WORKSPACE_SANDBOX_NETNS', state: 'unset' }]);
    expect(() => readEngineInventory((...a: string[]) => (a[0] === 'inspect' && a.length === 2 ? inspects.notJson() : '[]'), 'c')).toThrow(/engine inventory/);
  });
});
