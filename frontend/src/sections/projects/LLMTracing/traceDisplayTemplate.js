const BLOCKED_PATH_SEGMENTS = new Set(["__proto__", "prototype", "constructor"]);

export const DISPLAY_TEMPLATE_MODES = ["template", "structured", "raw"];
export const MAX_DISPLAY_TEMPLATE_LENGTH = 4000;
export const MAX_DISPLAY_TEMPLATE_FIELDS = 20;
export const MAX_DISPLAY_TEMPLATE_FIELD_LENGTH = 120;
export const MAX_DISPLAY_TEMPLATE_MATCH_LENGTH = 200;

export const DEFAULT_DISPLAY_TEMPLATE = Object.freeze({
  enabled: false,
  mode: "template",
  template: "{{name}} — {{input}} -> {{output}}",
  fields: ["name", "status", "input", "output", "latency"],
  match_field: "",
  match_value: "",
  fallback_mode: "raw",
});

function hasUnbalancedPlaceholders(template) {
  let idx = 0;
  while (idx < template.length) {
    const openPos = template.indexOf("{{", idx);
    const closePos = template.indexOf("}}", idx);
    if (closePos !== -1 && (openPos === -1 || closePos < openPos)) {
      return "Template has an unmatched closing '}}'.";
    }
    if (openPos === -1) break;
    const endPos = template.indexOf("}}", openPos + 2);
    if (endPos === -1) {
      return "Template has an unclosed '{{' placeholder.";
    }
    const inner = template.slice(openPos + 2, endPos);
    if (inner.includes("{{") || !inner.trim()) {
      return "Template contains an invalid placeholder.";
    }
    idx = endPos + 2;
  }
  return null;
}

export function validateDisplayTemplate(raw) {
  if (raw == null) return { valid: true, error: null };
  if (typeof raw !== "object" || Array.isArray(raw)) {
    return { valid: false, error: "Display template must be an object." };
  }
  if (raw.enabled !== undefined && typeof raw.enabled !== "boolean") {
    return { valid: false, error: "enabled must be a boolean." };
  }
  const mode = raw.mode ?? "template";
  if (typeof mode !== "string" || !DISPLAY_TEMPLATE_MODES.includes(mode)) {
    return {
      valid: false,
      error: `Mode must be one of: ${DISPLAY_TEMPLATE_MODES.join(", ")}.`,
    };
  }
  const fallbackMode = raw.fallback_mode ?? "raw";
  if (fallbackMode !== "raw") {
    return { valid: false, error: "fallback_mode must be 'raw'." };
  }
  const template = raw.template ?? "";
  if (typeof template !== "string") {
    return { valid: false, error: "Template must be a string." };
  }
  if (template.includes("\0")) {
    return { valid: false, error: "Template must not contain NUL bytes." };
  }
  if (template.length > MAX_DISPLAY_TEMPLATE_LENGTH) {
    return {
      valid: false,
      error: `Template cannot exceed ${MAX_DISPLAY_TEMPLATE_LENGTH} characters.`,
    };
  }
  if (raw.enabled !== false && mode === "template") {
    if (!template.trim()) {
      return { valid: false, error: "Enter a display template or switch mode." };
    }
    const balanceError = hasUnbalancedPlaceholders(template);
    if (balanceError) return { valid: false, error: balanceError };
  }
  if (raw.fields !== undefined && raw.fields !== null) {
    if (!Array.isArray(raw.fields)) {
      return { valid: false, error: "Fields must be a list." };
    }
    if (raw.fields.length > MAX_DISPLAY_TEMPLATE_FIELDS) {
      return {
        valid: false,
        error: `Fields cannot exceed ${MAX_DISPLAY_TEMPLATE_FIELDS} entries.`,
      };
    }
    for (const item of raw.fields) {
      if (
        typeof item !== "string" ||
        !item.trim() ||
        item.includes("\0") ||
        item.trim().length > MAX_DISPLAY_TEMPLATE_FIELD_LENGTH
      ) {
        return { valid: false, error: "Each field path must be a non-empty string." };
      }
    }
  }
  if (raw.enabled !== false && mode === "structured") {
    const fields = Array.isArray(raw.fields)
      ? raw.fields.filter((f) => typeof f === "string" && f.trim())
      : [];
    if (fields.length === 0) {
      return { valid: false, error: "Specify at least one field for structured mode." };
    }
  }
  for (const key of ["match_field", "match_value"]) {
    const val = raw[key];
    if (val != null) {
      if (
        typeof val !== "string" ||
        val.includes("\0") ||
        val.trim().length > MAX_DISPLAY_TEMPLATE_MATCH_LENGTH
      ) {
        return { valid: false, error: `${key} must be a valid string.` };
      }
    }
  }
  return { valid: true, error: null };
}

