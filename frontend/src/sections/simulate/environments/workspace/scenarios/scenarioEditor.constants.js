// Options, derivations and copy for the single-scenario editor.
//
// The editor exposes only the fields the server allows to change (its
// `scenario_editing` block gates the rest read-only). A save sends an `amend`
// to the harness scenarios endpoint; a behavioural or persona change re-proves
// the scenario, and a refusal comes back with its reason.

export const EDITOR_COPY = {
  title: "Edit scenario",
  subtitle:
    "Changes apply to this environment's copy, not the pack it came from.",
  cancel: "Cancel",
  discardTitle: "Discard changes?",
  discardBody:
    "Your edits to this scenario won't be saved if you open the builder chat now.",
  discard: "Discard",
  save: "Save scenario",
  passesWhenHint: "What a pass looks like. Evals grade against this.",
  passesWhenRequired: "Required. Describe what a pass looks like.",
  directlyEditableSection: "Directly editable",
  directlyEditableHint:
    "These don't affect verification, so they save directly — as a new version.",
  identityFootnote: "Ask the builder on the left to change these.",
  mustNotDoSection: "Must not do",
  mustNotDoHint:
    "Wrong tool behaviours this scenario's checks must catch. Editing these re-proves the scenario.",
  scenarioSection: "Scenario",
  personaSection: "Persona",
  callerSection: "Caller",
  constraintsSection: "Call constraints",
  markedSection: "How it's marked",
  gradingOnly: "Grading only",
  gradingOnlyHint:
    "Private to grading. Never shown to the agent or the simulated people.",
  simulatedPeopleSee: "Simulated people see",
  simulatedPeopleSeeHint:
    "The simulated caller plays this person. The agent only hears what they say.",
};

// Which surfaces have a human on the other end (a caller to shape) and which of
// those are voice, where call constraints like max turns and background noise
// apply. A browser or coding agent has neither.
export const CONVERSATIONAL_SURFACES = [
  "voice",
  "chat",
  "messaging",
  "email",
  "multi",
];
export const VOICE_ONLY_SURFACES = ["voice", "multi"];

export const TONE_OPTIONS = [
  "neutral",
  "polite",
  "urgent",
  "impatient",
  "sceptical",
  "angry",
  "confused",
  "apologetic",
];
export const STYLE_OPTIONS = [
  "concise",
  "verbose",
  "formal",
  "casual",
  "chatty",
  "terse",
];
export const ACCENT_OPTIONS = ["US", "UK", "IN", "BR", "AE", "JP", "other"];
export const LANGUAGE_OPTIONS = [
  "English",
  "Spanish",
  "Portuguese",
  "Hindi",
  "Japanese",
  "Arabic",
];
// Each actor choice also says how many scenarios include it.
const withCounts = (labels = {}, counts = {}) =>
  Object.fromEntries(
    Object.entries(labels).map(([value, label]) => [
      value,
      counts[value] != null ? `${label} (${counts[value]})` : label,
    ]),
  );

// The server lists noise on/off as "present" and "quiet line"; a scenario stores them as true/false.
// Fields whose values the server names in `level_labels`: noise beds, sub-goals and coverage levels.
// Actors carry their own `choice_labels`: their "none" is not the attack axis's "none".
export const withServedLabels = (fields = [], levelLabels = {}) =>
  fields.map((field) => {
    if (field.value === "actors")
      return {
        ...field,
        choiceLabels: withCounts(field.choice_labels ?? {}, field.counts),
      };
    return field.value === "background_noise" ||
      field.value === "sub_goals" ||
      String(field.value).startsWith("coverage.")
      ? { ...field, choiceLabels: levelLabels }
      : field;
  });

export const noiseKey = (value) => {
  if (typeof value === "string") return value;
  if (value === true) return "present";
  return value === false ? "quiet line" : "";
};
export const noiseValue = (key) => {
  if (key === "present") return true;
  return key === "quiet line" ? false : key;
};

// Read an accent out of a "US female" / "IN male" voice string.
const parseAccent = (voice) => {
  const s = (voice || "").toLowerCase();
  return ACCENT_OPTIONS.find((a) => s.startsWith(a.toLowerCase())) || "US";
};

// Turn the persona's traits + voice into the caller-meta fields, so the editor
// opens with defaults derived from the row rather than empty controls. If the
// row ever carries these explicitly, those win at the call site.
export const deriveCaller = (persona) => {
  const traits = (persona?.traits || []).map((t) => t.toLowerCase());
  const tone =
    TONE_OPTIONS.find((o) => traits.some((t) => t.includes(o))) || "neutral";
  const style =
    STYLE_OPTIONS.find((o) => traits.some((t) => t.includes(o))) ||
    (traits.includes("terse") ? "terse" : "casual");
  return {
    tone,
    style,
    accent: parseAccent(persona?.voice),
    language: "English",
  };
};

// Persona trait "background noise" → high, else none.
export const deriveNoise = (persona) => {
  const traits = (persona?.traits || []).map((t) => t.toLowerCase());
  return traits.some((t) => t.includes("noise")) ? "high" : "none";
};

// Sub-goals arrive as strings or {label|text|title} objects; the textarea edits
// them as one-per-line, so flatten to labels on open and re-split on change.
export const subTaskLabel = (s) =>
  typeof s === "string" ? s : s?.label || s?.text || s?.title || "";

// The same sub-goals as { id, label } for display, empty ones dropped. The
// table cell and the list view both render from this, so they can't disagree
// about which shapes they understand.
export const normaliseSubTasks = (subTasks) =>
  (subTasks || [])
    .map((st, i) => ({ id: st?.id || `st-${i}`, label: subTaskLabel(st) }))
    .filter((st) => st.label);

export const subTasksToText = (subTasks) =>
  (subTasks || []).map(subTaskLabel).filter(Boolean).join("\n");

export const textToSubTasks = (text) =>
  (text || "")
    .split("\n")
    .map((t) => t.trim())
    .filter(Boolean);
