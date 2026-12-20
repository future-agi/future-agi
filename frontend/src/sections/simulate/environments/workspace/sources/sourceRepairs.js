export const textChoiceFields = (choices) =>
  choices.filter((c) => c.decision === "keep_text").flatMap((c) => c.fields);

export const suggestedIdentity = (source) =>
  source.fields.find(
    (f) =>
      /(^id$|_id$)/i.test(f.source_field) &&
      f.null_count === 0 &&
      f.unique_count === source.row_count,
  );

export function suggestedRepair(source, choices) {
  const text = textChoiceFields(choices);
  const identity =
    choices.some((c) => c.decision === "choose_identity") &&
    suggestedIdentity(source);
  return {
    ...(text.length ? { text_fields: text } : {}),
    ...(identity ? { identity_fields: [identity.source_field] } : {}),
  };
}
