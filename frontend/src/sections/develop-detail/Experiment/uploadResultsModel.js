// Pure parser, validator and request builders for Upload results runs
// (POST /model-hub/experiment-runs/ and /model-hub/experiment-runs/{id}/results/).

export const UPLOAD_BATCH_SIZE = 100;
export const MAX_UPLOAD_ITEMS = 10000;

const UUID_RE =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const ALLOWED_STATUSES = new Set(["completed", "failed", "skipped"]);

const isPlainObject = (v) =>
  v !== null && typeof v === "object" && !Array.isArray(v);

const finiteNonNegative = (v) =>
  typeof v === "number" && Number.isFinite(v) && v >= 0;

function rowIdByNumber(rows, num) {
  if (!Array.isArray(rows) || !rows.length) return null;
  const byOrder = rows.find(
    (r) => Number.isFinite(r?.order) && r.order + 1 === num,
  );
  const hit = byOrder ?? rows[num - 1] ?? null;
  const id = hit?.row_id ?? hit?.example_id ?? hit?.id ?? null;
  return typeof id === "string" && UUID_RE.test(id) ? id : null;
}

function parseRawRecords(rawText) {
  const trimmed = String(rawText ?? "").trim();
  if (!trimmed) return { records: [], error: null };

  // JSON array or wrapper object ({ results: [...] } / { items: [...] }).
  if (trimmed.startsWith("[")) {
    try {
      const parsed = JSON.parse(trimmed);
      if (!Array.isArray(parsed))
        return { records: [], error: "Expected a JSON array of result objects." };
      return { records: parsed, error: null };
    } catch {
      return {
        records: [],
        error: "Invalid JSON. Provide one JSON object per line (JSONL) or a JSON array.",
      };
    }
  }

  // Single JSON object wrapper ({ results: [...] } or { items: [...] })
  // or a single JSONL line.
  const lines = trimmed
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean);

  if (lines.length === 1 || (trimmed.startsWith("{") && trimmed.endsWith("}"))) {
    try {
      const parsed = JSON.parse(trimmed);
      if (isPlainObject(parsed)) {
        if (Array.isArray(parsed.results))
          return { records: parsed.results, error: null };
        if (Array.isArray(parsed.items))
          return { records: parsed.items, error: null };
        return { records: [parsed], error: null };
      }
    } catch {
      // Fall through to line-by-line JSONL parsing when multi-line JSONL starts with `{` and ends with `}`.
    }
  }

  const records = [];
  for (let i = 0; i < lines.length; i += 1) {
    try {
      records.push(JSON.parse(lines[i]));
    } catch {
      return {
        records: [],
        error: `Line ${i + 1} is not valid JSON.`,
      };
    }
  }
  return { records, error: null };
}

/**
 * Parse and validate uploaded JSONL or JSON result records against the
 * bounded external-run contract.
 * @param {string} rawText
 * @param {{rows?: object[]}} [options]
 * @returns {{items: object[], rowCount: number, error: string|null}}
 */
