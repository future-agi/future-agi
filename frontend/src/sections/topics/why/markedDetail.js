// What a gateway or knowledge-base change says it was. Neither lane has a
// collector of its own, so its change is a marker, sent from CI or added with
// "Mark a change", and the server keeps what the marker named as the change's
// `diff`: a gateway's routing rule and the share of runs it routes
// (`{ rule, routed_share }`), or a knowledge-base document and how often
// replies found it before and after (`{ doc, found_before, found_after }`).
// Shares are fractions from 0 to 1.

const isText = (value) => typeof value === "string" && value.trim() !== "";
const isShare = (value) =>
  typeof value === "number" &&
  Number.isFinite(value) &&
  value >= 0 &&
  value <= 1;
const shareOf = (value) => (isShare(value) ? value : null);

/**
 * A gateway change's `{ kind: "gateway", rule, share }`, or a knowledge-base
 * change's `{ kind: "kb", doc, before, after }`, from its `diff`; a value the
 * change did not name is null. Null for any other change, or one that named
 * none of them.
 */
export function laneDetail(event) {
  const diff = event?.diff;
  if (!diff || typeof diff !== "object" || Array.isArray(diff)) return null;
  if (event.kind === "gateway") {
    const rule = isText(diff.rule) ? diff.rule.trim() : null;
    const share = shareOf(diff.routed_share);
    if (!rule && share === null) return null;
    return { kind: "gateway", rule, share };
  }
  if (event.kind === "kb") {
    const doc = isText(diff.doc) ? diff.doc.trim() : null;
    const before = shareOf(diff.found_before);
    const after = shareOf(diff.found_after);
    if (!doc && before === null && after === null) return null;
    return { kind: "kb", doc, before, after };
  }
  return null;
}

/** A share as a whole percent, "46%"; "–" for one not known. */
export const shareText = (share) =>
  isShare(share) ? `${Math.round(share * 100)}%` : "–";
