import { useEffect, useState } from "react";
import { Alert, Box, Button, Stack, Switch, Typography } from "@mui/material";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import Iconify from "src/components/iconify";
import {
  agentDetailQueryKey,
  fetchAgentDetailRaw,
  mapAgentDetail,
  useLinkObserveProject,
  useSetObservability,
} from "src/api/agents/agentDetail";
import { fetchAllObserveProjects } from "src/api/project/observe-project-list";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { sourceLabel } from "src/sections/common/agents/connectedAgentLabels";
import {
  MOVE_PROJECT_WARNING,
  ProjectLinkConflict,
  isHostedPollingSource,
  nextAvailableSlug,
  parseProjectLinkConflict,
} from "./autoTracerCatalog";
import { MONO } from "./format";
import ObserveProjectPicker, {
  ObserveProjectOption,
} from "src/sections/common/agents/ObserveProjectPicker";

export interface TracingNoteAgent {
  id: string;
  name: string;
  agentKind?: string | null;
  source?: string | null;
  provider?: string | null;
  observabilityEnabled?: boolean;
  observeProject?: {
    id: string;
    name: string;
    hasTraces?: boolean | null;
  } | null;
}

export interface LinkedTracingProject {
  id: string;
  name: string;
  created?: boolean;
}

export interface AgentTracingProjectNoteProps {
  agent: TracingNoteAgent | null | undefined;
  canEdit?: boolean;
  showObservabilitySwitch?: boolean;
  onLinked?: (project: LinkedTracingProject) => void;
}

/**
 * Optional inline tracing-project prompt inside BuildEnvironmentDialog and ReadyEnvironmentPanel:
 * - Unlinked agent: shows "<name> has no tracing project" with 1-click
 *   "Create <slug>" or "Pick existing" (grouped picker + 409 move / active_poller handling),
 *   without blocking environment creation or adaptation.
 * - Linked right here: shows a quiet confirmation line so the note doesn't abruptly vanish.
 * - Hosted Vapi/Retell agent with observability off (Flow E #4): optional switch to pull calls.
 */
