import test from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

// `bin/e2e up` and `failure-report` against fake docker and curl binaries: no daemon, no network.
// A failed boot prints every container's state line, and the State JSON and a
// tail-capped log only for allowlisted dependency services, then exits with
// Compose's own status. Application containers never have their logs read.
const root = fileURLToPath(new URL('../../', import.meta.url));

// Dependencies: aaa is the Kafka broker, crashed once and restarted; bbb is a
// healthy Postgres. Application containers: ccc never started; ddd is a backend
// bootstrap job whose name contains "postgres" but whose service is not on the
// allowlist; eee is a crash-looping backend; fff has no Compose service label.
const fakeDocker = `#!/usr/bin/env bash
set -u
printf '%s\\n' "$*" >> "$CALL_LOG"
if [[ $1 == compose ]]; then
  for arg in "$@"; do
    case $arg in
      up) exit 17 ;;
      ps)
        [[ $IDS != unavailable ]] || exit 125
        printf '%s\\n' "$IDS"; exit 0 ;;
    esac
  done
  exit 98
fi
if [[ $1 == inspect ]]; then
  [[ $2 == --format ]] || exit 97
  format=$3 id=$4
  case $format in
    *RestartCount*)
      case $id in
        missing) exit 1 ;;
        broken) echo 'minio /minio-1 exited 1 0 none false' ;;
        aaa) echo 'property-catalog-kafka /futureagi-e2e-property-catalog-kafka-1 restarting 1 1 unhealthy false' ;;
        bbb) echo 'postgres /futureagi-e2e-postgres-1 running 0 0 healthy false' ;;
        ccc) echo 'fi-collector /futureagi-e2e-fi-collector-1 created 0 0 none false' ;;
        ddd) echo 'postgres-schema-bootstrap /futureagi-e2e-postgres-schema-bootstrap-1 exited 3 0 none false' ;;
        eee) echo 'backend /futureagi-e2e-backend-1 restarting 1 2 unhealthy true' ;;
        fff) echo '- /stray-1 exited 1 0 none false' ;;
        ggg) echo 'frontend /frontend-1 running 0 0 healthy false' ;;
        hhh) echo 'worker /worker-1 running 0 0 healthy false' ;;
        iii) echo 'redis /redis-1 exited 7 0 none false' ;;
      esac ;;
    '{{json .State}}') echo "{\\"Status\\":\\"state-of-$id\\"}" ;;
    *) exit 96 ;;
  esac
  exit 0
fi
if [[ $1 == logs && \${!#} == broken ]]; then exit 1; fi
if [[ $1 == logs ]]; then echo "first boot of \${!#}"; echo "second boot of \${!#}"; exit 0; fi
exit 99
`;

const run = (dir, log, command = 'up', ids = 'aaa bbb ccc ddd eee fff') => spawnSync('/bin/bash', [path.join(root, 'bin/e2e'), command], {
  cwd: root,
  env: { ...process.env, PATH: `${dir}:${process.env.PATH}`, E2E_STACK: 'distributed',
    E2E_HOST_UPDATE_STATUS_DIR: path.join(dir, 'host-update'), CALL_LOG: log, IDS: ids.split(' ').join('\n') },
  encoding: 'utf8', timeout: 10_000,
});

