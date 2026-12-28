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
import { linkedEnvironmentsKey } from "src/api/simulate-environments/evidenceReview";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import {
  CONNECTED_AGENTS_PATH,
  connectAgentFor,
} from "src/sections/agent-playground/agentsTabs";
import useConnectAgentPath from "src/sections/agent-playground/useConnectAgentPath";
import { sourceLabel } from "src/sections/agent-playground/connected/connectedAgentLabels";
import { agentDetailPath } from "src/sections/agent-playground/connected/detail/agentDetailTabs";
import {
  type ConnectedAgentRow,
  type LinkedAgentRef,
  MANAGED_BY_ENVIRONMENT_REASON,
  isLinkableAgent,
  rankAgentsForProject,
} from "./projectAgentMatch";

export interface ProjectAgentLinkProps {
  projectId: string;
  projectName?: string;
  linkedAgent: LinkedAgentRef | null;
}

interface LinkAgentPickerDialogProps {
  projectId: string;
  projectName?: string;
  onClose: () => void;
  // Before the person leaves to connect an agent, or to link one on its own
  // page, so the opener can keep a way back.
  onConnect?: () => void;
}

interface LinkAgentPayload {
  agentId: string;
  agentName: string;
  previousProjectId: string | null;
}

const PICKER_PAGE_SIZE = 100;

/**
 * Pick which agent sends the project's traces, or connect one. Whoever opens
 * it closes it; once linked, the project's detail and environments read again.
 */
