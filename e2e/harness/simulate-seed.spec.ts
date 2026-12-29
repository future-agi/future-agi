import { test, expect } from '@playwright/test';
import { buildHarnessEnvironmentSeedOptions, resolveBackendContainer } from '../lib/simulate-seed';

// Only the Docker listing boundary is replaced. The same parser and selector
// used by OBS-E2E-034 runs without a browser, stack, or shared process env.
function row(name: string, project: string, service: string, port?: number): string {
  return [name, port ? `127.0.0.1:${port}->5432/tcp` : '', project, service].join('\t');
}

function resolve(rows: string[], port = 25432, override = ''): string {
  return resolveBackendContainer(`postgresql://localhost:${port}/test_e2e`, override,
    () => rows.join('\n'));
}

for (const service of ['backend', 'app']) {
  test(`simulation seeding finds the ${service} runtime by compose labels, not its name`, () => {
    expect(resolve([
      row('custom-database-name', 'selected', 'postgres', 25432),
      row('custom-runtime-name', 'selected', service),
      row('selected-worker-1', 'selected', 'worker'),
    ])).toBe('custom-runtime-name');
  });
}

for (const [port, expected] of [[25432, 'distributed-api'], [35432, 'standalone-app']] as const) {
  test(`simulation seeding selects only the stack publishing Postgres port ${port}`, () => {
    expect(resolve([
      row('distributed-pg', 'distributed', 'postgres', 25432),
      row('distributed-api', 'distributed', 'backend'),
      row('standalone-pg', 'standalone', 'postgres', 35432),
      row('standalone-app', 'standalone', 'app'),
    ], port)).toBe(expected);
  });
}

test('simulation seeding refuses a runtime in another project even if its name looks right', () => {
  expect(() => resolve([
    row('selected-postgres-1', 'selected', 'postgres', 25432),
    row('selected-backend-1', 'other-project', 'backend'),
    row('selected-app-1', 'selected-prefix-neighbour', 'app'),
  ])).toThrow('expected exactly one running backend/app service, found 0');
});

test('simulation seeding refuses when the selected stack has no Django runtime', () => {
  expect(() => resolve([
    row('selected-postgres-1', 'selected', 'postgres', 25432),
    row('selected-worker-1', 'selected', 'worker'),
  ])).toThrow('expected exactly one running backend/app service, found 0');
});

for (const services of [['backend', 'app'], ['backend', 'backend']]) {
  test(`simulation seeding refuses ambiguous runtimes (${services.join(', ')})`, () => {
    expect(() => resolve([
      row('selected-postgres-1', 'selected', 'postgres', 25432),
      ...services.map((service, index) => row(`runtime-${index}`, 'selected', service)),
    ])).toThrow('expected exactly one running backend/app service, found 2');
  });
}

test('simulation seeding refuses an absent Postgres without falling back to another stack', () => {
  expect(() => resolve([
    row('other-postgres-1', 'other', 'postgres', 35432),
    row('other-backend-1', 'other', 'backend'),
  ])).toThrow('expected exactly one running compose Postgres on port 25432');
});

test('simulation seeding refuses ambiguous Postgres owners', () => {
  expect(() => resolve([
    row('first-postgres-1', 'first', 'postgres', 25432),
    row('second-postgres-1', 'second', 'postgres', 25432),
    row('first-backend-1', 'first', 'backend'),
  ])).toThrow('expected exactly one running compose Postgres on port 25432');
});

test('simulation seeding refuses a Postgres without a compose project label', () => {
  expect(() => resolve([
    row('looks-like-a-project-postgres-1', '', 'postgres', 25432),
    row('looks-like-a-project-backend-1', 'looks-like-a-project', 'backend'),
  ])).toThrow('with a project label');
});

test('simulation seeding keeps the explicit override without discovering or guessing a stack', () => {
  const container = resolveBackendContainer('not-a-url', 'explicit-runtime', () => {
    throw new Error('Docker discovery must not run for an explicit override');
  });
  expect(container).toBe('explicit-runtime');
});

test('harness environment seed leaves opt-in completedRuns and batches null when omitted', () => {
  const options = buildHarnessEnvironmentSeedOptions({ refunds: 2, lookups: 1 });
  expect(options.completed_runs).toBeNull();
  expect(options.batches).toBeNull();
  expect(options.editable_scenarios).toBe(false);
  expect(options.must_pass_keys).toBeNull();
  expect(options.use_cases).toBeNull();
  expect(options.refunds).toBe(2);
  expect(options.lookups).toBe(1);
});

test('harness environment seed leaves chat_eval null when omitted and passes chatEval through', () => {
  expect(buildHarnessEnvironmentSeedOptions({}).chat_eval).toBeNull();
  const chatCalls = [{ reply: 'Looking.', outcome: 'passed' as const, eval: 'input_missing' as const }];
  const options = buildHarnessEnvironmentSeedOptions({ chatCalls, chatEval: { name: 'e2e-eval' } });
  expect(options.chat_eval).toEqual({ name: 'e2e-eval' });
  expect(options.chat_calls).toEqual(chatCalls);
});

test('harness environment seed leaves harness_managed_eval null when omitted and passes harnessManagedEval through', () => {
  expect(buildHarnessEnvironmentSeedOptions({}).harness_managed_eval).toBeNull();
  const options = buildHarnessEnvironmentSeedOptions({
    harnessManagedEval: { name: 'e2e-harness-col' },
  });
  expect(options.harness_managed_eval).toEqual({ name: 'e2e-harness-col' });
});

test('harness environment seed serializes completedRuns and batches with snake_case minutes_ago', () => {
  const options = buildHarnessEnvironmentSeedOptions({
    completedRuns: [
      {
        outcomes: {
          '@0': ['passed', 'failed', { outcome: 'passed', comparable: false }],
        },
        minutesAgo: 15,
      },
      {
        outcomes: { '@1': ['passed'] },
      },
    ],
    batches: [
      { source: 'derived', label: 'Built from agent', keys: ['@0'], minutesAgo: 60 },
      { source: 'manual', keys: ['@1'] },
    ],
    editableScenarios: true,
    mustPassKeys: ['@0', '@2'],
    useCases: { '@0': 'Process refund request', '@2': 'Check order status' },
  });
  expect(options.editable_scenarios).toBe(true);
  expect(options.must_pass_keys).toEqual(['@0', '@2']);
  expect(options.use_cases).toEqual({ '@0': 'Process refund request', '@2': 'Check order status' });
  expect(options.completed_runs).toEqual([
    {
      outcomes: { '@0': ['passed', 'failed', { outcome: 'passed', comparable: false }] },
      minutes_ago: 15,
    },
    {
      outcomes: { '@1': ['passed'] },
    },
  ]);
  expect(options.batches).toEqual([
    { source: 'derived', label: 'Built from agent', keys: ['@0'], minutes_ago: 60 },
    { source: 'manual', keys: ['@1'] },
  ]);
});
