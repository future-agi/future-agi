// The ten families a customer reads usage in. Presentation only: rates, free
// allowances, credits and the amount due stay the server's, and a family is a
// sum of money, never of quantities (tokens and GB have no common unit).

/**
 * How a family is paid for. Prepaid usage is on no invoice; "unknown" is for
 * meters this build cannot tell, which the server has counted on one side.
 */
export type Settlement = "eligible" | "passthrough" | "prepaid" | "unknown";

export interface UsageDimension {
  key: string;
  display_name?: string;
  display_unit?: string;
  current_usage?: number;
  current_usage_raw?: number;
  projected_usage?: number;
  free_allowance?: number;
  estimated_cost?: number;
  /** The server's own family, for a meter this build does not know. */
  family?: string;
  is_included?: boolean;
  tier_breakdown?: Array<{
    range?: string;
    rate?: string;
    usage?: number;
    cost?: number;
  }>;
}

export interface StatementFamily {
  key: string;
  label: string;
  description: string;
  settlement: Settlement;
  colorIndex: number;
  dimensions: readonly string[];
}

export const STATEMENT_FAMILIES: readonly StatementFamily[] = Object.freeze([
  {
    key: "compute",
    label: "Compute",
    description: "Sandbox, deployment and database hours",
    settlement: "eligible",
    colorIndex: 0,
    dimensions: [
      "sandbox_vcpu_hours",
      "sandbox_ram_gib_hours",
      "deployment_vcpu_hours",
      "deployment_ram_gib_hours",
      "postgres_cu_hours",
      "sandbox_minutes",
    ],
  },
  {
    key: "gpu_compute",
    label: "GPU Compute",
    description: "GPU hours by hardware type",
    settlement: "eligible",
    colorIndex: 1,
    dimensions: [
      "sandbox_gpu_t4_hours",
      "sandbox_gpu_l4_hours",
      "sandbox_gpu_a10g_hours",
      "sandbox_gpu_l40s_hours",
      "sandbox_gpu_a100_40_hours",
      "sandbox_gpu_a100_80_hours",
      "sandbox_gpu_h100_hours",
      "sandbox_gpu_h200_hours",
      "sandbox_gpu_b200_hours",
    ],
  },
  {
    key: "storage_retention",
    label: "Storage & Retention",
    description: "Volumes, files, databases, memory and longer retention",
    settlement: "eligible",
    colorIndex: 2,
    dimensions: [
      "sandbox_volume_gb_month",
      "sandbox_snapshot_gb_month",
      "kept_files_gb_month",
      "retention_extended_gb_month",
      "memory_storage_gb_month",
      "postgres_storage_gb_month",
      "kv_storage_gb_month",
      "object_storage_gb_month",
    ],
  },
  {
    key: "network_operations",
    label: "Network & Operations",
    description: "Outbound data, requests, tool calls and cache hits",
    settlement: "eligible",
    colorIndex: 3,
    dimensions: [
      "sandbox_egress_gb",
      "deployment_edge_requests",
      "gateway_cache_hits",
      "mcp_byo_calls",
      "mcp_managed_calls",
      "trigger_events",
      "kv_commands",
      "gateway_exact_cache_hits",
      "gateway_requests",
    ],
  },
  {
    key: "observability",
    label: "Observability",
    description: "Trace ingest, gateway logs and trace analysis",
    settlement: "eligible",
    colorIndex: 4,
    dimensions: [
      "observe_ingest_gb",
      "gateway_logs_gb",
      "error_feed_traces",
      "setup_helper_runs",
      "tracing_events",
    ],
  },
  {
    key: "evaluation_protection",
    label: "Evaluation & Protection",
    description: "Evaluation runs and Protect checks",
    settlement: "eligible",
    colorIndex: 5,
    dimensions: ["protect_ai_checks", "eval_code_checks", "eval_judge_runs"],
  },
  {
    key: "ai_memory",
    label: "AI & Memory",
    description: "AI features and memory processing",
    settlement: "eligible",
    colorIndex: 6,
    dimensions: [
      "memory_extraction_tokens",
      "memory_vault_tokens",
      "memory_dreaming_tokens",
      "ai_feature_usd",
    ],
  },
  {
    key: "simulation_training",
    label: "Simulation & Training",
    description: "Simulations, call scoring and RL environments",
    settlement: "eligible",
    colorIndex: 7,
    dimensions: [
      "real_call_scoring_minutes",
      "simulate_text_tokens",
      "rl_environment_model_usd",
      "voice_sim_minutes",
    ],
  },
  {
    key: "vendor_passthrough",
    label: "Vendor Pass-Through",
    description: "Model and tool vendors, billed at cost",
    settlement: "passthrough",
    colorIndex: 8,
    dimensions: ["model_passthrough_usd", "paid_tool_upstream_usd"],
  },
  {
    key: "prepaid_managed",
    label: "Prepaid Managed Usage",
    description: "Paid from your credit balance as it is used",
    settlement: "prepaid",
    colorIndex: 9,
    dimensions: ["managed_spend"],
  },
]);

