import { SHA256, canonical, digest, requireValue } from '../../lib/skills-r3/canonical.mjs';

// A job that declares host_cohort measures real host loads. Its preregistration pins
// every host by profile, exact version and runtime digest, never by a path. Each pinned
// host run must then produce one verified load row whose skill version and digest equal
// that host's lock. Messages are fixed strings and never echo registration values.
const COHORTS = Object.freeze(['cold', 'configured']);
const HOST_KEYS = 'profile,runtime_sha256,version';
const EXACT_VERSION = /^\d+\.\d+\.\d+$/;

const plainObject = (value) => value !== null && typeof value === 'object' && Object.getPrototypeOf(value) === Object.prototype;
const byProfile = (a, b) => (a.profile < b.profile ? -1 : a.profile > b.profile ? 1 : 0);

/** Refuses a malformed host cohort before any driver is created or any action is counted. */
export function validatePinnedHostCohort(job, registration) {
  requireValue(plainObject(job?.host_cohort), 'Job does not declare a pinned host cohort');
  requireValue(plainObject(registration) && registration.job === job.id, 'Pinned host registration must name this job');
  requireValue(COHORTS.includes(registration.cohort), 'Pinned host registration must choose the cold or configured cohort');
  const hosts = registration.pinned_hosts;
  requireValue(Array.isArray(hosts) && hosts.length === job.population.pinned_hosts, 'Pin every host in the complete job');
  for (const host of hosts) {
    requireValue(plainObject(host) && Object.keys(host).sort().join(',') === HOST_KEYS,
      'Pinned host entries carry only profile, version and runtime digest');
    requireValue(job.host_cohort.profiles.includes(host.profile), 'Pinned host profile is not supported');
    requireValue(typeof host.version === 'string' && EXACT_VERSION.test(host.version), 'Pin an exact host version');
    requireValue(typeof host.runtime_sha256 === 'string' && SHA256.test(host.runtime_sha256), 'Pin the host runtime digest');
  }
  requireValue(new Set(hosts.map((host) => host.profile)).size === hosts.length, 'Pin each host profile once');
}

/** One verified, lock-matching load row per pinned host, in profile order. A driver
 * must report observed rows in the same order and shape. */
export function expectedLoadRows(hosts) {
  return hosts.map(({ profile, version }) => ({ profile, version, verified_load: true, matches_lock: true })).sort(byProfile);
}

/** Canonical digest of the validated pins in profile order, computed like the other run
 * digests. The comparison contract binds it, so runs on different pins never compare. */
export function pinnedHostsDigest(hosts) {
  return digest([...hosts].sort(byProfile));
}

/** A preregistration cannot drop a host, expect a mismatched lock or change a pinned version. */
export function validateLoadExpectations(job, registration) {
  validatePinnedHostCohort(job, registration);
  const expected = canonical(expectedLoadRows(registration.pinned_hosts));
  const same = (value) => {
    try { return canonical(value) === expected; } catch { return false; }
  };
  for (const id of job.host_cohort.load_checks) {
    requireValue(plainObject(registration.expected_observations) && same(registration.expected_observations[id]),
      'Load expectations must require a matching row for every pinned host');
  }
}

/** Coverage is established only when every load check passed; no partial count is invented. */
export function verifiedLoadCoverage(job, checks) {
  const matched = job.host_cohort.load_checks.every((id) => checks.some((check) => check.id === id && check.status === 'pass'));
  const hosts = job.population.pinned_hosts;
  return { status: matched ? 'matched_every_pinned_host' : 'not_established',
    pinned_hosts: hosts, hosts_with_matching_load_row: matched ? hosts : null };
}

export const UNMEASURED_LOAD_COVERAGE = Object.freeze({ status: 'not_measured', pinned_hosts: null, hosts_with_matching_load_row: null });
