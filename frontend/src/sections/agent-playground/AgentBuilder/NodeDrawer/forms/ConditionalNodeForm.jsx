import React from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  Chip,
  Divider,
  IconButton,
  MenuItem,
  Select,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import LoadingButton from "@mui/lab/LoadingButton";
import {
  Controller,
  useFieldArray,
  useFormContext,
  useWatch,
} from "react-hook-form";
import { enqueueSnackbar } from "notistack";
import FormTextFieldV2 from "src/components/FormTextField/FormTextFieldV2";
import Iconify from "src/components/iconify";
import {
  useAgentPlaygroundStore,
  useAgentPlaygroundStoreShallow,
} from "../../../store";
import usePartialNodeUpdate from "../../hooks/usePartialNodeUpdate";
import { useSaveDraftContext } from "../../saveDraftContext";
import useCanEditAgent from "../../../hooks/useCanEditAgent";
import VariableAccessInfo from "../../../components/VariableAccessInfo";
import {
  CONDITIONAL_ELSE_BRANCH_ID,
  CONDITIONAL_LOGICAL_OPERATORS,
  CONDITIONAL_MAX_BRANCHES,
  CONDITIONAL_MAX_CONDITIONS_PER_BRANCH,
  CONDITIONAL_OPERATORS,
  CONDITIONAL_TEMPLATE_FORMATS,
  CONDITIONAL_TEMPLATE_FORMAT_VALUES,
  CONDITIONAL_UNARY_OPERATORS,
  PORT_DIRECTION,
} from "../../../utils/constants";

function nextBranchId(existingBranches) {
  const used = new Set((existingBranches || []).map((b) => b.id));
  if (!used.has("if")) return "if";
  let idx = 1;
  while (used.has(`else_if_${idx}`)) {
    idx += 1;
  }
  return `else_if_${idx}`;
}

export function buildConditionalConfig(data) {
  const branches = (data.branches || []).map((branch, idx) => {
    const fallbackLabel = idx === 0 ? "If" : `Else if ${idx}`;
    const builtBranch = {
      id: branch.id,
      label: (branch.label || "").trim() || fallbackLabel,
      logical_operator: branch.logical_operator === "or" ? "or" : "and",
      conditions: (branch.conditions || []).map((cond) => {
        const operator = cond.operator || "==";
        const base = {
          left: (cond.left || "").trim(),
          operator,
        };
        if (!CONDITIONAL_UNARY_OPERATORS.includes(operator)) {
          base.right = cond.right ?? "";
        }
        if (CONDITIONAL_TEMPLATE_FORMAT_VALUES.includes(cond.template_format)) {
          base.template_format = cond.template_format;
        }
        return base;
      }),
    };
    if (CONDITIONAL_TEMPLATE_FORMAT_VALUES.includes(branch.template_format)) {
      builtBranch.template_format = branch.template_format;
    }
    return builtBranch;
  });

  return { branches };
}

