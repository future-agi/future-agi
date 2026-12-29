/**
 * Parse a fixed option set declared in a code-eval parameter description
 * (e.g. "PII types to detect. Options: email, phone, ssn") into a list of
 * options and the remaining helper copy.
 *
 * @param {string} description
 * @returns {{ options: string[], helper: string }}
 */
export function parseParamOptions(description) {
  const desc = String(description || "");
  const match = desc.match(/options?\s*:\s*(.+)$/is);
  if (!match) return { options: [], helper: desc.trim() };
  const options = match[1]
    .split(",")
    .map((o) => o.trim())
    .filter(Boolean);
  const helper = desc.slice(0, match.index).trim();
  return { options, helper };
}
