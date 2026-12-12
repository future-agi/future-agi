import { writeFileSync } from 'node:fs';
import { request, test, expect } from '@playwright/test';
import { E2E } from '../lib/env';
import { provisionActor } from '../lib/provisioning';
import { waitForDemoSeed } from '../lib/demo-seed';

// Live (local Standalone stack): an org minted by provisionActor carries the demo
// workspace a new sign-up gets once its seed completes (lib/demo-seed.ts: provisioning
// starts manage.py seed_demo_workspace --org <uuid> --json; this spec waits for it
// with waitForDemoSeed before it reads the projects). DEMO_SEED_PROOF_OUT, if set:
// where the value-free result {projects, names, seed} is written, before any assertion.
// tracer/views/project.py list_projects; frontend/src/api/project/observe-project-list.js.
const PROJECTS = '/tracer/project/list_projects/';
// accounts/user_onboard.py create_demo_traces_and_spans: one project per trace type.
const DEMO_PROJECTS = ['Demo SQL Agent (Experiment)', 'Demo SQL Agent (Observe)'];

interface ProjectPage { result: { table: { id: string; name: string }[]; metadata: { total_rows: number } } }

test('demo seed live: a provisioned Standalone org lists the demo projects', async () => {
  // Inlined from lib/demo-seed.ts demoSeedSkip ('not-standalone'): the stack and a loopback API host.
  let apiHost = '';
  try { apiHost = new URL(E2E.apiUrl).hostname; } catch { /* not a URL: not the local stack */ }
  test.skip(process.env.E2E_STACK !== 'standalone' || !['localhost', '127.0.0.1', '[::1]'].includes(apiHost),
    'the demo seed runs on the local Standalone stack only');
  // Django's start in each exec plus waitForDemoSeed's 120 s.
  test.setTimeout(300_000);
  const req = await request.newContext({ baseURL: E2E.apiUrl });
  try {
    const actor = await provisionActor(req, 'demoseed');
    // Provisioning only starts the seed; this spec asserts its data.
    const seed = await waitForDemoSeed(actor.organizationId);
    const page = await actor.api.get<ProjectPage>(PROJECTS, { page_number: 0, page_size: 100 });
    const rows = page.result.table;
    const names = rows.map((row) => row.name).filter((name) => DEMO_PROJECTS.includes(name)).sort();
    // Product fixture names and a count only: no id, email or credential.
    const proof = { projects: rows.length, names, seed };
    const out = process.env.DEMO_SEED_PROOF_OUT;
    if (out) writeFileSync(out, `${JSON.stringify(proof)}\n`);
    const optedOut = process.env.E2E_DEMO_SEED === '0'
      || (!!process.env.NO_STARTUP_DB_MUTATIONS && process.env.NO_STARTUP_DB_MUTATIONS !== 'false');
    if (optedOut) {
      expect(proof.projects).toBe(0);
    } else {
      expect(proof.projects).toBeGreaterThanOrEqual(1);
      expect(names).toEqual(DEMO_PROJECTS);
      expect(seed).toBe('completed');
    }
  } finally {
    await req.dispose();
  }
});
