import type { Page, TestInfo } from '@playwright/test';
import { expect } from '../../lib/fixtures';
import type { TestActor } from '../../lib/provisioning';
import type { StateProbe } from '../../lib/state-probe';

// Shared by the insights-hub flows (hub.spec.ts, topics.spec.ts).

// tracer/urls.py; ProjectSerializer requires model_type (OBS-E2E-053 seeds the same body).
const PROJECTS = '/tracer/project/';

interface CreatedProject { result: { project_id: string; name: string } }
export interface Seeded { id: string; name: string }

/** An Observe project of the actor's own, created the way the UI's API does. */
export async function seedProject(actor: TestActor, probe: StateProbe, testInfo: TestInfo,
  label: string): Promise<Seeded> {
  const name = `e2e-${label}-${testInfo.workerIndex}-${Date.now().toString(36)}`;
  const created = await actor.api.post<CreatedProject>(PROJECTS,
    { name, trace_type: 'observe', model_type: 'GenerativeLLM' });
  const id = created.result.project_id;
  const rows = await probe.pg<{ id: string }>(
    'SELECT id FROM tracer_project WHERE name = $1 AND organization_id = $2',
    [name, actor.organizationId]);
  expect(rows).toEqual([{ id }]);
  return { id, name };
}

/** The method and path of every browser request under `prefix`. */
export function recordRequests(page: Page, prefix: string): string[] {
  const seen: string[] = [];
  page.on('request', request => {
    const { pathname } = new URL(request.url());
    if (pathname.startsWith(prefix)) seen.push(`${request.method()} ${pathname}`);
  });
  return seen;
}
