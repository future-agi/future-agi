import React, {
  lazy,
  Suspense,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import { useQueryClient } from "@tanstack/react-query";
import TopicsActionSlot from "../../TopicsActionSlot";
import {
  useNavigate,
  useOutletContext,
  useSearchParams,
} from "react-router-dom";
import { SIMULATOR_SOURCE } from "src/sections/insights-hub/insightsHubLinks";
import {
  Alert,
  Box,
  Button,
  LinearProgress,
  Skeleton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import ErrorState from "src/components/error-state";
import { paths } from "src/routes/paths";
import { closeSnackbar, enqueueSnackbar } from "notistack";
import { useLiveCohort } from "./liveCohort";
import {
  formatCount,
  formatPercent,
  formatWhen,
} from "src/sections/projects/Insights/insightsFormat";
import { useWhyInTopics } from "../../why/whyList";
import ChangesPill from "../../why/ChangesPill";
import { useReleaseMarkers } from "../../why/releaseMarkers";
import { defaultMeasureId } from "../measures";
import { unitWords } from "../api/configApi";
import { topicsKeys } from "../api/topicsKeys";
import { Choice, NoMatches, ScopeChips, ScopeFilter } from "../TopicsScope";
import { FindTopic, MoreMenu, SortButton } from "../TopicsToolbar";
import { findTopics, topicQuery } from "../topicsSort";
import { saveCsv, topicsCsvName } from "../topicsCsv";
import { useTopicsRefetchInterval } from "../useTopicsRefetchInterval";
import TopicAttention, { titleStyle } from "../TopicAttention";
import { Results } from "../TopicViews";
import { VIEWS, highlights } from "../exploreModel";
import { useLiveRead } from "./liveApi";
import {
  periodChoices,
  periodDays,
  BASELINES,
  DIAGNOSTICS,
  LIVE_SORTS,
  DEFAULT_SORT,
  reportWindow,
  liveLenses,
  measureChoices,
  scopeParams,
  liveTopicPath,
  liveRows,
  rankedHighlights,
  strongChange,
  liveCsv,
  mapGroupings,
  opensSavedWhy,
} from "./liveModel";
import ReviewDrawer from "./customize/ReviewDrawer";
import LiveTiles from "./LiveTiles";
import LiveInsights from "./LiveInsights";
import LiveSplitView from "./LiveSplitView";
import { rowsWithoutSplitKey } from "./splitView";
import { useCarriedFilters } from "./useCarriedFilters";
import { propertyFromSuggestion } from "../api/splitApi";
import EditTopics from "./customize/EditTopics";
import TopicHistory from "./customize/TopicHistory";
import { POSITION_SORT, doneText, sortChoices } from "./customize/editModel";
import NewGroupingDrawer from "./customize/NewGroupingDrawer";
import { alertsText } from "./customize/settingsModel";
import { fetchTopicAlerts } from "../api/alertsApi";
import LensSorting from "./customize/LensSorting";
import {
  ADD_GROUPING,
  groupByOptions,
  useLensReady,
} from "./customize/lensModel";

// A suggested split ({key, label}) as the split it starts: attribute keys
// read raw, as the picker lists them.
const splitFromKey = (item) => {
  const property = propertyFromSuggestion(item);
  return property && property.type === "attribute"
    ? { ...property, label: property.key }
    : property;
};

const LiveMap = lazy(() => import("./LiveMap"));
const LiveSplit = lazy(() => import("./LiveSplit"));
const row = {
  direction: "row",
  alignItems: "center",
  flexWrap: "wrap",
  gap: 1,
};
const loading = (
  <Skeleton variant="rounded" height={290} aria-label="Loading topics" />
);
const fields = (config) => config.lenses?.some((l) => l.map_only);
const selected = (list, id) => list.find((i) => i.id === id) ?? list[0];
const asNumber = (n) => (Number.isFinite(n) ? formatCount(n) : "–");
const COMPACT = [0, 1].map(
  (digits) =>
    new Intl.NumberFormat("en-US", {
      notation: "compact",
      maximumFractionDigits: digits,
    }),
);
// "508", "9,870", "12.5k", "184k", "1.2m": exact below 10,000, short above
// it, with no decimal once three whole digits show.
const compactCount = (n) => {
  if (!Number.isFinite(n)) return "–";
  const size = Math.abs(n);
  if (size < 10000) return formatCount(n);
  const lead = size / 1000 ** Math.floor(Math.log10(size) / 3);
  return COMPACT[lead >= 100 ? 0 : 1].format(n).toLowerCase();
};

const WINDOW_MS = 30000;
// A window read in the last two minutes (the cache keeps a read that long)
// is read again when the page opens, so a return shows the cached topics at
// once instead of waiting for a window no cache holds.
const KEEP_WINDOW_MS = 120000;
const lastWindow = new Map();
const currentWindow = () => Math.floor(Date.now() / WINDOW_MS) * WINDOW_MS;
function openingWindow(projectId) {
  const kept = lastWindow.get(projectId);
  return Number.isFinite(kept) && Date.now() - kept < KEEP_WINDOW_MS
    ? kept
    : currentWindow();
}

// A read's parameters apart from where its window ends. The window's length
// stays in, so one period never stands in for another.
function unwindowed(params) {
  const { start, end, ...rest } = params ?? {};
  return JSON.stringify(
    Object.entries({ ...rest, span: Date.parse(end) - Date.parse(start) })
      .filter(([, value]) => value !== undefined)
      .sort(([a], [b]) => (a < b ? -1 : 1)),
  );
}

// The newest data the query cache still holds for a read of this scope on
// any window, or undefined. A return to the page shows it at once while the
// newer window loads, rather than a skeleton. Filtered reads are never kept
// (the cache drops them when the page leaves), and nothing read before an
// edit to the project's topics stands in.
function cachedRead(client, kind, params) {
  if (params.filters?.length) return undefined;
  const want = unwindowed(params);
  const queries = client.getQueryCache().findAll({
    queryKey: [...topicsKeys.all, params.project_id, kind],
  });
  let newest;
  for (const query of queries) {
    const { data, dataUpdatedAt, isInvalidated } = query.state;
    if (data === undefined || isInvalidated) continue;
    if (query.queryKey.length !== topicsKeys.all.length + 3) continue;
    if (unwindowed(query.queryKey.at(-1)) !== want) continue;
    if (!newest || dataUpdatedAt > newest.at)
      newest = { at: dataUpdatedAt, data };
  }
  return newest?.data;
}

// The last data a read returned for one scope: `key` names everything the
// read depends on except its window's end. A newer window that is still
// loading, or a refresh that failed, keeps it on screen; another scope drops
// it. With `cached`, a scope this page has not shown yet starts from what the
// cache holds for it on an earlier window, so the page opens again on the
// topics it showed before.
function useHeld(query, key, cached) {
  const held = useRef(null);
  if (query.data !== undefined) held.current = { key, data: query.data };
  else if (cached && held.current?.key !== key) {
    const data = cached();
    if (data !== undefined) held.current = { key, data };
  }
  return held.current?.key === key ? held.current.data : undefined;
}

// Whether the page shows the default scope: Past 7D and no filters.
const defaultScope = (view) => !view || (view.days === "7" && !view.filtered);

// What the filter panel's footer counts: the applied filters' matches of
// every unit in the period, or that the count is on its way.
function panelCount(filtered, pending, totals, words) {
  if (!filtered) return null;
  if (pending) return { pending: true };
  return {
    matched: totals?.matched_sessions,
    total: totals?.sessions,
    many: words.many,
  };
}

// What the status counts. On the default scope, the sessions sorted in the
// last 7 days ("184k sessions"). Another period counts that period's
// sessions, and filters count how many of them match ("Filtered · 0 of 184k
// sessions"), once the page has read them; until then the 7-day count says
// that it is one.
function countText(config, view) {
  const words = unitWords(config);
  const units = (n) => `${compactCount(n)} ${n === 1 ? words.one : words.many}`;
  const { sessions_sorted: sorted } = config.coverage ?? {};
  const week = Number.isFinite(sorted) ? units(sorted) : null;
  if (defaultScope(view)) return week;
  const { all, matched } = view;
  if (view.filtered && Number.isFinite(matched) && Number.isFinite(all))
    return `Filtered · ${compactCount(matched)} of ${units(all)}`;
  if (!view.filtered && Number.isFinite(all)) return units(all);
  return week && `${week} · last 7 days`;
}

// The one line of status on the toolbar: a coloured dot and the count
// ("● 184k sessions"). Sorting and paused keep a state word, since a viewer
// sees no other sign of them. The detail (how many of all sessions, when,
// coverage, Basic) sits in the tooltip.
function statusText(config, view) {
  const words = unitWords(config);
  const { done = 0, total: scheduled } = config.backfill ?? {};
  if (config.status === "backfilling")
    return `Sorting · ${asNumber(done)}${scheduled ? ` of ${asNumber(scheduled)}` : ""} ${words.many}`;
  const count = countText(config, view);
  if (config.status === "paused_credits")
    return count ? `Paused · ${count}` : "Paused";
  return count ?? "Live";
}

// How a filter on a call-level field (Model, Status) picks a unit.
const matchRule = (words) =>
  `A ${words.one} matches if any call in it matches.`;

// The tooltip's line for a period or filters other than the default. With
// filters it spells them out and says how a call-level field picks units.
function scopeDetail(config, view) {
  if (defaultScope(view) || !Number.isFinite(view.all)) return null;
  const words = unitWords(config);
  if (view.filtered && Number.isFinite(view.matched)) {
    const which = view.note ? `: ${view.note}` : "";
    return `${asNumber(view.matched)} of ${asNumber(view.all)} ${words.many} in ${view.label} match the filters${which}. ${matchRule(words)}`;
  }
  return `${asNumber(view.all)} ${view.all === 1 ? words.one : words.many} in ${view.label}`;
}

function statusDetail(config, view) {
  const words = unitWords(config);
  const {
    sessions_sorted: sorted,
    sessions_total: total,
    last_sorted_at: at,
  } = config.coverage ?? {};
  const state =
    config.status === "paused_credits"
      ? "Paused · monthly credit limit"
      : config.status === "backfilling"
        ? "Sorting"
        : "Live";
  return [
    state,
    Number.isFinite(sorted)
      ? `${asNumber(sorted)}${Number.isFinite(total) ? ` of ${asNumber(total)}` : ""} ${words.many} sorted in the last 7 days`
      : "Coverage pending",
    scopeDetail(config, view),
    at ? `Last sorted ${formatWhen(at)}` : "No completed batch yet",
    config.coverage_rate < 1 &&
      `${formatPercent(config.coverage_rate)} coverage`,
    config.reading_mode === "basic" && "Basic: grouping without model calls",
  ]
    .filter(Boolean)
    .join(" · ");
}

function StatusItem({ config, view }) {
  const backfill = config.status === "backfilling";
  const paused = config.status === "paused_credits";
  return (
    <Tooltip title={statusDetail(config, view)} describeChild arrow>
      <Stack
        direction="row"
        gap={0.75}
        alignItems="center"
        tabIndex={0}
        data-testid="topics-status"
        sx={{ flexShrink: 0, mr: 0.5 }}
      >
        <Box
          aria-hidden="true"
          sx={{
            height: 7,
            width: 7,
            borderRadius: "50%",
            flexShrink: 0,
            bgcolor: paused
              ? "warning.main"
              : backfill
                ? "info.main"
                : "success.main",
          }}
        />
        <Typography
          variant="s1"
          color="text.secondary"
          role="status"
          sx={{ whiteSpace: "nowrap", fontVariantNumeric: "tabular-nums" }}
        >
          {statusText(config, view)}
        </Typography>
      </Stack>
    </Tooltip>
  );
}
StatusItem.propTypes = {
  config: PropTypes.object.isRequired,
  // The page's period and filters, and the sessions it read for them.
  view: PropTypes.shape({
    days: PropTypes.string,
    label: PropTypes.string,
    filtered: PropTypes.bool,
    all: PropTypes.number,
    matched: PropTypes.number,
    // The filters in words, as the server reads them.
    note: PropTypes.string,
  }),
};

// The lead card Worth your attention shows: the first of the server's cards
// that matches a row shown, or else its own pick from the topics with
// sessions. None while the server's cards load.
function attentionLead(shown, ranked, measure) {
  if (ranked === null || !measure) return null;
  if (ranked?.length) return ranked[0];
  return (
    highlights(
      shown.filter((t) => t.sessions > 0),
      measure,
    )[0] ?? null
  );
}

// A refresh failed: the topics shown are the last ones read.
function StaleNote({ onRetry }) {
  return (
    <Alert
      severity="warning"
      action={
        <Button color="inherit" size="small" onClick={onRetry}>
          Retry
        </Button>
      }
    >
      Couldn&apos;t refresh. These are the last topics read.
    </Alert>
  );
}
StaleNote.propTypes = { onRetry: PropTypes.func.isRequired };

// What changed could not be read and nothing was read before: say so, rather
// than rank the topics another way without a word.
function ChangesUnread({ onRetry }) {
  return (
    <Box component="section" aria-label="Worth your attention">
      <Typography component="h2" sx={{ ...titleStyle, mb: 1.25 }}>
        Worth your attention
      </Typography>
      <Alert
        severity="warning"
        action={
          <Button color="inherit" size="small" onClick={onRetry}>
            Retry
          </Button>
        }
      >
        Couldn&apos;t read what changed.
      </Alert>
    </Box>
  );
}
ChangesUnread.propTypes = { onRetry: PropTypes.func.isRequired };

// Sorting progress and the paused notice, under the toolbar.
function StatusNotices({ config, canWrite, onSettings }) {
  const backfill = config.status === "backfilling";
  const paused = config.status === "paused_credits";
  const { done = 0, total: scheduled } = config.backfill ?? {};
  return (
    <>
      {backfill && (
        <LinearProgress
          aria-label="Sorting progress"
          variant={scheduled ? "determinate" : "indeterminate"}
          value={
            scheduled ? Math.min(100, (100 * done) / scheduled) : undefined
          }
        />
      )}
      {paused && canWrite && (
        <Alert
          severity="warning"
          action={<Button onClick={onSettings}>Review limit</Button>}
        >
          Sorting paused. Existing results remain available.
        </Alert>
      )}
    </>
  );
}
StatusNotices.propTypes = {
  config: PropTypes.object.isRequired,
  canWrite: PropTypes.bool,
  onSettings: PropTypes.func.isRequired,
};

// The page's ⋯, at the right end of the hub's tab row (in place on narrow
// screens). New topics opens the review of suggested topics; it waits while
// sorting runs or is paused. Export CSV stays listed and greys out when
// there is nothing to export.
function liveMenuItems({
  config,
  canWrite,
  onReview,
  onEdit,
  onSettings,
  onAlerts,
  onRefresh,
  onExport,
}) {
  const waiting = config.review_count;
  return [
    {
      id: "review",
      label: "New topics",
      icon: "solar:stars-minimalistic-linear",
      count: waiting ? formatCount(waiting) : null,
      detail: waiting ? "Add, merge or ignore" : "Nothing waiting",
      disabled: !onReview || config.status !== "live",
      onClick: onReview,
    },
    canWrite && {
      id: "edit",
      label: "Edit topics",
      icon: "solar:pen-2-linear",
      detail: "Rename, merge, split or hide",
      disabled: !onEdit || config.status !== "live",
      onClick: onEdit,
    },
    canWrite && {
      id: "settings",
      label: "Settings",
      icon: "solar:settings-linear",
      detail: "What to read, coverage, groupings, privacy",
      onClick: onSettings,
    },
    {
      id: "alerts",
      label: "Alerts",
      icon: "solar:bell-linear",
      detail: "Where topic alerts are sent",
      onClick: onAlerts,
    },
    {
      id: "refresh",
      label: "Refresh",
      icon: "solar:refresh-linear",
      onClick: onRefresh,
    },
    {
      id: "export",
      label: "Export CSV",
      icon: "solar:download-linear",
      divider: true,
      disabled: !onExport,
      onClick: onExport,
    },
  ].filter(Boolean);
}

function PageMenu(props) {
  return (
    <TopicsActionSlot name="sourceActions">
      <MoreMenu items={liveMenuItems(props)} />
    </TopicsActionSlot>
  );
}
PageMenu.propTypes = {
  config: PropTypes.object.isRequired,
  canWrite: PropTypes.bool,
  onReview: PropTypes.func,
  onEdit: PropTypes.func,
  onAlerts: PropTypes.func,
  onSettings: PropTypes.func.isRequired,
  onRefresh: PropTypes.func.isRequired,
  onExport: PropTypes.func,
};

// A backfill has no readable overview yet. The config query polls while
// sorting, so only mount the data queries after the worker has committed.
export default function LiveDashboard(props) {
  const { config, canWrite, onSettings, onRefresh } = props;
  const [params, setParams] = useSearchParams();
  const cohort = params.get("cohort");
  const selection = useLiveCohort(props.projectId, cohort);
  if (selection.missing)
    return (
      <Alert
        severity="warning"
        sx={{ m: 3 }}
        action={
          <Button
            color="inherit"
            onClick={() => {
              const next = new URLSearchParams(params);
              next.delete("cohort");
              setParams(next, { replace: true });
            }}
          >
            Clear filters
          </Button>
        }
      >
        This selection is unavailable. Reapply your filters in this tab.
      </Alert>
    );
  if (config.status !== "backfilling")
    return <ReadyDashboard {...props} cohort={cohort} selection={selection} />;
  return (
    <Stack gap={2} sx={{ px: { xs: 1.5, sm: 3 }, pt: 2, pb: 4, minWidth: 0 }}>
      <Stack {...row}>
        <StatusItem config={config} />
        <PageMenu
          config={config}
          canWrite={canWrite}
          onSettings={onSettings}
          onRefresh={onRefresh}
        />
      </Stack>
      <StatusNotices
        config={config}
        canWrite={canWrite}
        onSettings={onSettings}
      />
      <Stack alignItems="center" spacing={1} sx={{ py: 5 }} role="status">
        <Iconify icon="solar:widget-4-linear" width={28} />
        <Typography component="h2" sx={{ fontSize: 16, fontWeight: 600 }}>
          Finding your first topics
        </Typography>
        <Typography variant="s1" color="text.secondary">
          You can leave this page while sorting continues.
        </Typography>
      </Stack>
      <Box aria-hidden="true">{loading}</Box>
    </Stack>
  );
}

function ReadyDashboard({
  projectId,
  cohort,
  selection,
  config,
  canWrite,
  onSettings,
  onRefresh,
  addGrouping = false,
  onAddGroupingClosed,
}) {
  const [params, setParams] = useSearchParams();
  const navigate = useNavigate();
  const why = useWhyInTopics();
  const [review, setReview] = useState(false);
  // Edit topics (the list in edit mode) and the topic list's history.
  const [editing, setEditing] = useState(false);
  const [history, setHistory] = useState(false);
  // The sort chosen before Edit topics, which reads the list in your order.
  const sortBefore = useRef(null);
  // The New grouping drawer.
  const [adding, setAdding] = useState(false);
  const [finding, setFinding] = useState(false);
  const [query, setQuery] = useState("");
  const [split, setSplit] = useState(null);
  // Where the filter panel shows: the Filter pill, a chip, the chips' "+"
  // or the empty state's Edit filters; null while it is closed.
  const [filterAnchor, setFilterAnchor] = useState(null);
  const project = useOutletContext()?.project;
  // A voice project filters its calls by their own fields.
  const voice = project?.source === SIMULATOR_SOURCE;
  const { rows, filters } = selection;
  const setRows = (nextRows) => {
    try {
      if (nextRows.length && !selection.save)
        throw new Error("Missing project scope");
      const key = nextRows.length ? selection.save(nextRows) : null;
      const next = new URLSearchParams(params);
      if (key) next.set("cohort", key);
      else next.delete("cohort");
      setParams(next);
    } catch {
      enqueueSnackbar(
        "Could not apply these filters. Your selection is unchanged.",
        {
          variant: "error",
        },
      );
    }
  };
  // Filters a switch from another project carried here.
  useCarriedFilters({
    store: selection.store,
    projectId,
    unit: config.unit,
    voice,
    projectName: project?.name,
    onApply: setRows,
  });
  const [applied, setApplied] = useState(rows);
  // Align each auto-refresh to a shared 30-second window. Different
  // viewers can reuse one overview while manual refresh remains immediate.
  // Opening the page again soon keeps the window it read last.
  const [stamp, setStamp] = useState(() => openingWindow(projectId));
  useEffect(() => {
    lastWindow.set(projectId, stamp);
  }, [projectId, stamp]);
  const client = useQueryClient();
  const section = useRef(null);
  const top = useRef(null);
  const interval = useTopicsRefetchInterval(projectId);
  const refreshEvery = interval;
  useEffect(() => {
    if (!refreshEvery) return undefined;
    const timer = setInterval(() => {
      if (!document.hidden) setStamp(currentWindow());
    }, refreshEvery);
    return () => clearInterval(timer);
  }, [refreshEvery]);
  useEffect(() => {
    if (!rows.length) {
      setApplied(rows);
      return undefined;
    }
    const timer = setTimeout(() => setApplied(rows), 350);
    return () => clearTimeout(timer);
  }, [rows]);
  const filtering = rows !== applied;
  const basic = config.reading_mode === "basic";
  const lenses = liveLenses(config).filter((l) => !basic || l.id !== "feel");
  const lens = selected(lenses, params.get("lens"));
  const lensId = lens?.id;
  const compare = selected(BASELINES, params.get("compare"));
  const sort =
    selected([...LIVE_SORTS, POSITION_SORT], params.get("sort")) ??
    DEFAULT_SORT;
  const options = [
    ...VIEWS.filter((v) => v.id !== "map" || fields(config)).map((v) =>
      basic && v.id === "bars" ? { ...v, label: "Session bars" } : v,
    ),
    ...DIAGNOSTICS.filter(
      (v) => !basic || !["evals", "silent", "fixfirst"].includes(v.id),
    ),
  ];
  const view = selected(options, params.get("view")).id;
  const map = view === "map";
  // On the map, Group by also offers the map-only "What the AI did"; the
  // other views keep the grouping chosen before it.
  const mapDid = map && fields(config) && params.get("map") === "did";
  const [mapLead, setMapLead] = useState(null);
  const [mapEnd, setMapEnd] = useState(null);
  const mapSlots = mapLead && mapEnd ? { lead: mapLead, end: mapEnd } : null;
  const volumeView = view === "time" || view === "matrix";
  // The map and the volume views draw two weeks at most.
  const { options: periodsAvailable, chosen: periods } = periodChoices(
    params.get("days"),
    volumeView || map,
  );
  const date = reportWindow(periods.id, stamp);
  const diagnostic = DIAGNOSTICS.some((entry) => entry.id === view);
  const grid = !map && !diagnostic;
  const choices = useLiveRead(
    "measures",
    { project_id: projectId, lens: lensId },
    Boolean(lensId) && !map && !volumeView,
  );
  const measures = measureChoices(
    choices.isError ? null : choices.data,
    null,
    basic,
  );
  const preferred = params.get("measure");
  // Basic sorting identifies errors, but it cannot infer successful resolution.
  const measure =
    measures.find((m) => m.id === preferred)?.id ||
    (basic ? "error_share" : choices.data?.default || defaultMeasureId(lensId));
  const scope = scopeParams({
    projectId,
    lens: lensId,
    range: date,
    measure,
    filters,
    compare: compare.id,
  });
  const enabled = Boolean(lens) && !filtering;
  // What the reads are about apart from their window's end. A read for a
  // newer window of the same scope keeps the last one on screen until it
  // lands, and a failed refresh keeps it too.
  const sameScope = JSON.stringify([
    projectId,
    lensId,
    periods.id,
    measure,
    compare.id,
    cohort ?? "",
  ]);
  const overviewParams = { ...scope, sort: sort.id, with_why: why.on ? 1 : 0 };
  const overview = useLiveRead("overview", overviewParams, enabled && grid);
  // The project's releases in the window, on the Over time chart; read
  // only while that view shows.
  const releases = useReleaseMarkers(
    projectId,
    { start: scope.start, end: scope.end },
    { enabled: why.on && view === "time" },
  );
  const source = useHeld(
    overview,
    JSON.stringify([sameScope, sort.id, why.on ? 1 : 0]),
    () => cachedRead(client, "overview", overviewParams),
  );
  const showHero = view === "bars" && !split && !topicQuery(query) && !editing;
  // Basic error counts already rank the attention cards from the overview,
  // so the change read stays off there.
  const changesOff = basic && measure === "error_share";
  // Read beside the overview, not after it: the cards join its rows by id.
  const changes = useLiveRead(
    "changes",
    scope,
    enabled && showHero && !changesOff,
  );
  const heldChanges = useHeld(changes, sameScope, () =>
    cachedRead(client, "changes", scope),
  );
  const breakDown = useLiveRead(
    "split",
    {
      project_id: projectId,
      lens: lensId,
      ...date,
      measure,
      filters,
      property: split,
    },
    enabled && grid && Boolean(split),
  );
  const heldSplit = useHeld(breakDown, JSON.stringify([sameScope, split]));
  // The Map tile draws the groups where the map puts them: a light read of
  // the same map (its clusters, a handful of dots), unfiltered and to the
  // hour, so the 30-second refresh reads it again at most once an hour (the
  // server keeps the map for five minutes per hour as well).
  const tileEnd = Math.ceil(Date.parse(date.end) / 3600000) * 3600000;
  const mapTile = useLiveRead(
    "map",
    {
      project_id: projectId,
      lens: lensId,
      start: new Date(tileEnd - 7 * 86400000).toISOString(),
      end: new Date(tileEnd).toISOString(),
      max_points: 100,
    },
    enabled && !map && fields(config) && !basic,
  );
  const mapClusters =
    mapTile.data?.meta?.state === "ok" ? mapTile.data.clusters : null;
  const breakdown = split ? heldSplit ?? null : null;
  // No cards (null) when the read is off; undefined while it loads, or when
  // it failed with nothing read before (then the page says so).
  const cards = !showHero || changesOff ? null : heldChanges;
  const changesFailed = cards === undefined && changes.isError;
  const topics = useMemo(
    () => liveRows(source, cards, breakdown, basic, periodDays(periods.id)),
    [source, cards, breakdown, basic, periods.id],
  );
  const shown = useMemo(() => findTopics(topics, query), [topics, query]);
  const columns = breakdown?.values?.map((item) => item.label || item.v) ?? [];
  const goalCards = rankedHighlights(shown, cards, measure);
  // The lead card offers to explain its change only when it shows one: the
  // same lead and the same size of change that the card draws.
  const lead = showHero
    ? attentionLead(shown, goalCards, source?.measure)
    : null;
  const leadMoved =
    Boolean(lead) && strongChange(lead.measure, source?.measure?.unit);
  const reading = measures.find((m) => m.id === measure) ?? source?.measure;
  // The Compare choice names the window the server compared with ("Same day
  // last week" on a 24-hour period), not only the kind of compare.
  const comparedWith = compare.id !== "none" ? source?.compare?.label : null;
  const baselines = BASELINES.map((b) =>
    b.id === compare.id && comparedWith ? { ...b, label: comparedWith } : b,
  );
  // Topics in scope, none with a session: the page says so rather than
  // list every topic at 0.
  const noSessions = topics.length > 0 && !topics.some((t) => t.sessions > 0);
  const counted = unitWords(config);
  const change = (updates) =>
    setParams((before) => {
      const next = new URLSearchParams(before);
      for (const [key, value] of Object.entries(updates)) {
        if (!value) next.delete(key);
        else next.set(key, value);
      }
      return next;
    });
  // Someone who may change the workspace adds groupings from Group by; a
  // new one says when its first sort is done, with Show it.
  const canAddGrouping = Boolean(canWrite) && config.status === "live";
  useLensReady(config, (id) => change({ lens: id, measure: null, map: null }));
  // Group by, and a map panel's link to the paired grouping: "did" is the
  // map-only What the AI did.
  const chooseGrouping = (id) => {
    if (id === "did") {
      change({ map: "did" });
      return;
    }
    if (id === ADD_GROUPING) {
      setAdding(true);
      return;
    }
    setSplit(null);
    change({ lens: id, measure: null, map: null });
  };
  const chooseView = (id) => {
    change({ view: id === "bars" ? null : id });
    setSplit(null);
    setQuery("");
    setFinding(false);
    setEditing(false);
    top.current?.scrollIntoView?.({ block: "start" });
  };
  // Edit topics draws the list as bars, with no split, in your order (most
  // sessions first until someone sets one), so moving a topic never
  // re-reads the list under another sort.
  const startEditing = () => {
    sortBefore.current = params.get("sort");
    change({ view: null, sort: POSITION_SORT.id });
    setSplit(null);
    setEditing(true);
  };
  // ⋯ › Alerts: where Topics alerts go, with a way to change them.
  const showAlerts = async () => {
    let text;
    try {
      const read = await fetchTopicAlerts(projectId);
      text = alertsText(read?.alerts, counted.many);
    } catch {
      text = "Could not read the alerts. Try again.";
    }
    const toSettings = (key) => (
      <Button
        color="inherit"
        size="small"
        onClick={() => {
          closeSnackbar(key);
          onSettings();
        }}
      >
        Change in Settings
      </Button>
    );
    enqueueSnackbar(text, {
      variant: "info",
      action: canWrite ? toSettings : undefined,
    });
  };
  const editFromRow = () => {
    startEditing();
    enqueueSnackbar(
      "Edit mode is on. Use the row controls to rename, merge or split.",
      { variant: "info" },
    );
  };
  // Done: whether the list changed and its version, with its history.
  const finishEditing = (summary) => {
    setEditing(false);
    // The sort before editing comes back, unless a new order was saved.
    if (!summary.ordered) change({ sort: sortBefore.current });
    enqueueSnackbar(doneText(summary), {
      variant: summary.changed ? "success" : "info",
      action: (key) => (
        <Button
          color="inherit"
          size="small"
          onClick={() => {
            closeSnackbar(key);
            setHistory(true);
          }}
        >
          View history
        </Button>
      ),
    });
  };
  const topicPath = (topic) =>
    liveTopicPath({ ...scope, basic, cohort }, topic);
  // Any filter on, dates included, starts a new explanation instead of
  // opening the saved one; the lead card names its button by the same rule.
  const narrowed = filters.length > 0;
  const open = (topic, action, example) => {
    if (action === "why" && opensSavedWhy(topic, narrowed)) {
      navigate(
        paths.dashboard.insightsHub.why(projectId, topic.why.explanation_id),
        {
          state: {
            from: "topics",
            subject: { topic: true, name: topic.name, lens: lensId },
          },
        },
      );
      return;
    }
    navigate(
      liveTopicPath({ ...scope, basic, cohort }, topic, action, example),
    );
  };
  const whyOn =
    canWrite &&
    why.on &&
    !measure.startsWith("attr:") &&
    measure !== "thumbs_down_rate";
  const handoffs = {
    live: true,
    busy: false,
    whyOn,
    // With filters on, the way into why explains the filtered units.
    filtered: narrowed,
    explain: (topic) => open(topic, "why"),
    check: (topic) => open(topic, "fix"),
    // Explain in Reports: the topic page hands its sessions to a report.
    report: (topic) => open(topic, "report"),
    // Rename, merge or split…: the list in edit mode.
    edit: canWrite && config.status === "live" ? editFromRow : undefined,
  };
  const jump = () => {
    section.current?.scrollIntoView?.({ behavior: "smooth", block: "start" });
    section.current?.focus({ preventScroll: true });
  };
  const model = { ...source, splits: columns, source: "live", basic };
  const download = () => {
    saveCsv(
      liveCsv(model, shown, scope),
      topicsCsvName(null, projectId, lensId),
    );
    enqueueSnackbar(`Exported ${formatCount(shown.length)} topics`, {
      variant: "success",
    });
  };
  // Topics already read for this scope stay on screen through a newer
  // window's read and a failed refresh; the error page is for a scope with
  // nothing read yet. Wherever the kept read shows (its topics, none, or a
  // split it cannot draw), a failed refresh says so with a retry.
  const reread = () => overview.refetch();
  const stale = overview.isError && source && <StaleNote onRetry={reread} />;
  // The other views, under the topics and under the map (marked there).
  const explore = (
    <Stack gap={1.5} ref={section} tabIndex={-1} sx={{ outline: 0 }}>
      <Typography variant="m3" component="h2" sx={{ fontWeight: 600 }}>
        Explore
      </Typography>
      <LiveTiles
        options={options}
        topics={shown}
        onView={chooseView}
        measure={model.measure}
        mapClusters={mapClusters}
        selected={view}
      />
    </Stack>
  );
  // Split view: every topic's values of the Split by property as dots, or
  // why there is nothing to split and the way on.
  const splitView = breakdown && (
    <LiveSplitView
      breakdown={breakdown}
      topics={shown}
      measure={model.measure}
      lens={lens}
      units={counted}
      topicPath={topicPath}
      filterCount={filters.length}
      onBack={() => setSplit(null)}
      onSplit={(item) => setSplit(splitFromKey(item))}
      onRemoveFilter={() =>
        setRows(rowsWithoutSplitKey(rows, breakdown.property?.key))
      }
    />
  );
  let body;
  if (!lens)
    body = <Alert severity="info">There are no active groupings.</Alert>;
  else if (filtering) body = loading;
  else if (editing && grid && source)
    body = (
      <EditTopics
        key={lensId}
        projectId={projectId}
        lens={lens}
        topics={shown}
        measure={model.measure}
        units={counted}
        labels={source.outcome_labels}
        // An order needs every topic: none while a search or filters
        // narrow the list.
        canReorder={!topicQuery(query) && !filters.length}
        onOrder={() => change({ sort: POSITION_SORT.id })}
        onDone={finishEditing}
      />
    );
  else if (map)
    body = (
      <>
        <Suspense fallback={loading}>
          <LiveMap
            scope={scope}
            basic={basic}
            days={String(
              (Date.parse(date.end) - Date.parse(date.start)) / 86400000,
            )}
            query={query}
            lens={mapDid ? "did" : lensId}
            slots={mapSlots}
            canWrite={canWrite}
            onSettings={canWrite ? onSettings : undefined}
            onOpen={(t) => open(t)}
            onReview={(id) => setReview(id || true)}
            onExample={(t, id) => open(t, null, id)}
            onBack={() => chooseView("bars")}
            onNavigate={navigate}
            onLens={chooseGrouping}
            onWhy={whyOn ? (t) => open(t, "why") : undefined}
          />
        </Suspense>
        {explore}
      </>
    );
  else if (diagnostic)
    body = (
      <LiveInsights
        key={view + "-" + lensId}
        scope={scope}
        measure={reading ?? { id: measure, unit: "pct" }}
        view={view}
        onView={chooseView}
        onOpen={open}
      />
    );
  else if (!source && (overview.isError || !overview.isLoading))
    body = (
      <ErrorState
        title="Could not read live topics"
        onRetry={overview.refetch}
      />
    );
  else if (!source || (split && !heldSplit && breakDown.isLoading))
    body = loading;
  else if (split && !heldSplit && breakDown.isError)
    body = (
      <ErrorState
        title="Could not compare groups"
        onRetry={breakDown.refetch}
      />
    );
  else if (breakdown?.blocked)
    body = (
      <>
        {stale}
        {splitView}
      </>
    );
  else if (noSessions && filters.length > 0)
    body = (
      <>
        {stale}
        <NoMatches
          many={counted.many}
          note={source?.filters_note}
          onEdit={setFilterAnchor}
          onClear={() => setRows([])}
        />
      </>
    );
  else if (noSessions || !shown.length)
    body = (
      <>
        {stale}
        <Stack gap={1} alignItems="center" sx={{ py: 6 }}>
          <Typography variant="m3">
            {noSessions
              ? `No ${counted.many} in this period`
              : query
                ? "No matching topics"
                : "No topics in this period"}
          </Typography>
          {query && !noSessions ? (
            <Button onClick={() => setQuery("")}>Clear search</Button>
          ) : (
            rows.length > 0 && (
              <Button onClick={() => setRows([])}>Clear filters</Button>
            )
          )}
        </Stack>
      </>
    );
  else
    body = (
      <>
        {stale}
        {showHero &&
          (changesFailed ? (
            <ChangesUnread onRetry={() => changes.refetch()} />
          ) : (
            <TopicAttention
              topics={shown}
              ranked={goalCards}
              measure={model.measure}
              onOpen={(t) => open(t)}
              onWhy={whyOn && leadMoved ? handoffs.explain : undefined}
              onFix={canWrite ? (t) => open(t, "simulate") : undefined}
              onMore={jump}
              filtered={narrowed}
            />
          ))}
        {filters.length > 0 && (
          <Typography variant="s1" color="text.secondary">
            Topic details keep these filters in this tab.
          </Typography>
        )}
        {breakdown ? (
          splitView
        ) : (
          <Results
            key={lensId + view}
            topics={shown}
            model={model}
            view={view}
            lens={lens}
            topicPath={topicPath}
            onOpen={(t) => open(t)}
            handoffs={handoffs}
            releases={releases}
          />
        )}
        {view === "bars" && explore}
      </>
    );
  const exportable =
    grid &&
    Boolean(source) &&
    shown.length > 0 &&
    !filtering &&
    (!split || (!!breakdown && !breakdown.blocked));
  const matchCount = panelCount(
    filters.length > 0,
    filtering || (!source && overview.isFetching),
    source?.totals,
    counted,
  );
  const statusView = {
    days: periods.id,
    label: periods.label,
    filtered: filters.length > 0,
    all: source?.totals?.sessions,
    matched: source?.totals?.matched_sessions,
    note: source?.filters_note || undefined,
  };
  // One toolbar row of selects, then a quiet row with the status, Sort and
  // Find. The ⋯ goes to the hub's tab row where there is one.
  return (
    <Stack
      ref={top}
      gap={2}
      sx={{ px: { xs: 1.5, sm: 3 }, pt: 2, pb: 4, minWidth: 0 }}
    >
      <Stack gap={1}>
        <Stack {...row}>
          {lens && (
            <Choice
              label="Group by"
              options={
                map
                  ? mapGroupings(lenses, config)
                  : groupByOptions(lenses, canAddGrouping)
              }
              value={mapDid ? "did" : lens.id}
              onSelect={chooseGrouping}
            />
          )}
          <Choice
            label="View"
            options={options}
            value={view}
            onSelect={chooseView}
          />
          {map && <Box ref={setMapLead} sx={{ display: "contents" }} />}
          {!map &&
            !volumeView &&
            measures.length > 0 &&
            (!diagnostic || ["moved", "hurt"].includes(view)) && (
              <Choice
                label="Measure"
                value={measure}
                options={measures}
                onSelect={(id) => change({ measure: id })}
              />
            )}
          {/* Split by on any view but Hardest hit, which compares groups
              its own way; a split draws on the outcome bars. */}
          {view !== "hurt" && (
            <Suspense fallback={null}>
              <LiveSplit
                scope={scope}
                value={split}
                onSelect={(property) => {
                  setSplit(property);
                  if (property && view !== "bars") change({ view: null });
                }}
              />
            </Suspense>
          )}
          {!map &&
            !split &&
            (view === "bars" || view === "table" || view === "moved") && (
              <Choice
                label="Compare"
                options={baselines}
                value={compare.id}
                onSelect={(id) => change({ compare: id })}
              />
            )}
          {map && (
            <>
              <Box sx={{ flex: 1 }} />
              <StatusItem config={config} view={statusView} />
              <Box ref={setMapEnd} sx={{ display: "contents" }} />
            </>
          )}
          <TopicsActionSlot name="scopeActions">
            <Choice
              label="Time range"
              icon="solar:calendar-linear"
              options={periodsAvailable}
              value={periods.id}
              onSelect={(days) => change({ days })}
            />
            <ScopeFilter
              projectId={projectId}
              rows={rows}
              onApply={setRows}
              unit={config.unit}
              units={counted}
              voice={voice}
              anchor={filterAnchor}
              onAnchor={setFilterAnchor}
              matchCount={matchCount}
            />
          </TopicsActionSlot>
        </Stack>
        <Stack {...row} sx={{ minHeight: map ? 0 : 28 }}>
          {/* On the map the status sits in the map's own toolbar row. */}
          {!map && <StatusItem config={config} view={statusView} />}
          {/* The two weeks' changes, beside the live status. */}
          {!map && why.on && <ChangesPill projectId={projectId} />}
          {grid && (
            <SortButton
              sort={sort}
              options={sortChoices(LIVE_SORTS, topics, sort.id)}
              onSort={(id) => change({ sort: id })}
            />
          )}
          {!diagnostic && !map && (
            <FindTopic
              open={finding || Boolean(query)}
              query={query}
              onOpen={() => setFinding(true)}
              onQuery={setQuery}
              onClear={() => {
                setFinding(false);
                setQuery("");
              }}
            />
          )}
          <PageMenu
            config={config}
            canWrite={canWrite}
            onSettings={onSettings}
            onRefresh={() => {
              setStamp(Date.now());
              onRefresh();
            }}
            onReview={() => setReview(true)}
            onEdit={lens && !editing ? startEditing : undefined}
            onAlerts={showAlerts}
            onExport={exportable ? download : undefined}
          />
        </Stack>
        <ScopeChips
          rows={rows}
          filters={filters}
          onApply={setRows}
          onAnchor={setFilterAnchor}
        />
      </Stack>
      <StatusNotices
        config={config}
        canWrite={canWrite}
        onSettings={onSettings}
      />
      {lens && !map && (
        <LensSorting lens={lens} empty={Boolean(source) && !topics.length} />
      )}
      {body}
      {(adding || addGrouping) && (
        <NewGroupingDrawer
          projectId={projectId}
          config={config}
          onCreated={(id) => id && chooseGrouping(id)}
          onClose={() => {
            setAdding(false);
            onAddGroupingClosed?.();
          }}
        />
      )}
      {review && (
        <ReviewDrawer
          projectId={projectId}
          units={counted}
          focusId={typeof review === "string" ? review : undefined}
          onClose={() => setReview(false)}
        />
      )}
      {history && lens && (
        <TopicHistory
          projectId={projectId}
          lens={lens}
          onClose={() => setHistory(false)}
        />
      )}
    </Stack>
  );
}
LiveDashboard.propTypes = {
  projectId: PropTypes.string.isRequired,
  config: PropTypes.object.isRequired,
  canWrite: PropTypes.bool,
  onSettings: PropTypes.func.isRequired,
  onRefresh: PropTypes.func.isRequired,
  // Settings asked for the New grouping drawer.
  addGrouping: PropTypes.bool,
  onAddGroupingClosed: PropTypes.func,
};

ReadyDashboard.propTypes = {
  ...LiveDashboard.propTypes,
  cohort: PropTypes.string,
  selection: PropTypes.object.isRequired,
};
