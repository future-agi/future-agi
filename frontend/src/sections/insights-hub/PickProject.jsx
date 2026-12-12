import React, { useId } from "react";
import PropTypes from "prop-types";
import {
  Navigate,
  Link as RouterLink,
  useSearchParams,
} from "react-router-dom";
import { Box, Button, ButtonBase, Typography } from "@mui/material";
import { formatDistanceToNow } from "date-fns";
import { LoadingScreen } from "src/components/loading-screen";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import { useObserveProjectCatalog } from "src/api/errorFeed/error-feed";
import { useWorkspace } from "src/contexts/WorkspaceContext";
import { paths } from "src/routes/paths";
import { toValidDate } from "src/utils/format-time";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import VolumeBarChart from "src/sections/project/VolumeBarChart";
import HubFrame from "./HubFrame";
import { rememberProject } from "./hubContext";
import { HUB_TABS, hubPath, hubTabsFor } from "./insightsHubLinks";
import RecentQuestions from "./RecentQuestions.jsx";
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

function ProjectCard({ project, tab, workspaceId }) {
  const statsId = useId();
  const count = project.last_30_days_vol;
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
      <Typography
        variant="m3"
        component="span"
        noWrap
        title={project.name}
        sx={{ display: "block", fontWeight: 600 }}
      >
        {project.name}
      </Typography>
      <Box
        id={statsId}
        sx={{ display: "flex", flexDirection: "column", gap: 1 }}
      >
        <Box sx={{ display: "flex", alignItems: "flex-end", gap: 2 }}>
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
              Traces · 30 days
            </Typography>
          </Box>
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
  }).isRequired,
  tab: PropTypes.oneOf(Object.values(HUB_TABS)).isRequired,
  workspaceId: PropTypes.string,
};

function ProjectCards({ projects, tab }) {
  const { currentWorkspaceId } = useWorkspace();
  return (
    <Box sx={{ px: 2, py: 3 }}>
      <Typography
        variant="m1"
        component="h2"
        sx={{ fontWeight: 600, color: "text.primary", mb: 2 }}
      >
        Pick a project
      </Typography>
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
        {projects.map((project) => (
          <Box component="li" key={project.id} sx={{ display: "flex" }}>
            <ProjectCard
              project={project}
              tab={tab}
              workspaceId={currentWorkspaceId}
            />
          </Box>
        ))}
      </Box>
      {tab === HUB_TABS.ASK && <RecentQuestions />}
    </Box>
  );
}

ProjectCards.propTypes = {
  projects: PropTypes.arrayOf(PropTypes.object).isRequired,
  tab: PropTypes.oneOf(Object.values(HUB_TABS)).isRequired,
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
  return { state, projects };
}

function Content({ state, projects, tab }) {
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
  return <ProjectCards projects={projects.data} tab={tab} />;
}

Content.propTypes = {
  state: PropTypes.oneOf(["loading", "error", "empty", "pick"]).isRequired,
  projects: PropTypes.shape({
    data: PropTypes.arrayOf(PropTypes.object),
    refetch: PropTypes.func,
  }).isRequired,
  tab: PropTypes.oneOf(Object.values(HUB_TABS)).isRequired,
};

function PickFrame({ tab, topics }) {
  const { state, projects } = usePickState();
  // A first visit shows the strip once the projects have loaded and offer a
  // choice, its links waiting for one; opening a project retires it. Not
  // while loading, nor on an error or with no projects.
  return (
    <HubFrame
      projectId={null}
      activeTab={tab}
      tabs={hubTabsFor(null, topics)}
      firstVisitStrip={state === "pick"}
    >
      <Content state={state} projects={projects} tab={tab} />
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
