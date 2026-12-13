import { execFile } from 'node:child_process';
import { test as base, expect } from '@playwright/test';
import { ScopeActors } from './scope-actors';
import { provisionActor } from './provisioning';
import { managedErrorFeedBackend } from './error-feed-harness';
import { POLL, StateProbe } from './state-probe';
import { E2E } from './env';

function runDocker(
  args: string[],
  opts: { input?: string; timeout?: number } = {},
): Promise<string> {
  return new Promise((resolve, reject) => {
    const child = execFile(
      'docker',
      args,
      { encoding: 'utf8', timeout: opts.timeout },
      (err, stdout) => {
        if (err) reject(err);
        else resolve(stdout);
      },
    );
    child.stdin?.on('error', () => {});
    if (opts.input !== undefined) {
      child.stdin?.end(opts.input);
    } else {
      child.stdin?.end();
    }
  });
}

// Enterprise signup mails a generated password. Use the supported local owner
// CLI for fixture creation; login, roles, invitations and API keys use normal
// product paths. No direct SQL role edits, token minting or license bypass.
export const test = base.extend<{ errorFeedProfile: void; scopeActors: ScopeActors; scopeProbe: StateProbe }>({
  errorFeedProfile: [async ({}, use) => {
    base.skip(process.env.E2E_STACK !== 'error-feed', 'Requires the dedicated entitled Error Feed stack');
    await use();
  }, { auto: true }],
  // CLI account setup runs before a test callback can extend its own timeout.
  scopeActors: [async ({}, use, info) => {
    const backend = managedErrorFeedBackend();
    // Independent cohorts share Docker's host IP. Reset only this isolated
    // stack's login IP budget; never auth tokens, roles, memberships or data.
    await runDocker(['exec', backend.Id, 'python', '/opt/e2e/reset_fixture_auth.py'], { timeout: 60_000 });
    const scopes = new ScopeActors(`e2e-h1-${info.workerIndex}-${Date.now().toString(36)}`,
      (req, label) => provisionActor(req, label, { createAccount: async ({ email, fullName, password }) => {
        if (!email.startsWith('e2e-e2e-h1-') || !email.endsWith('@futureagi.com')) {
          throw new Error('Refusing owner creation outside the owned E2E prefix');
        }
        // Without a TTY, create_user's password prompt reads stdin. Keep the
        // password out of argv and never propagate child-process diagnostics.
        try {
          await runDocker(
            ['exec', '-i', backend.Id, 'python', 'manage.py', 'create_user', '--email', email, '--name', fullName],
            { input: `${password}\n`, timeout: 120_000 },
          );
        } catch {
          throw new Error('Error Feed fixture owner creation failed');
        }
      } }), async email => {
        if (!email.startsWith(scopes.prefix + '-')) throw new Error('Refusing foreign local-mail read');
        let link = '';
        await expect.poll(async () => {
          try {
            link = (await runDocker(
              ['exec', backend.Id, 'python', '/app/backend/error_feed_mail.py', email],
              { timeout: 30_000 },
            )).trim();
            return link.startsWith('http://localhost:3113/auth/jwt/invitation/accept/');
          } catch { return false; }
        }, POLL.ASYNC_JOB).toBe(true);
        return link;
      });
    try {
      await scopes.provision();
      await info.attach('seeded-scopes', { contentType: 'application/json', body: JSON.stringify(scopes.evidence()) });
      await use(scopes);
    } finally {
      await info.attach('scope-api-receipt', { contentType: 'application/json', body: JSON.stringify(scopes.evidence()) });
      await scopes.dispose();
    }
  }, { timeout: 360_000 }],
  scopeProbe: async ({ scopeActors }, use) => {
    const probe = new StateProbe({ api: scopeActors.ownerA.api, pgUrl: E2E.pgUrl,
      chUrl: E2E.chUrl, chDatabase: E2E.chDatabase, chPassword: E2E.chPassword,
      catalogChUrl: E2E.catalogChUrl, catalogChDatabase: E2E.catalogChDatabase });
    try { await use(probe); } finally { await probe.dispose(); }
  },
});
export { expect };
