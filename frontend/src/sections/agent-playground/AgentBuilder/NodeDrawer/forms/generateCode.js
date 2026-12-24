// Helpers for the code node's "Generate with AI": the request body and the
// refusal text.
import {
  getSafeActionErrorMessage,
  getThrottledMessage,
} from "src/utils/errorUtils";
import { DEFAULT_CODE_SNIPPETS } from "../../../utils/constants";

/** Whether `code` is empty or one of the untouched starter snippets. */
export const isStarterCode = (code) =>
  typeof code !== "string" ||
  !code.trim() ||
  Object.values(DEFAULT_CODE_SNIPPETS).some(
    (snippet) => snippet.trim() === code.trim(),
  );

/**
 * The code writer's request: the input names (no samples) and, when the user
 * wrote code, that code to change.
 */
export function buildCodeRequest({ description, language, inputs, code }) {
  const names = (Array.isArray(inputs) ? inputs : []).filter(
    (name) => typeof name === "string" && name,
  );
  const body = { description: description.trim(), language };
  if (names.length)
    body.input_variables = Object.fromEntries(
      names.map((name) => [name, null]),
    );
  if (!isStarterCode(code)) body.current_code = code;
  return body;
}

/** What to show for a refused generation. */
export const generateCodeErrorText = (error) =>
  getThrottledMessage(error) ||
  getSafeActionErrorMessage(error, "") ||
  "Couldn't generate code. Try again.";
