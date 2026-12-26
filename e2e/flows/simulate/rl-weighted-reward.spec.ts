import type { APIResponse } from '@playwright/test';
import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { E2E } from '../../lib/env';
import { seedHarnessEnvironment } from '../../lib/simulate-seed';
import { publishLockForTraining } from './rl-weighted-reward.seed';

// Coverage this flow does not claim, and what covers it instead:
// - What a session with the weighted reward sends its sandbox on /create, the weighted block kept in its
//   grading, blind test evaluations never getting it, and ready-lock sub-goal redaction: they need a sandbox,
//   which this stack does not start. simulate/tests/test_rl_front_door.py (TestWeightedRewardOptIn),
//   test_rl_session_records.py and test_rl_evaluation_policy_only.py.
// - The rl-ui attempts and attempt detail fields: an attempt is listed once it has a task, which only a
//   sandbox's /create gives it. simulate/tests/test_rl_ui_endpoints.py.
//
// Deliberate failures, one run per check; each run must fail on that check and no earlier one:
// 1. drop weighted_reward= from open_session_for's create in simulate/services/rl_sessions.py: the column
//    reads "" for the opted-in session.
// 2. drop the KNOWN_WEIGHTED_REWARDS check in parse_weighted_reward: the unknown id answers 200.
// 3. drop check_create_weighted_reward from CreateView in simulate/views/rl_front_door.py: /create goes on to
//    boot a sandbox instead of answering 400 weighted_reward_header_required.
// 4. drop weighted_reward_definition from session_view: the RL access tab's sessions lose the field.

// Routes, pinned from simulate/rl_root_urls.py (mounted at simulate/urls.py _RL = api/rl/v1/):
// create_session and create; and simulate/urls.py rl-access/<environment_id>/ (RlAccessView).
// The trainer's client calls the API host itself, so these are absolute (the request fixture's base URL is the app's).
const RL = `${E2E.apiUrl}/simulate/api/rl/v1`;
const CREATE_SESSION = `${RL}/create_session`;
const CREATE = `${RL}/create`;
const RL_ACCESS = (env: string) => `/simulate/api/rl-access/${env}/`;
// simulate/views/harness_environment.py versions/lock, as SIM-E2E-045 locks the default pair.
const LOCK = (env: string) => `/simulate/api/harness-environments/${env}/versions/lock/`;
// accounts/views/keys.py: the Keys page's mint, a person's own key pinned to the request's workspace (as
// flows/auth/omega-credential-routes-fail-closed.spec.ts mints one). The RL front door takes it as
// X-API-Key "<api key>:<secret key>" (simulate/authentication.py TrainerApiKeyAuthentication).
const MINT = '/accounts/key/generate_secret_key/';
// simulate/services/rl_reward_definitions.py: WEIGHTED_REWARD_HEADER and WEIGHTED_REWARD_V1.
const WEIGHTED_HEADER = 'X-FI-Weighted-Reward';
const WEIGHTED_V1 = 'futureagi.reward.weighted_subgoals.v1';
// An id the platform does not know: a later version nobody defined.
const WEIGHTED_UNKNOWN = 'futureagi.reward.weighted_subgoals.v9';
// simulate/services/rl_sessions.py: the refusal codes (parse_weighted_reward, check_create_weighted_reward)
// and the reward a front-door lock pins (REWARD_VERSION).
const INVALID = 'weighted_reward_invalid';
const HEADER_REQUIRED = 'weighted_reward_header_required';
const FRONT_DOOR_REWARD = 'futureagi.reward.v2';
// Scorable scenarios the seed holds, as SIM-E2E-045 seeds them: the lock needs at least 4.
const REFUNDS = 6;
const LOOKUPS = 6;

interface MintedKey { result: { key_id: string; api_key: string; secret_key: string } }
interface LockedVersion { id: string; unlocked_at: string | null }
interface Versions { locked_versions: LockedVersion[] }
// simulate/serializers/rl_access.py RlAccessResponseSerializer / RlAccessSessionSerializer.
interface AccessSession {
  kind: string; session_id: string | null; task: string | null; reward_version: string | null;
  weighted_reward_definition?: string | null; status: string | null;
}
interface Access {
  environment_id: string; locked: boolean; lock: { env_name?: string | null } | null; sessions: AccessSession[];
}
interface Refusal { error: string; message: string; retryable: boolean }

// CreateSessionView answers an SSE body: "event: task_id\ndata: <session id>\n\nevent: end\ndata: \n\n".
const taskId = (body: string) => /^event: task_id\ndata: (\S+)$/m.exec(body)?.[1];