function BranchConditionsList({ branchIndex, isReadOnly }) {
  const {
    control,
    formState: { errors },
  } = useFormContext();
  const { fields, append, remove } = useFieldArray({
    control,
    name: `branches.${branchIndex}.conditions`,
  });
  const watchedConditions =
    useWatch({ control, name: `branches.${branchIndex}.conditions` }) || [];
  const branchTemplateFormat =
    useWatch({ control, name: `branches.${branchIndex}.template_format` }) ||
    "";

  const branchErrors = errors?.branches?.[branchIndex]?.conditions;

  return (
    <Stack spacing={1}>
      {fields.length === 0 ? (
        <Typography typography="s2_1" color="text.secondary">
          No conditions yet. Add at least one condition to route this branch.
        </Typography>
      ) : (
        fields.map((condField, condIndex) => {
          const operator = watchedConditions[condIndex]?.operator || "==";
          const isUnary = CONDITIONAL_UNARY_OPERATORS.includes(operator);
          const condTemplateFormat =
            watchedConditions[condIndex]?.template_format || "";
          const effectiveFormat = condTemplateFormat || branchTemplateFormat;
          const leftPlaceholder =
            effectiveFormat === "jinja2"
              ? "{{ node.value | lower }}"
              : effectiveFormat === "mustache"
                ? "{{node.first}} {{node.last}}"
                : "{{node.output}}";
          const leftError = branchErrors?.[condIndex]?.left?.message;

          return (
            <Stack
              key={condField.id}
              spacing={0.75}
              sx={{
                p: 1,
                borderRadius: 1,
                border: 1,
                borderColor: "divider",
                bgcolor: "background.paper",
              }}
            >
              <Stack direction="row" spacing={0.75} alignItems="flex-start">
                <Controller
                  control={control}
                  name={`branches.${branchIndex}.conditions.${condIndex}.left`}
                  render={({ field }) => (
                    <TextField
                      {...field}
                      size="small"
                      fullWidth
                      disabled={isReadOnly}
                      placeholder={leftPlaceholder}
                      error={Boolean(leftError)}
                      helperText={leftError}
                      inputProps={{
                        "aria-label": `Branch ${branchIndex + 1} condition ${condIndex + 1} variable`,
                      }}
                    />
                  )}
                />
                {!isReadOnly && (
                  <IconButton
                    size="small"
                    aria-label={`Remove condition ${condIndex + 1}`}
                    onClick={() => remove(condIndex)}
                    sx={{ color: "status.danger.fg", mt: 0.25 }}
                  >
                    <Iconify icon="solar:trash-bin-trash-linear" width={18} />
                  </IconButton>
                )}
              </Stack>

              <Stack direction="row" spacing={0.75} alignItems="center">
                <Controller
                  control={control}
                  name={`branches.${branchIndex}.conditions.${condIndex}.operator`}
                  render={({ field }) => (
                    <Select
                      {...field}
                      size="small"
                      disabled={isReadOnly}
                      sx={{ minWidth: 160, flex: isUnary ? 1 : 0 }}
                      inputProps={{
                        "aria-label": `Branch ${branchIndex + 1} condition ${condIndex + 1} operator`,
                      }}
                    >
                      {CONDITIONAL_OPERATORS.map((op) => (
                        <MenuItem key={op.value} value={op.value}>
                          {op.label}
                        </MenuItem>
                      ))}
                    </Select>
                  )}
                />

                {!isUnary && (
                  <Controller
                    control={control}
                    name={`branches.${branchIndex}.conditions.${condIndex}.right`}
                    render={({ field }) => (
                      <TextField
                        {...field}
                        size="small"
                        fullWidth
                        disabled={isReadOnly}
                        placeholder="Value or {{variable}}"
                        inputProps={{
                          "aria-label": `Branch ${branchIndex + 1} condition ${condIndex + 1} value`,
                        }}
                      />
                    )}
                  />
                )}
              </Stack>
            </Stack>
          );
        })
      )}

      {!isReadOnly && (
        <Box>
          <Button
            size="small"
            variant="text"
            disabled={fields.length >= CONDITIONAL_MAX_CONDITIONS_PER_BRANCH}
            startIcon={<Iconify icon="solar:add-circle-linear" width={16} />}
            onClick={() =>
              append({
                left: "",
                operator: "==",
                right: "",
              })
            }
          >
            Add condition
          </Button>
        </Box>
      )}
    </Stack>
  );
}

BranchConditionsList.propTypes = {
  branchIndex: PropTypes.number.isRequired,
  isReadOnly: PropTypes.bool,
};

