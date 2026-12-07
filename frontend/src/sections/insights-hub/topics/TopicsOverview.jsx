import React from "react";
import PropTypes from "prop-types";
import {
  Link as RouterLink,
  useNavigate,
  useParams,
  useSearchParams,
} from "react-router-dom";
import {
  Box,
  Button,
  Skeleton,
  Stack,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import Section from "src/components/section";
import { paths } from "src/routes/paths";
import { isRunActive } from "src/sections/projects/Insights/insightsLenses";
import {
  formatCount,
  formatPercent,
} from "src/sections/projects/Insights/insightsFormat";
import { ToneChip } from "src/sections/projects/Insights/parts";
import { HUB_TABS, hubPath } from "../insightsHubLinks";
import OutcomeBar, { OutcomeLegend } from "./OutcomeBars";
import TopicTrend, { hasTrend } from "./TopicTrend";
import { useTopicSources, useTopicsOverview } from "./topicsApi";
import { TOPIC_LENSES, sampleText, topicLens } from "./topicsFromInsights";

// /dashboard/insights/:observeId/topics?lens=want|short|feel: a lens's
// topics from its newest Insights report, labelled as a sample on every
// state. With no ?lens it opens the first lens that has a finished report.
// ?state=loading|error|empty previews those states.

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
const NUMBER = { textAlign: "right", fontVariantNumeric: "tabular-nums" };

/** A topic's name, with a New chip when it is new since the last report. */
function TopicName({ topic }) {
  return (
    <Stack
      direction="row"
      spacing={1}
      alignItems="center"
      sx={{ minWidth: 0 }}
    >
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
  `${hubPath(projectId, HUB_TABS.REPORTS)}?${new URLSearchParams(query)}`;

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
export const noSampleText = (latestRun) =>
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

export default function TopicsOverview() {
  const { observeId } = useParams();
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();
  const preview = searchParams.get("state");
  const { sources } = useTopicSources(observeId);
  const lens =
    topicLens(searchParams.get("lens")) ??
    TOPIC_LENSES.find((l) => sources[l.id]?.run) ??
    TOPIC_LENSES[0];
  const query = useTopicsOverview(observeId, lens.id);
  const overview = preview ? null : query.overview;
  const topics = overview?.topics ?? [];
  const max = Math.max(1, ...topics.map((t) => t.sessions));
  // A lens with no outcomes has no resolution rate to show.
  const measured = topics.some((t) => t.measure.value != null);
  const layout = { measured, trended: topics.some(hasTrend) };
  const topicPath = (topic) =>
    paths.dashboard.insightsHub.topic(observeId, lens.id, topic.id);
  const loading = preview === "loading" || (!preview && query.isLoading);

  let body;
  if (loading) {
    body = [0, 1, 2, 3].map((i) => (
      <Skeleton key={i} variant="rounded" height={32} sx={{ mb: 1 }} />
    ));
  } else if (preview === "error" || (!preview && query.isError)) {
    body = <ErrorState title="Could not load topics" onRetry={query.refetch} />;
  } else if (!overview) {
    body = (
      <NoTopics
        projectId={observeId}
        lens={lens}
        source={preview ? null : query.source}
      />
    );
  } else {
    body = (
      <Section
        variant="panel"
        title={`${lens.name} · ${topics.length} topics`}
        actions={<OutcomeLegend topics={topics} />}
      >
        <Box
          sx={{ ...row(layout), color: "text.secondary", typography: "s1" }}
        >
          <span>Topic</span>
          <Box sx={NUMBER}>Sessions</Box>
          <span />
          <Box sx={NUMBER}>Share</Box>
          {measured && <Box sx={NUMBER}>Resolved</Box>}
          {layout.trended && <span>Trend</span>}
        </Box>
        {/* A row, or a segment of its bar, opens its topic page, which sends
            topics_topic_opened. */}
        {topics.map((topic) => (
          <Box
            key={topic.id}
            component={RouterLink}
            to={topicPath(topic)}
            sx={{
              ...row(layout),
              borderTop: "1px solid",
              borderColor: "divider",
              color: "text.primary",
              textDecoration: "none",
              "&:hover": { bgcolor: "action.hover" },
            }}
          >
            <TopicName topic={topic} />
            <Typography variant="m3" sx={NUMBER}>
              {formatCount(topic.sessions)}
            </Typography>
            <OutcomeBar
              topic={topic}
              max={max}
              onOpen={(t) => navigate(topicPath(t))}
            />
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
        ))}
        {!topics.length && (
          <Typography variant="m3" color="text.secondary" sx={{ py: 1 }}>
            No topics in this report
          </Typography>
        )}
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
        latestRun={preview ? null : query.source?.config.latest_run}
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
          onChange={(_, id) => id && setSearchParams({ lens: id })}
        >
          {TOPIC_LENSES.map((l) => (
            <ToggleButton key={l.id} value={l.id}>
              {l.name}
            </ToggleButton>
          ))}
        </ToggleButtonGroup>
        <Box sx={{ flex: 1 }} />
        {label}
      </Stack>
      {body}
    </Box>
  );
}
