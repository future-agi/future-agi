// Mirrors the Observe Users backend projection contract
// (futureagi/tracer/services/user_attribute_contract.py and
// futureagi/tracer/utils/skill_files_read.py) so the custom column picker and
// grid never offer or send keys that GET /tracer/users/ rejects with 400.

export const UNSUPPORTED_USER_ATTRIBUTE_PREFIXES = [
  "raw.",
  "llm.input_messages",
  "llm.output_messages",
  "input.value",
  "output.value",
];

const RESERVED_EVIDENCE_NAMESPACE = "fi.skill.files_read";
const RESERVED_EVIDENCE_PREFIX = `${RESERVED_EVIDENCE_NAMESPACE}.`;

export function extractUsersAttributeKey(entry) {
  if (typeof entry === "string") {
    return entry;
  }
  if (entry && typeof entry === "object") {
    if (typeof entry.key === "string") return entry.key;
    if (typeof entry.id === "string") return entry.id;
    if (typeof entry.field === "string") return entry.field;
  }
  return "";
}

function isReservedEvidenceKey(key) {
  if (typeof key !== "string" || !key) {
    return false;
  }
  const stored = key.replaceAll("\u0000", "");
  return (
    stored === RESERVED_EVIDENCE_NAMESPACE ||
    stored.startsWith(RESERVED_EVIDENCE_PREFIX) ||
    stored.includes(`.${RESERVED_EVIDENCE_PREFIX}`) ||
    stored.endsWith(`.${RESERVED_EVIDENCE_NAMESPACE}`)
  );
}

export function isUnsupportedUsersAttributeKey(entry) {
  const key = extractUsersAttributeKey(entry);
  if (!key) {
    return false;
  }
  if (
    UNSUPPORTED_USER_ATTRIBUTE_PREFIXES.some((prefix) => key.startsWith(prefix))
  ) {
    return true;
  }
  return isReservedEvidenceKey(key);
}

export function filterSupportedUsersAttributes(attributes) {
  if (!Array.isArray(attributes)) {
    return [];
  }
  return attributes.filter((entry) => !isUnsupportedUsersAttributeKey(entry));
}

export function filterSupportedUsersCustomColumns(customColumns) {
  if (!Array.isArray(customColumns)) {
    return [];
  }
  return customColumns.filter(
    (column) => !isUnsupportedUsersAttributeKey(column),
  );
}