export default function ConditionalNodeForm({ nodeId }) {
  const { handleSubmit, control } = useFormContext();
  const { fields, append, remove } = useFieldArray({
    control,
    name: "branches",
  });
  const nodeName = useWatch({ control, name: "name" }) || "conditional";
  const watchedBranches = useWatch({ control, name: "branches" }) || [];

  const { isReadOnly } = useCanEditAgent();
  const { updateNodeData, clearSelectedNode, clearValidationErrorNode } =
    useAgentPlaygroundStoreShallow((state) => ({
      updateNodeData: state.updateNodeData,
      clearSelectedNode: state.clearSelectedNode,
      clearValidationErrorNode: state.clearValidationErrorNode,
    }));
  const { partialUpdate, isPending } = usePartialNodeUpdate();
  const { ensureDraft } = useSaveDraftContext();

  const handleAddBranch = () => {
    const id = nextBranchId(watchedBranches);
    const label = `Else if ${fields.length}`;
    append({
      id,
      label,
      logical_operator: "and",
      conditions: [],
    });
  };

  const onSave = async (data) => {
    const storeState = useAgentPlaygroundStore.getState();
    const otherNodes = storeState.nodes.filter((n) => n.id !== nodeId);
    if (otherNodes.some((n) => n.data?.label === data.name)) {
      enqueueSnackbar("A node with this name already exists", {
        variant: "error",
      });
      return;
    }

    const config = buildConditionalConfig(data);
    const nodeUpdate = { label: data.name, config };
    const prevData = storeState.nodes.find((n) => n.id === nodeId)?.data;

    clearValidationErrorNode(nodeId);
    // Store the edit first: a new draft is built from the store and gives every
    // node a new id, so an edit applied afterwards would be lost.
    updateNodeData(nodeId, nodeUpdate);
    // Downstream steps reference this node's branch outputs by name.
    const outputNames = (prevData?.ports || [])
      .filter(
        (port) =>
          port.direction === PORT_DIRECTION.OUTPUT && port.display_name,
      )
      .map((port) => port.display_name);
    const renameInNextSteps = (from, to) => {
      if (!from || from === to || outputNames.length === 0) return;
      const currentStore = useAgentPlaygroundStore.getState();
      outputNames.forEach((output) => {
        currentStore.propagateVariableRename(nodeId, from, to, output, output);
      });
    };
    renameInNextSteps(prevData?.label, data.name);
    const goBack = () => {
      if (!prevData) return;
      updateNodeData(nodeId, { ...prevData, config: prevData.config });
      renameInNextSteps(data.name, prevData.label);
    };

    const draftResult = await ensureDraft({ skipDirtyCheck: true });
    if (draftResult === false) {
      goBack();
      return;
    }

    try {
      // A draft that was just created already contains the edit and synced its ports.
      if (draftResult !== "created") {
        const response = await partialUpdate(nodeId, nodeUpdate);
        if (Array.isArray(response?.ports)) {
          updateNodeData(nodeId, { ports: response.ports });
        }
      }
      enqueueSnackbar("Conditional node saved", { variant: "success" });
      clearSelectedNode();
    } catch (error) {
      goBack();
      enqueueSnackbar(error?.message || "Failed to save node", {
        variant: "error",
      });
    }
  };

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        gap: 1.25,
        height: "100%",
      }}
    >
      <FormTextFieldV2
        fullWidth
        size="small"
        control={control}
        fieldName="name"
        label="Node Name"
        disabled={isReadOnly}
        required
      />

      <Divider />

      <Box sx={{ flex: 1, overflowY: "auto", minHeight: 0 }}>
        <Stack spacing={1.5}>
          <VariableAccessInfo />

          <Stack
            direction="row"
            alignItems="center"
            justifyContent="space-between"
          >
            <Typography typography="s1_2" fontWeight="fontWeightMedium">
              Branches
            </Typography>
            {!isReadOnly && (
              <Button
                size="small"
                variant="outlined"
                disabled={fields.length >= CONDITIONAL_MAX_BRANCHES}
                startIcon={
                  <Iconify icon="solar:add-circle-linear" width={16} />
                }
                onClick={handleAddBranch}
              >
                Add Else if
              </Button>
            )}
          </Stack>

          {fields.map((branchField, branchIndex) => {
            const branchId = watchedBranches[branchIndex]?.id || branchField.id;
            const badgeLabel =
              branchIndex === 0 ? "If" : `Else if ${branchIndex}`;

            return (
              <Box
                key={branchField.id}
                sx={{
                  p: 1.25,
                  borderRadius: 1,
                  border: 1,
                  borderColor: "divider",
                  bgcolor: "background.neutral",
                }}
              >
                <Stack spacing={1}>
                  <Stack
                    direction="row"
                    spacing={1}
                    alignItems="center"
                    justifyContent="space-between"
                  >
                    <Stack
                      direction="row"
                      spacing={0.75}
                      alignItems="center"
                      sx={{ flex: 1, minWidth: 0 }}
                    >
                      <Chip
                        label={badgeLabel}
                        size="small"
                        sx={{
                          bgcolor: "status.success.bg",
                          color: "status.success.fg",
                          border: 1,
                          borderColor: "status.success.border",
                          flexShrink: 0,
                        }}
                      />
                      <Controller
                        control={control}
                        name={`branches.${branchIndex}.label`}
                        render={({ field }) => (
                          <TextField
                            {...field}
                            size="small"
                            disabled={isReadOnly}
                            placeholder={badgeLabel}
                            sx={{ flex: 1, minWidth: 0 }}
                            inputProps={{
                              "aria-label": `Branch ${branchIndex + 1} label`,
                            }}
                          />
                        )}
                      />
                    </Stack>

                    <Controller
                      control={control}
                      name={`branches.${branchIndex}.logical_operator`}
                      render={({ field }) => (
                        <Select
                          {...field}
                          size="small"
                          disabled={isReadOnly}
                          sx={{ width: 84, flexShrink: 0 }}
                          inputProps={{
                            "aria-label": `Branch ${branchIndex + 1} match mode`,
                          }}
                        >
                          {CONDITIONAL_LOGICAL_OPERATORS.map((op) => (
                            <MenuItem key={op.value} value={op.value}>
                              {op.label}
                            </MenuItem>
                          ))}
                        </Select>
                      )}
                    />

                    {!isReadOnly && fields.length > 1 && (
                      <IconButton
                        size="small"
                        aria-label={`Remove branch ${branchIndex + 1}`}
                        onClick={() => remove(branchIndex)}
                        sx={{ color: "status.danger.fg" }}
                      >
                        <Iconify
                          icon="solar:trash-bin-trash-linear"
                          width={18}
                        />
                      </IconButton>
                    )}
                  </Stack>

                  <Stack
                    direction="row"
                    spacing={1}
                    alignItems="center"
                    justifyContent="space-between"
                  >
                    <Typography typography="s2_1" color="text.secondary">
                      Output reference:{" "}
                      <code>{`{{${nodeName}.${branchId}}}`}</code>
                    </Typography>
                    <Controller
                      control={control}
                      name={`branches.${branchIndex}.template_format`}
                      render={({ field }) => (
                        <Select
                          value={field.value || ""}
                          onChange={(e) =>
                            field.onChange(e.target.value || undefined)
                          }
                          onBlur={field.onBlur}
                          name={field.name}
                          displayEmpty
                          size="small"
                          disabled={isReadOnly}
                          sx={{ minWidth: 132, flexShrink: 0 }}
                          inputProps={{
                            "aria-label": `Branch ${branchIndex + 1} template format`,
                          }}
                        >
                          {CONDITIONAL_TEMPLATE_FORMATS.map((fmt) => (
                            <MenuItem key={fmt.value || "plain"} value={fmt.value}>
                              {fmt.label}
                            </MenuItem>
                          ))}
                        </Select>
                      )}
                    />
                  </Stack>

                  <BranchConditionsList
                    branchIndex={branchIndex}
                    isReadOnly={isReadOnly}
                  />
                </Stack>
              </Box>
            );
          })}

          {/* Implicit fallback Else branch */}
          <Box
            sx={{
              p: 1.25,
              borderRadius: 1,
              border: 1,
              borderStyle: "dashed",
              borderColor: "divider",
              bgcolor: "background.paper",
            }}
          >
            <Stack spacing={0.5}>
              <Stack direction="row" spacing={0.75} alignItems="center">
                <Chip
                  label="Else"
                  size="small"
                  sx={{
                    bgcolor: "status.neutral.bg",
                    color: "status.neutral.fg",
                    border: 1,
                    borderColor: "divider",
                  }}
                />
                <Typography
                  typography="s2_1"
                  fontWeight="fontWeightMedium"
                  color="text.primary"
                >
                  Fallback path
                </Typography>
              </Stack>
              <Typography typography="s2_1" color="text.secondary">
                Runs when no branch matches. Reference as{" "}
                <code>{`{{${nodeName}.${CONDITIONAL_ELSE_BRANCH_ID}}}`}</code>.
              </Typography>
            </Stack>
          </Box>
        </Stack>
      </Box>

      {!isReadOnly && (
        <Box
          sx={{
            display: "flex",
            justifyContent: "flex-end",
            pt: 1.5,
            borderTop: 1,
            borderColor: "divider",
          }}
        >
          <LoadingButton
            type="submit"
            variant="outlined"
            size="small"
            loading={isPending}
            onClick={handleSubmit(onSave)}
          >
            Save
          </LoadingButton>
        </Box>
      )}
    </Box>
  );
}

ConditionalNodeForm.propTypes = {
  nodeId: PropTypes.string.isRequired,
};