export function normalizeDisplayTemplate(raw) {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const fields = Array.isArray(raw.fields)
    ? raw.fields
        .filter((f) => typeof f === "string" && f.trim())
        .map((f) => f.trim())
    : [];
  return {
    enabled: Boolean(raw.enabled),
    mode:
      typeof raw.mode === "string" && DISPLAY_TEMPLATE_MODES.includes(raw.mode)
        ? raw.mode
        : "template",
    template: typeof raw.template === "string" ? raw.template : "",
    fields,
    match_field: typeof raw.match_field === "string" ? raw.match_field.trim() : "",
    match_value: typeof raw.match_value === "string" ? raw.match_value.trim() : "",
    fallback_mode: "raw",
  };
}

export function displayTemplatesEqual(a, b) {
  const normA = normalizeDisplayTemplate(a);
  const normB = normalizeDisplayTemplate(b);
  if (!normA && !normB) return true;
  if (!normA || !normB) {
    const active = normA || normB;
    return !active.enabled;
  }
  return JSON.stringify(normA) === JSON.stringify(normB);
}

function getNestedValue(source, path) {
  if (!source || typeof source !== "object" || !path) return undefined;
  // Direct key check first (supports flat dot-keys like "llm.model_name" or "input.value").
  if (Object.prototype.hasOwnProperty.call(source, path) && source[path] !== undefined) {
    return source[path];
  }
  const segments = String(path).split(".");
  let current = source;
  for (const seg of segments) {
    if (!seg || BLOCKED_PATH_SEGMENTS.has(seg)) return undefined;
    if (current == null || typeof current !== "object") return undefined;
    if (!Object.prototype.hasOwnProperty.call(current, seg)) return undefined;
    current = current[seg];
  }
  return current;
}

export function formatFieldValue(value, maxLength = 300) {
  if (value === null || value === undefined) return "";
  let text = "";
  if (typeof value === "string") {
    text = value;
  } else if (typeof value === "number" || typeof value === "boolean") {
    text = String(value);
  } else {
    try {
      text = JSON.stringify(value);
    } catch {
      text = String(value);
    }
  }
  if (text.length > maxLength) {
    return `${text.slice(0, maxLength - 1)}…`;
  }
  return text;
}

function firstPresent(...values) {
  for (const v of values) {
    if (v !== undefined && v !== null && v !== "") return v;
  }
  return undefined;
}

