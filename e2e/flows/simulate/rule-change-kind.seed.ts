import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { resolveBackendContainer, runSeedScript, seedSuffix } from '../../lib/simulate-seed';

// Raises the environment offer a saved agent version whose prompt changed a cited rule leaves: a pending
// environment nudge whose facts list that rule change (nudges.diff_facts, facts.rule_changes), plus the
// pending suite offer beside it, which never asks. The stack leaves HARNESS_VERSIONING_NUDGES_ENABLED off
// (e2e/stack/docker-compose.e2e.yml), so nothing raises a nudge there; listing and answering one only need
// versioning, which both overlays enable. simulate/tests/test_harness_nudges.py TestChangeKind seeds the same
// rows; TestRuleChangeFacts covers how a prompt edit yields rule_changes.
const SEED_SCRIPT = `
import json
import os

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django

django.setup()

from simulate.models import HarnessNudge, HostedHarnessJob

environment = HostedHarnessJob.no_workspace_objects.get(
    id=os.environ["SEED_ENVIRONMENT_ID"], organization_id=os.environ["SEED_ORG_ID"]
)
facts = {
    "rule_changes": [
        {
            "rule_id": "rule-" + os.environ["SEED_SUFFIX"],
            "rule": os.environ["SEED_RULE"],
            "kind": "edited",
            "scenario_keys": [os.environ["SEED_SCENARIO_KEY"]],
            "sub_goals": [os.environ["SEED_SUB_GOAL"]],
        }
    ]
}
offers = {
    target: HarnessNudge.no_workspace_objects.create(
        job=environment,
        organization_id=environment.organization_id,
        workspace_id=environment.workspace_id,
        target=target,
        state="pending",
        facts=facts,
        trigger_agent_version=environment.agent_version,
        base_environment_version_id=environment.environment_version_id,
    )
    for target in ("environment", "suite")
}
print(json.dumps({
    "environmentNudgeId": str(offers["environment"].id),
    "suiteNudgeId": str(offers["suite"].id),
    "agentVersionId": str(environment.agent_version_id),
}))
`;

export interface RuleChangeOfferSeed { environmentNudgeId: string; suiteNudgeId: string; agentVersionId: string }

export function seedRuleChangeOffer(opts: {
  organizationId: string;
  environmentId: string;
  rule: string;
  scenarioKey: string;
  subGoal: string;
}): RuleChangeOfferSeed {
  const container = resolveBackendContainer();
  const suffix = seedSuffix();
  const dir = mkdtempSync(join(tmpdir(), 'e2e-rule-change-'));
  const scriptPath = join(dir, `seed-${suffix}.py`);
  writeFileSync(scriptPath, SEED_SCRIPT);
  try {
    return runSeedScript(container, scriptPath, `rule-change-${suffix}.py`, {
      SEED_ORG_ID: opts.organizationId,
      SEED_ENVIRONMENT_ID: opts.environmentId,
      SEED_SUFFIX: suffix,
      SEED_RULE: opts.rule,
      SEED_SCENARIO_KEY: opts.scenarioKey,
      SEED_SUB_GOAL: opts.subGoal,
    }) as RuleChangeOfferSeed;
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}
