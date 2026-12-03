import { useMemo, useState } from "react";
import { Link as RouterLink, useNavigate } from "react-router-dom";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import {
  Alert,
  Box,
  Button,
  ButtonBase,
  CircularProgress,
  DialogContent,
  DialogTitle,
  Divider,
  Stack,
  Typography,
} from "@mui/material";
import { LoadingButton } from "@mui/lab";
import Iconify from "src/components/iconify";
import { ClosableDialog } from "src/components/custom-dialog";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import ErrorState from "src/components/error-state";
import { useDebounce } from "src/hooks/use-debounce";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import axios, { endpoints } from "src/utils/axios";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import { useConnectedAgents } from "src/api/agents/connectedAgents";
import { agentDetailQueryKey } from "src/api/agents/agentDetail";
import { projectDetailQueryKey } from "src/api/project/project-detail";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import {
  CONNECT_AGENT_PATH,
  CONNECTED_AGENTS_PATH,
} from "src/sections/agent-playground/agentsTabs";
import { sourceLabel } from "src/sections/agent-playground/connected/connectedAgentLabels";
import {
  type ConnectedAgentRow,
  type LinkedAgentRef,
  rankAgentsForProject,
} from "./projectAgentMatch";

export interface ProjectAgentLinkProps {
  projectId: string;
  projectName?: string;
  linkedAgent: LinkedAgentRef | null;
}

const PICKER_PAGE_SIZE = 100;

