import { useEffect, useState } from "react";
import {
  Box,
  Button,
  Menu,
  MenuItem,
  Tooltip,
  Typography,
} from "@mui/material";

import Iconify from "src/components/iconify";
import { useAnyDrawerOpen } from "src/hooks/use-drawer-stack";

import { WORKSPACE_COPY } from "../workspace.constants";
import RunFromCodeDrawer from "./RunFromCodeDrawer";

interface RunSimulationMenuProps {
  env: { id: string; name?: string };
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

// The design's Run simulation ▾: one primary button opening a menu with Run
// here (start now) and Run from code (the same run from a client).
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
  const [tooltipOpen, setTooltipOpen] = useState(false);
  const drawerOpen = useAnyDrawerOpen();
  useEffect(() => {
    if (drawerOpen || canRun) {
      setTooltipOpen(false);
    }
  }, [drawerOpen, canRun]);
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
  ];

  return (
    <>
      {/* The theme's tooltip; an empty title shows none while it can run or a drawer is open. */}
      <Tooltip
        title={canRun || drawerOpen ? "" : runBlockedReason ?? ""}
        open={!canRun && !drawerOpen && tooltipOpen}
        onOpen={() => {
          if (!drawerOpen && !canRun) setTooltipOpen(true);
        }}
        onClose={() => setTooltipOpen(false)}
        disableInteractive
        arrow
      >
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
    </>
  );
}
