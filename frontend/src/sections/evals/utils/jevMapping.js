import { decisionCompatibilityError } from "./decisionModels";

export const JEV_GROUND_TRUTH_MESSAGE =
  "Ground truth is not supported with Jev models. Disable ground truth or choose another evaluator model. Your uploaded examples are kept.";

export const JEV_RUBRIC_ERROR =
  "Jev rubric score requires 2 to 10 ordered levels";

export const JEV_RUBRIC_REPEAT_ERROR =
  "Jev rubric levels must all be different. Rename or remove the repeated level.";

// choice_scores is a jsonb column, which returns object keys shortest first,
// so its key order is not the order the author saved. Put the authored labels
// back in their order, in the slots they hold, and leave labels added or
// renamed since where the editor shows them. Without an authored order the
// key order is all there is.
function orderChoiceLabels(choiceScores, authored) {
  const keys = Object.keys(choiceScores || {});
  if (!Array.isArray(authored)) return keys;
  const present = new Set(keys);
  const known = [...new Set(authored)].filter((label) => present.has(label));
  const knownSet = new Set(known);
  let next = 0;
  return keys.map((key) => (knownSet.has(key) ? known[next++] : key));
}

export const orderChoiceScores = (choiceScores, authored) =>
  Object.fromEntries(
    orderChoiceLabels(choiceScores, authored).map((label) => [
      label,
      choiceScores[label],
    ]),
  );

// Only the active question's fields are sent. Keep the other editor values in
// local state so changing models never discards the user's work.
export function buildJevMapping(outputType, choiceScores, draft = {}) {
  const questionType = {
    pass_fail: "noul",
    deterministic: "choice",
    percentage: "score",
  }[outputType];
  // The labels TypeSafe sees, and mapping_revision, follow this order, so an
  // unrelated save must not reorder them.
  const labels = orderChoiceLabels(choiceScores, draft.choice?.labels);
  return {
    revision: "jev-map-v1",
    question_type: questionType,
    pass:
      questionType === "noul"
        ? {
            criteria_true: draft.pass?.criteria_true ?? "",
            criteria_false: draft.pass?.criteria_false ?? "",
          }
        : null,
    choice:
      questionType === "choice"
        ? {
            labels,
            descriptions: Object.fromEntries(
              labels.map((label) => [
                label,
                draft.choice?.descriptions &&
                Object.prototype.hasOwnProperty.call(
                  draft.choice.descriptions,
                  label,
                )
                  ? (draft.choice.descriptions[label] ?? "")
                  : "",
              ]),
            ),
          }
        : null,
    score:
      questionType === "score" ? { levels: draft.score?.levels || [] } : null,
    include_messages: draft.include_messages === true,
  };
}

export const hasExtraJevMessages = (messages = []) =>
  messages.some((message) => message.role !== "system");

const hasEntries = (value) =>
  Array.isArray(value)
    ? value.length > 0
    : value && typeof value === "object"
      ? Object.values(value).some(Boolean)
      : Boolean(value);

const hasMedia = (value) => {
  if (typeof value === "string")
    return /^(image|images|audio|video|pdf|file|binary)$/i.test(value);
  return (
    value && typeof value === "object" && Object.values(value).some(hasMedia)
  );
};

export function getJevValidationErrors({
  mapping,
  config,
  multiChoice,
  inputDataTypes,
  messages,
  choiceScores,
  groundTruthEnabled = false,
  modelLabel = "Jev",
  modelGroup,
}) {
  const features = [];
  if (multiChoice) features.push("Multi-choice");
  if (hasEntries(config.tools)) features.push("Tools");
  if (hasEntries(config.knowledge_bases) || config.knowledge_base_id)
    features.push("Knowledge bases");
  if (config.check_internet) features.push("Internet check");
  if (hasMedia(inputDataTypes) || hasMedia(config.input_data_types))
    features.push("Media inputs");
  if (config.agent_mode && config.agent_mode !== "quick")
    features.push(`Agent mode (${config.agent_mode})`);
  if (
    hasEntries(config.few_shot_examples) ||
    hasEntries(config.ground_truth_few_shot)
  )
    features.push("Few-shot examples");
  if (
    Object.entries(config.data_injection || {}).some(([key, value]) =>
      key === "variables_only" || key === "variablesOnly"
        ? value === false
        : Boolean(value),
    )
  )
    features.push("Automatic context");
  const errors = features.map(
    (feature) =>
      `${feature} is not supported with Jev models. Nothing was changed or removed from your template.`,
  );
  if (groundTruthEnabled || hasEntries(config.ground_truth_blocks))
    errors.unshift(JEV_GROUND_TRUTH_MESSAGE);
  if (!mapping.question_type)
    errors.push(
      "This output type is not supported with Jev models. Nothing was changed or removed from your template.",
    );
  if (mapping.question_type === "score") {
    if (Object.keys(choiceScores || {}).length > 0)
      errors.push(
        "Jev numeric rubrics cannot use choice scores. Remove the choice scores explicitly or choose another model.",
      );
    const levels = mapping.score.levels;
    if (
      levels.length < 2 ||
      levels.length > 10 ||
      levels.some(
        (level) =>
          typeof level !== "string" || !level.trim() || level.length > 2000,
      )
    )
      errors.push(JEV_RUBRIC_ERROR);
    // A valid count of written levels where two read the same: say so, not
    // the count (the counter already shows 2 / 10).
    else if (
      new Set(levels.map((level) => level.trim())).size !== levels.length
    )
      errors.push(JEV_RUBRIC_ERROR);
  }
  if (mapping.question_type === "choice") {
    const { labels } = mapping.choice;
    if (
      !labels.length ||
      labels.length > 255 ||
      labels.some((label) => !label.trim() || label.length > 200) ||
      new Set(labels.map((label) => label.trim().toLowerCase())).size !==
        labels.length
    )
      errors.push(
        "Jev single choice requires 1 to 255 unique, non-empty labels.",
      );
  }
  const descriptions = mapping.pass || mapping.choice?.descriptions || {};
  if (
    Object.values(descriptions).some(
      (value) =>
        value != null && (typeof value !== "string" || value.length > 2000),
    )
  )
    errors.push("Jev descriptions must be at most 2000 characters.");
  if (hasExtraJevMessages(messages) && !mapping.include_messages)
    errors.push(
      "Confirm inclusion of extra messages before saving or testing with Jev.",
    );
  const compatibility = decisionCompatibilityError(
    modelGroup,
    { noul: "pass_fail", choice: "deterministic", score: "percentage" }[
      mapping.question_type
    ],
    Object.keys(choiceScores || {}).length,
  );
  return [
    ...(compatibility ? [compatibility] : []),
    ...errors.map((error) =>
      modelLabel === "Jev"
        ? error
        : error
            .replace(/\bJev models\b/g, modelLabel)
            .replace(/\bJev\b/g, modelLabel),
    ),
  ];
}
