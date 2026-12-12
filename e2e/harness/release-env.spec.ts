import { test, expect } from '@playwright/test';
import { parseReleasedParts, classifyReleasedParts, parseUnknownPartEvents, redactUnknownPartEvents,
  evaluateReleaseLine, readServerReleaseEnv, ReleaseEnvBlocked, type PartRegistry } from '../lib/release-env';

const registry: PartRegistry = { declared: ['hub_cli', 'deploy_cli', 'agent_observe'],
  peer: ['console_emergency_stop', 'agent_ownership', 'console_otlp', 'usage_spend'] };

test('parseReleasedParts normalises like readiness.released_parts', () => {
  expect(parseReleasedParts(' deploy_cli , HUB_CLI,,')).toEqual(['deploy_cli', 'hub_cli']);
  expect(parseReleasedParts('hub_cli,hub_cli')).toEqual(['hub_cli']);
  expect(parseReleasedParts('')).toEqual([]);
  expect(parseReleasedParts(undefined)).toEqual([]);
  expect(parseReleasedParts(null)).toEqual([]);
});

test('classifyReleasedParts separates FA-declared, EE peer and unknown names', () => {
  expect(classifyReleasedParts(['hub_cli', 'console_otlp', 'typo_part'], registry))
    .toEqual({ declared: ['hub_cli'], peer: ['console_otlp'], unknown: ['typo_part'] });
});

test('parseUnknownPartEvents reads key=value and JSON log lines, ignores other lines', () => {
  const log = [
    "2026-11-21 info other_event parts=['hub_cli']",
    "2026-11-21 warning omega_readiness_unknown_parts parts=['zz_one', 'zz_two']",
    '{"event": "omega_readiness_unknown_parts", "parts": ["console_otlp"], "level": "warning"}',
    'omega_readiness_unknown_parts parts=[]',
  ].join('\n');
  expect(parseUnknownPartEvents(log)).toEqual([['zz_one', 'zz_two'], ['console_otlp'], []]);
});

test('redactUnknownPartEvents publishes only forbidden names, a count and a digest', () => {
  const out = redactUnknownPartEvents([['zz_secretish', 'console_otlp'], ['agent_ownership']],
    ['console_emergency_stop', 'agent_ownership', 'console_otlp']);
  expect(out.events).toBe(2);
  expect(out.forbiddenSeen).toEqual(['agent_ownership', 'console_otlp']);
  expect(out.otherCount).toBe(1);
  expect(out.otherDigest).toMatch(/^sha256:[a-f0-9]{64}$/);
  expect(JSON.stringify(out)).not.toContain('zz_secretish');
});

test('evaluateReleaseLine: FA equals approved, EE equals approved, no forbidden unknown-name log', () => {
  const base = { faRaw: 'hub_cli,console_otlp', eeRaw: 'hub_cli,console_otlp', approved: ['console_otlp', 'hub_cli'],
    registry, logs: { events: 0, forbiddenSeen: [], otherCount: 0, otherDigest: null }, eeServed: true };
  expect(evaluateReleaseLine(base)).toEqual({ ok: true, failures: [] });
  expect(evaluateReleaseLine({ ...base, faRaw: 'hub_cli' }).failures).toContain('FA_PARTS_DIFFER_FROM_APPROVED');
  expect(evaluateReleaseLine({ ...base, eeRaw: '' }).failures).toContain('EE_PARTS_DIFFER_FROM_APPROVED');
  expect(evaluateReleaseLine({ ...base, logs: { ...base.logs, forbiddenSeen: ['console_otlp'] } }).failures)
    .toContain('UNKNOWN_PART_LOGGED_FOR_PEER_NAME');
  // both empty is the other approved state
  expect(evaluateReleaseLine({ ...base, faRaw: '', eeRaw: '', approved: [] }).ok).toBe(true);
});

test('evaluateReleaseLine: absent EE arm allows only FA-owned approved parts', () => {
  const base = { faRaw: 'hub_cli', approved: ['hub_cli'], registry, eeServed: false,
    logs: { events: 0, forbiddenSeen: [], otherCount: 0, otherDigest: null } };
  expect(evaluateReleaseLine(base).ok).toBe(true);
  expect(evaluateReleaseLine({ ...base, faRaw: 'hub_cli,console_otlp', approved: ['hub_cli', 'console_otlp'] }).failures)
    .toContain('EE_OWNED_NAME_ON_FA_IN_ABSENT_ARM');
});

test('evaluateReleaseLine refuses without approved ownership from LM-708 (BLOCKED, never a pass)', () => {
  expect(() => evaluateReleaseLine({ faRaw: '', eeRaw: '', approved: undefined, registry, eeServed: true,
    logs: { events: 0, forbiddenSeen: [], otherCount: 0, otherDigest: null } }))
    .toThrow(ReleaseEnvBlocked);
});

test('readServerReleaseEnv runs one fixed read-only script and parses its JSON', () => {
  const calls: Array<{ service: string; script: string }> = [];
  const read = readServerReleaseEnv((service, script) => {
    calls.push({ service, script });
    return JSON.stringify({ released: 'hub_cli', declared: ['hub_cli'], peer: ['console_otlp'] });
  }, 'backend');
  expect(read).toEqual({ raw: 'hub_cli', registry: { declared: ['hub_cli'], peer: ['console_otlp'] } });
  expect(calls).toHaveLength(1);
  expect(calls[0].service).toBe('backend');
  expect(calls[0].script).not.toMatch(/\.save\(|\.delete\(|\.create\(|UPDATE |INSERT |DELETE /);
  expect(() => readServerReleaseEnv(() => 'not json', 'backend')).toThrow(ReleaseEnvBlocked);
});
