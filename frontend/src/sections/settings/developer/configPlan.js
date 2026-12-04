/*
  Workspace settings as code (T38; clients.md "Later manifest management"):
  plan compares a settings file with a named workspace profile, apply makes
  the reviewed changes, promote copies approved settings from one workspace
  to another. Profiles name workspaces — never simulation environments — and
  nothing here deploys or changes the customer's agent.
*/

export const CONFIG_CMDS = `# What would change in the staging workspace — nothing is applied
fi config plan --profile staging -f futureagi.yaml

# Apply that reviewed plan
fi config apply --profile staging --plan plan-7f3a

# Copy the approved settings from staging to production
fi config promote --from staging --to production

# Undo a change, where it can be undone
fi config rollback --profile production --change ch-1042`;

export const PROFILES = {
  staging: { workspace: "Acme · Staging" },
  production: { workspace: "Acme · Production" },
};

/** One plan: each change, and how far it can be rolled back. */
export const SAMPLE_PLAN = {
  id: "plan-7f3a",
  profile: "staging",
  file: "futureagi.yaml @ 3c9e1d2",
  changes: [
    {
      op: "add",
      path: "evals/refund-policy",
      what: "Refund policy followed",
      rollback: "Reversible",
    },
    {
      op: "change",
      path: "alerts/error-spike",
      what: "Threshold 5% → 3%",
      rollback: "Reversible",
      note: "Alerts already sent stay sent",
    },
    {
      op: "change",
      path: "prompts/support-greeting",
      what: "Default v4 → v5",
      rollback: "Reversible",
    },
    {
      op: "remove",
      path: "datasets/old-returns-2025",
      what: "Delete dataset",
      rollback: "Irreversible",
      note: "The rows are deleted",
      danger: true,
    },
  ],
};

export const OP_LABEL = { add: "+ Add", change: "~ Change", remove: "− Remove" };

/** Counts per op, for the coloured summary. */
export const COUNTS_OF = (plan) =>
  ["add", "change", "remove"].map((op) => ({
    op,
    n: plan.changes.filter((c) => c.op === op).length,
  }));

/** "+1  ~2  −1" */
export const SUMMARY_OF = (plan) => {
  const n = (op) => plan.changes.filter((c) => c.op === op).length;
  return `+${n("add")}  ~${n("change")}  −${n("remove")}`;
};

/** The demo states of a plan: as made, out of date, stopped partway. */
export const PLAN_STATES = [
  { id: "normal", label: "Ready" },
  { id: "stale", label: "Out of date" },
  { id: "partial", label: "Stopped partway" },
];

export const STALE_TEXT =
  "Out of date · run fi config plan again";

/** Apply stopped after N changes: which went through, which didn't, and why. */
export const PARTIAL_OF = (plan) => {
  const done = Math.ceil(plan.changes.length / 2);
  return {
    done,
    total: plan.changes.length,
    applied: plan.changes.slice(0, done).map((c) => c.path),
    notApplied: plan.changes.slice(done).map((c) => c.path),
    reason: "prompts/support-greeting: v5 doesn't exist in staging · fix, then plan again",
  };
};

/** Promote staging → production: only the settings that differ. */
export const SAMPLE_PROMOTE = {
  id: "promote-staging-production",
  from: "staging",
  to: "production",
  file: "staging @ ch-1041",
  changes: [
    {
      op: "add",
      path: "evals/refund-policy",
      what: "Refund policy followed",
      rollback: "Reversible",
    },
    {
      op: "change",
      path: "alerts/error-spike",
      what: "Threshold 5% → 3%",
      rollback: "Reversible",
      note: "Alerts already sent stay sent",
    },
    {
      op: "change",
      path: "prompts/support-greeting",
      what: "Default v4 → v5",
      rollback: "Reversible",
    },
    {
      op: "remove",
      path: "datasets/old-returns-2025",
      what: "Delete dataset",
      rollback: "Irreversible",
      note: "The rows are deleted",
      danger: true,
    },
  ],
};

/** Recent changes — newest first. `rollback` is false when it can't be undone. */
export const SAMPLE_HISTORY = [
  {
    id: "ch-1042",
    profile: "production",
    kind: "Promote",
    summary: "3 changes from staging",
    by: "Priya N.",
    at: "2 days ago",
    rollback: true,
  },
  {
    id: "ch-1041",
    profile: "staging",
    kind: "Apply",
    summary: "Plan plan-7e21 · 2 changes",
    by: "Marcus L.",
    at: "5 days ago",
    rollback: true,
  },
  {
    id: "ch-1040",
    profile: "staging",
    kind: "Apply",
    summary: "Plan plan-7b08 · dataset removed",
    by: "Priya N.",
    at: "9 days ago",
    rollback: false,
  },
];

/** What the file manages, and what was edited in the console since the last apply. */
export const MANAGED = [
  { path: "evals/refund-policy", kind: "Eval" },
  { path: "alerts/error-spike", kind: "Alert", drift: true },
  { path: "prompts/support-greeting", kind: "Prompt" },
  { path: "datasets/old-returns-2025", kind: "Dataset" },
];

export const FILE_NAME = "futureagi.yaml";

/** Secrets are references, never values. */
export const YAML_SAMPLE = `# futureagi.yaml
version: 1
workspace: staging

evals:
  refund-policy:
    rubric: "The agent follows the refund policy"
    threshold: 0.8

alerts:
  error-spike:
    threshold: 0.03   # 3% of calls
    notify: slack:#agent-alerts

prompts:
  support-greeting:
    default: v5

integrations:
  slack:
    token: env(SLACK_BOT_TOKEN)   # a reference, never the value`;
