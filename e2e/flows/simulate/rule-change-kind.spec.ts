import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';
import { seedEnvironment } from '../../lib/environment-seed';
import { seedRuleChangeOffer } from './rule-change-kind.seed';

// API-level on purpose: the stack raises no nudge (HARNESS_VERSIONING_NUDGES_ENABLED is off,
// e2e/stack/docker-compose.e2e.yml), so the card never shows in the browser here. This flow drives the routes the
// card calls (frontend/src/api/simulate-environments/nudgeActions.js) on a seeded offer.
// Not claimed here: how a prompt edit yields rule_changes (simulate/tests/test_harness_nudges.py TestRuleChangeFacts),
// a policy answer's rebuild (TestChangeKind) and compare's criteria-changed mark (test_harness_compare_runs.py
// TestEditedRuns).
//
// Deliberate failures, one run per check:
// 1. seed the environment offer with no rule_changes: the listing's asks_change_kind is false.
// 2. post answer "no" in place of change_kind "fix": the version's rule_change_kind stays null.
// 3. post the second answer before the first: it is accepted (200), not refused.

// Routes, pinned from simulate/views/harness_environment.py (nudges, answer_nudge).
const nudgesPath = (env: string) => `/simulate/api/harness-environments/${env}/nudges/`;
const answerPath = (env: string, nudge: string) => `${nudgesPath(env)}${nudge}/answer/`;
// simulate/services/harness_versioning/nudges.py change_kind_not_asked.
const NOT_ASKED = 'change_kind_not_asked';

// HarnessNudgeSerializer, the fields this flow reads.
interface Nudge {
  id: string;
  target: string;
  state: string;
  asks_change_kind: boolean;
  change_kind: 'fix' | 'policy' | null;
  facts: { rule_changes?: Record<string, unknown>[] } | null;
}

interface Kept { kind: string | null; state: string }

test(
  'SIM-E2E-126: a person marks a changed prompt rule a fix, the offer is skipped and the version keeps the answer',
  {
    tag: ['@flow'],
    annotation: flowAnnotation({
      id: 'SIM-E2E-126',
      area: 'simulate',
      userGoal:
        'A person whose new agent version changed a prompt rule a sub-goal grades answers the rebuild offer\'s "fix or policy change" question with fix: the offer is skipped without a rebuild, the answer is kept on the agent version, and the question is not asked again',
      steps: [
        'seed a built, versioned environment whose agent has a saved version (lib/environment-seed.ts)',
        'seed its pending environment and suite rebuild offers listing one changed rule (rule-change-kind.seed.ts)',
        'list the environment\'s nudges',
        'answer the environment offer with change_kind fix',
        'answer it again with change_kind policy',
      ],
      backendChecks: [
        'the listing asks on the environment offer only, has no answer yet, and lists the rule change without its scenario keys',
        'the fix answers 200 with the offer skipped (answered_no) and change_kind fix; simulate_agent_version holds rule_change_kind fix and simulate_harness_nudge state answered_no',
        'the second answer is refused 409 change_kind_not_asked and the recorded answer stays fix',
      ],
    }),
  },
  async ({ actor, probe }, testInfo) => {
    // Seeding runs two scripts in the backend container; the rest is three API calls and two Postgres reads.
    test.setTimeout(180_000);
    const name = `e2e-rule-change-${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const rule = `Ask for the one-time code before ${name}.`;
    const subGoal = `Asked for the code (${name})`;

    const environment = seedEnvironment({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
      name,
      agentVersion: true,
    });
    const offer = seedRuleChangeOffer({
      organizationId: actor.organizationId,
      environmentId: environment.environmentId,
      rule,
      scenarioKey: environment.scenarioKeys[0],
      subGoal,
    });
    await testInfo.attach('seeded', { contentType: 'application/json', body: JSON.stringify({
      name, organizationId: actor.organizationId, environmentId: environment.environmentId, ...offer,
    }) });

    const readKept = async (): Promise<Kept> => {
      const [row] = await probe.pg<Kept>(
        `SELECT v.rule_change_kind AS kind, n.state
           FROM simulate_harness_nudge n JOIN simulate_agent_version v ON v.id = n.trigger_agent_version_id
          WHERE n.id = $1`,
        [offer.environmentNudgeId]);
      return row;
    };

    // Check 1.
    const listed = await actor.api.get<Nudge[]>(nudgesPath(environment.environmentId));
    await testInfo.attach('listed', { contentType: 'application/json', body: JSON.stringify(listed) });
    const byId = new Map(listed.map((one) => [one.id, one]));
    expect(byId.get(offer.environmentNudgeId)).toMatchObject({
      target: 'environment', state: 'pending', asks_change_kind: true, change_kind: null,
    });
    expect(byId.get(offer.environmentNudgeId)?.facts?.rule_changes).toEqual([
      { rule_id: expect.stringMatching(/^rule-/), rule, kind: 'edited', sub_goals: [subGoal] },
    ]);
    expect(byId.get(offer.suiteNudgeId)).toMatchObject({ target: 'suite', asks_change_kind: false });

    // Check 2.
    const fixed = await actor.api.request<Nudge>('post', answerPath(environment.environmentId, offer.environmentNudgeId),
      { data: { change_kind: 'fix' } });
    await testInfo.attach('fix', { contentType: 'application/json', body: JSON.stringify(fixed) });
    expect(fixed.status).toBe(200);
    expect(fixed.body).toMatchObject({
      id: offer.environmentNudgeId, state: 'answered_no', asks_change_kind: false, change_kind: 'fix',
    });
    expect(await readKept()).toEqual({ kind: 'fix', state: 'answered_no' });

    // Check 3.
    const again = await actor.api.request<{ error: string }>('post',
      answerPath(environment.environmentId, offer.environmentNudgeId), { data: { change_kind: 'policy' } });
    await testInfo.attach('again', { contentType: 'application/json', body: JSON.stringify(again) });
    expect(again.status).toBe(409);
    expect(again.body.error).toBe(NOT_ASKED);
    expect(await readKept()).toEqual({ kind: 'fix', state: 'answered_no' });
  },
);
