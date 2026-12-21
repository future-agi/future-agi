import React, { useId, useMemo, useState } from "react";
import PropTypes from "prop-types";
import {
  Navigate,
  Link as RouterLink,
  useSearchParams,
} from "react-router-dom";
import { Box, Button, ButtonBase, Skeleton, Typography } from "@mui/material";
import { formatDistanceToNow } from "date-fns";
import { LoadingScreen } from "src/components/loading-screen";
import ContentSkeleton from "src/components/content-skeleton";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import { useObserveProjectCatalog } from "src/api/errorFeed/error-feed";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { paths } from "src/routes/paths";
import { toValidDate } from "src/utils/format-time";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import VolumeBarChart from "src/sections/project/VolumeBarChart";
import HubFrame from "./HubFrame";
import { rememberProject } from "./hubContext";
import {
  HUB_TABS,
  hubPath,
  hubTabsFor,
  projectKindLabel,
} from "./insightsHubLinks";
import { CAPABILITY, useFeatureAllowed } from "src/hooks/useCapabilities";
import { headlineWindow, useOrgHeadlines } from "./orgHeadlines";
import OrgOverview from "./OrgOverview";
import { orgPage } from "./orgOverviewModel";
import OrgScope from "./OrgScope";
import { useOrgOverview } from "src/sections/topics/explore/live/customize/customizeApi";
import { buildApiFilterFromPanelRow } from "src/api/contracts/filter-contract";
import { ScopeChips } from "src/sections/topics/explore/TopicsScope";
import RecentQuestions from "./RecentQuestions.jsx";
import { pickOrder, pickTip } from "./pickCards";
import { useRecentQuestions } from "./recentQuestions";
import { useTopicsTabFlag } from "src/sections/topics/topicsTabFlag";

// /dashboard/insights/{topics,ask,reports}: a tab with no project yet. Each
// project is a card that opens this tab for it; the header's picker does too.
// Ask also lists the latest questions asked across the projects.
//
// ?state=loading|error|empty previews those states.
const PREVIEW_STATES = ["loading", "error", "empty"];

// No count means the server could not read activity, never zero traces.
const NO_COUNT = "—";

const NUMBER = { fontVariantNumeric: "tabular-nums" };

const HOUR_MS = 60 * 60 * 1000;

// last_active is the start of the hour its latest trace fell in, so a time
// in the current hour means "this hour", not "about an hour ago".
function lastActiveText(project) {
  const parsed = toValidDate(project.last_active);
  if (parsed) {
    const hour = Math.floor(parsed.getTime() / HOUR_MS);
    if (hour === Math.floor(Date.now() / HOUR_MS)) {
      return "Active within the last hour";
    }
    return `Active ${formatDistanceToNow(parsed, { addSuffix: true })}`;
  }
  return project.last_30_days_vol === null ? NO_COUNT : "No recent traces";
}

// A number's place while the headline read is still out, so the card does
// not swap one count for another once it lands.
function NumberSkeleton() {
  return (
    <Box sx={{ flexShrink: 0 }} data-testid="pick-number-loading">
      <Skeleton variant="text" width={64} sx={{ typography: "l3" }} />
      <Skeleton variant="text" width={96} sx={{ typography: "s1" }} />
    </Box>
  );
}

