// A 409 from the Compare Summary read is FA declining on purpose. Its reason
// comes from the refusal envelope ({type: "refusal", kind, code, cause, next,
// docs?, retryable?}) when the server sent one, else from the legacy body.
// Mirrors parseRefusal (src/utils/refusal.js on fa/refusal); switch to it once that lands.
// The caller shows it on a 409 only. Cause and next pass the same showable
// checks as parseRefusal's (one line, at most 240 characters, no internal
// error or query text). A failing cause gives way to the legacy text, then to
// the fallback reason; a failing next reads as the code's fixed sentence.

import {
  INCOMPLETE_EVIDENCE_LINE,
  formatRunList,
  incompleteEvidenceRunIds,
  incompleteEvidenceRunNames,
  isIncompleteEvidenceCode,
} from "src/api/develop/analysisEvidence";
import { vetRefusalField } from "src/utils/refusal";
import { isShowableText } from "src/utils/safeMessage";

const text = (value) =>
  typeof value === "string" && value.trim() ? value.trim() : null;

function envelopeOf(error) {
  if (!error || typeof error !== "object") return null;
  return (
    [error.response?.data?.error, error.error].find(
      (item) => item && typeof item === "object" && item.type === "refusal",
    ) ?? null
  );
}

// "Run #2 has…" reads as "…yet: run #2 has…"; an acronym keeps its case.
function asClause(sentence) {
  const clause = /^[A-Z][a-z]/.test(sentence)
    ? sentence[0].toLowerCase() + sentence.slice(1)
    : sentence;
  return /[.!?]$/.test(clause) ? clause : `${clause}.`;
}

const FALLBACK_REASON =
  "the recorded results for these runs are incomplete or cannot be lined up.";

/**
 * {reason, next, retryable, incompleteRunIds} for the Summary refusal card.
 * Retry is offered only when the envelope says so: without it, a 409 is a
 * fixed property of the runs (incomplete evidence, no shared evaluator, mixed
 * datasets) and retrying cannot change it.
 */
export function readSummaryRefusal(error, { runs = [] } = {}) {
  const envelope = envelopeOf(error);
  if (!envelope && isIncompleteEvidenceCode(error)) {
    const names = incompleteEvidenceRunNames(error, runs);
    const incompleteRunIds =
      names.length > 0 ? incompleteEvidenceRunIds(error) : [];
    return {
      reason: INCOMPLETE_EVIDENCE_LINE,
      next:
        names.length > 0
          ? `Runs without complete evidence: ${formatRunList(names)}.`
          : null,
      retryable: false,
      incompleteRunIds,
    };
  }
  const legacy = [error?.detail, error?.result, error?.message]
    .map(text)
    .find(Boolean);
  // A cause that fails the checks gives way to the legacy text, then to the
  // fallback reason, which this card's lead line already frames.
  const cause = [text(envelope?.cause), legacy].find(
    (candidate) => candidate && isShowableText(candidate),
  );
  return {
    reason: `These runs can not be compared yet: ${
      cause ? asClause(cause) : FALLBACK_REASON
    }`,
    next: vetRefusalField(envelope?.next, envelope?.code, "next"),
    retryable: envelope?.retryable === true,
    incompleteRunIds: [],
  };
}