export function LinkAgentPickerDialog({
  projectId,
  projectName,
  onClose,
  onConnect,
}: LinkAgentPickerDialogProps) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const connectPath = useConnectAgentPath();
  const [search, setSearch] = useState("");
  const [pickedId, setPickedId] = useState<string | null>(null);
  const [linkError, setLinkError] = useState<string | null>(null);

  const debouncedSearch = useDebounce(search.trim(), 300);
  const rawProjectName = projectName?.trim() || "";
  const displayName = rawProjectName || "this project";

  const { data, isLoading, isError, refetch } = useConnectedAgents({
    page: 0,
    pageSize: PICKER_PAGE_SIZE,
    search: debouncedSearch,
    filters: null,
  });

  const ranked = useMemo(
    () =>
      rankAgentsForProject(
        (data?.items ?? []) as ConnectedAgentRow[],
        rawProjectName,
      ),
    [data?.items, rawProjectName],
  );

  const totalAgents = data?.total ?? 0;
  const pickedRow = useMemo(
    () =>
      ranked.find(
        (row) => isLinkableAgent(row.agent) && row.agent.id === pickedId,
      ) ?? null,
    [ranked, pickedId],
  );
  const previousProject =
    pickedRow?.agent.observeProject &&
    pickedRow.agent.observeProject.id !== projectId
      ? pickedRow.agent.observeProject
      : null;

  const linkMutation = useMutation({
    meta: { errorHandled: true },
    mutationFn: ({ agentId }: LinkAgentPayload) =>
      axios.put(endpoints.agentDefinitions.edit(agentId), {
        production_project_id: projectId,
      }),
    onSuccess: async (_res, { agentId, agentName, previousProjectId }) => {
      onClose();
      const invalidations = [
        queryClient.invalidateQueries({
          queryKey: projectDetailQueryKey(projectId),
        }),
        queryClient.invalidateQueries({
          queryKey: linkedEnvironmentsKey(projectId),
        }),
        queryClient.invalidateQueries({ queryKey: ["observe-projects"] }),
        queryClient.invalidateQueries({ queryKey: ["project-list"] }),
        queryClient.invalidateQueries({ queryKey: ["agents", "connected"] }),
        queryClient.invalidateQueries({
          queryKey: agentDetailQueryKey(agentId),
        }),
      ];
      if (previousProjectId) {
        invalidations.push(
          queryClient.invalidateQueries({
            queryKey: projectDetailQueryKey(previousProjectId),
          }),
          queryClient.invalidateQueries({
            queryKey: linkedEnvironmentsKey(previousProjectId),
          }),
        );
      }
      await Promise.all(invalidations);
      enqueueSnackbar(`Linked to ${agentName}.`, {
        variant: "success",
      });
    },
    onError: (err) => {
      setLinkError(errorMessage(err) || "Couldn't link that agent.");
    },
  });

  const handleClose = () => {
    if (linkMutation.isPending) return;
    onClose();
  };

  const handleConnectNew = () => {
    if (linkMutation.isPending) return;
    onClose();
    onConnect?.();
    navigate(
      connectAgentFor(connectPath, { projectId, projectName: rawProjectName }),
    );
  };

  // One that is no code agent is linked on its own page, whose choice of a
  // project is open there with this one picked, also where it has another.
  const openAgent = (agentId: string) => {
    onClose();
    onConnect?.();
    const asked = new URLSearchParams({
      setup: "project",
      projectId,
      ...(rawProjectName ? { projectName: rawProjectName } : {}),
    });
    navigate(`${agentDetailPath(agentId)}?${asked.toString()}`);
  };

  const handleConfirmLink = () => {
    if (
      !pickedRow ||
      !isLinkableAgent(pickedRow.agent) ||
      linkMutation.isPending
    ) {
      return;
    }
    setLinkError(null);
    linkMutation.mutate({
      agentId: pickedRow.agent.id,
      agentName: pickedRow.agent.name,
      previousProjectId: previousProject?.id ?? null,
    });
  };

  return (
    <ClosableDialog
      open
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
      <DialogContent sx={{ pt: 0, pb: 2.5 }}>
        <Typography sx={{ typography: "s3", color: "text.secondary", mb: 1.5 }}>
          {`Pick the agent that sends ${displayName}'s traces.`}
        </Typography>

        {(totalAgents > 5 || search.length > 0) && (
          <FormSearchField
            searchQuery={search}
            onChange={(e) => {
              setSearch(e.target.value);
              setLinkError(null);
            }}
            disabled={linkMutation.isPending}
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
          <>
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
                const linkable = isLinkableAgent(agent);
                const linksOnItsPage = !linkable && !agent.managedByEnvironment;
                const selected = linkable && agent.id === pickedId;
                const linkStatus = agent.observeProject
                  ? agent.observeProject.id === projectId
                    ? "Linked to this project"
                    : `Linked to ${agent.observeProject.name}`
                  : "No tracing project yet";
                const notLinkableReason = agent.managedByEnvironment
                  ? MANAGED_BY_ENVIRONMENT_REASON
                  : agent.agentKind === "hosted"
                    ? "Hosted — turn on observability on its page"
                    : "Link from the agent's page";
                const meta = linkable
                  ? [
                      agent.source ? sourceLabel(agent.source) : null,
                      linkStatus,
                      matchReason,
                    ]
                      .filter(Boolean)
                      .join(" · ")
                  : [
                      agent.source ? sourceLabel(agent.source) : null,
                      // Whose traffic it is taken for now: linking it moves it.
                      linksOnItsPage && agent.observeProject
                        ? linkStatus
                        : null,
                      notLinkableReason,
                    ]
                      .filter(Boolean)
                      .join(" · ");

                const toggleSelect = () => {
                  if (!linkable || linkMutation.isPending) return;
                  setPickedId(selected ? null : agent.id);
                  setLinkError(null);
                };

                const option = (
                  <Stack
                    role="option"
                    aria-selected={selected}
                    aria-disabled={!linkable || linkMutation.isPending}
                    tabIndex={linkable ? 0 : -1}
                    direction="row"
                    alignItems="center"
                    spacing={1.25}
                    onClick={toggleSelect}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" || e.key === " ") {
                        e.preventDefault();
                        toggleSelect();
                      }
                    }}
                    sx={{
                      px: 1.5,
                      py: 1,
                      cursor:
                        !linkable || linkMutation.isPending
                          ? "not-allowed"
                          : "pointer",
                      flex: 1,
                      minWidth: 0,
                      opacity: linkable || linksOnItsPage ? 1 : 0.45,
                      bgcolor: selected ? "action.selected" : "transparent",
                      "&:hover": {
                        bgcolor:
                          !linkable || linkMutation.isPending
                            ? selected
                              ? "action.selected"
                              : "transparent"
                            : selected
                              ? "action.selected"
                              : "action.hover",
                      },
                    }}
                  >
                    <Box sx={{ flex: 1, minWidth: 0 }}>
                      <Typography
                        noWrap
                        sx={{
                          typography: "s1",
                          fontWeight: 500,
                          color: linkable ? "text.primary" : "text.disabled",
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
                    {linkable && (
                      <Iconify
                        icon={
                          selected
                            ? "solar:check-circle-bold"
                            : "solar:circle-linear"
                        }
                        width={14}
                        sx={{
                          color: selected ? "primary.main" : "text.disabled",
                          flexShrink: 0,
                        }}
                      />
                    )}
                  </Stack>
                );
                const border = {
                  borderTop: index > 0 ? "1px solid" : "none",
                  borderColor: "divider",
                };
                if (!linksOnItsPage)
                  return (
                    <Box key={agent.id} role="presentation" sx={border}>
                      {option}
                    </Box>
                  );
                // Beside the option, not in it: what is in one that can't be
                // picked is off as well.
                return (
                  <Stack
                    key={agent.id}
                    role="presentation"
                    direction="row"
                    alignItems="center"
                    sx={{ ...border, pr: 1.5 }}
                  >
                    {option}
                    <Button
                      size="small"
                      color="inherit"
                      variant="outlined"
                      disabled={linkMutation.isPending}
                      aria-label={`Open ${agent.name}`}
                      onClick={() => openAgent(agent.id)}
                      sx={{ flexShrink: 0 }}
                    >
                      Open it
                    </Button>
                  </Stack>
                );
              })}
            </Box>
            {totalAgents > ranked.length && (
              <Typography
                sx={{ typography: "s3", color: "text.secondary", mt: 1 }}
              >
                {`Showing first ${ranked.length} of ${totalAgents} agents — search to narrow.`}
              </Typography>
            )}
          </>
        )}

        {previousProject && pickedRow && (
          <Alert severity="warning" sx={{ mt: 1.5 }}>
            {`${pickedRow.agent.name} is already linked to ${previousProject.name}. Linking moves it here, leaving ${previousProject.name} with no linked agent.`}
          </Alert>
        )}

        {linkError && (
          <Alert severity="error" sx={{ mt: 1.5 }}>
            {linkError}
          </Alert>
        )}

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
              Not in Agents yet? Connect it, then link it here.
            </Typography>
          </Box>
          <Button
            size="small"
            variant="outlined"
            onClick={handleConnectNew}
            disabled={linkMutation.isPending}
            sx={{ flexShrink: 0 }}
          >
            Connect agent
          </Button>
        </Stack>

        <Stack
          direction="row"
          justifyContent="flex-end"
          spacing={1}
          sx={{ mt: 2.5 }}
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
      </DialogContent>
    </ClosableDialog>
  );
}

