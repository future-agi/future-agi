import React, { useEffect } from "react";
import { Outlet, useParams, useSearchParams } from "react-router-dom";
import Header from "./components/Header";
import { Divider, Box } from "@mui/material";
import { LoadingScreen } from "src/components/loading-screen";
import AgentLoadError from "./components/AgentLoadError";
import AgentPlayGroundTabs from "./components/AgentPlayGroundTabs";
import DraftConfirmationDialog from "./components/DraftConfirmationDialog";
import SaveAgentDialog from "./components/SaveAgentDialog";
import ExecutionStopDialog from "./components/ExecutionStopDialog";
import {
  resetAgentPlaygroundStore,
  useAgentPlaygroundStoreShallow,
  resetGlobalVariablesDrawerStore,
  resetWorkflowRunStore,
  resetTemplateLoadingStore,
} from "./store";
// import { useDraftConfirmation } from "./hooks/useDraftConfirmation";
// import { useBeforeUnload } from "src/hooks/useBeforeUnload";
import {
  useGetGraphDetail,
  useGetVersionDetail,
} from "src/api/agent-playground/agent-playground";
import { VERSION_STATUS } from "./utils/constants";
import usePrefillRowVariables from "./hooks/usePrefillRowVariables";

const TabContentLoader = () => (
  <LoadingScreen variant="orbit" sx={{ minHeight: "60vh" }} />
);

const AgentPlaygroundView = React.memo(function AgentPlaygroundView() {
  const { agentId } = useParams();
  const [searchParams, setSearchParams] = useSearchParams();
  const rawUrlVersion = searchParams.get("version");
  // Guard against literal "undefined" string in URL
  const urlVersionId =
    rawUrlVersion && rawUrlVersion !== undefined ? rawUrlVersion : null;

  const { currentAgent, setCurrentAgent } = useAgentPlaygroundStoreShallow(
    (s) => ({
      currentAgent: s.currentAgent,
      setCurrentAgent: s.setCurrentAgent,
    }),
  );

  // Check if current agent is a draft for beforeunload warning
  // const { isDraft } = useDraftConfirmation();
  // useBeforeUnload(
  //   isDraft,
  //   "You have unsaved changes. Are you sure you want to leave?",
  // );

  // Fetch graph detail only when navigating directly (e.g. row click from list).
  // When coming from create, currentAgent is already set in the store so this is skipped.
  const {
    data: agentData,
    error: agentError,
    refetch: refetchAgent,
  } = useGetGraphDetail(agentId, {
    enabled: !!agentId && !currentAgent,
    // A failed read has its own screen below, so it raises no toast.
    meta: { errorHandled: true },
  });

  // Fetch version detail when URL points to a specific version (needed for correct isDraft/versionName)
  const shouldFetchUrlVersion = !!agentId && !!urlVersionId && !currentAgent;
  const {
    data: urlVersionData,
    error: urlVersionError,
    refetch: refetchUrlVersion,
  } = useGetVersionDetail(agentId, urlVersionId, {
    enabled: shouldFetchUrlVersion,
    meta: { errorHandled: true },
  });

  // ONE-TIME initial setup — once currentAgent is set, this never runs again.
  // AgentBuilder owns all subsequent version changes via store.updateVersion().
  useEffect(() => {
    if (!agentData || currentAgent) return;

    if (urlVersionId) {
      // Wait for version detail to arrive for correct metadata
      if (!urlVersionData) return;
      setCurrentAgent({
        ...agentData,
        version_id: urlVersionId,
        version_name: `Version ${urlVersionData.version_number}`,
        is_draft: urlVersionData.status === VERSION_STATUS.DRAFT,
        version_status: urlVersionData.status,
      });
    } else {
      // No URL version — use active version and sync URL
      setCurrentAgent({
        ...agentData,
      });
      setSearchParams({ version: agentData.version_id }, { replace: true });
    }
  }, [
    agentData,
    currentAgent,
    urlVersionId,
    urlVersionData,
    setCurrentAgent,
    setSearchParams,
  ]);

  // Opened from an experiment row: put that row's variables in the playground.
  usePrefillRowVariables(agentId, currentAgent?.version_id ?? urlVersionId);

  useEffect(() => {
    return () => {
      resetAgentPlaygroundStore();
      resetGlobalVariablesDrawerStore();
      resetWorkflowRunStore();
      resetTemplateLoadingStore();
    };
  }, []);

  // Without its agent the builder would wait forever.
  if (!currentAgent && !agentData && agentError) {
    return <AgentLoadError error={agentError} onRetry={refetchAgent} />;
  }
  if (
    !currentAgent &&
    agentData &&
    urlVersionId &&
    !urlVersionData &&
    urlVersionError
  ) {
    return (
      <AgentLoadError
        version
        agentId={agentId}
        error={urlVersionError}
        onRetry={refetchUrlVersion}
      />
    );
  }

  return (
    <>
      <Header />
      <Divider />
      <Box
        sx={{
          px: 2,
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        <AgentPlayGroundTabs />
      </Box>
      <Box sx={{ flex: 1, overflow: "auto" }}>
        <React.Suspense fallback={<TabContentLoader />}>
          <Outlet />
        </React.Suspense>
      </Box>
      {/* Global dialogs */}
      <DraftConfirmationDialog />
      <SaveAgentDialog />
      <ExecutionStopDialog />
    </>
  );
});

AgentPlaygroundView.displayName = "AgentPlaygroundView";
export default AgentPlaygroundView;
