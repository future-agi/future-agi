import React from "react";
import PropTypes from "prop-types";
import { Button } from "@mui/material";
import { format, subDays } from "date-fns";
import { Link as RouterLink } from "react-router-dom";
import EmptyState from "src/components/empty-state";
import { useSdkUrls } from "src/hooks/useSdkUrls";
import { paths } from "src/routes/paths";
import { formatDate } from "src/utils/report-utils";
import { giversText } from "./scoreText";

// Nothing to show: no scores yet, none in the range, or none from the picked
// giver. Each says which it is and leads on.

const CLOUD_API = "https://api.futureagi.com";

/** The request that scores a trace, for this install. */
const scoreSnippet = (apiUrl) => `curl -X POST ${
  apiUrl || CLOUD_API
}/model-hub/scores/ \\
  -H "X-Api-Key: $FI_API_KEY" -H "X-Secret-Key: $FI_SECRET_KEY" \\
  -H "Content-Type: application/json" \\
  -d '{
    "source_type": "trace",
    "source_id": "<trace id>",
    "label_id": "<id of the label, from Annotations>",
    "value": {"value": "up"},
    "score_source": "api"
  }'
# Stars: {"rating": 4}. A number: {"value": 72}.
# A category: {"selected": ["Correct"]}. Text: {"text": "Too long"}.`;

export function NoScoresYet({ projectId }) {
  const sdkUrls = useSdkUrls();
  return (
    <EmptyState
      icon="solar:star-linear"
      title="No scores in this project yet"
      description="A score is what a person, an end user or your own code says about a trace, a span or a session: thumbs, stars, a number, a category or a comment."
      action={
        <Button
          size="small"
          variant="contained"
          color="primary"
          component={RouterLink}
          to={`/dashboard/observe/${projectId}/llm-tracing?tab=traces&selectedTab=trace`}
        >
          Annotate a trace
        </Button>
      }
      secondaryAction={
        <Button
          size="small"
          variant="outlined"
          component={RouterLink}
          to={paths.dashboard.annotations.queues}
        >
          Set up an annotation queue
        </Button>
      }
      steps={[
        {
          title: "Open a trace and choose Actions, Annotate",
          description: "The score shows here as soon as it is saved.",
        },
        {
          title: "Or hand traces to reviewers in an annotation queue",
          description: "Two people on the same trace show whether they agree.",
        },
        {
          title: "Or send scores from your code",
          description: "Your own checks, or the thumbs of your users.",
        },
      ]}
      quickstart={{
        title: "Score a trace from code",
        snippets: [{ label: "curl", code: scoreSnippet(sdkUrls?.apiUrl) }],
      }}
    />
  );
}
NoScoresYet.propTypes = { projectId: PropTypes.string };

/** The range as long as the one asked for (a month at least), ending on the
 * day of the last score. */
function rangeWithScores(lastAt, dateFilter) {
  const last = new Date(lastAt);
  const [from, to] = (dateFilter || []).map((value) => new Date(value));
  const days = Math.round((to - from) / 86400000) || 0;
  const start = subDays(last, Math.min(Math.max(days, 30), 365));
  return [formatDate(start), formatDate(new Date(last.getTime() + 1000))];
}

/** The last week of a range, or the last day of one of up to a week. */
function shorterRange(dateFilter, now = new Date()) {
  const [from, to] = (dateFilter || []).map((value) => new Date(value));
  if (!from || !to) return null;
  const end = to < now ? to : now;
  const days = (end - from) / 86400000;
  if (days <= 1.5) return null;
  return [formatDate(subDays(end, days > 8 ? 7 : 1)), formatDate(end)];
}

/** One score given more often than the page reads at once. */
export function TooManyScores({ detail, dateFilter, onRange }) {
  const range = shorterRange(dateFilter);
  return (
    <EmptyState
      variant="no-results"
      icon="solar:calendar-linear"
      title="Too many scores in this range to show at once"
      description={detail}
      action={
        range ? (
          <Button
            size="small"
            variant="contained"
            onClick={() => onRange(range)}
          >
            Show {format(new Date(range[0]), "d MMM")} to{" "}
            {format(new Date(range[1]), "d MMM yyyy")}
          </Button>
        ) : null
      }
    />
  );
}
TooManyScores.propTypes = {
  detail: PropTypes.string,
  dateFilter: PropTypes.array,
  onRange: PropTypes.func,
};

/** Scores exist, only not here. In a range of very many scores only the latest
 * are looked through, from `countedFrom` on. */
export function NoScoresHere({
  name,
  source,
  lastAt,
  countedFrom,
  dateFilter,
  onRange,
  onClearSource,
}) {
  const [giver] = source
    ? giversText({ sources: [{ score_source: source }] }, true)
    : [];
  const what = name ? `No ${name} scores` : "No scores";
  const who = giver ? ` from ${giver}` : "";
  const when = countedFrom
    ? `since ${format(new Date(countedFrom), "d MMMM, HH:mm")}`
    : "in this range";
  const range = lastAt ? rangeWithScores(lastAt, dateFilter) : null;
  return (
    <EmptyState
      variant="no-results"
      icon="solar:calendar-linear"
      title={`${what}${who} ${when}`}
      description={
        lastAt
          ? `The last one was given on ${format(new Date(lastAt), "d MMMM yyyy")}.`
          : source
            ? "There are none outside it either."
            : "Nobody has given one yet."
      }
      action={
        range ? (
          <Button
            size="small"
            variant="contained"
            onClick={() => onRange(range)}
          >
            Show {format(new Date(range[0]), "d MMM")} to{" "}
            {format(new Date(range[1]), "d MMM yyyy")}
          </Button>
        ) : null
      }
      secondaryAction={
        source ? (
          <Button size="small" variant="outlined" onClick={onClearSource}>
            Show scores from everyone
          </Button>
        ) : null
      }
    />
  );
}
NoScoresHere.propTypes = {
  name: PropTypes.string,
  source: PropTypes.string,
  lastAt: PropTypes.string,
  countedFrom: PropTypes.string,
  dateFilter: PropTypes.array,
  onRange: PropTypes.func,
  onClearSource: PropTypes.func,
};
