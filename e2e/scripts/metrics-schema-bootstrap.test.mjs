import test from 'node:test';
import assert from 'node:assert/strict';
import { readdir, readFile } from 'node:fs/promises';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import YAML from 'yaml';

const root = fileURLToPath(new URL('../../', import.meta.url));
const schemaDir = path.join(root, 'futureagi/tracer/services/trajectdb/schema');
const installer = path.join(root, 'futureagi/tracer/services/derived_metrics/schema_install.py');
const INSTALLER = 'tracer.services.derived_metrics.schema_install';
const services = async (file) => YAML.parse(await readFile(path.join(root, file), 'utf8'), {
  customTags: ['!reset', '!override'].map(tag => ({ tag, collection: 'seq', resolve: value => value })),
  merge: true,
}).services;

// DASH-E2E-017's refresh can only publish if the root job applies the Metrics
// tables and this stack turns Metrics on for it.
test('the E2E stack applies the Metrics schema before metric services start', async () => {
  const base = await services('docker-compose.distributed.yml');
  const job = base['metrics-schema-bootstrap'];
  assert.deepEqual(job.entrypoint, ['python', '-m', INSTALLER]);
  assert.deepEqual(job.command, ['--apply', '--advisory'], 'no --force, no key in argv; never blocks startup');
  assert.equal(job.depends_on['trajectdb-bootstrap'].condition, 'service_completed_successfully');

  // The installer's one file list: every packaged file that makes a Metrics
  // table, and the core tables those read.
  const source = await readFile(installer, 'utf8');
  const start = source.indexOf('FILES = (');
  const files = [...source.slice(start, source.indexOf(')', start)).matchAll(/"(\d{3}_[a-z0-9_]+\.sql)"/g)]
    .map(match => match[1]);
  const packaged = (await readdir(schemaDir)).filter(name => /^\d{3}_.*\.sql$/.test(name)).sort();
  assert.ok(files.every(name => packaged.includes(name)), files.join());
  assert.deepEqual(files, ['001_builtin_extensions.sql', '002_core_tables.sql', '004_derived_metrics.sql']);
  assert.deepEqual(packaged.filter(name => name.includes('metric')), ['004_derived_metrics.sql']);

  const all = await services('e2e/stack/docker-compose.e2e.yml');
  const e2e = all['metrics-schema-bootstrap'];
  assert.equal(e2e.environment.METRICS_ENABLED, '1');
  assert.ok(!('entrypoint' in e2e) && !('command' in e2e), 'the root job runs unchanged');
  assert.equal(e2e.environment.FUTURE_AGI_TELEMETRY_URL, 'http://127.0.0.1:9');
  assert.equal(e2e.environment.FUTURE_AGI_TELEMETRY_DISABLED, 'true');
  for (const name of ['backend', 'worker', 'worker-default']) {
    assert.equal(base[name].depends_on['metrics-schema-bootstrap'].condition, 'service_completed_successfully', name);
  }
  for (const name of ['backend', 'worker', 'worker-tasks-s', 'worker-tasks-l', 'worker-exact-aggregation']) {
    assert.equal(all[name].depends_on['metrics-schema-bootstrap'].condition, 'service_completed_successfully', name);
  }
});

// Standalone has no compose job for it: bin/e2e runs the same installer in the
// app container once the app's bootstrap has finished (a no-op when that
// bootstrap already applied it). There a failure stops the run: no --advisory.
test('Standalone applies the Metrics schema with the same installer', async () => {
  const script = await readFile(path.join(root, 'bin/e2e'), 'utf8');
  const standalone = script.slice(script.indexOf('if [[ "${E2E_STACK:-distributed}" == standalone ]]; then\n    # Distributed applies'));
  const apply = standalone.slice(standalone.indexOf('Applying the Metrics schema'), standalone.indexOf('phase metrics-schema'));
  assert.match(apply, /exec -T -w \/app\/backend .* app \\\n\s+python -m tracer\.services\.derived_metrics\.schema_install --apply\n/s);
  assert.ok(!/API_KEY|--advisory|--force/.test(apply), 'no key in argv, no hidden failure, no forced replay');
  // Before the frontend wait, so it precedes every test in this run.
  assert.ok(standalone.indexOf('phase metrics-schema') < standalone.indexOf('Waiting for frontend'));
  // The installer does nothing while Metrics is off.
  const app = (await services('e2e/stack/docker-compose.standalone-e2e.yml')).app;
  assert.equal(app.environment.METRICS_ENABLED, '1');
});
