import PropTypes from "prop-types";
import { useState } from "react";
import { Stack, TextField } from "@mui/material";
import ModalWrapper from "src/components/ModalWrapper/ModalWrapper";
import { Refusal } from "../contract/ContractEditDialog";
import {
  CONTRACT_EDIT_COPY as E,
  CONTRACT_TEXT_MAX,
} from "../contract/contract.constants";

const FIELDS = ["description", "effects", "refuses"];

// A tool's description, effects and refuses, prefilled from its `tool_status` row. Only the changed fields are sent.
export default function ToolEditDialog({
  tool,
  onClose,
  onConfirm,
  pending = false,
  error = null,
}) {
  const [values, setValues] = useState(() =>
    Object.fromEntries(FIELDS.map((field) => [field, tool[field] ?? ""])),
  );
  const changed = Object.fromEntries(
    FIELDS.map((field) => [field, values[field].trim()]).filter(
      ([field, next]) => next !== (tool[field] ?? "").trim(),
    ),
  );
  const tooLong = (field) => values[field].trim().length > CONTRACT_TEXT_MAX;
  const isValid =
    Object.keys(changed).length > 0 && !FIELDS.some(tooLong) && !pending;

  return (
    <ModalWrapper
      open
      onClose={onClose}
      title={E.tool.title(tool.tool)}
      subTitle={E.explain}
      actionBtnTitle={E.submit}
      isValid={isValid}
      isLoading={pending}
      onSubmit={() => isValid && onConfirm(changed)}
    >
      <Stack spacing={2}>
        {FIELDS.map((field, index) => (
          <TextField
            key={field}
            autoFocus={index === 0}
            fullWidth
            multiline
            minRows={2}
            size="small"
            label={E.tool[field]}
            value={values[field]}
            onChange={(e) =>
              setValues((current) => ({ ...current, [field]: e.target.value }))
            }
            error={tooLong(field)}
            helperText={tooLong(field) ? E.tooLong : undefined}
          />
        ))}
        <Refusal text={error} />
      </Stack>
    </ModalWrapper>
  );
}

ToolEditDialog.propTypes = {
  tool: PropTypes.shape({
    tool: PropTypes.string.isRequired,
    description: PropTypes.string,
    effects: PropTypes.string,
    refuses: PropTypes.string,
  }).isRequired,
  onClose: PropTypes.func.isRequired,
  // (toolFields): only the fields that changed.
  onConfirm: PropTypes.func.isRequired,
  pending: PropTypes.bool,
  // The server's words for a refused edit.
  error: PropTypes.string,
};
