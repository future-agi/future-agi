import React, { lazy, Suspense, useEffect, useState } from "react";
import PropTypes from "prop-types";
import {
  Link as RouterLink,
  useNavigate,
  useParams,
  useSearchParams,
} from "react-router-dom";
import {
  Alert,
  Box,
  Button,
  Skeleton,
  Stack,
  ToggleButton,
  ToggleButtonGroup,
  Tooltip,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import { useObserveProjectList } from "src/api/errorFeed/error-feed";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import Section from "src/components/section";
import { CAPABILITY, useFeatureDenied } from "src/hooks/useCapabilities";
import { isRunActive } from "src/sections/projects/Insights/insightsLenses";
import {
  formatCount,
  formatPercent,
} from "src/sections/projects/Insights/insightsFormat";
import { ToneChip } from "src/sections/projects/Insights/parts";
import { useTopicsExploreEnabled } from "../topicsExploreFlag";
import { useTopicsLiveEnabled } from "../topicsLiveFlag";
import OutcomeBar, { OutcomeLegend } from "./OutcomeBars";
import TopicRowMenu, { ROW_MENU_CLASS } from "./TopicRowMenu";
import { FindTopic, MoreMenu, SortButton } from "./TopicsToolbar";
import TopicTrend from "./TopicTrend";
import { hasTrend } from "./topicTrendModel";
import { reportTopicPath, useTopicHandoffs } from "./topicHandoffs";
import { useTopicSources, useTopicsOverview } from "./topicsApi";
import { saveCsv, topicsCsv, topicsCsvName } from "./topicsCsv";
import {
  TOPIC_LENSES,
  lensTopicCount,
  sampleText,
  topicLens,
} from "./topicsFromInsights";
import {
  DEFAULT_SORT,
  findTopics,
  sessionsOf,
  sortTopics,
  topicQuery,
  topicSort,
} from "./topicsSort";

const LiveBoundary = lazy(() => import("./live/LiveBoundary"));
const TopicsExplore = lazy(() => import("./TopicsExplore"));

// /dashboard/insights/:observeId/topics?lens=want|short|feel: a lens's
// topics from its newest Insights report, labelled as a sample on every
// state. With no ?lens it opens the first lens that has a finished report.
// ?sort= orders the rows, client-side. Find filters topics by name; its
// text is not in the URL. Every edit and Clear stores it in session
// storage, one key per project, so Back from a topic, or any later visit in
// the same tab, opens with the search as it was last left. Editing never
// changes the router location.
// Find belongs to one project. A link from when its text was kept as ?q=
// still opens with it, and drops ?q=.
// ?state=loading|error|empty previews those states, and ?state=running and
// ?state=failed a lens whose report is running or whose last one failed.

// The states live Topics previews itself (live/LiveBoundary.jsx).
const LIVE_PREVIEWS = ["loading", "error", "empty"];

// The report a ?state= preview shows the lens with.
const PREVIEW_RUNS = {
  running: { status: "running", sample_size: 1000 },
  failed: { status: "failed" },
};

// Topic, sessions, bar and share; then the resolution rate when the lens
// records outcomes, and the trend when the report has daily counts.
const columns = ({ measured, trended }) =>
  [
    "minmax(160px, 2fr)",
    "72px",
    "minmax(120px, 3fr)",
    "56px",
    measured && "64px",
    trended && "64px",
  ]
    .filter(Boolean)
    .join(" ");
const row = (layout) => ({
  display: "grid",
  gridTemplateColumns: columns(layout),
  alignItems: "center",
  columnGap: 2,
  py: 1,
});
// The width of a row's ⋯ menu, right of its link; the header keeps it free.
const MENU_WIDTH = "32px";
// A row's ⋯ shows while the row is hovered or holds keyboard focus.
const SHOW_MENU = `&:hover .${ROW_MENU_CLASS}, &:focus-within .${ROW_MENU_CLASS}`;
const NUMBER = { textAlign: "right", fontVariantNumeric: "tabular-nums" };
// The session storage key of a project's Find text. Storage can be missing
// or throw (blocked site data); Find then still works in the page, and the
// page opens with no search.
const findKey = (projectId) => `insights-topics-find:${projectId}`;
// The Find text stored for a project, or null.
const readFind = (projectId) => {
  try {
    return window.sessionStorage.getItem(findKey(projectId));
  } catch {
    return null;
  }
};
// Stores a project's Find text; an empty text removes it.
const writeFind = (projectId, text) => {
  try {
    if (text) window.sessionStorage.setItem(findKey(projectId), text);
    else window.sessionStorage.removeItem(findKey(projectId));
  } catch {
    // Not stored (storage full or blocked): the search stays in the page for
    // this visit only. An older stored text is removed, so the page never
    // opens with a search that was since changed.
    try {
      window.sessionStorage.removeItem(findKey(projectId));
    } catch {
      // Storage is unavailable; leave it as it is.
    }
  }
};
// "1 topic", "3 topics".
const counted = (n, word) => `${formatCount(n)} ${word}${n === 1 ? "" : "s"}`;

/** A topic's name, with a New chip when it is new since the last report. */
function TopicName({ topic }) {
  return (
    <Stack direction="row" spacing={1} alignItems="center" sx={{ minWidth: 0 }}>
      <Typography variant="m3" noWrap>
        {topic.name}
      </Typography>
      {topic.chips?.includes("new") && (
        <ToneChip
          label="New"
          title="New since the last report"
          sx={{ flexShrink: 0 }}
        />
      )}
    </Stack>
  );
}

TopicName.propTypes = { topic: PropTypes.object.isRequired };

const reportsPath = (projectId, query) =>
  `/dashboard/insights/${projectId}/reports?${new URLSearchParams(query)}`;

/** "From report · sample of N · as of <date>", linking to that report. */
export function SampleLabel({ projectId, sample }) {
  return (
    <Typography
      component={RouterLink}
      to={reportsPath(projectId, {
        report: sample.report_id,
        run: sample.run_id,
      })}
      variant="s1"
      color="primary"
      sx={{
        textDecoration: "none",
        whiteSpace: "nowrap",
        "&:hover": { textDecoration: "underline" },
      }}
    >
      {sampleText(sample)}
    </Typography>
  );
}

SampleLabel.propTypes = {
  projectId: PropTypes.string.isRequired,
  sample: PropTypes.object.isRequired,
};

// With no finished report there is no N or date yet; the label still says
// the tab shows a sampled report, never all sessions.
const noSampleText = (latestRun) =>
  isRunActive(latestRun?.status) && latestRun?.sample_size
    ? `From report · sample of ${formatCount(latestRun.sample_size)} · running`
    : "From report · no sample yet";

/** The sample label of a lens with no finished report. */
export function NoSampleLabel({ latestRun }) {
  return (
    <Typography
      variant="s1"
      color="text.secondary"
      sx={{ whiteSpace: "nowrap" }}
    >
      {noSampleText(latestRun)}
    </Typography>
  );
}

NoSampleLabel.propTypes = { latestRun: PropTypes.object };

const noTopicsTitle = (status) => {
  if (isRunActive(status)) return "Report running";
  if (status === "failed") return "Last report failed";
  // Cancelled, or any other end with no finished run.
  if (status) return "No finished report";
  return "No report yet";
};

function NoTopics({ projectId, lens, source }) {
  const status = source?.config.latest_run?.status;
  return (
    <EmptyState
      icon="solar:widget-4-linear"
      title={noTopicsTitle(status)}
      action={
        isRunActive(status) ? undefined : (
          <Button
            component={RouterLink}
            to={reportsPath(projectId, { new: 1, lens: lens.insightsLens })}
            variant="contained"
            color="primary"
            size="small"
          >
            Run report
          </Button>
        )
      }
    />
  );
}

NoTopics.propTypes = {
  projectId: PropTypes.string.isRequired,
  lens: PropTypes.object.isRequired,
  source: PropTypes.object,
};

/** A lens's name and topic count; its button's tooltip describes it. */
function LensLabel({ lens, count }) {
  return (
    <Stack component="span" direction="row" spacing={1}>
      <span>{lens.name}</span>
      {count != null && (
        <Box component="span" sx={{ color: "text.secondary", ...NUMBER }}>
          {formatCount(count)}
        </Box>
      )}
    </Stack>
  );
}

LensLabel.propTypes = {
  lens: PropTypes.object.isRequired,
  count: PropTypes.number,
};

function ProjectTopics({ observeId }) {
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const [finding, setFinding] = useState(false);
  // The Find text, kept across lens switches. A link that carries it as ?q=
  // opens with it; otherwise the page opens with the text stored for this
  // project, if any.
  const [q, setQuery] = useState(
    () => searchParams.get("q") ?? readFind(observeId) ?? "",
  );
  const linkedQuery = searchParams.get("q");
  // Stores the text, then shows it; the router location stays as it is.
  const changeFind = (text) => {
    writeFind(observeId, text);
    setQuery(text);
  };

  // The text then stays out of the URL: ?q= leaves it, in place of this
  // entry, keeping its lens and sort, so a later lens or sort change never
  // carries it on. A link followed while the page is open brings its text.
  useEffect(() => {
    if (linkedQuery === null) return;
    writeFind(observeId, linkedQuery);
    setQuery(linkedQuery);
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        next.delete("q");
        return next;
      },
      { replace: true },
    );
  }, [linkedQuery, observeId, setSearchParams]);

  const projects = useObserveProjectList();
  const explore = useTopicsExploreEnabled();
  const liveOn = useTopicsLiveEnabled();
  const preview = searchParams.get("state");
  const previewSource = PREVIEW_RUNS[preview]
    ? { config: { latest_run: PREVIEW_RUNS[preview] } }
    : null;
  const { sources } = useTopicSources(observeId);
  const lens =
    topicLens(searchParams.get("lens")) ??
    TOPIC_LENSES.find((l) => sources[l.id]?.run) ??
    TOPIC_LENSES[0];
  const query = useTopicsOverview(observeId, lens.id);
  const overview = preview ? null : query.overview;
  // A row's ⋯ hand-offs, over the run the overview shows.
  const handoffs = useTopicHandoffs({
    observeId,
    lens,
    run: preview ? null : query.run,
    from: "overview",
  });
  // Instant eval is Enterprise: Check every session is marked without it.
  const askDenied = useFeatureDenied(CAPABILITY.INSTANT_EVAL);
  const topics = overview?.topics ?? [];
  const max = Math.max(1, ...topics.map((t) => t.sessions));
  // A lens with no outcomes has no resolution rate to show.
  const measured = topics.some((t) => t.measure.value != null);
  const layout = { measured, trended: topics.some(hasTrend) };
  const topicPath = (topic) =>
    reportTopicPath(observeId, lens.id, topic.id, liveOn);
  const openTopic = (topic) => navigate(topicPath(topic));
  const loading = preview === "loading" || (!preview && query.isLoading);
  const failed = preview === "error" || (!preview && query.isError);
  // The report is on screen: not loading, not failed (a cached overview
  // stays in the query after a failed refresh), and found.
  const showing = !loading && !failed && Boolean(overview);

  // An outcome order on a lens with no outcomes falls back to the default.
  const chosenSort = topicSort(searchParams.get("sort"));
  const sort =
    chosenSort.needsOutcomes && !measured ? DEFAULT_SORT : chosenSort;
  const searching = Boolean(topicQuery(q));
  // The rows shown; the title, legend, bar scale and CSV keep every topic.
  const shown = sortTopics(findTopics(topics, q), sort.id);

  // Sets one URL param, keeping the others; an empty value removes it.
  const setParam = (key, value) =>
    setSearchParams((prev) => {
      const next = new URLSearchParams(prev);
      if (value) next.set(key, value);
      else next.delete(key);
      return next;
    });
  const setLens = (id) =>
    setSearchParams((prev) => {
      const next = new URLSearchParams(prev);
      // A lens switch leaves a state preview, as it always has.
      next.delete("state");
      next.set("lens", id);
      return next;
    });
  const setSort = (id) => setParam("sort", id === DEFAULT_SORT.id ? "" : id);
  // An emptied box stays open; only Escape or × closes it.
  const typeQuery = (value) => {
    setFinding(true);
    changeFind(value);
  };
  const clearSearch = () => {
    setFinding(false);
    changeFind("");
  };

  // The open lens counts the topics it shows, as its title does.
  const lensCount = (l) =>
    l.id === lens.id && overview
      ? topics.length
      : lensTopicCount(sources[l.id]);

  const exportCsv = () => {
    const project = projects.data?.find((p) => p.value === observeId)?.label;
    const fileName = topicsCsvName(project, observeId, lens.id);
    saveCsv(topicsCsv(overview, sortTopics(topics, sort.id)), fileName);
    enqueueSnackbar(
      `Exported ${counted(topics.length, "topic")} to ${fileName}`,
      { variant: "success" },
    );
  };

  if (
    explore &&
    showing &&
    topics.length &&
    query.run &&
    query.source?.config
  ) {
    return (
      <Suspense
        fallback={<Skeleton variant="rounded" height={280} sx={{ m: 3 }} />}
      >
        <TopicsExplore
          key={query.run.id}
          projectId={observeId}
          projectName={projects.data?.find((p) => p.value === observeId)?.label}
          config={query.source.config}
          run={query.run}
          overview={overview}
          lens={lens}
          lenses={TOPIC_LENSES.map((l) => ({
            ...l,
            label: l.name,
            count: lensCount(l),
          }))}
          setLens={setLens}
          sort={sort}
          setSort={setSort}
          find={{
            open: finding || Boolean(q),
            query: q,
            onOpen: () => setFinding(true),
            onQuery: typeQuery,
            onClear: clearSearch,
          }}
          topicPath={topicPath}
          onOpen={openTopic}
          handoffs={handoffs}
          askDenied={askDenied}
          sampleLabel={
            <SampleLabel projectId={observeId} sample={overview.sample} />
          }
        />
      </Suspense>
    );
  }

  let body;
  if (loading) {
    body = [0, 1, 2, 3].map((i) => (
      <Skeleton key={i} variant="rounded" height={32} sx={{ mb: 1 }} />
    ));
  } else if (failed) {
    body = <ErrorState title="Could not load topics" onRetry={query.refetch} />;
  } else if (!showing) {
    body = (
      <NoTopics
        projectId={observeId}
        lens={lens}
        source={preview ? previewSource : query.source}
      />
    );
  } else {
    body = (
      <Section
        variant="panel"
        title={`${lens.name} · ${counted(topics.length, "topic")}`}
        actions={<OutcomeLegend topics={topics} />}
      >
        {shown.length > 0 && (
          <Box
            sx={{
              ...row(layout),
              pr: MENU_WIDTH,
              color: "text.secondary",
              typography: "s1",
            }}
          >
            <span>Topic</span>
            <Box sx={NUMBER}>Sessions</Box>
            <span />
            <Box sx={NUMBER}>Share</Box>
            {measured && <Box sx={NUMBER}>Resolved</Box>}
            {layout.trended && <span>Trend</span>}
          </Box>
        )}
        {/* A row, or a segment of its bar, opens its topic page, which sends
            topics_topic_opened. Its ⋯ menu sits beside the link. */}
        {shown.map((topic) => (
          <Box
            key={topic.id}
            sx={{
              display: "flex",
              alignItems: "center",
              borderTop: "1px solid",
              borderColor: "divider",
              "&:hover": { bgcolor: "action.hover" },
              [SHOW_MENU]: { opacity: 1 },
            }}
          >
            <Box
              component={RouterLink}
              to={topicPath(topic)}
              sx={{
                ...row(layout),
                flex: 1,
                minWidth: 0,
                color: "text.primary",
                textDecoration: "none",
              }}
            >
              <TopicName topic={topic} />
              <Typography variant="m3" sx={NUMBER}>
                {formatCount(topic.sessions)}
              </Typography>
              <OutcomeBar topic={topic} max={max} onOpen={openTopic} />
              <Typography variant="m3" sx={NUMBER}>
                {formatPercent(topic.share)}
              </Typography>
              {measured && (
                <Typography variant="m3" sx={NUMBER}>
                  {formatPercent(topic.measure.value)}
                </Typography>
              )}
              {layout.trended && <TopicTrend sparkline={topic.sparkline} />}
            </Box>
            <Box sx={{ width: MENU_WIDTH, flexShrink: 0, textAlign: "right" }}>
              <TopicRowMenu
                topic={topic}
                busy={handoffs.busy}
                askDenied={askDenied}
                onOpen={openTopic}
                onExplain={handoffs.explain}
                onCheck={handoffs.check}
              />
            </Box>
          </Box>
        ))}
        {!topics.length && (
          <Typography variant="m3" color="text.secondary" sx={{ py: 1 }}>
            No topics in this report
          </Typography>
        )}
        {/* Always mounted, so screen readers hear each search's result. */}
        <Box role="status">
          {searching && topics.length > 0 && !shown.length && (
            <Stack
              direction="row"
              alignItems="center"
              spacing={1}
              sx={{ py: 1 }}
            >
              <Typography variant="m3" color="text.secondary">
                {`No topic name contains “${q.trim()}”`}
              </Typography>
              <Button size="small" variant="text" onClick={clearSearch}>
                Clear search
              </Button>
            </Stack>
          )}
          {searching && shown.length > 0 && (
            <Typography
              variant="s1"
              color="text.secondary"
              sx={{ pt: 1, borderTop: "1px solid", borderColor: "divider" }}
            >
              {`${counted(sessionsOf(shown), "session")} · “${q.trim()}”`}
            </Typography>
          )}
        </Box>
      </Section>
    );
  }

  let label;
  if (overview) {
    label = <SampleLabel projectId={observeId} sample={overview.sample} />;
  } else if (loading) {
    // Still a sample while the report loads, never all sessions.
    label = (
      <Typography
        variant="s1"
        color="text.secondary"
        sx={{ whiteSpace: "nowrap" }}
      >
        From report · loading sample
      </Typography>
    );
  } else {
    label = (
      <NoSampleLabel
        latestRun={
          preview
            ? previewSource?.config.latest_run ?? null
            : query.source?.config.latest_run
        }
      />
    );
  }

  return (
    <Box sx={{ px: 2, pb: 3 }}>
      <Stack
        direction="row"
        alignItems="center"
        flexWrap="wrap"
        columnGap={2}
        rowGap={1}
        sx={{ mb: 2 }}
      >
        <ToggleButtonGroup
          exclusive
          size="small"
          value={lens.id}
          aria-label="Lens"
          onChange={(_, id) => id && setLens(id)}
        >
          {TOPIC_LENSES.map((l) => (
            // On the button, so keyboard focus shows the description too.
            <Tooltip key={l.id} title={l.description} arrow describeChild>
              <ToggleButton value={l.id}>
                <LensLabel lens={l} count={lensCount(l)} />
              </ToggleButton>
            </Tooltip>
          ))}
        </ToggleButtonGroup>
        <Box sx={{ flex: 1 }} />
        {/* Only for a shown report with topics to sort, find or export. */}
        {showing && topics.length > 0 && (
          <Stack direction="row" alignItems="center" spacing={0.5}>
            <SortButton sort={sort} measured={measured} onSort={setSort} />
            <FindTopic
              open={finding || Boolean(q)}
              query={q}
              onOpen={() => setFinding(true)}
              onQuery={typeQuery}
              onClear={clearSearch}
            />
            <MoreMenu onExport={exportCsv} />
          </Stack>
        )}
        {label}
      </Stack>
      {handoffs.error && (
        <Alert severity="error" onClose={handoffs.reset} sx={{ mb: 2 }}>
          {handoffs.error}
        </Alert>
      )}
      {body}
    </Box>
  );
}

