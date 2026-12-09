const errorBody = (error) => error?.response?.data ?? error;
const statusOf = (error) =>
  Number(error?.response?.status ?? error?.statusCode);

function fieldMessage(value) {
  return (Array.isArray(value) ? value : [value])
    .filter((message) => typeof message === "string" && message.trim())
    .map((message) => message.trim())
    .join(" ");
}

// Field validation can refuse more than one value in the same reply. Mark
// only the submitted value invalid; a replacement keeps its own validation.
export function webhookFieldRefusals(error, submitted, draft) {
  if (![400, 422].includes(statusOf(error))) return null;
  const details = errorBody(error)?.details;
  if (!details || typeof details !== "object" || Array.isArray(details))
    return null;

  const fields = {};
  const otherMessages = [];
  for (const [field, errors] of Object.entries(details)) {
    const message = fieldMessage(errors);
    if (!message) continue;
    if (field === "name" || field === "url") {
      const submittedValue = submitted[field];
      fields[field] = {
        message,
        submittedValue,
        staleAtReply: draft?.[field]?.trim() !== submittedValue,
      };
    } else {
      otherMessages.push(message);
    }
  }
  return Object.keys(fields).length ? { fields, otherMessages } : null;
}

export function isAlreadyDeliveredRefusal(error) {
  if (![400, 409].includes(statusOf(error))) return false;
  const data = errorBody(error);
  return (
    data?.code === "event_already_delivered" ||
    [data?.result, data?.message, data?.detail, data?.error].some(
      (value) =>
        typeof value === "string" &&
        /^event already delivered[.!]?$/i.test(value.trim()),
    )
  );
}
