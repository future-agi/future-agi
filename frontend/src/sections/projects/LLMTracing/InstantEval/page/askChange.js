import { formatWhen } from "../instantEvalUnits";

// A question asked from a change explanation (topics/why/whyApi.js askSeed)
// reads its answers in two: the rows that ran the change against the rest,
// or, where that can't be told, the rows after it started against the rows
// before. The page keeps what to compare in its URL, so a reload keeps it.

export const ASK_SPLIT_PARAM = "split";

const text = (value) =>
  typeof value === "string" && value.trim() ? value.trim() : null;

// The explanation's lanes the server can split a run by.
const SPLIT_BY = { prompt: "prompt_version", model: "model" };
const REST = { prompt_version: "Other versions", model: "Other models" };

/** What to compare from the hand-over, as the URL keeps it, or null. */
export function changeParam(seed) {
  const by = SPLIT_BY[seed?.split?.lane];
  const value = text(seed?.split?.value);
  const at = text(seed?.windows?.after?.[0]);
  const versions = by && value;
  if (!versions && !at) return null;
  return JSON.stringify({
    ...(versions ? { by, value, label: text(seed.split.label) || value } : {}),
    ...(at ? { at } : {}),
  });
}

/**
 * The comparisons to try, in order, each `{ split, sides: [with, without] }`:
 * `split` is the summary's `split` parameter. Empty when the URL holds none.
 */
export function changeSplits(raw) {
  let asked;
  try {
    asked = JSON.parse(raw || "null");
  } catch {
    return [];
  }
  if (!asked || typeof asked !== "object") return [];
  const value = text(asked.value);
  const at = text(asked.at);
  const day = at && Number.isFinite(Date.parse(at)) ? formatWhen(at) : null;
  return [
    REST[asked.by] &&
      value && {
        split: { by: asked.by, value },
        sides: [text(asked.label) || value, REST[asked.by]],
      },
    at &&
      day && {
        split: { by: "window", at },
        sides: [`Since ${day}`, `Before ${day}`],
      },
  ].filter(Boolean);
}

/** Whether a split has rows on both sides, so there is something to compare. */
export const comparable = (split) =>
  Boolean(split?.available && split.with?.n > 0 && split.without?.n > 0);
