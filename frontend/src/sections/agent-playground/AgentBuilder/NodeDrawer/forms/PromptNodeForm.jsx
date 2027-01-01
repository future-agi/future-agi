import React, { startTransition, useMemo } from "react";
import PropTypes from "prop-types";
import { Alert, Box, Divider } from "@mui/material";
import NodeDrawerFooter from "../NodeDrawerFooter";
import { useFormContext, useWatch } from "react-hook-form";
import { useQueryClient } from "@tanstack/react-query";
import CreateResponseSchema from "src/components/custom-model-options/CreateResponseSchema";
import PromptNameRow from "src/sections/agent-playground/components/PromptNameRow";
import ModelSelectionRow from "src/sections/agent-playground/components/ModelSelectionRow";
import OutputToolsRow from "src/sections/agent-playground/components/OutputToolsRow";
import ModelParametersPopover from "src/sections/agent-playground/components/ModelParametersPopover";
import PromptMessageRow from "../../../components/PromptMessageRow";
import VariableAccessInfo from "../../../components/VariableAccessInfo";
import UnsetVariablesNote from "../../../components/UnsetVariablesNote";
import { enqueueSnackbar } from "notistack";
import { usePromptNodeForm } from "./usePromptNodeForm";
import {
  buildPatchPayload,
  extractVariablesFromContent,
  mapPatchResponseToStoreData,
} from "./promptNodeFormUtils";
import {
  useAgentPlaygroundStore,
  useAgentPlaygroundStoreShallow,
} from "../../../store";
import usePartialNodeUpdate from "../../hooks/usePartialNodeUpdate";
import { useSaveDraftContext } from "../../saveDraftContext";
import useConnectedNodeVariables from "../../../hooks/useConnectedNodeVariables";
import {
  useGetPromptVersionsInfinite,
  useTestNode,
} from "src/api/agent-playground/agent-playground";
import NodeDrawerSkeleton from "../NodeDrawerSkeleton";
import { PORT_DIRECTION } from "../../../utils/constants";
import TestNodePanel from "./TestNodePanel";

