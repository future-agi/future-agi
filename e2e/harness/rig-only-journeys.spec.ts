// HR-JRN-01 rig-only journeys (fi-security ruling, 2026-11-21): offline checks of the
// switch in flows/journeys/publication-contract.ts. No stack, no browser, no provisioning.
import { test, expect } from '@playwright/test';
import { createHash } from 'node:crypto';
import { mkdtempSync, readFileSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import {
  JOURNEY_PUBLICATION_ACCEPTED, RIG_ONLY_JOURNEYS_LIST, journeyRunAdmitted, rigOnlyJourneyAdmission, rigOnlyTitleGrep,
  type RigOnlyEntry,
} from '../flows/journeys/publication-contract';

const LIST = { entries: [
  { file: 'flows/journeys/alpha.spec.ts', line: 10, title: 'JRN-E2E-900.L1: first leg' },
  { file: 'flows/walks/beta.spec.ts', line: 20, title: 'JRN-E2E-901.L1.once: second (leg)' },
] };
const sha = (text: string) => createHash('sha256').update(text).digest('hex');
function fixture(list: unknown = LIST, admission?: (listText: string) => string | undefined) {
  const dir = mkdtempSync(join(tmpdir(), 'rig-only-'));
  const files = { list: join(dir, 'list.json'), admission: join(dir, 'admission') };
  const listText = JSON.stringify(list);
  writeFileSync(files.list, listText);
  const body = admission ? admission(listText) : sha(listText);
  if (body !== undefined) writeFileSync(files.admission, body);
  return files;
}
const NO_CI = {} as NodeJS.ProcessEnv;

test('rig-only: the publication boundary itself stays unaccepted', () => {
  expect(JOURNEY_PUBLICATION_ACCEPTED).toBe(false);
});

test('rig-only: without the admission file nothing is admitted', () => {
  const files = fixture(LIST, () => undefined);
  expect(rigOnlyJourneyAdmission(NO_CI, files)).toEqual({ admitted: false, reason: 'RIG_ONLY_NOT_REQUESTED' });
  expect(journeyRunAdmitted('flows/journeys/alpha.spec.ts', NO_CI, files)).toBe(false);
});

for (const [key, value] of [['CI', 'true'], ['GITHUB_ACTIONS', 'true'], ['CI', '1'], ['GITLAB_CI', 'true'],
  ['BUILDKITE', 'true'], ['E2E_UPLOAD', '1'], ['E2E_PUBLISH', 'yes']] as const) {
  test(`rig-only: the switch is refused under ${key}=${value} and the journeys stay skipped`, () => {
    const files = fixture();
    const env = { [key]: value } as NodeJS.ProcessEnv;
    expect(rigOnlyJourneyAdmission(env, files)).toEqual({ admitted: false, reason: `RIG_ONLY_REFUSED_UNDER_CI:${key}` });
    expect(journeyRunAdmitted('flows/journeys/alpha.spec.ts', env, files)).toBe(false);
  });
}

test('rig-only: an admission that names another list (or an edited list) is refused', () => {
  const files = fixture(LIST, () => sha('another list'));
  expect(rigOnlyJourneyAdmission(NO_CI, files)).toEqual({ admitted: false, reason: 'RIG_ONLY_ADMISSION_NAMES_ANOTHER_LIST' });
});

test('rig-only: an empty or malformed list admits nothing', () => {
  for (const list of [{ entries: [] }, { entries: [{ file: '../escape.spec.ts', line: 1, title: 'x' }] },
    { entries: [{ file: 'flows/a.spec.ts', title: 'x' }] }, { specs: ['flows/a.spec.ts'] }]) {
    expect(rigOnlyJourneyAdmission(NO_CI, fixture(list))).toEqual({ admitted: false, reason: 'RIG_ONLY_LIST_EMPTY_OR_INVALID' });
  }
});

test('rig-only: a valid admission opens exactly the listed spec files', () => {
  const files = fixture();
  expect(rigOnlyJourneyAdmission(NO_CI, files)).toEqual({ admitted: true, entries: LIST.entries });
  expect(journeyRunAdmitted('flows/journeys/alpha.spec.ts', NO_CI, files)).toBe(true);
  expect(journeyRunAdmitted('flows/walks/beta.spec.ts', NO_CI, files)).toBe(true);
  expect(journeyRunAdmitted('flows/journeys/gamma.spec.ts', NO_CI, files)).toBe(false);
});

test('rig-only: the title grep runs exactly the listed file and title pairs', () => {
  const grep = rigOnlyTitleGrep(LIST.entries as RigOnlyEntry[]);
  // Playwright greps " <file> <describe titles> <title>".
  expect(grep.test(' flows/journeys/alpha.spec.ts JRN-E2E-900.L1: first leg')).toBe(true);
  expect(grep.test(' flows/journeys/alpha.spec.ts A describe JRN-E2E-900.L1: first leg')).toBe(true);
  expect(grep.test(' flows/walks/beta.spec.ts JRN-E2E-901.L1.once: second (leg)')).toBe(true);
  expect(grep.test(' flows/journeys/alpha.spec.ts JRN-E2E-900.L2: another leg')).toBe(false);
  expect(grep.test(' flows/journeys/other.spec.ts JRN-E2E-900.L1: first leg')).toBe(false);
  expect(grep.test(' flows/journeys/alpha.spec.ts JRN-E2E-900.L1: first leg, extended')).toBe(false);
  expect(grep.test(' flows/walks/beta.spec.ts JRN-E2E-901.L1.once: second Xleg)')).toBe(false);
});

test('rig-only: the title grep matches listed tests that carry tags, and only those', () => {
  const grep = rigOnlyTitleGrep(LIST.entries as RigOnlyEntry[]);
  // Playwright appends the test's tags to the grep title.
  expect(grep.test(' chromium flows/journeys/alpha.spec.ts JRN-E2E-900.L1: first leg @flow @journey @journey-J90')).toBe(true);
  expect(grep.test(' firefox flows/walks/beta.spec.ts Outer JRN-E2E-901.L1.once: second (leg) @flow @mock-provider')).toBe(true);
  // A longer title that only starts with a listed one is still refused, tagged or not.
  expect(grep.test(' chromium flows/journeys/alpha.spec.ts JRN-E2E-900.L1: first leg, extended @flow')).toBe(false);
  // Text after the title that is not a tag list is refused.
  expect(grep.test(' chromium flows/journeys/alpha.spec.ts JRN-E2E-900.L1: first leg and more @flow')).toBe(false);
});

test('rig-only: the committed list is exactly walk-lead\'s signed-off 58 tests', () => {
  const list = JSON.parse(readFileSync(RIG_ONLY_JOURNEYS_LIST, 'utf8'));
  expect(list.signoff.by).toBe('walk-lead');
  expect(list.signoff.sha256).toMatch(/^c360d303[0-9a-f]{56}$/);
  expect(list.entries).toHaveLength(58);
  expect(new Set(list.entries.map((e: RigOnlyEntry) => e.file))).toEqual(new Set([
    'flows/journeys/console-admin-controls.spec.ts', 'flows/journeys/console-core-run.spec.ts',
    'flows/journeys/console-eval-gated-version.spec.ts', 'flows/journeys/console-triggers-cost.spec.ts',
    'flows/journeys/default-off-census.spec.ts', 'flows/journeys/default-off-surfaces.spec.ts',
    'flows/journeys/two-tenant-isolation.spec.ts', 'flows/walks/host-channel-revocation.spec.ts']));
});
