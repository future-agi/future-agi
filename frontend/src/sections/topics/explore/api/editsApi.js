import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { errorCode, errorMessage, errorStatus } from "./topicSessionsApi";

// A person's changes to a lens's topics: rename, hide, unhide, merge,
// unmerge, split, move a session out, and undo. Each change applies at once
// and can be undone for 24 hours, unless a newer change touched the same
// topics. The apiPath call sits inside the request, with a literal template,
// as the other Topics clients do. These are plain functions, not mutations:
// the topic page reads the query client from context, as some mounts have no
// provider.

export const EDIT_FALLBACK = "Could not save the change. Try again.";

// The refusals whose server message says what to do next.
const REFUSALS = new Set([
  "still_sorting",
  "list_lens",
  "needs_sorting",
  "undo_expired",
  "undo_stale",
  "already_undone",
]);
// Statuses whose message the server writes for people: a refused change, a
// missing permission, a topic that moved, or a request it can't take.
const SAID = new Set([400, 403, 404, 409]);

const result = (response) => response?.data?.result ?? null;

/**
 * POST /tracer/topics/edits/: `{edit_id, taxonomy_version, resort,
 * topic_ids, undo}`. `body` holds `project_id`, `lens`, `op` and the op's
 * fields.
 */
export async function postTopicEdit(body) {
  const response = await axios.post(apiPath("/tracer/topics/edits/"), body);
  return result(response);
}

/** Undoes an earlier change by its edit id. */
export function undoTopicEdit({ project_id, lens, edit_id }) {
  return postTopicEdit({ project_id, lens, op: "undo", edit_id });
}

/**
 * What to tell someone whose change failed: the server's message for a
 * refused change (still sorting, a list grouping, no sorting in this build,
 * an undo too late, stale or already done) or a missing permission, else a
 * plain retry line.
 */
export function editErrorText(error) {
  if (REFUSALS.has(errorCode(error)) || SAID.has(errorStatus(error)))
    return errorMessage(error, EDIT_FALLBACK);
  return EDIT_FALLBACK;
}