function ProjectCard({ project, tab, workspaceId, headline, measuring }) {
  const statsId = useId();
  // What Topics counted this week in the project's own unit, as its Topics
  // tab says it; else, without live Topics, the traces of the past 30 days.
  const total = headline?.total ?? null;
  const count = total ? total.count : project.last_30_days_vol;
  const countLabel = total ? total.label : "Traces · 30 days";
  // The project's kind where the list says it (Chat, Agent or Voice), as the
  // picker shows it.
  const kind = projectKindLabel(project.kind, project.source);
  return (
    <ButtonBase
      component={RouterLink}
      to={hubPath(project.id, tab)}
      aria-label={project.name}
      aria-describedby={statsId}
      // The link opens the tab; remembering the project lets the nav item
      // reopen it, as opening it from the picker does.
      onClick={() => rememberProject(workspaceId, project.id)}
      sx={{
        width: "100%",
        display: "flex",
        flexDirection: "column",
        alignItems: "stretch",
        gap: 1.5,
        p: 2,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        textAlign: "left",
        color: "text.primary",
        textDecoration: "none",
        "&:hover": { bgcolor: "action.hover" },
        "&.Mui-focusVisible": {
          outline: (t) => `2px solid ${t.palette.border.focus}`,
          outlineOffset: -2,
        },
      }}
    >
      <Box sx={{ display: "flex", alignItems: "baseline", gap: 1 }}>
        <Typography
          variant="m3"
          component="span"
          noWrap
          title={project.name}
          sx={{ display: "block", flex: 1, minWidth: 0, fontWeight: 600 }}
        >
          {project.name}
        </Typography>
        {/* Not part of the card's name, which is the project's alone. */}
        {kind && (
          <Typography
            variant="s3"
            component="span"
            aria-hidden="true"
            sx={{ flexShrink: 0, color: "text.tertiary" }}
          >
            {kind}
          </Typography>
        )}
      </Box>
      <Box
        id={statsId}
        sx={{ display: "flex", flexDirection: "column", gap: 1 }}
      >
        <Box sx={{ display: "flex", alignItems: "flex-end", gap: 2 }}>
          {measuring ? (
            <>
              <NumberSkeleton />
              <NumberSkeleton />
            </>
          ) : (
            <Box sx={{ flexShrink: 0 }}>
              <Typography
                variant="l3"
                component="span"
                sx={{ display: "block", fontWeight: 600, ...NUMBER }}
              >
                {Number.isFinite(count) ? formatCount(count) : NO_COUNT}
              </Typography>
              <Typography
                variant="s1"
                component="span"
                sx={{ display: "block", color: "text.secondary" }}
              >
                {countLabel}
              </Typography>
            </Box>
          )}
          {/* The project's headline measure, as Topics measured it. */}
          {!measuring && headline && (
            <Box sx={{ flexShrink: 0 }}>
              <Typography
                variant="l3"
                component="span"
                sx={{ display: "block", fontWeight: 600, ...NUMBER }}
              >
                {headline.text}
              </Typography>
              <Typography
                variant="s1"
                component="span"
                sx={{ display: "block", color: "text.secondary" }}
              >
                {headline.label}
              </Typography>
            </Box>
          )}
          <Box aria-hidden sx={{ flex: 1, minWidth: 0 }}>
            {project.daily_volume && (
              <VolumeBarChart dailyVolume={project.daily_volume} height={24} />
            )}
          </Box>
        </Box>
        <Typography
          variant="s3"
          component="span"
          sx={{ color: "text.tertiary" }}
        >
          {lastActiveText(project)}
        </Typography>
      </Box>
    </ButtonBase>
  );
}

ProjectCard.propTypes = {
  project: PropTypes.shape({
    id: PropTypes.string.isRequired,
    name: PropTypes.string.isRequired,
    last_30_days_vol: PropTypes.number,
    daily_volume: PropTypes.arrayOf(PropTypes.number),
    last_active: PropTypes.string,
    source: PropTypes.string,
    kind: PropTypes.oneOf(["chat", "agent", "voice"]),
  }).isRequired,
  tab: PropTypes.oneOf(Object.values(HUB_TABS)).isRequired,
  workspaceId: PropTypes.string,
  // {label, text, total}: "Resolution rate", "71%", and what Topics counted
  // this week ({count, label}) or null.
  headline: PropTypes.shape({
    label: PropTypes.string.isRequired,
    text: PropTypes.string.isRequired,
    total: PropTypes.shape({
      count: PropTypes.number.isRequired,
      label: PropTypes.string.isRequired,
    }),
  }),
  // The headline read is still out: the numbers wait for it.
  measuring: PropTypes.bool,
};

// What the ⓘ beside the heading says. All projects in the hub's project menu
// opens this page, so on Topics it says that too.
const PICK_TIP = {
  [HUB_TABS.TOPICS]:
    "Topics reads one project at a time. All projects opens this page, where you pick one.",
  [HUB_TABS.ASK]: "Ask reads one project at a time",
  [HUB_TABS.REPORTS]: "Reports reads one project at a time",
};

// Three cards across, centred on a wide screen; on a narrower one the block
// starts where the hub's title and tabs do.
const PICK_MAX_WIDTH = 912;

