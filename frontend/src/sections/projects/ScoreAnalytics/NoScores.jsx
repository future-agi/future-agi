import React from "react";
import PropTypes from "prop-types";
import { Button } from "@mui/material";
import { format, subDays } from "date-fns";
import { Link as RouterLink } from "react-router-dom";
import { useNewestTraceId } from "src/api/project/score-analytics";
import EmptyState from "src/components/empty-state";
import { useSdkUrls } from "src/hooks/useSdkUrls";
import { paths } from "src/routes/paths";
import { formatDate } from "src/utils/report-utils";
import { pickedGiver } from "./scoreText";

// Nothing to show: no scores yet, a score nobody has given, none in the range,
// or none from the picked giver. Each says which it is and leads on.

const CLOUD_API = "https://api.futureagi.com";
// The title takes the focus when a score without answers is opened.
const TITLE_PROPS = { tabIndex: -1 };

/** An answer to each kind of score, as the API takes it. */
const ANSWERS = {
  thumbs_up_down: '{"value": "up"}',
  star: '{"rating": 4}',
  numeric: '{"value": 72}',
  categorical: '{"selected": ["Correct"]}',
  text: '{"text": "Too long"}',
};
// A named score has options, or a scale, of its own.
const ANSWERS_TO_ONE = {
  ...ANSWERS,
  numeric: '{"value": <a number on its scale>}',
  categorical: '{"selected": ["<one of its options>"]}',
};

/** The request that scores a trace, for this install: the project's newest one
 * where it has any. With `label` for that score, else with what the other
 * kinds take. */
const scoreSnippet = (apiUrl, label, traceId) =>
  `curl -X POST ${apiUrl || CLOUD_API}/model-hub/scores/ \\
  -H "X-Api-Key: $FI_API_KEY" -H "X-Secret-Key: $FI_SECRET_KEY" \\
  -H "Content-Type: application/json" \\
  -d '{
    "source_type": "trace",
    "source_id": "${traceId || "<trace id>"}",
    "label_id": "${label ? label.id : "<id of the label, from Annotations>"}",
    "value": ${ANSWERS_TO_ONE[label?.type] ?? ANSWERS.thumbs_up_down},
    "score_source": "api"
  }'${
    label
      ? ""
      : `
# Stars: ${ANSWERS.star}. A number: ${ANSWERS.numeric}.
# A category: ${ANSWERS.categorical}. Text: ${ANSWERS.text}.`
  }`;

/** So many scores of the project are offered to fill the example with. */
const MAX_EXAMPLES = 5;

/** Ways to give a first score, of one of `labels`: by hand, by reviewers, and
 * from code with a request that works as it is written. */
function FirstScore({ projectId, title, description, labels, onAnnotate }) {
  const sdkUrls = useSdkUrls();
  const traceId = useNewestTraceId(projectId);
  const code = (label) => scoreSnippet(sdkUrls?.apiUrl, label, traceId);
  const isNamed = labels.length > 0;
  return (
    <EmptyState
      icon="solar:star-linear"
      title={title}
      titleProps={TITLE_PROPS}
      description={description}
      action={
        isNamed ? (
          onAnnotate && (
            <Button
              size="small"
              variant="contained"
              color="primary"
              onClick={onAnnotate}
            >
              Annotate the newest trace
            </Button>
          )
        ) : (
          // Without one there is nothing to annotate with.
          <Button
            size="small"
            variant="contained"
            color="primary"
            component={RouterLink}
            to={paths.dashboard.annotations.labels}
          >
            Make a label
          </Button>
        )
      }
      secondaryAction={
        isNamed ? (
          <Button
            size="small"
            variant="outlined"
            component={RouterLink}
            to={paths.dashboard.annotations.queues}
          >
            Set up an annotation queue
          </Button>
        ) : null
      }
      quickstart={{
        title: "Or from code: your own checks, the thumbs of your users",
        snippets: isNamed
          ? labels
              .slice(0, MAX_EXAMPLES)
              .map((label) => ({ label: label.name, code: code(label) }))
          : [{ label: "curl", code: code() }],
      }}
    />
  );
}
FirstScore.propTypes = {
  projectId: PropTypes.string,
  title: PropTypes.string.isRequired,
  description: PropTypes.string.isRequired,
  labels: PropTypes.array.isRequired,
  onAnnotate: PropTypes.func,
};

export function NoScoresYet({ projectId, labels, onAnnotate }) {
  return (
    <FirstScore
      projectId={projectId}
      title="No scores in this project yet"
      description="A score is what a person, an end user or your own code says about a trace, a span or a session: thumbs, stars, a number, a category or a comment. It shows here as soon as it is saved."
      labels={labels}
      onAnnotate={onAnnotate}
    />
  );
}
NoScoresYet.propTypes = {
  projectId: PropTypes.string,
  labels: PropTypes.array.isRequired,
  onAnnotate: PropTypes.func,
};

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

const rangeText = (range) =>
  `Show ${format(new Date(range[0]), "d MMM")} to ${format(
    new Date(range[1]),
    "d MMM yyyy",
  )}`;

/** The score compared with was given more often than the page reads at once. */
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
            {rangeText(range)}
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

/** A range longer than a year: the page reads a year at a time. */
export function RangeTooLong({ onYear }) {
  return (
    <EmptyState
      variant="no-results"
      icon="solar:calendar-linear"
      title="Annotation scores show up to a year at a time"
      description="This range is longer. Pick a shorter one, or see the last twelve months."
      action={
        <Button size="small" variant="contained" onClick={onYear}>
          Show the last 12 months
        </Button>
      }
    />
  );
}
RangeTooLong.propTypes = { onYear: PropTypes.func.isRequired };

/** Scores exist, only not here; or this one was never given. In a range of
 * very many scores only the latest are looked through, from `countedFrom` on. */
export function NoScoresHere({
  projectId,
  label,
  givenBy,
  lastAt,
  countedFrom,
  dateFilter,
  onRange,
  onEveryone,
  onAnnotate,
}) {
  const giver = pickedGiver(givenBy);
  if (label && !giver && !lastAt)
    return (
      <FirstScore
        title={`Nobody has given ${label.name} yet`}
        description="It shows here with its first answer, from a person, an end user or your own code."
        projectId={projectId}
        labels={[label]}
        onAnnotate={onAnnotate}
      />
    );
  const what = label ? `No ${label.name} answers` : "No scores";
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
      titleProps={TITLE_PROPS}
      // Without one nothing is said: the server looks for it only so long.
      description={
        lastAt
          ? `The last one was given on ${format(new Date(lastAt), "d MMMM yyyy")}.`
          : null
      }
      action={
        range ? (
          <Button
            size="small"
            variant="contained"
            onClick={() => onRange(range)}
          >
            {rangeText(range)}
          </Button>
        ) : null
      }
      secondaryAction={
        giver ? (
          <Button size="small" variant="outlined" onClick={onEveryone}>
            Show scores from everyone
          </Button>
        ) : null
      }
    />
  );
}
NoScoresHere.propTypes = {
  projectId: PropTypes.string,
  label: PropTypes.object,
  givenBy: PropTypes.shape({
    source: PropTypes.string,
    person: PropTypes.object,
  }),
  lastAt: PropTypes.string,
  countedFrom: PropTypes.string,
  dateFilter: PropTypes.array,
  onRange: PropTypes.func,
  onEveryone: PropTypes.func,
  onAnnotate: PropTypes.func,
};
