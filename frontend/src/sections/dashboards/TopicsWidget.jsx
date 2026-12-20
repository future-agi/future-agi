import React from "react";
import PropTypes from "prop-types";
import { useNavigate } from "react-router-dom";
import {
  Box,
  Button,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";
import ContentSkeleton from "src/components/content-skeleton";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import { headlineWindow } from "src/sections/insights-hub/orgHeadlines";
import { HUB_TABS, hubPath } from "src/sections/insights-hub/insightsHubLinks";
import {
  changeText,
  measureText,
  pointsText,
} from "src/sections/insights-hub/orgOverviewModel";
import { useOrgOverview } from "src/sections/topics/explore/live/customize/customizeApi";
import { useLiveRead } from "src/sections/topics/explore/live/liveApi";
import MapTilePreview from "src/sections/topics/explore/live/MapTilePreview";

// A Topics view on a dashboard (query_config.source "topics", added with
// "+ Add to dashboard"): drawn with the Topics read itself over the last 7
// days to the hour, so it shows what the Insights page shows. All projects
// is its projects table; a project's view is its title and answer.

const ROW = { cursor: "pointer" };
// The map's widget reads its 14 days in a few dots: only its answer shows.
const DAY = 86400000;
const MAP_DAYS = 14;
const MAP_POINTS = 100;
// The small map's height: its 100 dots, under the answer.
const MAP_HEIGHT = 160;

// A number with its change beside it, muted ("183.1k +7%").
function Figure({ value, change }) {
  return (
    <Stack direction="row" alignItems="baseline" gap={0.75}>
      <Typography variant="s1">{value}</Typography>
      {change && (
        <Typography variant="s3" color="text.secondary">
          {change}
        </Typography>
      )}
    </Stack>
  );
}
Figure.propTypes = {
  value: PropTypes.string,
  change: PropTypes.string,
};

function OrgRows({ params, onOpen }) {
  const query = useOrgOverview(
    headlineWindow(),
    true,
    undefined,
    params?.filters?.length ? params.filters : undefined,
  );
  if (query.isLoading)
    return <ContentSkeleton variant="rows" label="Loading All projects" />;
  if (query.isError)
    return (
      <ErrorState
        title="Couldn't read All projects."
        onRetry={() => query.refetch()}
      />
    );
  const projects = query.data?.projects ?? [];
  if (!projects.length)
    return (
      <EmptyState
        title="No projects with Topics on"
        description="Turn on Topics in a project to see it here."
      />
    );
  return (
    <Table size="small" aria-label="All projects this week">
      <TableHead>
        <TableRow>
          <TableCell>Project</TableCell>
          <TableCell>This week</TableCell>
          <TableCell>Success</TableCell>
          <TableCell>Worth a look</TableCell>
        </TableRow>
      </TableHead>
      <TableBody>
        {projects.map((row) => (
          <TableRow
            key={row.project_id}
            hover
            sx={ROW}
            tabIndex={0}
            onClick={() => onOpen(row.project_id)}
            onKeyDown={(event) => {
              if (event.key === "Enter") onOpen(row.project_id);
            }}
          >
            <TableCell>
              <Typography variant="s1">{row.name}</Typography>
            </TableCell>
            <TableCell>
              <Figure
                value={formatCount(row.sessions ?? 0)}
                change={changeText(row.sessions, row.previous_sessions)}
              />
            </TableCell>
            <TableCell>
              <Figure
                value={measureText(row.measure?.value)}
                change={pointsText(row.measure?.delta)}
              />
            </TableCell>
            <TableCell>
              <Typography variant="s1" color="text.secondary" noWrap>
                {row.worth_a_look?.text ?? "–"}
              </Typography>
            </TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  );
}
OrgRows.propTypes = {
  params: PropTypes.object,
  onOpen: PropTypes.func.isRequired,
};

function ViewAnswer({ projectId, view, params }) {
  const range = headlineWindow();
  const explore = view.startsWith("explore:");
  const query = useLiveRead(
    "explore",
    {
      project_id: projectId,
      view: view.slice("explore:".length),
      lens: params?.lens || "want",
      compare: "prev7",
      ...(params?.measure ? { measure: params.measure } : {}),
      ...(params?.topic_id ? { topic_id: params.topic_id } : {}),
      start: range.start,
      end: range.end,
    },
    explore,
  );
  // The conversation map's widget answers as the map's card does, from a
  // small read of the same map (its 14 days to the hour).
  const isMap = view === "map";
  const map = useLiveRead(
    "map",
    {
      project_id: projectId,
      lens: params?.lens || "want",
      start: new Date(Date.parse(range.end) - MAP_DAYS * DAY).toISOString(),
      end: range.end,
      max_points: MAP_POINTS,
    },
    isMap && Boolean(projectId),
  );
  if (!explore && !isMap) return null;
  const read = isMap ? map : query;
  if (read.isLoading)
    return <ContentSkeleton variant="panel" label="Loading this view" />;
  if (read.isError)
    return (
      <ErrorState
        title="Couldn't read this view."
        onRetry={() => read.refetch()}
      />
    );
  const answer = isMap ? read.data?.meta?.answer : read.data?.answer;
  const text = (
    <Typography variant="s1">
      {answer?.text || "Nothing stands out this week."}
    </Typography>
  );
  if (!isMap) return text;
  // The map's widget draws the map small, as Explore's Map tile does: each
  // group where the map puts it, the failing one red, suggestions dashed.
  return (
    <Stack gap={1}>
      {text}
      <MapTilePreview
        clusters={read.data?.clusters ?? []}
        points={read.data?.points ?? []}
        height={MAP_HEIGHT}
      />
    </Stack>
  );
}
ViewAnswer.propTypes = {
  projectId: PropTypes.string,
  view: PropTypes.string.isRequired,
  params: PropTypes.object,
};

export default function TopicsWidget({ widget }) {
  const navigate = useNavigate();
  const config = widget.query_config ?? {};
  const projectId = config.project_id ?? null;
  const open = (id) => navigate(hubPath(id, HUB_TABS.TOPICS));
  if (config.view === "org_overview")
    return (
      <Box sx={{ height: "100%", overflow: "auto" }}>
        <OrgRows params={config.params} onOpen={open} />
      </Box>
    );
  return (
    <Stack gap={1.5} sx={{ height: "100%", p: 1 }}>
      <ViewAnswer
        projectId={projectId}
        view={String(config.view ?? "")}
        params={config.params}
      />
      <Box>
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          disabled={!projectId}
          onClick={() => open(projectId)}
        >
          Open in Insights
        </Button>
      </Box>
    </Stack>
  );
}

TopicsWidget.propTypes = {
  widget: PropTypes.shape({
    query_config: PropTypes.object,
  }).isRequired,
};
