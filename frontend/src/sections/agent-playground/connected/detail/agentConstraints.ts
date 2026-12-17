import { sourceLabel } from "../connectedAgentLabels";

export type EpochSurfaceId = "prompt" | "tools" | "settings" | "code";
export type EpochModelMode = "locked" | "approved";

export interface AgentEpochModelConstraint {
  mode: EpochModelMode;
  approved: string[];
}

export interface AgentEpochConstraints {
  surfaces: EpochSurfaceId[];
  locked_paths: string[];
  model: AgentEpochModelConstraint;
  budget_credits: number;
  max_minutes: number | null;
  cost_margin_pct: number;
  reply_latency_margin_pct: number;
}

export interface AgentEpochConstraintsPatch {
  surfaces?: EpochSurfaceId[];
  locked_paths?: string[];
  model?: Partial<AgentEpochModelConstraint>;
  budget_credits?: number;
  max_minutes?: number | null;
  cost_margin_pct?: number;
  reply_latency_margin_pct?: number;
}

export interface AgentMustPassEnvironment {
  id: string;
  name: string;
  count: number;
}

export interface AgentMustPassSummary {
  total: number;
  environments: AgentMustPassEnvironment[];
}

export interface SurfaceDefinition {
  id: EpochSurfaceId;
  label: string;
  covers: string;
  hint: string;
}

export const SURFACE_ORDER: readonly EpochSurfaceId[] = [
  "prompt",
  "tools",
  "settings",
  "code",
];

// Safe defaults when an agent has no saved rules: missing never means everything.
export const DEFAULT_EPOCH_CONSTRAINTS: AgentEpochConstraints = {
  surfaces: ["prompt", "tools"],
  locked_paths: [],
  model: { mode: "locked", approved: [] },
  budget_credits: 15,
  max_minutes: null,
  cost_margin_pct: 25,
  reply_latency_margin_pct: 25,
};

export const COMMON_APPROVED_MODELS: readonly string[] = [
  "gpt-4o",
  "gpt-4.1",
  "claude-sonnet-4",
  "gemini-2.5-pro",
];

// Whole credits ($1 each), up to the API's budget_credits maximum.
export const CONSTRAINT_BUDGET_STEPS: readonly number[] = [
  5, 10, 15, 25, 50, 100, 250, 500,
];

export const CONSTRAINT_MINUTE_STEPS: readonly number[] = [
  15, 30, 60, 120, 150, 180, 240, 480, 1440,
];

export const CODE_SOURCES = new Set(["github", "archive"]);
const HOSTED_PLATFORM_SOURCES = new Set([
  "vapi",
  "retell",
  "livekit",
  "livekit_bridge",
  "bland",
  "eleven_labs",
]);

export interface ConstraintAgentLike {
  id?: string;
  name?: string | null;
  agentKind?: string | null;
  source?: string | null;
  provider?: string | null;
  model?: string | null;
}

export function isCodeAgentForConstraints(
  agent: ConstraintAgentLike | null | undefined,
): boolean {
  if (!agent) return false;
  if (agent.agentKind === "source") return true;
  return !!agent.source && CODE_SOURCES.has(agent.source);
}

/**
 * Plain reason shown when an agent type cannot be edited by an Epoch yet
 * (hosted platforms, phone, endpoint, MCP). Null for editable code agents.
 */
export function constraintsReadOnlyReason(
  agent: ConstraintAgentLike | null | undefined,
): string | null {
  if (!agent || isCodeAgentForConstraints(agent)) return null;
  const source = (agent.source || agent.provider || "").toLowerCase();
  if (HOSTED_PLATFORM_SOURCES.has(source)) {
    const label = sourceLabel(source);
    return `Built on ${label}, so Epochs can't edit this agent yet. Connect its code repository or upload its code to run Epochs.`;
  }
  if (source === "phone") {
    return "We can only call this phone agent, so Epochs can't edit it.";
  }
  return "We can only call this agent, so Epochs can't edit it.";
}

export function surfacesForAgent(
  agent: ConstraintAgentLike | null | undefined,
): SurfaceDefinition[] {
  const isUpload = agent?.source === "archive";
  return [
    {
      id: "prompt",
      label: "Prompt",
      covers: "Instructions, opening and closing",
      hint: "System prompt, persona rules, and how the agent opens or closes a conversation.",
    },
    {
      id: "tools",
      label: "Tools",
      covers: "Tool descriptions and parameters",
      hint: "Tool instructions, parameter descriptions, and schemas the agent reads.",
    },
    {
      id: "settings",
      label: "Settings",
      covers: "Knowledge, variables, speech and turn-taking",
      hint: "Retrieval settings, variable defaults, and voice or runtime configuration.",
    },
    {
      id: "code",
      label: "Code",
      covers: isUpload
        ? "Checks, parsers, routing and structure — ships as a patch for your upload"
        : "Checks, parsers, routing and structure — ships as a pull request",
      hint: "Agent source files, routing logic, and structural changes outside prompt text.",
    },
  ];
}