export function extractTraceFields(traceData) {
  if (!traceData || typeof traceData !== "object") return {};

  const rootSpan =
    traceData.span ||
    traceData.observation_span ||
    (Array.isArray(traceData.observation_spans)
      ? traceData.observation_spans[0]?.observation_span || traceData.observation_spans[0]
      : null) ||
    null;
  const traceObj =
    traceData.trace && typeof traceData.trace === "object" ? traceData.trace : {};
  const summary =
    traceData.summary && typeof traceData.summary === "object"
      ? traceData.summary
      : {};
  const rootAttrs =
    rootSpan?.attributes && typeof rootSpan.attributes === "object"
      ? rootSpan.attributes
      : null;
  const rootSpanAttrs =
    rootSpan?.span_attributes && typeof rootSpan.span_attributes === "object"
      ? rootSpan.span_attributes
      : null;
  const spanAttrs =
    rootAttrs && Object.keys(rootAttrs).length > 0
      ? rootAttrs
      : rootSpanAttrs || rootAttrs;
  const attributes =
    spanAttrs ||
    (traceData.attributes && typeof traceData.attributes === "object"
      ? traceData.attributes
      : null) ||
    (traceData.span_attributes && typeof traceData.span_attributes === "object"
      ? traceData.span_attributes
      : {});
  const metadata =
    (rootSpan?.metadata && typeof rootSpan.metadata === "object"
      ? rootSpan.metadata
      : null) ||
    (traceData.metadata && typeof traceData.metadata === "object"
      ? traceData.metadata
      : {}) ||
    {};

  const input = firstPresent(
    traceData.input,
    traceData.input_value,
    traceData["input.value"],
    rootSpan?.input,
    rootSpan?.input_value,
    attributes["input.value"],
    attributes["raw.input"],
    traceObj.input,
  );
  const output = firstPresent(
    traceData.output,
    traceData.output_value,
    traceData["output.value"],
    rootSpan?.output,
    rootSpan?.output_value,
    attributes["output.value"],
    attributes["raw.output"],
    traceObj.output,
  );
  const name = firstPresent(
    traceData.name,
    traceData.trace_name,
    traceData.span_name,
    rootSpan?.name,
    traceObj.name,
  );
  const status = firstPresent(
    traceData.status,
    traceData.status_code,
    rootSpan?.status_code,
    rootSpan?.status,
    summary.status,
    traceObj.status,
  );
  const model = firstPresent(
    traceData.model,
    traceData.model_name,
    attributes["llm.model_name"],
    attributes["gen_ai.request.model"],
    rootSpan?.model,
  );
  const latency = firstPresent(
    traceData.latency,
    traceData.duration,
    traceData.latency_ms,
    summary.total_latency,
    summary.latency,
    summary.total_duration_ms,
    rootSpan?.latency,
    rootSpan?.latency_ms,
  );
  const totalTokens = firstPresent(
    traceData.total_tokens,
    traceData.tokens,
    summary.total_tokens,
    attributes["llm.token_count.total"],
  );
  const totalCost = firstPresent(
    traceData.total_cost,
    traceData.cost,
    summary.total_cost,
    attributes["cost.total"],
  );
  const traceId = firstPresent(
    traceData.trace_id,
    traceData.traceId,
    traceObj.trace_id,
    traceObj.id,
    rootSpan?.trace_id,
  );

  return {
    ...traceObj,
    ...summary,
    ...(rootSpan && typeof rootSpan === "object" ? rootSpan : {}),
    ...traceData,
    attributes,
    metadata,
    trace_id: traceId,
    name,
    status,
    model,
    input,
    output,
    latency,
    total_tokens: totalTokens,
    tokens: totalTokens,
    total_cost: totalCost,
    cost: totalCost,
    span_kind: firstPresent(
      traceData.span_kind,
      rootSpan?.span_kind,
      attributes["fi.span.kind"],
      attributes["gen_ai.span.kind"],
      attributes["openinference.span.kind"],
    ),
    user_id: firstPresent(traceData.user_id, attributes["user.id"], metadata.user_id),
    session_id: firstPresent(traceData.session_id, attributes["session.id"], metadata.session_id),
    tags: firstPresent(traceData.tags, traceObj.tags),
  };
}

export function resolveTraceField(fieldsMap, path) {
  const cleanPath = String(path || "").trim();
  if (!cleanPath) return undefined;
  const direct = getNestedValue(fieldsMap, cleanPath);
  if (direct !== undefined) return direct;
  const fromAttrs = getNestedValue(fieldsMap.attributes, cleanPath);
  if (fromAttrs !== undefined) return fromAttrs;
  const fromMeta = getNestedValue(fieldsMap.metadata, cleanPath);
  if (fromMeta !== undefined) return fromMeta;
  return undefined;
}

export function formatRawTraceFallback(traceData) {
  try {
    const fields = extractTraceFields(traceData);
    const parts = [];
    if (fields.name) parts.push(formatFieldValue(fields.name, 80));
    if (fields.trace_id) parts.push(`id:${formatFieldValue(fields.trace_id, 32)}`);
    if (fields.input) parts.push(`in: ${formatFieldValue(fields.input, 120)}`);
    if (fields.output) parts.push(`out: ${formatFieldValue(fields.output, 120)}`);
    if (parts.length > 0) return parts.join(" · ");
    if (traceData && typeof traceData === "object") {
      return formatFieldValue(traceData, 280);
    }
    return "Raw trace unavailable";
  } catch {
    return "Raw trace unavailable";
  }
}

