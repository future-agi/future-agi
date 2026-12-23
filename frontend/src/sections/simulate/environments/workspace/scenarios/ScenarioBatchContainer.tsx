import type { MouseEvent, ReactNode } from "react";
import { useState } from "react";
import {
  Box,
  Button,
  ButtonBase,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";

import Iconify from "src/components/iconify";
import { fDateTimeLocal, relativeTime } from "src/utils/format-time";
import { VersionBadge } from "../versions/VersionBadge";
import {
  SCENARIO_BATCH_SOURCE,
  UNBATCHED_GROUP_ID,
  type ScenarioBatch,
  type ScenarioBatchSource,
} from "./scenarioBatchUtils";

interface BatchSourceDescriptor {
  readonly label: string;
  readonly phrase: string;
  readonly icon: string;
  readonly isBuiltEnvironment: boolean;
}

const DEFAULT_SOURCE_DESCRIPTOR: BatchSourceDescriptor = {
  label: "Imported",
  phrase: "Imported",
  icon: "solar:layers-minimalistic-linear",
  isBuiltEnvironment: false,
};

const SOURCE_DESCRIPTORS: Record<ScenarioBatchSource, BatchSourceDescriptor> = {
  [SCENARIO_BATCH_SOURCE.DERIVED]: {
    label: "Auto-derived",
    phrase: "Written from the agent",
    icon: "solar:magic-stick-3-linear",
    isBuiltEnvironment: true,
  },
  [SCENARIO_BATCH_SOURCE.MANUAL]: {
    label: "Added manually",
    phrase: "By hand",
    icon: "solar:pen-2-linear",
    isBuiltEnvironment: false,
  },
  [SCENARIO_BATCH_SOURCE.CHAT]: {
    label: "From chat",
    phrase: "In chat",
    icon: "solar:chat-round-line-linear",
    isBuiltEnvironment: false,
  },
  [SCENARIO_BATCH_SOURCE.EXTEND]: {
    label: "Extended",
    phrase: "Extended",
    icon: "solar:magic-stick-3-linear",
    isBuiltEnvironment: false,
  },
  [SCENARIO_BATCH_SOURCE.REBUILD]: {
    label: "Added by a rebuild",
    phrase: "By a rebuild",
    icon: "solar:restart-linear",
    isBuiltEnvironment: false,
  },
  [SCENARIO_BATCH_SOURCE.SESSION]: {
    label: "From Observe sessions",
    phrase: "From production sessions",
    icon: "solar:server-linear",
    isBuiltEnvironment: false,
  },
  [SCENARIO_BATCH_SOURCE.CALL]: {
    label: "From Observe calls",
    phrase: "From production calls",
    icon: "solar:phone-linear",
    isBuiltEnvironment: false,
  },
  [SCENARIO_BATCH_SOURCE.TRACE]: {
    label: "From production trace",
    phrase: "From production traces",
    icon: "solar:server-linear",
    isBuiltEnvironment: false,
  },
  [SCENARIO_BATCH_SOURCE.TRANSCRIPT]: {
    label: "From an uploaded transcript",
    phrase: "From an uploaded transcript",
    icon: "solar:document-text-linear",
    isBuiltEnvironment: false,
  },
  [SCENARIO_BATCH_SOURCE.DATASET]: {
    label: "Imported from dataset",
    phrase: "From a dataset",
    icon: "solar:database-linear",
    isBuiltEnvironment: false,
  },
  [SCENARIO_BATCH_SOURCE.EPOCH]: {
    label: "From an epoch",
    phrase: "From an epoch",
    icon: "solar:magic-stick-3-linear",
    isBuiltEnvironment: false,
  },
  [SCENARIO_BATCH_SOURCE.RELEASE]: {
    label: "From a release",
    phrase: "From a release",
    icon: "solar:layers-minimalistic-linear",
    isBuiltEnvironment: false,
  },
  [SCENARIO_BATCH_SOURCE.BACKFILL]: DEFAULT_SOURCE_DESCRIPTOR,
};

export interface ScenarioBatchYieldSummary {
  readonly runnableCount: number;
  readonly totalCount: number;
  readonly notProvedCount?: number;
  readonly onNotProvedClick?: () => void;
}

export interface ScenarioBatchContainerProps {
  readonly batch: ScenarioBatch;
  readonly scenarioCount: number;
  readonly countIsPartial?: boolean;
  readonly latest?: boolean;
  readonly open?: boolean;
  readonly onToggle?: () => void;
  readonly yieldSummary?: ScenarioBatchYieldSummary | null;
  readonly children?: ReactNode;
}

function resolveAuthorName(batch: ScenarioBatch): string {
  const actorName = batch.added_by?.name.trim();
  return actorName && actorName.length > 0 ? actorName : "System";
}

function initialsFromName(fullName: string): string {
  return fullName
    .split(/\s+/)
    .filter(Boolean)
    .slice(0, 2)
    .map((segment) => segment[0])
    .join("")
    .toUpperCase();
}

function formatScenarioCount(count: number): string {
  return count === 1 ? "1 scenario" : String(count) + " scenarios";
}

function descriptorForSource(source: string): BatchSourceDescriptor {
  return (
    SOURCE_DESCRIPTORS[source as ScenarioBatchSource] ??
    DEFAULT_SOURCE_DESCRIPTOR
  );
}

function buildHeadline(
  batch: ScenarioBatch,
  authorName: string,
  scenarioCount: number,
  descriptor: BatchSourceDescriptor,
  countIsPartial: boolean,
): string {
  if (batch.id === UNBATCHED_GROUP_ID) {
    return batch.label || "Earlier scenarios";
  }
  if (descriptor.isBuiltEnvironment) {
    return authorName + " built the environment";
  }
  if (countIsPartial) {
    return authorName + " added scenarios";
  }
  return authorName + " added " + formatScenarioCount(scenarioCount);
}

export default function ScenarioBatchContainer({
  batch,
  scenarioCount,
  countIsPartial = false,
  latest = false,
  open,
  onToggle,
  yieldSummary = null,
  children,
}: ScenarioBatchContainerProps) {
  const [internalOpen, setInternalOpen] = useState(true);
  const isControlled = open !== undefined;
  const isOpen = isControlled ? open : internalOpen;

  const handleToggle = () => {
    if (!isControlled) {
      setInternalOpen((previous) => !previous);
    }
    onToggle?.();
  };

  const handleToggleButtonClick = (event: MouseEvent<HTMLButtonElement>) => {
    event.stopPropagation();
    handleToggle();
  };

  const handleNotProvedClick = (event: MouseEvent<HTMLButtonElement>) => {
    event.stopPropagation();
    yieldSummary?.onNotProvedClick?.();
  };

  const authorName = resolveAuthorName(batch);
  const descriptor = descriptorForSource(batch.source);
  const headline = buildHeadline(
    batch,
    authorName,
    scenarioCount,
    descriptor,
    countIsPartial,
  );
  const relativeWhen = batch.added_at ? relativeTime(batch.added_at) : null;
  const formattedTimestamp = batch.added_at
    ? fDateTimeLocal(batch.added_at)
    : "";
  const trimmedBatchLabel =
    batch.id !== UNBATCHED_GROUP_ID ? batch.label.trim() : "";
  const tooltipText = [
    descriptor.label,
    trimmedBatchLabel || null,
    formattedTimestamp || null,
  ]
    .filter((segment): segment is string => Boolean(segment))
    .join(" · ");

  const detailSegments = [
    descriptor.phrase,
    relativeWhen && relativeWhen !== "—" ? relativeWhen : null,
    batch.version_label ? "→ scenarios " + batch.version_label : null,
  ].filter((segment): segment is string => Boolean(segment));

  const runnableLine =
    yieldSummary && yieldSummary.runnableCount < yieldSummary.totalCount
      ? String(yieldSummary.runnableCount) +
        " of " +
        String(yieldSummary.totalCount) +
        " can run"
      : null;

  const notProvedCount = yieldSummary?.notProvedCount ?? 0;

  return (
    <Box
      id={"batch-" + batch.id}
      data-testid={"scenario-batch-container-" + batch.id}
      sx={{
        // Open, the last row's own line closes the batch.
        borderBottom: isOpen ? "none" : "1px solid",
        borderColor: "divider",
        borderRadius: 0,
        overflow: "visible",
        bgcolor: "background.paper",
      }}
    >
      {/* The whole row takes the mouse; from the keyboard its Hide or Show
          button does the same. */}
      <Stack
        role="presentation"
        direction="row"
        alignItems="center"
        onClick={handleToggle}
        sx={{
          px: 1.5,
          py: 1.25,
          cursor: "pointer",
          columnGap: 1.5,
        }}
      >
        {/* The row spans the whole table; both ends stick to the scrolled view. */}
        <Stack
          direction="row"
          alignItems="center"
          columnGap={1.5}
          sx={{ position: "sticky", left: 12, minWidth: 0 }}
        >
          <Box
            aria-hidden="true"
            sx={{
              width: 30,
              height: 30,
              borderRadius: "50%",
              flexShrink: 0,
              display: "grid",
              placeItems: "center",
              bgcolor: "background.accent",
              color: "text.primary",
              typography: "s2",
              fontWeight: 600,
            }}
          >
            {initialsFromName(authorName)}
          </Box>

          <Box sx={{ minWidth: 0 }}>
            <Stack direction="row" alignItems="center" spacing={1}>
              <Typography
                noWrap
                sx={{
                  typography: "s1",
                  fontWeight: 500,
                  color: "text.primary",
                }}
              >
                {headline}
              </Typography>
              {latest && <VersionBadge label="Latest" />}
            </Stack>

            <Stack
              direction="row"
              alignItems="center"
              spacing={0.75}
              sx={{
                mt: 0.25,
                minWidth: 0,
                flexWrap: "wrap",
                color: "text.tertiary",
              }}
            >
              <Tooltip arrow placement="bottom-start" title={tooltipText}>
                <Stack
                  direction="row"
                  alignItems="center"
                  spacing={0.625}
                  sx={{ minWidth: 0 }}
                >
                  <Iconify
                    icon={descriptor.icon}
                    width={11}
                    sx={{ flexShrink: 0 }}
                  />
                  <Typography
                    noWrap
                    sx={{ typography: "s3", color: "inherit" }}
                  >
                    {detailSegments.join(" · ")}
                  </Typography>
                </Stack>
              </Tooltip>

              {runnableLine && (
                <Typography
                  noWrap
                  sx={{ typography: "s3", color: "inherit", flexShrink: 0 }}
                >
                  {"· " + runnableLine}
                </Typography>
              )}

              {notProvedCount > 0 && (
                <>
                  <Typography sx={{ typography: "s3", color: "inherit" }}>
                    ·
                  </Typography>
                  {yieldSummary?.onNotProvedClick ? (
                    <Tooltip
                      arrow
                      describeChild
                      title="Scenarios still waiting on proof"
                    >
                      <ButtonBase
                        onClick={handleNotProvedClick}
                        sx={{
                          typography: "s3",
                          color: "text.secondary",
                          flexShrink: 0,
                          textDecoration: "underline dotted",
                          textUnderlineOffset: 3,
                          "&:hover": { color: "text.primary" },
                        }}
                      >
                        {String(notProvedCount) + " not proved"}
                      </ButtonBase>
                    </Tooltip>
                  ) : (
                    <Typography
                      noWrap
                      sx={{
                        typography: "s3",
                        color: "text.secondary",
                        flexShrink: 0,
                      }}
                    >
                      {String(notProvedCount) + " not proved"}
                    </Typography>
                  )}
                </>
              )}
            </Stack>
          </Box>
        </Stack>

        <Button
          size="small"
          variant="outlined"
          color="inherit"
          aria-expanded={isOpen}
          onClick={handleToggleButtonClick}
          endIcon={
            <Iconify
              icon={
                isOpen
                  ? "solar:alt-arrow-up-linear"
                  : "solar:alt-arrow-down-linear"
              }
              width={13}
            />
          }
          sx={{
            position: "sticky",
            right: 12,
            ml: "auto",
            flexShrink: 0,
            whiteSpace: "nowrap",
          }}
        >
          {isOpen
            ? "Hide " + String(scenarioCount)
            : "Show " + formatScenarioCount(scenarioCount)}
        </Button>
      </Stack>

      {isOpen && (
        <Box sx={{ borderTop: "1px solid", borderColor: "divider" }}>
          {children}
        </Box>
      )}
    </Box>
  );
}
