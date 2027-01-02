import React, { useState } from "react";
import PropTypes from "prop-types";
import { LoadingButton } from "@mui/lab";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import { ConfirmDialog } from "src/components/custom-dialog";
import ModalWrapper from "src/components/ModalWrapper/ModalWrapper";
import { enqueueSnackbar } from "src/components/snackbar";

const chatShape = PropTypes.shape({
  id: PropTypes.string,
  title: PropTypes.string,
}).isRequired;

// Runs the action once; the dialog stays open when it failed.
function useAction(action, onClose, failure) {
  const [isBusy, setIsBusy] = useState(false);
  const run = async () => {
    setIsBusy(true);
    try {
      await action();
    } catch {
      setIsBusy(false);
      enqueueSnackbar(failure, { variant: "error" });
      return;
    }
    onClose();
  };
  return [isBusy, run];
}

export function RenameChatDialog({ chat, onRename, onClose }) {
  const [name, setName] = useState(chat.title || "");
  const title = name.trim();
  const [isBusy, save] = useAction(
    async () => {
      if (title !== chat.title) await onRename(chat.id, title);
    },
    onClose,
    "Couldn't rename the chat. Try again.",
  );
  return (
    <ModalWrapper
      open
      onClose={onClose}
      title="Rename chat"
      isValid={Boolean(title)}
      isLoading={isBusy}
      onSubmit={save}
      modalWidth="400px"
    >
      <TextField
        autoFocus
        fullWidth
        size="small"
        label="Name"
        value={name}
        onChange={(e) => setName(e.target.value)}
        onKeyDown={(e) => {
          if (e.key !== "Enter" || e.nativeEvent.isComposing) return;
          e.preventDefault();
          if (title && !isBusy) save();
        }}
        inputProps={{ maxLength: 255 }}
      />
    </ModalWrapper>
  );
}

RenameChatDialog.propTypes = {
  chat: chatShape,
  onRename: PropTypes.func.isRequired,
  onClose: PropTypes.func.isRequired,
};

export function DeleteChatDialog({ chat, onDelete, onClose }) {
  const [isBusy, remove] = useAction(
    () => onDelete(chat.id),
    onClose,
    "Couldn't delete the chat. Try again.",
  );
  return (
    <ConfirmDialog
      open
      onClose={() => {
        if (!isBusy) onClose();
      }}
      closeDisabled={isBusy}
      title="Delete chat?"
      content={
        <Typography typography="s1" color="text.secondary">
          <strong>{chat.title || "Untitled"}</strong> and its messages are
          removed. You can&apos;t undo this.
        </Typography>
      }
      action={
        <LoadingButton
          size="small"
          variant="contained"
          color="error"
          loading={isBusy}
          onClick={remove}
        >
          Delete chat
        </LoadingButton>
      }
    />
  );
}

DeleteChatDialog.propTypes = {
  chat: chatShape,
  onDelete: PropTypes.func.isRequired,
  onClose: PropTypes.func.isRequired,
};