/**
 * Where a meter goes that this build does not know yet. It is its own visible
 * row and not one of the ten families, so its cost is never lost or misfiled.
 */
export const UNRECOGNIZED_FAMILY: StatementFamily = Object.freeze({
  key: "unrecognized",
  label: "New usage types",
  description: "Meters added recently",
  settlement: "unknown" as const,
  colorIndex: 10,
  dimensions: [],
});

// Additional meter names outside the original catalog, including older plans.
const EXTRA_METER_FAMILY: Readonly<Record<string, string>> = Object.freeze({
  sandbox_perf_vcpu_hours: "compute",
  sandbox_perf_ram_gib_hours: "compute",
  sandbox_compute: "compute",
  storage: "storage_retention",
  living_memory: "storage_retention",
  mcp_tool_calls: "network_operations",
  observe_ingestion: "observability",
  eval_runs: "evaluation_protection",
  ai_credits: "ai_memory",
  text_sim_tokens: "simulation_training",
  simulation: "simulation_training",
  gateway_managed_spend: "prepaid_managed",
});

const FAMILY_BY_KEY = new Map(
  STATEMENT_FAMILIES.map((family) => [family.key, family]),
);
const FAMILY_BY_DIMENSION = new Map(
  STATEMENT_FAMILIES.flatMap((family) =>
    family.dimensions.map((dimension) => [dimension, family] as const),
  ),
);

/** The one family a meter is listed in; never throws on an unknown key. */
export function familyForDimension(dimension: unknown): StatementFamily {
  const key = String(dimension ?? "");
  return (
    FAMILY_BY_DIMENSION.get(key) ??
    FAMILY_BY_KEY.get(
      Object.hasOwn(EXTRA_METER_FAMILY, key) ? EXTRA_METER_FAMILY[key] : "",
    ) ??
    UNRECOGNIZED_FAMILY
  );
}

export const isPrepaidDimension = (dimension: unknown) =>
  familyForDimension(dimension).settlement === "prepaid";

export interface SharedAllowance {
  id: "A" | "B" | "C";
  label: string;
  dimensions: readonly string[];
}

// Free allowances that several meters draw from together. The server repeats
// the whole allowance on each of them, so it must not be added up.
export const SHARED_ALLOWANCES: readonly SharedAllowance[] = Object.freeze([
  {
    id: "A",
    label: "trace ingest and gateway logs",
    dimensions: ["observe_ingest_gb", "gateway_logs_gb"],
  },
  {
    id: "B",
    label: "sandbox and deployment compute",
    dimensions: ["sandbox_vcpu_hours", "sandbox_perf_vcpu_hours", "deployment_vcpu_hours"],
  },
  {
    id: "C",
    label: "sandbox and deployment memory",
    dimensions: [
      "sandbox_ram_gib_hours",
      "sandbox_perf_ram_gib_hours",
      "deployment_ram_gib_hours",
    ],
  },
]);

