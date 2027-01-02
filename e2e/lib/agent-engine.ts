import { expect, type Page } from '@playwright/test';
import { runDocker } from './docker-command';
import { resolveBackendContainer } from './simulate-seed';

// Which loop runs Falcon chat and agent evals of one organization, while the stack
// runs. A product install reads AGENT_ENGINE_ORGS at its start; the test image reads
// it from Redis (_E2EAgentEngineOrgs in stack/backend/settings_e2e.py).

export type AgentEngine = 'python' | 'python_v2' | 'omega';

const SET_ENGINE = `
import os, redis
connection = redis.Redis.from_url(os.environ["REDIS_URL"])
connection.hset("e2e:agent_engine_orgs", os.environ["ORG"], os.environ["ENGINE"])
`;

export function setAgentEngine(organizationId: string, engine: AgentEngine): void {
  runDocker('Set the agent engine', ['exec', '-e', `ORG=${organizationId}`, '-e', `ENGINE=${engine}`,
    resolveBackendContainer(), 'python', '-c', SET_ENGINE]);
}

/**
 * Waits for the open socket of the chat. The window drops a message that is sent while the
 * socket still opens, and a server that has just started takes seconds to accept its first
 * one. Call it before the page opens; Playwright itself tells only that a socket was made.
 */
export async function watchFalconSocket(page: Page): Promise<(timeout: number) => Promise<void>> {
  // journey: it only watches the socket; the person still signs in through the page.
  await page.addInitScript(() => {
    const Socket = window.WebSocket;
    window.WebSocket = class extends Socket {
      constructor(url: string | URL, protocols?: string | string[]) {
        super(url, protocols);
        if (!String(url).includes('/ws/falcon-ai')) return;
        this.addEventListener('open', () => { document.documentElement.dataset.falconSocket = 'open'; });
      }
    };
  });
  return (timeout) => expect(page.locator('html[data-falcon-socket=open]')).toBeAttached({ timeout });
}
