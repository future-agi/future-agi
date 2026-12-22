import React, { useEffect } from "react";
import ModalWrapper from "../../../components/ModalWrapper/ModalWrapper";
import { useAgentPlaygroundStoreShallow } from "../store";
import { z } from "zod";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import FormTextFieldV2 from "src/components/FormTextField/FormTextFieldV2";
import { Stack } from "@mui/material";
import { useQueryClient } from "@tanstack/react-query";
import { useSaveDraftVersion } from "src/api/agent-playground/agent-playground";
import { enqueueSnackbar } from "notistack";
import { buildVersionPayload } from "../utils/versionPayloadUtils";
import { VERSION_STATUS } from "../utils/constants";
import { validateGraphForSave } from "../utils/workflowValidation";
import useWorkflowExecution from "../hooks/useWorkflowExecution";
import useCanEditAgent from "../hooks/useCanEditAgent";
import useVersionDiff from "../hooks/useVersionDiff";
import VersionDiffTabs from "./VersionDiffTabs";
import { buildAgentDefinitionFileName } from "../utils/saveAgentDiff";

// A draft is compared with the version it was created from; any other
// version with itself (saving it changes nothing).
const saveBaseline = (detail) =>
  detail.status === VERSION_STATUS.DRAFT
    ? detail.base_version?.id ?? null
    : detail.id;

const formSchema = z.object({
  versionName: z.string().min(1, "Version name is required"),
  commitMessage: z.string().optional().default(""),
});