export default function AgentTracingProjectNote({
  agent,
  canEdit = true,
  showObservabilitySwitch = true,
  onLinked,
}: AgentTracingProjectNoteProps) {
  const agentId = agent?.id ?? "";
  const [picking, setPicking] = useState(false);
  const [picked, setPicked] = useState<ObserveProjectOption | null>(null);
  const [linkedHere, setLinkedHere] = useState<LinkedTracingProject | null>(
    null,
  );
  const [conflict, setConflict] = useState<ProjectLinkConflict | null>(null);
  const [errorText, setErrorText] = useState<string | null>(null);
  const [obsOverride, setObsOverride] = useState<boolean | null>(null);

  const queryClient = useQueryClient();
  const link = useLinkObserveProject(agentId, { errorHandled: true });
  const observability = useSetObservability(agentId, { errorHandled: true });

  const hasProject = Boolean(agent?.observeProject || linkedHere);
  const projectList = useQuery({
    queryKey: ["project-list-observe"],
    queryFn: ({ signal }) => fetchAllObserveProjects({ signal }),
    retry: false,
    enabled: Boolean(agent && !hasProject),
  });

  useEffect(() => {
    setPicking(false);
    setPicked(null);
    setLinkedHere(null);
    setConflict(null);
    setErrorText(null);
    setObsOverride(null);
  }, [agentId]);

  if (!agent) return null;

  const effectiveProject = agent.observeProject ?? linkedHere;
  const isHosted = isHostedPollingSource(agent.source, agent.provider);
  const obsEnabled = obsOverride ?? Boolean(agent.observabilityEnabled);

  if (effectiveProject) {
    if (showObservabilitySwitch && isHosted && !obsEnabled) {
      const providerKey = agent.source || agent.provider || "";
      const providerLabel = providerKey
        ? sourceLabel(providerKey)
        : "its platform";

      const handleToggle = (checked: boolean) => {
        setErrorText(null);
        setObsOverride(checked);
        observability.mutate(
          { enabled: checked },
          {
            onSuccess: () => {
              setObsOverride(null);
              setLinkedHere({
                id: effectiveProject.id,
                name: effectiveProject.name,
                created: false,
              });
            },
            onError: (err) => {
              setObsOverride(null);
              setErrorText(
                errorMessage(err, "Couldn't turn observability on."),
              );
            },
          },
        );
      };

      return (
        <Stack spacing={1} data-testid="agent-project-pull">
          <Stack
            direction="row"
            alignItems="center"
            spacing={1.25}
            sx={{
              px: 1.5,
              py: 1.25,
              border: "1px solid",
              borderColor: "divider",
              borderRadius: 1,
            }}
          >
            <Iconify
              icon="solar:graph-new-linear"
              width={14}
              sx={{ color: "text.secondary", flexShrink: 0 }}
            />
            <Box sx={{ flex: 1, minWidth: 0 }}>
              <Typography sx={{ typography: "s2", fontWeight: 600 }}>
                {`Pull its ${providerLabel} calls into `}
                <Box component="span" sx={{ fontFamily: MONO }}>
                  {effectiveProject.name}
                </Box>
              </Typography>
              <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                Off: scenarios come from the agent only. On: its real calls are
                pulled into this project.
              </Typography>
            </Box>
            <Switch
              size="small"
              checked={obsEnabled}
              disabled={!canEdit || observability.isPending}
              onChange={(e) => handleToggle(e.target.checked)}
              inputProps={{ "aria-label": "Turn on observability" }}
            />
          </Stack>
          {errorText && <Alert severity="error">{errorText}</Alert>}
        </Stack>
      );
    }

    if (!linkedHere) return null;

    return (
      <Stack
        direction="row"
        alignItems="center"
        spacing={1.25}
        data-testid="agent-project-linked"
        sx={{
          px: 1.5,
          py: 1.25,
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1,
        }}
      >
        <Iconify
          icon="solar:check-circle-linear"
          width={14}
          sx={{ color: "status.success.fg", flexShrink: 0 }}
        />
        <Typography sx={{ typography: "s2", color: "text.secondary" }}>
          <Box component="span" sx={{ fontWeight: 600, color: "text.primary" }}>
            Tracing project
          </Box>
          {" · Traces go to "}
          <Box
            component="span"
            sx={{ fontFamily: MONO, fontWeight: 600, color: "text.primary" }}
          >
            {effectiveProject.name}
          </Box>
          .
          {linkedHere.created
            ? " It waits for its first trace — the build doesn't."
            : ""}
        </Typography>
      </Stack>
    );
  }

  const existingNames = ((projectList.data ?? []) as Array<{ name?: string }>)
    .map((p) => p?.name)
    .filter((n): n is string => Boolean(n));
  const slug = nextAvailableSlug(agent.name, existingNames);

  const handleCreate = () => {
    setErrorText(null);
    setConflict(null);
    link.mutate(
      { reserveProject: true, projectName: slug },
      {
        onSuccess: async (res) => {
          const rawRes = (
            res as {
              data?: {
                observe_project?: { id?: string; name?: string };
                result?: { observe_project?: { id?: string; name?: string } };
              };
            }
          )?.data;
          let proj = rawRes?.observe_project ?? rawRes?.result?.observe_project;
          if (!proj?.id) {
            try {
              const rawDetail = await queryClient.fetchQuery({
                queryKey: agentDetailQueryKey(agentId),
                queryFn: () => fetchAgentDetailRaw(agentId),
              });
              const mapped = rawDetail ? mapAgentDetail(rawDetail) : null;
              if (mapped?.observeProject?.id) {
                proj = mapped.observeProject;
              }
            } catch {
              // Fall back to the requested slug if detail fetch is unavailable.
            }
          }
          const next: LinkedTracingProject = {
            id: proj?.id ? String(proj.id) : "",
            name: proj?.name ? String(proj.name) : slug,
            created: true,
          };
          setLinkedHere(next);
          setPicking(false);
          onLinked?.(next);
        },
        onError: (err) => {
          setErrorText(errorMessage(err, "Couldn't create a tracing project."));
        },
      },
    );
  };

  const handleLinkExisting = (confirmMove = false) => {
    if (!picked) return;
    setErrorText(null);
    setConflict(null);
    link.mutate(
      { projectId: picked.id, confirmMove },
      {
        onSuccess: () => {
          const next: LinkedTracingProject = {
            id: picked.id,
            name: picked.name,
            created: false,
          };
          setLinkedHere(next);
          setPicking(false);
          onLinked?.(next);
        },
        onError: (err) => {
          const parsed = parseProjectLinkConflict(err);
          if (parsed) {
            setConflict(parsed);
            return;
          }
          setErrorText(
            errorMessage(err, "Couldn't link that tracing project."),
          );
        },
      },
    );
  };

  return (
    <Box
      data-testid="agent-project-note"
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        overflow: "hidden",
      }}
    >
      <Stack
        direction="row"
        alignItems="flex-start"
        spacing={1.25}
        sx={{ px: 1.5, py: 1.25 }}
      >
        <Iconify
          icon="solar:graph-new-linear"
          width={14}
          sx={{ color: "text.secondary", flexShrink: 0, mt: 0.25 }}
        />
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <Typography sx={{ typography: "s2", fontWeight: 600 }}>
            {`${agent.name} has no tracing project`}
          </Typography>
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            Optional: link one to tie this agent, its real calls, and its
            environments together. You can still build without one.
          </Typography>
          {!picking && (
            <Stack direction="row" spacing={1} sx={{ mt: 1 }}>
              <Button
                variant="outlined"
                color="inherit"
                size="small"
                disabled={!canEdit || link.isPending}
                onClick={handleCreate}
              >
                {`Create ${slug}`}
              </Button>
              <Button
                variant="outlined"
                color="inherit"
                size="small"
                disabled={!canEdit || link.isPending}
                onClick={() => {
                  setErrorText(null);
                  setConflict(null);
                  setPicking(true);
                }}
              >
                Pick existing
              </Button>
            </Stack>
          )}
        </Box>
      </Stack>

      {picking && (
        <Stack
          spacing={1.25}
          sx={{
            px: 1.5,
            py: 1.5,
            borderTop: "1px solid",
            borderColor: "divider",
          }}
        >
          <ObserveProjectPicker
            id={`agent-note-project-${agent.id}`}
            value={picked}
            onChange={(next) => {
              setPicked(next);
              setConflict(null);
              setErrorText(null);
            }}
            enabled={picking}
            disabled={!canEdit || link.isPending}
            currentAgentId={agent.id}
            placeholder="Choose a tracing project"
            showMoveWarning
          />
          {conflict && (
            <Alert
              severity={conflict.activePoller ? "error" : "warning"}
              data-testid={
                conflict.activePoller
                  ? "agent-note-conflict-active-poller"
                  : "agent-note-conflict-move"
              }
              action={
                !conflict.activePoller ? (
                  <Button
                    size="small"
                    color="inherit"
                    disabled={link.isPending}
                    onClick={() => handleLinkExisting(true)}
                  >
                    Move project here
                  </Button>
                ) : undefined
              }
            >
              {conflict.activePoller
                ? conflict.message
                : `${conflict.linkedAgent?.name || "Another agent"} uses ${picked?.name || "this project"}. ${MOVE_PROJECT_WARNING}`}
            </Alert>
          )}
          <Stack direction="row" justifyContent="flex-end" spacing={1}>
            <Button
              size="small"
              color="inherit"
              disabled={link.isPending}
              onClick={() => {
                setPicking(false);
                setConflict(null);
                setErrorText(null);
              }}
            >
              Cancel
            </Button>
            <Button
              size="small"
              variant="contained"
              color="primary"
              disabled={
                !canEdit ||
                !picked ||
                link.isPending ||
                Boolean(conflict?.activePoller)
              }
              onClick={() => handleLinkExisting(false)}
            >
              Link project
            </Button>
          </Stack>
        </Stack>
      )}

      {errorText && (
        <Box sx={{ px: 1.5, pb: 1.25 }}>
          <Alert severity="error">{errorText}</Alert>
        </Box>
      )}
    </Box>
  );
}
