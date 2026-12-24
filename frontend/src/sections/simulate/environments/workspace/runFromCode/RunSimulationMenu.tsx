import { useContext, useEffect, useRef, useState } from "react";
import { QueryClientContext, useQuery } from "@tanstack/react-query";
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
import { listHarnessEnvironments } from "src/api/simulate-environments/harnessEnvironments";
import { runGroupCandidateCountKey } from "src/api/simulate-environments/runGroups";
import { useAnyDrawerOpen } from "src/hooks/use-drawer-stack";

import RunInMoreEnvironmentsDialog from "../run/RunInMoreEnvironmentsDialog";
import { RUN_GROUP_COPY } from "../runs/detail/live/runGroups.constants";
import { WORKSPACE_COPY } from "../workspace.constants";
import RunFromCodeDrawer from "./RunFromCodeDrawer";
import SuiteSchedulesDrawer from "./SuiteSchedulesDrawer";

interface RunSimulationMenuProps {
  env: {
    id: string;
    name?: string;
    versioning?: { enabled?: boolean };
    agentVersion?: { id?: string; version_number?: number } | null;
    testSubject?: {
      id?: string;
      name?: string | null;
      active_version?: string | null;
      active_version_id?: string | null;
    } | null;
  };
  canRun: boolean;
  runBlockedReason?: string;
  // A real environment row; others have no ID a client could run.
  backed: boolean;
  trials: number;
  onRunHere: () => void;
  // The environment version the header has selected; a new schedule pins it.
  envVersionId?: string | null;
}

interface RunChoice {
  id: string;
  icon: string;
  title: string;
  body: string;
  disabled?: boolean;
  showChevron?: boolean;
  onClick: () => void;
}

function SameAgentCountProbe({
  agentDefinitionId,
  onCount,
}: {
  agentDefinitionId: string;
  onCount: (count: number) => void;
}) {
  const { data } = useQuery({
    queryKey: runGroupCandidateCountKey(agentDefinitionId),
    queryFn: async () => {
      const response = await listHarnessEnvironments({
        page: 1,
        limit: 1,
        search: undefined,
        status: undefined,
        agentType: undefined,
        agentDefinitionId,
      });
      const total = typeof response?.count === "number" ? response.count : 0;
      return Math.max(0, total - 1);
    },
    staleTime: 30000,
    meta: { errorHandled: true },
  });

  useEffect(() => {
    if (typeof data === "number") {
      onCount(data);
    }
  }, [data, onCount]);
  return null;
}

// The design's Run simulation ▾: one primary button opening a menu with Run
// here (start now), Run from code (the same run from a client) and Schedule
// (recurring runs of a named suite).
export default function RunSimulationMenu({
  env,
  canRun,
  runBlockedReason,
  backed,
  trials,
  onRunHere,
  envVersionId,
}: RunSimulationMenuProps) {
  const buttonRef = useRef<HTMLButtonElement | null>(null);
  const [anchor, setAnchor] = useState<HTMLElement | null>(null);
  const [codeOpen, setCodeOpen] = useState(false);
  const [moreEnvironmentsOpen, setMoreEnvironmentsOpen] = useState(false);
  const [otherEnvironmentCount, setOtherEnvironmentCount] = useState<
    number | null
  >(null);
  const queryClient = useContext(QueryClientContext);
  const { allowed: liveViewAllowed } = useFeatureAllowed(
    CAPABILITY.SIMULATE_LIVE_VIEW,
  );
  const currentAgentId = env?.testSubject?.id ?? null;
  const [tooltipOpen, setTooltipOpen] = useState(false);
  const [scheduleOpen, setScheduleOpen] = useState(false);
  const drawerOpen = useAnyDrawerOpen();
  useEffect(() => {
    if (drawerOpen || canRun) {
      setTooltipOpen(false);
    }
  }, [drawerOpen, canRun]);
  const close = () => setAnchor(null);

  const resolveMoreEnvironmentsHint = () => {
    if (!backed) {
      return RUN_GROUP_COPY.menu.unsavedHint;
    }
    if (!currentAgentId) {
      return RUN_GROUP_COPY.menu.noAgentHint;
    }
    if (otherEnvironmentCount !== null) {
      return RUN_GROUP_COPY.menu.hintWithCount(otherEnvironmentCount);
    }
    return RUN_GROUP_COPY.menu.hint;
  };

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
            body: resolveMoreEnvironmentsHint(),
            disabled: !backed || !currentAgentId,
            showChevron: true,
            onClick: () => {
              close();
              setMoreEnvironmentsOpen(true);
            },
          },
        ]
      : []),
    {
      id: "schedule",
      icon: "solar:calendar-linear",
      title: WORKSPACE_COPY.schedule,
      body: backed
        ? WORKSPACE_COPY.scheduleHint
        : WORKSPACE_COPY.scheduleUnsaved,
      disabled: !backed,
      onClick: () => {
        close();
        setScheduleOpen(true);
      },
    },
  ];

  return (
    <>
      {liveViewAllowed &&
        backed &&
        Boolean(queryClient) &&
        Boolean(anchor) &&
        Boolean(currentAgentId) && (
          <SameAgentCountProbe
            agentDefinitionId={currentAgentId!}
            onCount={setOtherEnvironmentCount}
          />
        )}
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
            ref={buttonRef}
            variant="contained"
            color="primary"
            size="small"
            disabled={!canRun}
            aria-haspopup="menu"
            aria-expanded={anchor ? "true" : undefined}
            onClick={(event) => setAnchor(event.currentTarget)}
            startIcon={<Iconify icon="solar:play-bold" width={14} />}
            endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={13} />}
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
              width={14}
              sx={{ mt: "2px", flexShrink: 0, color: "text.secondary" }}
            />
            <Box minWidth={0} flex={1}>
              <Typography sx={{ typography: "s1", fontWeight: 600 }}>
                {choice.title}
              </Typography>
              <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                {choice.body}
              </Typography>
            </Box>
            {choice.showChevron && (
              <Iconify
                icon="solar:alt-arrow-right-linear"
                width={15}
                sx={{ mt: "2px", flexShrink: 0, color: "text.secondary" }}
              />
            )}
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
          anchorEl={buttonRef.current}
          onClose={() => setMoreEnvironmentsOpen(false)}
          env={env}
          trials={trials}
        />
      )}
      {backed && (
        <SuiteSchedulesDrawer
          open={scheduleOpen}
          onClose={() => setScheduleOpen(false)}
          env={env}
          trials={trials}
          envVersionId={envVersionId}
        />
      )}
    </>
  );
}
