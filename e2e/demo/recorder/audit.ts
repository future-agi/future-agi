// What may never be seen in a recording. The recorder samples the text on screen, postprocess.py reads the
// text off the finished frames, and this file checks both together with every caption and terminal line.
// A hit means the take is recorded again; nothing is blurred.
//
//   node demo/recorder/audit.ts <take-dir>     writes <take-dir>/audit.json, exit 1 on a hit
import { existsSync, readFileSync, writeFileSync } from 'node:fs';
import { hostname, userInfo } from 'node:os';
import { join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

export type HitKind = 'credential' | 'private-address' | 'loopback' | 'staging-host' | 'access-proxy'
  | 'machine-path' | 'machine-user' | 'email' | 'test-word' | 'forbidden-term';

export interface Hit { kind: HitKind; sample: string; where?: string; t?: number }

export interface AuditRules {
  /** `*.example` allows every host below that suffix; `acme.example` allows that domain only. */
  emailDomains: string[];
  emails: string[];
  /** Whole matches that may be shown, such as the home folder inside a sandbox. */
  allowed: string[];
  /** Words of one recording host or company that do not belong in this repository. */
  forbidden: string[];
  /** Values the recorder itself holds (passwords, keys): never on screen, whatever they look like. */
  secrets: string[];
  /** Kinds that one flow shows on purpose, such as the loopback address of a self-hosted install. */
  allowedKinds: HitKind[];
}

type Env = Record<string, string | undefined>;

const list = (value: string | undefined) => (value ?? '').split(',').map((part) => part.trim()).filter(Boolean);
const COMMON_USERS = new Set(['root', 'user', 'admin', 'node', 'ubuntu', 'debian', 'runner', 'sandbox', 'postgres']);
const SECRET_NAME = /^(?:DEMO|FI|FAGI|E2E|OPENAI|ANTHROPIC)_(?:.*_)?(?:PASSWORD|KEY|SECRET|TOKEN)(?:_PHONE)?$/;

export function rulesFromEnv(env: Env = process.env, machine: { user?: string; host?: string } = thisMachine()): AuditRules {
  const own = [machine.user, machine.host].filter((word): word is string =>
    Boolean(word) && word!.length >= 4 && !COMMON_USERS.has(word!.toLowerCase()) && word !== 'localhost');
  return {
    emailDomains: ['*.example', ...list(env.DEMO_EMAIL_DOMAIN), ...list(env.DEMO_ALLOWED_EMAIL_DOMAINS)],
    emails: list(env.DEMO_ALLOWED_EMAILS),
    allowed: list(env.DEMO_ALLOWED_TERMS),
    forbidden: [...own, ...list(env.DEMO_FORBIDDEN_TERMS)],
    secrets: Object.entries(env).filter(([name, value]) => SECRET_NAME.test(name) && (value?.length ?? 0) >= 8).map(([, value]) => value!),
    allowedKinds: [],
  };
}

function thisMachine() {
  try { return { user: userInfo().username, host: hostname() }; } catch { return { host: hostname() }; }
}

const CREDENTIALS: RegExp[] = [
  /\b(?:sk|rk|pk)[-_](?:[A-Za-z0-9]+[-_])*[A-Za-z0-9]{16,}/g, // model providers, gateway keys, Stripe
  /\b(?:AKIA|ASIA)[A-Z0-9]{16}\b/g,
  /\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|glpat-[\w-]{16,})/g,
  /\b(?:xox[abeprs]|xapp)-[\w-]{10,}/g,
  /\blin_(?:api|oauth)_[A-Za-z0-9]{16,}/g,
  /\bAIza[\w-]{30,}/g,
  /\bAQ\.[\w-]{20,}/g,
  /\bya29\.[\w-]{20,}/g,
  /\b(?:hf|gsk|npm|whsec|omk)_[A-Za-z0-9]{16,}/g,
  /\beyJ[\w-]{8,}\.[\w-]{8,}(?:\.[\w-]*)?/g, // JSON web token
  /\bBearer\s+[A-Za-z0-9._~+/=-]{16,}/gi,
  /-----BEGIN [A-Z ]*PRIVATE KEY-----/g,
  /\b[a-z][a-z0-9+.-]*:\/\/[^\s/:@]+:[^\s/@]+@/gi, // user and password in an address
];
// NAME=value and "name": "value". The value must hold a letter and a digit, so `token: undefined` is no hit.
const ASSIGNED = /(?:api|secret|access|private)[_-]?key["']?\s*[:=]\s*["']?[^\s"'<>$•*{}]{12,}|(?:token|password|passwd|client[_-]?secret)["']?\s*[:=]\s*["']?[^\s"'<>$•*{}]{12,}/gi;

