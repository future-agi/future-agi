import { Box, Button, Chip, Skeleton, Stack, Typography } from "@mui/material";
import React from "react";
import BackButton from "../../develop-detail/Common/BackButton";
import { useNavigate, useLocation } from "react-router";
import AgentName from "./AgentName";
import {
  useAgentPlaygroundStoreShallow,
  useWorkflowRunStoreShallow,
} from "../store";
import { DraftBadge } from "src/sections/workbench/createPrompt/SharedStyledComponents";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import { ShowComponent } from "../../../components/show/ShowComponent";
import useDraftConfirmation from "../hooks/useDraftConfirmation";
import useCanEditAgent from "../hooks/useCanEditAgent";
import { validateGraphForSave } from "../utils/workflowValidation";
import { VERSION_STATUS } from "../utils/constants";
import { enqueueSnackbar } from "notistack";

export default function Header() {
  const navigate = useNavigate();
  const location = useLocation();
  const { isDraft } = useDraftConfirmation();
  const { canEditAgent } = useCanEditAgent();
  const isBuilderTab = location.pathname.endsWith("/build");
  const { isRunning, openExecutionStopDialog } = useWorkflowRunStoreShallow(
    (s) => ({
      isRunning: s.isRunning,
      openExecutionStopDialog: s.openExecutionStopDialog,
    }),
  );
  const {
    currentAgent,
    setOpenSaveAgentDialog,
    nodes,
    edges,
    isGraphReady,
    setValidationErrorNodeIds,
    clearValidationErrors,
  } = useAgentPlaygroundStoreShallow((s) => ({
    currentAgent: s.currentAgent,
    setOpenSaveAgentDialog: s.setOpenSaveAgentDialog,
    nodes: s.nodes,
    edges: s.edges,
    isGraphReady: s.isGraphReady,
    setValidationErrorNodeIds: s.setValidationErrorNodeIds,
    clearValidationErrors: s.clearValidationErrors,
  }));

  const handleSaveClick = () => {
    clearValidationErrors();
    const result = validateGraphForSave(nodes, edges);
    if (!result.valid) {
      if (result.invalidNodeIds.length > 0) {
        setValidationErrorNodeIds(result.invalidNodeIds);
      }
      const message = result.hasCycle
        ? result.errors[0].message
        : result.invalidNodeIds.length === 1
          ? "Node not configured"
          : `${result.invalidNodeIds.length} nodes are not configured`;
      enqueueSnackbar(message, { variant: "error" });
      return;
    }
    setOpenSaveAgentDialog(true);
  };

  return (
    <Stack
      direction={"row"}
      justifyContent={"space-between"}
      alignItems={"center"}
      flexWrap={"wrap"}
      gap={1.5}
      sx={{
        padding: 1.75,
        width: "100%",
        maxWidth: "100%",
        boxSizing: "border-box",
      }}
    >
      <Stack
        direction={"row"}
        gap={1.5}
        alignItems={"center"}
        flexWrap={"wrap"}
        sx={{ minWidth: 0, flex: "1 1 auto" }}
      >
        <BackButton
          onBack={() => {
            if (isRunning) {
              openExecutionStopDialog(() => navigate(-1));
              return;
            }
            navigate(-1);
          }}
        />
        {currentAgent?.name ? (
          <AgentName currentAgent={currentAgent} />
        ) : (
          <Skeleton animation="pulse" variant="text" width={100} height={42} />
        )}
        {/* Design system tag: a neutral label for what this is (purple is
            reserved for the main action and AI suggestions). */}
        <Box
          sx={{
            height: 20,
            px: 0.75,
            borderRadius: "4px",
            bgcolor: "action.selected",
            display: "inline-flex",
            alignItems: "center",
          }}
        >
          <Typography
            sx={{ fontSize: 10, lineHeight: "14px", fontWeight: 500 }}
            color="text.secondary"
          >
            Agent
          </Typography>
        </Box>
        {currentAgent?.version_name ? (
          <Typography
            sx={{
              flexShrink: 0,
            }}
            typography={"s2"}
            fontWeight={"fontWeightRegular"}
            color={"text.disabled"}
          >
            {currentAgent.version_name}
          </Typography>
        ) : (
          <Skeleton variant="text" width={80} height={24} />
        )}
        <ShowComponent condition={currentAgent?.is_draft}>
          <DraftBadge>Draft</DraftBadge>
        </ShowComponent>
        <ShowComponent
          condition={
            !currentAgent?.is_draft &&
            currentAgent?.version_status === VERSION_STATUS.INACTIVE
          }
        >
          <CustomTooltip
            show
            type=""
            size="small"
            title="Another version of this agent is active. Runs use the active version."
            arrow
          >
            <Chip size="small" variant="soft" label="Inactive version" />
          </CustomTooltip>
        </ShowComponent>
      </Stack>
      <Stack
        direction={"row"}
        gap={1.5}
        alignItems={"center"}
        sx={{ flexShrink: 0, ml: "auto" }}
      >
        {/* TODO: Uncomment when agent playground docs URL is available
        <Button
          variant="text"
          size="medium"
          sx={{
            color: "text.primary",
          }}
          startIcon={<SvgColor src="/assets/icons/ic_docs_single.svg" />}
          component="a"
          href="https://docs.futureagi.com/docs/prompt"
          target="_blank"
        >
          Docs
        </Button>
        */}
        <CustomTooltip
          show={!canEditAgent}
          type=""
          size="small"
          title="You don't have permission to edit this agent."
          arrow
        >
          <span>
            <Button
              disabled={
                !canEditAgent ||
                !isDraft ||
                !isBuilderTab ||
                isRunning ||
                !isGraphReady
              }
              size="small"
              variant="contained"
              color="primary"
              onClick={handleSaveClick}
            >
              Save Agent
            </Button>
          </span>
        </CustomTooltip>
      </Stack>
    </Stack>
  );
}