function ProjectCards({ projects, tab, headlines, measuring = false }) {
  const { currentWorkspaceId } = useWorkspace();
  return (
    <Box sx={{ px: { xs: 1.5, sm: 3 }, py: 3 }}>
      <Box sx={{ maxWidth: PICK_MAX_WIDTH, mx: "auto" }}>
        <Box sx={{ display: "flex", alignItems: "center", gap: 0.75, mb: 2 }}>
          <Typography
            variant="m1"
            component="h2"
            sx={{ fontWeight: 600, color: "text.primary" }}
          >
            Pick a project
          </Typography>
          <CustomTooltip
            show
            describeChild
            title={PICK_TIP[tab]}
            placement="bottom"
            arrow
            size="small"
            type="black"
          >
            <Box
              component="span"
              role="img"
              aria-label="About picking a project"
              tabIndex={0}
              sx={{
                display: "inline-flex",
                color: "text.disabled",
                borderRadius: "50%",
                "&:focus-visible": {
                  outline: "2px solid",
                  outlineColor: "border.focus",
                },
              }}
            >
              <Iconify icon="solar:info-circle-linear" width={14} />
            </Box>
          </CustomTooltip>
        </Box>
        <Box
          component="ul"
          aria-label="Projects"
          sx={{
            listStyle: "none",
            m: 0,
            p: 0,
            display: "grid",
            gridTemplateColumns: "repeat(auto-fill, minmax(240px, 1fr))",
            gap: 2,
          }}
        >
          {pickOrder(projects, headlines).map((project) => (
            <CustomTooltip
              key={project.id}
              show
              describeChild
              title={pickTip(project, tab)}
              placement="top"
              arrow
              size="small"
              type="black"
            >
              <Box component="li" sx={{ display: "flex" }}>
                <ProjectCard
                  project={project}
                  tab={tab}
                  workspaceId={currentWorkspaceId}
                  headline={headlines?.get(String(project.id))}
                  measuring={measuring}
                />
              </Box>
            </CustomTooltip>
          ))}
        </Box>
        {tab === HUB_TABS.ASK && <RecentQuestions />}
      </Box>
    </Box>
  );
}

ProjectCards.propTypes = {
  projects: PropTypes.arrayOf(PropTypes.object).isRequired,
  tab: PropTypes.oneOf(Object.values(HUB_TABS)).isRequired,
  headlines: PropTypes.instanceOf(Map),
  measuring: PropTypes.bool,
};

// Which page this is: loading, error, empty, or "pick" once projects load.
function usePickState() {
  const [searchParams] = useSearchParams();
  const preview = PREVIEW_STATES.includes(searchParams.get("state"))
    ? searchParams.get("state")
    : null;
  const projects = useObserveProjectCatalog();

  let state = "pick";
  if (preview === "loading" || (!preview && projects.isLoading)) {
    state = "loading";
  } else if (preview === "error" || (!preview && projects.isError)) {
    state = "error";
  } else if (preview === "empty" || !projects.data?.length) {
    state = "empty";
  }
  return { state, projects, preview };
}

function Content({ state, projects, tab, headlines, measuring }) {
  if (state === "loading") {
    return (
      <LoadingScreen
        variant="orbit"
        sx={{ minHeight: "60vh", backgroundColor: "background.paper" }}
      />
    );
  }
  if (state === "error") {
    return (
      <ErrorState
        title="Could not load projects"
        onRetry={() => projects.refetch()}
      />
    );
  }
  if (state === "empty") {
    return (
      <EmptyState
        icon="solar:widget-linear"
        title="No projects yet"
        description="Send traces to an Observe project first."
        action={
          <Button
            component={RouterLink}
            to={paths.dashboard.observe}
            variant="contained"
            color="primary"
            size="small"
          >
            Go to Observe
          </Button>
        }
      />
    );
  }
  return (
    <ProjectCards
      projects={projects.data}
      tab={tab}
      headlines={headlines}
      measuring={measuring}
    />
  );
}

Content.propTypes = {
  state: PropTypes.oneOf(["loading", "error", "empty", "pick"]).isRequired,
  projects: PropTypes.shape({
    data: PropTypes.arrayOf(PropTypes.object),
    refetch: PropTypes.func,
  }).isRequired,
  tab: PropTypes.oneOf(Object.values(HUB_TABS)).isRequired,
  headlines: PropTypes.instanceOf(Map),
  measuring: PropTypes.bool,
};

// The Filter panel's count over every project: what the filters keep of the
// week's sessions, runs and calls, once the counts (or the full read) are in.
function orgMatchCount(filters, org, page) {
  if (!filters.length || org.isError) return null;
  if (page.counting || (!page.partial && org.isFetching)) {
    return { pending: true };
  }
  const total = page.data?.total;
  return {
    matched: total?.matched_sessions,
    total: total?.sessions,
    many: "sessions",
  };
}

// Ask's Recent questions, read beside the project list rather than after
// it: the card under the project cards finds the read already under way.
// Only once Instant eval is known to be on, as the card itself reads it.
function RecentQuestionsEarly() {
  const { allowed } = useFeatureAllowed(CAPABILITY.INSTANT_EVAL);
  useRecentQuestions({ enabled: Boolean(allowed) });
  return null;
}