ProjectTopics.propTypes = { observeId: PropTypes.string.isRequired };

// One per project: the picker can open another project's tab in place, and
// that one opens with its own stored search, if any, never this one's.
export default function TopicsOverview() {
  const { observeId } = useParams();
  const live = useTopicsLiveEnabled();
  const [params, setParams] = useSearchParams();
  // A live selection has no equivalent in the sampled report. This also
  // applies while rollout flags change or the project is turned off.
  const fallback = params.has("cohort") ? (
    <Alert
      severity="warning"
      sx={{ m: 3 }}
      action={
        <Button
          color="inherit"
          onClick={() => setParams({}, { replace: true })}
        >
          Clear filters
        </Button>
      }
    >
      These live filters cannot be applied to a saved report.
    </Alert>
  ) : (
    <ProjectTopics key={observeId} observeId={observeId} />
  );
  // With live Topics on, ?state=loading|error|empty previews live Topics'
  // own states; ?state=running|failed preview a report lens, as before.
  const state = params.get("state");
  const livePreview = LIVE_PREVIEWS.includes(state) ? state : null;
  if (!live || (state && !livePreview)) return fallback;
  return (
    <Suspense
      fallback={<Skeleton variant="rounded" height={280} sx={{ m: 3 }} />}
    >
      <LiveBoundary projectId={observeId} key={observeId} preview={livePreview}>
        {fallback}
      </LiveBoundary>
    </Suspense>
  );
}
