// How the Usage page names a unit. The price list sends singular keys such as
// "vcpu_hour"; the older meters already send readable plurals such as "events".
const UNIT_NAMES = {
  vcpu_hour: "vCPU hours",
  gib_hour: "GiB hours",
  gpu_hour: "GPU hours",
  cu_hour: "CU hours",
  gb_month: "GB-months",
  gb: "GB",
  usd: "USD",
  call: "calls",
  check: "checks",
  command: "commands",
  credit: "credits",
  event: "events",
  hit: "hits",
  minute: "minutes",
  request: "requests",
  run: "runs",
  token: "tokens",
  trace: "traces",
  unit: "units",
};

function getSingularName(name) {
  if (/^[A-Z]+$/.test(name)) return name;
  return name.endsWith("s") ? name.slice(0, -1) : name;
}

/** Readable name of a unit: singular for a count of 1, plural otherwise. */
export function formatUsageUnit(unit, count) {
  if (!unit) return "";
  const name = UNIT_NAMES[unit] || String(unit).replace(/_/g, " ");
  return count === 1 ? getSingularName(name) : name;
}

/**
 * The server writes the unit key into the tier text, after a number or in
 * brackets: "First 10 vcpu_hour (included)", "All usage (gb_month)".
 */
export function formatTierRange(range) {
  return String(range ?? "").replace(
    /(\d[\d,.]*\s+|\()([A-Za-z_]+)/g,
    (_, before, unit) =>
      `${before}${formatUsageUnit(unit, Number(before.replace(/,/g, "")))}`,
  );
}
