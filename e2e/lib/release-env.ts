import { createHash } from 'node:crypto';

// J00.L4 (HR-JRN-06): read-only readers for the server's OMEGA_RELEASED_PARTS, the
// names the server knows (DECLARED_PARTS / PEER_PARTS in omega_rollout/readiness.py)
// and its redacted unknown-part log. The client's VITE_* env is not server evidence,
// so nothing here reads the browser. Part names are release facts, not secrets, but
// unknown names are still published only as a count and a digest (a typo can be
// anything), and only names on the forbidden list are ever quoted.

export interface PartRegistry { declared: string[]; peer: string[] }
export interface UnknownPartSummary {
  events: number; forbiddenSeen: string[]; otherCount: number; otherDigest: string | null;
}

/** A required input is missing: the leg is BLOCKED/NOT_RUN, never green. */
export class ReleaseEnvBlocked extends Error {
  readonly reason: string;
  constructor(reason: string) {
    const safe = /^[A-Z0-9_]+$/.test(reason) ? reason : 'RELEASE_ENV';
    super(`BLOCKED/NOT_RUN ${safe}`);
    this.reason = safe;
    this.name = 'ReleaseEnvBlocked';
  }
}

/** The same normalisation as readiness.released_parts: split, trim, lower-case, drop blanks. */
export function parseReleasedParts(raw: string | null | undefined): string[] {
  if (!raw) return [];
  return [...new Set(raw.split(',').map(name => name.trim().toLowerCase()).filter(Boolean))].sort();
}

export function classifyReleasedParts(parts: string[], registry: PartRegistry) {
  const declared = new Set(registry.declared), peer = new Set(registry.peer);
  return {
    declared: parts.filter(part => declared.has(part)),
    peer: parts.filter(part => peer.has(part)),
    unknown: parts.filter(part => !declared.has(part) && !peer.has(part)),
  };
}

const UNKNOWN_EVENT = 'omega_readiness_unknown_parts';
const quoted = (text: string) => [...text.matchAll(/['"]([^'"]*)['"]/g)].map(match => match[1]);

/** One entry per unknown-part log event, each the part names it listed. Other lines are ignored. */
export function parseUnknownPartEvents(logText: string): string[][] {
  const events: string[][] = [];
  for (const line of logText.split('\n')) {
    if (!line.includes(UNKNOWN_EVENT)) continue;
    const trimmed = line.trim();
    if (trimmed.startsWith('{')) {
      try {
        const record = JSON.parse(trimmed) as { event?: unknown; parts?: unknown };
        if (record.event === UNKNOWN_EVENT && Array.isArray(record.parts)) {
          events.push(record.parts.map(String));
          continue;
        }
      } catch { /* fall through to the key=value reading */ }
    }
    const match = /parts=\[([^\]]*)\]/.exec(line);
    if (match) events.push(quoted(match[1]));
  }
  return events;
}

/** Value-free summary: only `forbidden` names are quoted; every other name is a count and one digest. */
export function redactUnknownPartEvents(events: string[][], forbidden: string[]): UnknownPartSummary {
  const forbiddenSet = new Set(forbidden);
  const seen = new Set<string>(), others = new Set<string>();
  for (const part of events.flat()) (forbiddenSet.has(part) ? seen : others).add(part);
  const sorted = [...others].sort();
  return {
    events: events.length,
    forbiddenSeen: [...seen].sort(),
    otherCount: sorted.length,
    otherDigest: sorted.length ? `sha256:${createHash('sha256').update(JSON.stringify(sorted)).digest('hex')}` : null,
  };
}

/** The console parts the leg's pass criterion names: none may be logged as an unknown name on FA. */
export const J00_L4_FORBIDDEN_UNKNOWN = ['console_emergency_stop', 'agent_ownership', 'console_otlp'] as const;

export interface ReleaseLineInput {
  faRaw: string | null | undefined;
  /** Undefined when the EE arm is absent. */
  eeRaw?: string | null;
  eeServed: boolean;
  /** The approved list from LM-708. Undefined means that reader is missing: BLOCKED. */
  approved: string[] | undefined;
  registry: PartRegistry;
  logs: UnknownPartSummary;
}

/** J00.L4 criteria. Throws ReleaseEnvBlocked without approved ownership; otherwise returns the failed checks. */
export function evaluateReleaseLine(input: ReleaseLineInput): { ok: boolean; failures: string[] } {
  if (!input.approved) throw new ReleaseEnvBlocked('J00_L4_APPROVED_PART_OWNERSHIP_LM708');
  const approved = [...new Set(input.approved.map(name => name.toLowerCase()))].sort();
  const same = (a: string[], b: string[]) => a.length === b.length && a.every((name, index) => name === b[index]);
  const failures: string[] = [];
  const fa = parseReleasedParts(input.faRaw);
  if (input.eeServed) {
    if (!same(fa, approved)) failures.push('FA_PARTS_DIFFER_FROM_APPROVED');
    if (!same(parseReleasedParts(input.eeRaw), approved)) failures.push('EE_PARTS_DIFFER_FROM_APPROVED');
    if (input.logs.forbiddenSeen.length) failures.push('UNKNOWN_PART_LOGGED_FOR_PEER_NAME');
  } else {
    const kinds = classifyReleasedParts(fa, input.registry);
    if (kinds.peer.length) failures.push('EE_OWNED_NAME_ON_FA_IN_ABSENT_ARM');
    if (!same(kinds.declared, approved.filter(name => input.registry.declared.includes(name)))) {
      failures.push('FA_PARTS_DIFFER_FROM_APPROVED');
    }
  }
  return { ok: failures.length === 0, failures };
}

/** Runs one fixed script, read-only, in a service's container and returns its stdout. */
export type ServerExec = (service: string, script: string) => string;

// Reads the setting the way readiness._raw_setting does (a Django setting, else the
// environment), plus the two name tables. Reads only; nothing is written or imported
// beyond the readiness module.
export const RELEASE_ENV_SCRIPT = `
import json, os
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django
django.setup()
from django.conf import settings
from omega_rollout import readiness
raw = getattr(settings, readiness.SETTING, None)
if raw is None:
    raw = os.environ.get(readiness.SETTING, "")
if isinstance(raw, (list, tuple, set, frozenset)):
    raw = ",".join(str(name) for name in raw)
print(json.dumps({"released": raw, "declared": list(readiness.DECLARED_PARTS), "peer": list(readiness.PEER_PARTS)}))
`;

export function readServerReleaseEnv(exec: ServerExec, service: string): { raw: string; registry: PartRegistry } {
  let parsed: { released?: unknown; declared?: unknown; peer?: unknown };
  try {
    const lines = exec(service, RELEASE_ENV_SCRIPT).trim().split('\n');
    parsed = JSON.parse(lines[lines.length - 1]);
  } catch { throw new ReleaseEnvBlocked('J00_L4_SERVER_RELEASE_ENV_UNREADABLE'); }
  const names = (value: unknown) => Array.isArray(value) && value.every(item => typeof item === 'string');
  if (typeof parsed.released !== 'string' || !names(parsed.declared) || !names(parsed.peer)) {
    throw new ReleaseEnvBlocked('J00_L4_SERVER_RELEASE_ENV_UNREADABLE');
  }
  return { raw: parsed.released, registry: { declared: parsed.declared as string[], peer: parsed.peer as string[] } };
}
