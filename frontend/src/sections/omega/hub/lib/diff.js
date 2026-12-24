// The changed lines of a check report's `diff` step, file by file. The checker
// records them as `text: { [path]: unified text }` for each changed and added
// file (services/omega-hub-checker/src/diff.mjs). A file whose change is too
// long for the report has a sentence there instead of lines.

// Changed lines are numbered ("+12: ", "-3: "); a header or a sentence is not.
const CHANGED_LINE = /^[+-]\d+: /;

/**
 * `[{ path, lines }]` in path order. `lines` is null for a file the report
 * holds no changed lines for: one that is too long or not text. A report that
 * holds one text for every file gives one row with no path.
 */
export function changedFiles(diff) {
  const text = diff?.text;
  if (!text) return [];
  if (typeof text === "string") return [{ path: "", lines: text.split("\n") }];
  const names = new Set([
    ...(diff.files?.changed || []),
    ...(diff.files?.added || []),
    ...Object.keys(text),
  ]);
  return [...names]
    .sort((a, b) => a.localeCompare(b))
    .map((path) => {
      const lines = String(text[path] ?? "")
        .replace(/\n$/, "")
        .split("\n");
      return {
        path,
        lines: lines.some((line) => CHANGED_LINE.test(line)) ? lines : null,
      };
    });
}