test(
  'SIM-E2E-109: a trainer opts a session into the weighted sub-goal reward and the RL access tab names it',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-109',
      area: 'simulate',
      userGoal:
        'A trainer opening RL sessions on a locked, published environment asks for the weighted sub-goal reward on '
        + 'create_session; the platform pins it on that session only, refuses an unknown reward and a /create '
        + 'that disagrees with the session, and the RL access tab shows which session asked for it',
      steps: [
        'seed a built, versioned environment with 12 scorable scenarios (e2e/lib/harness_environment_seed.py)',
        'lock its default versions through the API (versions/lock) and publish the lock as sealed releases (rl-weighted-reward.seed.ts)',
        'mint a personal key in the actor\'s workspace (the Keys page\'s mint)',
        'create_session with X-FI-Weighted-Reward futureagi.reward.weighted_subgoals.v1, then one with an unknown id, then one without the header',
        'send /create for each opened session with a weighted_reward body that disagrees with it',
        'read the environment\'s RL access tab (rl-access/<environment>/)',
      ],
      backendChecks: [
        'create_session with the header answers 200 with a task_id, and simulate_harness_rl_session pins weighted_reward futureagi.reward.weighted_subgoals.v1 on that row',
        'create_session with an unknown id answers 400 weighted_reward_invalid and writes no session row for the environment',
        'create_session without the header answers 200 and its row keeps weighted_reward ""',
        '/create whose body names another weighted reward answers 400 weighted_reward_header_required for both sessions, and neither session leaves state open',
        'GET rl-access/<environment>/ lists both sessions, the opted-in one with weighted_reward_definition futureagi.reward.weighted_subgoals.v1 and the other with null, both on reward_version futureagi.reward.v2',
      ],
    }),
  },
  async ({ actor, probe, request }, testInfo) => {
    // One seed exec and one publish exec (60 s each), a lock, a key and seven API calls.
    test.setTimeout(240_000);
    const seed = seedHarnessEnvironment({
      organizationId: actor.organizationId, workspaceId: actor.workspaceId,
      refunds: REFUNDS, lookups: LOOKUPS,
    });
    const env = seed.environmentId;

    const locked = await actor.api.request<Versions>('post', LOCK(env), {
      data: { environment_version_id: seed.environmentVersionId, suite_version_id: seed.suiteVersionId },
    });
    expect(locked.status).toBe(200);
    expect(locked.body.locked_versions.filter((one) => one.unlocked_at === null)).toHaveLength(1);

    const releaseName = `e2e_rlw_${testInfo.workerIndex}_${Date.now().toString(36)}`;
    const published = publishLockForTraining({
      organizationId: actor.organizationId, environmentId: env, releaseName,
    });
    const minted = await actor.api.post<MintedKey>(MINT, { key_name: `${releaseName}-key` });
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
      organizationId: actor.organizationId, workspaceId: actor.workspaceId, environmentId: env,
      releaseName, ...published, keyId: minted.result.key_id,
    }) });

    const trainer = { 'X-API-Key': `${minted.result.api_key}:${minted.result.secret_key}`, 'X-Deployment': releaseName };
    const openSession = (extra: Record<string, string> = {}) => request.post(CREATE_SESSION, {
      headers: { ...trainer, Accept: 'text/event-stream', ...extra },
    });
    const sessionRows = () => probe.pg<{ id: string; weighted_reward: string; state: string }>(
      `SELECT s.id::text AS id, s.weighted_reward, s.state FROM simulate_harness_rl_session s
         WHERE s.locked_version_id = $1 ORDER BY s.created_at`, [published.lockId]);
    const readSse = async (response: APIResponse) => {
      const body = await response.text();
      expect(response.status(), body).toBe(200);
      const id = taskId(body);
      expect(id, body).toMatch(/^[0-9a-f-]{36}$/);
      return id as string;
    };

    // Check 1: the opted-in session pins the weighted reward.
    const weighted = await readSse(await openSession({ [WEIGHTED_HEADER]: WEIGHTED_V1 }));
    expect(await sessionRows()).toEqual([expect.objectContaining({ id: weighted, weighted_reward: WEIGHTED_V1 })]);

    // Check 2: an unknown weighted reward is refused before any row is written.
    const unknown = await openSession({ [WEIGHTED_HEADER]: WEIGHTED_UNKNOWN });
    expect(unknown.status()).toBe(400);
    expect((await unknown.json() as Refusal).error).toBe(INVALID);
    expect((await sessionRows()).map((row) => row.id)).toEqual([weighted]);

    // Check 3: a session that did not ask keeps none.
    const plain = await readSse(await openSession());
    const opened = await sessionRows();
    expect(opened.map(({ id, weighted_reward }) => ({ id, weighted_reward }))).toEqual([
      { id: weighted, weighted_reward: WEIGHTED_V1 },
      { id: plain, weighted_reward: '' },
    ]);
    await testInfo.attach('sessions', { contentType: 'application/json', body: JSON.stringify(opened) });

    // Check 4: /create may not ask for a weighted reward the session did not pin, either way round.
    for (const [sid, asked] of [[weighted, 'futureagi.reward.v2'], [plain, WEIGHTED_V1]] as const) {
      const create = await request.post(CREATE, {
        headers: { ...trainer, 'X-Session-ID': sid, 'Content-Type': 'application/json' },
        data: { split: 'train', index: 0, weighted_reward: asked },
      });
      const refusal = await create.json() as Refusal;
      expect({ status: create.status(), error: refusal.error }, JSON.stringify(refusal))
        .toEqual({ status: 400, error: HEADER_REQUIRED });
    }
    expect(await sessionRows()).toEqual(opened);

    // Check 5: the RL access tab names which session asked for the weighted reward.
    const access = await actor.api.get<Access>(RL_ACCESS(env));
    await testInfo.attach('rl-access', { contentType: 'application/json', body: JSON.stringify(access) });
    expect(access).toMatchObject({ environment_id: env, locked: true, lock: { env_name: releaseName } });
    const rows = access.sessions
      .filter((row) => row.session_id === weighted || row.session_id === plain)
      .map(({ session_id, weighted_reward_definition, reward_version }) =>
        ({ session_id, weighted_reward_definition, reward_version }));
    expect(rows).toEqual([
      { session_id: plain, weighted_reward_definition: null, reward_version: FRONT_DOOR_REWARD },
      { session_id: weighted, weighted_reward_definition: WEIGHTED_V1, reward_version: FRONT_DOOR_REWARD },
    ]);
  },
);
