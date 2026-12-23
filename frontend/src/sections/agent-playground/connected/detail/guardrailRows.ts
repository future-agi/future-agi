import {
  plural,
  type AgentMustPassSummary,
  type EpochModelMode,
} from "./agentConstraints";

export type GuardrailId = "model" | "must-pass";

/** One row of the agent's Guardrails table, in plain words. */
export interface GuardrailRow {
  id: GuardrailId;
  /** Which rule it is. */
  rule: string;
  /** One plain line under the rule name. */
  summary: string;
  /** Longer note shown from the info icon. */
  hint?: string;
  /** What the rule applies to. */
  appliesTo: string;
  /** The rule's state, as the user would say it. */
  state: string;
}

const MODEL_STATE: Record<EpochModelMode, string> = {
  locked: "Locked",
  approved: "Approved list",
};

/**
 * Builds the Guardrails rows from what the agent already returns. The API has
 * no "applies to" field, so it is derived: the model rule applies to model
 * switches, and the must-pass rule applies to the environments that test the
 * agent.
 */
export function guardrailRowsFor({
  modelMode,
  currentModel,
  mustPass,
}: {
  modelMode: EpochModelMode;
  currentModel?: string | null;
  mustPass?: AgentMustPassSummary | null;
}): GuardrailRow[] {
  const total = mustPass?.total ?? 0;
  const environments = mustPass?.environments ?? [];
  const envsWithMustPass = environments.filter((env) => env.count > 0);
  const envCount = envsWithMustPass.length || environments.length;

  return [
    {
      id: "model",
      rule: "Model",
      summary:
        modelMode === "approved"
          ? "May switch to an approved model"
          : `Stays ${currentModel || "as it is"}`,
      hint:
        modelMode === "approved"
          ? "Held to the same cost and reply time limits as any change. Never to a model off this list."
          : "An epoch never switches the model.",
      appliesTo: "Model switches",
      state: MODEL_STATE[modelMode],
    },
    {
      id: "must-pass",
      rule: "Must-pass scenarios",
      summary:
        total > 0
          ? `${total} across ${plural(envCount, "environment")} — any that breaks disqualifies`
          : "None marked yet",
      hint: "Mark them on each environment's Scenarios tab.",
      appliesTo:
        environments.length > 0
          ? plural(envCount, "environment")
          : "No environments yet",
      state: total > 0 ? `${total} marked` : "None marked",
    },
  ];
}
