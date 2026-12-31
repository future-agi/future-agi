import { useState } from "react";
import {
  CircularProgress,
  Divider,
  IconButton,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Tooltip,
} from "@mui/material";

import Iconify from "src/components/iconify";
import type {
  RunExportFormat,
  useExportRunResults,
} from "src/api/simulate-environments/exportRun";
import useSimulationAccess from "../../../../hooks/useSimulationAccess";
import { WORKSPACE_COPY } from "../../../workspace.constants";
import { RUN_MORE_COPY as COPY } from "./runMore.constants";

const EXPORTS: { format: RunExportFormat; icon: string }[] = [
  { format: "csv", icon: "solar:document-text-linear" },
  { format: "rlds_jsonl", icon: "solar:database-linear" },
  { format: "sft_jsonl", icon: "solar:chat-square-code-linear" },
];

const TEXT_PROPS = {
  primaryTypographyProps: { typography: "s2", fontWeight: 500 },
  secondaryTypographyProps: {
    typography: "s3",
    color: "text.tertiary",
    sx: { whiteSpace: "normal" },
  },
} as const;

export interface RunMoreMenuProps {
  // The page's own request: this menu remounts when the header is swapped, and
  // an export on its way must still read as exporting.
  exportRun: ReturnType<typeof useExportRunResults>;
  // What the table shows: its search and filters.
  query: object | null;
  // RLDS and SFT read step trajectories; a run without any offers only CSV.
  hasStepTrajectories: boolean;
  live: boolean;
  loadError?: boolean;
  // Absent where the run offers no brief for a coding agent.
  onCodingAgent?: () => void;
}

/** The run's less used actions, so the header keeps only the main ones. */
export default function RunMoreMenu({
  exportRun,
  query,
  hasStepTrajectories,
  live,
  loadError = false,
  onCodingAgent,
}: RunMoreMenuProps) {
  const [anchor, setAnchor] = useState<HTMLElement | null>(null);
  const access = useSimulationAccess();
  const exporting = exportRun.isPending;

  // Why the exports are greyed out, in place of what each one holds.
  let exportBlocked: string | null = null;
  if (!access.canEdit) exportBlocked = WORKSPACE_COPY.viewer.export;
  else if (loadError) exportBlocked = COPY.exportBlocked.loadError;
  else if (live) exportBlocked = COPY.exportBlocked.live;
  else if (exporting) exportBlocked = COPY.exportBlocked.exporting;

  const close = () => setAnchor(null);
  const choose = (action: () => void) => () => {
    close();
    action();
  };

  return (
    <>
      <Tooltip arrow title={COPY.action}>
        <IconButton
          size="small"
          aria-label={COPY.action}
          aria-haspopup="menu"
          aria-expanded={anchor ? "true" : undefined}
          aria-busy={exporting || undefined}
          onClick={(event) => setAnchor(event.currentTarget)}
          sx={{ flexShrink: 0 }}
        >
          {exporting ? (
            <CircularProgress size={16} color="inherit" />
          ) : (
            <Iconify icon="solar:menu-dots-bold" width={16} />
          )}
        </IconButton>
      </Tooltip>
      <Menu
        open={Boolean(anchor)}
        anchorEl={anchor}
        onClose={close}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
        slotProps={{ paper: { sx: { mt: 0.5, width: 320 } } }}
      >
        {onCodingAgent && (
          <MenuItem onClick={choose(onCodingAgent)}>
            <ListItemIcon>
              <Iconify icon="solar:programming-linear" width={16} />
            </ListItemIcon>
            <ListItemText
              {...TEXT_PROPS}
              primary={COPY.codingAgent}
              secondary={COPY.codingAgentHint}
            />
          </MenuItem>
        )}
        {onCodingAgent && <Divider />}
        {EXPORTS.filter(
          ({ format }) => format === "csv" || hasStepTrajectories,
        ).map(({ format, icon }) => (
          <MenuItem
            key={format}
            disabled={Boolean(exportBlocked)}
            onClick={choose(() => exportRun.mutate({ query, format }))}
          >
            <ListItemIcon>
              <Iconify icon={icon} width={16} />
            </ListItemIcon>
            <ListItemText
              {...TEXT_PROPS}
              primary={COPY.export[format].label}
              secondary={exportBlocked ?? COPY.export[format].hint}
            />
          </MenuItem>
        ))}
      </Menu>
    </>
  );
}