export default function PromptNodeForm({ nodeId }) {
  const queryClient = useQueryClient();
  const { handleSubmit, watch, setValue } = useFormContext();
  const templateFormat = watch("templateFormat") || "mustache";
  const {
    control,
    modelConfig,
    isModelSelected,
    isUnsupportedOutputFormat,
    responseFormatMenuItems,
    modelParameters,
    updateSliderParameter,
    updateBooleanParameter,
    updateDropdownParameter,
    updateReasoningSliderParameter,
    updateReasoningDropdownParameter,
    updateShowReasoningProcess,
    showCreateSchema,
    setShowCreateSchema,
    isParamsPopoverOpen,
    paramsAnchorEl,
    handleParamsClick,
    handleParamsClose,
    handleModelChange,
    handleToolsApply,
    buildPayload,
    responseFormatField,
    isLoadingQueries,
  } = usePromptNodeForm();

  const {
    updateNodeData,
    clearSelectedNode,
    clearValidationErrorNode,
    currentAgent,
  } = useAgentPlaygroundStoreShallow((state) => ({
    updateNodeData: state.updateNodeData,
    clearSelectedNode: state.clearSelectedNode,
    clearValidationErrorNode: state.clearValidationErrorNode,
    currentAgent: state.currentAgent,
  }));
  const { partialUpdate, isPending } = usePartialNodeUpdate();
  const { ensureDraft } = useSaveDraftContext();
  const { mutateAsync: testNode } = useTestNode();

  const {
    dropdownOptions,
    validateVariable,
    isLoading: isLoadingVariables,
  } = useConnectedNodeVariables(nodeId);

  // Variables with no value source yet (the validator returns null). Names
  // come from the same extraction the backend uses to create the node's
  // inputs, over all messages at once.
  const messages = useWatch({ name: "messages" });
  const unsetVariables = useMemo(() => {
    if (typeof validateVariable !== "function") return [];
    const content = (messages || []).flatMap((message) =>
      Array.isArray(message?.content) ? message.content : [],
    );
    return extractVariablesFromContent(content, templateFormat).filter(
      (name) => validateVariable(name) === null,
    );
  }, [messages, templateFormat, validateVariable]);

  // Wait for the first answer about the prompt's versions only. The versions of
  // a deleted prompt are refused, and PromptNameRow asks again when it mounts:
  // waiting for that too would never let the form open.
  const promptTemplateId = useWatch({ name: "prompt_template_id" });
  const { isLoading: isLoadingVersions, isFetched: isVersionsAnswered } =
    useGetPromptVersionsInfinite(promptTemplateId);

  const isFormLoading =
    isLoadingQueries ||
    isLoadingVariables ||
    (isLoadingVersions && !isVersionsAnswered);

  // Builds the API-shaped prompt_template payload from the current (possibly
  // unsaved) form values, mirroring what the Save button would PATCH — but
  // this is only ever sent to the test endpoint, never persisted.
  const buildTestPromptTemplate = (data) => {
    const payload = buildPayload(data);
    const nodeUpdate = {
      config: {
        version: data.version,
        prompt_version_id: data.prompt_version_id,
        prompt_template_id: data.prompt_template_id,
        templateFormat: data.templateFormat || "mustache",
        modelConfig: data.modelConfig,
        messages: data.messages,
        payload,
      },
    };
    const existingConfig = useAgentPlaygroundStore
      .getState()
      .nodes.find((n) => n.id === nodeId)?.data?.config;
    return buildPatchPayload(nodeUpdate, existingConfig).prompt_template;
  };

  // Runs the node with its current form values + sample inputs. Never calls
  // ensureDraft/partialUpdate, so it can't create a draft or mutate the
  // saved node — a test run has zero effect on the workflow.
  const handleRunTest = async (inputs) => {
    let testResult = null;
    await handleSubmit(
      async (data) => {
        try {
          const promptTemplate = buildTestPromptTemplate(data);
          testResult = await testNode({
            graphId: currentAgent?.id,
            versionId: currentAgent?.version_id,
            nodeId,
            promptTemplate,
            inputs,
          });
        } catch (error) {
          testResult = {
            status: "FAILED",
            outputs: {},
            error:
              error?.response?.data?.result ||
              error?.message ||
              "Test run failed",
          };
        }
      },
      () => {
        testResult = {
          status: "FAILED",
          outputs: {},
          error: "Fix the highlighted fields before testing.",
        };
      },
    )();
    return testResult;
  };

  const reasoningDropdowns = modelParameters?.reasoning?.dropdowns || [];
  const reasoningEffortIdx = reasoningDropdowns.findIndex(
    (d) => d?.id === "reasoningEffort" || d?.id === "reasoning_effort",
  );
  const reasoningEffortDropdown =
    reasoningEffortIdx >= 0 ? reasoningDropdowns[reasoningEffortIdx] : null;
  const reasoningEffortValue = reasoningEffortDropdown?.value ?? null;
  const reasoningEffortOptions = Array.isArray(reasoningEffortDropdown?.options)
    ? reasoningEffortDropdown.options.map((opt) =>
        typeof opt === "string" ? opt : opt?.value ?? opt?.label,
      )
    : undefined;
  const handleInlineReasoningEffortChange =
    reasoningEffortIdx >= 0
      ? (nextLevel) =>
          updateReasoningDropdownParameter(reasoningEffortIdx, nextLevel)
      : undefined;

  if (isFormLoading) return <NodeDrawerSkeleton />;

  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        gap: 1.25,
        flexGrow: 1,
      }}
    >
      {/* Unsupported output format error */}
      {isUnsupportedOutputFormat && (
        <Alert severity="error" sx={{ mb: 1 }}>
          This prompt uses an unsupported output format. Agent Builder supports
          text prompts; use the response format for JSON output.
        </Alert>
      )}

      {/* Prompt Name Row */}
      <PromptNameRow control={control} />

      {/* Model Selection Row */}
      <ModelSelectionRow
        modelConfig={modelConfig}
        isModelSelected={isModelSelected}
        onModelChange={handleModelChange}
        onParamsClick={handleParamsClick}
        disabled={isUnsupportedOutputFormat}
        reasoningEffort={reasoningEffortValue}
        reasoningLevels={reasoningEffortOptions}
        onReasoningEffortChange={handleInlineReasoningEffortChange}
      />

      {/* Output Type, Tools, and Template Format Row */}
      <OutputToolsRow
        control={control}
        isModelSelected={isModelSelected}
        responseFormatMenuItems={responseFormatMenuItems}
        onCreateSchema={() => setShowCreateSchema(true)}
        modelConfig={modelConfig}
        onToolsApply={handleToolsApply}
        disabled={isUnsupportedOutputFormat}
        templateFormat={templateFormat}
        onTemplateFormatChange={(v) =>
          setValue("templateFormat", v, { shouldDirty: true })
        }
      />

      {/* Model Parameters Popover */}
      <ModelParametersPopover
        open={isParamsPopoverOpen}
        anchorEl={paramsAnchorEl}
        onClose={handleParamsClose}
        modelParameters={modelParameters}
        onSliderChange={updateSliderParameter}
        onBooleanChange={updateBooleanParameter}
        onDropdownChange={updateDropdownParameter}
        onReasoningSliderChange={updateReasoningSliderParameter}
        onReasoningDropdownChange={updateReasoningDropdownParameter}
        onShowReasoningProcessChange={updateShowReasoningProcess}
      />

      <Divider />

      {/* Variable access info */}
      <VariableAccessInfo />

      {/* Messages Section with drag and drop sorting */}
      <Box sx={{ flex: 1, overflowY: "auto", minHeight: 0 }}>
        <PromptMessageRow
          control={control}
          name="messages"
          disabled={false}
          showAddButton={true}
          dropdownOptions={dropdownOptions}
          mentionEnabled
          variableValidator={validateVariable}
          jinjaMode={templateFormat === "jinja"}
        />
      </Box>

      <UnsetVariablesNote names={unsetVariables} />

      {/* Test this node - run with current (possibly unsaved) values */}
      <TestNodePanel
        messages={messages}
        templateFormat={templateFormat}
        onRunTest={handleRunTest}
        disabled={isUnsupportedOutputFormat}
      />

      <NodeDrawerFooter
        isPending={isPending}
        saveDisabled={isUnsupportedOutputFormat}
        onSave={handleSubmit(async (data) => {
          // Check name uniqueness against other nodes
          const storeState = useAgentPlaygroundStore.getState();
          const otherNodes = storeState.nodes.filter((n) => n.id !== nodeId);
          const nameExists = otherNodes.some(
            (n) => n.data?.label === data.name,
          );
          if (nameExists) {
            enqueueSnackbar("A node with this name already exists", {
              variant: "error",
            });
            return;
          }

          // Capture old label before updating for variable propagation
          const currentNode = storeState.nodes.find((n) => n.id === nodeId);
          const oldLabel = currentNode?.data?.label || nodeId;
          const outputLabel = currentNode?.data?.ports?.find(
            (p) => p.direction === PORT_DIRECTION.OUTPUT,
          )?.display_name;
          const newLabel = data.name || nodeId;
          const shouldPropagateRename = oldLabel !== newLabel;
          const shouldPropagateBeforeDraftCreate =
            shouldPropagateRename &&
            (storeState.currentAgent?.is_draft === false ||
              storeState._isDraftCreating);

          const payload = buildPayload(data);
          const nodeUpdate = {
            label: newLabel,
            config: {
              version: data.version,
              prompt_version_id: data.prompt_version_id,
              prompt_template_id: data.prompt_template_id,
              templateFormat: data.templateFormat || "mustache",
              modelConfig: data.modelConfig,
              messages: data.messages,
              payload,
            },
          };

          clearValidationErrorNode(nodeId);
          const prevData = currentNode?.data;
          const graphSnapshot = {
            nodes: [...storeState.nodes],
            edges: [...storeState.edges],
            selectedNode: storeState.selectedNode,
          };

          // Always apply optimistic update first
          updateNodeData(nodeId, nodeUpdate);
          if (shouldPropagateBeforeDraftCreate) {
            useAgentPlaygroundStore
              .getState()
              .propagateVariableRename(
                nodeId,
                oldLabel,
                newLabel,
                outputLabel,
                outputLabel,
              );
          }

          const draftResult = await ensureDraft({ skipDirtyCheck: true });

          if (draftResult === false) {
            useAgentPlaygroundStore
              .getState()
              .restoreGraphSnapshot(graphSnapshot);
            return;
          }

          if (draftResult !== "created") {
            // Already a draft — fire individual PATCH
            let apiResponse;
            try {
              apiResponse = await partialUpdate(nodeId, nodeUpdate);
            } catch {
              if (shouldPropagateBeforeDraftCreate) {
                const currentStore = useAgentPlaygroundStore.getState();
                const originalNodeStillPresent = currentStore.nodes.some(
                  (node) => node.id === nodeId,
                );
                if (originalNodeStillPresent) {
                  currentStore.restoreGraphSnapshot(graphSnapshot);
                }
              } else if (prevData) {
                updateNodeData(nodeId, prevData);
              }
              enqueueSnackbar("Failed to save prompt", { variant: "error" });
              return;
            }

            const storeData = apiResponse
              ? mapPatchResponseToStoreData(apiResponse)
              : nodeUpdate;
            updateNodeData(nodeId, storeData);
          }

          // BOTH paths: propagate label rename
          if (shouldPropagateRename && !shouldPropagateBeforeDraftCreate) {
            startTransition(() => {
              useAgentPlaygroundStore
                .getState()
                .propagateVariableRename(
                  nodeId,
                  oldLabel,
                  newLabel,
                  outputLabel,
                  outputLabel,
                );
            });
          }

          queryClient.invalidateQueries({
            queryKey: ["agent-playground", "node-detail"],
          });
          // The drawer closes on save, so say that the prompt was saved.
          enqueueSnackbar("Prompt saved", { variant: "success" });
          clearSelectedNode();
        })}
        saveLabel="Save prompt"
      />

      {/* Create Response Schema Modal */}
      <CreateResponseSchema
        open={showCreateSchema}
        onClose={() => {
          setShowCreateSchema(false);
        }}
        setValue={(value) => {
          responseFormatField.onChange(value);
        }}
      />
    </Box>
  );
}

PromptNodeForm.propTypes = {
  nodeId: PropTypes.string.isRequired,
};
