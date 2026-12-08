// What to do about each reason Run Epoch can't start, by the server's code. The
// server's message says why; this names the next step and where it is. Pure, so
// the issue drawer and the run's launch form say the same thing.
import type {
  AgentFixLaunchBlockedApi,
  AgentFixLaunchOptionsApi,
  AgentFixShipReadinessApi,
  AgentFixShipReadinessApiPath,
} from "src/generated/api-contracts/api.schemas";
import { paths } from "src/routes/paths";

export interface BlockerAction {
  label: string;
  href: string;
}

// The part of the server's refusal an action reads: the issue it names, if any.
type Refusal = Partial<Pick<AgentFixLaunchBlockedApi, "cluster_id">> | null;

type ActionOf = (envId?: string, refusal?: Refusal) => BlockerAction | null;

const environments = paths.dashboard.simulate.environments;

const openEnvironment: ActionOf = (envId) => ({
  label: "Open the environment",
  href: environments.detail(envId),
});

// A new environment's build saves the agent and environment versions an epoch
// works on; nothing done later to one made before them does both.
const buildEnvironment: ActionOf = () => ({
  label: "Build an environment",
  href: environments.root,
});

// A page that fixes it. `refusal` is the server's whole answer, for one that names
// what to open.
const ACTIONS: Record<string, ActionOf> = {
  environment_not_built: openEnvironment,
  environment_building: openEnvironment,
  environment_build_failed: openEnvironment,
  environment_update_failed: openEnvironment,
  environment_updating: openEnvironment,
  fix_run_all_errored: (envId) => ({
    label: "Open its runs",
    href: environments.workspaceTab(envId, "runs"),
  }),
  fix_run_errored: (envId) => ({
    label: "Open its runs",
    href: environments.workspaceTab(envId, "runs"),
  }),
  fix_source_errored: (envId) => ({
    label: "Open its runs",
    href: environments.workspaceTab(envId, "runs"),
  }),
  fix_source_eval_only_failures: (envId) => ({
    label: "Open its runs",
    href: environments.workspaceTab(envId, "runs"),
  }),
  fix_source_unjudged: (envId) => ({
    label: "Open its runs",
    href: environments.workspaceTab(envId, "runs"),
  }),
  // Its next step is a rebuild, on the environment's page.
  conversation_workspace_not_ready: openEnvironment,
  environment_agent_unversioned: buildEnvironment,
  drafts_unavailable: buildEnvironment,
  fix_variations_source_moved: (envId) => ({
    label: "Open its runs",
    href: environments.workspaceTab(envId, "runs"),
  }),
  // The other issue's page shows its epoch starting.
  issue_epoch_measuring: (_envId, refusal) =>
    refusal?.cluster_id
      ? {
          label: "Open that issue",
          href: paths.dashboard.errorFeed.detail(refusal.cluster_id),
        }
      : null,
  fix_draft_open: (envId) => ({
    label: "Review unsaved changes",
    href: environments.workspaceTab(envId, "scenarios"),
  }),
  issue_scenarios_limit: (envId) => ({
    label: "Open scenarios",
    href: environments.workspaceTab(envId, "scenarios"),
  }),
  fix_run_active: (envId) => ({
    label: "Open its epochs",
    href: environments.workspaceTab(envId, "improvements"),
  }),
  usage_limit: () => ({
    label: "See usage",
    href: paths.dashboard.settings.usageSummary,
  }),
  fix_github_not_connected: () => ({
    label: "Connect GitHub",
    href: paths.dashboard.settings.integrations,
  }),
};

// What to do, in one sentence under the server's reason when it doesn't say.
const HINTS: Record<string, string> = {
  // Only a self-hosted deployment runs with them off; its operator turns them on.
  fix_unavailable: "Ask your Future AGI admin to turn on agent versions.",
  // With versions on, only an environment made before they were kept has none.
  drafts_unavailable:
    "Build a new environment from the same upload or GitHub repository, then Run Epoch there.",
  fix_agent_not_editable:
    "Pick an environment whose agent is uploaded or from GitHub.",
  fix_targets_too_few:
    "Keep more of the drafted scenarios, or Run Epoch again and pick other traces.",
};

// The link that fixes the blocker, or null.
export const blockerAction = (
  code: string,
  envId?: string,
  refusal?: Refusal,
): BlockerAction | null => ACTIONS[code]?.(envId, refusal) ?? null;

// What to do, or null.
export const blockerHint = (code: string): string | null => HINTS[code] ?? null;

// How the winner ships, in words, before launch. A pull request that can't open
// now ships as a patch; the server's reason says what a pull request needs.
const SHIP_PATH: Record<AgentFixShipReadinessApiPath, string> = {
  pull_request: "A pull request on the agent's repository",
  make_default: "A new version of the agent, made the default when you choose",
};

export const shipHeadline = (ship: AgentFixShipReadinessApi): string =>
  ship.path === "pull_request" && ship.blocked
    ? "A patch to download"
    : SHIP_PATH[ship.path];

export const HELD_BACK_PENDING = {
  variations:
    "The cases held back to prove the fix are chosen after the variations are written.",
  edited:
    "These aren't the suggested cases to fix, so the ones held back to prove the fix are chosen from them when the epoch starts.",
} as const;

export type HeldBack =
  | { keys: string[] }
  | { pending: keyof typeof HELD_BACK_PENDING };

// The cases held back to prove the fix, as the launch form shows them: the keys
// the server picked for the suggested targets, or why there are none to show.
// Below `cases_min` the epoch writes variations first and picks them with those;
// `edited`: the targets differ from the suggested ones, so the launch picks them.
// On a locked version the launch holds back the picked cases of its test split,
// however few, so they are known for any pick and come only from that split.
export function heldBackOf(
  options: Pick<
    AgentFixLaunchOptionsApi,
    "held_back_scenario_keys" | "suggested" | "limits"
  > &
    Partial<Pick<AgentFixLaunchOptionsApi, "held_back_from" | "scenarios">>,
  targets: string[],
): HeldBack {
  if (options.held_back_from === "locked_version") {
    const test = new Set(
      (options.scenarios ?? [])
        .filter((one) => one.split === "test")
        .map((one) => one.key),
    );
    return { keys: targets.filter((key) => test.has(key)) };
  }
  const keys = options.held_back_scenario_keys;
  const suggested = options.suggested.target_scenario_keys;
  const same =
    targets.length === suggested.length &&
    suggested.every((key) => targets.includes(key));
  if (same && keys != null) return { keys };
  if (targets.length < (options.limits?.cases_min ?? 0)) {
    return { pending: "variations" };
  }
  return same ? { keys: [] } : { pending: "edited" };
}