const IPV4 = /(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?!\.?\d)/g;
const IPV6_PRIVATE = /(?<![\w:])(?:fe80|f[cd][0-9a-f]{2}):[0-9a-f:]*[0-9a-f](?![\w:])/gi;
const HOST = /(?<![\w@.-])(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}(?![\w-])/gi;
const FILE_ENDINGS = new Set(['js', 'ts', 'jsx', 'tsx', 'mjs', 'cjs', 'py', 'md', 'json', 'yaml', 'yml', 'toml', 'txt', 'css', 'html', 'csv', 'lock']);
const STAGING_WORDS = new Set(['staging', 'stage', 'stg', 'preprod', 'uat', 'qa', 'dev', 'internal', 'corp', 'intranet']);
const PRIVATE_ENDINGS = new Set(['internal', 'local', 'lan', 'corp', 'intranet']);
const PROXY_HOST = /(?:^|\.)(?:iap\.[a-z0-9.-]+|cloudflareaccess\.com|trycloudflare\.com|ngrok(?:-free)?\.(?:io|app|dev)|ts\.net|run\.app|nip\.io|sslip\.io)$/i;
const PROXY_WORD = /\b(?:x-goog-iap[\w-]*|gcp-iap[\w-]*|tunnel-through-iap)/gi;
const HOME = /(?<![\w.])(?:\/(?:home|Users)\/[\w.-]+|\/root(?![\w-])|[A-Z]:\\Users\\[\w.-]+)/g;
// name@machine: before a path, in brackets, after ssh or its relatives, or with a hyphen in the machine's name.
// A package with its version (`tool@latest`, `@scope/kit@1.2.0`) is none.
const ACCOUNT = '[a-z_][\\w.-]*@[a-z0-9][\\w.-]*';
const PROMPTS = [
  new RegExp(`(?<![\\w.])${ACCOUNT}:(?=[~/])`, 'gi'),
  new RegExp(`(?<=\\[)${ACCOUNT}(?= [^\\]\\n]*\\])`, 'gi'),
  new RegExp(`(?<=\\b(?:ssh|scp|sftp|rsync|mosh)\\b[^\\n]*\\s)${ACCOUNT}`, 'gi'),
  /(?<![\w./@+-])[a-z_][\w.-]*@[a-z0-9]+(?:-[a-z0-9]+)+(?![\w.@-])/gi,
];
const EMAIL = /(?<![\w.+-])[\w.+-]+@(?:[a-z0-9-]+\.)+[a-z]{2,}(?![\w-])/gi;
// The placeholder of the app's own e-mail fields; a frame reader often misreads its last letter.
const PLACEHOLDER = /^you@company\.co[a-z]{0,2}$/i;
const TEST_WORDS = /(?<![a-z0-9])(?:e2e|fixture|ctxhub|playwright)/gi;

function addressKind(ip: string): HitKind | null {
  const [a, b, c, d] = ip.split('.').map(Number);
  if ([a, b, c, d].some((part) => part > 255)) return null;
  if (a === 127 || ip === '0.0.0.0') return 'loopback';
  const isPrivate = a === 10 || (a === 172 && b >= 16 && b <= 31) || (a === 192 && b === 168)
    || (a === 100 && b >= 64 && b <= 127) || (a === 169 && b === 254);
  return isPrivate ? 'private-address' : null;
}

function hostKind(host: string): HitKind | null {
  const labels = host.toLowerCase().split('.');
  const ending = labels.pop()!;
  if (PROXY_HOST.test(host)) return 'access-proxy';
  if (PRIVATE_ENDINGS.has(ending)) return 'staging-host';
  if (FILE_ENDINGS.has(ending)) return null;
  return labels.some((label) => label.split('-').some((word) => STAGING_WORDS.has(word.replace(/\d+$/, '')))) ? 'staging-host' : null;
}

export function emailAllowed(address: string, rules: Pick<AuditRules, 'emails' | 'emailDomains'>): boolean {
  const email = address.toLowerCase();
  if (rules.emails.some((one) => one.toLowerCase() === email)) return true;
  const domain = email.slice(email.lastIndexOf('@') + 1);
  return rules.emailDomains.map((one) => one.toLowerCase())
    .some((one) => (one.startsWith('*.') ? domain.endsWith(one.slice(1)) : domain === one));
}

// The report travels with the take, so it never repeats a credential or a whole address of a person.
function mask(kind: HitKind, value: string): string {
  if (kind === 'credential') return `${value.slice(0, 4)}… (${value.length} characters)`;
  if (kind === 'email') return `${value[0]}…@${value.slice(value.lastIndexOf('@') + 1)}`;
  return value;
}