export function parseUploadedResults(rawText, { rows = [] } = {}) {
  const { records, error } = parseRawRecords(rawText);
  if (error) return { items: [], rowCount: 0, error };
  if (!records.length) return { items: [], rowCount: 0, error: null };
  if (records.length > MAX_UPLOAD_ITEMS)
    return {
      items: [],
      rowCount: 0,
      error: `Upload at most ${MAX_UPLOAD_ITEMS.toLocaleString("en-US")} results per run.`,
    };

  const items = [];
  const seen = new Set();
  const exampleIds = new Set();

  for (let i = 0; i < records.length; i += 1) {
    const rec = records[i];
    const pos = i + 1;
    if (!isPlainObject(rec))
      return {
        items: [],
        rowCount: 0,
        error: `Row ${pos} must be a JSON object.`,
      };

    let exampleId = null;
    const directId = rec.example_id ?? rec.id;
    if (typeof directId === "string" && UUID_RE.test(directId.trim())) {
      exampleId = directId.trim();
    } else if (
      Number.isSafeInteger(rec.number) &&
      rec.number >= 1
    ) {
      exampleId = rowIdByNumber(rows, rec.number);
    }

    if (!exampleId)
      return {
        items: [],
        rowCount: 0,
        error: `Row ${pos} needs a valid UUID in example_id (or id), or a matching 1-based row number.`,
      };

    const rawTrial = rec.trial_number ?? rec.trial ?? 1;
    if (!Number.isSafeInteger(rawTrial) || rawTrial < 1)
      return {
        items: [],
        rowCount: 0,
        error: `Row ${pos} trial must be a positive integer.`,
      };

    const identityKey = `${exampleId}:${rawTrial}`;
    if (seen.has(identityKey))
      return {
        items: [],
        rowCount: 0,
        error: `Duplicate result for row ${exampleId} (trial ${rawTrial}).`,
      };
    seen.add(identityKey);
    exampleIds.add(exampleId);

    const hasError = rec.error !== undefined && rec.error !== null;
    const status =
      rec.status !== undefined && rec.status !== null
        ? String(rec.status)
        : hasError
          ? "failed"
          : "completed";

    if (!ALLOWED_STATUSES.has(status))
      return {
        items: [],
        rowCount: 0,
        error: `Row ${pos} has unsupported status "${status}".`,
      };
    if (status === "completed" && hasError)
      return {
        items: [],
        rowCount: 0,
        error: `Row ${pos} cannot be completed with a non-null error.`,
      };

    const latencyMs = rec.latency_ms ?? null;
    if (latencyMs !== null && !finiteNonNegative(latencyMs))
      return {
        items: [],
        rowCount: 0,
        error: `Row ${pos} latency_ms must be a non-negative number.`,
      };

    const cost = rec.cost ?? rec.cost_usd ?? null;
    if (cost !== null && !finiteNonNegative(cost))
      return {
        items: [],
        rowCount: 0,
        error: `Row ${pos} cost must be a non-negative number.`,
      };

    const traceId =
      rec.trace_id === undefined || rec.trace_id === null
        ? null
        : String(rec.trace_id);
    const rootSpanId =
      rec.root_span_id === undefined || rec.root_span_id === null
        ? null
        : String(rec.root_span_id);

    items.push({
      example_id: exampleId,
      trial_number: rawTrial,
      status,
      output: rec.output === undefined ? null : rec.output,
      error: hasError ? rec.error : null,
      trace_id: traceId,
      root_span_id: rootSpanId,
      latency_ms: latencyMs,
      token_usage: rec.token_usage === undefined ? null : rec.token_usage,
      cost,
    });
  }

  return { items, rowCount: exampleIds.size, error: null };
}

/**
 * Build the POST /model-hub/experiment-runs/ request body.
 */
export function buildExternalRunCreateBody({
  runId,
  datasetVersionId,
  experimentId = null,
  runName = "",
  evaluatorMetricIds = [],
  items = [],
}) {
  const name = String(runName ?? "").trim();
  const uniqueMetrics = [...new Set((evaluatorMetricIds ?? []).filter(Boolean))];
  return {
    run_id: runId,
    dataset_version_id: datasetVersionId,
    experiment_id: experimentId ?? null,
    expected_items: items.map(({ example_id, trial_number }) => ({
      example_id,
      trial_number,
    })),
    evaluator_metric_ids: uniqueMetrics,
    model_config: {
      source: "upload",
      ...(name ? { name } : {}),
    },
    metadata: name ? { name, run_name: name } : {},
  };
}

/**
 * Chunk parsed items into <=100-item POST /model-hub/experiment-runs/{id}/results/ batches.
 */
export function buildExternalRunResultBatches(
  runId,
  items,
  batchSize = UPLOAD_BATCH_SIZE,
) {
  const size = Math.max(1, Math.min(UPLOAD_BATCH_SIZE, Number(batchSize) || UPLOAD_BATCH_SIZE));
  const batches = [];
  for (let i = 0; i < items.length; i += size) {
    const chunk = items.slice(i, i + size).map((item) => ({
      example_id: item.example_id,
      trial_number: item.trial_number,
      receipt_key: `${runId}:${item.example_id}:${item.trial_number}`,
      status: item.status,
      output: item.output,
      error: item.error,
      trace_id: item.trace_id,
      root_span_id: item.root_span_id,
      latency_ms: item.latency_ms,
      token_usage: item.token_usage,
      cost: item.cost,
      score_refs: [],
    }));
    batches.push({ items: chunk });
  }
  return batches;
}
