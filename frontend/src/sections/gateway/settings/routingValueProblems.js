// Match the numeric controls and the API's changed-value validation. An old
// invalid value can be retained during another repair; new values must be usable.
const integer = (value, min, max = 2147483647) =>
  typeof value === "number" &&
  Number.isInteger(value) &&
  value >= min &&
  value <= max;
const duration = (value) => {
  if (value === "0") return true;
  if (typeof value !== "string") return false;
  const parts = [
    ...value.matchAll(/(\d+(?:\.\d*)?|\.\d+)(ns|us|µs|μs|ms|s|m|h)/g),
  ];
  const units = {
    ns: 1,
    us: 1e3,
    µs: 1e3,
    μs: 1e3,
    ms: 1e6,
    s: 1e9,
    m: 6e10,
    h: 36e11,
  };
  const ns = parts.reduce(
    (sum, part) => sum + Number(part[1]) * units[part[2]],
    0,
  );
  return (
    parts.length > 0 &&
    parts.map((part) => part[0]).join("") === value &&
    Number.isFinite(ns) &&
    ns < 2 ** 63
  );
};
export const validErrorStatus = (value) =>
  String(value).trim() !== "" && integer(Number(value), 400, 599);
export const ERROR_STATUS_HINT = "Use error status codes from 400 to 599.";

const fields = {
  retry: {
    max_retries: [
      "maxRetries",
      (v) => integer(v, 1, 10),
      "Enter max retries from 1 to 10, as a whole number.",
    ],
    initial_delay: [
      "initialDelay",
      duration,
      "Enter a non-negative initial delay such as 500ms or 1s.",
    ],
    max_delay: [
      "maxDelay",
      duration,
      "Enter a non-negative max delay such as 30s or 1m.",
    ],
    multiplier: [
      "multiplier",
      (v) => typeof v === "number" && Number.isFinite(v) && v >= 1,
      "Enter a backoff multiplier of at least 1.",
    ],
  },
  circuit_breaker: {
    failure_threshold: [
      "failureThreshold",
      (v) => integer(v, 1),
      "Enter a positive whole number for the failure threshold.",
    ],
    success_threshold: [
      "successThreshold",
      (v) => integer(v, 1),
      "Enter a positive whole number for the success threshold.",
    ],
    cooldown: [
      "cooldown",
      duration,
      "Enter a non-negative cooldown such as 30s or 1m.",
    ],
  },
  failover: {},
};

export function routingValueProblems(routing = {}, saved = {}) {
  const problems = {};
  Object.entries(fields).forEach(([section, rules]) => {
    const alias = section === "circuit_breaker" ? "circuitBreaker" : section;
    const current = routing?.[section] ?? routing?.[alias] ?? {};
    const before = saved?.[section] ?? saved?.[alias] ?? {};
    if (current.enabled === false) return;
    Object.entries({
      ...rules,
      on_status_codes: [
        "onStatusCodes",
        (v) => Array.isArray(v) && v.every((code) => integer(code, 400, 599)),
        ERROR_STATUS_HINT,
      ],
    }).forEach(([field, [older, valid, hint]]) => {
      const value = current[field] ?? current[older];
      const held =
        before.enabled === false ? undefined : before[field] ?? before[older];
      if (
        value != null &&
        JSON.stringify(value) !== JSON.stringify(held) &&
        !valid(value)
      )
        problems[`${section}.${field}`] = hint;
    });
  });
  return problems;
}
