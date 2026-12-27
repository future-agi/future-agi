import React, { useState } from "react";
import PropTypes from "prop-types";
import { Button } from "@mui/material";
import { closeSnackbar, enqueueSnackbar } from "notistack";
import { editErrorText, postTopicEdit, undoTopicEdit } from "../api/editsApi";
import { invalidateTopics, isTopicsKeyOf } from "../api/topicsKeys";
import { rereadTopics } from "../observe/observeTopicColumn";

// A change to a topic applies at once and says so in a message with Undo, as
// the prototype does; the server keeps each change undoable for 24 hours.
// The query client is optional: some mounts of the topic page have none,
// and then there is nothing cached to refresh.

// Refreshes the project's Topics reads, leaving out the kinds in `skip`
// (["sessions"] keeps a list someone is reading in place).
function refresh(client, projectId, skip) {
  if (!client || !projectId) return;
  if (!skip?.length) {
    invalidateTopics(client, projectId);
    return;
  }
  client.invalidateQueries({
    predicate: (query) =>
      isTopicsKeyOf(query.queryKey, projectId) &&
      !skip.includes(query.queryKey[2]),
  });
}

/**
 * Undoes a change by its edit id, refreshes every Topics read of the
 * project and calls `onUndone`. `unitIds`: the sessions a move is undone of.
 * A refused undo (too late, stale, already done) says why. Resolves true once
 * undone.
 */
export async function undoTopicChange({
  client,
  projectId,
  lens,
  editId,
  unitIds,
  onUndone,
}) {
  try {
    await undoTopicEdit({ project_id: projectId, lens, edit_id: editId });
  } catch (error) {
    enqueueSnackbar(editErrorText(error), { variant: "error" });
    return false;
  }
  refresh(client, projectId);
  rereadTopics(projectId, unitIds);
  onUndone?.();
  return true;
}

/**
 * Posts one change to the lens's topics (`body` holds `op` and its
 * fields), refreshes the project's Topics reads (but the kinds in `skip`),
 * calls `onDone(result)` and shows `message` (a string, or a function of
 * the result) with an Undo button. Undo posts the change's undo ref,
 * refreshes everything and calls `onUndone`. A failure shows the server's
 * reason. Resolves the result, or null when the change failed.
 *
 * `optimistic` ({apply, revert}) draws the change before the server has it:
 * `apply` runs at once and `revert` when the change fails or on Undo (and
 * `apply` again if the undo is refused); the refreshed reads confirm it.
 *
 * `lasting` keeps the message (and its Undo) up for LASTING_MS: a split or
 * merge shows its result elsewhere only once the topics re-sort, so its
 * Undo must outlast that; and a session moved out is gone from its topic.
 */
export const LASTING_MS = 20000;

// Says that the undo is on its way until the server answers, and is pressed
// once.
function UndoButton({ onUndo }) {
  const [busy, setBusy] = useState(false);
  const undo = async () => {
    setBusy(true);
    await onUndo();
    setBusy(false);
  };
  return (
    <Button color="inherit" size="small" disabled={busy} onClick={undo}>
      {busy ? "Undoing…" : "Undo"}
    </Button>
  );
}
UndoButton.propTypes = { onUndo: PropTypes.func.isRequired };

export async function runTopicEdit({
  client,
  projectId,
  lens,
  body,
  message,
  skip,
  onDone,
  onUndone,
  openTopic,
  optimistic,
  lasting = false,
}) {
  let result;
  optimistic?.apply();
  try {
    result = await postTopicEdit({ project_id: projectId, lens, ...body });
  } catch (error) {
    optimistic?.revert();
    enqueueSnackbar(editErrorText(error), { variant: "error" });
    return null;
  }
  refresh(client, projectId, skip);
  // The topics of each session are kept beside the queries: Observe's column
  // and "Also in" of a reading.
  const unitIds = body.op === "move_session" ? body.unit_ids : undefined;
  rereadTopics(projectId, unitIds);
  onDone?.(result);
  const editId = result?.undo?.edit_id;
  const undo = async (key) => {
    // What is drawn at once needs no word that it is on its way.
    if (optimistic) closeSnackbar(key);
    optimistic?.revert();
    const undone = await undoTopicChange({
      client,
      projectId,
      lens,
      editId,
      unitIds,
      onUndone: () => {
        closeSnackbar(key);
        onUndone?.();
      },
    });
    if (undone) return;
    closeSnackbar(key);
    optimistic?.apply();
  };
  // A topic the change made (an added one) opens from the toast too.
  const made = result?.topic_ids?.[0];
  const open = openTopic && made ? () => openTopic(made) : null;
  enqueueSnackbar(typeof message === "function" ? message(result) : message, {
    variant: "success",
    ...(lasting ? { autoHideDuration: LASTING_MS } : {}),
    ...(editId || open
      ? {
          action: (key) => (
            <>
              {open && (
                <Button
                  color="inherit"
                  size="small"
                  onClick={() => {
                    closeSnackbar(key);
                    open();
                  }}
                >
                  Open topic
                </Button>
              )}
              {editId && <UndoButton onUndo={() => undo(key)} />}
            </>
          ),
        }
      : {}),
  });
  return result ?? {};
}
