import React, { useEffect } from "react";
import {
  Outlet,
  useNavigate,
  useParams,
  useSearchParams,
} from "react-router-dom";
import Header from "./components/Header";
import { Box, Divider, IconButton } from "@mui/material";
import ErrorState from "src/components/error-state";
import Iconify from "src/components/iconify";
import { LoadingScreen } from "src/components/loading-screen";
import AgentPlayGroundTabs from "./components/AgentPlayGroundTabs";
import VersionLoadError from "./components/VersionLoadError";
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
import { getInlineLoadErrorMessage } from "src/utils/errorUtils";
import { PLAYGROUND_AGENTS_PATH } from "./agentsTabs";
import { VERSION_STATUS } from "./utils/constants";
import { parseUrlVersionId } from "./utils/parseUrlVersionId";
import usePrefillRowVariables from "./hooks/usePrefillRowVariables";

const TabContentLoader = () => (
  <LoadingScreen variant="orbit" sx={{ minHeight: "60vh" }} />
);

const AgentPlaygroundView = React.memo(function AgentPlaygroundView() {
  const { agentId } = useParams();
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const rawUrlVersion = searchParams.get("version");
  // Guard against literal "undefined"/"null" or blank values in URL
  const urlVersionId = parseUrlVersionId(rawUrlVersion);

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
    isError: isGraphError,
    error: graphError,
    refetch: refetchGraph,
    isRefetching: isGraphRefetching,
  } = useGetGraphDetail(agentId, {
    enabled: !!agentId && !currentAgent,
    meta: { errorHandled: true },
  });

  // Fetch version detail when URL points to a specific version (needed for correct isDraft/versionName)
  const shouldFetchUrlVersion = !!agentId && !!urlVersionId && !currentAgent;
  const {
    data: urlVersionData,
    isError: isVersionError,
    error: versionError,
    refetch: refetchVersion,
    isRefetching: isVersionRefetching,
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
      // No valid URL version — use active version and sync URL only when present
      setCurrentAgent({
        ...agentData,
      });
      const activeVersionId = parseUrlVersionId(agentData.version_id);
      if (activeVersionId) {
        if (rawUrlVersion !== activeVersionId) {
          const nextParams = new URLSearchParams(searchParams);
          nextParams.set("version", activeVersionId);
          setSearchParams(nextParams, { replace: true });
        }
      } else if (searchParams.has("version")) {
        const nextParams = new URLSearchParams(searchParams);
        nextParams.delete("version");
        setSearchParams(nextParams, { replace: true });
      }
    }
  }, [
    agentData,
    currentAgent,
    urlVersionId,
    urlVersionData,
    rawUrlVersion,
    searchParams,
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

  const handleBack = () => navigate(PLAYGROUND_AGENTS_PATH);

  if (isGraphError && !currentAgent) {
    return (
      <Box sx={{ p: 2, flex: 1, display: "flex", flexDirection: "column" }}>
        <Box>
          <IconButton size="small" onClick={handleBack} aria-label="Back">
            <Iconify icon="solar:alt-arrow-left-linear" width={18} />
          </IconButton>
        </Box>
        <ErrorState
          role="alert"
          title="Couldn't load this agent"
          detail={getInlineLoadErrorMessage(
            graphError,
            "Try again in a moment.",
          )}
          onRetry={() => {
            refetchGraph();
            if (shouldFetchUrlVersion && isVersionError) {
              refetchVersion();
            }
          }}
          retrying={isGraphRefetching}
          sx={{ height: "auto", py: 8 }}
        />
      </Box>
    );
  }

  if (
    shouldFetchUrlVersion &&
    isVersionError &&
    !urlVersionData &&
    !currentAgent
  ) {
    const activeVersionId = parseUrlVersionId(agentData?.version_id);
    const canOpenActiveVersion = Boolean(
      activeVersionId && activeVersionId !== urlVersionId,
    );
    const handleOpenActiveVersion = () => {
      const nextParams = new URLSearchParams(searchParams);
      nextParams.set("version", activeVersionId);
      setSearchParams(nextParams, { replace: true });
    };

    return (
      <Box sx={{ p: 2, flex: 1, display: "flex", flexDirection: "column" }}>
        <Box>
          <IconButton size="small" onClick={handleBack} aria-label="Back">
            <Iconify icon="solar:alt-arrow-left-linear" width={18} />
          </IconButton>
        </Box>
        <VersionLoadError
          error={versionError}
          onRetry={() => refetchVersion()}
          retrying={isVersionRefetching}
          onOpenActiveVersion={
            canOpenActiveVersion ? handleOpenActiveVersion : undefined
          }
          sx={{ height: "auto", py: 8 }}
        />
      </Box>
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
