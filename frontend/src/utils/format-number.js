import { formatExactMoney } from "src/sections/common/format/money";
import numeral from "numeral";

// ----------------------------------------------------------------------

export function fNumber(number) {
  return numeral(number).format();
}
export function fCurrency(number) {
  // Retain the legacy optional argument; it no longer caps monetary precision.
  return formatExactMoney(number, {
    grouping: true,
    minimumFractionDigits: 0,
    missing: number == null ? "" : "—",
  });
}

const USAGE_UNIT_LABELS = {
  "vcpu-hour": ["vCPU-hr", "vCPU-hr"],
  vcpu_hour: ["vCPU-hr", "vCPU-hr"],
  "vcpu-hours": ["vCPU-hr", "vCPU-hr"],
  "vcpu_hours": ["vCPU-hr", "vCPU-hr"],
  "vcpu-hr": ["vCPU-hr", "vCPU-hr"],
  "gib-hour": ["GiB-hr", "GiB-hr"],
  gib_hour: ["GiB-hr", "GiB-hr"],
  "gib-hours": ["GiB-hr", "GiB-hr"],
  "gib_hours": ["GiB-hr", "GiB-hr"],
  "gib-hr": ["GiB-hr", "GiB-hr"],
  gpu_hour: ["GPU-hr", "GPU-hr"],
  cu_hour: ["CU-hr", "CU-hr"],
  "gb-month": ["GB-month", "GB-months"],
  "gb-months": ["GB-month", "GB-months"],
  "gb_month": ["GB-month", "GB-months"],
  "gb_months": ["GB-month", "GB-months"],
  gb: ["GB", "GB"],
  mb: ["MB", "MB"],
  kb: ["KB", "KB"],
  usd: ["USD", "USD"],
  call: ["call", "calls"],
  calls: ["call", "calls"],
  run: ["run", "runs"],
  runs: ["run", "runs"],
  event: ["event", "events"],
  events: ["event", "events"],
  request: ["request", "requests"],
  requests: ["request", "requests"],
  hit: ["hit", "hits"],
  hits: ["hit", "hits"],
  token: ["token", "tokens"],
  tokens: ["token", "tokens"],
  minute: ["minute", "minutes"],
  minutes: ["minute", "minutes"],
  check: ["check", "checks"],
  checks: ["check", "checks"],
  trace: ["trace", "traces"],
  traces: ["trace", "traces"],
  command: ["command", "commands"],
  commands: ["command", "commands"],
  credit: ["credit", "credits"],
  credits: ["credit", "credits"],
  unit: ["unit", "units"],
  units: ["unit", "units"],
};

export function formatUsageUnit(unit, count = 0) {
  if (!unit) return "";
  const trimmed = String(unit).trim();
  const normalized = trimmed.toLowerCase();
  const entry = USAGE_UNIT_LABELS[normalized];
  const isSingular = Math.abs(Number(count)) === 1;
  if (entry) {
    return isSingular ? entry[0] : entry[1];
  }
  return trimmed;
}

export function fUsage(value, unit) {
  const numericValue = Number(value);
  if (value == null || !Number.isFinite(numericValue) || numericValue === 0) {
    const zeroUnit = formatUsageUnit(unit, 0);
    return zeroUnit ? `0 ${zeroUnit}` : "0";
  }
  const label = formatUsageUnit(unit, numericValue);
  const suffix = label ? ` ${label}` : "";
  if (numericValue >= 1e9) return `${(numericValue / 1e9).toFixed(1)}B${suffix}`;
  if (numericValue >= 1e6) return `${(numericValue / 1e6).toFixed(1)}M${suffix}`;
  if (numericValue >= 1e3) return `${(numericValue / 1e3).toFixed(1)}K${suffix}`;
  if (Number.isInteger(numericValue))
    return `${numericValue.toLocaleString()}${suffix}`;
  if (Math.abs(numericValue) < 1) {
    const order = Math.floor(Math.log10(Math.abs(numericValue)));
    const decimals = Math.min(6, Math.max(2, -order + 1));
    return `${Number(numericValue.toFixed(decimals))}${suffix}`;
  }
  return `${numericValue.toFixed(1)}${suffix}`;
}

export function fPercent(number) {
  const format = number ? numeral(Number(number) / 100).format("0.0%") : "";

  return result(format, ".0");
}

export function fShortenNumber(number) {
  const format = number ? numeral(number).format("0.00a") : "";

  return result(format, ".00");
}

export function fData(number) {
  const format = number ? numeral(number).format("0.0 b") : "";

  return result(format, ".0");
}

function result(format, key = ".00") {
  const isInteger = format.includes(key);

  return isInteger ? format.replace(key, "") : format;
}
