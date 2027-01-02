import { useCallback } from "react";
import { enqueueSnackbar } from "src/components/snackbar";
import useFalconStore from "../store/useFalconStore";
import { ANSWER_TEXT } from "../helpers/confirmation";

/**
 * What a click on Confirm or Cancel does: it sends "Yes" or "Cancel" like the
 * message box would. Text and files waiting in the box stay there.
 */
export default function useConfirmationAnswer(sendAnswer, context) {
  return useCallback(
    (questionId, answer) => {
      const store = useFalconStore.getState();
      if (!store.takeAnswer(questionId, answer)) return;
      const sent = sendAnswer(
        { question_id: questionId, answer },
        store.currentConversationId,
        context,
      );
      if (!sent) {
        store.setStreaming(false); // Gives the buttons back.
        enqueueSnackbar("Falcon isn't connected. Try again in a moment.", {
          variant: "warning",
        });
        return;
      }
      const now = Date.now();
      const created_at = new Date(now).toISOString();
      store.addMessage({
        id: `user-${now}`,
        role: "user",
        content: ANSWER_TEXT[answer],
        files: [],
        created_at,
      });
      store.addMessage({
        id: `assistant-${now}`,
        role: "assistant",
        content: "",
        created_at,
      });
      store.setStreaming(true, `assistant-${now}`);
    },
    [sendAnswer, context],
  );
}
