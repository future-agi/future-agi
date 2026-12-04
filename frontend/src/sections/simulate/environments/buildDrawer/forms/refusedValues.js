export const VALUE_REASON = { MISSING: "missing", REJECTED: "rejected" };
export const VALUE_KIND = { VALUE: "value", FILE: "file" };

const GOOGLE_FILE = /^GOOGLE_APPLICATION_CREDENTIALS(_JSON)?$/;

const names = (value) =>
  Array.isArray(value) ? value.map(String).filter(Boolean) : [];

const KEY_PROBE = (probe) => {
  const provider = String(probe?.provider || "");
  return !provider.endsWith("_target") && provider !== "livekit_routing";
};

const failedCheckNames = (checks, id) =>
  (Array.isArray(checks) ? checks : [])
    .filter((check) => check?.id === id && check?.status === "failed")
    .flatMap((check) => names(check.missing));

export function valuesToUpdate(missing, rejected, fileNames = []) {
  const files = new Set(names(fileNames));
  const rows = new Map();
  names(missing).forEach((name) => rows.set(name, VALUE_REASON.MISSING));
  names(rejected).forEach((name) => rows.set(name, VALUE_REASON.REJECTED));
  return [...rows]
    .map(([name, reason]) => ({
      name,
      reason,
      kind:
        files.has(name) || GOOGLE_FILE.test(name)
          ? VALUE_KIND.FILE
          : VALUE_KIND.VALUE,
    }))
    .sort((a, b) => a.name.localeCompare(b.name));
}

export function valuesFromCreateError(error) {
  const body = error?.response?.data || error;
  if (body?.error === "agent_preflight_failed") {
    const report = body.preflight_report || {};
    return valuesToUpdate(
      report.missing,
      report.rejected ?? report.invalid,
      failedCheckNames(report.checks, "credential_files"),
    );
  }
  if (body?.error === "credential_missing" && body.name) {
    return valuesToUpdate([body.name], []);
  }
  return [];
}

export function agentOfCreateError(error) {
  const body = error?.response?.data || error;
  return body?.error === "agent_preflight_failed" && body.agent_definition_id
    ? String(body.agent_definition_id)
    : null;
}

export function valuesFromPreflight(result) {
  if (!result || result.ready_to_submit) return [];
  const rejected = (result.credentials?.probe || [])
    .filter((probe) => probe.rejected && KEY_PROBE(probe))
    .flatMap((probe) => names(probe.aliases));
  const fileNames = failedCheckNames(result.checks, "credential_files");
  const missing = [
    ...failedCheckNames(result.checks, "credentials_present"),
    ...fileNames,
  ];
  return valuesToUpdate(missing, rejected, fileNames);
}

export function splitByOrigin(rows, sentNames) {
  const sent = new Set(names(sentNames).map((name) => name.toUpperCase()));
  const own = (row) =>
    row.reason === VALUE_REASON.REJECTED && sent.has(row.name.toUpperCase());
  return {
    formRows: rows.filter(own),
    agentRows: rows.filter((row) => !own(row)),
  };
}
