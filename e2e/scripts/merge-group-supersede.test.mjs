import assert from 'node:assert/strict';
import { readdirSync, readFileSync } from 'node:fs';
import test from 'node:test';
import { parse } from 'yaml';

// A merge group the queue rebuilds keeps its queue ref (gh-readonly-queue/...)
// but gets a new commit. Where a workflow's concurrency group is the ref, the
// new commit's run must supersede the stale one instead of queueing behind it,
// so cancel-in-progress adds merge_group, and only merge_group, to the pull
// request rule. Workflows keyed per commit or per run never cancel a merge group.
const dir = new URL('../../.github/workflows/', import.meta.url);
const flat = (value) => String(value ?? '').replace(/\s+/g, ' ').trim();
const SUPERSEDE = "${{ github.event_name == 'pull_request' || github.event_name == 'merge_group' }}";
const BY_REF = ['backend-ci.yml', 'e2e-ci.yml', 'images-ci.yml', 'model-serving-ci.yml', 'update-ci.yml'];

const workflows = Object.fromEntries(
  readdirSync(dir)
    .filter((name) => name.endsWith('.yml'))
    .map((name) => [name, parse(readFileSync(new URL(name, dir), 'utf8'))]),
);
const triggers = (workflow) => Object.keys(workflow.on ?? workflow[true] ?? {});
// backend-ci.yml has no merge_group trigger of its own: the merge queue calls it
// from backend-queue-ci.yml, so its group is evaluated in the merge group's context.
const inMergeGroups = (name) =>
  triggers(workflows[name]).includes('merge_group') ||
  Object.values(workflows)
    .filter((w) => triggers(w).includes('merge_group'))
    .some((w) => Object.values(w.jobs ?? {}).some((job) => job.uses === `./.github/workflows/${name}`));

test('workflows keyed on the queue ref let a rebuilt merge group supersede its stale run', () => {
  for (const name of BY_REF) {
    const { concurrency } = workflows[name];
    assert.ok(inMergeGroups(name), `${name} no longer runs in merge groups`);
    assert.match(flat(concurrency.group), /github\.ref/, name);
    assert.equal(concurrency['cancel-in-progress'], SUPERSEDE, name);
  }
});

test('the merge_group cancel appears only where the group is the queue ref', () => {
  for (const [name, workflow] of Object.entries(workflows)) {
    if (!inMergeGroups(name) || BY_REF.includes(name)) continue;
    const cancel = flat(workflow.concurrency?.['cancel-in-progress']);
    // true (python-lint, python-types) already cancels on its ref-keyed group.
    if (cancel === 'true') continue;
    assert.ok(!cancel.includes('merge_group'), `${name}: ${cancel}`);
    // Not keyed on the ref for a merge group, so a rebuilt group never waits on a stale run.
    const group = flat(workflow.concurrency?.group);
    assert.ok(!group || /merge_group\.head_sha|run_id/.test(group), `${name}: ${group}`);
  }
});
