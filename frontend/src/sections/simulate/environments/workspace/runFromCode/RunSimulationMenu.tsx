import { useState } from "react";
import {
  Box,
  Button,
  Menu,
  MenuItem,
  Tooltip,
  Typography,
} from "@mui/material";

import Iconify from "src/components/iconify";
import { CAPABILITY, useFeatureAllowed } from "src/hooks/useCapabilities";

import RunInMoreEnvironmentsDialog from "../run/RunInMoreEnvironmentsDialog";
import { RUN_GROUP_COPY } from "../runs/detail/live/runGroups.constants";
import { WORKSPACE_COPY } from "../workspace.constants";
import RunFromCodeDrawer from "./RunFromCodeDrawer";

interface RunSimulationMenuProps {
  env: {
    id: string;
    name?: string;
    testSubject?: { id?: string; name?: string | null } | null;
  };
  canRun: boolean;
  runBlockedReason?: string;
  // A real environment row; others have no ID a client could run.
  backed: boolean;
  trials: number;
  onRunHere: () => void;
}

interface RunChoice {
  id: string;
  icon: string;
  title: string;
  body: string;
  disabled?: boolean;
  onClick: () => void;
}

export default function RunSimulationMenu({
  env,
  canRun,
  runBlockedReason,
  backed,
  trials,
  onRunHere,
}: RunSimulationMenuProps) {
  const [anchor, setAnchor] = useState<HTMLElement | null>(null);
  const [codeOpen, setCodeOpen] = useState(false);
  const [moreEnvironmentsOpen, setMoreEnvironmentsOpen] = useState(false);
  const { allowed: liveViewAllowed } = useFeatureAllowed(
    CAPABILITY.SIMULATE_LIVE_VIEW,
  );
  const close = () => setAnchor(null);
  const choices: RunChoice[] = [
    {
      id: "here",
      icon: "solar:play-circle-linear",
      title: WORKSPACE_COPY.runHere,
      body: WORKSPACE_COPY.runHereHint,
      onClick: () => {
        close();
        onRunHere();
      },
    },
    {
      id: "code",
      icon: "solar:code-linear",
      title: WORKSPACE_COPY.runFromCode,
      body: backed
        ? WORKSPACE_COPY.runFromCodeHint
        : WORKSPACE_COPY.runFromCodeUnsaved,
      disabled: !backed,
      onClick: () => {
        close();
        setCodeOpen(true);
      },
    },
    ...(liveViewAllowed
      ? [
          {
            id: "more-environments",
            icon: "solar:layers-linear",
            title: RUN_GROUP_COPY.menu.title,
            body: backed
              ? RUN_GROUP_COPY.menu.hint
              : RUN_GROUP_COPY.menu.unsavedHint,
            disabled: !backed,
            onClick: () => {
              close();
              setMoreEnvironmentsOpen(true);
            },
          },
        ]
      : []),
  ];

  return (
    <>
      {/* The theme's tooltip; an empty title shows none while it can run. */}
      <Tooltip title={canRun ? "" : runBlockedReason ?? ""} arrow>
        <span>
          <Button
            variant="contained"
            color="primary"
            size="small"
            disabled={!canRun}
            aria-haspopup="menu"
            aria-expanded={anchor ? "true" : undefined}
            onClick={(event) => setAnchor(event.currentTarget)}
            startIcon={<Iconify icon="solar:play-bold" width={15} />}
            endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={14} />}
            sx={{ whiteSpace: "nowrap" }}
          >
            {WORKSPACE_COPY.run}
          </Button>
        </span>
      </Tooltip>
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={close}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
        slotProps={{ paper: { sx: { width: 360, mt: 0.5 } } }}
      >
        {choices.map((choice) => (
          <MenuItem
            key={choice.id}
            onClick={choice.onClick}
            disabled={choice.disabled}
            sx={{
              alignItems: "flex-start",
              gap: 1.25,
              py: 1,
              whiteSpace: "normal",
            }}
          >
            <Iconify
              icon={choice.icon}
              width={16}
              sx={{ mt: "2px", flexShrink: 0, color: "text.secondary" }}
            />
            <Box minWidth={0}>
              <Typography sx={{ typography: "s1", fontWeight: 600 }}>
                {choice.title}
              </Typography>
              <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                {choice.body}
              </Typography>
            </Box>
          </MenuItem>
        ))}
      </Menu>
      {backed && (
        <RunFromCodeDrawer
          open={codeOpen}
          onClose={() => setCodeOpen(false)}
          env={env}
          trials={trials}
        />
      )}
      {liveViewAllowed && backed && moreEnvironmentsOpen && (
        <RunInMoreEnvironmentsDialog
          open={moreEnvironmentsOpen}
          onClose={() => setMoreEnvironmentsOpen(false)}
          env={env}
          trials={trials}
        />
      )}
    </>
  );
}