export default function SaveAgentDialog() {
  const {
    openSaveAgentDialog,
    setOpenSaveAgentDialog,
    currentAgent,
    nodes,
    edges,
    updateVersion,
    loadVersion,
    setValidationErrorNodeIds,
    clearValidationErrors,
    pendingRunAfterSave,
    setPendingRunAfterSave,
  } = useAgentPlaygroundStoreShallow((state) => ({
    openSaveAgentDialog: state.openSaveAgentDialog,
    setOpenSaveAgentDialog: state.setOpenSaveAgentDialog,
    currentAgent: state.currentAgent,
    nodes: state.nodes,
    edges: state.edges,
    updateVersion: state.updateVersion,
    loadVersion: state.loadVersion,
    setValidationErrorNodeIds: state.setValidationErrorNodeIds,
    clearValidationErrors: state.clearValidationErrors,
    pendingRunAfterSave: state.pendingRunAfterSave,
    setPendingRunAfterSave: state.setPendingRunAfterSave,
  }));
  const { runWorkflow } = useWorkflowExecution();
  const { canEditAgent } = useCanEditAgent();
  const form = useForm({
    resolver: zodResolver(formSchema),
    defaultValues: {
      versionName: currentAgent?.version_name || "",
      commitMessage: "",
    },
  });

  const {
    control,
    handleSubmit,
    formState: { isValid },
    reset,
    getValues,
  } = form;

  useEffect(() => {
    reset({
      versionName: currentAgent?.version_name || "",
      commitMessage: "",
    });
  }, [currentAgent, reset]);

  const queryClient = useQueryClient();

  const {
    state: diffState,
    diff: saveDiff,
    retry: retryDiff,
  } = useVersionDiff({
    graphId: currentAgent?.id,
    headVersionId: currentAgent?.version_id,
    baseVersion: saveBaseline,
    enabled: openSaveAgentDialog,
  });
  const fileName = buildAgentDefinitionFileName(currentAgent?.name);

  const { mutate: saveAgent, isPending: isSavingAgent } = useSaveDraftVersion({
    onSuccess: (data) => {
      const result = data.data.result;
      // Reload canvas so node IDs sync with backend UUIDs
      loadVersion(result);
      // Update store: mark as active (not draft) + sync URL via history.replaceState
      updateVersion(result.id, result.version_number, {
        is_draft: false,
        version_status: VERSION_STATUS.ACTIVE,
      });
      queryClient.invalidateQueries({
        queryKey: ["agent-playground", "graph-versions", currentAgent?.id],
      });
      queryClient.invalidateQueries({
        queryKey: [
          "agent-playground",
          "version-detail",
          currentAgent?.id,
          currentAgent?.version_id,
        ],
      });
      queryClient.invalidateQueries({
        queryKey: ["agent-playground", "graph", currentAgent?.id],
      });
      queryClient.invalidateQueries({
        queryKey: ["prompt-versions-infinite"],
      });
      queryClient.invalidateQueries({
        queryKey: ["prompt-version-detail"],
      });
      setOpenSaveAgentDialog(false);
      reset({
        versionName: `Version ${result.version_number}` || "",
        commitMessage: "",
      });
      if (pendingRunAfterSave) {
        setPendingRunAfterSave(false);
        runWorkflow();
      }
    },
    onError: (error) => {
      const errorMessage =
        typeof error?.result === "string"
          ? error.result
          : "Failed to save agent version";
      enqueueSnackbar(errorMessage, { variant: "error" });
      if (pendingRunAfterSave) {
        setPendingRunAfterSave(false);
      }
    },
  });

  const handleSaveAgent = () => {
    if (!canEditAgent) return;
    clearValidationErrors();

    const validationResult = validateGraphForSave(nodes, edges);

    if (!validationResult.valid) {
      if (validationResult.invalidNodeIds.length > 0) {
        setValidationErrorNodeIds(validationResult.invalidNodeIds);
      }

      setOpenSaveAgentDialog(false);

      const message = validationResult.hasCycle
        ? validationResult.errors[0].message
        : validationResult.invalidNodeIds.length === 1
          ? "Node not configured"
          : `${validationResult.invalidNodeIds.length} nodes are not configured`;

      enqueueSnackbar(message, { variant: "error" });
      return;
    }

    const { commitMessage } = getValues();
    const isDraft = currentAgent?.is_draft ?? true;

    const payload = isDraft
      ? {
          status: VERSION_STATUS.ACTIVE,
          ...(commitMessage && { commit_message: commitMessage }),
        }
      : buildVersionPayload(nodes, edges, {
          status: VERSION_STATUS.ACTIVE,
          commitMessage,
        });

    saveAgent({
      graphId: currentAgent?.id,
      versionId: currentAgent?.version_id,
      payload,
    });
  };

  const agentTitle = currentAgent?.name
    ? `Save ${currentAgent.name} agent`
    : "Save Agent";

  return (
    <ModalWrapper
      open={openSaveAgentDialog}
      onClose={() => {
        setPendingRunAfterSave(false);
        setOpenSaveAgentDialog(false);
      }}
      title={agentTitle}
      subTitle="Review the details below, and save the agent."
      actionBtnTitle={pendingRunAfterSave ? "Save & Run" : "Save agent"}
      actionBtnProps={{
        size: "small",
        onClick: handleSaveAgent,
      }}
      cancelBtnProps={{
        size: "small",
      }}
      actionBtnSx={{
        minWidth: "90px",
      }}
      cancelBtnSx={{
        minWidth: "90px",
      }}
      isValid={isValid}
      isLoading={isSavingAgent}
      modalWidth="100%"
      paperSx={{ maxWidth: 920 }}
    >
      <form noValidate onSubmit={handleSubmit(handleSaveAgent)}>
        <Stack direction="column" gap={2}>
          <FormTextFieldV2
            label="Version"
            fieldName="versionName"
            control={control}
            size="small"
            fullWidth
            required
            disabled
          />
          <FormTextFieldV2
            label="Commit message"
            fieldName="commitMessage"
            control={control}
            size="small"
            fullWidth
            disabled={isSavingAgent}
          />
          {openSaveAgentDialog ? (
            <VersionDiffTabs
              state={diffState}
              diff={saveDiff}
              fileName={fileName}
              onRetry={retryDiff}
              modifiedTitle="Modified (current draft)"
            />
          ) : null}
        </Stack>
        {/* Hidden submit button to enable Enter key submission */}
        <button type="submit" style={{ display: "none" }} />
      </form>
    </ModalWrapper>
  );
}
