// One eval entry exactly as the API sends it: name, description, source,
// tags, required_keys, agent_type, modality, credits_per_run,
// charges_judge_tokens, inputs[].
//
// Presentation only — the frontend never computes which source fills a key.
// `inputs` is read as the API built it — one row per required key, sorted by
// key — and `label` is the only text shown for a source ("Call recording",
// "Transcript", "Agent instructions", "Scenario situation"). `required_keys`
// keeps the template's stored order and is NOT aligned with `inputs`, so
// nothing here pairs the two by position; it stays in the shape because the
// sandbox's authoring prompt reads it.
import PropTypes from "prop-types";

export const INPUT_ROW_SHAPE = PropTypes.shape({
  key: PropTypes.string,
  source: PropTypes.string,
  label: PropTypes.string,
});

const ENTRY_FIELDS = {
  name: PropTypes.string,
  description: PropTypes.string,
  source: PropTypes.oneOf(["system", "custom"]),
  tags: PropTypes.arrayOf(PropTypes.string),
  required_keys: PropTypes.arrayOf(PropTypes.string),
  agent_type: PropTypes.string,
  modality: PropTypes.string,
  credits_per_run: PropTypes.number,
  charges_judge_tokens: PropTypes.bool,
  inputs: PropTypes.arrayOf(INPUT_ROW_SHAPE),
};

export const EVAL_ENTRY_SHAPE = PropTypes.shape(ENTRY_FIELDS);

// An entry on `evaluations.selected[]` — the same entry plus the config id
// the remove endpoint takes and `runnable`.
export const SELECTED_EVAL_SHAPE = PropTypes.shape({
  ...ENTRY_FIELDS,
  id: PropTypes.string,
  runnable: PropTypes.bool,
  required: PropTypes.bool,
  pass_threshold: PropTypes.number,
});

// "system" is a built-in from the library, anything else is the
// organisation's own. The words on screen are the product's; the value is
// the API's — never inferred from the name, the owner or the tags, and never
// guessed at when the field is absent: no `source`, no chip.
export const sourceLabel = (entry) => {
  if (!entry?.source) return null;
  return entry.source === "custom" ? "Custom" : "Library";
};

// Every eval run costs `credits_per_run` credits, and an AI-judged eval
// additionally charges the judge's tokens (`charges_judge_tokens`). Both are
// the API's own; never derived from `eval_type` or the eval's name, and never
// stood in for — an entry carrying no `credits_per_run` gets no cost chip
// rather than an invented price.
//
// `runMode`: the picker opened from inside a run reads "run" as the
// simulation run, not one eval run — "0.5 credits per run" there would
// misread as 0.5 credits total. In run mode the chip instead reads "0.5
// credits per call graded" / "… + judge tokens".
export const costLabel = (entry, runMode = false, { voice = true } = {}) => {
  const credits = entry?.credits_per_run;
  if (!Number.isFinite(credits)) return null;
  const suffix = entry?.charges_judge_tokens ? " + judge tokens" : "";
  // The noun has to agree in number with whatever the API sent ("1 credit",
  // not "1 credits").
  const noun = credits === 1 ? "credit" : "credits";
  const unit = voice ? "call" : "scenario";
  return runMode
    ? `${credits} ${noun} per ${unit} graded${suffix}`
    : `${credits} ${noun} per run${suffix}`;
};

// The arrows a row draws, as given — order included.
export const inputRowsOf = (entry) =>
  Array.isArray(entry?.inputs) ? entry.inputs : [];
