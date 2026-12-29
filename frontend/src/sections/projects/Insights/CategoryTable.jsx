import React, { useEffect, useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import { Link as RouterLink } from "react-router-dom";
import {
  Box,
  Button,
  Checkbox,
  Chip,
  IconButton,
  Link,
  ListItemText,
  Menu,
  MenuItem,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableFooter,
  TableHead,
  TableRow,
  TableSortLabel,
  Tooltip,
  Typography,
} from "@mui/material";
import { alpha, keyframes, useTheme } from "@mui/material/styles";
import { visuallyHidden } from "@mui/utils";
import Iconify from "src/components/iconify";
import { useInsightsHub } from "src/sections/insights-hub/hubContext";
import { HUB_TABS, hubPath } from "src/sections/insights-hub/insightsHubLinks";
import { UNITS, unitWord } from "src/sections/projects/observePopulation";
import { topicLens } from "src/sections/topics/explore/topicsFromInsights";
import {
  CategoryTracking,
  InTopicsChip,
  TrackCategoryMenuItem,
} from "src/sections/topics/explore/track/TrackCategoryMenuItem";
import { formatPts } from "./insightsChanges";
import {
  availableColumns,
  readColumnPrefs,
  toggleColumn,
  visibleColumns,
  writeColumnPrefs,
} from "./insightsColumns";
import {
  categoryRowId,
  isMutedCategory,
  sortCategoryTree,
} from "./insightsDistribution";
import {
  formatCost,
  formatCount,
  formatLatency,
  formatPercent,
  formatSentiment,
  keptWhy,
  unitsRead,
} from "./insightsFormat";
import { sortNotable } from "./insightsNotable";
import { sameTopicsDays } from "./insightsScope";
import { useReport } from "./reportContext";
import { NotableChip, Swatch } from "./parts";

const MOSTLY_ONE_USER = 0.5;
const NOTABLE_IN_ROW = 2;
const CATEGORY_MIN_WIDTH = 260;
// The row's ⋯ cell, while Topics can take its categories.
const MENU_CELL_WIDTH = 44;
const FLASH_MS = 1400;
const REDUCED_MOTION = "(prefers-reduced-motion: reduce)";

// A row picked from elsewhere on the page lights up, then fades back.
const rowFlash = keyframes`
  from { background-color: var(--insights-row-flash); }
`;
const SORTABLE = new Set([
  "share",
  "count",
  "users",
  "sessions",
  "failure",
  "unresolved",
  "sentiment",
  "latency",
  "cost",
  "errors",
]);

function ShareCell({ stats, color }) {
  const theme = useTheme();
  const share = stats?.share || 0;
  const ci = stats?.share_ci;
  const bar = (
    <Stack direction="row" spacing={1} alignItems="center">
      <Box
        sx={{
          position: "relative",
          width: 52,
          height: 6,
          borderRadius: 3,
          bgcolor: "action.hover",
          flexShrink: 0,
        }}
      >
        {ci && (
          <Box
            aria-hidden
            sx={{
              position: "absolute",
              left: `${ci[0] * 100}%`,
              width: `${Math.max(0, ci[1] - ci[0]) * 100}%`,
              top: -2,
              bottom: -2,
              borderRadius: 1,
              bgcolor: alpha(color || theme.palette.status.neutral.solid, 0.18),
            }}
          />
        )}
        <Box
          sx={{
            position: "absolute",
            left: 0,
            top: 0,
            bottom: 0,
            width: `${share * 100}%`,
            borderRadius: 3,
            bgcolor: color || "grey.500",
          }}
        />
      </Box>
      <Typography
        variant="body2"
        sx={{ typography: "m3", fontVariantNumeric: "tabular-nums" }}
      >
        {formatPercent(share)}
        {Number.isFinite(stats?.count) && (
          <Box
            component="span"
            sx={{ ml: 0.75, color: "text.secondary", typography: "s1" }}
          >
            {formatCount(stats.count)}
          </Box>
        )}
      </Typography>
    </Stack>
  );
  return ci ? (
    <Tooltip
      describeChild
      arrow
      title={`95% CI ${formatPercent(ci[0])}–${formatPercent(ci[1])}: with this sample size, the true share is very likely in this range.`}
    >
      {bar}
    </Tooltip>
  ) : (
    bar
  );
}

ShareCell.propTypes = { stats: PropTypes.object, color: PropTypes.string };

function ChangeCell({ change }) {
  const theme = useTheme();
  if (!change) return <Muted>–</Muted>;
  if (change.isNew)
    return (
      <Chip
        size="small"
        label="New"
        sx={{
          color: "text.secondary",
          bgcolor: "action.selected",
        }}
      />
    );
  if (!Number.isFinite(change.delta)) return <Muted>–</Muted>;
  const strong = change.significant && Math.abs(change.delta) >= 0.005;
  const icon =
    change.delta > 0
      ? "solar:arrow-up-linear"
      : change.delta < 0
        ? "solar:arrow-down-linear"
        : "solar:minus-linear";
  return (
    <Tooltip
      arrow
      describeChild
      title={
        strong
          ? `Was ${formatPercent(change.previousShare)} last run. A real change: it holds after correcting for every comparison.`
          : `Was ${formatPercent(change.previousShare)} last run. Within the noise for this sample size.`
      }
    >
      <Stack
        direction="row"
        spacing={0.25}
        alignItems="center"
        justifyContent="flex-end"
        sx={{
          color: strong ? "text.primary" : "text.secondary",
          fontWeight: strong ? 600 : 400,
        }}
      >
        <Iconify
          icon={icon}
          width={12}
          sx={{
            color: strong
              ? theme.palette.text.primary
              : theme.palette.text.disabled,
          }}
        />
        <span>{formatPts(change.delta)}</span>
      </Stack>
    </Tooltip>
  );
}

ChangeCell.propTypes = { change: PropTypes.object };

function Muted({ children }) {
  return (
    <Typography
      variant="body2"
      component="span"
      color="text.disabled"
      sx={{ typography: "m3" }}
    >
      {children}
    </Typography>
  );
}

Muted.propTypes = { children: PropTypes.node };

function attributeValue(summary, type) {
  if (!summary) return "–";
  if ((summary.type || type) === "boolean") return formatPercent(summary.rate);
  if ((summary.type || type) === "number")
    return Number.isFinite(summary.mean) ? summary.mean.toFixed(1) : "–";
  return summary.top?.[0]?.value ?? "–";
}

function cellValue(column, category, ctx) {
  const stats = category.stats || {};
  if (column.attribute)
    return attributeValue(
      stats.attributes?.[column.attribute],
      column.attributeType,
    );
  switch (column.key) {
    case "share":
      return <ShareCell stats={stats} color={ctx.color} />;
    case "users": {
      const mostlyOne = (stats.top_user_share || 0) > MOSTLY_ONE_USER;
      return (
        <Stack
          direction="row"
          spacing={0.5}
          alignItems="center"
          justifyContent="flex-end"
        >
          {mostlyOne && (
            <Tooltip
              describeChild
              arrow
              title={`Mostly one user: ${formatPercent(stats.top_user_share)} of this category comes from a single user.`}
            >
              <Iconify
                icon="solar:user-block-linear"
                width={14}
                sx={{ color: "status.warning.fg" }}
                aria-label="Mostly one user"
              />
            </Tooltip>
          )}
          <span>{formatCount(stats.users)}</span>
        </Stack>
      );
    }
    case "notable": {
      const notable = sortNotable(category.notable);
      if (!notable.length) return <Muted>–</Muted>;
      return (
        <Stack spacing={0.5} alignItems="flex-start" sx={{ minWidth: 0 }}>
          {notable.slice(0, NOTABLE_IN_ROW).map((note) => (
            <NotableChip key={`${note.metric}-${note.kind}`} note={note} />
          ))}
          {notable.length > NOTABLE_IN_ROW && (
            <Typography variant="caption" color="text.secondary">
              +{notable.length - NOTABLE_IN_ROW} more
            </Typography>
          )}
        </Stack>
      );
    }
    case "change":
      return <ChangeCell change={ctx.change} />;
    case "count":
      return formatCount(stats.count);
    case "sessions":
      return formatCount(stats.sessions);
    case "failure":
      return formatPercent(stats.failure_rate);
    case "unresolved":
      return formatPercent(stats.unresolved_rate);
    case "sentiment":
      return formatSentiment(stats.sentiment);
    case "latency":
      return formatLatency(stats.latency_ms);
    case "cost":
      return stats.cost > 0 ? formatCost(stats.cost) : "–";
    case "errors":
      return formatPercent(stats.error_rate);
    default:
      return "–";
  }
}

// Clicks and keys inside the ⋯ cell, its portalled menu's included, stay
// there: they never open the row.
const stopRow = (event) => event.stopPropagation();

/** A row's ⋯ menu: track the category as a topic. */
function RowMenu({ category, run, reportId, tracking }) {
  const report = useReport();
  const [anchor, setAnchor] = useState(null);
  const close = () => setAnchor(null);
  return (
    <>
      <IconButton
        size="small"
        aria-label={`More actions for ${category.name}`}
        aria-haspopup="menu"
        aria-expanded={Boolean(anchor)}
        onClick={(event) => setAnchor(event.currentTarget)}
      >
        <Iconify icon="solar:menu-dots-bold" width={16} />
      </IconButton>
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={close}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
      >
        <TrackCategoryMenuItem
          projectId={report.projectId}
          config={{ id: reportId }}
          run={run}
          category={category}
          lensId={tracking.lensId}
          lensName={tracking.lensName}
          unitOne={tracking.unitOne}
          tracked={tracking.byCategory.get(String(category.id)) || null}
          onClose={close}
        />
      </Menu>
    </>
  );
}

RowMenu.propTypes = {
  category: PropTypes.object.isRequired,
  run: PropTypes.object.isRequired,
  reportId: PropTypes.string,
  tracking: PropTypes.object.isRequired,
};

function CategoryRow({
  category,
  child,
  color,
  columns,
  expandable,
  expanded,
  onToggle,
  onOpen,
  flash,
  run,
  reportId,
  tracking = null,
}) {
  const theme = useTheme();
  const report = useReport();
  const stats = category.stats || {};
  const muted = isMutedCategory(category);
  const open = () => onOpen(category.id);
  const ctx = { color, change: report.changes.get(category.id) };
  const tracked = tracking?.byCategory.get(String(category.id)) || null;

  return (
    <TableRow
      id={categoryRowId(category.id)}
      hover
      tabIndex={0}
      onClick={open}
      onKeyDown={(event) => {
        if (event.target !== event.currentTarget) return;
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          open();
        }
        if (expandable && event.key === "ArrowRight" && !expanded)
          onToggle(category.id);
        if (expandable && event.key === "ArrowLeft" && expanded)
          onToggle(category.id);
      }}
      aria-label={`${category.name}: ${formatCount(stats.count)} (${formatPercent(stats.share)})`}
      data-flash={flash ? "true" : undefined}
      sx={{
        cursor: "pointer",
        bgcolor: child ? "background.neutral" : undefined,
        ...(flash && {
          "--insights-row-flash": theme.palette.action.selected,
          animation: `${rowFlash} ${FLASH_MS}ms ease-out`,
          "@media (prefers-reduced-motion: reduce)": {
            animation: "none",
            bgcolor: "var(--insights-row-flash)",
          },
        }),
        "& > td": {
          color: muted ? "text.secondary" : undefined,
          typography: "m3",
          py: 1.25,
        },
        "&:hover .open-hint": { opacity: 1 },
        "&:focus-visible": {
          outline: "2px solid",
          outlineColor: "border.focus",
          outlineOffset: -2,
        },
      }}
    >
      <TableCell padding="none" sx={{ width: 36, pl: 0.5 }}>
        {expandable && (
          <IconButton
            size="small"
            aria-label={`${expanded ? "Hide" : "Show"} subcategories of ${category.name}`}
            aria-expanded={expanded}
            onClick={(event) => {
              event.stopPropagation();
              onToggle(category.id);
            }}
          >
            <Iconify
              icon={
                expanded
                  ? "solar:alt-arrow-down-linear"
                  : "solar:alt-arrow-right-linear"
              }
              width={16}
            />
          </IconButton>
        )}
      </TableCell>
      <TableCell sx={{ pl: child ? 3 : 0.5 }}>
        <Stack direction="row" spacing={1} alignItems="center">
          <Swatch
            color={
              muted ? undefined : child && color ? alpha(color, 0.55) : color
            }
            size={child ? 8 : 10}
          />
          <Box sx={{ minWidth: 0, flex: 1 }}>
            <Stack direction="row" spacing={0.75} alignItems="center">
              <Typography
                variant="body2"
                title={category.name}
                sx={{
                  typography: "m3",
                  fontWeight: child ? 500 : 600,
                  display: "-webkit-box",
                  WebkitLineClamp: 2,
                  WebkitBoxOrient: "vertical",
                  overflow: "hidden",
                }}
              >
                {category.name}
              </Typography>
              {category.status === "emerging" && (
                <Tooltip
                  describeChild
                  arrow
                  title="New in this run: these items did not fit the report's saved categories."
                >
                  <Chip
                    size="small"
                    label="New"
                    sx={{
                      color: "text.secondary",
                      bgcolor: "action.selected",
                    }}
                  />
                </Tooltip>
              )}
              {tracked && (
                <InTopicsChip
                  item={tracked}
                  lensName={tracking.lensName}
                  unitOne={tracking.unitOne}
                />
              )}
            </Stack>
            {category.description && (
              <Typography
                variant="caption"
                color="text.secondary"
                noWrap
                component="div"
                title={category.description}
              >
                {category.description}
              </Typography>
            )}
          </Box>
          <Iconify
            className="open-hint"
            icon="solar:arrow-right-up-linear"
            width={13}
            sx={{ color: "text.disabled", opacity: 0, flexShrink: 0 }}
          />
        </Stack>
      </TableCell>
      {columns.map((column) => (
        <TableCell
          key={column.key}
          align={column.align}
          sx={{ fontVariantNumeric: "tabular-nums", whiteSpace: "nowrap" }}
        >
          {cellValue(column, category, ctx)}
        </TableCell>
      ))}
      {tracking && (
        <TableCell
          padding="none"
          align="right"
          onClick={stopRow}
          onKeyDown={stopRow}
          sx={{ width: MENU_CELL_WIDTH, pr: 0.5 }}
        >
          <RowMenu
            category={category}
            run={run}
            reportId={reportId}
            tracking={tracking}
          />
        </TableCell>
      )}
    </TableRow>
  );
}