function PickFrame({ tab, topics }) {
  const { state, projects, preview } = usePickState();
  // Each card's headline measure is Topics', so it needs Topics on, and it is
  // Insights data: read it only once the organization is known to have
  // Insights, never before that check (nor without the licence).
  const insights = useFeatureAllowed(CAPABILITY.INSIGHTS);
  const insightsOn = insights.allowed && !insights.isLoading;
  const headlines = useOrgHeadlines(topics && state === "pick" && insightsOn);
  // Topics on All projects is the cross-project overview once any project
  // has Topics on; until then (or while it loads) the pick cards show. It is
  // Insights data too, read only once Insights is known to be on.
  const range = headlineWindow();
  // All projects' filters (System fields only), kept while the page is open.
  const [rows, setRows] = useState([]);
  const [filterAnchor, setFilterAnchor] = useState(null);
  const filters = useMemo(() => rows.map(buildApiFilterFromPanelRow), [rows]);
  // Only Topics reads All projects: Ask and Reports ask for a project, even
  // with the overview already read (and cached) from the Topics tab. A
  // ?state= preview shows that state on Topics too, in place of the
  // overview.
  const onTopics = topics && tab === HUB_TABS.TOPICS && !preview;
  const org = useOrgOverview(range, onTopics && insightsOn, undefined, filters);
  // Under filters the counts are asked for beside the full read: each
  // project's numbers paint as soon as they are in, its topics after. A
  // full read already in (filters applied again) needs no counts.
  const fullIn = Boolean(org.data) && !org.isPlaceholderData;
  const counts = useOrgOverview(
    range,
    onTopics && insightsOn && filters.length > 0 && !fullIn,
    undefined,
    filters,
    "counts",
  );
  const page = orgPage(filters.length > 0, org, counts);
  const overview = onTopics && page.data?.projects?.some((p) => p.topics_live);
  // While the overview loads the page shows its outline, not the pick cards
  // it would then swap out.
  const kinds = new Map(
    (projects.data ?? []).map((project) => [String(project.id), project.kind]),
  );
  // A filtered read that failed keeps the filters in reach, to change or
  // clear them, rather than falling back to the pick cards.
  const filteredFailed = onTopics && filters.length > 0 && org.isError;
  const chips = (
    <ScopeChips
      rows={rows}
      filters={filters}
      onApply={setRows}
      onAnchor={setFilterAnchor}
    />
  );
  let body = null;
  if (overview || filteredFailed)
    body = (
      <>
        <OrgScope
          range={range}
          rows={rows}
          onApply={setRows}
          matchCount={orgMatchCount(filters, org, page)}
          anchor={filterAnchor}
          onAnchor={setFilterAnchor}
        />
        {filteredFailed ? (
          <Box sx={{ px: { xs: 1.5, sm: 3 }, py: 2.5 }}>
            {chips}
            <ErrorState
              title="Could not filter All projects"
              detail="Retry, or change or clear the filters above."
              onRetry={() => org.refetch()}
            />
          </Box>
        ) : (
          <OrgOverview
            data={page.data}
            range={range}
            kinds={kinds}
            filtered={filters.length > 0}
            counting={page.counting}
            partial={page.partial}
            filters={filters}
            chips={chips}
          />
        )}
      </>
    );
  else if (onTopics && org.isLoading)
    body = <ContentSkeleton variant="page" label="Loading All projects" />;
  // The first-visit strip shows on whichever hub screen comes first, as the
  // design's does, All projects and the pick page included (each column
  // opens its tab: the overview or a pick page). Only once that screen's
  // content shows: a loading, failed or empty page would use up its one
  // showing.
  const contentShows = body
    ? Boolean(overview) && !filteredFailed
    : state === "pick" && !preview;
  return (
    <HubFrame
      projectId={null}
      activeTab={tab}
      tabs={hubTabsFor(null, topics)}
      firstVisitStrip={contentShows}
    >
      {tab === HUB_TABS.ASK && <RecentQuestionsEarly />}
      {body || (
        <Content
          state={state}
          projects={projects}
          tab={tab}
          headlines={headlines.data}
          // While the week's read is out the cards hold their numbers' place
          // (a 30-day trace count shown first would be swapped for Topics'
          // count once it lands).
          measuring={Boolean(headlines.isLoading)}
        />
      )}
    </HubFrame>
  );
}

PickFrame.propTypes = {
  tab: PropTypes.oneOf(Object.values(HUB_TABS)).isRequired,
  topics: PropTypes.bool.isRequired,
};

export default function PickProject({ tab }) {
  const { enabled: topics, ready } = useTopicsTabFlag();
  if (tab === HUB_TABS.TOPICS && !ready) return <LoadingScreen />;
  // With Topics off, its pick page is the hub's landing.
  if (tab === HUB_TABS.TOPICS && !topics) {
    return <Navigate to={paths.dashboard.insightsHub.root} replace />;
  }
  return <PickFrame tab={tab} topics={topics} />;
}

PickProject.propTypes = {
  tab: PropTypes.oneOf(Object.values(HUB_TABS)).isRequired,
};