export function matchesDisplayTemplate(traceData, rawConfig) {
  const matchField =
    typeof rawConfig?.match_field === "string" ? rawConfig.match_field.trim() : "";
  const matchValue =
    typeof rawConfig?.match_value === "string" ? rawConfig.match_value.trim() : "";
  if (!matchField || !matchValue) return true;

  const fields = extractTraceFields(traceData);
  const actual = resolveTraceField(fields, matchField);
  if (actual === undefined || actual === null) return false;
  const actualText = formatFieldValue(actual, 400).toLowerCase();
  return actualText.includes(matchValue.toLowerCase());
}

export function renderTraceWithTemplate(traceData, rawConfig) {
  const rawFallback = formatRawTraceFallback(traceData);

  try {
    if (!rawConfig || typeof rawConfig !== "object" || Array.isArray(rawConfig)) {
      return {
        rendered: rawFallback,
        items: [],
        matched: false,
        usedFallback: true,
        fallbackReason: "missing_template",
        rawFallback,
      };
    }

    if (rawConfig.enabled === false) {
      return {
        rendered: rawFallback,
        items: [],
        matched: false,
        usedFallback: true,
        fallbackReason: "disabled",
        rawFallback,
      };
    }

    const validation = validateDisplayTemplate(rawConfig);
    if (!validation.valid) {
      return {
        rendered: rawFallback,
        items: [],
        matched: false,
        usedFallback: true,
        fallbackReason: validation.error || "invalid_template",
        rawFallback,
      };
    }

    const config = normalizeDisplayTemplate(rawConfig);
    if (!config) {
      return {
        rendered: rawFallback,
        items: [],
        matched: false,
        usedFallback: true,
        fallbackReason: "missing_template",
        rawFallback,
      };
    }

    if (!matchesDisplayTemplate(traceData, config)) {
      return {
        rendered: rawFallback,
        items: [],
        matched: false,
        usedFallback: true,
        fallbackReason: "unmatched",
        rawFallback,
      };
    }

    if (config.mode === "raw") {
      return {
        rendered: rawFallback,
        items: [],
        matched: true,
        usedFallback: false,
        fallbackReason: null,
        rawFallback,
      };
    }

    const fieldsMap = extractTraceFields(traceData);

    if (config.mode === "structured") {
      const items = config.fields
        .map((fieldPath) => {
          const val = resolveTraceField(fieldsMap, fieldPath);
          const formatted = formatFieldValue(val, 240);
          return formatted ? { label: fieldPath, value: formatted } : null;
        })
        .filter(Boolean);

      if (items.length === 0) {
        return {
          rendered: rawFallback,
          items: [],
          matched: true,
          usedFallback: true,
          fallbackReason: "missing_fields",
          rawFallback,
        };
      }

      return {
        rendered: items.map((item) => `${item.label}: ${item.value}`).join(" · "),
        items,
        matched: true,
        usedFallback: false,
        fallbackReason: null,
        rawFallback,
      };
    }

    // Template interpolation mode
    let placeholderCount = 0;
    let resolvedCount = 0;
    const items = [];
    const rendered = config.template.replace(/\{\{([^}]+)\}\}/g, (_match, rawPath) => {
      placeholderCount += 1;
      const key = String(rawPath || "").trim();
      const val = resolveTraceField(fieldsMap, key);
      const formatted = formatFieldValue(val, 280);
      if (formatted) {
        resolvedCount += 1;
        items.push({ label: key, value: formatted });
      }
      return formatted;
    });

    if ((placeholderCount > 0 && resolvedCount === 0) || !rendered.trim()) {
      return {
        rendered: rawFallback,
        items: [],
        matched: true,
        usedFallback: true,
        fallbackReason: "missing_fields",
        rawFallback,
      };
    }

    return {
      rendered: rendered.trim(),
      items,
      matched: true,
      usedFallback: false,
      fallbackReason: null,
      rawFallback,
    };
  } catch {
    return {
      rendered: rawFallback,
      items: [],
      matched: false,
      usedFallback: true,
      fallbackReason: "render_error",
      rawFallback,
    };
  }
}