export default function ProjectAgentLink({
  projectId,
  projectName,
  linkedAgent,
}: ProjectAgentLinkProps) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const auth = useSafeAuthContext();
  const [open, setOpen] = useState(false);
  const [search, setSearch] = useState("");
  const [pickedId, setPickedId] = useState<string | null>(null);
  const [linkError, setLinkError] = useState<string | null>(null);

  const debouncedSearch = useDebounce(search.trim(), 300);
  const displayName = projectName?.trim() || "this project";

  const role = (auth as { role?: string })?.role;
  const canLink = role
    ? Boolean(RolePermission.SIMULATION_AGENT[PERMISSIONS.UPDATE][role])
    : !auth?.authenticated;

  const { data, isLoading, isError, refetch } = useConnectedAgents(
    {
      page: 0,
      pageSize: PICKER_PAGE_SIZE,
      search: debouncedSearch,
      filters: null,
    },
    { enabled: open },
  );

  const ranked = useMemo(
    () =>
      rankAgentsForProject(
        (data?.items ?? []) as ConnectedAgentRow[],
        displayName,
      ),
    [data?.items, displayName],
  );

  const totalAgents = data?.total ?? 0;
  const pickedRow = useMemo(
    () => ranked.find((row) => row.agent.id === pickedId) ?? null,
    [ranked, pickedId],
  );
  const previousProject =
    pickedRow?.agent.observeProject &&
    pickedRow.agent.observeProject.id !== projectId
      ? pickedRow.agent.observeProject
      : null;

  const linkMutation = useMutation({
    meta: { errorHandled: true },
    mutationFn: (agentId: string) =>
      axios.put(endpoints.agentDefinitions.edit(agentId), {
        production_project_id: projectId,
      }),
    onSuccess: async (_res, agentId) => {
      const targetName = pickedRow?.agent.name || "agent";
      setOpen(false);
      setPickedId(null);
      setSearch("");
      setLinkError(null);
      await Promise.all([
        queryClient.invalidateQueries({
          queryKey: projectDetailQueryKey(projectId),
        }),
        queryClient.invalidateQueries({ queryKey: ["observe-projects"] }),
        queryClient.invalidateQueries({ queryKey: ["project-list"] }),
        queryClient.invalidateQueries({ queryKey: ["agents", "connected"] }),
        queryClient.invalidateQueries({
          queryKey: agentDetailQueryKey(agentId),
        }),
      ]);
      enqueueSnackbar(`${displayName} is linked to ${targetName}.`, {
        variant: "success",
      });
    },
    onError: (err) => {
      setLinkError(errorMessage(err) || "Couldn't link that agent.");
    },
  });

  if (!projectId) return null;

  if (linkedAgent) {
    return (
      <ButtonBase
        component={RouterLink}
        to={`${CONNECTED_AGENTS_PATH}/${linkedAgent.id}`}
        title={`Agent: ${linkedAgent.name}`}
        sx={{
          display: "inline-flex",
          alignItems: "center",
          gap: 0.75,
          px: 1,
          height: 30,
          borderRadius: 1,
          typography: "s1",
          color: "text.secondary",
          flexShrink: 0,
          whiteSpace: "nowrap",
          maxWidth: 280,
          textDecoration: "none",
          "&:hover": { bgcolor: "action.hover" },
        }}
      >
        <Iconify
          icon="solar:link-minimalistic-2-linear"
          width={14}
          sx={{ flexShrink: 0 }}
        />
        <Box component="span" sx={{ flexShrink: 0 }}>
          Agent:
        </Box>
        <Box
          component="span"
          sx={{
            color: "text.primary",
            fontWeight: 500,
            minWidth: 0,
            overflow: "hidden",
            textOverflow: "ellipsis",
          }}
        >
          {linkedAgent.name}
        </Box>
      </ButtonBase>
    );
  }

  const handleOpen = () => {
    setPickedId(null);
    setLinkError(null);
    setOpen(true);
  };

  const handleClose = () => {
    if (linkMutation.isPending) return;
    setOpen(false);
    setPickedId(null);
    setSearch("");
    setLinkError(null);
  };

  const handleConnectNew = () => {
    setOpen(false);
    navigate(
      `${CONNECT_AGENT_PATH}?${new URLSearchParams({ projectId }).toString()}`,
    );
  };

  const handleConfirmLink = () => {
    if (!pickedRow || linkMutation.isPending) return;
    setLinkError(null);
    linkMutation.mutate(pickedRow.agent.id);
  };

  return (
    <>
      <Stack
        direction="row"
        alignItems="center"
        spacing={0.75}
        sx={{
          typography: "s1",
          color: "text.secondary",
          px: 1,
          flexShrink: 0,
          whiteSpace: "nowrap",
        }}
      >
        <Iconify
          icon="solar:link-broken-minimalistic-linear"
          width={14}
          sx={{ flexShrink: 0 }}
        />
        <Box component="span">Agent: not linked</Box>
        {canLink && (
          <>
            <Box component="span" sx={{ color: "text.disabled" }}>
              ·
            </Box>
            <ButtonBase
              onClick={handleOpen}
              sx={{
                typography: "s1",
                fontWeight: 500,
                color: "primary.main",
                borderRadius: 0.5,
                "&:hover": { textDecoration: "underline" },
              }}
            >
              Link an agent
            </ButtonBase>
          </>
        )}
      </Stack>

      <ClosableDialog
        open={open}
        onClose={handleClose}
        fullWidth
        maxWidth="sm"
        PaperProps={{
          sx: {
            borderRadius: 2,
            bgcolor: "background.paper",
            backgroundImage: "none",
            border: "1px solid",
            borderColor: "divider",
          },
        }}
      >
        <DialogTitle sx={{ pb: 1, typography: "m1" }}>
          {`Link an agent to ${displayName}`}
        </DialogTitle>
        <DialogContent sx={{ pt: 0 }}>
          <Typography
            sx={{ typography: "s3", color: "text.secondary", mb: 1.5 }}
          >
            {`Pick the agent that sends ${displayName}'s traces.`}
          </Typography>

          {(totalAgents > 5 || search.length > 0) && (
            <FormSearchField
              searchQuery={search}
              onChange={(e) => {
                setSearch(e.target.value);
                setLinkError(null);
              }}
              size="small"
              placeholder="Search your agents"
              fullWidth
              sx={{ mb: 1.5 }}
            />
          )}

          {isLoading ? (
            <Stack
              alignItems="center"
              justifyContent="center"
              spacing={1}
              sx={{ py: 4 }}
            >
              <CircularProgress size={20} />
              <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                Loading agents...
              </Typography>
            </Stack>
          ) : isError ? (
            <ErrorState
              title="Couldn't load your agents"
              onRetry={() => refetch()}
            />
          ) : ranked.length === 0 ? (
            <Box
              sx={{
                py: 3,
                px: 2,
                textAlign: "center",
                border: "1px solid",
                borderColor: "divider",
                borderRadius: 1,
              }}
            >
              <Typography sx={{ typography: "s1", color: "text.secondary" }}>
                {debouncedSearch
                  ? `No agents match "${debouncedSearch}".`
                  : "No agents connected yet."}
              </Typography>
            </Box>
          ) : (
            <Box
              role="listbox"
              aria-label="Your agents"
              sx={{
                border: "1px solid",
                borderColor: "divider",
                borderRadius: 1,
                maxHeight: 280,
                overflowY: "auto",
              }}
            >
              {ranked.map(({ agent, matchReason }, index) => {
                const selected = agent.id === pickedId;
                const linkStatus = agent.observeProject
                  ? agent.observeProject.id === projectId
                    ? "Linked to this project"
                    : `Linked to ${agent.observeProject.name}`
                  : "No tracing project yet";
                const meta = [
                  agent.source ? sourceLabel(agent.source) : null,
                  linkStatus,
                  matchReason,
                ]
                  .filter(Boolean)
                  .join(" · ");

                return (
                  <Stack
                    key={agent.id}
                    role="option"
                    aria-selected={selected}
                    tabIndex={0}
                    direction="row"
                    alignItems="center"
                    spacing={1.25}
                    onClick={() => {
                      setPickedId(selected ? null : agent.id);
                      setLinkError(null);
                    }}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" || e.key === " ") {
                        e.preventDefault();
                        setPickedId(selected ? null : agent.id);
                        setLinkError(null);
                      }
                    }}
                    sx={{
                      px: 1.5,
                      py: 1,
                      cursor: "pointer",
                      borderTop: index > 0 ? "1px solid" : "none",
                      borderColor: "divider",
                      bgcolor: selected ? "action.selected" : "transparent",
                      "&:hover": {
                        bgcolor: selected ? "action.selected" : "action.hover",
                      },
                    }}
                  >
                    <Box sx={{ flex: 1, minWidth: 0 }}>
                      <Typography
                        noWrap
                        sx={{
                          typography: "s1",
                          fontWeight: 500,
                          color: "text.primary",
                        }}
                      >
                        {agent.name}
                      </Typography>
                      <Typography
                        noWrap
                        sx={{ typography: "s3", color: "text.secondary" }}
                      >
                        {meta}
                      </Typography>
                    </Box>
                    <Iconify
                      icon={
                        selected
                          ? "solar:check-circle-bold"
                          : "solar:circle-linear"
                      }
                      width={16}
                      sx={{
                        color: selected ? "primary.main" : "text.disabled",
                        flexShrink: 0,
                      }}
                    />
                  </Stack>
                );
              })}
            </Box>
          )}

          {previousProject && pickedRow && (
            <Alert severity="warning" sx={{ mt: 1.5 }}>
              {`${pickedRow.agent.name} is already linked to ${previousProject.name}. Linking here replaces that project, and ${previousProject.name} will have no linked agent.`}
            </Alert>
          )}

          {linkError && (
            <Alert severity="error" sx={{ mt: 1.5 }}>
              {linkError}
            </Alert>
          )}

          <Stack
            direction="row"
            justifyContent="flex-end"
            spacing={1}
            sx={{ mt: 2 }}
          >
            <Button
              size="small"
              variant="outlined"
              onClick={handleClose}
              disabled={linkMutation.isPending}
            >
              Cancel
            </Button>
            <LoadingButton
              size="small"
              variant="contained"
              color="primary"
              disabled={!pickedRow}
              loading={linkMutation.isPending}
              onClick={handleConfirmLink}
            >
              {pickedRow ? `Link to ${pickedRow.agent.name}` : "Link agent"}
            </LoadingButton>
          </Stack>

          <Divider sx={{ my: 2 }} />

          <Stack
            direction="row"
            alignItems="center"
            justifyContent="space-between"
            spacing={1.5}
          >
            <Box sx={{ flex: 1, minWidth: 0 }}>
              <Typography
                sx={{
                  typography: "s1",
                  fontWeight: 500,
                  color: "text.primary",
                }}
              >
                Or connect a new agent
              </Typography>
              <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                Not in Agents yet — connect its code, platform, or endpoint with
                this project.
              </Typography>
            </Box>
            <Button
              size="small"
              variant="outlined"
              onClick={handleConnectNew}
              sx={{ flexShrink: 0 }}
            >
              Connect agent
            </Button>
          </Stack>
        </DialogContent>
      </ClosableDialog>
    </>
  );
}
