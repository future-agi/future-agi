import { useState } from "react";
import {
  Button,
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
import { RUN_MARK, useMarkRun } from "src/api/simulate-environments/runMarks";
import ViewerLock from "../../../../components/ViewerLock";
import useSimulationAccess from "../../../../hooks/useSimulationAccess";
import { WORKSPACE_COPY } from "../../../workspace.constants";
import { RUN_MARK_COPY as COPY } from "../../runMark.constants";
import type { RunMark } from "./runPage.types";

const MARKS = [RUN_MARK.BRIDGE, RUN_MARK.BASELINE] as const;

const MENU_TEXT_PROPS = {
  primaryTypographyProps: { typography: "s2", fontWeight: 500 },
  secondaryTypographyProps: {
    typography: "s3",
    color: "text.tertiary",
    sx: { whiteSpace: "normal" },
  },
} as const;

interface RunMarkMenuProps {
  executionId: string;
  mark: RunMark | null;
}

/** Marks a finished run as a bridge run or a new baseline; the button names the mark it has. */
export default function RunMarkMenu({ executionId, mark }: RunMarkMenuProps) {
  const [anchor, setAnchor] = useState<HTMLElement | null>(null);
  const access = useSimulationAccess();
  const save = useMarkRun(executionId);

  const choose = (kind: RunMark | null) => {
    setAnchor(null);
    if (kind === mark) return;
    save.mutate(kind, {
      onSuccess: () =>
        enqueueSnackbar(COPY.saved[kind ?? "none"], { variant: "success" }),
    });
  };
  const buttonProps = {
    size: "small" as const,
    "aria-haspopup": "menu" as const,
    "aria-expanded": anchor ? true : undefined,
    disabled: !access.canEdit || save.isPending,
    onClick: (event: React.MouseEvent<HTMLElement>) =>
      setAnchor(event.currentTarget),
  };

  return (
    <>
      <ViewerLock locked={!access.canEdit} title={WORKSPACE_COPY.viewer.edit}>
        {mark ? (
          <Button
            {...buttonProps}
            variant="outlined"
            startIcon={<Iconify icon={COPY.icon[mark]} width={14} />}
            endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={13} />}
          >
            {COPY.label[mark]}
          </Button>
        ) : (
          <CustomTooltip show title={COPY.action} size="small" arrow>
            {/* A disabled button still shows its tooltip. */}
            <span>
              <IconButton {...buttonProps} aria-label={COPY.action}>
                <Iconify icon="solar:flag-linear" width={16} />
              </IconButton>
            </span>
          </CustomTooltip>
        )}
      </ViewerLock>
      <Menu
        open={Boolean(anchor)}
        anchorEl={anchor}
        onClose={() => setAnchor(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
        slotProps={{ paper: { sx: { mt: 0.5, width: 300 } } }}
      >
        {MARKS.map((kind) => (
          <MenuItem
            key={kind}
            selected={kind === mark}
            onClick={() => choose(kind)}
          >
            <ListItemIcon>
              <Iconify icon={COPY.icon[kind]} width={14} />
            </ListItemIcon>
            <ListItemText
              {...MENU_TEXT_PROPS}
              primary={COPY.label[kind]}
              secondary={COPY.hint[kind]}
            />
          </MenuItem>
        ))}
        {mark && <Divider />}
        {mark && (
          <MenuItem onClick={() => choose(null)}>
            <ListItemIcon>
              <Iconify icon="solar:close-circle-linear" width={14} />
            </ListItemIcon>
            <ListItemText {...MENU_TEXT_PROPS} primary={COPY.clear} />
          </MenuItem>
        )}
      </Menu>
    </>
  );
}
