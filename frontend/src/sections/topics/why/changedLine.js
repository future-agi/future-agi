// Which line of a prompt diff a failing reply follows, for the example's
// "Changed line" link. The diff is drawn elsewhere on the page (PromptDiff),
// each line a node with `data-op` "add", "del" or "same".
//
// A line the page marks hot (`data-hot="true"`) wins. Otherwise the added
// lines are the candidates (the removed ones when nothing was added): one
// alone is the line; of several, the one sharing the most words with the
// failing reply, where words are compared by their first STEM letters so
// "refunded" meets "refund", and common words do not count. With no line
// clearly ahead (no shared word, or a tie) the whole diff is the answer, so
// the reader is not pointed at the wrong line.

const STEM = 5;
const MIN_WORD = 3;
const COMMON_WORDS = `
  the and for with your you its are was were has have had not but this
  that these those then than once when what which who how why all any
  can could should would will just also from into onto out off our ours
  their them they there here been being does did done yes please now
  before after about over under each every very more most some such own
  same other only both few may might must shall let get got via per
`;
const COMMON = new Set(COMMON_WORDS.trim().split(/\s+/));

const counts = (word) => word.length >= MIN_WORD && !COMMON.has(word);

/** A text's words, cut to their stems, without the common ones. */
export function stemsOf(text) {
  const words =
    String(text ?? "")
      .toLowerCase()
      .match(/[a-z]+/g) ?? [];
  return new Set(words.filter(counts).map((word) => word.slice(0, STEM)));
}

const shared = (line, said) =>
  [...stemsOf(line.textContent)].filter((stem) => said.has(stem)).length;

/** The diff's lines a failing reply could follow: added, else removed. */
function candidates(diff) {
  const added = Array.from(diff.querySelectorAll('[data-op="add"]'));
  return added.length
    ? added
    : Array.from(diff.querySelectorAll('[data-op="del"]'));
}

/** Whether a diff node has any line a reply could follow. */
export function hasLines(diff) {
  return Boolean(diff?.querySelector('[data-op="add"], [data-op="del"]'));
}

/**
 * The node the link points at inside `diff`: its hot line, the one line
 * that shares the most words with `reply`, or `diff` itself when no line is
 * clearly ahead. Null for a diff with no added or removed line.
 */
export function changedLine(diff, reply) {
  if (!hasLines(diff)) return null;
  const hot = diff.querySelector('[data-hot="true"]');
  if (hot) return hot;
  const lines = candidates(diff);
  if (lines.length === 1) return lines[0];
  const said = stemsOf(reply);
  const scores = lines.map((line) => shared(line, said));
  const best = Math.max(...scores);
  const leaders = scores.filter((score) => score === best).length;
  return best > 0 && leaders === 1 ? lines[scores.indexOf(best)] : diff;
}
