export type NormalizedEvalResult =
  | { kind: "empty" }
  | { kind: "passfail"; label: string; pass: boolean | null }
  | { kind: "choices"; items: string[]; score: number | null }
  | { kind: "score"; score: number };

type EvalKind = "passfail" | "choices" | "score";

const asRecord = (value: unknown): Record<string, unknown> | null =>
  value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;

export const parsePythonReprIfNeeded = (value: unknown): unknown => {
  if (typeof value !== "string") return value;
  const isDict = value.startsWith("{") && value.endsWith("}");
  const isList = value.startsWith("[") && value.endsWith("]");
  if (!isDict && !isList) return value;
  try {
    return JSON.parse(value.replace(/'/g, '"'));
  } catch {
    return value;
  }
};

export const extractChoiceArray = (value: unknown): unknown[] | null => {
  const obj = asRecord(value);
  if (!obj) return null;
  if (Array.isArray(obj.choices)) return obj.choices;
  if (Array.isArray(obj.choice)) return obj.choice;
  return null;
};

// Display label for a choice-shaped value ({ choice } / { choices });
// joins arrays, returns null when the value isn't choice-shaped.
export const extractChoiceLabel = (value: unknown): string | null => {
  const obj = asRecord(value);
  if (!obj) return null;
  if (Array.isArray(obj.choices)) return obj.choices.join(", ");
  if (Array.isArray(obj.choice)) return obj.choice.join(", ");
  if (typeof obj.choices === "string") return obj.choices;
  if (typeof obj.choice === "string") return obj.choice;
  return null;
};

// Map an outputType string (with all its casing/spelling variants) to a canonical
// kind. Returns null when no type was given or it isn't recognized.
const canonicalKindFromOutputType = (outputType: unknown): EvalKind | null => {
  const t = String(outputType || "").toLowerCase();
  if (!t) return null;
  if (t === "pass/fail" || t === "pass_fail") return "passfail";
  if (t === "choices" || t === "choice") return "choices";
  if (t === "score" || t === "percentage" || t === "numeric") return "score";
  return null;
};

// Infer the kind from the value's shape alone, used when no outputType is known.
const inferKindFromValue = (v: unknown): EvalKind | null => {
  if (typeof v === "number") return "score";
  if (typeof v === "string") {
    const trimmed = v.trim();
    const lowered = trimmed.toLowerCase();
    if (
      lowered === "passed" ||
      lowered === "failed" ||
      lowered === "pass" ||
      lowered === "fail"
    ) {
      return "passfail";
    }
    // numeric-looking string → score
    if (trimmed !== "" && !Number.isNaN(parseFloat(trimmed))) return "score";
    // any other string is treated as a single choice label
    return "choices";
  }
  if (Array.isArray(v)) return "choices";
  const obj = asRecord(v);
  if (obj) {
    if (extractChoiceArray(obj) || extractChoiceLabel(obj)) return "choices";
    if (typeof obj.score === "number") return "score";
  }
  return null;
};

/**
 * outputType is optional; when omitted, the kind is inferred from the value shape
 */
export const normalizeEvalResult = (
  value: unknown,
  outputType?: string | null,
): NormalizedEvalResult => {
  const v = parsePythonReprIfNeeded(value);

  if (
    v === null ||
    v === undefined ||
    v === "" ||
    (Array.isArray(v) && v.length === 0)
  ) {
    return { kind: "empty" };
  }

  const obj = asRecord(v);
  let kind = canonicalKindFromOutputType(outputType) ?? inferKindFromValue(v);

  // If the value clearly carries choice information (e.g. {score, choice: "x"}
  // or {score, choices: [...]}), prefer rendering as choices even when the
  // declared output_type was "score". Backend evals with choice_scores
  // configured produce this hybrid shape while still reporting output: "score".
  if (obj && (extractChoiceArray(obj) || extractChoiceLabel(obj))) {
    kind = "choices";
  }

  if (kind === "passfail") {
    const items = Array.isArray(v) ? v : [v];
    const label = items.map((x) => String(x ?? "")).join(", ");
    const passed = !label.toLowerCase().includes("fail") && !!label;
    return { kind: "passfail", label, pass: passed };
  }

  if (kind === "choices") {
    let raw: unknown[];
    if (Array.isArray(v)) raw = v;
    else if (obj) {
      raw = extractChoiceArray(obj) ?? [extractChoiceLabel(obj) ?? ""];
    } else {
      raw = [v];
    }
    const items = raw
      .flatMap((x) => {
        if (!x || typeof x !== "object") return [x];
        const entry = asRecord(x);
        return (
          extractChoiceArray(x) ?? [
            extractChoiceLabel(x) ?? entry?.label ?? entry?.value ?? "",
          ]
        );
      })
      .map((x) => String(x ?? ""))
      .filter(Boolean);
    if (items.length === 0) return { kind: "empty" };
    return {
      kind: "choices",
      items,
      score: typeof obj?.score === "number" ? obj.score : null,
    };
  }

  if (kind === "score") {
    const num =
      typeof v === "number"
        ? v
        : typeof obj?.score === "number"
          ? obj.score
          : parseFloat(String(v));
    if (Number.isNaN(num)) return { kind: "empty" };
    return { kind: "score", score: num };
  }

  // Couldn't classify: fall back to a displayable label.
  if (typeof v === "string" || typeof v === "number") {
    return { kind: "passfail", label: String(v), pass: null };
  }
  return { kind: "empty" };
};