test('a failed boot reports every state, dependency logs only, and keeps the Compose exit status', t => {
  const dir = mkdtempSync(path.join(tmpdir(), 'boot-failure-report-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const log = path.join(dir, 'calls.log');
  writeFileSync(log, '');
  writeFileSync(path.join(dir, 'docker'), fakeDocker, { mode: 0o755 });
  writeFileSync(path.join(dir, 'curl'), `#!/usr/bin/env bash\nprintf 'curl %s\\n' "$*" >> "$CALL_LOG"\nexit 7\n`, { mode: 0o755 });

  const result = run(dir, log);
  assert.equal(result.error, undefined);
  assert.equal(result.status, 17, result.stderr);
  assert.doesNotMatch(result.stdout, /E2E stack ready:/);

  const calls = readFileSync(log, 'utf8').trim().split('\n');
  assert.ok(!calls.some(call => call.startsWith('curl ')), 'readiness probes must not run after a failed boot');
  // Never a bare inspect, and never a format that reaches the container config
  // or environment: those print credentials.
  const inspects = calls.filter(call => call.startsWith('inspect '));
  assert.ok(inspects.length > 0);
  for (const call of inspects) {
    assert.match(call, /^inspect --format \S/);
    assert.doesNotMatch(call, /\.Config\.Env|json \.Config|\{\{json \.\}\}|\.Args|\.Path/);
  }
  // The service label is read from the state-line format, not by name.
  assert.ok(inspects.some(call => call.includes('{{with index .Config.Labels "com.docker.compose.service"}}')));
  // State JSON (health probe output) and logs only for the allowlisted
  // dependency services, and the logs tail-capped.
  assert.deepEqual(inspects.filter(call => call.includes('{{json .State}}')).map(call => call.split(' ').at(-1)), ['aaa', 'bbb']);
  assert.deepEqual(calls.filter(call => call.startsWith('logs ')), ['logs --timestamps --tail 300 aaa', 'logs --timestamps --tail 300 bbb']);

  const report = result.stderr;
  for (const line of [
    'futureagi-e2e-property-catalog-kafka-1 service=property-catalog-kafka status=restarting exit=1 restarts=1 health=unhealthy oom_killed=false',
    'futureagi-e2e-postgres-1 service=postgres status=running exit=0 restarts=0 health=healthy oom_killed=false',
    'futureagi-e2e-fi-collector-1 service=fi-collector status=created exit=0 restarts=0 health=none oom_killed=false',
    'futureagi-e2e-postgres-schema-bootstrap-1 service=postgres-schema-bootstrap status=exited exit=3 restarts=0 health=none oom_killed=false',
    'futureagi-e2e-backend-1 service=backend status=restarting exit=1 restarts=2 health=unhealthy oom_killed=true',
    'stray-1 service=- status=exited exit=1 restarts=0 health=none oom_killed=false',
  ]) assert.ok(report.includes(line), `missing state line: ${line}\n${report}`);
  assert.match(report, /=== futureagi-e2e-property-catalog-kafka-1: state and health probes ===\n\{"Status":"state-of-aaa"\}\n=== futureagi-e2e-property-catalog-kafka-1: last 300 log lines, all restarts ===\nfirst boot of aaa\nsecond boot of aaa\n/);
  assert.match(report, /=== futureagi-e2e-postgres-1: state and health probes ===\n\{"Status":"state-of-bbb"\}\n/);
  // Application containers: the state line and nothing else.
  assert.doesNotMatch(report, /state-of-(ccc|ddd|eee|fff)|boot of (ccc|ddd|eee|fff)/);
  for (const name of ['fi-collector-1', 'postgres-schema-bootstrap-1', 'backend-1', 'stray-1']) {
    assert.doesNotMatch(report, new RegExp(`=== (futureagi-e2e-)?${name}:`));
  }
});

test('a report that cannot list containers still exits with the Compose status', t => {
  const dir = mkdtempSync(path.join(tmpdir(), 'boot-failure-report-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const log = path.join(dir, 'calls.log');
  writeFileSync(log, '');
  // Compose fails both the boot and the listing; docker inspect/logs must not be reached.
  writeFileSync(path.join(dir, 'docker'), `#!/usr/bin/env bash\nprintf '%s\\n' "$*" >> "$CALL_LOG"\nfor arg in "$@"; do [[ $arg == up ]] && exit 1; done\nexit 125\n`, { mode: 0o755 });
  writeFileSync(path.join(dir, 'curl'), `#!/usr/bin/env bash\nexit 7\n`, { mode: 0o755 });

  const result = run(dir, log);
  assert.equal(result.error, undefined);
  assert.equal(result.status, 1, result.stderr);
  const calls = readFileSync(log, 'utf8').trim().split('\n');
  assert.equal(calls.length, 2, calls.join('\n'));
  assert.match(calls[1], / ps --all --quiet$/);
});

function failureReport(t, ids) {
  const dir = mkdtempSync(path.join(tmpdir(), 'failure-report-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const log = path.join(dir, 'calls.log');
  writeFileSync(path.join(dir, 'docker'), fakeDocker, { mode: 0o755 });
  const result = run(dir, log, 'failure-report', ids);
  assert.equal(result.status, 0, result.stderr);
  return { calls: readFileSync(log, 'utf8').trim().split('\n'), report: result.stdout };
}

test('a failed run lists every state and tails only dependency containers', t => {
  const { calls, report } = failureReport(t, 'aaa bbb ccc ddd eee fff ggg hhh iii');
  assert.match(calls[0], / ps --all --quiet$/);
  for (const service of ['property-catalog-kafka', 'postgres', 'fi-collector', 'postgres-schema-bootstrap',
    'backend', '-', 'frontend', 'worker', 'redis']) {
    assert.ok(report.includes(`service=${service} status=`), service);
  }
  assert.match(report, /service=redis status=exited exit=7/);
  assert.deepEqual(calls.filter(call => /\blogs\b/.test(call)), [
    'logs --timestamps --tail 200 aaa', 'logs --timestamps --tail 200 bbb', 'logs --timestamps --tail 200 iii',
  ]);
  assert.match(report, /first boot of iii/);
  assert.doesNotMatch(report, /state-of-/);
});

test('an empty, unavailable or application-only stack never falls back to all logs', t => {
  for (const ids of ['', 'unavailable', 'ddd eee fff ggg hhh']) {
    const { calls } = failureReport(t, ids);
    assert.match(calls[0], / ps --all --quiet$/);
    assert.ok(!calls.some(call => /\blogs\b/.test(call)), calls.join('\n'));
  }
});

test('failed inspection or log reads do not stop the remaining diagnostics', t => {
  const { report } = failureReport(t, 'missing broken bbb');
  assert.match(report, /service=minio status=exited/);
  assert.match(report, /first boot of bbb/);
});
