// Requests sent while log storage is off leave no log. The gateway still counts
// them per minute, model, provider and key, so the tabs add them up; these
// lines say what cannot be known about them.

const COUNTED_BY = new Set(["model", "provider", "api_key_id"]);

const counted = (count, noun) =>
  `${count.toLocaleString()} ${noun}${count === 1 ? "" : "s"}`;

/** Where the requests without a log are, when a tab groups by something the counters do not hold. */
export function unstoredGroupNote({ count, noun, groupBy, groupName }) {
  const unstored = Number(count) || 0;
  if (unstored <= 0 || COUNTED_BY.has(groupBy)) return null;
  const one = unstored === 1;
  return `${counted(unstored, noun)} in this range ${one ? "has" : "have"} no stored log${
    groupName ? ` and ${one ? "is" : "are"} under “${groupName}”` : ""
  }.`;
}

/** What the Latency tab's percentiles are from, when some requests have no log. */
export function unstoredLatencyNote(summary) {
  const total = Number(summary?.total_requests) || 0;
  // An API that does not say how many are stored has only stored ones.
  const stored = Number(summary?.stored_requests ?? total);
  if (stored >= total) return null;
  if (stored === 0) {
    return `No log is stored for the ${counted(total, "request")} in this range, so only the average is known.`;
  }
  return `The percentiles are from the ${counted(
    stored,
    "request",
  )} with a stored log, the average is from all ${total.toLocaleString()}.`;
}

/** The same for the Models tab, whose only percentile is P95 latency. */
export function unstoredModelsNote(models = []) {
  const partial = models.some(
    (row) =>
      Number(row.stored_requests ?? row.request_count) <
      Number(row.request_count),
  );
  return partial ? "P95 latency is from requests with a stored log." : null;
}

/** What the link of a row in the Models tab opens in Logs. */
export function logsLinkTitle(stored, count) {
  return stored < count
    ? `Open the ${counted(stored, "request")} of this row with a stored log`
    : "Open all requests contributing to this row in Logs";
}
