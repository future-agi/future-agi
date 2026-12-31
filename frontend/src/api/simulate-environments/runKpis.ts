import { AGENT_TYPES } from "src/utils/agentTypes";
import { canonicalKeys, snakeCaseToTitleCase } from "src/utils/utils";

const LABEL_MAP: Record<string, string> = {
  total_calls: "Total Calls",
  connected_calls: "Connected",
  failed_calls: "Failed",
  avg_agent_latency: "Agent Latency",
  avg_bot_wpm: "Agent WPM",
  agent_talk_percentage: "Agent Talk Percentage",
  customer_talk_percentage: "Customer Talk Percentage",
  avg_stop_time_after_interruption: "Agent Stop Latency",
  avg_toxicity: "Average Toxicity",
  avg_score: "Avg CSAT Score",
  calls_connected_percentage: "Calls Connected(%)",
};

// The KPI API keeps a colliding evaluation as "<name>__<binding id>", plus
// trailing "_" when that key is also taken.
const EVAL_ALIAS_RE =
  /^(.+)__[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{7}([0-9a-f]{5})_*$/i;

export const getLabel = (key?: string | null): string => {
  const alias = typeof key === "string" ? key.match(EVAL_ALIAS_RE) : null;
  // Name the evaluation, not the binding ID; the ID's last characters tell
  // two evaluations with the same name apart.
  const label = alias
    ? `${snakeCaseToTitleCase(alias[1]).trim()} (...${alias[2].toLowerCase()})`
    : LABEL_MAP[key ?? ""] || snakeCaseToTitleCase(key);
  return label.replace(/\bai\b/gi, "AI");
};

// Agent-specific metric keys - consistent naming structure
const AGENT_METRICS = {
  VOICE: [
    "avg_score",
    "avg_agent_latency",
    "avg_bot_wpm",
    "avg_stop_time_after_interruption",
    "avg_turn_count",
    "agent_talk_percentage",
    "customer_talk_percentage",
  ],
  CHAT: [
    "avg_total_tokens",
    "avg_input_tokens",
    "avg_output_tokens",
    "avg_chat_latency_ms",
    "avg_turn_count",
    "avg_csat_score",
  ],
};

const DETAILS_KEYS = {
  VOICE: ["total_calls", "connected_calls", "calls_connected_percentage"],
  CHAT: ["total_calls", "connected_calls", "calls_connected_percentage"],
};

// Keys to exclude from processing
const IGNORED_KEYS = [
  "scenario_graphs",
  "calls_attempted",
  "failed_calls",
  // Left out of all three buckets, next to its sibling `failed_calls`. It has
  // no label, icon or filter mapping, so routing it into `callDetails` would
  // paint an iconless card on the product's run-detail page that looks
  // clickable and filters nothing; letting it fall through to `evalMetrics`
  // would paint a phantom eval. The simulate harness reads
  // `kpis.completed_calls` directly and never comes through here.
  "completed_calls",
  // Debug failures' counts and flag, read by useFixMyAgentBlocked; no card shows them.
  "debug_failures_connected_calls",
  "failing_calls",
  "has_debug_failures_analysis",
  // Read by the run header's "Scenarios:" count; no card shows it.
  "scenario_count",
  // Read by the run header's "Run Start:"; no card shows it.
  "started_at",
  "avg_response",
  "avg_user_interruption_count",
  "avg_ai_interruption_rate",
  "avg_user_wpm",
  "avg_talk_ratio",
  "avg_user_interruption_rate",
  "avg_ai_interruption_count",
  "agent_type",
  "total_duration",
  "is_inbound",
  "skipped_dataset_row_count",
];

function calculatePercentage(
  value: number,
  obj: Record<string, unknown>,
): number {
  const total = Object.entries(obj)
    .filter(([k]) => k !== "choices")
    .reduce<number>((sum, [, v]) => sum + (typeof v === "number" ? v : 0), 0);

  return total === 0 ? 0 : Math.round((value / total) * 100);
}

type KpiValues = Record<string, unknown>;

interface DeterministicEval {
  id: string;
  title: string;
  data: { name: string; value: number }[];
}

interface ChoiceCounts extends Record<string, unknown> {
  choices?: string[];
}

const isChoiceCounts = (value: unknown): value is ChoiceCounts =>
  value !== null && typeof value === "object";

export const extractKpis = (
  data?: KpiValues | null,
  agentType?: string | null,
) => {
  const values: KpiValues = data || {};
  const systemMetrics: KpiValues = {};
  const evalMetrics: KpiValues = {};
  const callDetails: KpiValues = {};
  const deterministicEvals: DeterministicEval[] = [];

  const isVoice = agentType === AGENT_TYPES.VOICE;

  const relevantMetrics = isVoice ? AGENT_METRICS.VOICE : AGENT_METRICS.CHAT;
  // Ignore keys conditionally based on agentType
  const newIgnored = isVoice
    ? [...IGNORED_KEYS, ...AGENT_METRICS.CHAT, ...DETAILS_KEYS.CHAT]
    : [...IGNORED_KEYS, ...AGENT_METRICS.VOICE, ...DETAILS_KEYS.VOICE];
  const detailsKeys = isVoice ? DETAILS_KEYS.VOICE : DETAILS_KEYS.CHAT;

  // Process data keys. Iterate canonical snake_case keys only so legacy
  // objects carrying both snake_case and camelCase keys do not double-count
  // metrics or slip alias keys past the snake_case filter lists.
  canonicalKeys(values).forEach((key) => {
    const entry = values[key];
    // Categorize by key type
    if (relevantMetrics.includes(key)) {
      systemMetrics[key] = entry;
    } else if (detailsKeys.includes(key)) {
      callDetails[key] = entry;
    } else if (newIgnored.includes(key)) {
      return;
    } else if (!isChoiceCounts(entry)) {
      evalMetrics[key] = entry;
    } else {
      deterministicEvals.push({
        id: key,
        title: getLabel(key),
        data: (entry.choices || []).flatMap((choice) => {
          const value = entry[choice] ?? 0;
          return value === 0
            ? []
            : [
                {
                  name: choice,
                  value: calculatePercentage(Number(value), entry),
                },
              ];
        }),
      });
    }
  });

  if (
    systemMetrics.agent_talk_percentage !== undefined &&
    systemMetrics.customer_talk_percentage !== undefined
  ) {
    systemMetrics["talk_ratio"] =
      `${Math.round(Number(systemMetrics.agent_talk_percentage))}/${Math.round(Number(systemMetrics.customer_talk_percentage))}`;
    delete systemMetrics.agent_talk_percentage;
    delete systemMetrics.customer_talk_percentage;
  }

  return {
    systemMetrics,
    evalMetrics,
    callDetails,
    deterministicEvals,
  };
};
