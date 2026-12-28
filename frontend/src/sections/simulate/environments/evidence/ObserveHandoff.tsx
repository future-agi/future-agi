import { useEffect } from "react";
import { useNavigate } from "react-router-dom";
import {
  Box,
  CircularProgress,
  ListItemIcon,
  Menu,
  MenuItem,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { useGetProjectDetails } from "src/api/project/project-detail";
import {
  useLinkedEnvironments,
  type LinkedEnvironment,
  type ObserveKind,
  type ObserveSelection,
} from "src/api/simulate-environments/evidenceReview";
import { handoffTarget, type PickedTopic } from "./sourcePanel";
import LinkProjectModal, { type LinkedAgentRef } from "./LinkProjectModal";
import { HANDOFF_COPY } from "./reviewCopy";

const READY_ENV_STATUSES = new Set(["completed", "ready"]);
const isEnvironmentReady = (env: LinkedEnvironment) =>
  !env.status || READY_ENV_STATUSES.has(env.status);

export interface ObserveHandoffProps {
  // The bulk action's button: the environment Menu opens on it.
  anchorEl: HTMLElement | null;
  projectId: string;
  kind: ObserveKind;
  // The rows ticked one by one, or every row matching the grid's filter.
  ids?: string[];
  selection?: ObserveSelection;
  linkedAgent?: LinkedAgentRef | null;
  // The topic of a report the ids are, and the days they are from, so the
  // drawer names it and lists them alone.
  topic?: PickedTopic;
  window?: { start: string; end: string };
  // Before the picks are taken to an environment, so the page can keep a way
  // back from it; `waits` where it is still to be built, or being built, and
  // takes them later.
  onLeave?: (envId: string, waits?: boolean) => void;
  onClose: () => void;
}

// B7: secondary line showing which agent and pinned version/branch@sha each
// environment tests, so a project linked to several environments is unambiguous.
function versionCaption(env: LinkedEnvironment): string | null {
  const v = env.agentVersion;
  const git = [v?.ref, v?.commitSha ? v.commitSha.slice(0, 7) : null]
    .filter(Boolean)
    .join(" @ ");
  const versionLabel = v
    ? [`v${v.versionNumber}`, git || null].filter(Boolean).join(" · ")
    : null;
  const line = HANDOFF_COPY.testsLine(env.agent?.name ?? null, versionLabel);
  return line || null;
}

// Observe → "Create environment test". The project's linked environment takes
// the picks: one is gone to at once, several are offered once in a Menu, and
// none opens the link modal over Observe. The drawer never asks for an
// environment again.
export default function ObserveHandoff({
  anchorEl,
  projectId,
  kind,
  ids,
  selection,
  linkedAgent,
  topic,
  window,
  onLeave,
  onClose,
}: ObserveHandoffProps) {
  const navigate = useNavigate();
  const environments = useLinkedEnvironments(projectId);
  const list = environments.data ?? [];
  const readyList = list.filter(isEnvironmentReady);
  const nonReadyList = list.filter((env) => !isEnvironmentReady(env));
  const distinctAgents = new Set(
    readyList.map((env) => env.agent?.id).filter(Boolean),
  );
  const hasMultipleAgents = distinctAgents.size > 1;
  // Reuses ObservePage's cached project detail when warm, and fetches it when
  // 0 Ready environments exist so linked projects never fall through to the
  // "not linked to an agent yet" modal on a cold cache.
  const needsProjectDetail =
    !linkedAgent && environments.isSuccess && !readyList.length;
  const projectDetail = useGetProjectDetails(projectId, needsProjectDetail);
  const loadingProjectDetail = needsProjectDetail && projectDetail.isLoading;
  const resolvedLinkedAgent =
    linkedAgent ??
    (projectDetail.data as { linked_agent?: LinkedAgentRef | null } | undefined)
      ?.linked_agent ??
    null;

  const go = (envId: string) => {
    onLeave?.(envId);
    onClose();
    navigate(handoffTarget(envId, kind), {
      state: {
        source: "observe",
        projectId,
        kind,
        ...(selection ? { selection } : { ids }),
        ...(topic ? { topic } : {}),
        ...(window ? { window } : {}),
      },
    });
  };

  const only =
    environments.isSuccess && readyList.length === 1 ? readyList[0].id : null;
  useEffect(() => {
    if (only) go(only);
    // Gone to once, when the one environment is known.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [only]);

  if (environments.isSuccess && !readyList.length && !loadingProjectDetail)
    return (
      <LinkProjectModal
        projectId={projectId}
        linkedAgent={resolvedLinkedAgent}
        nonReadyEnvironments={nonReadyList}
        onClose={onClose}
        onLeave={(envId) => onLeave?.(envId, true)}
        onLinked={go}
      />
    );
  if (only) return null;

  return (
    <Menu
      open={Boolean(anchorEl)}
      anchorEl={anchorEl}
      onClose={onClose}
      data-testid="observe-handoff-menu"
    >
      {hasMultipleAgents ? (
        <Box
          sx={{
            px: 2,
            py: 0.75,
            borderBottom: 1,
            borderColor: "divider",
          }}
          data-testid="observe-handoff-multi-agent"
        >
          <Typography sx={{ typography: "s3", color: "status.warning.main" }}>
            {HANDOFF_COPY.multipleAgentsNote}
          </Typography>
        </Box>
      ) : null}
      {environments.isLoading || loadingProjectDetail ? (
        <MenuItem disabled>
          <ListItemIcon>
            <CircularProgress size={14} />
          </ListItemIcon>
          {HANDOFF_COPY.loading}
        </MenuItem>
      ) : null}
      {environments.isError ? (
        <MenuItem onClick={() => environments.refetch()}>
          <ListItemIcon>
            <Iconify icon="solar:refresh-linear" width={14} />
          </ListItemIcon>
          {`${HANDOFF_COPY.loadError} ${HANDOFF_COPY.retry}`}
        </MenuItem>
      ) : null}
      {readyList.map((env) => {
        const caption = versionCaption(env);
        return (
          <MenuItem key={env.id} onClick={() => go(env.id)}>
            <ListItemIcon>
              <Iconify icon="solar:test-tube-linear" width={14} />
            </ListItemIcon>
            {caption ? (
              <Box sx={{ minWidth: 0 }}>
                <Typography sx={{ typography: "s1" }}>
                  {HANDOFF_COPY.addTo(env.name || env.id)}
                </Typography>
                <Typography
                  noWrap
                  sx={{ typography: "s3", color: "text.tertiary" }}
                >
                  {caption}
                </Typography>
              </Box>
            ) : (
              HANDOFF_COPY.addTo(env.name || env.id)
            )}
          </MenuItem>
        );
      })}
    </Menu>
  );
}
