import { createHash } from 'node:crypto';
import { existsSync, readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

// Journey adoption gate, not a replacement harness. There is deliberately no
// environment override: a filename or E2E_VALUE_FREE=1 cannot establish review
// acceptance. The harness owner must supply an accepted publication boundary;
// its integration and proof replace this gate in a separate 713 ledger row.
// Latest independent record: HR-JRN-01-R4-REVIEW-1028.json, verify.state=blocked
// at 0a4202724e030910271901a426b30d0f3334c598 (three publication findings).
export const JOURNEY_PUBLICATION_ACCEPTED: boolean = false;
export const JOURNEY_PUBLICATION_GAP =
  'HARNESS-GAP HR-JRN-01: no accepted value-free ScopeActors/report publication path; refuse before provisioning, including W00 dependencies; raw private reports plus sanitized pulls do not satisfy this contract';

export function requireJourneyPublication(): void {
  if (!JOURNEY_PUBLICATION_ACCEPTED && !rigOnlyJourneyAdmission().admitted) throw new Error(JOURNEY_PUBLICATION_GAP);
  if (process.env.E2E_VALUE_FREE !== '1') throw new Error('JOURNEY_VALUE_FREE_REQUIRED');
}

// Rig-only execution (fi-security HR-JRN-01 rig-only ruling, 2026-11-21). The
// publication boundary stays unaccepted (JOURNEY_PUBLICATION_ACCEPTED above is
// false); a rig job may still RUN the named journeys, results internal only.
// - R1: the switch is a file the rig recipe writes (RIG_ONLY_ADMISSION_FILE,
//   ignored by git), never an environment variable a CI job could inherit. Under
//   any CI marker the switch is refused and the journeys stay skipped.
// - R6: it enables exactly the specs named in the committed RIG_ONLY_JOURNEYS_LIST,
//   and the admission file must hold that list's sha256, so a journey added to the
//   list later is not enabled by an older admission.
// - R2: a rig-only run is marked RIG_ONLY_PUBLICATION_MARK in its report.
export const RIG_ONLY_PUBLICATION_MARK = 'internal: publication not accepted';
export const RIG_ONLY_JOURNEYS_LIST = fileURLToPath(new URL('./rig-only-journeys.json', import.meta.url));
export const RIG_ONLY_ADMISSION_FILE = fileURLToPath(new URL('../../.rig-only-journeys', import.meta.url));
/** Environment markers of a CI or publishing pipeline; any non-empty value other than 'false' or '0' refuses. */
export const CI_MARKERS = ['CI', 'GITHUB_ACTIONS', 'GITLAB_CI', 'BUILDKITE', 'CIRCLECI', 'JENKINS_URL', 'TF_BUILD',
  'TEAMCITY_VERSION', 'CODEBUILD_BUILD_ID', 'E2E_PUBLISH', 'E2E_UPLOAD'] as const;

export type RigOnlyEntry = { file: string; line: number; title: string };
export type RigOnlyAdmission = { admitted: true; entries: readonly RigOnlyEntry[] } | { admitted: false; reason: string };
type ListFiles = { list: string; admission: string };
const DEFAULT_FILES: ListFiles = { list: RIG_ONLY_JOURNEYS_LIST, admission: RIG_ONLY_ADMISSION_FILE };
const SPEC_PATH = /^flows\/[\w./-]+\.spec\.ts$/;

export function rigOnlyJourneyAdmission(env: NodeJS.ProcessEnv = process.env, files: ListFiles = DEFAULT_FILES): RigOnlyAdmission {
  if (!existsSync(files.admission)) return { admitted: false, reason: 'RIG_ONLY_NOT_REQUESTED' };
  const marker = CI_MARKERS.find(key => { const value = env[key]; return value !== undefined && value !== '' && value !== 'false' && value !== '0'; });
  if (marker) return { admitted: false, reason: `RIG_ONLY_REFUSED_UNDER_CI:${marker}` };
  if (!existsSync(files.list)) return { admitted: false, reason: 'RIG_ONLY_LIST_MISSING' };
  const bytes = readFileSync(files.list);
  if (readFileSync(files.admission, 'utf8').trim() !== createHash('sha256').update(bytes).digest('hex')) {
    return { admitted: false, reason: 'RIG_ONLY_ADMISSION_NAMES_ANOTHER_LIST' };
  }
  let entries: unknown;
  try { entries = JSON.parse(bytes.toString('utf8')).entries; } catch { return { admitted: false, reason: 'RIG_ONLY_LIST_UNREADABLE' }; }
  if (!Array.isArray(entries) || entries.length === 0 || !entries.every(entry => entry && typeof entry === 'object' &&
      typeof entry.file === 'string' && SPEC_PATH.test(entry.file) && typeof entry.title === 'string' && entry.title !== '' &&
      Number.isInteger(entry.line))) {
    return { admitted: false, reason: 'RIG_ONLY_LIST_EMPTY_OR_INVALID' };
  }
  return { admitted: true, entries: entries as RigOnlyEntry[] };
}

/** Whether the spec file `spec` (relative to e2e/) may run at all: an accepted publication, or a rig-only admission
 * listing at least one of its tests. Which of its tests run is then bound by rigOnlyTitleGrep in the journeys config. */
export function journeyRunAdmitted(spec: string, env: NodeJS.ProcessEnv = process.env, files: ListFiles = DEFAULT_FILES): boolean {
  if (JOURNEY_PUBLICATION_ACCEPTED) return true;
  const admission = rigOnlyJourneyAdmission(env, files);
  return admission.admitted && admission.entries.some(entry => entry.file === spec);
}

const escape = (text: string) => text.replace(/[.*+?^${}()|[\]\\/]/g, '\\$&');
/** The Playwright grep that runs exactly the listed tests: the spec file, then (after any describe titles) the
 * test title, then only the test's tags. Playwright greps the title path with the tags appended (" @flow @journey"),
 * so the title is anchored before the tag list, never at the end of the string. A test not in the list is filtered
 * out before any fixture runs. */
export function rigOnlyTitleGrep(entries: readonly RigOnlyEntry[]): RegExp {
  const unique = [...new Set(entries.map(entry => `${escape(entry.file)} (?:.* )?${escape(entry.title)}(?: @[\\w.:-]+)*$`))];
  return new RegExp(`(?:^|\\s)(?:${unique.join('|')})`);
}
