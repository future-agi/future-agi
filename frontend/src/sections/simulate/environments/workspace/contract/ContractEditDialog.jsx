import PropTypes from "prop-types";
import { useState } from "react";
import { Button, Stack, TextField, Typography } from "@mui/material";
import { ConfirmDialog } from "src/components/custom-dialog";
import ModalWrapper from "src/components/ModalWrapper/ModalWrapper";
import {
  CONTRACT_EDIT_COPY as E,
  CONTRACT_LISTS_COPY as L,
  CONTRACT_TEXT_MAX,
} from "./contract.constants";

const LIST_OF = { rule: L.rules, useCase: L.useCases, objective: L.objective };

// The server's refusal, shown in the dialog that stays open.
export function Refusal({ text }) {
  if (!text) return null;
  return (
    <Typography
      role="alert"
      sx={{ typography: "s3", color: "status.danger.fg" }}
    >
      {text}
    </Typography>
  );
}

Refusal.propTypes = { text: PropTypes.string };

export default function ContractEditDialog({
  edit,
  onClose,
  onConfirm,
  pending = false,
  error = null,
}) {
  const [text, setText] = useState(edit.op === "edit" ? edit.text : "");
  const list = LIST_OF[edit.target];
  const position = edit.index + 1;

  if (edit.op === "remove") {
    return (
      <ConfirmDialog
        open
        onClose={onClose}
        title={E.removeTitle(list.noun, list.id(position))}
        content={
          <Stack spacing={1}>
            <span>{E.removeExplain(list.noun)}</span>
            <Refusal text={error} />
          </Stack>
        }
        action={
          <Button
            size="small"
            variant="contained"
            color="error"
            disabled={pending}
            onClick={() => onConfirm(null)}
          >
            {E.removeAction(list.noun)}
          </Button>
        }
      />
    );
  }

  const next = text.trim();
  const tooLong = next.length > CONTRACT_TEXT_MAX;
  const isValid =
    next.length > 0 &&
    !tooLong &&
    (edit.op !== "edit" || next !== edit.text.trim());

  return (
    <ModalWrapper
      open
      onClose={onClose}
      title={
        edit.op === "add"
          ? E.addTitle(list.noun)
          : edit.text
            ? E.editTitle(list.noun, list.id(position))
            : E.setTitle(list.noun)
      }
      subTitle={E.explain}
      actionBtnTitle={E.submit}
      isValid={isValid && !pending}
      isLoading={pending}
      onSubmit={() => isValid && !pending && onConfirm(next)}
    >
      <Stack spacing={1}>
        <TextField
          autoFocus
          fullWidth
          multiline
          minRows={2}
          size="small"
          label={list.field}
          value={text}
          onChange={(e) => setText(e.target.value)}
          error={tooLong}
          helperText={tooLong ? E.tooLong : E.count(next.length)}
        />
        <Refusal text={error} />
      </Stack>
    </ModalWrapper>
  );
}

ContractEditDialog.propTypes = {
  edit: PropTypes.shape({
    target: PropTypes.oneOf(["rule", "useCase", "objective"]).isRequired,
    op: PropTypes.oneOf(["add", "edit", "remove"]).isRequired,
    index: PropTypes.number,
    text: PropTypes.string,
  }).isRequired,
  onClose: PropTypes.func.isRequired,
  onConfirm: PropTypes.func.isRequired,
  pending: PropTypes.bool,
  // The server's words for a refused edit.
  error: PropTypes.string,
};
