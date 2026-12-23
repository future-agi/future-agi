import { enqueueSnackbar } from "notistack";
import { useDrafts, useHandEdit } from "src/api/simulate-environments/versions";
import useSimulationAccess from "../../hooks/useSimulationAccess";
import { refusalText } from "../evals/refusalText";
import { DRAFTS_COPY, WORKSPACE_COPY } from "../workspace.constants";
import { CONTRACT_EDIT_COPY, CONTRACT_LISTS_COPY } from "./contract.constants";

/**
 * Hand edits of the contract and its tools, for the Contract and World tabs. `chat` is the workspace's contract chat:
 * null when the environment can't be edited (not backed, frozen or benchmark-locked). Edits show only with
 * versioning on, an unlocked tab and the drafts read, since each sends the draft's revision.
 */
export default function useContractEdits({ env, chat, locked = false }) {
  const { canEdit } = useSimulationAccess();
  const versioning = Boolean(env?.versioning?.enabled);
  const { data: drafts } = useDrafts(env?.id, {
    enabled: versioning && Boolean(chat),
  });
  const mutation = useHandEdit(env?.id);

  const blockedReason = !canEdit
    ? WORKSPACE_COPY.viewer.edit
    : !chat?.live
      ? CONTRACT_LISTS_COPY.notLive
      : chat?.busy
        ? CONTRACT_LISTS_COPY.busy
        : null;
  const editable =
    !locked &&
    typeof chat?.send === "function" &&
    versioning &&
    Boolean(drafts);

  // `edit` is {kind, op, key, text, toolFields}; the revision is the environment draft's, 0 with none open. The
  // server's refusal (e.g. chat_working) is the authority; `blockedReason` only disables the controls.
  const submit = (edit, { onSuccess } = {}) => {
    if (!editable) return;
    mutation.mutate(
      { ...edit, revision: drafts.environment?.revision ?? 0 },
      {
        onSuccess: () => {
          enqueueSnackbar(DRAFTS_COPY.addedToDraft, { variant: "success" });
          onSuccess?.();
        },
      },
    );
  };

  return {
    editable,
    blockedReason,
    submit,
    pending: mutation.isPending,
    error: mutation.error
      ? refusalText(mutation.error, CONTRACT_EDIT_COPY.refused)
      : null,
    reset: mutation.reset,
  };
}
