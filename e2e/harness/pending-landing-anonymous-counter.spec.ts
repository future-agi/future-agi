// The invitation no-write bracket compares the isolated cache before and after a
// real browser GET. The product counts every anonymous request per client address
// (tfc/middleware/auth_monitoring.py, `failed_auth_<ip>`, 300 s) and exempts the
// invitation view from that counter. The browser's other anonymous calls bump the
// counter inside any bracket, so the snapshot leaves it out, and a separate probe
// proves the invitation request itself never writes it. Sources are pinned here.
import { readFileSync } from 'node:fs';
import { test, expect } from '@playwright/test';

const read = (file: string) => readFileSync(new URL(`../${file}`, import.meta.url), 'utf8');

test('cache snapshot leaves out the anonymous-request counter and names the product file', () => {
  const fixture = read('lib/landing_fixture.py');
  const start = fixture.indexOf('def cache_state');
  const body = fixture.slice(start, fixture.indexOf('\ndef ', start + 1));
  expect(body).toContain("startswith('failed_auth_')");
  expect(body).toContain('tfc/middleware/auth_monitoring.py');
});

test('a probe address reads the counter of one synthetic client and is TEST-NET only', () => {
  const fixture = read('lib/landing_fixture.py');
  expect(fixture).toMatch(/def probe_count\(ip\)/);
  expect(fixture).toContain("cache.get('failed_auth_' + ip)");
  expect(fixture).toContain('192\\.0\\.2\\.');
  expect(fixture).toContain("'probeCount'");
});

test('every invite arm proves the invitation GET leaves no counter, with a positive control', () => {
  const checks = read('flows/auth/workspace-landing.invite-checks.ts');
  expect(checks).toMatch(/export async function invitationLeavesNoCounter/);
  expect(checks).toContain('invitation_get_writes_no_anonymous_counter');
  expect(checks).toContain('anonymous_counter_control_is_counted');
  const flow = read('flows/auth/workspace-landing.invites.ts');
  expect(flow).toContain('invitationLeavesNoCounter(');
});
