import { expect } from '@playwright/test';
import type { TestActor } from './provisioning';

/**
 * Whether live Topics is on for the actor's organization on the stack under test. The backend's
 * TOPICS_LIVE decides it (on in the Distributed stack, stack/e2e.env, and off in the Standalone one, as
 * a self-hosted install has it), and with it what a flow can see: a project not set up opens Topics on
 * its setup page rather than on its report's topics, and the hub knows a project's kind, so it says
 * "runs" for an agent's traces. The frontend has its own switch, VITE_TOPICS_LIVE: turn the two on
 * together.
 *
 * Read from the server, not from the test's environment: tracer/services/topics/gate.py answers
 * 404 "Not found" while Topics is off, before any project lookup. Any other refusal fails the flow.
 */
export async function topicsLive(actor: TestActor, projectId: string): Promise<boolean> {
  const { status, body } = await actor.api.request<{ message?: string }>('get', '/tracer/topics/config/',
    { params: { project_id: projectId } });
  if (status === 200) return true;
  expect({ status, message: body.message }).toEqual({ status: 404, message: 'Not found' });
  return false;
}
