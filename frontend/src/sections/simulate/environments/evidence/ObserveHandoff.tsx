import { useEffect } from "react";
import { useNavigate } from "react-router-dom";
import { CircularProgress, ListItemIcon, Menu, MenuItem } from "@mui/material";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import {
  useLinkedEnvironments,
  type ObserveKind,
  type ObserveSelection,
} from "src/api/simulate-environments/evidenceReview";
import { ADD_PARAM } from "./sourcePanel";
import LinkProjectModal from "./LinkProjectModal";
import { HANDOFF_COPY } from "./reviewCopy";

export interface ObserveHandoffProps {
  // The bulk action's button: the environment Menu opens on it.
  anchorEl: HTMLElement | null;
  projectId: string;
  kind: ObserveKind;
  // The rows ticked one by one, or every row matching the grid's filter.
  ids?: string[];
  selection?: ObserveSelection;
  onClose: () => void;
}

// Where the picks land: the environment's Add scenarios drawer, on "From
// production", with the picks in router state. A filter does not fit in a
// URL, so a reload keeps the tile and loses the picks.
const handoffTarget = (envId: string, kind: ObserveKind) =>
  `${paths.dashboard.simulate.environments.workspaceTab(envId, "scenarios")}&${ADD_PARAM}=production&kind=${kind}`;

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
  onClose,
}: ObserveHandoffProps) {
  const navigate = useNavigate();
  const environments = useLinkedEnvironments(projectId);
  const list = environments.data ?? [];

  const go = (envId: string) => {
    onClose();
    navigate(handoffTarget(envId, kind), {
      state: {
        source: "observe",
        projectId,
        kind,
        ...(selection ? { selection } : { ids }),
      },
    });
  };

  const only = environments.isSuccess && list.length === 1 ? list[0].id : null;
  useEffect(() => {
    if (only) go(only);
    // Gone to once, when the one environment is known.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [only]);

  if (environments.isSuccess && !list.length)
    return (
      <LinkProjectModal projectId={projectId} onClose={onClose} onLinked={go} />
    );
  if (only) return null;

  return (
    <Menu
      open={Boolean(anchorEl)}
      anchorEl={anchorEl}
      onClose={onClose}
      data-testid="observe-handoff-menu"
    >
      {environments.isLoading ? (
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
            <Iconify icon="solar:refresh-linear" width={16} />
          </ListItemIcon>
          {`${HANDOFF_COPY.loadError} ${HANDOFF_COPY.retry}`}
        </MenuItem>
      ) : null}
      {list.map((env) => (
        <MenuItem key={env.id} onClick={() => go(env.id)}>
          <ListItemIcon>
            <Iconify icon="solar:test-tube-linear" width={16} />
          </ListItemIcon>
          {HANDOFF_COPY.addTo(env.name || env.id)}
        </MenuItem>
      ))}
    </Menu>
  );
}
