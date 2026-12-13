// Step 24: where a verdict sentence's own link sits. A row reference is a
// part of its own (`{t: "row", rowRef: n}`) when the line builder gives
// one; otherwise the link text is found only as a word of its own, so the
// "3" inside a model name such as `llama-3.1-70b` is never the link. Pure.

const WORDISH = /[\p{L}\p{N}_.-]/u;

/**
 * The index of `linkText` in `text` where it stands alone (no letter,
 * digit, `_`, `.` or `-` touching it on either side); -1 when it never
 * does.
 * @param {string} text
 * @param {string} linkText
 */
export function standaloneIndex(text, linkText) {
  if (!text || !linkText) return -1;
  let at = text.indexOf(linkText);
  while (at >= 0) {
    const before = at > 0 ? text[at - 1] : "";
    const after = text[at + linkText.length] ?? "";
    // A sentence's full stop after the link still leaves it standing alone.
    const afterOk =
      !after ||
      !WORDISH.test(after) ||
      (after === "." && !WORDISH.test(text[at + linkText.length + 1] ?? ""));
    if ((!before || !WORDISH.test(before)) && afterOk) return at;
    at = text.indexOf(linkText, at + 1);
  }
  return -1;
}

/**
 * The sentence split around its link: `{before, link, after}`, read from
 * the verdict's row part when it has one, else from the first standalone
 * occurrence of `link.text`; null when the sentence has no place for it.
 * @param {{sentence?: string, parts?: object[]}} verdict
 * @param {{text: string}|null} link
 */
export function sentenceLinkSplit(verdict, link) {
  if (!link?.text) return null;
  const parts = Array.isArray(verdict?.parts) ? verdict.parts : null;
  const rowAt = parts
    ? parts.findIndex((p) => p?.t === "row" && p.text === link.text)
    : -1;
  if (rowAt >= 0)
    return {
      before: parts
        .slice(0, rowAt)
        .map((p) => p?.text ?? "")
        .join(""),
      link: link.text,
      after: parts
        .slice(rowAt + 1)
        .map((p) => p?.text ?? "")
        .join(""),
    };
  const text = verdict?.sentence ?? "";
  const at = standaloneIndex(text, link.text);
  if (at < 0) return null;
  return {
    before: text.slice(0, at),
    link: link.text,
    after: text.slice(at + link.text.length),
  };
}
