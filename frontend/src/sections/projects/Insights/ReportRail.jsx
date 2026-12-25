import ChangeTemplate from "src/sections/insights-hub/ChangeTemplate";
import React, { useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  IconButton,
  InputAdornment,
  LinearProgress,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Skeleton,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import { useTheme } from "@mui/material/styles";
import { useQueryClient } from "@tanstack/react-query";
import ConfirmDialog from "src/components/custom-dialog/confirm-dialog";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge";
import { useInsightsHub } from "src/sections/insights-hub/hubContext";
import { unitWord } from "src/sections/projects/observePopulation";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import {
  deleteConfig,
  failedRunNext,
  forgetConfig,
  insightsErrorMessage,
  insightsKeys,
  patchConfig,
  projectMissing,
  runFailureReason,
} from "./insightsApi";
import {
  OTHER_COLOR,
  OTHER_ID,
  isMutedCategory,
  railSegments,
  runTops,
} from "./insightsDistribution";
import {
  formatCount,
  formatPercent,
  formatWhen,
  relativeTime,
  runOutcome,
  runReadAny,
  unitsRead,
} from "./insightsFormat";
import { useCancellable } from "./insightsHooks";
import { summaryIncomplete } from "./insightsReport";
import {
  STAGES,
  TEMPLATES,
  isRunActive,
  lensFor,
  stageIndex,
  unitTitle,
} from "./insightsLenses";
import { ErrorState, StackedBar, Swatch } from "./parts";

const RAIL_WIDTH = 340;
const LEGEND_ITEMS = 6;
const REPORT_PAGE_SIZE = 20;
const EMPTY_CONFIGS = [];
// Inside the Insights hub a card's legend keeps the top 3; the rest are
// counted in "+N more", with their names and shares on hover.
const HUB_LEGEND_ITEMS = 3;
// In the hub New report is filled: beside an open report, whose Run now is
// secondary there, it is the tab's main action. On the Observe page Run now
// is the main action and New report is outlined. Set per page, not by a
// selection. Filled, it is the design system's primary button, the same
// pair in dark as every other filled button in the hub.
const NEW_REPORT_BUTTON = {
  hub: { variant: "contained", color: "primary" },
  observe: { variant: "outlined", color: "inherit" },
};

const lensLabel = (key) => {
  const lens = lensFor(key);
  return lens.key === "custom" ? "Custom" : lens.title;
};

// How many units a finished run read, those its lens left out with them; its
// whole sample when the run doesn't say.
const readOf = (run) =>
  Number.isFinite(run.analysed_count) ? unitsRead(run) : run.sample_size;

// The run's own legend entries: every named category largest first, then
// what no category took as one trailing Other. Ranked from the run itself,
// since the bar folds its smaller categories into "N more"; each swatch
// keeps the colour its category has in the bar, grey when the bar folds it.
function hubLegendEntries(items, segments, otherColor) {
  const total = items.reduce((sum, item) => sum + (item.count || 0), 0);
  const shareOf = (count) => (total ? count / total : 0);
  const colorOf = (id) =>
    segments.find((segment) => segment.id === id)?.color || otherColor;
  const named = items
    .filter((item) => !isMutedCategory(item))
    .sort((a, b) => (b.count || 0) - (a.count || 0))
    .map((item) => ({
      id: item.id,
      name: item.name,
      share: shareOf(item.count || 0),
      color: colorOf(item.id),
    }));
  const otherCount = items
    .filter((item) => isMutedCategory(item))
    .reduce((sum, item) => sum + (item.count || 0), 0);
  if (otherCount <= 0) return named;
  return [
    ...named,
    {
      id: OTHER_ID,
      name: "Other",
      share: shareOf(otherCount),
      color: otherColor,
    },
  ];
}

function CardLegend({ segments, items = [] }) {
  const { inHub } = useInsightsHub();
  const mode = useTheme().palette.mode;
  const otherColor = OTHER_COLOR[mode] || OTHER_COLOR.light;
  // In the hub the top 3 entries show and every one past them, Other
  // included, is counted in "+N more" and named in its tooltip.
  const entries = inHub
    ? hubLegendEntries(items, segments, otherColor)
    : segments;
  const shown = entries.slice(0, inHub ? HUB_LEGEND_ITEMS : LEGEND_ITEMS);
  const hidden = inHub ? entries.slice(HUB_LEGEND_ITEMS) : [];
  const hiddenText = hidden
    .map((item) => `${item.name} ${formatPercent(item.share)}`)
    .join(" · ");
  return (
    <Box
      component="ul"
      sx={{
        m: 0,
        p: 0,
        listStyle: "none",
        display: "flex",
        flexWrap: "wrap",
        columnGap: 1.5,
        rowGap: 0.25,
      }}
    >
      {shown.map((segment) => (
        <Stack
          key={segment.id}
          component="li"
          direction="row"
          spacing={0.5}
          alignItems="center"
          sx={{ minWidth: 0, maxWidth: "100%" }}
        >
          <Swatch color={segment.color} size={8} />
          <Typography
            variant="caption"
            noWrap
            sx={{ minWidth: 0, maxWidth: 170 }}
            title={segment.name}
          >
            {segment.name}
          </Typography>
          <Typography
            variant="caption"
            color="text.secondary"
            sx={{ flexShrink: 0, fontVariantNumeric: "tabular-nums" }}
          >
            {formatPercent(segment.share)}
          </Typography>
        </Stack>
      ))}
      {hidden.length > 0 && (
        <Box component="li" sx={{ display: "flex", alignItems: "center" }}>
          {/* Focusable so the hidden names reach keyboard users too; a click
              stays here, since the card itself opens the report. */}
          <Tooltip describeChild arrow title={hiddenText}>
            <Box
              component="button"
              type="button"
              aria-label={`${hidden.length} more: ${hiddenText}`}
              onClick={(event) => event.stopPropagation()}
              sx={{
                p: 0,
                border: 0,
                bgcolor: "transparent",
                font: "inherit",
                typography: "caption",
                color: "text.secondary",
                cursor: "default",
                fontVariantNumeric: "tabular-nums",
                "&:focus-visible": {
                  outline: "2px solid",
                  outlineColor: "border.focus",
                },
              }}
            >
              {`+${hidden.length} more`}
            </Box>
          </Tooltip>
        </Box>
      )}
    </Box>
  );
}

CardLegend.propTypes = {
  segments: PropTypes.array.isRequired,
  items: PropTypes.array,
};

function CardMenu({ config, onRerun, onRename, onDelete }) {
  const [anchor, setAnchor] = useState(null);
  const canRun = useCanStartRuns();
  const close = () => setAnchor(null);
  const active = isRunActive(config.latest_run?.status);
  // Rename starts once the menu has gone: closing gives focus back to ⋯,
  // which would blur (and so close) a name field that opened any sooner.
  const renameNext = useRef(false);
  return (
    <>
      <IconButton
        size="small"
        aria-label={`Actions for ${config.name}`}
        onClick={(event) => {
          event.stopPropagation();
          setAnchor(event.currentTarget);
        }}
        sx={{ mt: -0.5, mr: -0.75, color: "text.secondary" }}
      >
        <Iconify icon="solar:menu-dots-bold" width={16} />
      </IconButton>
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={close}
        onClick={(event) => event.stopPropagation()}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
        TransitionProps={{
          onExited: () => {
            if (!renameNext.current) return;
            renameNext.current = false;
            onRename();
          },
        }}
      >
        <MenuItem
          disabled={active || !canRun}
          onClick={() => {
            close();
            onRerun(config);
          }}
        >
          <ListItemIcon>
            <Iconify icon="solar:play-linear" width={16} />
          </ListItemIcon>
          <ListItemText>{active ? "Running…" : "Run now"}</ListItemText>
        </MenuItem>
        <MenuItem
          disabled={!canRun}
          onClick={() => {
            renameNext.current = true;
            close();
          }}
        >
          <ListItemIcon>
            <Iconify icon="solar:pen-linear" width={16} />
          </ListItemIcon>
          <ListItemText>Rename</ListItemText>
        </MenuItem>
        <MenuItem
          disabled={!canRun}
          onClick={() => {
            close();
            onDelete(config);
          }}
        >
          <ListItemIcon sx={{ color: "inherit" }}>
            <Iconify icon="solar:trash-bin-trash-linear" width={16} />
          </ListItemIcon>
          <ListItemText>Delete</ListItemText>
        </MenuItem>
      </Menu>
    </>
  );
}

CardMenu.propTypes = {
  config: PropTypes.object.isRequired,
  onRerun: PropTypes.func.isRequired,
  onRename: PropTypes.func.isRequired,
  onDelete: PropTypes.func.isRequired,
};

function RenameField({ config, onDone }) {
  const queryClient = useQueryClient();
  const [value, setValue] = useState(config.name);
  const cancelled = useRef(false);
  const saving = useCancellable("The report could not be renamed.");
  const save = () =>
    saving.run(async () => {
      const name = value.trim();
      if (cancelled.current || !name || name === config.name) {
        onDone();
        return null;
      }
      const updated = await patchConfig(config.id, {
        name: name.slice(0, 255),
      });
      queryClient.setQueryData(insightsKeys.config(config.id), (current) =>
        current ? { ...current, name: updated?.name || name } : current,
      );
      queryClient.invalidateQueries({ queryKey: ["insights", "configs"] });
      onDone();
      return updated;
    });
  return (
    <TextField
      size="small"
      autoFocus
      fullWidth
      value={value}
      onClick={(event) => event.stopPropagation()}
      onChange={(event) => setValue(event.target.value)}
      // The whole name is selected on open, so typing replaces it.
      onFocus={(event) => event.target.select?.()}
      onBlur={save}
      onKeyDown={(event) => {
        event.stopPropagation();
        // Enter commits through blur, so the name is saved once.
        if (event.key === "Enter")
          event.currentTarget.querySelector("input")?.blur();
        if (event.key === "Escape") {
          cancelled.current = true;
          onDone();
        }
      }}
      inputProps={{ "aria-label": "Report name", maxLength: 255 }}
      disabled={saving.state.status === "busy"}
      error={saving.state.status === "error"}
      helperText={saving.state.status === "error" ? saving.state.error : ""}
      sx={{
        "& .MuiInputBase-input": { py: 0.5, typography: "subtitle2" },
      }}
    />
  );
}

RenameField.propTypes = {
  config: PropTypes.object.isRequired,
  onDone: PropTypes.func.isRequired,
};

function ReportCard({ config, selected, onOpen, onRerun, onDelete }) {
  const { inHub } = useInsightsHub();
  const theme = useTheme();
  const mode = theme.palette.mode;
  const [renaming, setRenaming] = useState(false);
  const run = config.latest_run;
  const active = isRunActive(run?.status);
  // In the hub the bar names the run's largest categories and folds the rest
  // into "N more", so Other is only what matched no category.
  const segments = useMemo(
    () => railSegments(config, { mode, max: LEGEND_ITEMS, foldBySize: inHub }),
    [config, mode, inHub],
  );

  const when = run
    ? active
      ? "Running"
      : `Last run ${relativeTime(run.finished_at || run.created_at)}`
    : "Not run yet";
  const stage = active ? STAGES[stageIndex(run.stage)] : null;
  const failed = failedRunNext(run);
  const canRun = useCanStartRuns();
  const open = () => !renaming && onOpen(config.id);
  // In the hub what the report reads and when it last ran are the title's
  // tooltip, not a caption line under it.
  const caption = `${unitTitle(config.unit)} · ${lensLabel(config.lens)} · ${when}`;

  return (
    <Box
      role="link"
      tabIndex={0}
      aria-current={selected ? "page" : undefined}
      aria-label={`Open report ${config.name}`}
      onClick={open}
      onKeyDown={(event) => {
        if (event.key === "Enter" && event.target === event.currentTarget)
          open();
      }}
      sx={{
        position: "relative",
        p: 1.5,
        pr: 1.25,
        borderRadius: "8px",
        border: "1px solid",
        borderColor: selected ? "border.selected" : "divider",
        bgcolor: selected ? "action.selected" : "background.paper",
        ...(inHub && {
          borderColor: selected ? "border.selected" : "transparent",
          borderBottomColor: selected ? "border.selected" : "divider",
          bgcolor: selected ? "background.paper" : "transparent",
          outline: selected ? "1px solid" : undefined,
          outlineOffset: -2,
          outlineColor: "border.selected",
        }),
        cursor: "pointer",
        display: "flex",
        flexDirection: "column",
        gap: 1,
        transition: "border-color 120ms, background-color 120ms",
        "&:hover": selected ? undefined : { borderColor: "border.hover" },
        "&:focus-visible": {
          outline: "2px solid",
          outlineColor: "border.focus",
          outlineOffset: 2,
        },
      }}
    >
      <Stack direction="row" spacing={0.5} alignItems="flex-start">
        <Box sx={{ flex: 1, minWidth: 0 }}>
          {renaming ? (
            <RenameField config={config} onDone={() => setRenaming(false)} />
          ) : (
            <Typography
              variant="subtitle2"
              // In the hub, as the design: the full question, so a renamed
              // report still says what it asks, then the caption.
              title={
                inHub
                  ? `${config.question || config.name}\n${caption}`
                  : config.name
              }
              sx={{
                display: "-webkit-box",
                WebkitLineClamp: 2,
                WebkitBoxOrient: "vertical",
                overflow: "hidden",
                lineHeight: 1.4,
              }}
            >
              {config.name || config.question}
            </Typography>
          )}
          {!inHub && (
            <Typography
              variant="caption"
              color="text.secondary"
              noWrap
              component="div"
              sx={{ mt: 0.25 }}
            >
              {unitTitle(config.unit)} · {lensLabel(config.lens)} · {when}
            </Typography>
          )}
        </Box>
        <CardMenu
          config={config}
          onRerun={onRerun}
          onRename={() => setRenaming(true)}
          onDelete={onDelete}
        />
      </Stack>

      {active ? (
        <Stack spacing={0.75}>
          <Stack direction="row" spacing={0.75} alignItems="center">
            <StatusBadge
              variant="dot"
              status={run.status === "pending" ? "queued" : "running"}
              label={
                run.status === "pending"
                  ? "Queued"
                  : `${stage?.label || "Working"}…`
              }
            />
            {stage?.detail && (
              <Typography
                variant="caption"
                color="text.subtitle"
                noWrap
                sx={{ minWidth: 0 }}
              >
                {stage.detail}
              </Typography>
            )}
          </Stack>
          <LinearProgress
            variant="determinate"
            value={Math.max(
              6,
              (stageIndex(run.stage) / (STAGES.length - 1)) * 100,
            )}
            aria-label="Run progress"
            color="secondary"
            sx={{ height: 4, borderRadius: "4px", bgcolor: "background.muted" }}
          />
        </Stack>
      ) : run?.status === "failed" ? (
        <Stack spacing={0.5}>
          <StatusBadge
            status={failed.stopped ? "stopped" : "failed"}
            label={
              failed.stopped
                ? "Last run stopped"
                : runReadAny(run)
                  ? "Last run failed"
                  : "Failed before analysing"
            }
            sx={{ alignSelf: "flex-start" }}
          />
          <Typography variant="caption">
            {runOutcome(run, config.lens)}
          </Typography>
          <Typography variant="caption" color="text.secondary">
            {runFailureReason(run)}
          </Typography>
          {failed.rerun && (
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              sx={{ alignSelf: "flex-start" }}
              disabled={!canRun}
              onClick={(event) => {
                event.stopPropagation();
                onRerun(config);
              }}
            >
              {failed.rerun}
            </Button>
          )}
        </Stack>
      ) : segments.length > 0 ? (
        <Stack spacing={1}>
          <StackedBar segments={segments} height={8} />
          <CardLegend segments={segments} items={runTops(run)} />
        </Stack>
      ) : null}

      {summaryIncomplete(run) && (
        <Typography variant="caption" color="text.secondary">
          Partial report · summary incomplete
        </Typography>
      )}
      {run?.status === "completed" &&
        (inHub ? (
          // Numbers only in the hub ("24 of 24 sessions"); the full line is
          // its tooltip. Beside them the day and time it ran: two reports made
          // from one template have the same name.
          <Stack direction="row" justifyContent="space-between" gap={1}>
            <Typography
              variant="caption"
              color="text.secondary"
              title={`${formatCount(readOf(run))} of ${formatCount(run.sample_size)} ${unitWord(config.unit, run.sample_size)} analysed`}
              sx={{ fontVariantNumeric: "tabular-nums" }}
            >
              {`${formatCount(readOf(run))} of ${formatCount(run.sample_size)} ${unitWord(config.unit, run.sample_size)}`}
            </Typography>
            <Typography
              variant="caption"
              color="text.secondary"
              title={when}
              noWrap
            >
              {formatWhen(run.finished_at || run.created_at)}
            </Typography>
          </Stack>
        ) : (
          <Typography
            variant="caption"
            color="text.secondary"
            sx={{ fontVariantNumeric: "tabular-nums" }}
          >
            {formatCount(readOf(run))} of {formatCount(run.sample_size)}{" "}
            {unitWord(config.unit, run.sample_size)} analysed
          </Typography>
        ))}
    </Box>
  );
}

ReportCard.propTypes = {
  config: PropTypes.object.isRequired,
  selected: PropTypes.bool,
  onOpen: PropTypes.func.isRequired,
  onRerun: PropTypes.func.isRequired,
  onDelete: PropTypes.func.isRequired,
};

const TEMPLATE_ROW_SX = {
  px: 1,
  py: 0.75,
  mx: -1,
  border: 0,
  borderRadius: 1,
  bgcolor: "transparent",
  font: "inherit",
  color: "text.primary",
  textAlign: "left",
  cursor: "pointer",
  "&:hover": { bgcolor: "action.hover" },
  "&:focus-visible": {
    outline: "2px solid",
    outlineColor: "border.focus",
  },
};

// The template rows carry no icon shortcuts to Topics or Ask at their right
// end: the hub's tabs are one click away.
function RailTemplates({ onNew }) {
  const { inHub } = useInsightsHub();
  return (
    <Stack spacing={0.5}>
      {TEMPLATES.map((template) => (
        <Stack key={template.lens} direction="row" alignItems="center">
          <Stack
            direction="row"
            spacing={1.25}
            alignItems="center"
            component="button"
            type="button"
            onClick={() => onNew(template.lens)}
            sx={{ ...TEMPLATE_ROW_SX, flex: 1, minWidth: 0, mr: 0 }}
          >
            <Iconify
              icon={template.icon}
              width={14}
              sx={{ color: "text.secondary", flexShrink: 0 }}
            />
            <Typography variant="body2">{template.title}</Typography>
          </Stack>
        </Stack>
      ))}
      {inHub && <ChangeTemplate />}
    </Stack>
  );
}

RailTemplates.propTypes = { onNew: PropTypes.func.isRequired };

/**
 * The list of reports beside the open one: a card per report with its latest
 * distribution, the templates, and a collapse toggle.
 */
export default function ReportRail({
  configsQuery,
  selectedId,
  collapsed,
  onToggle,
  onNew,
  onOpen,
  onRerun,
  onDeleted,
}) {
  const queryClient = useQueryClient();
  const { inHub } = useInsightsHub();
  const configs = configsQuery.data || EMPTY_CONFIGS;
  const [search, setSearch] = useState("");
  const [limit, setLimit] = useState(REPORT_PAGE_SIZE);
  const query = inHub ? search.trim().toLowerCase() : "";
  // This endpoint returns the project's configs together. Avoid mounting
  // hundreds of menus, charts and tooltips on each live progress refresh.
  const matches = useMemo(
    () =>
      query
        ? configs.filter(({ name, question }) =>
            [name, question].some((text) =>
              text?.toLowerCase().includes(query),
            ),
          )
        : configs,
    [configs, query],
  );
  const visible = inHub ? matches.slice(0, limit) : matches;
  if (
    inHub &&
    !query &&
    selectedId &&
    !visible.some((item) => item.id === selectedId)
  ) {
    const active = matches.find((item) => item.id === selectedId);
    if (active) visible.unshift(active);
  }
  const filterReports = (value) => {
    setSearch(value);
    setLimit(REPORT_PAGE_SIZE);
  };
  // The page says the project is gone; the list adds no second error.
  const projectGone =
    configsQuery.isError && projectMissing(configsQuery.error);
  const [toDelete, setToDelete] = useState(null);
  const deleting = useCancellable("The report could not be deleted.");

  const remove = () =>
    deleting.run(async () => {
      const id = toDelete.id;
      await deleteConfig(id);
      forgetConfig(queryClient, id);
      setToDelete(null);
      onDeleted(id);
      return true;
    });

  if (collapsed)
    return (
      <Stack
        component="nav"
        aria-label="Reports"
        alignItems="center"
        spacing={1}
        sx={{
          width: 48,
          flexShrink: 0,
          py: 1.5,
          borderRight: "1px solid",
          borderColor: "divider",
          bgcolor: "background.neutral",
        }}
      >
        <Tooltip title="Show reports" placement="right" arrow>
          <IconButton size="small" aria-label="Show reports" onClick={onToggle}>
            <Iconify icon="solar:double-alt-arrow-right-linear" width={16} />
          </IconButton>
        </Tooltip>
        <Tooltip title="New report" placement="right" arrow>
          <IconButton
            size="small"
            aria-label="New report"
            onClick={() => onNew()}
          >
            <Iconify icon="solar:add-linear" width={16} />
          </IconButton>
        </Tooltip>
      </Stack>
    );

  return (
    <Box
      component="nav"
      aria-label="Reports"
      sx={{
        // On a phone the open list has the page to itself.
        width: { xs: "100%", md: RAIL_WIDTH },
        flexShrink: 0,
        display: "flex",
        flexDirection: "column",
        minHeight: 0,
        borderRight: "1px solid",
        borderColor: "divider",
        bgcolor: "background.neutral",
      }}
    >
      <Box sx={{ px: 2, pt: 2, pb: 1.5 }}>
        <Stack direction="row" alignItems="center" spacing={0.5}>
          <Typography
            variant="m3"
            component={inHub ? "h2" : "h1"}
            fontWeight={600}
            sx={{ flex: 1 }}
          >
            {/* The hub's tab is Reports; on Observe the page is Insights. */}
            {inHub ? "Reports" : "Insights"}
          </Typography>
          <Button
            size="small"
            {...NEW_REPORT_BUTTON[inHub ? "hub" : "observe"]}
            startIcon={<Iconify icon="solar:add-linear" width={14} />}
            onClick={() => onNew()}
          >
            New report
          </Button>
          <Tooltip title="Hide reports" arrow>
            <IconButton
              size="small"
              aria-label="Hide reports"
              onClick={onToggle}
              sx={{ color: "text.secondary" }}
            >
              <Iconify icon="solar:double-alt-arrow-left-linear" width={16} />
            </IconButton>
          </Tooltip>
        </Stack>
        {inHub ? (
          (configs.length > 1 || search) && (
            <TextField
              type="search"
              size="small"
              fullWidth
              placeholder="Search reports"
              value={search}
              onChange={(event) => filterReports(event.target.value)}
              inputProps={{ "aria-label": "Search reports" }}
              InputProps={{
                startAdornment: (
                  <InputAdornment position="start">
                    <Iconify icon="solar:magnifer-linear" width={14} />
                  </InputAdornment>
                ),
              }}
              sx={{ mt: 1.5, bgcolor: "background.paper" }}
            />
          )
        ) : (
          <Typography
            variant="caption"
            color="text.secondary"
            component="p"
            sx={{ mt: 0.5, mb: 0, pr: 4 }}
          >
            Find what users do and where the agent fails, with numbers you can
            trust.
          </Typography>
        )}
      </Box>

      <Box sx={{ flex: 1, minHeight: 0, overflowY: "auto", px: 2, pb: 2 }}>
        {configsQuery.isLoading ? (
          <Stack spacing={1.25}>
            {[0, 1, 2].map((i) => (
              <Skeleton key={i} variant="rounded" height={132} />
            ))}
          </Stack>
        ) : projectGone ? null : configsQuery.isError ? (
          <ErrorState
            message={insightsErrorMessage(
              configsQuery.error,
              "Reports could not be loaded.",
            )}
            onRetry={() => configsQuery.refetch()}
          />
        ) : (
          <Stack spacing={1.25}>
            {query && (
              <Stack
                direction="row"
                alignItems="center"
                justifyContent="space-between"
              >
                <Typography
                  role="status"
                  variant="caption"
                  color="text.secondary"
                >
                  {matches.length
                    ? `${matches.length.toLocaleString()} matching`
                    : "No reports found"}
                </Typography>
                <Button
                  size="small"
                  color="inherit"
                  onClick={() => filterReports("")}
                >
                  Clear search
                </Button>
              </Stack>
            )}
            {visible.map((config) => (
              <ReportCard
                key={config.id}
                config={config}
                selected={config.id === selectedId}
                onOpen={onOpen}
                onRerun={onRerun}
                onDelete={setToDelete}
              />
            ))}
            {visible.length < matches.length && (
              <Button
                size="small"
                color="inherit"
                onClick={() => setLimit((count) => count + REPORT_PAGE_SIZE)}
              >
                Show more reports
              </Button>
            )}
            <Box sx={{ pt: configs.length ? 1.5 : 0 }}>
              <Typography
                variant="caption"
                component="h2"
                sx={{
                  display: "block",
                  mb: 0.5,
                  fontWeight: "fontWeightMedium",
                  color: "text.secondary",
                  ...(inHub && { letterSpacing: "0.02em" }),
                }}
              >
                Start from a template
              </Typography>
              <RailTemplates onNew={onNew} />
            </Box>
          </Stack>
        )}
      </Box>

      <ConfirmDialog
        open={Boolean(toDelete)}
        onClose={() => {
          setToDelete(null);
          deleting.reset();
        }}
        title="Delete this report?"
        content={
          <Stack spacing={1}>
            <Typography variant="body2">
              “{toDelete?.name}” and all of its runs will be deleted. This
              can&apos;t be undone.
            </Typography>
            {deleting.state.status === "error" && (
              <Alert severity="error">{deleting.state.error}</Alert>
            )}
          </Stack>
        }
        action={
          <Button
            size="small"
            variant="contained"
            color="error"
            onClick={remove}
            disabled={deleting.state.status === "busy"}
          >
            Delete
          </Button>
        }
      />
    </Box>
  );
}

ReportRail.propTypes = {
  configsQuery: PropTypes.object.isRequired,
  selectedId: PropTypes.string,
  collapsed: PropTypes.bool,
  onToggle: PropTypes.func.isRequired,
  onNew: PropTypes.func.isRequired,
  onOpen: PropTypes.func.isRequired,
  onRerun: PropTypes.func.isRequired,
  onDeleted: PropTypes.func.isRequired,
};