CategoryRow.propTypes = {
  category: PropTypes.object.isRequired,
  child: PropTypes.bool,
  color: PropTypes.string,
  columns: PropTypes.array.isRequired,
  expandable: PropTypes.bool,
  expanded: PropTypes.bool,
  onToggle: PropTypes.func,
  onOpen: PropTypes.func.isRequired,
  flash: PropTypes.bool,
  // The run and report a category is tracked from, and the tracking state
  // while Topics can take it (null hides the ⋯ cell).
  run: PropTypes.object,
  reportId: PropTypes.string,
  tracking: PropTypes.object,
};

function ColumnsMenu({ columns, prefs, onChange }) {
  const [anchor, setAnchor] = useState(null);
  const shown = new Set(visibleColumns(columns, prefs).map((c) => c.key));
  return (
    <>
      <Button
        size="small"
        variant="outlined"
        color="inherit"
        startIcon={<Iconify icon="solar:columns-3-linear" width={14} />}
        onClick={(event) => setAnchor(event.currentTarget)}
        aria-haspopup="menu"
      >
        Columns
      </Button>
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={() => setAnchor(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
        MenuListProps={{
          dense: true,
          "aria-label": "Columns",
          // Lets the arrow keys reach a column that says why it is off.
          disabledItemsFocusable: columns.some((column) => column.disabled),
        }}
        PaperProps={{ sx: { maxHeight: 420, minWidth: 220 } }}
      >
        <MenuItem disabled sx={{ opacity: "1 !important" }}>
          <Checkbox size="small" checked disabled sx={{ p: 0.5, mr: 1 }} />
          <ListItemText primary="Category" />
        </MenuItem>
        {columns.map((column, index) => (
          <MenuItem
            key={column.key}
            role="menuitemcheckbox"
            aria-checked={shown.has(column.key)}
            disabled={column.disabled || column.locked}
            // A locked column (Share) stays checked and on, as Category.
            sx={column.locked ? { opacity: "1 !important" } : undefined}
            onClick={
              column.disabled || column.locked
                ? undefined
                : () => onChange(toggleColumn(columns, prefs, column.key))
            }
            divider={
              Boolean(column.attribute) === false &&
              Boolean(columns[index + 1]?.attribute)
            }
          >
            <Checkbox
              size="small"
              checked={shown.has(column.key)}
              disabled={column.disabled || column.locked}
              tabIndex={-1}
              sx={{ p: 0.5, mr: 1 }}
            />
            <ListItemText
              primary={column.label}
              secondary={
                column.disabledReason ||
                (column.attribute ? "Attribute" : undefined)
              }
              secondaryTypographyProps={{ variant: "caption" }}
            />
          </MenuItem>
        ))}
      </Menu>
    </>
  );
}

ColumnsMenu.propTypes = {
  columns: PropTypes.array.isRequired,
  prefs: PropTypes.object,
  onChange: PropTypes.func.isRequired,
};

/**
 * Why a report's categories are not the topics of the Topics lens that groups
 * the same thing, with the way to it when it shows the days the report read.
 */
function OwnCategoriesNote({ projectId, run, lensId, lensName }) {
  const days = sameTopicsDays(run);
  const read = unitsRead(run);
  const from =
    run.taxonomy_mode === "classify"
      ? "in an earlier run"
      : `from the ${formatCount(read)} ${unitWord(run.unit, read)} it read`;
  return (
    <Typography
      variant="s1"
      component="p"
      data-testid="own-categories"
      sx={{ m: 0, mb: 1.25, color: "text.secondary" }}
    >
      The report made these categories itself, {from}, so they can differ from
      Topics.
      {days && (
        <>
          {" "}
          <Link
            component={RouterLink}
            to={`${hubPath(projectId, HUB_TABS.TOPICS)}?${new URLSearchParams({
              lens: lensId,
              days,
            })}`}
            color="inherit"
            underline="always"
          >
            Open {lensName} in Topics
          </Link>
        </>
      )}
    </Typography>
  );
}

OwnCategoriesNote.propTypes = {
  projectId: PropTypes.string,
  run: PropTypes.object.isRequired,
  lensId: PropTypes.string.isRequired,
  lensName: PropTypes.string.isRequired,
};

/**
 * The categories of a run: one row per category with its share, users and
 * what sets it apart; subcategories expand inline and a row opens the
 * category explorer. Columns are chosen from a menu and kept per report.
 *
 * In the Insights hub, `focus` ({id}, a new object per pick) is a category
 * picked on the share card: its row opens, scrolls into view and flashes.
 * There, a report with one completed run (`singleRun`) lists Change in the
 * Columns menu as needing a second run, and while Topics is live each row
 * has a ⋯ menu that tracks its category as a topic in the Topics lens its
 * report's lens (`reportLens`) runs as.
 */
export default function CategoryTable({
  reportId,
  run,
  attributes,
  focus,
  singleRun = false,
  reportLens,
}) {
  const report = useReport();
  const { inHub } = useInsightsHub();
  const unit = run.unit;
  const totals = run.result?.totals || {};
  const [expanded, setExpanded] = useState(() => new Set());
  const [sort, setSort] = useState({ key: "share", direction: "desc" });
  const [prefs, setPrefs] = useState(() => readColumnPrefs(reportId));
  const [flash, setFlash] = useState(null);
  // A pick made before this table was on screen is not one to act on.
  const handledFocus = useRef(focus);
  const changeNeedsRun = inHub && singleRun;
  const columns = useMemo(
    () =>
      availableColumns({
        unit,
        attributes,
        hasChanges: Boolean(run.result?.changes),
        changeNeedsRun,
      }),
    [unit, attributes, run.result?.changes, changeNeedsRun],
  );
  const shown = visibleColumns(columns, prefs);
  const rows = useMemo(
    () => sortCategoryTree(report.tree, sort.key, sort.direction),
    [report.tree, sort],
  );
  const expandable = report.tree
    .filter((row) => row.expandable)
    .map((row) => row.id);
  const allOpen =
    expandable.length > 0 && expandable.every((id) => expanded.has(id));
  const plural = (UNITS[unit] || UNITS.traces).plural;
  const hint = `Click a category to explore its ${plural}`;

  // Open the picked category (or the parent of a subcategory), then flash it.
  useEffect(() => {
    if (!inHub || !focus?.id || handledFocus.current === focus) return;
    handledFocus.current = focus;
    const top = report.tree.find(
      (row) =>
        row.id === focus.id ||
        row.childRows?.some((child) => child.id === focus.id),
    );
    // Not a row of this table: open it in the explorer, as on Observe.
    if (!top) {
      report.openCategory(focus.id);
      return;
    }
    if (top.expandable)
      setExpanded((current) =>
        current.has(top.id) ? current : new Set(current).add(top.id),
      );
    setFlash({ id: focus.id });
  }, [inHub, focus, report.tree, report.openCategory]);

  // Runs once the row is rendered, an opened parent's subcategories included.
  useEffect(() => {
    if (!flash) return undefined;
    const row = document.getElementById(categoryRowId(flash.id));
    const still = window.matchMedia?.(REDUCED_MOTION)?.matches;
    row?.scrollIntoView?.({
      behavior: still ? "auto" : "smooth",
      block: "center",
    });
    row?.focus?.({ preventScroll: true });
    const timer = setTimeout(() => setFlash(null), FLASH_MS);
    return () => clearTimeout(timer);
  }, [flash]);

  const toggle = (id) =>
    setExpanded((current) => {
      const next = new Set(current);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  const sortBy = (key) =>
    setSort((current) => ({
      key,
      direction:
        current.key === key && current.direction === "desc" ? "asc" : "desc",
    }));
  const changePrefs = (next) => {
    setPrefs(next);
    writeColumnPrefs(reportId, next);
  };

  // The totals are of the ones the report is about: where its lens left some
  // of those it read out (they had no failure), it is not all of them.
  const partial = unitsRead(run) > (totals.count ?? 0);
  const totalsRow = {
    id: "__all__",
    name: `All ${plural} ${partial ? keptWhy(reportLens) : "analysed"}`,
    stats: {
      ...totals,
      share: 1,
    },
    notable: [],
  };

  // `tracking` is null unless Topics can take the categories (the hub, with
  // Topics live): then each row ends in a ⋯ cell.
  const renderTable = (tracking) => (
    <Box sx={{ overflowX: "auto" }}>
      <Table
        size="small"
        id="insights-categories"
        sx={{
          tableLayout: "fixed",
          minWidth:
            CATEGORY_MIN_WIDTH +
            36 +
            (tracking ? MENU_CELL_WIDTH : 0) +
            shown.reduce((sum, column) => sum + (column.width || 96), 0),
          "& td, & th": { borderColor: "divider" },
          // The theme styles the header (type, colour, height, no fill).
          "& thead th": { whiteSpace: "nowrap" },
        }}
      >
        <TableHead>
          <TableRow>
            <TableCell padding="none" sx={{ width: 36 }} />
            <TableCell sx={{ pl: 0.5 }}>Category</TableCell>
            {shown.map((column) => {
              const sortable = SORTABLE.has(column.key);
              const label = sortable ? (
                <TableSortLabel
                  active={sort.key === column.key}
                  direction={sort.key === column.key ? sort.direction : "desc"}
                  onClick={() => sortBy(column.key)}
                >
                  {column.label}
                </TableSortLabel>
              ) : (
                column.label
              );
              return (
                <TableCell
                  key={column.key}
                  align={column.align}
                  sx={{ width: column.width }}
                  sortDirection={
                    sort.key === column.key ? sort.direction : false
                  }
                >
                  {column.help ? (
                    <Tooltip describeChild arrow title={column.help}>
                      <span>{label}</span>
                    </Tooltip>
                  ) : (
                    label
                  )}
                </TableCell>
              );
            })}
            {tracking && (
              <TableCell padding="none" sx={{ width: MENU_CELL_WIDTH }}>
                <Box component="span" sx={visuallyHidden}>
                  Actions
                </Box>
              </TableCell>
            )}
          </TableRow>
        </TableHead>
        <TableBody>
          {rows.map((row) => {
            const isOpen = expanded.has(row.id);
            const color = report.colorOf(row.id);
            return (
              <React.Fragment key={row.id}>
                <CategoryRow
                  category={row}
                  color={color}
                  columns={shown}
                  expandable={row.expandable}
                  expanded={isOpen}
                  onToggle={toggle}
                  onOpen={report.openCategory}
                  flash={flash?.id === row.id}
                  run={run}
                  reportId={reportId}
                  tracking={tracking}
                />
                {row.expandable &&
                  isOpen &&
                  row.childRows.map((child) => (
                    <CategoryRow
                      key={child.id}
                      category={child}
                      child
                      color={color}
                      columns={shown}
                      onOpen={report.openCategory}
                      flash={flash?.id === child.id}
                      run={run}
                      reportId={reportId}
                      tracking={tracking}
                    />
                  ))}
              </React.Fragment>
            );
          })}
        </TableBody>
        <TableFooter>
          <TableRow
            sx={{
              "& td": {
                borderBottom: 0,
                color: "text.secondary",
                typography: "s1",
                fontVariantNumeric: "tabular-nums",
                whiteSpace: "nowrap",
                py: 1,
              },
            }}
          >
            <TableCell padding="none" />
            <TableCell sx={{ pl: 0.5 }}>
              {totalsRow.name}: {formatCount(totals.count)}
            </TableCell>
            {shown.map((column) => (
              <TableCell key={column.key} align={column.align}>
                {["share", "notable", "change"].includes(column.key)
                  ? ""
                  : cellValue(column, totalsRow, {})}
              </TableCell>
            ))}
            {tracking && <TableCell padding="none" />}
          </TableRow>
        </TableFooter>
      </Table>
    </Box>
  );

  return (
    <Box component="section" aria-labelledby="insights-categories-title">
      <Stack
        direction="row"
        alignItems="center"
        spacing={1.5}
        sx={{ mb: 1.25 }}
      >
        <Typography
          id="insights-categories-title"
          variant="m3"
          component="h2"
          fontWeight={500}
        >
          Categories
        </Typography>
        {inHub ? (
          // The hub keeps its hints in an ⓘ beside the title, not a caption.
          <Box sx={{ flex: 1, display: "flex" }}>
            <Tooltip title={hint} arrow>
              <Iconify
                icon="solar:info-circle-linear"
                width={13}
                role="img"
                tabIndex={0}
                aria-label={hint}
                data-testid="categories-hint"
                sx={{ color: "text.tertiary" }}
              />
            </Tooltip>
          </Box>
        ) : (
          <Typography variant="caption" color="text.secondary" sx={{ flex: 1 }}>
            {hint}
          </Typography>
        )}
        {expandable.length > 0 && (
          <Button
            size="small"
            color="inherit"
            onClick={() =>
              setExpanded(allOpen ? new Set() : new Set(expandable))
            }
            sx={{ color: "text.secondary" }}
          >
            {allOpen ? "Collapse all" : "Expand all"}
          </Button>
        )}
        <ColumnsMenu columns={columns} prefs={prefs} onChange={changePrefs} />
      </Stack>
      <CategoryTracking
        projectId={report.projectId}
        configId={reportId}
        reportLens={reportLens}
      >
        {(tracking) => (
          <>
            {/* Topics groups the same thing where its lens is this report's. */}
            {topicLens(tracking?.lensId)?.insightsLens === reportLens && (
              <OwnCategoriesNote
                projectId={report.projectId}
                run={run}
                lensId={tracking.lensId}
                lensName={tracking.lensName}
              />
            )}
            {renderTable(tracking)}
          </>
        )}
      </CategoryTracking>
    </Box>
  );
}

CategoryTable.propTypes = {
  reportId: PropTypes.string,
  run: PropTypes.object.isRequired,
  attributes: PropTypes.array,
  focus: PropTypes.shape({ id: PropTypes.string }),
  singleRun: PropTypes.bool,
  // The report's lens ("usage", "failures"...): the Topics lens a tracked
  // category goes to.
  reportLens: PropTypes.string,
};
