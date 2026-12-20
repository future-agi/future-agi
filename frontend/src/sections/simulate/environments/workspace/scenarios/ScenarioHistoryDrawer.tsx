import {
  Box,
  Button,
  Skeleton,
  Stack,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import SideDrawer from "../../components/SideDrawer";
import {
  SCENARIO_HISTORY_KIND,
  useInfiniteScenarioHistory,
  type ScenarioHistoryItem,
  type ScenarioHistoryKind,
} from "src/api/simulate-environments/scenarioHistory";

const DAY_MS = 24 * 3600 * 1000;

const DOT_SHAPE_BY_KIND = {
  [SCENARIO_HISTORY_KIND.RUN]: "square",
  [SCENARIO_HISTORY_KIND.SUITE_VERSION]: "circle",
  [SCENARIO_HISTORY_KIND.EVIDENCE_IMPORT]: "circle",
  [SCENARIO_HISTORY_KIND.ENVIRONMENT_VERSION]: "diamond",
} as const;

type HistoryDotShape =
  (typeof DOT_SHAPE_BY_KIND)[keyof typeof DOT_SHAPE_BY_KIND];

const INITIAL_BUILD_ORIGINS: ReadonlySet<string> = new Set([
  "authoring",
  "derived",
]);

const ORIGIN_HOW_LABEL: Record<string, string> = {
  authoring: "when the environment was built",
  derived: "when the environment was built",
  extend: "extended",
  manual: "by hand",
  chat: "in chat",
  nudge: "by a rebuild",
  rebuild: "by a rebuild",
  fix: "from an epoch",
  epoch: "from an epoch",
  release: "from release",
  session: "from sessions",
  trace: "from traces",
  transcript: "from transcripts",
  dataset: "from a dataset",
  call: "from calls",
  backfill: "backfilled",
};

const ENVIRONMENT_VERSION_CHANGE_NOTE =
  "Runs before and after this aren't the same test";

export interface ScenarioHistoryDrawerProps {
  open: boolean;
  onClose: () => void;
  envId: string;
  scenarioCount: number;
  batchCount?: number;
}

function formatOccurredAt(isoTimestamp: string): string {
  const parsedDate = new Date(isoTimestamp);
  if (Number.isNaN(parsedDate.getTime())) return "";
  const timeText = parsedDate.toLocaleTimeString(undefined, {
    hour: "2-digit",
    minute: "2-digit",
  });
  const startOfToday = new Date();
  startOfToday.setHours(0, 0, 0, 0);
  if (parsedDate >= startOfToday) return "Today, " + timeText;
  if (parsedDate >= new Date(startOfToday.getTime() - DAY_MS)) {
    return "Yesterday, " + timeText;
  }
  const dateText = parsedDate.toLocaleDateString(undefined, {
    day: "numeric",
    month: "short",
  });
  return dateText + ", " + timeText;
}

function actorInitials(actorName: string): string {
  return actorName
    .split(/\s+/)
    .filter(Boolean)
    .slice(0, 2)
    .map((part) => part[0].toUpperCase())
    .join("");
}

function formatBatchDetail(item: ScenarioHistoryItem): string {
  const howText = item.origin ? ORIGIN_HOW_LABEL[item.origin] : undefined;
  const summaryText = item.summary.trim();

  if (item.origin && INITIAL_BUILD_ORIGINS.has(item.origin)) {
    const base =
      item.scenario_count !== null
        ? "Built the environment · " + String(item.scenario_count)
        : "Built the environment";
    return summaryText ? base + " · " + summaryText : base;
  }

  if (item.scenario_count !== null) {
    const additionText = howText
      ? "+" + String(item.scenario_count) + " " + howText
      : "+" + String(item.scenario_count);
    return summaryText ? additionText + " · " + summaryText : additionText;
  }

  return [item.title, summaryText].filter(Boolean).join(" · ");
}

function formatRunHeadline(item: ScenarioHistoryItem): string {
  const baseLabel =
    item.run_number !== null ? "Run #" + String(item.run_number) : item.title;
  if (item.pass_rate !== null) {
    return baseLabel + " · " + String(Math.round(item.pass_rate)) + "% passed";
  }
  return baseLabel;
}

function isBatchKind(kind: ScenarioHistoryKind): boolean {
  return (
    kind === SCENARIO_HISTORY_KIND.SUITE_VERSION ||
    kind === SCENARIO_HISTORY_KIND.EVIDENCE_IMPORT
  );
}

function HistoryTimelineDot({
  itemId,
  shape,
}: {
  itemId: string;
  shape: HistoryDotShape;
}) {
  const isDiamond = shape === "diamond";
  const isSquare = shape === "square";
  return (
    <Box
      data-testid={"history-dot-" + itemId}
      data-shape={shape}
      sx={{
        width: 11,
        height: 11,
        borderRadius: isSquare || isDiamond ? "2px" : "50%",
        flexShrink: 0,
        mt: "4px",
        border: "2px solid",
        borderColor: isDiamond ? "text.primary" : "text.disabled",
        bgcolor: "background.paper",
        position: "relative",
        zIndex: 1,
        ...(isDiamond && { transform: "rotate(45deg) scale(0.85)" }),
      }}
    />
  );
}

export default function ScenarioHistoryDrawer({
  open,
  onClose,
  envId,
  scenarioCount,
  batchCount,
}: ScenarioHistoryDrawerProps) {
  const historyQuery = useInfiniteScenarioHistory(
    envId,
    {},
    { enabled: open },
  );
  const items = historyQuery.data?.pages.flatMap((page) => page.results) ?? [];
  const resolvedBatchCount =
    batchCount ?? items.filter((item) => isBatchKind(item.kind)).length;

  return (
    <SideDrawer open={open} onClose={onClose} width={480}>
      <Box
        sx={{
          height: "100%",
          display: "flex",
          flexDirection: "column",
          minHeight: 0,
        }}
      >
        <Box
          sx={{
            px: 2.5,
            py: 1.5,
            pr: 5,
            borderBottom: "1px solid",
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Typography
            sx={{ typography: "s1", fontWeight: 600, color: "text.primary" }}
          >
            Scenario history
          </Typography>
          <Typography
            sx={{
              typography: "s3",
              color: "text.tertiary",
              fontVariantNumeric: "tabular-nums",
              mt: 0.25,
            }}
          >
            <Box
              component="span"
              sx={{ color: "text.primary", fontWeight: 600 }}
            >
              {String(scenarioCount) +
                " scenario" +
                (scenarioCount === 1 ? "" : "s")}
            </Box>
            {" · " +
              String(resolvedBatchCount) +
              " batch" +
              (resolvedBatchCount === 1 ? "" : "es") +
              " · newest first"}
          </Typography>
        </Box>

        <Box sx={{ flex: 1, minHeight: 0, overflowY: "auto", py: 1 }}>
          {historyQuery.isLoading ? (
            <Stack
              spacing={1.5}
              sx={{ px: 2.5, py: 1.5 }}
              data-testid="scenario-history-loading"
            >
              <Skeleton variant="rounded" height={48} />
              <Skeleton variant="rounded" height={48} />
              <Skeleton variant="rounded" height={48} />
            </Stack>
          ) : historyQuery.isError ? (
            <Stack
              spacing={1.25}
              alignItems="flex-start"
              sx={{ px: 2.5, py: 2 }}
            >
              <Typography sx={{ typography: "s1", color: "text.secondary" }}>
                {"Couldn’t load scenario history."}
              </Typography>
              <Button
                size="small"
                variant="outlined"
                color="inherit"
                onClick={() => void historyQuery.refetch()}
              >
                Retry
              </Button>
            </Stack>
          ) : items.length === 0 ? (
            <Box sx={{ px: 2.5, py: 3 }}>
              <Typography sx={{ typography: "s1", color: "text.secondary" }}>
                No scenario history yet.
              </Typography>
            </Box>
          ) : (
            <Box sx={{ position: "relative" }}>
              {items.map((item, index) => {
                const hasNext = index < items.length - 1;
                const shape = DOT_SHAPE_BY_KIND[item.kind];

                const rowSx = {
                  position: "relative",
                  mx: 1,
                  px: 1.5,
                  py: 1.25,
                  borderRadius: "6px",
                  ...(hasNext && {
                    "&::after": {
                      content: '""',
                      position: "absolute",
                      left: 17,
                      top: 20,
                      height: "100%",
                      width: "1px",
                      bgcolor: "divider",
                    },
                  }),
                } as const;

                if (item.kind === SCENARIO_HISTORY_KIND.ENVIRONMENT_VERSION) {
                  const envHeading = item.version_label
                    ? "Environment " + item.version_label
                    : item.title;
                  return (
                    <Stack
                      key={item.id}
                      direction="row"
                      spacing={1.25}
                      sx={rowSx}
                    >
                      <HistoryTimelineDot itemId={item.id} shape={shape} />
                      <Box minWidth={0} flex={1}>
                        <Typography
                          sx={{ typography: "s3", color: "text.tertiary" }}
                        >
                          {formatOccurredAt(item.occurred_at)}
                        </Typography>
                        <Typography
                          sx={{
                            typography: "s1",
                            fontWeight: 600,
                            color: "text.primary",
                          }}
                        >
                          {envHeading}
                        </Typography>
                        {item.summary && (
                          <Typography
                            sx={{
                              typography: "s3",
                              color: "text.tertiary",
                              mt: 0.25,
                            }}
                          >
                            {item.summary}
                          </Typography>
                        )}
                        <Typography
                          sx={{
                            typography: "s3",
                            color: "text.disabled",
                            mt: 0.25,
                          }}
                        >
                          {ENVIRONMENT_VERSION_CHANGE_NOTE}
                        </Typography>
                      </Box>
                    </Stack>
                  );
                }

                if (item.kind === SCENARIO_HISTORY_KIND.RUN) {
                  const scenarioLine =
                    item.scenario_count !== null
                      ? String(item.scenario_count) +
                        " scenario" +
                        (item.scenario_count === 1 ? "" : "s")
                      : item.summary || "All scenarios";
                  return (
                    <Stack
                      key={item.id}
                      direction="row"
                      spacing={1.25}
                      sx={rowSx}
                    >
                      <HistoryTimelineDot itemId={item.id} shape={shape} />
                      <Box minWidth={0} flex={1}>
                        <Typography
                          sx={{ typography: "s3", color: "text.tertiary" }}
                        >
                          {formatOccurredAt(item.occurred_at)}
                        </Typography>
                        <Stack
                          direction="row"
                          alignItems="center"
                          spacing={0.75}
                        >
                          <Iconify
                            icon="solar:play-linear"
                            width={12}
                            sx={{ color: "text.secondary", flexShrink: 0 }}
                          />
                          <Typography
                            noWrap
                            sx={{
                              typography: "s1",
                              fontWeight: 600,
                              color: "text.primary",
                              fontVariantNumeric: "tabular-nums",
                            }}
                          >
                            {formatRunHeadline(item)}
                          </Typography>
                        </Stack>
                        <Typography
                          noWrap
                          sx={{ typography: "s3", color: "text.tertiary" }}
                        >
                          {scenarioLine}
                        </Typography>
                      </Box>
                    </Stack>
                  );
                }

                const actorName = item.actor?.name ?? "System";
                return (
                  <Stack
                    key={item.id}
                    direction="row"
                    spacing={1.25}
                    sx={rowSx}
                  >
                    <HistoryTimelineDot itemId={item.id} shape={shape} />
                    <Box minWidth={0} flex={1}>
                      <Typography
                        sx={{
                          typography: "s1",
                          fontWeight: 600,
                          color: "text.primary",
                        }}
                      >
                        {formatOccurredAt(item.occurred_at)}
                      </Typography>
                      <Stack
                        direction="row"
                        alignItems="center"
                        spacing={0.75}
                        sx={{ mt: 0.375 }}
                      >
                        <Box
                          sx={{
                            width: 14,
                            height: 14,
                            borderRadius: "50%",
                            flexShrink: 0,
                            display: "grid",
                            placeItems: "center",
                            bgcolor: "action.selected",
                            fontSize: 7,
                            lineHeight: 1,
                            fontWeight: 600,
                            color: "text.primary",
                          }}
                        >
                          {actorInitials(actorName)}
                        </Box>
                        <Typography
                          noWrap
                          sx={{ typography: "s3", color: "text.secondary" }}
                        >
                          {actorName}
                        </Typography>
                      </Stack>
                      <Typography
                        sx={{
                          typography: "s3",
                          color: "text.tertiary",
                          mt: 0.25,
                          display: "-webkit-box",
                          WebkitLineClamp: 2,
                          WebkitBoxOrient: "vertical",
                          overflow: "hidden",
                        }}
                      >
                        {formatBatchDetail(item)}
                      </Typography>
                    </Box>
                  </Stack>
                );
              })}

              {historyQuery.hasNextPage && (
                <Box sx={{ px: 2.5, py: 1.5 }}>
                  <Button
                    size="small"
                    variant="outlined"
                    color="inherit"
                    fullWidth
                    disabled={historyQuery.isFetchingNextPage}
                    onClick={() => void historyQuery.fetchNextPage()}
                  >
                    {historyQuery.isFetchingNextPage ? "Loading…" : "Load more"}
                  </Button>
                </Box>
              )}
            </Box>
          )}
        </Box>
      </Box>
    </SideDrawer>
  );
}