export function unavailableSurfaceReasons(
  agent: ConstraintAgentLike | null | undefined,
): Array<{ labels: string[]; why: string }> {
  const rows: Array<{ labels: string[]; why: string }> = [
    {
      labels: ["Skills", "Memory"],
      why: "Epochs can't change this yet",
    },
  ];
  if (!agent || isCodeAgentForConstraints(agent)) {
    return rows;
  }
  const source = (agent.source || agent.provider || "").toLowerCase();
  if (HOSTED_PLATFORM_SOURCES.has(source)) {
    const label = sourceLabel(source);
    rows.unshift({
      labels: ["Prompt", "Tools", "Settings", "Code"],
      why: `Managed on ${label} — connect its code repository or upload its code`,
    });
  } else {
    rows.unshift({
      labels: ["Prompt", "Tools", "Settings", "Code"],
      why: "We can only call this agent",
    });
  }
  return rows;
}

export function normalizeConstraints(
  raw: Partial<AgentEpochConstraints> | null | undefined,
): AgentEpochConstraints {
  if (!raw) return DEFAULT_EPOCH_CONSTRAINTS;
  const surfaceSet = new Set(
    raw.surfaces ?? DEFAULT_EPOCH_CONSTRAINTS.surfaces,
  );
  const approvedModels = raw.model?.approved;
  return {
    surfaces: SURFACE_ORDER.filter((id) => surfaceSet.has(id)),
    locked_paths: Array.isArray(raw.locked_paths) ? raw.locked_paths : [],
    model: {
      mode: raw.model?.mode === "approved" ? "approved" : "locked",
      approved: Array.isArray(approvedModels) ? approvedModels : [],
    },
    budget_credits:
      typeof raw.budget_credits === "number"
        ? raw.budget_credits
        : DEFAULT_EPOCH_CONSTRAINTS.budget_credits,
    max_minutes: typeof raw.max_minutes === "number" ? raw.max_minutes : null,
    cost_margin_pct:
      typeof raw.cost_margin_pct === "number"
        ? raw.cost_margin_pct
        : DEFAULT_EPOCH_CONSTRAINTS.cost_margin_pct,
    reply_latency_margin_pct:
      typeof raw.reply_latency_margin_pct === "number"
        ? raw.reply_latency_margin_pct
        : DEFAULT_EPOCH_CONSTRAINTS.reply_latency_margin_pct,
  };
}

export function isCustomConstraints(c: AgentEpochConstraints): boolean {
  const d = DEFAULT_EPOCH_CONSTRAINTS;
  if (
    c.surfaces.length !== d.surfaces.length ||
    c.surfaces.some((s, i) => s !== d.surfaces[i])
  ) {
    return true;
  }
  if (c.locked_paths.length > 0) return true;
  if (c.model.mode !== d.model.mode || c.model.approved.length > 0) return true;
  if (c.budget_credits !== d.budget_credits) return true;
  if (c.max_minutes !== d.max_minutes) return true;
  if (c.cost_margin_pct !== d.cost_margin_pct) return true;
  if (c.reply_latency_margin_pct !== d.reply_latency_margin_pct) return true;
  return false;
}

export function stepsWithCurrent(
  steps: readonly number[],
  current: number | null | undefined,
): number[] {
  const next = new Set(steps);
  if (typeof current === "number" && current > 0) next.add(current);
  return [...next].sort((a, b) => a - b);
}

export function modelOptionsFor(
  currentModel: string | null | undefined,
  approved: readonly string[],
): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  const add = (value: string | null | undefined) => {
    const trimmed = (value || "").trim();
    if (!trimmed || seen.has(trimmed)) return;
    seen.add(trimmed);
    out.push(trimmed);
  };
  add(currentModel);
  COMMON_APPROVED_MODELS.forEach(add);
  approved.forEach(add);
  return out;
}

export function plural(
  n: number,
  singular: string,
  pluralWord?: string,
): string {
  return `${n} ${n === 1 ? singular : pluralWord || `${singular}s`}`;
}
