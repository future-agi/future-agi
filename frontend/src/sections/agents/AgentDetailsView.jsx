import { Box, Button, Stack } from "@mui/material";
import React, { useEffect, useMemo, useRef, useState } from "react";
import VersionDetails from "src/sections/agents/VersionDetails/VersionDetails";
import VersionManagement from "src/sections/agents/VersionManagement/VersionManagement";
import {
  Link as RouterLink,
  useLocation,
  useNavigate,
  useParams,
} from "react-router";
import VersionsListSkeleton from "./skeletons/VersionsListSkeleton";
import { AgentDropdown } from "./VersionDetails/AgentDropdown";
import Iconify from "src/components/iconify";
import { useSelectedVersion } from "./useSelectedVersion";
import { useAgentDefinitionVersions } from "src/api/agent-definition/agent-definition-version";
import { useAgentDetail } from "src/api/agents/agentDetail";
import ErrorState from "src/components/error-state";
import SvgColor from "src/components/svg-color";
import { CONNECTED_AGENTS_PATH } from "src/sections/agent-playground/agentsTabs";
import CreateAgentScenarioHelp from "./CreateAgentScenarioHelp";

const AgentDetailsView = () => {
  const { agentDefinitionId } = useParams();
  const navigate = useNavigate();
  const { pathname, state } = useLocation();
  const [openScenarioHelp, setOpenScenarioHelp] = useState(false);
  const isNewAgentRef = useRef(state?.newAgent);

  const {
    data,
    fetchNextPage,
    hasNextPage,
    isFetchingNextPage,
    isLoading,
    isError,
    refetch,
  } = useAgentDefinitionVersions({ selectedAgentId: agentDefinitionId });
  const agent = useAgentDetail(agentDefinitionId);
  // Retrying can't bring back an agent that is gone or in another workspace.
  const agentNotFound = !agent.data && agent.error?.statusCode === 404;

  // To access the flattened results:
  const versions = useMemo(
    () => data?.pages?.flatMap((page) => page?.results) ?? [],
    [data],
  );

  const [selectedVersion, setSelectedVersion] = useSelectedVersion(
    agentDefinitionId,
    versions,
  );

  useEffect(() => {
    if (isNewAgentRef.current) {
      const timer = setTimeout(() => {
        setOpenScenarioHelp(true);
      }, 4000);

      return () => clearTimeout(timer);
    }
  }, []);

  const handleBack = () => {
    const pathSplit = pathname?.split("/");
    navigate(pathSplit?.slice(0, -1).join("/"));
  };

  return (
    <Box
      display="flex"
      flexDirection="column"
      height="100vh" // full page height
      bgcolor="background.neutral"
    >
      {/* Breadcrumbs header */}
      <Box bgcolor="background.paper">
        <Box
          p={2}
          display={"flex"}
          gap={2}
          justifyContent={"space-between"}
          flexDirection={"row"}
        >
          <Stack gap={2} direction={"row"}>
            <Button
              startIcon={
                <Iconify
                  icon="solar:alt-arrow-left-linear"
                  width={14}
                  height={14}
                  color={"text.primary"}
                />
              }
              onClick={handleBack}
              variant="outlined"
              sx={{
                color: "text.primary",
                borderColor: "action.selected",
              }}
            >
              Back
            </Button>
            <AgentDropdown />
          </Stack>

          {!agentNotFound && (
            <Button
              size="small"
              variant="outlined"
              color="primary"
              onClick={() => setOpenScenarioHelp(true)}
              sx={{ flexShrink: 0 }}
              startIcon={
                <SvgColor
                  src="/assets/icons/ic_add.svg"
                  width="14px"
                  sx={{ bgcolor: "primary.main" }}
                />
              }
            >
              Create scenarios
            </Button>
          )}
        </Box>
      </Box>
      {agentNotFound ? (
        <Box bgcolor="background.paper" flex={1} overflow="auto">
          <ErrorState
            title="Agent not found"
            detail="It may have been deleted, or it belongs to another workspace."
            action={
              <Button
                component={RouterLink}
                to={CONNECTED_AGENTS_PATH}
                size="small"
                variant="outlined"
                color="inherit"
              >
                Back to agents
              </Button>
            }
          />
        </Box>
      ) : (
        <>
          <Box display="flex" flex={1} overflow="hidden">
            <Box
              maxWidth={"233px"}
              borderRight="1px solid"
              borderColor="divider"
              overflow="hidden"
              bgcolor="background.paper"
            >
              {isLoading ? (
                <VersionsListSkeleton />
              ) : (
                <VersionManagement
                  key={agentDefinitionId}
                  agentId={agentDefinitionId}
                  connected={!!agent.data?.connected}
                  fetchNextVersions={fetchNextPage}
                  hasNextVersions={hasNextPage}
                  isFetchingNextVersions={isFetchingNextPage}
                  versions={versions}
                  selectedVersion={selectedVersion}
                  onVersionChange={setSelectedVersion}
                />
              )}
            </Box>
            <Box bgcolor={"background.paper"} flex={4} overflow="auto">
              {isError && !selectedVersion ? (
                <ErrorState
                  title="Could not load this agent's versions"
                  detail="Try again in a moment."
                  onRetry={refetch}
                />
              ) : (
                <VersionDetails
                  key={agentDefinitionId}
                  versionId={selectedVersion}
                  onVersionChange={setSelectedVersion}
                />
              )}
            </Box>
          </Box>
          <CreateAgentScenarioHelp
            open={openScenarioHelp}
            onClose={() => {
              isNewAgentRef.current = false;
              setOpenScenarioHelp(false);
            }}
          />
        </>
      )}
    </Box>
  );
};

export default AgentDetailsView;
