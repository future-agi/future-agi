export interface TraceSummaryUsage {
  total_tokens?: number | null;
  totalTokens?: number | null;
  total_prompt_tokens?: number | null;
  totalPromptTokens?: number | null;
  total_completion_tokens?: number | null;
  totalCompletionTokens?: number | null;
  total_cost?: number | null;
  totalCost?: number | null;
}

export interface SpanUsageLike {
  id?: string | null;
  parent_span_id?: string | null;
  total_tokens?: number | null;
  prompt_tokens?: number | null;
  completion_tokens?: number | null;
  cost?: number | null;
}

export interface SpanTreeEntryLike {
  observation_span?: SpanUsageLike | null;
  observationSpan?: SpanUsageLike | null;
}

export interface ResolvedSpanUsage {
  totalTokens: number | null | undefined;
  promptTokens: number | null | undefined;
  completionTokens: number | null | undefined;
  cost: number | null | undefined;
}

function pickSummaryField(
  summary: TraceSummaryUsage,
  snakeKey: keyof TraceSummaryUsage,
  camelKey: keyof TraceSummaryUsage,
  fallback: number | null | undefined,
): number | null | undefined {
  if (Object.hasOwn(summary, snakeKey) && summary[snakeKey] !== undefined) {
    return summary[snakeKey];
  }
  if (Object.hasOwn(summary, camelKey) && summary[camelKey] !== undefined) {
    return summary[camelKey];
  }
  return fallback;
}

/**
 * Return the canonical root span ID (the first top-level entry with no parent).
 */
export function getSummaryRootSpanId(
  spans: ReadonlyArray<SpanTreeEntryLike> | null | undefined,
): string | null {
  if (!spans?.length) return null;
  const rootEntry = spans.find((entry) => {
    const span = entry?.observation_span || entry?.observationSpan;
    return Boolean(span && !span.parent_span_id);
  });
  const rootSpan = rootEntry?.observation_span || rootEntry?.observationSpan;
  return rootSpan?.id ?? null;
}

/**
 * Resolve token and cost metrics to display for a span.
 *
 * When the canonical root span is displayed and a backend trace summary is
 * present, use the rolled-up trace totals (matching the Observe traces table)
 * while preserving explicit `null` cost semantics for unknown-cost traces.
 * Child spans always display their own metrics.
 */
export function resolveSpanUsageMetrics(
  span: SpanUsageLike | null | undefined,
  {
    isRootSpan = false,
    traceSummary = null,
  }: {
    isRootSpan?: boolean;
    traceSummary?: TraceSummaryUsage | null;
  } = {},
): ResolvedSpanUsage {
  const ownTotal = span?.total_tokens;
  const ownPrompt = span?.prompt_tokens;
  const ownCompletion = span?.completion_tokens;
  const ownCost = span?.cost;

  if (!isRootSpan || !traceSummary) {
    return {
      totalTokens: ownTotal,
      promptTokens: ownPrompt,
      completionTokens: ownCompletion,
      cost: ownCost,
    };
  }

  return {
    totalTokens: pickSummaryField(
      traceSummary,
      "total_tokens",
      "totalTokens",
      ownTotal,
    ),
    promptTokens: pickSummaryField(
      traceSummary,
      "total_prompt_tokens",
      "totalPromptTokens",
      ownPrompt,
    ),
    completionTokens: pickSummaryField(
      traceSummary,
      "total_completion_tokens",
      "totalCompletionTokens",
      ownCompletion,
    ),
    cost: pickSummaryField(traceSummary, "total_cost", "totalCost", ownCost),
  };
}
