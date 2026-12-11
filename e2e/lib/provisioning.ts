import { randomUUID } from 'node:crypto';
import type { APIRequestContext } from '@playwright/test';
import { ApiClient, Tokens, annotateRetry, isResponseLessReset } from './api-client';
import { E2E } from './env';
import { requirePublicationAdmission } from './value-free';
import { mint } from './minted-values';
import { createPersonalKey } from './personal-key';
import { startDemoSeed, type ComposeRunner, type DemoSeedStart } from './demo-seed';

export interface TestActor {
  email: string; password: string;
  tokens: Tokens;
  organizationId: string; workspaceId: string;
  apiKey: string; secretKey: string;
  api: ApiClient;
  /** Whether provisioning started the demo workspace seed (lib/demo-seed.ts). It does not wait:
   * a spec that needs the demo data calls waitForDemoSeed(organizationId) first. */
  demoSeed?: DemoSeedStart;
}

export interface UserInfo {
  organization: { id: string };
  default_workspace_id: string | null;
  restrict_simulate_to_environments?: boolean;
}

export type BeforePersonalKey = (identity: Omit<TestActor, 'apiKey' | 'secretKey'>) => Promise<void>;
/** `keyAdministrator`: the test-image signup also grants Django admin key view/change (lib/key-administrator.ts only). */
/** `demoSeed: false`: keep the org empty even where provisioning seeds the demo workspace
 * (local Standalone, E2E_DEMO_SEED not 0; lib/demo-seed.ts). `seedRunner`: offline specs' stub of the compose exec. */
export interface ProvisionOptions {
  keyAdministrator?: boolean; beforePersonalKey?: BeforePersonalKey;
  demoSeed?: boolean; seedRunner?: ComposeRunner;
}

export async function provisionActor(req: APIRequestContext, label: string,
  beforePersonalKeyOrOptions?: BeforePersonalKey | ProvisionOptions,
  domain = 'futureagi.com'): Promise<TestActor> {
  // HR-JRN-01 structural S3: in value-free mode, nothing is signed up before the publication is admitted (lib/value-free.ts).
  await requirePublicationAdmission('provisionActor');
  // The third argument is either the pre-key hook or an options object.
  const options: ProvisionOptions = typeof beforePersonalKeyOrOptions === 'function'
    ? { beforePersonalKey: beforePersonalKeyOrOptions } : (beforePersonalKeyOrOptions ?? {});
  const beforePersonalKey = options.beforePersonalKey;
  // The domain gives the auto-created organization a stable name.
  // `domain`: another one (HR-JRN-01's value-free ScopeActors, lib/scope-actors.ts);
  // signup names the org after its first label (accounts/utils.py first_signup).
  // Freshness must not depend on the caller's label: parallel workers can
  // provision in the same millisecond.
  const runId = `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;
  const email = `e2e-${label}-${runId}@${domain}`;
  // synthetic test value; visibly synthetic under R-LIT-2.
  const password = `E2e-${label}-${runId}`;
  const anon = new ApiClient(req, E2E.apiUrl);

export async function provisionActor(req: APIRequestContext, label: string,
  options: { keyAdministrator?: boolean;
    createAccount?: (account: { email: string; fullName: string; password: string }) => Promise<void> } = {}): Promise<TestActor> {
  const anon = new ApiClient(req, E2E.apiUrl);
  const signUp = async () => {
    // The domain gives the auto-created organization a stable name.
    // Freshness must not depend on the caller's label: parallel workers can
    // provision in the same millisecond.
    const runId = `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`;
    // A new account's password is checked against its email, and one that
    // resembles the email is refused, so it is random, not built from the label.
    const identity = { email: `e2e-${label}-${runId}@futureagi.com`, password: `E2e!${randomUUID()}` };
    if (options.createAccount) {
      await options.createAccount({ ...identity, fullName: `E2E ${label}` });
      return identity;
    }
    // Only the test image exposes this route. Signup flows use the public route.
    await anon.post(SIGNUP_PATH, { ...identity, full_name: `E2E ${label}`,
      ...(options.keyAdministrator ? { key_administrator: true } : {}) });
    return identity;
  };
  // The signup is a POST, so ApiClient never replays it. When the connection
  // is reset before any response, it is unknown whether the account exists,
  // so the one retry signs up a NEW identity instead of repeating the first.
  // Only that reset is retried: an HTTP response, a timeout or any other
  // error fails the actor, and so does a second reset.
  let identity;
  try {
    identity = await signUp();
  } catch (error) {
    if (!isResponseLessReset(error)) throw error;
    annotateRetry('post', SIGNUP_PATH, error);
    identity = await signUp();
  }
  const { email, password } = identity;
  const tokens = await anon.post<Tokens>('/accounts/token/', { email, password, remember_me: true });

  let api = anon.withAuth(tokens);
  let info = await api.get<UserInfo>('/accounts/user-info/');
  if (!info.default_workspace_id) info = await api.get<UserInfo>('/accounts/user-info/');
  if (!info.default_workspace_id) throw new Error(`no default workspace for ${email} — see Task 3 Step 3`);

  const organizationId = info.organization.id;
  const workspaceId = info.default_workspace_id;
  api = anon.withAuth(tokens, organizationId, workspaceId);
  await beforePersonalKey?.({ email, password, tokens, organizationId, workspaceId, api });
  const keys = await createPersonalKey(api, `e2e-${label}-${runId}`);
  // 708 add.78: the evidence auditor matches these exactly (in memory only).
  mint(password, tokens.access, tokens.refresh, keys.api_key, keys.secret_key);
  // Last, once every credential is registered: start the demo workspace a new sign-up gets,
  // without waiting for it (specs that assert demo data call waitForDemoSeed).
  const demoSeed: DemoSeedStart = options.demoSeed === false ? 'skipped'
    : startDemoSeed(organizationId, { run: options.seedRunner });

  return { email, password, tokens, organizationId, workspaceId,
           apiKey: keys.api_key, secretKey: keys.secret_key, api, demoSeed };
}
