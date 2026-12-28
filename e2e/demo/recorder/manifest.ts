// One manifest per take: which head it shows, what each step was expected to show and did show, the known
// issues captioned in it, the audit result, and the sha256 of every file.
//
//   node demo/recorder/manifest.ts <take-dir>     writes <take-dir>/manifest.json
//   node demo/recorder/manifest.ts --head         prints the head a take would name, or says why there is none
import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { existsSync, readdirSync, readFileSync, statSync, writeFileSync } from 'node:fs';
import { join, relative, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

type Env = Record<string, string | undefined>;
export interface TakeFile { path: string; bytes: number; sha256: string }
export interface StepResult { name: string; expected: string; result: 'shown' | 'known issue' | 'failed'; knownIssue?: string }

const SHA = /^[0-9a-f]{40}$/;
// The setup state holds the sign-in of the synthetic accounts, and the manifest cannot hold its own hash.
const LEFT_OUT = new Set(['manifest.json', 'state.json']);

export function hashFiles(dir: string): TakeFile[] {
  const visit = (folder: string): string[] => readdirSync(folder, { withFileTypes: true }).flatMap((entry) =>
    (entry.isDirectory() ? visit(join(folder, entry.name)) : entry.isFile() ? [join(folder, entry.name)] : []));
  return visit(dir).map((path) => ({ path: relative(dir, path).split('\\').join('/'), full: path }))
    .filter((file) => !LEFT_OUT.has(file.path)).sort((a, b) => (a.path < b.path ? -1 : 1))
    .map(({ path, full }) => ({ path, bytes: statSync(full).size, sha256: createHash('sha256').update(readFileSync(full)).digest('hex') }));
}

/**
 * The head the recorded stack was built from. It is always said (DEMO_HEAD_SHA): neither the checkout that runs the
 * recorder nor an address like localhost says what the app was built from. `checkout` says that it is this checkout.
 */
export function headSha(env: Env, git: () => { sha: string; dirty: boolean }): { sha: string; from: string } {
  const named = env.DEMO_HEAD_SHA?.trim();
  if (!named) throw new Error('DEMO_HEAD_SHA is not set: name the commit that the recorded stack was built from, or say "checkout" if it was built from this one');
  if (named !== 'checkout') {
    if (!SHA.test(named)) throw new Error('DEMO_HEAD_SHA must be the full 40-character commit, or "checkout"');
    return { sha: named, from: 'DEMO_HEAD_SHA' };
  }
  const { sha, dirty } = git();
  if (dirty) throw new Error('the checkout has uncommitted changes, so no commit describes this take: commit them or set DEMO_HEAD_SHA');
  return { sha, from: 'checkout' };
}

/** The head of one take. A flow that installs its own stack shows the clone it made, whatever the recorder runs from. */
export function takeHead(doc: Pick<TakeDoc, 'flow' | 'builtHead'>, env: Env, git: () => { sha: string; dirty: boolean }): { sha: string; from: string } {
  if (!doc.flow?.ownStack) return headSha(env, git);
  const named = env.DEMO_HEAD_SHA?.trim();
  const built = doc.builtHead;
  if (built === undefined) {
    if (!named || named === 'checkout') throw new Error('this take shows a stack that it did not install itself: name its commit in DEMO_HEAD_SHA');
    return headSha(env, git);
  }
  if (!SHA.test(built)) throw new Error('the commit of the clone could not be read, so nothing says what this take shows');
  if (named && named !== built) throw new Error('DEMO_HEAD_SHA is not the commit that this take cloned and installed');
  return { sha: built, from: 'the clone that the take installed' };
}

/** `name=sha,name=sha`: other parts of the same stack that are built from their own commit. */
export function otherShas(value: string | undefined): Record<string, string> {
  return Object.fromEntries((value ?? '').split(',').map((part) => part.trim()).filter(Boolean).map((part) => {
    const [name, sha] = part.split('=').map((word) => word.trim());
    if (!name || !SHA.test(sha ?? '')) throw new Error(`DEMO_OTHER_SHAS: "${name}" needs a full 40-character commit`);
    return [name, sha];
  }));
}

interface TakeDoc { t0?: number; viewport?: { width: number; height: number }; mode?: string; ended?: boolean; rehearsal?: boolean; builtHead?: string; steps?: StepResult[];
  flow?: { id: string; title: string; models?: boolean; ownStack?: boolean; shows?: { kind: string; why: string }[] } }

export function buildManifest(dir: string, take: string, head: { sha: string; from: string }, env: Env = process.env) {
  const doc = JSON.parse(readFileSync(join(dir, 'events.json'), 'utf8')) as TakeDoc;
  const audit = existsSync(join(dir, 'audit.json'))
    ? JSON.parse(readFileSync(join(dir, 'audit.json'), 'utf8')) as { ok: boolean; hits: unknown[]; problems: string[]; frames: string; checked: unknown } : null;
  const steps = doc.steps ?? [];
  const internal = env.DEMO_INTERNAL_ONLY?.trim();
  return {
    take,
    flow: doc.flow?.id ?? 'skills-walkthrough',
    title: doc.flow?.title ?? 'Skills + Agent contexts',
    recordedAt: doc.t0 ? new Date(doc.t0).toISOString() : null,
    headSha: head.sha,
    headShaFrom: head.from,
    otherShas: otherShas(env.DEMO_OTHER_SHAS),
    // The Skills walkthrough has no real-model mode; it always runs on simulated responses.
    models: doc.flow ? (doc.mode === 'fixture' ? 'simulated' : doc.flow.models === false ? 'none' : 'real') : 'simulated',
    viewport: doc.viewport ?? null,
    steps,
    knownIssues: steps.filter((step) => step.knownIssue).map((step) => ({ step: step.name, issue: step.knownIssue })),
    shownOnPurpose: doc.flow?.shows ?? [],
    internalOnly: internal ? { reason: internal } : false,
    audit: audit ? { ok: audit.ok, frames: audit.frames, checked: audit.checked, hits: audit.hits.length, problems: audit.problems } : { ok: false, problems: ['the take was not audited'] },
    // Only a complete take without a hit, its finished frames read as well, may be shown; a rehearsal is not one.
    complete: doc.ended !== false && !doc.rehearsal,
    clean: Boolean(audit?.ok) && audit?.frames === 'read' && doc.ended !== false && !doc.rehearsal && steps.every((step) => step.result !== 'failed'),
    files: hashFiles(dir),
  };
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const [dir, take] = process.argv.slice(2);
  if (!dir) { console.error('usage: node demo/recorder/manifest.ts <take-dir> [take]  |  --head'); process.exit(2); }
  const root = fileURLToPath(new URL('../../../', import.meta.url));
  const git = (...args: string[]) => execFileSync('git', args, { cwd: root, encoding: 'utf8' }).trim();
  const checkout = () => ({ sha: git('rev-parse', 'HEAD'), dirty: git('status', '--porcelain', '--untracked-files=no') !== '' });
  if (dir === '--head') {
    otherShas(process.env.DEMO_OTHER_SHAS);
    console.log(headSha(process.env, checkout).sha);
  } else {
    const head = takeHead(JSON.parse(readFileSync(join(dir, 'events.json'), 'utf8')) as TakeDoc, process.env, checkout);
    const manifest = buildManifest(dir, take ?? relative(join(dir, '..'), dir), head);
    writeFileSync(join(dir, 'manifest.json'), `${JSON.stringify(manifest, null, 2)}\n`);
    console.log(`MANIFEST ${join(dir, 'manifest.json')} (${manifest.files.length} files, head ${head.sha.slice(0, 12)}, ${manifest.clean ? 'clean' : 'not clean'})`);
  }
}
