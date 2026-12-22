// "eval-picker" widget: the evaluators of an eval step. Each row shows the
// eval's name, when it was last updated and the columns it needs; the pencil
// reopens it in the shared eval picker, and "Add Eval" adds another.
import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  IconButton,
  Skeleton,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { useQueries } from "@tanstack/react-query";
import { useFormContext } from "react-hook-form";
import get from "lodash/get";
import { enqueueSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import EvalPickerDrawer from "src/sections/common/EvalPicker/EvalPickerDrawer";
import { evalDetailQuery } from "src/sections/evals/hooks/useEvalDetail";
import { fDateTime } from "src/utils/format-time";
import useConnectedNodeVariables from "../../hooks/useConnectedNodeVariables";
import {
  evaluatorFromPick,
  keyError,
  keyRulesOf,
  pickerColumnsOf,
  pickerEvalOf,
} from "./evalPickerMapper";

const SINGLE_EVALS_ONLY = Object.freeze({ template_type: ["single"] });
const NO_EVALS = Object.freeze([]);

/** Every message under one react-hook-form error node. */
const messagesOf = (node) => {
  if (!node || typeof node !== "object") return [];
  if (typeof node.message === "string") return [node.message];
  return Object.values(node).flatMap(messagesOf);
};

function EvaluatorRow({
  evaluator,
  index,
  detail,
  otherKeys,
  rules,
  errors,
  disabled,
  onChange,
  onEdit,
  onRemove,
}) {
  const key = evaluator?.key ?? "";
  const keyProblem = keyError(key, otherKeys, rules);
  const name = detail.data?.name;
  const updatedAt = fDateTime(detail.data?.updated_at, "dd/MM/yyyy, HH:mm");
  const requiredKeys = Array.isArray(detail.data?.required_keys)
    ? detail.data.required_keys
    : [];
  return (
    <Stack
      spacing={1}
      data-testid={`evaluator-row-${index}`}
      sx={{
        border: "1px solid",
        borderColor: errors.length ? "error.main" : "divider",
        borderRadius: 1,
        p: 1.5,
      }}
    >
      <Stack direction="row" alignItems="flex-start" spacing={1}>
        <Stack spacing={0.25} sx={{ flex: 1, minWidth: 0 }}>
          {detail.isLoading ? (
            <Skeleton width="60%" />
          ) : (
            <Typography typography="s1" fontWeight="fontWeightMedium" noWrap>
              {name || "Evaluation unavailable"}
            </Typography>
          )}
          {updatedAt && (
            <Typography typography="s3" color="text.secondary">
              {`Updated at - ${updatedAt}`}
            </Typography>
          )}
        </Stack>
        {!disabled && (
          <>
            <CustomTooltip show title="Edit" size="small" arrow>
              <span>
                <IconButton
                  size="small"
                  aria-label={`Edit ${key || name || `evaluator ${index + 1}`}`}
                  disabled={!name}
                  onClick={onEdit}
                  sx={{ border: "1px solid", borderColor: "divider" }}
                >
                  <Iconify icon="solar:pen-linear" width={16} />
                </IconButton>
              </span>
            </CustomTooltip>
            <CustomTooltip show title="Remove" size="small" arrow>
              <IconButton
                size="small"
                aria-label={`Remove ${key || name || `evaluator ${index + 1}`}`}
                onClick={onRemove}
                sx={{ border: "1px solid", borderColor: "divider" }}
              >
                <Iconify
                  icon="solar:trash-bin-minimalistic-linear"
                  width={16}
                />
              </IconButton>
            </CustomTooltip>
          </>
        )}
      </Stack>
      {requiredKeys.length > 0 && (
        <Box
          data-testid={`evaluator-required-${index}`}
          sx={{
            alignSelf: "flex-start",
            display: "inline-flex",
            alignItems: "center",
            gap: 1,
            px: 1,
            py: 0.5,
            borderRadius: 0.5,
            bgcolor: "action.hover",
          }}
        >
          <Iconify icon="solar:tuning-2-linear" width={16} />
          <Typography typography="s1" color="text.primary">
            {`Required Columns - ${requiredKeys.join(", ")}`}
          </Typography>
        </Box>
      )}
      <TextField
        size="small"
        label="Output name"
        value={key}
        disabled={disabled}
        onChange={(e) => onChange({ ...evaluator, key: e.target.value })}
        error={!!keyProblem}
        helperText={keyProblem || "Downstream steps read {{step.name.passed}}"}
      />
      {errors.map((message, i) => (
        // eslint-disable-next-line react/no-array-index-key
        <Typography key={i} typography="s3" color="error.main" role="alert">
          {message}
        </Typography>
      ))}
    </Stack>
  );
}

EvaluatorRow.propTypes = {
  evaluator: PropTypes.object,
  index: PropTypes.number.isRequired,
  detail: PropTypes.shape({
    data: PropTypes.object,
    isLoading: PropTypes.bool,
  }).isRequired,
  otherKeys: PropTypes.arrayOf(PropTypes.string).isRequired,
  rules: PropTypes.object.isRequired,
  errors: PropTypes.arrayOf(PropTypes.string).isRequired,
  disabled: PropTypes.bool,
  onChange: PropTypes.func.isRequired,
  onEdit: PropTypes.func.isRequired,
  onRemove: PropTypes.func.isRequired,
};

export default function EvalPickerWidget({
  value,
  onChange,
  schema,
  path,
  nodeId,
  disabled,
  label,
  help,
  error,
}) {
  // null: closed; "new": adding; a number: editing that row.
  const [picking, setPicking] = useState(null);
  const {
    formState: { errors },
  } = useFormContext();
  const { dropdownOptions } = useConnectedNodeVariables(nodeId);
  const evaluators = Array.isArray(value) ? value : [];
  const itemSchema = schema?.items;
  const rules = keyRulesOf(itemSchema);
  const keys = evaluators.map((e) => e?.key);
  const maxItems =
    typeof schema?.maxItems === "number" ? schema.maxItems : Infinity;
  const atLimit = evaluators.length >= maxItems;
  const details = useQueries({
    queries: evaluators.map((e) => ({
      ...evalDetailQuery(e?.eval_template_id),
      enabled: !!e?.eval_template_id,
    })),
  });
  const editing = typeof picking === "number" ? picking : null;

  const replaceAt = (index, next) =>
    onChange(evaluators.map((e, i) => (i === index ? next : e)));

  const savePicked = (pick) => {
    const result =
      editing === null
        ? evaluatorFromPick(pick, keys, itemSchema)
        : evaluatorFromPick(pick, keys, itemSchema, evaluators[editing]?.key);
    if (result.error) {
      enqueueSnackbar(result.error, { variant: "error" });
      // Rejecting keeps the picker on its settings step.
      throw new Error(result.error);
    }
    onChange(
      editing === null
        ? [...evaluators, result.evaluator]
        : evaluators.map((e, i) => (i === editing ? result.evaluator : e)),
    );
  };

  return (
    <Stack spacing={1}>
      <Stack spacing={0.25}>
        <Typography typography="m3" color="text.primary">
          {`${label || "Evals"} (${evaluators.length})`}
        </Typography>
        {help && (
          <Typography typography="s3" color="text.secondary">
            {help}
          </Typography>
        )}
        {error && (
          <Typography typography="s3" color="error.main" role="alert">
            {error}
          </Typography>
        )}
      </Stack>
      {evaluators.length === 0 && (
        <Typography typography="s1" color="text.secondary">
          No evaluators yet. Add one to score values from earlier steps.
        </Typography>
      )}
      {evaluators.map((evaluator, index) => (
        <EvaluatorRow
          // Rows live in the form state and keys may be edited.
          // eslint-disable-next-line react/no-array-index-key
          key={index}
          evaluator={evaluator}
          index={index}
          detail={details[index]}
          otherKeys={keys.filter((_, i) => i !== index)}
          rules={rules}
          errors={messagesOf(get(errors, `${path}.${index}`))}
          disabled={disabled}
          onChange={(next) => replaceAt(index, next)}
          onEdit={() => setPicking(index)}
          onRemove={() => onChange(evaluators.filter((_, i) => i !== index))}
        />
      ))}
      {!disabled && (
        <Box>
          <CustomTooltip
            show={atLimit}
            title={`At most ${maxItems} evaluators per step`}
            size="small"
            arrow
          >
            <span>
              <Button
                size="small"
                variant="outlined"
                startIcon={
                  <Iconify icon="solar:add-circle-linear" width={16} />
                }
                disabled={atLimit}
                onClick={() => setPicking("new")}
              >
                Add Eval
              </Button>
            </span>
          </CustomTooltip>
        </Box>
      )}
      {picking !== null && (
        <EvalPickerDrawer
          open
          onClose={() => setPicking(null)}
          source="agent-playground"
          sourceColumns={pickerColumnsOf(dropdownOptions)}
          existingEvals={NO_EVALS}
          lockedFilters={SINGLE_EVALS_ONLY}
          hideCompositeCreate
          initialEval={
            editing === null
              ? null
              : pickerEvalOf(evaluators[editing], details[editing]?.data?.name)
          }
          onEvalAdded={savePicked}
        />
      )}
    </Stack>
  );
}

EvalPickerWidget.propTypes = {
  value: PropTypes.array,
  onChange: PropTypes.func.isRequired,
  schema: PropTypes.object,
  path: PropTypes.string.isRequired,
  nodeId: PropTypes.string,
  disabled: PropTypes.bool,
  label: PropTypes.string,
  help: PropTypes.string,
  error: PropTypes.string,
};
