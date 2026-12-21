// L7c g7 (evalcreate:name): the eval-name refusal a create or publish
// answers with (`An evaluation named x already exists.`, or a name the
// naming rules refuse), read from the rejected request so the form can say
// it at the Name field. null for any other failure.

const NAME_REFUSAL = /already exists|^Name can only contain/i;

const textOf = (v) => (typeof v === "string" ? v.trim() : "");

/**
 * @param {*} error  what axios rejected with (utils/axios customError:
 *   the response body spread, plus statusCode), or an Error
 * @returns {string|null}
 */
export function createNameErrorOf(error) {
  const candidates = [
    error?.result,
    error?.message,
    error?.detail,
    error?.error,
    error?.response?.data?.result,
    error?.response?.data?.message,
  ].map(textOf);
  const msg = candidates.find((m) => m && NAME_REFUSAL.test(m));
  return msg ?? null;
}

// FA-EVALS-02 (evalcreate:name): the characters an eval name can use. The
// server refuses any other (model_hub eval update: ^[a-z0-9_-]+$), so the
// field keeps what was typed and says what to change instead of dropping it.
const EVAL_NAME_CHARS = /^[a-z0-9_-]+$/;

export const EVAL_NAME_HINT =
  "Use lowercase letters, numbers, hyphens (-) and underscores (_). Names must be unique.";

/**
 * @param {string} name  the Name field as typed
 * @returns {string|null} what to change, or null for an empty or valid name
 */
export function evalNameFormatError(name) {
  const trimmed = typeof name === "string" ? name.trim() : "";
  if (!trimmed || EVAL_NAME_CHARS.test(trimmed)) return null;
  return "This name has characters an eval name can't use. Use only lowercase letters, numbers, hyphens (-) and underscores (_), with no spaces.";
}

// The create page publishes through EvalTemplateUpdateV2RequestSerializer.
// The picker's shorter limit is for its dataset binding.
const TOO_LONG = "Use at most 255 characters.";
const EDGE_SEPARATOR = "Start and end the name with a letter or number.";
const MIXED_SEPARATORS = "Separate _ and - with a letter or number.";

export function publishNameError(name) {
  if (!name) return "Name is required.";
  if (name.length > 255) return TOO_LONG;
  if (/^[-_]|[-_]$/.test(name)) return EDGE_SEPARATOR;
  if (/_-|-_/.test(name)) return MIXED_SEPARATORS;
  return evalNameFormatError(name);
}

// _user_eval_name_error returns plain 400 messages without a field key.
// Match only its known refusals, never arbitrary "already exists" errors.
const PUBLISH_ERRORS = new Map([
  [
    "An evaluation with this name already exists.",
    "An evaluation with this name already exists.",
  ],
  ["Name is required.", "Name is required."],
  [
    "Name cannot start or end with hyphens (-) or underscores (_).",
    EDGE_SEPARATOR,
  ],
  ["Name cannot contain consecutive separators (_- or -_).", MIXED_SEPARATORS],
  [
    "Name can only contain lowercase letters, numbers, hyphens (-), or underscores (_).",
    EVAL_NAME_HINT,
  ],
]);

export function publishNameErrorOf(error) {
  const status = error?.response?.status ?? error?.statusCode;
  if (![400, 409, 422].includes(status)) return null;
  const data = error.response?.data ?? error;
  // A top-level string "name" can be an exception class, not a field.
  const field =
    data.details?.name ??
    data.result?.name ??
    (Array.isArray(data.name) ? data.name : null);
  if (field || data.attr === "name") {
    const message = (Array.isArray(field) ? field[0] : field) ?? data.result;
    if (message === "Ensure this field has no more than 255 characters.")
      return TOO_LONG;
    return PUBLISH_ERRORS.get(message) ?? "Choose a different evaluation name.";
  }
  if (data.attr || data.details) return null;
  return (
    PUBLISH_ERRORS.get(data.result ?? data.message ?? data.detail ?? data.name) ??
    null
  );
}
