import assert from 'node:assert/strict';
import { execFileSync, spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { FAKE_SECRET_LINE } from '../demo/content.mjs';
import { auditFolder, auditTake, auditText, rulesFromEnv } from '../demo/recorder/audit.ts';
import { flowProblems, modeFromEnv, onlySteps, withKnownIssues } from '../demo/recorder/flow.ts';
import * as manifests from '../demo/recorder/manifest.ts';
import { SourceCheck } from '../demo/recorder/sources.ts';
import { app, consolePage, made, repo as inRepo } from '../demo/recorder/target.ts';
import { Terminal } from '../demo/recorder/terminal.ts';

const { buildManifest, headSha, otherShas } = manifests;
const e2e = fileURLToPath(new URL('../', import.meta.url));
const rules = (env = {}) => rulesFromEnv(env, { user: 'runner', host: 'localhost' });
const kinds = (text, env) => auditText(text, rules(env)).map((hit) => hit.kind);
// Put together here, so that no scanner of this repository meets something shaped like a key.
const fakeKey = ['sk', 'proj', 'A1b2C3d4'.repeat(4)].join('-');
const folder = (t) => { const dir = mkdtempSync(join(tmpdir(), 'demo-recorder-')); t.after(() => rmSync(dir, { recursive: true, force: true })); return dir; };
const write = (dir, files) => { for (const [path, text] of Object.entries(files)) { mkdirSync(dirname(join(dir, path)), { recursive: true }); writeFileSync(join(dir, path), text); } };
const FLOWS = ['gateway', 'connected-accounts', 'console-fleet', 'computer-use', 'sandboxes-deployments', 'dataset-experiment', 'tracing',
  'billing', 'self-host', 'prompt-eval', 'console-memory', 'trajectdb', 'studio', 'rl-environment', 'hub'];

test('a planted key is found and never repeated in the report', () => {
  const hits = auditText(`Authorization: ${fakeKey}`, rules());
  assert.deepEqual(hits.map((hit) => hit.kind), ['credential']);
  assert.ok(!JSON.stringify(hits).includes(fakeKey));
  for (const value of [
    ['AKIA', 'ABCDEFGH23456789'].join(''), ['ghp', 'a1B2c3D4e5F6g7H8i9J0k1L2'].join('_'), ['xoxb', '123456789012', 'abcdefghij'].join('-'),
    ['eyJhbGciOiJIUzI1NiJ9', 'eyJzdWIiOiJkZW1vIn0', 'c2lnbmF0dXJl'].join('.'), `Bearer ${'a1b2'.repeat(6)}`,
    ['xapp', '1', 'A0B1C2D3E4', '5f6a7b8c9d'].join('-'), `lin_api_${'a1B2'.repeat(6)}`, ['AQ', `Ab8${'c4D5'.repeat(6)}`].join('.'),
    `FI_SECRET_KEY=${'0a1b2c3d'.repeat(4)}`, `"password": "${'pa55word'.repeat(2)}"`, `postgresql://demo:${'s3cret'}@db/app`,
  ]) assert.ok(kinds(value).includes('credential'), value.slice(0, 6));
});

test('a key that the recorder holds is found whatever it looks like', () => {
  for (const name of ['DEMO_PASSWORD', 'DEMO_PASSWORD_PHONE']) assert.deepEqual(kinds('the word correct-horse is shown', { [name]: 'correct-horse' }), ['credential'], name);
  assert.deepEqual(kinds('the word correct-horse is shown', { DEMO_TITLE: 'correct-horse' }), []);
});

test('staging hosts, access proxies and private addresses are found', () => {
  for (const host of ['console-staging.acme.example', 'https://staging.acme.example/x', 'api.dev.acme.example', 'vm-1.zone.c.project.internal', 'printer.local',
    'staging2.acme.example', 'qa1.acme.example', 'https://console-dev2.acme.example']) {
    assert.deepEqual(kinds(host), ['staging-host'], host);
  }
  for (const host of ['iap.googleapis.com', 'acme.cloudflareaccess.com', 'a1b2.ngrok-free.app', 'app-xyz.a.run.app']) assert.ok(kinds(host).includes('access-proxy'), host);
  for (const ip of ['10.128.0.7', '172.16.4.1', '192.168.1.20', '100.64.0.9', 'fd12:3456::1']) assert.deepEqual(kinds(`at ${ip}:8080`), ['private-address'], ip);
  for (const here of ['http://localhost:3000', '127.0.0.1', '::1']) assert.ok(kinds(here).includes('loopback'), here);
});

test('home folders and shell prompts of a machine are found', () => {
  assert.deepEqual(auditText('saved to /home/jdoe/app/out.txt', rules()).map((hit) => [hit.kind, hit.sample]), [['machine-path', '/home/jdoe']]);
  assert.deepEqual(kinds('/Users/jdoe/app'), ['machine-path']);
  assert.deepEqual(kinds('C:\\Users\\jdoe\\app'), ['machine-path']);
  for (const line of ['jdoe@build-vm:~/app$ ls', '[jdoe@buildvm ~]$ ls', 'ssh -i key jdoe@buildvm', 'jdoe_acme_example@vm-3', 'jdoe@Jdoes-MacBook-Pro app %']) {
    assert.deepEqual(kinds(line), ['machine-user'], line);
  }
  assert.deepEqual(kinds('/root/.cache/x'), ['machine-path']);
  assert.deepEqual(auditText('built by jane-doe-ci', rulesFromEnv({}, { user: 'jane-doe-ci', host: 'x' })).map((hit) => hit.kind), ['forbidden-term']);
  assert.deepEqual(kinds('Blue Heron rollout', { DEMO_FORBIDDEN_TERMS: 'blue heron' }), ['forbidden-term']);
  assert.deepEqual(kinds('/home/user/data.csv', { DEMO_ALLOWED_TERMS: '/home/user' }), []);
});

test('an address on the synthetic domain passes and any other is found', () => {
  assert.deepEqual(kinds('maya@acme.example and priya@support.acme.example'), []);
  assert.deepEqual(auditText('maya@company.com', rules()).map((hit) => [hit.kind, hit.sample]), [['email', 'm…@company.com']]);
  assert.deepEqual(kinds('maya@company.com', { DEMO_EMAIL_DOMAIN: 'company.com' }), []);
  assert.deepEqual(kinds('maya@mail.company.com', { DEMO_EMAIL_DOMAIN: 'company.com' }), ['email']);
  assert.deepEqual(kinds('demo.person@mail.test and other@mail.test', { DEMO_ALLOWED_EMAILS: 'Demo.Person@mail.test' }), ['email']);
  for (const read of ['com', 'co', 'corn']) assert.deepEqual(kinds(`Email address you@company.${read}`), []); // the placeholder of the sign-in page
  for (const other of ['you@company.co.evil.test', 'you@company.community']) assert.deepEqual(kinds(other), ['email'], other);
});

test('the fake credential that the Skills walkthrough types is allowed as a whole, and only there', () => {
  assert.deepEqual(kinds(FAKE_SECRET_LINE), ['credential']);
  assert.deepEqual(auditText(`3. Refund the item\n${FAKE_SECRET_LINE}`, { ...rules(), allowed: [FAKE_SECRET_LINE] }), []);
  assert.deepEqual(auditText(`${FAKE_SECRET_LINE}0`, { ...rules(), allowed: [FAKE_SECRET_LINE] }).map((hit) => hit.kind), ['credential']);
});

test('ordinary words of the product are no hit', () => {
  assert.deepEqual(auditText(['gpt-4o-mini 6,412 tokens $0.0172', 'Release 10.2.0.1234', 'version 1.68.2', 'token: undefined', 'API key ••••••••••••',
    'Set <your API key>', 'staging area of a ship', 'src/app.dev.js', '203.0.113.0/24', 'trace 4f1d2c3b4a5968778695a4b3c2d1e0f9', 'sk-…',
    'OPENAI_API_KEY="$OPENAI_API_KEY"', 'npx tool@latest', 'npm i @acme/kit@1.2.0 left-pad@2', 'uses: acme/check-out@v4', 'device.acme.example', 'https://acme.example/root',
    'maya@acme-support.example'].join('\n'), rules()), []);
});

test('a take is not clean when nothing was read', () => {
  const screen = [{ t: 1, where: 'screen', text: 'Gateway keys' }];
  assert.equal(auditTake([], screen, screen, rules()).ok, true);
  assert.equal(auditTake([], [], screen, rules()).ok, false);
  assert.equal(auditTake([], screen, null, rules()).ok, false);
  const off = auditTake([], screen, null, rules(), true);
  assert.equal(off.ok, true);
  assert.match(off.frames, /left out/);
});

const events = (extra = {}) => JSON.stringify({ t0: 0, viewport: { width: 1440, height: 900 }, mode: 'real', flow: { id: 'studio', title: 'Studio', shows: [] },
  steps: [{ name: 'Start', expected: 'it runs', result: 'shown' }], events: [{ t: 1, kind: 'caption', label: 'It answers on http://localhost:3000.' }], ...extra });
const text = JSON.stringify({ t: 2, where: 'screen', text: 'Connected' });

test('captions are audited, and a flow may show loopback only by saying so', (t) => {
  const dir = folder(t);
  write(dir, { 'events.json': events(), 'screen-text.jsonl': text, 'frame-text.jsonl': text });
  assert.deepEqual(auditFolder(dir, {}).hits.map((hit) => [hit.kind, hit.where]), [['loopback', 'event caption']]);
  write(dir, { 'events.json': events({ flow: { id: 'studio', title: 'Studio', shows: [{ kind: 'loopback', why: 'own computer' }] } }) });
  assert.equal(auditFolder(dir, {}).ok, true);
});

test('the manifest names the head, the steps and the sha256 of every file, but no sign-in state', (t) => {
  const dir = folder(t);
  const sha = 'a'.repeat(40);
  write(dir, { 'events.json': events({ steps: [{ name: 'Start', expected: 'it runs', result: 'known issue', knownIssue: 'slow start' }] }), 'studio.mp4': 'film', 'frames/one.png': 'png',
    'audit.json': JSON.stringify({ ok: true, hits: [], problems: [], frames: 'read', checked: {} }), 'state.json': '{"password":"x"}', 'manifest.json': 'old' });
  const manifest = buildManifest(dir, 'take-1', { sha, from: 'DEMO_HEAD_SHA' }, { DEMO_OTHER_SHAS: `console=${'b'.repeat(40)}`, DEMO_INTERNAL_ONLY: 'real sign-in' });
  assert.equal(manifest.headSha, sha);
  assert.deepEqual(manifest.otherShas, { console: 'b'.repeat(40) });
  assert.deepEqual(manifest.files.map((file) => file.path), ['audit.json', 'events.json', 'frames/one.png', 'studio.mp4']);
  assert.equal(manifest.files.at(-1).sha256, createHash('sha256').update('film').digest('hex'));
  assert.deepEqual(manifest.knownIssues, [{ step: 'Start', issue: 'slow start' }]);
  assert.deepEqual(manifest.internalOnly, { reason: 'real sign-in' });
  assert.equal(manifest.models, 'real');
  assert.equal(manifest.clean, true);
  write(dir, { 'events.json': events({ rehearsal: true }) });
  assert.equal(buildManifest(dir, 'take-1', { sha, from: 'checkout' }, {}).clean, false);
  write(dir, { 'events.json': events({ ended: false }) });
  assert.equal(buildManifest(dir, 'take-1', { sha, from: 'checkout' }, {}).clean, false);
  write(dir, { 'events.json': events() });
  assert.equal(buildManifest(dir, 'take-1', { sha, from: 'checkout' }, {}).clean, true);
  write(dir, { 'audit.json': JSON.stringify({ ok: true, hits: [], problems: [], frames: 'left out (DEMO_FRAME_AUDIT=off)', checked: {} }) });
  assert.equal(buildManifest(dir, 'take-1', { sha, from: 'checkout' }, {}).clean, false, 'nobody read the finished frames');
  rmSync(join(dir, 'audit.json'));
  assert.equal(buildManifest(dir, 'take-1', { sha, from: 'checkout' }, {}).clean, false);
});

test('the commit of a stack is always said, also for one on this machine', () => {
  const git = () => ({ sha: 'c'.repeat(40), dirty: false });
  assert.deepEqual(headSha({ DEMO_HEAD_SHA: 'checkout', DEMO_APP_URL: 'http://localhost:3000' }, git), { sha: 'c'.repeat(40), from: 'checkout' });
  assert.deepEqual(headSha({ DEMO_HEAD_SHA: 'd'.repeat(40) }, git), { sha: 'd'.repeat(40), from: 'DEMO_HEAD_SHA' });
  for (const address of ['https://app.acme.example', 'http://localhost:3000']) assert.throws(() => headSha({ DEMO_APP_URL: address }, git), /DEMO_HEAD_SHA is not set/);
  assert.throws(() => headSha({ DEMO_HEAD_SHA: 'abc1234' }, git), /40-character/);
  assert.throws(() => headSha({ DEMO_HEAD_SHA: 'checkout' }, () => ({ sha: 'c'.repeat(40), dirty: true })), /uncommitted/);
  assert.throws(() => otherShas('console=abc'), /40-character/);
});

test('a flow that installs its own stack is named by the clone it made, never by the checkout of the recorder', () => {
  const git = () => { throw new Error('the checkout was read'); };
  const doc = { flow: { id: 'self-host', title: 'x', ownStack: true }, builtHead: 'e'.repeat(40) };
  assert.deepEqual(manifests.takeHead(doc, { DEMO_APP_URL: 'http://localhost:3000' }, git), { sha: 'e'.repeat(40), from: 'the clone that the take installed' });
  assert.throws(() => manifests.takeHead(doc, { DEMO_HEAD_SHA: 'f'.repeat(40) }, git), /not the commit that this take cloned/);
  assert.throws(() => manifests.takeHead({ ...doc, builtHead: 'fatal: not a git repository' }, {}, git), /could not be read/);
  for (const env of [{}, { DEMO_HEAD_SHA: 'checkout' }]) assert.throws(() => manifests.takeHead({ ...doc, builtHead: undefined }, env, git), /did not install itself/);
  assert.equal(manifests.takeHead({ ...doc, builtHead: undefined }, { DEMO_HEAD_SHA: 'f'.repeat(40) }, git).sha, 'f'.repeat(40));
});

test('what comes up before a result is pressed when it comes, once each time, and the wait ends', async () => {
  const { untilShown } = await import('../demo/recorder/until.ts');
  const play = async (asks, result, pace = {}) => {
    const start = Date.now();
    const now = () => Date.now() - start;
    let presses = 0;
    await untilShown(async () => now() > result, { ready: async () => asks.some(([from, to]) => now() > from && now() < to), press: async () => { presses += 1; } },
      { timeout: 400, every: 5, ...pace });
    return { presses, took: now() };
  };
  assert.equal((await play([[80, 140]], 200)).presses, 1, 'it came late and stayed a moment');
  assert.equal((await play([[30, 60], [120, 150]], 220)).presses, 2, 'it came twice');
  assert.equal((await play([], 60)).presses, 0, 'it never came');
  assert.ok((await play([[0, 9999]], 9999, { again: 100 })).presses >= 3, 'a control that stays is tried again');
  assert.ok((await play([], 9999)).took < 1500, 'nothing came');
});

test('real models are the default and a flow keeps to one line per caption', () => {
  assert.equal(modeFromEnv(undefined), 'real');
  assert.equal(modeFromEnv('fixture'), 'fixture');
  assert.throws(() => modeFromEnv('mock'));
  const step = { name: 'One', caption: 'Something happens.', expected: 'it is there', async run() {} };
  const flow = { id: 'one', title: 'One', subtitle: '', viewports: ['desktop'], account: 'none', steps: [step] };
  assert.deepEqual(flowProblems(flow), []);
  assert.match(flowProblems({ ...flow, steps: [{ ...step, expected: ' ' }] }).join(), /expected result is empty/);
  assert.match(flowProblems({ ...flow, steps: [{ ...step, caption: 'x'.repeat(93) }] }).join(), /longer than one line/);
  assert.match(flowProblems({ ...flow, steps: [step, step] }).join(), /repeats a name/);
  assert.match(flowProblems({ ...flow, shows: [{ kind: 'credential', why: 'x' }] }).join(), /may not show credential/);
  assert.equal(withKnownIssues(flow, '{"One":"the list is slow"}').steps[0].knownIssue, 'the list is slow');
  assert.throws(() => withKnownIssues(flow, '{"Two":"x"}'), /no step/);
  assert.equal(onlySteps(flow, undefined), flow);
  assert.equal(onlySteps(flow, '1').rehearsal, true);
  assert.throws(() => onlySteps(flow, '2'), /steps 1 to 1/);
});

test('the source check wants the whole words of a control, outside comments and tests', (t) => {
  const repo = folder(t);
  write(repo, {
    'frontend/src/Keys.jsx': '// "Rotate key" is planned\n<Button>\n  Create key\n</Button>\n<p>Create key pairs</p>\n<Tab data-testid={`tab-${key}`} />\n',
    'frontend/src/routes/sections/dashboard.jsx': '{ path: "gateway",\n children: [{ path: "keys" }] }',
    'frontend/src/routes/paths.js': 'const ROOTS = { DASHBOARD: "/dashboard" };',
    'console/Inbox.tsx': '<main className="fx-list" data-testid="fx-main">\n<button data-testid="fx-approve">\n<Send testId={busy ? undefined : "fx-send"} />', 'api/page.py': 'return (\n  "Account saved",', 'console/routes.ts': 'template: "/inbox"', 'console/Old.test.tsx': '"fx-gone"',
  });
  const check = new SourceCheck({ repo, console: join(repo, 'console') });
  assert.deepEqual(check.target(app.button('Keys.jsx', 'Create key')), { state: 'found', at: 'frontend/src/Keys.jsx:3' });
  for (const name of ['Rotate key', 'Create', 'key pairs']) assert.equal(check.target(app.button('Keys.jsx', name)).state, 'missing', name);
  assert.equal(check.target(app.testId('Keys.jsx', 'tab-run', { source: '`tab-${key}`' })).state, 'found');
  assert.equal(check.target(app.button('Gone.jsx', 'Create key')).state, 'missing');
  assert.equal(check.target(made('support-app')).state, 'made');
  assert.equal(check.target(consolePage.testId('fx-approve')).state, 'found');
  assert.equal(check.target(consolePage.testId('fx-gone')).state, 'missing');
  assert.equal(check.target(consolePage.testId('fx-list')).state, 'missing', 'a class name is no test id, also beside one');
  assert.equal(check.target(inRepo.heading('api/page.py', 'Account saved')).state, 'found');
  assert.equal(new SourceCheck({ repo }).target(consolePage.testId('fx-approve')).state, 'unchecked');
  assert.equal(check.route('/dashboard/gateway/keys?create=1').state, 'found');
  assert.equal(check.route('/dashboard/gateway/key').state, 'missing');
  assert.equal(check.route('/dashboard/gateway/keys/<KEPT>').state, 'found');
});

test('a command of a take sees only the names it asks for, and must print what it promises', async (t) => {
  const terminal = new Terminal({ PATH: process.env.PATH, FI_API_KEY: 'one', OTHER: 'two' }, { KEPT: 'three' });
  t.after(() => terminal.close());
  const run = await terminal.run('echo "$FI_API_KEY$KEPT-$OTHER-"; case "$HOME" in /home/*|/Users/*) echo own home;; esac', { env: ['FI_API_KEY', 'KEPT'], seconds: 20 });
  assert.deepEqual(run, { output: 'onethree--', code: 0 });
  assert.throws(() => terminal.run('true', { env: ['MISSING'], seconds: 5 }), /MISSING/);
  assert.equal((await terminal.run('echo ready; sleep 60', { until: 'ready', seconds: 20 })).code, null);
  await assert.rejects(terminal.run('echo no', { until: 'ready', seconds: 20 }), /ended before/);
});

test('captions stay on one line on a desktop and wrap on a phone', (t) => {
  const out = join(folder(t), 'captions.ass');
  const captions = (width, height) => {
    execFileSync('python3', ['-c', `import sys; sys.path.insert(0, ${JSON.stringify(join(e2e, 'demo'))}); sys.dont_write_bytecode = True
import postprocess as p
p.write_captions(${JSON.stringify(out)}, [{'chip': '1 · Keys', 'text': ${JSON.stringify('Each app gets its own gateway key. The secret is shown once and stays masked here.')}, 'start': 0, 'end': 5}], ${width}, ${height})`]);
    return readFileSync(out, 'utf8').split('\n').find((line) => line.startsWith('Dialogue:'));
  };
  assert.equal(captions(1440, 900), 'Dialogue: 0,0:00:00.00,0:00:05.00,Cap,,0,0,0,,{\\b1\\fs17\\c&HFF9BA9&}1 · KEYS{\\b0\\fs25\\c&HFFFFFF&}    Each app gets its own gateway key. The secret is shown once and stays masked here.');
  const phone = captions(390, 956).split('}').at(-1).split('\\N').filter(Boolean);
  assert.ok(phone.length > 1 && phone.every((line) => line.length <= 40), phone.join('|'));
});

const runSh = (args, env = {}) => spawnSync('bash', ['demo/run.sh', ...args], { cwd: e2e, encoding: 'utf8',
  env: { ...process.env, DEMO_SOURCE_CHECK: 'off', DEMO_APP_URL: '', DEMO_OUT: '', ...env } });

// Playwright and the editor are stood in for, so this runs without a browser, ffmpeg or tesseract.
test('the finished frames are read unless that is switched off', (t) => {
  const bin = folder(t);
  const out = folder(t);
  const stub = (name, text) => writeFileSync(join(bin, name), `#!/bin/bash\n${text}\n`, { mode: 0o755 });
  stub('npx', `mkdir -p "$DEMO_OUT/studio-desktop"; echo film > "$DEMO_OUT/studio-desktop/raw.webm"
echo '${events({ ended: true }).replace('"ended":true', '"ended": true')}' > "$DEMO_OUT/studio-desktop/events.json"
echo '${text}' > "$DEMO_OUT/studio-desktop/screen-text.jsonl"`);
  stub('python3', `echo "$@" >> "${bin}/asked"`);
  const env = { PATH: `${bin}:${process.env.PATH}`, DEMO_APP_URL: 'http://localhost:3000', DEMO_HEAD_SHA: 'a'.repeat(40), DEMO_OUT_ROOT: out };
  for (const setting of ['', 'off']) runSh(['studio', 'take-1'], { ...env, DEMO_FRAME_AUDIT: setting });
  const [read, off] = readFileSync(join(bin, 'asked'), 'utf8').trim().split('\n');
  assert.match(read, /--read-frames$/);
  assert.doesNotMatch(off, /--read-frames/);
});

// The selectors are not compared with the frontend here: a renamed button must not turn this suite red in a pull
// request that never touched the demos. `demo/run.sh flows` compares them, before a take.
test('every flow runs dry: named steps, an expected result for each, and something on screen that proves it', (t) => {
  assert.deepEqual(readdirSync(join(e2e, 'demo/flows')).sort(), FLOWS.map((name) => `${name}.flow.ts`).sort());
  const reports = folder(t);
  const all = runSh(['flows'], { DEMO_DRY_REPORT: reports });
  assert.equal(all.status, 0, all.stdout + all.stderr);
  for (const name of FLOWS) {
    const report = JSON.parse(readFileSync(join(reports, `${name}-desktop.json`), 'utf8'));
    assert.deepEqual(report.problems, []);
    assert.ok(new Set(report.lines.map((line) => line.step)).size >= 3, name);
  }
});

test('one flow runs dry by its name, and nothing is recorded without an address', () => {
  const dry = runSh(['gateway']);
  assert.equal(dry.status, 0, dry.stdout + dry.stderr);
  assert.match(dry.stdout, /dry run, nothing is recorded/);
  assert.match(dry.stdout, /Expected: AI Gateway credits/);
  // On a cloud deployment the sign-up page asks for no password; it is set through the link in the e-mail.
  const steps = dry.stdout.split(/^  \d /m);
  assert.doesNotMatch(steps.find((step) => step.startsWith('Sign up')), /password" ?(?:in|into)|<DEMO_SIGNUP_PASSWORD>/);
  assert.match(steps.find((step) => step.startsWith('Set the password')), /open \/auth\/jwt\/verify\/<DEMO_SIGNUP_LINK>/);
  // The first sign-up uses the address up, so the phone take asks for one of its own.
  const [desktop, phone] = dry.stdout.split(/^(?=AI Gateway \(gateway, phone\))/m);
  assert.match(desktop, /DEMO_SIGNUP_EMAIL \(/);
  assert.doesNotMatch(phone, /DEMO_SIGNUP_EMAIL \(/);
  assert.match(phone, /DEMO_SIGNUP_EMAIL_PHONE \(/);
  assert.match(desktop, /needs of the stack for a real take:\n\s+a cloud deployment/);
  assert.match(dry.stdout, /DEMO_HEAD_SHA \(/);
  assert.doesNotMatch(runSh(['self-host']).stdout, /DEMO_HEAD_SHA \(/);
  assert.equal(runSh(['no-such-flow']).status, 2);
  const take = runSh(['gateway', 'take-1']);
  assert.notEqual(take.status, 0);
  assert.match(take.stderr, /DEMO_APP_URL/);
  const unnamed = runSh(['gateway', 'take-1'], { DEMO_APP_URL: 'http://localhost:3000', DEMO_HEAD_SHA: '', DEMO_OUT_ROOT: '/nonexistent' });
  assert.notEqual(unnamed.status, 0);
  assert.match(unnamed.stderr, /DEMO_HEAD_SHA is not set/);
});
