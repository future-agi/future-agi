// One evaluator port's payload, {output, reason, passed}.
const isObject = (v) => !!v && typeof v === "object" && !Array.isArray(v);

/** The evaluator result in `value` (object or JSON text), or null. */
export function evalResultOf(value) {
  let parsed = value;
  if (typeof value === "string") {
    try {
      parsed = JSON.parse(value);
    } catch {
      return null;
    }
  }
  if (!isObject(parsed) || !("passed" in parsed) || !("output" in parsed))
    return null;
  return parsed;
}
