// The analysis read's refusal for runs whose immutable evidence is
// incomplete (r5Q). Only this refusal is shown inline; any other 409 from
// the analysis read (for example runs with no evaluator in common), and the
// same words at any other status, keep their usual reporting.
export const INCOMPLETE_EVIDENCE_CODE = "incomplete_run_evidence";
const INCOMPLETE_EVIDENCE = /immutable run evidence is incomplete/i;
const UUID_RE =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

const statusOf = (error) => error?.statusCode ?? error?.response?.status;
const codeOf = (error) => error?.code ?? error?.response?.data?.code;
const detailsOf = (error) =>
  error?.details ?? error?.response?.data?.details ?? null;

const safeDisplay = (value) => {
  const text = typeof value === "string" ? value.trim() : "";
  return text && !UUID_RE.test(text) ? text : "";
};

const runDisplayName = (run) => {
  const name = safeDisplay(run?.name);
  const label = safeDisplay(run?.label);
  if (name && label && name !== label) return `${name} (${label})`;
  return name || label || "";
};

export const isIncompleteEvidenceCode = (error) =>
  statusOf(error) === 409 && codeOf(error) === INCOMPLETE_EVIDENCE_CODE;

export const isIncompleteAnalysisEvidence = (error) =>
  error?.statusCode === 409 &&
  INCOMPLETE_EVIDENCE.test(
    [error?.message, error?.result, error?.detail]
      .filter((x) => typeof x === "string")
      .join(" "),
  );

/** Run IDs reported by the server in incomplete_run_evidence details. */
export function incompleteEvidenceRunIds(error) {
  if (!isIncompleteEvidenceCode(error)) return [];
  const details = detailsOf(error);
  const fromDetails = Array.isArray(details?.incomplete_run_ids)
    ? details.incomplete_run_ids.filter(
        (id) => typeof id === "string" && id.trim(),
      )
    : [];
  return [...new Set(fromDetails)];
}

/** Human names of runs reported by the server to lack complete evidence (never raw IDs — A6). */
export function incompleteEvidenceRunNames(error, runs = []) {
  if (!isIncompleteEvidenceCode(error)) return [];
  const details = detailsOf(error);
  const fromServer = Array.isArray(details?.incomplete_runs)
    ? details.incomplete_runs.map(safeDisplay).filter(Boolean)
    : [];
  if (fromServer.length > 0) return [...new Set(fromServer)];
  const ids = incompleteEvidenceRunIds(error);
  if (!ids.length) return [];
  const byId = new Map((runs ?? []).map((run) => [run?.run_id, run]));
  return [
    ...new Set(ids.map((id) => runDisplayName(byId.get(id))).filter(Boolean)),
  ];
}

/** Format a list of run names in plain English. */
export function formatRunList(names) {
  if (names.length <= 1) return names[0] ?? "";
  if (typeof Intl?.ListFormat === "function") {
    return new Intl.ListFormat("en", {
      style: "long",
      type: "conjunction",
    }).format(names);
  }
  return `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}`;
}

/** The one sentence every surface shows for that refusal. */
export const INCOMPLETE_EVIDENCE_LINE =
  "Analysis isn't available for these runs: their recorded evidence is incomplete.";
