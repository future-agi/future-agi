import React from "react";
import PropTypes from "prop-types";
import {
  Link as RouterLink,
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
import { HUB_TABS, hubPath } from "../insightsHubLinks";
import OutcomeBar, { OutcomeLegend } from "./OutcomeBars";
import { useTopicSources, useTopicsOverview } from "./topicsApi";
import { TOPIC_LENSES, sampleText, topicLens } from "./topicsFromInsights";

// /dashboard/insights/:observeId/topics?lens=want|short|feel: a lens's
// topics from its newest Insights report, labelled as a sample on every
// state. With no ?lens it opens the first lens that has a finished report.
// ?state=loading|error|empty previews those states.

const COLUMNS = "minmax(160px, 2fr) 72px minmax(120px, 3fr)";
const row = (measured) => ({
  display: "grid",
  gridTemplateColumns: measured ? `${COLUMNS} 64px` : COLUMNS,
  alignItems: "center",
  columnGap: 2,
  py: 1,
});
const NUMBER = { textAlign: "right", fontVariantNumeric: "tabular-nums" };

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
          sx={{ ...row(measured), color: "text.secondary", typography: "s1" }}
        >
          <span>Topic</span>
          <Box sx={NUMBER}>Sessions</Box>
          <span />
          {measured && <Box sx={NUMBER}>Resolved</Box>}
        </Box>
        {/* A row opens its topic page, which sends topics_topic_opened. */}
        {topics.map((topic) => (
          <Box
            key={topic.id}
            component={RouterLink}
            to={paths.dashboard.insightsHub.topic(observeId, lens.id, topic.id)}
            sx={{
              ...row(measured),
              borderTop: "1px solid",
              borderColor: "divider",
              color: "text.primary",
              textDecoration: "none",
              "&:hover": { bgcolor: "action.hover" },
            }}
          >
            <Typography variant="m3" noWrap>
              {topic.name}
            </Typography>
            <Typography variant="m3" sx={NUMBER}>
              {formatCount(topic.sessions)}
            </Typography>
            <OutcomeBar topic={topic} max={max} />
            {measured && (
              <Typography variant="m3" sx={NUMBER}>
                {formatPercent(topic.measure.value)}
              </Typography>
            )}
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
    label = <Skeleton variant="text" width={220} />;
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
