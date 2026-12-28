import { useState } from "react";
import {
  Button,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
} from "@mui/material";

import Iconify from "src/components/iconify";
import type {
  RunExportFormat,
  useExportRunResults,
} from "src/api/simulate-environments/exportRun";
import ViewerLock from "../../../../components/ViewerLock";
import useSimulationAccess from "../../../../hooks/useSimulationAccess";
import { WORKSPACE_COPY } from "../../../workspace.constants";

const EXPORT_MENU_TEXT_PROPS = {
  primaryTypographyProps: { typography: "s2", fontWeight: 500 },
  secondaryTypographyProps: {
    typography: "s3",
    color: "text.tertiary",
    sx: { whiteSpace: "normal" },
  },
};

interface ExportRunMenuProps {
  // The page's own request: this menu remounts when the header is swapped, and
  // an export on its way must still read as exporting.
  exportRun: ReturnType<typeof useExportRunResults>;
  // What the table shows: its search and filters.
  query: object | null;
  // RLDS and SFT read step trajectories; a run without any offers only CSV.
  hasStepTrajectories: boolean;
  live: boolean;
  disabled?: boolean;
}

export default function ExportRunMenu({
  exportRun,
  query,
  hasStepTrajectories,
  live,
  disabled = false,
}: ExportRunMenuProps) {
  const [exportMenuAnchor, setExportMenuAnchor] = useState<HTMLElement | null>(
    null,
  );
  const access = useSimulationAccess();

  const exportResults = (format: RunExportFormat) => {
    setExportMenuAnchor(null);
    exportRun.mutate({ query, format });
  };

  return (
    <>
      <ViewerLock locked={!access.canEdit} title={WORKSPACE_COPY.viewer.export}>
        <Button
          variant="outlined"
          size="small"
          aria-haspopup="menu"
          aria-expanded={exportMenuAnchor ? "true" : undefined}
          onClick={(event) => setExportMenuAnchor(event.currentTarget)}
          disabled={
            disabled || !access.canEdit || live || exportRun.isPending
          }
          startIcon={
            <Iconify icon="solar:download-minimalistic-linear" width={14} />
          }
          endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={13} />}
        >
          {exportRun.isPending ? "Exporting…" : "Export"}
        </Button>
      </ViewerLock>
      <Menu
        open={Boolean(exportMenuAnchor)}
        anchorEl={exportMenuAnchor}
        onClose={() => setExportMenuAnchor(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
        slotProps={{ paper: { sx: { mt: 0.5, width: 300 } } }}
      >
        <MenuItem onClick={() => exportResults("csv")}>
          <ListItemIcon>
            <Iconify icon="solar:document-text-linear" width={14} />
          </ListItemIcon>
          <ListItemText
            {...EXPORT_MENU_TEXT_PROPS}
            primary="Export CSV"
            secondary="Filtered calls and evaluation scores as CSV"
          />
        </MenuItem>
        {hasStepTrajectories && (
          <MenuItem onClick={() => exportResults("rlds_jsonl")}>
            <ListItemIcon>
              <Iconify icon="solar:database-linear" width={14} />
            </ListItemIcon>
            <ListItemText
              {...EXPORT_MENU_TEXT_PROPS}
              primary="Export RLDS (JSONL)"
              secondary="Step-level visual trajectories as RLDS JSONL"
            />
          </MenuItem>
        )}
        {hasStepTrajectories && (
          <MenuItem onClick={() => exportResults("sft_jsonl")}>
            <ListItemIcon>
              <Iconify icon="solar:chat-square-code-linear" width={14} />
            </ListItemIcon>
            <ListItemText
              {...EXPORT_MENU_TEXT_PROPS}
              primary="Export SFT (JSONL)"
              secondary="Measured episodes formatted for supervised fine-tuning"
            />
          </MenuItem>
        )}
      </Menu>
    </>
  );
}