export function auditText(text: string, rules: AuditRules): Hit[] {
  const hits = new Map<string, Hit>();
  const allowed = new Set(rules.allowed.map((one) => one.toLowerCase()));
  const add = (kind: HitKind, value: string) => {
    if (rules.allowedKinds.includes(kind) || allowed.has(value.toLowerCase())) return;
    hits.set(`${kind}\0${value}`, { kind, sample: mask(kind, value) });
  };
  for (const secret of rules.secrets) if (text.includes(secret)) add('credential', secret);
  for (const pattern of CREDENTIALS) for (const [value] of text.matchAll(pattern)) add('credential', value);
  for (const [value] of text.matchAll(ASSIGNED)) {
    const assigned = value.replace(/^[^:=]*[:=]\s*["']?/, '');
    if (/\d/.test(assigned) && /[a-z]/i.test(assigned)) add('credential', value);
  }
  for (const [value] of text.matchAll(IPV4)) { const kind = addressKind(value); if (kind) add(kind, value); }
  for (const [value] of text.matchAll(IPV6_PRIVATE)) add('private-address', value);
  for (const [value] of text.matchAll(/(?<![\w.-])localhost(?![\w-])|(?<![\w:])::1(?![\w:])/gi)) add('loopback', value);
  for (const [value] of text.matchAll(HOST)) { const kind = hostKind(value); if (kind) add(kind, value); }
  for (const [value] of text.matchAll(PROXY_WORD)) add('access-proxy', value);
  for (const [value] of text.matchAll(HOME)) add('machine-path', value);
  for (const pattern of PROMPTS) for (const [value] of text.matchAll(pattern)) add('machine-user', value.replace(/:$/, ''));
  for (const [value] of text.matchAll(EMAIL)) if (!PLACEHOLDER.test(value) && !emailAllowed(value, rules)) add('email', value);
  for (const [value] of text.matchAll(TEST_WORDS)) add('test-word', value);
  for (const term of rules.forbidden) {
    const escaped = term.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    if (new RegExp(`(?<![A-Za-z0-9])${escaped}(?![A-Za-z0-9])`, 'i').test(text)) add('forbidden-term', term);
  }
  return [...hits.values()];
}

export interface Sample { t?: number; where: string; text: string }

export interface AuditReport {
  ok: boolean;
  checked: { events: number; screens: number; frames: number };
  frames: string;
  hits: Hit[];
  problems: string[];
}

/** `frames` is null when the finished video was not read; that is a problem unless it was switched off. */
export function auditTake(events: Sample[], screens: Sample[], frames: Sample[] | null, rules: AuditRules, framesOff = false): AuditReport {
  const seen = new Map<string, Hit>();
  for (const sample of [...events, ...screens, ...(frames ?? [])]) {
    for (const hit of auditText(sample.text, rules)) {
      const key = `${hit.kind}\0${hit.sample}\0${sample.where}`;
      if (!seen.has(key)) seen.set(key, { ...hit, where: sample.where, ...(sample.t === undefined ? {} : { t: sample.t }) });
    }
  }
  const problems: string[] = [];
  if (screens.length === 0) problems.push('no screen text was sampled, so nothing on screen was checked');
  if (!frames?.length && !framesOff) problems.push('the finished frames were not read (install tesseract, or set DEMO_FRAME_AUDIT=off to leave this out)');
  const hits = [...seen.values()];
  return {
    ok: hits.length === 0 && problems.length === 0,
    checked: { events: events.length, screens: screens.length, frames: frames?.length ?? 0 },
    frames: frames?.length ? 'read' : framesOff ? 'left out (DEMO_FRAME_AUDIT=off)' : 'not read',
    hits, problems,
  };
}

const lines = (path: string): Sample[] | null => (existsSync(path)
  ? readFileSync(path, 'utf8').split('\n').filter(Boolean).map((line) => JSON.parse(line) as Sample) : null);

export function auditFolder(dir: string, env: Env = process.env): AuditReport {
  const doc = JSON.parse(readFileSync(join(dir, 'events.json'), 'utf8')) as {
    flow?: { shows?: { kind: HitKind }[] }; events: { t: number; kind: string; label?: string; title?: string }[] };
  const events = doc.events.filter((event) => event.kind !== 'audit' && (event.label || event.title))
    .map((event) => ({ t: event.t, where: `event ${event.kind}`, text: [event.title, event.label].filter(Boolean).join('\n') }));
  const rules = rulesFromEnv(env);
  rules.allowedKinds.push(...(doc.flow?.shows ?? []).map((one) => one.kind));
  return auditTake(events, lines(join(dir, 'screen-text.jsonl')) ?? [], lines(join(dir, 'frame-text.jsonl')), rules, env.DEMO_FRAME_AUDIT === 'off');
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const dir = process.argv[2];
  if (!dir) { console.error('usage: node demo/recorder/audit.ts <take-dir>'); process.exit(2); }
  const report = auditFolder(dir);
  writeFileSync(join(dir, 'audit.json'), `${JSON.stringify(report, null, 2)}\n`);
  console.log(`AUDIT ${report.ok ? 'clean' : 'NOT CLEAN: record this take again'} (${report.checked.screens} screens, ${report.checked.frames} frames, ${report.checked.events} events)`);
  for (const problem of report.problems) console.log(`  ${problem}`);
  for (const hit of report.hits) console.log(`  ${hit.kind}: ${hit.sample} at ${hit.t?.toFixed(1) ?? '?'} s (${hit.where})`);
  process.exitCode = report.ok ? 0 : 1;
}