export const sharedAllowanceFor = (dimension: string): SharedAllowance | null =>
  SHARED_ALLOWANCES.find((pool) => pool.dimensions.includes(dimension)) ?? null;

/** Meters in the order in which the server gives a shared allowance out. */
export function inAllowanceOrder(dimensions: UsageDimension[]) {
  const place = (dim: UsageDimension) =>
    sharedAllowanceFor(dim.key)?.dimensions.indexOf(dim.key) ?? 0;
  return [...dimensions].sort((a, b) => place(a) - place(b));
}

const amount = (value: unknown) => {
  const number = Number(value ?? 0);
  return Number.isFinite(number) ? number : 0;
};

export const dimensionCost = (dim: UsageDimension) =>
  amount(dim?.estimated_cost);

// Priced at $0 on the current plans, or replaced there by other meters. A month
// on an older plan can still have charged for one, and then it has a cost.
const NEVER_CHARGED = new Set([
  "ai_credits",
  "storage",
  "text_sim_tokens",
  "sandbox_minutes",
  "gateway_exact_cache_hits",
  "gateway_requests",
  "setup_helper_runs",
  "tracing_events",
  "voice_sim_minutes",
]);

/** A meter that costs nothing on the current plans, however much is used. */
export const isIncludedAtNoCharge = (dim: UsageDimension): boolean =>
  (NEVER_CHARGED.has(dim.key) || dim.is_included === true) &&
  dimensionCost(dim) === 0;

const isUsed = (dim: UsageDimension) =>
  amount(dim.current_usage) > 0 || amount(dim.current_usage_raw) > 0;

/**
 * Whether a meter is listed without asking for the unused ones. A charge always
 * is, whatever the meter. Use inside a free allowance is too, since more of it
 * will cost money.
 */
export const isListedByDefault = (dim: UsageDimension): boolean =>
  dimensionCost(dim) !== 0 || (isUsed(dim) && !isIncludedAtNoCharge(dim));

// The older meters that a company kept on the earlier free plan is limited by.
// The server gives them an allowance for such a company only.
const KEPT_FREE_METERS = new Set([
  "ai_credits",
  "storage",
  "text_sim_tokens",
  "voice_sim_minutes",
]);

/** Whether usage is read in families: the current plans, without a kept one. */
export function readsInFamilies(
  overview:
    | { is_pricing_v2?: boolean; dimensions?: UsageDimension[] | null }
    | null
    | undefined,
): boolean {
  if (overview?.is_pricing_v2 !== true) return false;
  return !(overview.dimensions ?? []).some(
    (dim) => KEPT_FREE_METERS.has(dim?.key) && amount(dim.free_allowance) > 0,
  );
}

/**
 * Whether a company on a kept earlier plan sees a meter without asking: its own
 * older meters, and any other that it used.
 */
export const isShownOnKeptPlan = (dim: UsageDimension): boolean =>
  OLDER_PLAN_METERS.has(dim.key) || isListedByDefault(dim);

export interface FamilyRow extends StatementFamily {
  /** Every meter of the family that the server sent. */
  meters: UsageDimension[];
  /** The ones listed without asking for the unused meters. */
  listed: UsageDimension[];
  subtotal: number;
}

export interface Statement {
  families: FamilyRow[];
  /** Meters that the switch adds to the list. */
  hiddenMeters: number;
  /** Whether one of the hidden meters was used, at no charge. */
  hiddenUse: boolean;
}

