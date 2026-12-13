import assert from 'node:assert/strict';
import { mkdtemp, readFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { prepare } from '../../benchmarks/context-hub/drivers/j1-fixture.mjs';
import { passwordRefusal } from '../../scripts/password-rules.mjs';

// The real prepare(); only fetch is faked. prepare() signs the J1 owner up
// through /accounts/e2e/clean-signup/, which runs first_signup and so checks the
// password against the account's email (accounts/serializers/user.py
// UserSignupSerializer.validate), answering 400 for one that resembles it.
const answer = (status, body) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });

function backend() {
  const accounts = new Map(); // email -> the password it signed up with
  const signups = [];
  const send = async (url, { method, headers, body }) => {
    const path = new URL(url).pathname;
    const data = body === undefined ? undefined : JSON.parse(body);
    if (method === 'POST' && path === '/accounts/e2e/clean-signup/') {
      signups.push(data);
      const refusal = passwordRefusal(data.password, data.email);
      if (refusal) return answer(400, { password: [refusal] });
      accounts.set(data.email, data.password);
      return answer(200, { status: 'success' });
    }
    if (method === 'POST' && path === '/accounts/token/') {
      if (!accounts.has(data.email) || accounts.get(data.email) !== data.password) return answer(401, { detail: 'No active account' });
      return answer(200, { access: `access|${data.email}`, refresh: `refresh|${data.email}` });
    }
    const email = headers?.Authorization?.match(/^Bearer access\|(.+)$/)?.[1];
    if (method === 'GET' && path === '/accounts/user-info/' && accounts.has(email)) {
      return answer(200, { email, organization: { id: `organization|${email}` }, default_workspace_id: `workspace|${email}` });
    }
    return answer(404, { detail: `${method} ${path}` });
  };
  return { signups, send };
}

const linuxOnly = process.platform !== 'linux' && 'prepare() runs only on Linux, as on the J1 VM';

for (const cohort of ['cold', 'configured']) {
  test(`the ${cohort} J1 owner signs up with a password the backend accepts and signs in with it`, { skip: linuxOnly }, async (t) => {
    const stack = backend();
    t.mock.method(globalThis, 'fetch', stack.send);
    const evidence = await mkdtemp(join(tmpdir(), `j1-fixture-${cohort}-`));
    t.after(() => rm(evidence, { recursive: true, force: true }));
    const { prefix, input } = await prepare({ root: evidence, cohort, evidence });
    assert.equal(stack.signups.length, 1);
    const [signup] = stack.signups;
    assert.equal(signup.email, `${prefix}@fixture.invalid`);
    assert.equal(passwordRefusal(signup.password, signup.email), null);
    const { actor } = JSON.parse(await readFile(input, 'utf8'));
    assert.equal(actor.access, `access|${signup.email}`);
    assert.equal(actor.organizationId, `organization|${signup.email}`);
    assert.equal(actor.workspaceId, `workspace|${signup.email}`);
  });
}

test('the check refuses a password built from the configured prefix', () => {
  // prepare()'s prefix: j1-<cohort>-<Date.now() in base 36>.
  const prefix = 'j1-configured-mf3k2p9q';
  assert.equal(passwordRefusal(`Synthetic-${prefix}!`, `${prefix}@fixture.invalid`), 'too similar to the email');
});
