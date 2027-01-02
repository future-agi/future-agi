import { getApiErrorData } from "src/utils/apiError";

export const VALUE_REASON = { MISSING: "missing", REJECTED: "rejected" };
export const VALUE_KIND = { VALUE: "value", FILE: "file" };
export const REASON_TEXT = {
  [VALUE_REASON.REJECTED]: "Rejected by the provider",
  [VALUE_REASON.MISSING]: "Missing",
};

const names = (value) =>
  Array.isArray(value) ? value.map(String).filter(Boolean) : [];

const FAILED_CHECK_STATUSES = new Set(["failed"]);
const PREFLIGHT_VALUE_STATUSES = new Set(["failed", "warn"]);

const checkMissingNames = (checks, id, statuses) =>
  (Array.isArray(checks) ? checks : [])
    .filter((check) => check?.id === id && statuses.has(check?.status))
    .flatMap((check) => names(check.missing));

const failedCheckNames = (checks, id) =>
  checkMissingNames(checks, id, FAILED_CHECK_STATUSES);

export function valuesToUpdate(missing, rejected, fileNames = []) {
  const files = new Set(names(fileNames));
  const rows = new Map();
  names(missing).forEach((name) => rows.set(name, VALUE_REASON.MISSING));
  names(rejected).forEach((name) => rows.set(name, VALUE_REASON.REJECTED));
  return [...rows]
    .map(([name, reason]) => ({
      name,
      reason,
      kind: files.has(name) ? VALUE_KIND.FILE : VALUE_KIND.VALUE,
    }))
    .sort((a, b) => a.name.localeCompare(b.name));
}

export function valuesFromCreateError(error) {
  const body = getApiErrorData(error);
  if (body.error === "agent_preflight_failed") {
    const report = body.preflight_report || {};
    return valuesToUpdate(report.missing, report.rejected ?? report.invalid, [
      ...failedCheckNames(report.checks, "credential_files"),
      ...names(report.source_scan?.required_files),
    ]);
  }
  if (body.error === "credential_missing" && body.name) {
    return valuesToUpdate(
      [body.name],
      [],
      body.kind === "file" ? [body.name] : [],
    );
  }
  return [];
}

export function agentOfCreateError(error) {
  const body = getApiErrorData(error);
  return body.error === "agent_preflight_failed" && body.agent_definition_id
    ? String(body.agent_definition_id)
    : null;
}

export function valuesFromPreflight(result) {
  if (!result) return [];
  const fileNames = checkMissingNames(
    result.checks,
    "credential_files",
    PREFLIGHT_VALUE_STATUSES,
  );
  const missing = [
    ...checkMissingNames(
      result.checks,
      "credentials_present",
      PREFLIGHT_VALUE_STATUSES,
    ),
    ...fileNames,
  ];
  return valuesToUpdate(missing, result.rejected, [
    ...fileNames,
    ...names(result.credential_files),
  ]);
}

export function heldByAgent(result) {
  return failedCheckNames(result?.checks, "connected_agent_keys");
}

export function splitByOrigin(rows, sentNames, agentHeld = []) {
  const sent = new Set(names(sentNames).map((name) => name.toUpperCase()));
  const held = new Set(names(agentHeld).map((name) => name.toUpperCase()));
  const own = (row) =>
    row.reason === VALUE_REASON.REJECTED &&
    sent.has(row.name.toUpperCase()) &&
    !held.has(row.name.toUpperCase());
  return {
    formRows: rows.filter(own),
    agentRows: rows.filter((row) => !own(row)),
  };
}