/** The meters of a usage overview in their families, in statement order. */
export function buildStatement(
  dimensions: UsageDimension[] | null | undefined,
): Statement {
  const meters = new Map<string, UsageDimension[]>();
  (Array.isArray(dimensions) ? dimensions : []).forEach((dim) => {
    if (!dim) return;
    const own = familyForDimension(dim.key);
    const { key } =
      own === UNRECOGNIZED_FAMILY
        ? FAMILY_BY_KEY.get(String(dim.family)) ?? own
        : own;
    meters.set(key, [...(meters.get(key) ?? []), dim]);
  });
  const families = [...STATEMENT_FAMILIES, UNRECOGNIZED_FAMILY]
    .filter((family) => meters.has(family.key))
    .map((family) => {
      const all = meters.get(family.key) ?? [];
      return {
        ...family,
        meters: all,
        listed: all.filter(isListedByDefault),
        subtotal: all.reduce((sum, dim) => sum + dimensionCost(dim), 0),
      };
    });
  const billed = families.filter(isInStatement);
  return {
    families,
    hiddenMeters: billed.reduce(
      (count, family) => count + family.meters.length - family.listed.length,
      0,
    ),
    hiddenUse: billed.some((family) =>
      family.meters.some((dim) => isUsed(dim) && !isListedByDefault(dim)),
    ),
  };
}

/** Prepaid usage has a panel of its own and is no row of the statement. */
const isInStatement = (family: StatementFamily) =>
  family.settlement !== "prepaid";

export interface ShownFamily {
  family: FamilyRow;
  meters: UsageDimension[];
}

/**
 * The rows that the page lists, with or without the unused meters. The table,
 * the counts above it and the details below it all read this one list.
 */
export function shownFamilies(
  statement: Statement,
  showUnused: boolean,
): ShownFamily[] {
  return statement.families
    .filter(isInStatement)
    .map((family) => ({
      family,
      meters: showUnused ? family.meters : family.listed,
    }))
    .filter((row) => row.meters.length > 0);
}

/** How many product groups and meters are in use, of all that can be listed. */
export function statementCounts(statement: Statement) {
  const used = shownFamilies(statement, false);
  const all = shownFamilies(statement, true);
  const meters = (rows: ShownFamily[]) =>
    rows.reduce((count, row) => count + row.meters.length, 0);
  return {
    usedFamilies: used.length,
    allFamilies: all.length,
    usedMeters: meters(used),
    allMeters: meters(all),
  };
}

export interface InvoiceLine {
  line_type?: string;
  dimension?: string | null;
  amount?: number | string;
}

export interface InvoiceFamily<Line extends InvoiceLine> {
  family: StatementFamily;
  lines: Line[];
  subtotal: number;
}

// The meters of the plans from before the current catalog.
const OLDER_PLAN_METERS = new Set([
  "storage",
  "ai_credits",
  "gateway_requests",
  "gateway_cache_hits",
  "text_sim_tokens",
  "voice_sim_minutes",
  "sandbox_minutes",
  "tracing_events",
]);

/**
 * The usage lines of an invoice in their families, and the other lines (plan,
 * add-ons, credits, tax) as they are. `null` when there is nothing to group: an
 * invoice of an older plan, or lines that do not name a known meter, such as
 * the payment provider's own.
 */
export function groupInvoiceLines<Line extends InvoiceLine>(
  lines: Line[] | null | undefined,
): { families: InvoiceFamily<Line>[]; other: Line[] } | null {
  const all = Array.isArray(lines) ? lines : [];
  const isUsage = (line: Line) =>
    Boolean(line?.dimension) &&
    (line.line_type === undefined || line.line_type === "usage");
  const onCurrentCatalog = all.some(
    (line) =>
      isUsage(line) &&
      FAMILY_BY_DIMENSION.has(String(line.dimension)) &&
      !OLDER_PLAN_METERS.has(String(line.dimension)),
  );
  if (!onCurrentCatalog) return null;
  const usage = all.filter(isUsage);
  const families = [...STATEMENT_FAMILIES, UNRECOGNIZED_FAMILY]
    .map((family) => {
      const own = usage.filter(
        (line) => familyForDimension(line.dimension).key === family.key,
      );
      return {
        family,
        lines: own,
        subtotal: own.reduce((sum, line) => sum + amount(line.amount), 0),
      };
    })
    .filter((group) => group.lines.length > 0);
  return { families, other: all.filter((line) => !isUsage(line)) };
}
