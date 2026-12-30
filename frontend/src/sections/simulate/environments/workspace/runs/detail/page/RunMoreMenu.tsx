import { useState } from "react";
import {
  CircularProgress,
  Divider,
  IconButton,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";

import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import type {
  RunExportFormat,
  useExportRunResults,
} from "src/api/simulate-environments/exportRun";
import { RUN_MARK, useMarkRun } from "src/api/simulate-environments/runMarks";
import useSimulationAccess from "../../../../hooks/useSimulationAccess";
import { WORKSPACE_COPY } from "../../../workspace.constants";
import { RUN_MARK_COPY } from "../../runMark.constants";
import { RUN_MORE_COPY as COPY } from "./runMore.constants";
import type { RunMark } from "./runPage.types";

const MARKS = [RUN_MARK.BRIDGE, RUN_MARK.BASELINE] as const;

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
  executionId: string;
  // The page's own request: this menu remounts when the header is swapped, and
  // an export on its way must still read as exporting.
  exportRun: ReturnType<typeof useExportRunResults>;
  // What the table shows: its search and filters.
  query: object | null;
  // RLDS and SFT read step trajectories; a run without any offers only CSV.
  hasStepTrajectories: boolean;
  live: boolean;
  // Undefined where the run can't be marked.
  mark?: RunMark | null;
  // Absent where the run offers no brief for a coding agent.
  onCodingAgent?: () => void;
}

/** The run's less used actions, so the header keeps only the main ones. */
export default function RunMoreMenu({
  executionId,
  exportRun,
  query,
  hasStepTrajectories,
  live,
  mark,
  onCodingAgent,
}: RunMoreMenuProps) {
  const [anchor, setAnchor] = useState<HTMLElement | null>(null);
  const access = useSimulationAccess();
  const saveMark = useMarkRun(executionId);
  const exporting = exportRun.isPending;

  const close = () => setAnchor(null);
  const choose = (action: () => void) => () => {
    close();
    action();
  };
  const markAs = (kind: RunMark | null) => {
    if (kind === mark) return;
    saveMark.mutate(kind, {
      onSuccess: () =>
        enqueueSnackbar(RUN_MARK_COPY.saved[kind ?? "none"], {
          variant: "success",
        }),
    });
  };
  const markLocked = !access.canEdit || saveMark.isPending;

  return (
    <>
      <CustomTooltip show title={COPY.action} size="small" arrow>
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
            <CircularProgress size={14} color="inherit" />
          ) : (
            <Iconify icon="solar:menu-dots-bold" width={16} />
          )}
        </IconButton>
      </CustomTooltip>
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
            disabled={!access.canEdit || live || exporting}
            onClick={choose(() => exportRun.mutate({ query, format }))}
          >
            <ListItemIcon>
              <Iconify icon={icon} width={16} />
            </ListItemIcon>
            <ListItemText
              {...TEXT_PROPS}
              primary={COPY.export[format].label}
              secondary={
                access.canEdit
                  ? COPY.export[format].hint
                  : WORKSPACE_COPY.viewer.export
              }
            />
          </MenuItem>
        ))}
        {mark !== undefined && <Divider />}
        {mark !== undefined &&
          MARKS.map((kind) => (
            <MenuItem
              key={kind}
              selected={kind === mark}
              disabled={markLocked}
              onClick={choose(() => markAs(kind))}
            >
              <ListItemIcon>
                <Iconify icon={RUN_MARK_COPY.icon[kind]} width={16} />
              </ListItemIcon>
              <ListItemText
                {...TEXT_PROPS}
                primary={RUN_MARK_COPY.markAs[kind]}
                secondary={
                  access.canEdit
                    ? RUN_MARK_COPY.hint[kind]
                    : WORKSPACE_COPY.viewer.edit
                }
              />
            </MenuItem>
          ))}
        {mark && (
          <MenuItem disabled={markLocked} onClick={choose(() => markAs(null))}>
            <ListItemIcon>
              <Iconify icon="solar:close-circle-linear" width={16} />
            </ListItemIcon>
            <ListItemText {...TEXT_PROPS} primary={RUN_MARK_COPY.clear} />
          </MenuItem>
        )}
      </Menu>
    </>
  );
}
