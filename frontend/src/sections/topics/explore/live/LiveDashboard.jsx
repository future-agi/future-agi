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
import { FAB_CLEARANCE_PB } from "src/sections/common/ux/useFabGutter";
import { SIMULATOR_SOURCE } from "src/sections/insights-hub/insightsHubLinks";
import { HUB_DATE_PILL_WIDTH } from "src/sections/insights-hub/hubContext";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  LinearProgress,
  Skeleton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import { visuallyHidden } from "@mui/utils";
import Iconify from "src/components/iconify";
import ErrorState from "src/components/error-state";
import { HOST_API } from "src/config-global";
import { paths } from "src/routes/paths";
import { copyToClipboard } from "src/utils/copyToClipboard";
import { closeSnackbar, enqueueSnackbar } from "notistack";
import { useLiveCohort } from "./liveCohort";
import {
  formatCount,
  formatPercent,
  formatWhen,
} from "src/sections/projects/Insights/insightsFormat";
import { describeFilter } from "src/sections/projects/Insights/insightsScope";
import { useWhyInTopics } from "../../why/whyList";
import ChangesPill from "../../why/ChangesPill";
import { useReleaseMarkers, utcDay } from "../../why/releaseMarkers";
import { recentMarkers, timeOf, useWhyMarkers } from "../../why/whyApi";
import { defaultMeasureId } from "../measures";
import { unitWords } from "../api/configApi";
import { topicsKeys } from "../api/topicsKeys";
import { Choice, NoMatches, ScopeChips, ScopeFilter } from "../TopicsScope";
import { FindTopic, MoreMenu, SortButton } from "../TopicsToolbar";
import { findTopics, topicQuery } from "../topicsSort";
import { saveCsv, topicsCsvName } from "../topicsCsv";
import { topicListName, topicSessionsLink } from "../topicSessionsLink";
import { runTopicEdit } from "../topic/topicEdits";
import { isUnsorted } from "../topic/topicChips";
import { projectDetailQueryKey } from "src/api/project/project-detail";
import { useTopicsRefetchInterval } from "../useTopicsRefetchInterval";
import TopicAttention, { titleStyle } from "../TopicAttention";
import { Results } from "../TopicViews";
import { VIEWS, highlights } from "../exploreModel";
import { liveReadKey, prefetchLiveRead, useLiveRead } from "./liveApi";
import {
  addressedPeriod,
  periodChoices,
  periodDays,
  shortenedNote,
  BASELINES,
  DIAGNOSTICS,
  LIVE_SORTS,
  DEFAULT_PERIOD,
  DEFAULT_SORT,
  reportWindow,
  liveLenses,
  lensCatalog,
  measureChoices,
  scopeParams,
  liveTopicPath,
  liveRows,
  rankedHighlights,
  shownChange,
  liveCsv,
  noFeelingRow,
  otherRow,
  otherTip,
  mapGroupings,
  opensSavedWhy,
  opensUnfilteredWhy,
  filterRefusal,
  lensOptions,
  viewMenu,
  measureMenu,
  liveSorts,
  overviewCall,
  crossesLenses,
  withSimulations,
  currentWindow,
  openingWindow,
  rememberWindow,
} from "./liveModel";
import ReviewDrawer from "./customize/ReviewDrawer";
import FirstSortTopics, { findingTopics, hasFirstTopics } from "./FirstSort";
import LiveTiles from "./LiveTiles";
import LiveFeelView from "./LiveFeelView";
import {
  feelShareOf,
  feelShareOptions,
  feelSortId,
  feelSorts,
} from "./feelModel";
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
import { fetchTopicUnits } from "../api/topicApi";
import { REPORT_HANDOVER, liveReportSeed } from "../topicHandoffs";
import { insightsReportLink } from "src/sections/projects/observeHandoff";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { useSimulateReady } from "../topic/loop/useLoopSteps";
import LensSorting from "./customize/LensSorting";
import {
  ADD_GROUPING,
  groupByOptions,
  picksRead,
  sortingPct,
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

// The measures each read by itself, which a switch waits on unless read
// ahead.
const SLOW_MEASURES = ["cost_per_session", "latency_p95"];

const LiveMap = lazy(() => import("./LiveMap"));
const MapCard = lazy(() => import("./MapCard"));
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
// The groupings the map draws: the built-in ones (tracer map view).
const MAPPED_LENSES = new Set(["want", "short", "feel"]);
// The built-in groupings, read ahead once one of them has settled.
const BUILT_IN = MAPPED_LENSES;
const selected = (list, id) => list.find((i) => i.id === id) ?? list[0];
const asNumber = (n) => (Number.isFinite(n) ? formatCount(n) : "–");
const COMPACT = [0, 1].map(
  (digits) =>
    new Intl.NumberFormat("en-US", {
      notation: "compact",
      maximumFractionDigits: digits,
    }),
);
// "508", "1.4k", "6.2k", "12.5k", "184k", "1.2M", as the design's compact
// counts: exact below 1,000, short from there, with no decimal once three
// whole digits show.
const compactCount = (n) => {
  if (!Number.isFinite(n)) return "–";
  const size = Math.abs(n);
  if (size < 1000) return formatCount(n);
  const lead = size / 1000 ** Math.floor(Math.log10(size) / 3);
  return COMPACT[lead >= 100 ? 0 : 1].format(n).replace(/K$/, "k");
};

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

// Hide takes a topic's row off the page's lists at once, and Undo puts it
// back where it was, before the server answers; the reads that follow
// confirm either. Passed to `runTopicEdit` as its `optimistic`.
function hideInLists(client, projectId, topicId) {
  const placed = [];
  const lists = () =>
    client.getQueryCache().findAll({
      queryKey: [...topicsKeys.all, projectId, "overview"],
    });
  return {
    apply: () => {
      placed.length = 0;
      for (const query of lists()) {
        const data = query.state.data;
        const rows = Array.isArray(data?.topics) ? data.topics : [];
        const index = rows.findIndex((row) => row?.id === topicId);
        if (index < 0) continue;
        placed.push({ key: query.queryKey, index, row: rows[index] });
        client.setQueryData(query.queryKey, {
          ...data,
          topics: rows.filter((row) => row?.id !== topicId),
        });
      }
    },
    revert: () => {
      for (const { key, index, row } of placed) {
        const data = client.getQueryData(key);
        if (!Array.isArray(data?.topics)) continue;
        if (data.topics.some((item) => item?.id === topicId)) continue;
        const topics = [...data.topics];
        topics.splice(Math.min(index, topics.length), 0, row);
        client.setQueryData(key, { ...data, topics });
      }
    },
  };
}

// Whether the page shows the default scope: Past 7D and no filters.
const defaultScope = (view) => !view || (view.days === "7" && !view.filtered);

// The Explore views a toolbar control leaves as they are hide it, as the
// design's full-width views do: switching Measure leaves these five
// unchanged (each counts by its own number), only What moved reads Compare,
// and only Who is hit hardest reads Split by. The pictures keep all three.
const NO_MEASURE_VIEWS = new Set([
  "trends",
  "spend",
  "fixfirst",
  "silent",
  "evals",
]);
const COMPARE_VIEWS = new Set(["moved"]);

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

// Whether the project reads a share of its sessions by choice.
const sampled = (config) => config.coverage_rate < 1;

// How many of the sessions that began in the last 7 days Topics has not read
// (the newest wait for the next pass; one it could not read stays out): 0 when
// it has read them all or the project reads a share by choice (those left out
// are not waiting to be read), null when the total is not known.
function unreadCount(config) {
  const { sessions_sorted: sorted, sessions_total: total } =
    config.coverage ?? {};
  if (sampled(config)) return 0;
  return Number.isFinite(sorted) && Number.isFinite(total)
    ? Math.max(0, total - sorted)
    : null;
}

// What the status counts: the sessions of the period the page read, the
// same total its table counts ("182k sessions"; before that read, the
// sessions sorted in the last 7 days), and beside it how many of that week
// are not read, which no count on the page holds ("· 2 not read"). A project
// that reads a share of its sessions says how many of how many are read ("685
// of 985 sessions read"), or the share where the whole is not known ("· 70% of
// sessions read"): its counts and costs are of those.
// Filters count how many of them match ("Filtered · 0 of 184k sessions") once
// the page has read them, and say they are being counted until then. Another
// period still unread says the 7-day count is one.
function countText(config, view) {
  const words = unitWords(config);
  const units = (n) => `${compactCount(n)} ${n === 1 ? words.one : words.many}`;
  const { sessions_sorted: sorted, sessions_total: total } =
    config.coverage ?? {};
  const week = Number.isFinite(sorted) ? units(sorted) : null;
  const { all, matched } = view ?? {};
  const share = sampled(config)
    ? ` · ${formatPercent(config.coverage_rate)} of ${words.many} read`
    : "";
  if (defaultScope(view)) {
    const count = Number.isFinite(all) ? all : sorted;
    const read = Number.isFinite(count) ? units(count) : null;
    if (share && read && Number.isFinite(total) && total >= count)
      return `${compactCount(count)} of ${units(total)} read`;
    const unread = resortProgress(config) == null ? unreadCount(config) : 0;
    if (read && unread) return `${read} · ${compactCount(unread)} not read`;
    return read && `${read}${share}`;
  }
  // Both counts compact ("Filtered · 1.3k of 184k sessions"), as the
  // design's count line reads; the filters in words sit in the tooltip.
  if (view.filtered && Number.isFinite(matched) && Number.isFinite(all))
    return `Filtered · ${compactCount(matched)} of ${units(all)}${share}`;
  if (view.filtered && view.pending) return "Filtered · Counting…";
  if (!view.filtered && Number.isFinite(all)) return `${units(all)}${share}`;
  return week && `${week} · last 7 days${share}`;
}

// The first sort's line: "Sorting the last 30 days · 23% · 8 of 50
// sessions". Before that it reads a sample to find the first topics, which
// has no share to show.
function backfillLine(config) {
  const words = unitWords(config);
  if (findingTopics(config))
    return `Reading a sample of your ${words.many} for topics first. This can take several minutes.`;
  const { done = 0, total } = config.backfill ?? {};
  if (!total) return "Sorting the last 30 days";
  // Rounded down, as the status and the progress bar round it, so the
  // three never disagree (4,300 of 18,700 is 22% everywhere).
  const pct = Math.floor((100 * Math.min(done, total)) / total);
  return `Sorting the last 30 days · ${pct}% · ${asNumber(done)} of ${asNumber(total)} ${words.many}`;
}

// The message when the first sort finishes. The status beside it counts the
// week the page reads, to the hour: a second count here, to the minute, would
// not agree with it. A sort that stopped at the most it reads says so:
// `config` is the last one read while it ran.
function finishedText(config) {
  const { capped, total } = config.backfill ?? {};
  if (!capped) return "Sorting finished. Topics now count the last 30 days.";
  return `Sorting finished with ${asNumber(total)} ${unitWords(config).many}, the most a first sort reads. Topics count part of the last 30 days, this week first.`;
}

// The one line of status on the toolbar: a coloured dot and the count
// ("● 184k sessions"). Sorting and paused keep a state word, since a viewer
// sees no other sign of them. The detail (how many of all sessions, when,
// coverage, Basic) sits in the tooltip.
// A grouping re-sorted as a whole while the project is live: its progress
// from the coverage read ({done, total, pct}), or null when none runs.
function resortProgress(config) {
  const sorting = config.coverage?.sorting;
  if (!sorting || !(Number(sorting.total) > 0)) return null;
  const pct = Number.isFinite(sorting.pct)
    ? sorting.pct
    : Number(sorting.done ?? 0) / Number(sorting.total);
  return Math.min(100, Math.floor(100 * Math.max(0, pct)));
}

function statusText(config, view) {
  const words = unitWords(config);
  const { done = 0, total: scheduled } = config.backfill ?? {};
  if (findingTopics(config)) return "Finding topics";
  if (config.status === "backfilling")
    return scheduled
      ? `Sorting ${Math.min(100, Math.floor((100 * done) / scheduled))}%`
      : `Sorting · ${asNumber(done)} ${words.many}`;
  const resort = resortProgress(config);
  const count = countText(config, view);
  // A grouping sorted again keeps its count (and "x of y" under filters)
  // beside how far the sort has got (map.js:2286-2300).
  if (resort != null)
    return count ? `Sorting ${resort}% · ${count}` : `Sorting ${resort}%`;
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
  const resorting = resortProgress(config) != null;
  const state =
    config.status === "paused_credits"
      ? "Paused · monthly credit limit"
      : config.status === "backfilling" || resorting
        ? "Sorting"
        : "Live";
  // Every one is counted only when the sorting reads every unit it found, how
  // many there are is known, and none is being sorted again.
  const everyOne =
    !resorting &&
    Number.isFinite(sorted) &&
    !(config.coverage_rate < 1) &&
    Number.isFinite(total) &&
    sorted >= total;
  const counted = !Number.isFinite(sorted)
    ? "Coverage pending."
    : everyOne
      ? `all ${asNumber(sorted)} ${words.many} this week, every one counted.`
      : `${asNumber(sorted)}${Number.isFinite(total) ? ` of ${asNumber(total)}` : ""} ${words.many} this week counted.`;
  // Only a model adds topics by itself (the nightly run).
  const nightly =
    config.reading_mode === "basic"
      ? "new topics are proposed once a night and wait for your review."
      : `at night topics are added while many ${words.many} are in none, and a single group that grows waits for your review.`;
  return [
    `${state}: ${counted} Counts update about every 10 minutes; ${nightly}`,
    scopeDetail(config, view),
    at ? `Last sorted ${formatWhen(at)}` : "No completed batch yet",
    config.coverage_rate < 1 &&
      `Topics reads ${formatPercent(config.coverage_rate)} of ${words.many}`,
    config.reading_mode === "basic" && "Basic: grouping without model calls",
  ]
    .filter(Boolean)
    .join(" · ");
}

function StatusItem({ config, view, compact = false }) {
  const backfill =
    config.status === "backfilling" || resortProgress(config) != null;
  const paused = config.status === "paused_credits";
  return (
    <Tooltip title={statusDetail(config, view)} describeChild arrow>
      <Stack
        direction="row"
        gap={0.75}
        alignItems="center"
        tabIndex={0}
        data-testid="topics-status"
        data-compact={compact ? "true" : undefined}
        sx={{ flexShrink: 0, mr: 0.5 }}
      >
        {backfill ? (
          <CircularProgress
            aria-hidden="true"
            size={10}
            thickness={6}
            color="info"
            sx={{ flexShrink: 0 }}
          />
        ) : (
          <Box
            aria-hidden="true"
            sx={{
              height: 7,
              width: 7,
              borderRadius: "50%",
              flexShrink: 0,
              bgcolor: paused ? "warning.main" : "success.main",
            }}
          />
        )}
        {/* Compact (while Find is open): the dot alone on screen; the
            words stay for screen readers and in the tooltip. */}
        <Typography
          variant="s1"
          color="text.secondary"
          role="status"
          sx={
            compact
              ? visuallyHidden
              : { whiteSpace: "nowrap", fontVariantNumeric: "tabular-nums" }
          }
        >
          {statusText(config, view)}
        </Typography>
      </Stack>
    </Tooltip>
  );
}
StatusItem.propTypes = {
  config: PropTypes.object.isRequired,
  compact: PropTypes.bool,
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
  // The server's ranking: its first card, or none when it has none.
  if (Array.isArray(ranked)) return ranked[0] ?? null;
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
  const { done = 0, total } = config.backfill ?? {};
  // No share to show while the first topics are looked for.
  const scheduled = findingTopics(config) ? null : total;
  return (
    <>
      {backfill && (
        <LinearProgress
          aria-label="Sorting progress"
          variant={scheduled ? "determinate" : "indeterminate"}
          value={
            scheduled
              ? Math.min(100, Math.floor((100 * done) / scheduled))
              : undefined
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
// there is nothing to export. There is no Refresh, as in the design: the
// counts are read again on their own (Auto refresh).
function liveMenuItems({
  config,
  canWrite,
  onReview,
  onEdit,
  onSettings,
  onAlerts,
  onExport,
  onCopyApi,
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
      id: "export",
      label: "Export CSV",
      icon: "solar:download-linear",
      detail: "This grouping, with the current measure",
      divider: true,
      disabled: !onExport,
      onClick: onExport,
    },
    // The same list as JSON from the API: a curl with your API keys.
    {
      id: "api",
      label: "Copy API call",
      icon: "solar:code-linear",
      detail: "Fetch these topics from your own code",
      disabled: !onCopyApi,
      onClick: onCopyApi,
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
  onExport: PropTypes.func,
  onCopyApi: PropTypes.func,
};

// While the first 30 days are sorted the page shows how far that is (the
// settings read polls), then the topics found and what they hold so far
// (`FirstSortTopics`). Everything else is read once the sort has ended.
export default function LiveDashboard(props) {
  const { config, canWrite, onSettings } = props;
  const [params, setParams] = useSearchParams();
  const cohort = params.get("cohort");
  const selection = useLiveCohort(props.projectId, cohort);
  // Said once, when the first sort finishes.
  // The settings as last read while the first sort ran; null once it ended.
  const sorting = useRef(null);
  useEffect(() => {
    if (sorting.current && config.status === "live")
      enqueueSnackbar(finishedText(sorting.current), { variant: "success" });
    sorting.current = config.status === "backfilling" ? config : null;
  }, [config]);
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
  // Group by stays reachable while the first sort runs, as in the design.
  // Basic reading tells nothing of feelings, so that grouping stays out.
  const firstLenses = liveLenses(config).filter(
    (l) => config.reading_mode !== "basic" || l.id !== "feel",
  );
  const firstLens = selected(firstLenses, params.get("lens"));
  const found = Boolean(firstLens) && hasFirstTopics(config, firstLens.id);
  // Another grouping has topics: this one found none in the sample.
  const none = !found && firstLenses.some((l) => hasFirstTopics(config, l.id));
  return (
    <Stack gap={2} sx={{ px: { xs: 1.5, sm: 3 }, pt: 2, pb: 4, minWidth: 0 }}>
      <Stack {...row}>
        {firstLens && (
          <Choice
            label="Group by"
            options={lensOptions(firstLenses, config)}
            value={firstLens.id}
            onSelect={(id) => {
              const next = new URLSearchParams(params);
              next.set("lens", id);
              setParams(next, { replace: true });
            }}
            caption={`Which way to group the ${unitWords(config).many}. Each one is a list of topics found by itself.`}
          />
        )}
        <StatusItem config={config} />
        <PageMenu config={config} canWrite={canWrite} onSettings={onSettings} />
      </Stack>
      <StatusNotices
        config={config}
        canWrite={canWrite}
        onSettings={onSettings}
      />
      {found ? (
        <>
          <Typography
            variant="s1"
            role="status"
            data-testid="backfill-progress"
            sx={{ fontWeight: 500, fontVariantNumeric: "tabular-nums" }}
          >
            {backfillLine(config)}
          </Typography>
          <FirstSortTopics
            key={firstLens.id}
            projectId={props.projectId}
            config={config}
            lens={firstLens}
          />
        </>
      ) : (
        <>
          <Stack alignItems="center" spacing={1} sx={{ py: 5 }} role="status">
            <Iconify icon="solar:widget-4-linear" width={25} />
            <Typography component="h2" sx={{ fontSize: 14, fontWeight: 600 }}>
              {none
                ? `No topics in ${firstLens?.name ?? "this grouping"} yet`
                : "Finding your first topics"}
            </Typography>
            <Typography
              variant="s1"
              color="text.secondary"
              sx={{ textAlign: "center" }}
            >
              Topics is on. Sorting the last 30 days; this page fills in as it
              goes.
            </Typography>
            <Typography
              variant="s1"
              data-testid="backfill-progress"
              sx={{ textAlign: "center" }}
            >
              {backfillLine(config)}
            </Typography>
            <Typography variant="s1" color="text.secondary">
              You can leave this page while sorting continues.
            </Typography>
          </Stack>
          {!none && <Box aria-hidden="true">{loading}</Box>}
        </>
      )}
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
  addGrouping = false,
  onAddGroupingClosed,
}) {
  const [params, setParams] = useSearchParams();
  const navigate = useNavigate();
  const why = useWhyInTopics();
  const canRun = useCanStartRuns();
  // A row's Explain in Reports while it collects the topic's sessions.
  const [reporting, setReporting] = useState(false);
  const [review, setReview] = useState(false);
  // Edit topics (the list in edit mode) and the topic list's history.
  const [editing, setEditing] = useState(false);
  const [history, setHistory] = useState(false);
  // The sort and view chosen before Edit topics, which reads the list in
  // your order, as bars.
  const sortBefore = useRef(null);
  const viewBefore = useRef(null);
  // The New grouping drawer.
  const [adding, setAdding] = useState(false);
  const [finding, setFinding] = useState(false);
  const [query, setQuery] = useState("");
  const [split, setSplit] = useState(null);
  // The Table's header sort, which its Sort button names.
  const [tableSort, setTableSort] = useState(null);
  // The attention card under the pointer: the list marks its topic's row.
  const [hovered, setHovered] = useState(null);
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
  // Every read ends on the hour, so different viewers reuse one copy while
  // a manual refresh stays immediate. Opening the page again soon keeps the
  // window it read last.
  const [stamp, setStamp] = useState(() => openingWindow(projectId));
  const stampRef = useRef(stamp);
  useEffect(() => {
    stampRef.current = stamp;
    rememberWindow(projectId, stamp);
  }, [projectId, stamp]);
  const client = useQueryClient();
  const section = useRef(null);
  const top = useRef(null);
  const interval = useTopicsRefetchInterval(projectId);
  const refreshEvery = interval;
  // Auto refresh: a new hour moves the window; within the hour the topics
  // and what changed are read again on the same window, which the server
  // answers from its copy until new sessions are sorted.
  useEffect(() => {
    if (!refreshEvery) return undefined;
    const timer = setInterval(() => {
      if (document.hidden) return;
      const next = currentWindow();
      if (next !== stampRef.current) {
        setStamp(next);
        return;
      }
      for (const kind of ["overview", "changes"])
        client.invalidateQueries({
          queryKey: [...topicsKeys.all, projectId, kind],
        });
    }, refreshEvery);
    return () => clearInterval(timer);
  }, [refreshEvery, client, projectId]);
  // The panel already waits for typing to settle and applies a picked value
  // at once, so the page reads its filters as they arrive (a second wait
  // here made a click take over half a second).
  const filtering = false;
  const basic = config.reading_mode === "basic";
  const lenses = liveLenses(config).filter((l) => !basic || l.id !== "feel");
  const lens = selected(lenses, params.get("lens"));
  const lensId = lens?.id;
  // Compare also offers the releases of the last 30 days ("Before v2.4"),
  // which the server measures every change against. They are read once
  // Compare is opened, or when the address already compares with one.
  const [comparing, setComparing] = useState(false);
  const compareParam = params.get("compare") ?? "";
  const byRelease = compareParam.startsWith("release:");
  // What moved's anchors offer the same choices, so its view reads them too.
  const releaseList = useWhyMarkers(projectId, {
    recent: true,
    enabled:
      why.on && (comparing || byRelease || params.get("view") === "moved"),
  });
  const releaseChoices = why.on
    ? recentMarkers(releaseList.data).map((marker) => ({
        id: `release:${marker.id}`,
        label: `Before ${marker.name}`,
        count: `Released ${utcDay(timeOf(marker.at))}`,
      }))
    : [];
  // A release in the address reads as that release while the list loads.
  if (
    byRelease &&
    releaseList.isPending &&
    !releaseChoices.some((choice) => choice.id === compareParam)
  )
    releaseChoices.push({ id: compareParam, label: "Before a release" });
  // Previous 7 and 30 days, the releases, then None.
  const compareChoices = [
    ...BASELINES.filter((b) => b.id !== "none"),
    ...releaseChoices,
    ...BASELINES.filter((b) => b.id === "none"),
  ];
  const compare = selected(compareChoices, params.get("compare"));
  // Your order (Edit topics' drag) is a sort too. With no sort asked for,
  // the server keeps a saved order (else most sessions first), and the Sort
  // button names the one it used, so a fresh load keeps your order.
  const sortParam = params.get("sort");
  const sort = sortParam
    ? selected([...LIVE_SORTS, POSITION_SORT], sortParam)
    : null;
  const options = [
    ...VIEWS.filter((v) => v.id !== "map" || fields(config)).map((v) =>
      basic && v.id === "bars" ? { ...v, label: "Session bars" } : v,
    ),
    ...DIAGNOSTICS.filter(
      (v) => !basic || !["evals", "silent", "fixfirst"].includes(v.id),
    ),
  ];
  // "cross" is the design's name for the requests × failures heatmap.
  const viewParam = params.get("view");
  const view = selected(
    options,
    viewParam === "cross" ? "matrix" : viewParam,
  ).id;
  const map = view === "map";
  // On the map, Group by also offers the map-only "What the AI did"; the
  // other views keep the grouping chosen before it.
  const mapDid = map && fields(config) && params.get("map") === "did";
  const [mapLead, setMapLead] = useState(null);
  const [mapEnd, setMapEnd] = useState(null);
  const mapSlots = mapLead && mapEnd ? { lead: mapLead, end: mapEnd } : null;
  // What the map counts ({all, matched}): the status reads them there, as
  // the map has no overview read of its own.
  const [mapCounts, setMapCounts] = useState(null);
  const volumeView = view === "time" || view === "matrix";
  // The map and the volume views draw two weeks at most.
  const {
    options: presets,
    chosen,
    shortened,
  } = periodChoices(params.get("days"), volumeView || map);
  // Dates of the address's own (a link's, or the way back from a topic read
  // on them) are read as they are, and shown as the range, as a topic's page
  // shows them.
  const dates = addressedPeriod(params, volumeView || map);
  const periods = dates ?? chosen;
  const periodsAvailable = dates ? [dates, ...presets] : presets;
  // A longer range this view shortened is said on the range, not dropped.
  const periodNote = dates ? dates.note : shortenedNote(shortened, chosen);
  const date = dates ? dates.window : reportWindow(periods.id, stamp);
  const periodLength = dates ? dates.days : periodDays(periods.id);
  const diagnostic = DIAGNOSTICS.some((entry) => entry.id === view);
  const grid = !map && !diagnostic;
  // Find's box is open (the Explore views have no Find).
  const searching = !diagnostic && (finding || Boolean(query));
  const choices = useLiveRead(
    "measures",
    { project_id: projectId, lens: lensId },
    // Every view but the map keeps the Measure control.
    Boolean(lensId) && !map,
  );
  const catalog = lensCatalog(choices.isError ? null : choices.data, lensId);
  const measures = measureChoices(catalog, null, basic);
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
    dates ? dates.window : periods.id,
    measure,
    compare.id,
    cohort ?? "",
  ]);
  // Over time keeps its own order: the biggest change first. It and the
  // Table's Trend draw each topic's measure a day, with the release the
  // topic is worse on, which only their reads ask for.
  const sortId = view === "time" ? "change" : sort?.id;
  const dailyMeasure = view === "time" || view === "table";
  const overviewParams = {
    ...scope,
    sort: sortId,
    with_why: Boolean(why.on),
    ...(dailyMeasure && { daily_measure: true }),
  };
  // View › Map reads the list too: its Explore tiles draw from it, as on
  // the hub (overview.js renderExploreTiles), not their bare icons.
  const overview = useLiveRead(
    "overview",
    overviewParams,
    enabled && (grid || map),
  );
  // Opening Measure starts the slower measures' reads (cost and latency are
  // read by themselves, not from the rates' counts), so a switch to one is
  // served from what was read while the menu was open.
  const warmMeasures = () => {
    if (!enabled || !grid) return;
    for (const id of SLOW_MEASURES)
      if (id !== measure && measures.some((m) => m.id === id))
        prefetchLiveRead(client, "overview", {
          ...overviewParams,
          measure: id,
        });
  };
  // The project's releases in the window, on the Over time chart; read
  // only while that view shows.
  const releases = useReleaseMarkers(
    projectId,
    { start: scope.start, end: scope.end },
    { enabled: why.on && view === "time" },
  );
  const source = useHeld(
    overview,
    JSON.stringify([sameScope, sortId, why.on ? 1 : 0, dailyMeasure]),
    () => cachedRead(client, "overview", overviewParams),
  );
  const showHero = view === "bars" && !split && !topicQuery(query) && !editing;
  // How users feel draws its own picture on the bars (overview.js:2085):
  // the requests (What users want), each split by feeling and measured by a
  // feeling's share, which the server reads per request with the average
  // across every session as the read's total.
  const feelPicture = lensId === "feel" && showHero && !basic;
  const feelShare = feelShareOf(params.get("measure"));
  const showMeasure =
    !map && !feelPicture && !NO_MEASURE_VIEWS.has(view) && measures.length > 0;
  const feelRead = useLiveRead(
    "overview",
    {
      ...scope,
      lens: "want",
      measure: feelShare.id,
      // Highest share first (lowest for Satisfied), unless the Sort asks
      // for most sessions or A to Z.
      sort: feelSortId(sort?.id),
    },
    enabled && feelPicture,
  );
  // Basic error counts already rank the attention cards from the overview,
  // so the change read stays off there; while the first 30 days are still
  // sorting there is nothing to compare yet (the read answers 409).
  const changesOff =
    (basic && measure === "error_share") || config.status === "backfilling";
  // Read beside the overview, not after it: the cards join its rows by id.
  const changes = useLiveRead(
    "changes",
    scope,
    enabled && showHero && !changesOff,
  );
  const heldChanges = useHeld(changes, sameScope, () =>
    cachedRead(client, "changes", scope),
  );
  // Once this grouping's list and cards have landed, the other built-in
  // groupings' first reads (their measures, list and cards) start in the
  // background, so switching Group by finds them read rather than paying a
  // cold read of several seconds (How users feel's cards on a large
  // project); the server keeps its copy for the next viewer too. Only the
  // landing's own scope (Past 7D against the previous 7 days, no filters),
  // once per scope: a refetch of this grouping (Refresh, auto refresh, a
  // sorting topic's poll) reads nothing ahead again, and a read already
  // held is not asked for again.
  const settled =
    Boolean(source) && !overview.isFetching && !changes.isFetching;
  const landingScope =
    periods.id === "7" &&
    compare.id === "prev7" &&
    filters.length === 0 &&
    !cohort &&
    !basic &&
    !map;
  const readAhead = useRef(null);
  useEffect(() => {
    if (!settled || !landingScope || readAhead.current === sameScope) return;
    readAhead.current = sameScope;
    const ahead = (kind, params) =>
      client.getQueryData(liveReadKey(kind, params)) !== undefined
        ? undefined
        : prefetchLiveRead(client, kind, params);
    lenses
      .filter((other) => other.id !== lensId && BUILT_IN.has(other.id))
      .forEach(async (other) => {
        const ask = { project_id: projectId, lens: other.id };
        await ahead("measures", ask);
        const read = client.getQueryData(liveReadKey("measures", ask));
        const otherScope = scopeParams({
          projectId,
          lens: other.id,
          range: date,
          measure: read?.default || defaultMeasureId(other.id),
          filters,
          compare: compare.id,
        });
        ahead("overview", {
          ...otherScope,
          sort: sort?.id,
          with_why: Boolean(why.on),
        });
        ahead("changes", otherScope);
      });
    // Once per scope this grouping settles on.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [settled, sameScope]);
  // What Simulate found when it tried each topic's fix: a card with a result
  // says it and offers the topic's fix plan. Without one (none run, or the
  // read failed) the cards stay as they are.
  const simulations = useLiveRead(
    "simulations",
    { project_id: projectId, lens: lensId },
    enabled && showHero && !basic,
  );
  const simulated = simulations.data?.results;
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
    // A grouping a person added is not on the map (the read answers 400).
    // View › Map reads it too, for its Map tile.
    enabled && fields(config) && !basic && MAPPED_LENSES.has(lensId),
  );
  const mapClusters =
    mapTile.data?.meta?.state === "ok" ? mapTile.data.clusters : null;
  const breakdown = split ? heldSplit ?? null : null;
  // No cards (null) when the read is off; undefined while it loads, or when
  // it failed with nothing read before (then the page says so).
  const cards = !showHero || changesOff ? null : heldChanges;
  const changesFailed = cards === undefined && changes.isError;
  const topics = useMemo(
    () =>
      liveRows(source, cards, breakdown, basic, periodLength, periods.label),
    [source, cards, breakdown, basic, periodLength, periods.label],
  );
  const shown = useMemo(() => findTopics(topics, query), [topics, query]);
  const columns = breakdown?.values?.map((item) => item.label || item.v) ?? [];
  const goalCards = useMemo(
    () => withSimulations(rankedHighlights(shown, cards, measure), simulated),
    [shown, cards, measure, simulated],
  );
  // Simulate fix only where an environment can replay the cases; else the
  // cards offer the topic's fix plan. Read only when a card offers it.
  const offersSimulate =
    canWrite &&
    Array.isArray(goalCards) &&
    goalCards.some((card) => card?.action?.id === "simulate_fix");
  const simulateReady = useSimulateReady(projectId, {
    enabled: offersSimulate,
  });
  // The lead card offers to explain its change only when it shows one: the
  // same lead and the same size of change that the card draws.
  const lead = showHero
    ? attentionLead(shown, goalCards, source?.measure)
    : null;
  const leadMoved =
    Boolean(lead) && shownChange(lead.measure, source?.measure?.unit);
  const reading = measures.find((m) => m.id === measure) ?? source?.measure;
  // The Compare choice names the window the server compared with ("Same day
  // last week" on a 24-hour period), not only the kind of compare.
  const comparedWith = compare.id !== "none" ? source?.compare?.label : null;
  const baselines = compareChoices.map((b) =>
    b.id === compare.id && comparedWith ? { ...b, label: comparedWith } : b,
  );
  // The sessions in none of the topics, as the list's last row; a search is
  // for topics, so it leaves them out. On Where AI falls short a split's own
  // row holds those with no problem too, and on How users feel those who
  // showed no feeling, so its values are not Other's.
  const other = topicQuery(query)
    ? null
    : otherRow(source, {
        split: ["short", "feel"].includes(lensId) ? null : breakdown,
        basic,
      });
  const noFeeling = topicQuery(query) ? null : noFeelingRow(source, lensId);
  // Topics in scope, none with a session: the page says so rather than
  // list every topic at 0, unless the sessions are all in no topic, had no
  // problem or showed no feeling. Filters that match no session say so too,
  // with or without topic rows.
  const uncounted =
    (source?.other?.sessions ?? 0) +
    (source?.no_problem?.sessions ?? 0) +
    (source?.no_feeling?.sessions ?? 0);
  const noSessions =
    (topics.length > 0 && !topics.some((t) => t.sessions > 0) && !uncounted) ||
    (filters.length > 0 && source?.totals?.matched_sessions === 0);
  const counted = unitWords(config);
  // The toolbar's menus in the page's words: what each grouping holds, the
  // views by their pictures and questions, the measures by group, and the
  // sorts named by the measure and the compare.
  const groupings = lensOptions(lenses, config);
  // The live Heatmap crosses requests with failures on the two built-in
  // groupings, as Results draws it.
  const views = viewMenu(
    options,
    counted,
    counted.many === "calls",
    ["want", "short"].includes(lensId) && crossesLenses(lenses, scope),
  );
  const measureEntries = measureMenu(catalog, basic);
  // With Your order (Edit topics' drag) last once any topic has a place.
  const sorts = sortChoices(
    liveSorts({
      measure: reading,
      compare: { id: compare.id, label: comparedWith ?? compare.label },
      words: counted,
      unresolved: source?.outcome_labels?.unresolved,
    }),
    topics,
    sort?.id,
  );
  const placed = topics.some((t) => Number.isFinite(t?.position));
  const sortUsed = sort ?? (placed ? POSITION_SORT : DEFAULT_SORT);
  // A Table header sort is the sort in use there, and the Sort button names
  // it ("Users, highest first"); a pick from the button replaces it.
  const tableSorted = view === "table" && Boolean(tableSort?.key);
  // How users feel's picture sorts by the chosen share, Most sessions or
  // A to Z only (overview.js:2091-2094): its menu offers those three.
  const feelSortList = feelPicture ? feelSorts(feelShare, counted.many) : null;
  const sortShown = feelSortList
    ? feelSortList.find((s) => s.id === feelSortId(sort?.id))
    : tableSorted
      ? { id: "table", label: tableSort.label }
      : sorts.find((s) => s.id === sortUsed.id) ?? sorts[0];
  // The Explore views a control leaves as they are, named in its menu as
  // the View menu names them ("Where call time goes" on a voice project).
  const viewTitles = new Map(views.map((v) => [v.id, v.label]));
  const untouched = (ids) =>
    `Does not change: ${DIAGNOSTICS.filter((d) => ids.includes(d.id))
      .map((d) => viewTitles.get(d.id) ?? d.title)
      .join(", ")}`;
  const measureCaption = [
    choices.data?.caption,
    untouched(["trends", "fixfirst", "silent", "evals", "spend"]),
  ].filter(Boolean);
  const splitCaption = [
    "Splits the outcome bars and Who is hit hardest by one property.",
    untouched(["moved", "trends", "fixfirst", "silent", "evals", "spend"]),
  ];
  // Previous 30 days holding data on fewer of its days (a project sorted for
  // a week) says so: its counts are set against those days.
  const heldDays = source?.compare?.days_with_data;
  const partialBaseline =
    compare.id !== "none" && Number.isFinite(heldDays)
      ? `Only ${heldDays} of the 30 days before have data, so counts are set against those ${heldDays} days.`
      : null;
  const compareCaption = [
    "The period every change is measured against.",
    partialBaseline,
    view !== "moved" &&
      untouched(["trends", "hurt", "fixfirst", "silent", "evals", "spend"]),
  ].filter(Boolean);
  const copyApi = async () => {
    const copied = await copyToClipboard(
      overviewCall(overviewParams, HOST_API || "", periods.id),
    );
    enqueueSnackbar(
      copied
        ? `Copied the API call for ${lens?.name ?? "these topics"}. Run it with an API key pair to get the same list as JSON.`
        : "Could not copy the API call.",
      { variant: copied ? "success" : "error" },
    );
  };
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
  // Add grouping's attribute picks take a few seconds to read: opening
  // Group by starts that read, so the drawer finds it under way or done.
  const warmPicks = () =>
    prefetchLiveRead(client, "suggestions", picksRead(projectId));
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
    setTableSort(null);
    change({ lens: id, measure: null, map: null });
  };
  // A view, with any other page params it sets (Fix first's Others row opens
  // the bars by most unresolved). Who is hit hardest keeps Split by.
  const chooseView = (id, more = {}) => {
    change({ view: id === "bars" ? null : id, ...more });
    if (id !== "hurt") setSplit(null);
    setQuery("");
    setFinding(false);
    setEditing(false);
    top.current?.scrollIntoView?.({ block: "start" });
  };
  // The map card's Open full view: the grouping its Map of draws, as Group by
  // opens it on the map (chooseGrouping), or the page's own.
  const openFullMap = (picked) => {
    if (!picked || picked === "did") {
      chooseView("map", { map: picked });
      return;
    }
    setTableSort(null);
    chooseView("map", { lens: picked, measure: null, map: null });
  };
  const crossScope = {
    project_id: projectId,
    start: scope.start,
    end: scope.end,
    filters: scope.filters,
  };
  const crossable = crossesLenses(lenses, scope);
  // Edit topics draws the list as bars, with no split, in your order (most
  // sessions first until someone sets one), so moving a topic never
  // re-reads the list under another sort.
  const startEditing = () => {
    sortBefore.current = params.get("sort");
    viewBefore.current = params.get("view");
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
          // Opens Settings at its Alerts section, as the design does.
          onSettings("alerts");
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
    // The view before editing comes back (edit mode drew bars), and the sort
    // too, unless a new order was saved.
    change({
      view: viewBefore.current,
      ...(summary.ordered ? {} : { sort: sortBefore.current }),
    });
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
  // A topic's page, or one of its conversations on it.
  const topicPath = (topic, example) =>
    liveTopicPath({ ...scope, basic, cohort }, topic, undefined, example);
  // With any filter on, dates included, the saved explanation (worked out
  // on every session) opens as the unfiltered one, as the design's "Why
  // (unfiltered)" does: the page says the filters are not applied there. A
  // topic with none saved starts a new one for the filtered sessions; the
  // lead card names its button by the same rule.
  const narrowed = filters.length > 0;
  // A new grouping's first sort ({done, total}), or none.
  const lensSorting = (config.lenses ?? []).find(
    (entry) => entry?.id === lensId,
  )?.sorting;
  // A grouping you added, still on its first sort, has too little sorted
  // for a topic page: opening one of its topics says so instead
  // (overview.js:1899-1903). The page opens once that sort has finished.
  const youngGrouping = Boolean(lens && !lens.builtin && lensSorting);
  const sayYoung = () =>
    enqueueSnackbar(
      `Topic pages for ${lens?.name} open once this grouping has a full week of data.`,
      { variant: "info" },
    );
  const open = (topic, action, example, more) => {
    // Only this grouping's own topics wait: Review's Open topic may name a
    // topic of another grouping, which opens as ever.
    if (youngGrouping && (topic?.lens || lensId) === lensId) {
      sayYoung();
      return;
    }
    if (
      action === "why" &&
      (opensSavedWhy(topic, narrowed) || opensUnfilteredWhy(topic, narrowed))
    ) {
      navigate(
        paths.dashboard.insightsHub.why(projectId, topic.why.explanation_id),
        {
          state: {
            from: "topics",
            subject: { topic: true, name: topic.name, lens: lensId },
            ...(narrowed
              ? { filters, filterWords: filters.map(describeFilter) }
              : {}),
          },
        },
      );
      return;
    }
    navigate(
      liveTopicPath({ ...scope, basic, cohort }, topic, action, example, more),
    );
  };
  // Explain in Reports from a row: the topic's newest sessions go straight
  // to a new report, as its page's New report sends them, without opening
  // the page first. Someone who may not start runs opens the page.
  const reportOn = async (topic) => {
    if (!canRun) {
      open(topic, "report");
      return;
    }
    if (reporting) return;
    setReporting(true);
    try {
      const selected = await fetchTopicUnits(projectId, topic.id, {
        start: scope.start,
        end: scope.end,
        ...(cohort ? { filters } : {}),
        limit: REPORT_HANDOVER,
      });
      if (!selected.unit_ids?.length) {
        enqueueSnackbar("No retained sessions to open.", { variant: "info" });
        return;
      }
      navigate(
        insightsReportLink(
          projectId,
          liveReportSeed({
            unit: config.unit,
            selected,
            topic,
            lens: lensId,
            lensName: lens?.name,
            back: { label: "Back to topic", href: topicPath(topic) },
          }),
          { target: "hub" },
        ),
      );
    } catch {
      enqueueSnackbar("Could not load the selected sessions.", {
        variant: "error",
      });
    } finally {
      setReporting(false);
    }
  };
  const whyOn =
    canWrite &&
    why.on &&
    !measure.startsWith("attr:") &&
    measure !== "thumbs_down_rate";
  const handoffs = {
    live: true,
    busy: reporting,
    whyOn,
    // With filters on, the way into why explains the filtered units.
    filtered: narrowed,
    explain: (topic) => open(topic, "why"),
    check: (topic) => open(topic, "fix"),
    // Explain in Reports: the topic's sessions go to a new report.
    report: reportOn,
    // Its sessions in Sessions (Trace for traces), filtered to the topic.
    listName: topicListName(config.unit),
    sessions: (topic) =>
      topicSessionsLink({
        projectId,
        unit: config.unit,
        lens: lensId,
        topicId: topic.id,
        name: topic.name,
        back: topicPath(topic),
        range: date,
      }),
    // Rename, merge or split…: the list in edit mode, as the design's row
    // menu turns Edit topics on.
    edit: canWrite && config.status === "live" ? editFromRow : undefined,
    hide: canWrite
      ? (topic) =>
          runTopicEdit({
            client,
            projectId,
            lens: lensId,
            body: { op: "hide", topic_ids: [topic.id] },
            // An added topic nothing was sorted into is removed (its menu
            // says Remove topic), as its page words it.
            message: isUnsorted(topic)
              ? `Removed "${topic.name}". Nothing was sorted into it.`
              : `Hid "${topic.name}". Its ${counted.many} still count under Other.`,
            // The row goes at once, and comes back at once on Undo.
            optimistic: hideInLists(client, projectId, topic.id),
          })
      : undefined,
  };
  const jump = () => {
    section.current?.scrollIntoView?.({ behavior: "smooth", block: "start" });
    section.current?.focus({ preventScroll: true });
  };
  const model = { ...source, splits: columns, source: "live", basic };
  const download = () => {
    // topics-<project>-<grouping>.csv: the hub frame has read the project.
    const project = client.getQueryData(projectDetailQueryKey(projectId));
    const fileName = topicsCsvName(
      project?.data?.result?.name,
      projectId,
      lensId,
      lens?.name,
    );
    saveCsv(liveCsv(model, shown, other, noFeeling), fileName);
    enqueueSnackbar(
      `Exported ${formatCount(shown.length)} topics to ${fileName} in your downloads.`,
      { variant: "success" },
    );
  };
  // Topics already read for this scope stay on screen through a newer
  // window's read and a failed refresh; the error page is for a scope with
  // nothing read yet. Wherever the kept read shows (its topics, none, or a
  // split it cannot draw), a failed refresh says so with a retry.
  const reread = () => overview.refetch();
  const stale = overview.isError && source && <StaleNote onRetry={reread} />;
  // The other views, under the topics and under the map (marked there).
  // While a new grouping is first sorted they wait, and say how far it is.
  // The same number as the line over the topics (`sortingPct`).
  const sortedPct =
    lensSorting && lensSorting.total
      ? sortingPct({ sorting: lensSorting })
      : null;
  // A click on a topic page's link in the list of a grouping still on its
  // first sort says so instead of opening it (see `youngGrouping`).
  const guardYoung = (event) => {
    if (!youngGrouping) return;
    // A topic page's link (a row, a segment, a menu's Open topic); the
    // links to Sessions and Trace still open.
    const href = event.target.closest?.("a[href]")?.getAttribute("href");
    if (!/^\/dashboard\/insights\/[^/]+\/topics\//.test(href ?? "")) return;
    event.preventDefault();
    event.stopPropagation();
    sayYoung();
  };
  const explore = (
    <Stack gap={1.5} ref={section} tabIndex={-1} sx={{ outline: 0 }}>
      <Typography variant="m3" component="h2" sx={{ fontWeight: 600 }}>
        Explore
      </Typography>
      {lensSorting ? (
        <Stack direction="row" alignItems="center" gap={1} role="status">
          <CircularProgress size={12} aria-hidden="true" />
          <Typography variant="s1" color="text.secondary">
            {`Explore views appear when this grouping finishes sorting${sortedPct == null ? "" : ` · ${sortedPct}%`}`}
          </Typography>
        </Stack>
      ) : (
        <LiveTiles
          options={options}
          topics={shown}
          onView={chooseView}
          measure={model.measure}
          mapClusters={mapClusters}
          selected={view}
          voice={counted.many === "calls"}
        />
      )}
      {/* The map's Explore card; on View › Map it leaves, as every full
          view does. */}
      {!lensSorting && !map && fields(config) && !basic && (
        <Suspense fallback={null}>
          <MapCard
            projectId={projectId}
            lens={lensId}
            end={new Date(tileEnd).toISOString()}
            filters={filters}
            query={query}
            otherDays={periods.id !== DEFAULT_PERIOD}
            canWrite={canWrite}
            onOpenFull={openFullMap}
            onOpenTopic={(t) => open(t)}
            onNavigate={navigate}
          />
        </Suspense>
      )}
    </Stack>
  );
  // Split view: every topic's values of the Split by property as dots, or
  // why there is nothing to split and the way on. Its topic links wait on
  // a new grouping's first sort, as the list's do.
  const splitView = breakdown && (
    <Box
      onClickCapture={guardYoung}
      data-testid="split-results"
      sx={{ display: "contents" }}
    >
      <LiveSplitView
        breakdown={breakdown}
        topics={shown}
        withOther={!topicQuery(query)}
        measure={model.measure}
        lens={lens}
        units={counted}
        topicPath={topicPath}
        filterCount={filters.length}
        keyFiltered={
          rowsWithoutSplitKey(rows, breakdown.property?.key).length <
          rows.length
        }
        onBack={() => setSplit(null)}
        onSplit={(item) => setSplit(splitFromKey(item))}
        onRemoveFilter={() =>
          setRows(rowsWithoutSplitKey(rows, breakdown.property?.key))
        }
      />
    </Box>
  );
  // A grouping still sorting (or whose sort failed) says so above the list,
  // with skeleton rows: it has no topics yet, rather than none this period.
  const lensWaits = !query && Boolean(lens?.sorting || lens?.failed);
  let body;
  if (!lens)
    body = <Alert severity="info">There are no active groupings.</Alert>;
  else if (filtering) body = loading;
  else if (editing && grid && source)
    body = (
      <>
        <EditTopics
          key={lensId}
          projectId={projectId}
          lens={lens}
          topics={shown}
          measure={model.measure}
          units={counted}
          labels={source.outcome_labels}
          basic={basic}
          // An order needs every topic: none while a search or filters
          // narrow the list.
          canReorder={!topicQuery(query) && !filters.length}
          onOrder={() => change({ sort: POSITION_SORT.id })}
          onDone={finishEditing}
          onOpenTopic={(id) => open({ id, lens: lensId })}
        />
        {/* Explore waits for the edit, and says so. */}
        <Stack gap={1}>
          <Typography variant="m3" component="h2" sx={{ fontWeight: 600 }}>
            Explore
          </Typography>
          <Typography variant="s1" color="text.secondary">
            Explore comes back when you finish editing.
          </Typography>
        </Stack>
      </>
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
            others={lens.name}
            slots={mapSlots}
            canWrite={canWrite}
            // "Group settings" opens the settings at Group by options.
            onSettings={canWrite ? () => onSettings("groupings") : undefined}
            onOpen={(t) => open(t)}
            onReview={(id) => setReview(id || true)}
            onExample={(t, id) => open(t, null, id)}
            onBack={() => chooseView("bars")}
            onNavigate={navigate}
            onLens={chooseGrouping}
            onWhy={whyOn ? (t) => open(t, "why") : undefined}
            // Compare set to a release: the map's rings are the week
            // before it. The map's own Compare offers the releases in its
            // days, as the hub's Compare is not on the map's toolbar.
            baseline={compare.id}
            onBaseline={(id) => change({ compare: id })}
            onCounts={setMapCounts}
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
        // An Explore view opens the topic with its Explore fold open; from
        // Evals vs users, at "Did your evals notice?". A row's own action
        // (Fix plan, a report with its question) goes as it is.
        onOpen={(t, action, example, more) =>
          open(
            t,
            action ?? (view === "evals" ? "evals" : "explore"),
            example,
            more,
          )
        }
        split={view === "hurt" ? split : null}
        onSplit={setSplit}
        compare={{
          options: baselines,
          value: compare.id,
          onPick: (id) => change({ compare: id }),
        }}
        onLens={chooseGrouping}
        canReport={Boolean(canWrite)}
        lensNames={Object.fromEntries(lenses.map((l) => [l.id, l.name]))}
        units={counted}
        // A row's own sessions in Sessions (Trace for traces), filtered to
        // its topic, and to a slice of it when one is given (how they
        // ended, what users did, one group). With the page's filters on,
        // the topic page keeps them, so the row opens that instead.
        sessionsOf={(item, slice) =>
          narrowed
            ? null
            : topicSessionsLink({
                projectId,
                unit: config.unit,
                lens: item.lens ?? lensId,
                topicId: item.topic_id,
                name: item.name,
                back: topicPath({ ...item, lens: item.lens ?? lensId }),
                slice,
                range: date,
              })
        }
      />
    );
  else if (!source && (overview.isError || !overview.isLoading))
    body = (
      <ErrorState
        title="Could not read live topics"
        detail={filterRefusal(overview.error)}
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
  else if (!shown.length && lensWaits) body = stale || null;
  else if (noSessions || !shown.length)
    body = (
      <>
        {stale}
        <Stack gap={1} alignItems="center" sx={{ py: 6 }}>
          <Typography variant="m3">
            {noSessions
              ? `No ${counted.many} in this period`
              : query
                ? `No topic name contains “${query.trim()}”`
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
              // Under filters the saved explanation still opens, unfiltered,
              // though the filtered numbers may not have moved.
              onWhy={
                whyOn && (leadMoved || opensUnfilteredWhy(lead, narrowed))
                  ? handoffs.explain
                  : undefined
              }
              onFix={canWrite ? (t) => open(t, "simulate") : undefined}
              // Close the loop shows only to people who can start its steps.
              onFixPlan={canWrite ? (t) => open(t, "fix") : undefined}
              simulateReady={simulateReady}
              onMore={jump}
              filtered={narrowed}
              elsewhere={uncounted > 0}
              onHover={setHovered}
            />
          ))}
        {filters.length > 0 && (
          <Typography variant="s1" color="text.secondary">
            Topic details keep these filters in this tab.
          </Typography>
        )}
        {breakdown ? (
          splitView
        ) : feelPicture ? (
          <LiveFeelView
            feelings={source?.feelings}
            feelTopics={topics}
            read={feelRead}
            share={feelShare}
            sort={feelSortId(sort?.id)}
            units={counted}
            matched={source?.totals?.matched_sessions}
            topicPath={topicPath}
          />
        ) : (
          <Box
            onClickCapture={guardYoung}
            data-testid="topics-results"
            sx={{ display: "contents" }}
          >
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
              highlight={hovered}
              other={other}
              otherNote={otherTip(lensId, counted.many)}
              noProblem={
                !query && lensId === "short" ? source?.no_problem : null
              }
              noFeeling={noFeeling}
              crossScope={crossable ? crossScope : null}
              projectId={projectId}
              tableSort={tableSort}
              onTableSort={setTableSort}
            />
          </Box>
        )}
        {topicQuery(query) && (
          <Typography
            variant="s1"
            color="text.secondary"
            data-testid="topics-found"
            sx={{ fontVariantNumeric: "tabular-nums" }}
          >
            {`${formatCount(shown.reduce((sum, t) => sum + (t.sessions || 0), 0))} ${counted.many} · “${query.trim()}”`}
          </Typography>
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
  // On the map the status counts the map's own week, as its read does
  // whatever the period ("Filtered · 758 of 55.3k sessions"): the map
  // always reads the 7 days before its end as this week.
  const statusView = {
    days: map ? "7" : periods.id,
    label: map ? "Past 7D" : periods.label,
    filtered: filters.length > 0,
    all: map ? mapCounts?.all : source?.totals?.sessions,
    matched: map ? mapCounts?.matched : source?.totals?.matched_sessions,
    note: (!map && source?.filters_note) || undefined,
    // The filtered read is on its way (it can take a while): the status
    // says the matches are being counted, not the unfiltered week.
    pending: !map && !source && !overview.isError,
  };
  // One toolbar row of selects, then a quiet row with the status, Sort and
  // Find. The ⋯ goes to the hub's tab row where there is one.
  return (
    <Stack
      ref={top}
      gap={2}
      sx={{
        px: { xs: 1.5, sm: 3 },
        pt: 2,
        pb: map ? 4 : FAB_CLEARANCE_PB,
        minWidth: 0,
      }}
    >
      <Stack gap={1}>
        <Stack {...row}>
          {lens && (
            <Choice
              label="Group by"
              // Each grouping in the page's words ("Sorting" while it is
              // first sorted, as the design names it), then Add grouping.
              options={[
                ...(map ? mapGroupings(groupings, config) : groupings),
                ...groupByOptions([], canAddGrouping),
              ]}
              value={mapDid ? "did" : lens.id}
              onSelect={chooseGrouping}
              onOpen={canAddGrouping ? warmPicks : undefined}
              caption={`Which way to group the ${counted.many}. Each one is a list of topics found by itself.`}
            />
          )}
          <Choice
            label="View"
            options={views}
            value={view}
            onSelect={chooseView}
            caption="Pictures of the same topics; each Explore view answers one question."
          />
          {map && <Box ref={setMapLead} sx={{ display: "contents" }} />}
          {/* How users feel's picture is measured by a feeling's share
              (overview.js:1187-1189), and its rows sort by it. */}
          {feelPicture && (
            <Choice
              label="Measure"
              value={feelShare.id}
              options={feelShareOptions(choices.data)}
              onSelect={(id) => change({ measure: id })}
              caption="A feeling's share of each request's sessions; the requests sort by it."
            />
          )}
          {/* Measure stays on the pictures, What moved and Who is hit
              hardest; the other Explore views hide it, as they count by
              their own numbers. On the pictures its menu's "Does not
              change" line names the views it leaves as they are. */}
          {showMeasure && (
            <Choice
              label="Measure"
              value={measure}
              options={measureEntries.length ? measureEntries : measures}
              onSelect={(id) => {
                // A Table header sort named the measure it sorted by.
                setTableSort(null);
                change({ measure: id });
              }}
              search="Search measures"
              caption={measureCaption}
              onOpen={warmMeasures}
            />
          )}
          {/* Split by on the pictures, where a split draws on the outcome
              bars, and on Who is hit hardest, which then checks only that
              attribute. The map leaves it out, as the design's map toolbar
              does (its Colour by splits the dots); a Split by set elsewhere
              still turns the map back into bars. The other Explore views
              don't read it. */}
          {(grid || view === "hurt") && (
            <Suspense fallback={null}>
              <LiveSplit
                scope={scope}
                caption={splitCaption}
                value={split}
                onSelect={(property) => {
                  setSplit(property);
                  if (property && view !== "bars" && view !== "hurt")
                    change({ view: null });
                }}
              />
            </Suspense>
          )}
          {/* Compare on the pictures and What moved, the one Explore view
              that reads it. */}
          {!map && !split && (!diagnostic || COMPARE_VIEWS.has(view)) && (
            <Choice
              label="Compare"
              options={baselines}
              value={compare.id}
              onSelect={(id) => change({ compare: id })}
              caption={compareCaption}
              title={partialBaseline ?? undefined}
              onOpen={() => setComparing(true)}
            />
          )}
          {map && (
            <>
              <Box sx={{ flex: 1 }} />
              <StatusItem config={config} view={statusView} />
              <Box ref={setMapEnd} sx={{ display: "contents" }} />
            </>
          )}
          {/* The row's end: the live status and its changes, Sort and Find,
              as the design's one toolbar row ends; they wrap as one group
              (the design's .ov-tb-end, which takes the status in before
              Sort so it never wraps onto its own row), never apart. */}
          {!map && (
            <Stack
              direction="row"
              alignItems="center"
              gap={1}
              data-testid="topics-toolbar-end"
              sx={{ ml: "auto", flexShrink: 0 }}
            >
              {/* While Find is open its box takes the room of the status's
                  words and the changes pill, so the group keeps its row
                  and the page below does not move. */}
              <StatusItem
                config={config}
                view={statusView}
                compact={searching}
              />
              {why.on && !searching && <ChangesPill projectId={projectId} />}
              {grid && (
                <SortButton
                  sort={sortShown}
                  options={feelSortList ?? sorts}
                  onSort={(id) => {
                    setTableSort(null);
                    change({ sort: id });
                  }}
                  locked={
                    view === "time"
                      ? {
                          label: "by change",
                          tip: "Sort: by change. Over time always puts the biggest change first",
                        }
                      : undefined
                  }
                />
              )}
              {!diagnostic && (
                <FindTopic
                  open={searching}
                  query={query}
                  onOpen={() => setFinding(true)}
                  onQuery={setQuery}
                  onClear={() => {
                    setFinding(false);
                    setQuery("");
                  }}
                />
              )}
            </Stack>
          )}
          <TopicsActionSlot name="scopeActions">
            <Choice
              label="Time range"
              icon="solar:calendar-linear"
              options={periodsAvailable}
              value={periods.id}
              onSelect={(days) => change({ days, start: null, end: null })}
              minWidth={HUB_DATE_PILL_WIDTH}
              title={periodNote ?? undefined}
              caption={periodNote ?? undefined}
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
        <Stack {...row} sx={{ "&:empty": { display: "none" } }}>
          <PageMenu
            config={config}
            canWrite={canWrite}
            onSettings={onSettings}
            onReview={() => setReview(true)}
            onEdit={lens && !editing ? startEditing : undefined}
            onAlerts={showAlerts}
            onExport={exportable ? download : undefined}
            onCopyApi={grid && lens && source ? copyApi : undefined}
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
        <LensSorting
          lens={lens}
          empty={Boolean(source) && !topics.length}
          onSettings={canWrite ? onSettings : undefined}
        />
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
          onOpenTopic={(id, topicLens) => {
            setReview(false);
            open({ id, lens: topicLens });
          }}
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