export default function ProjectAgentLink({
  projectId,
  projectName,
  linkedAgent,
}: ProjectAgentLinkProps) {
  const auth = useSafeAuthContext();
  const [open, setOpen] = useState(false);

  const role = (auth as { role?: string } | null)?.role;
  const canLink = Boolean(
    role && RolePermission.AGENTS[PERMISSIONS.UPDATE][role],
  );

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
          width={13}
          sx={{ flexShrink: 0 }}
        />
        <Box component="span" sx={{ flexShrink: 0 }}>
          Agent:
        </Box>
        <Box
          component="span"
          sx={{
            color: "primary.main",
            fontWeight: 500,
            textDecoration: "underline",
            textUnderlineOffset: "3px",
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
          width={13}
          sx={{ flexShrink: 0 }}
        />
        <Box component="span">Agent: not linked</Box>
        {canLink && (
          <>
            <Box component="span" sx={{ color: "text.disabled" }}>
              ·
            </Box>
            <ButtonBase
              onClick={() => setOpen(true)}
              sx={{
                typography: "s1",
                fontWeight: 500,
                color: "primary.main",
                borderRadius: 0.5,
                textDecoration: "underline",
                textUnderlineOffset: "3px",
                "&:hover": { opacity: 0.85 },
              }}
            >
              Link an agent
            </ButtonBase>
          </>
        )}
      </Stack>

      {open && (
        <LinkAgentPickerDialog
          projectId={projectId}
          projectName={projectName}
          onClose={() => setOpen(false)}
        />
      )}
    </>
  );
}
