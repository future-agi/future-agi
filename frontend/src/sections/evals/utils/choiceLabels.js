// The rules of an evaluation's choice labels, for the choice editor
// (OutputTypeConfig) and every form that saves what it edits. Two labels are
// the same when they match after trimming, ignoring case.

export const DUPLICATE_CHOICE = "Choice name already exists";
export const TOO_FEW_CHOICES = "Add at least two choices.";
export const ONE_SCORED_CHOICE =
  "Add a second choice, or remove this one to get a score from 0 to 1.";

const normalized = (label) =>
  String(label ?? "")
    .trim()
    .toLowerCase();

/**
 * The saved label of each row whose name on screen repeats another row's.
 * `drafts` holds names typed but not saved, by saved label. In each group of
 * equal names the row that already owns the name keeps it; the rest repeat it.
 * @param {Object<string, number>} choiceScores
 * @param {Object<string, string>} [drafts]
 * @returns {Set<string>}
 */
export function duplicateChoices(choiceScores, drafts = {}) {
  const groups = new Map();
  Object.keys(choiceScores ?? {}).forEach((label) => {
    const name = normalized(drafts[label] ?? label);
    if (!name) return;
    groups.set(name, [...(groups.get(name) ?? []), label]);
  });
  const repeated = new Set();
  groups.forEach((labels) => {
    if (labels.length < 2) return;
    const owner = labels.find((l) => drafts[l] === undefined) ?? labels[0];
    labels.forEach((label) => {
      if (label !== owner) repeated.add(label);
    });
  });
  return repeated;
}

/**
 * Renames every row whose typed name is not blank and repeats no other row.
 * Names that still repeat stay in `drafts`, so the form keeps showing them.
 * @returns {{scores: Object<string, number>, drafts: Object<string, string>}}
 */
export function applyChoiceDrafts(choiceScores, drafts) {
  const repeated = duplicateChoices(choiceScores, drafts);
  const scores = {};
  const left = {};
  Object.entries(choiceScores ?? {}).forEach(([label, score]) => {
    const typed = drafts[label];
    if (typed !== undefined && repeated.has(label)) {
      left[label] = typed;
      scores[label] = score;
      return;
    }
    scores[typed?.trim() || label] = score;
  });
  return { scores, drafts: left };
}

/**
 * Why these choices cannot be saved, or "" when they can. A pass/fail output
 * has none. Scoring needs none, but one alone would give every item the same
 * score.
 * @param {string} outputType  pass_fail | percentage | deterministic
 * @param {Object<string, number>} choiceScores
 * @param {Object<string, string>} [drafts]
 */
export function choiceError(outputType, choiceScores, drafts) {
  if (outputType !== "deterministic" && outputType !== "percentage") return "";
  const [label] = duplicateChoices(choiceScores, drafts);
  if (label !== undefined)
    return `Choice names must be unique. Rename “${String(
      drafts?.[label] ?? label,
    ).trim()}”.`;
  const count = Object.keys(choiceScores ?? {}).length;
  if (outputType === "percentage") return count === 1 ? ONE_SCORED_CHOICE : "";
  return count < 2 ? TOO_FEW_CHOICES : "";
}
