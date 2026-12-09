import PropTypes from "prop-types";
import { Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { getOwnEvalScores } from "./evalScores";

// Evals, annotations and span events a row draws when its toggle is on.
// Only counts are drawn, never the content, so nothing hide_io or PII masking
// hides can surface here.
const METRICS = [
  { key: "evals", noun: "eval", icon: "solar:checklist-minimalistic-linear" },
  {
    key: "annotations",
    noun: "annotation",
    icon: "solar:chat-round-line-linear",
  },
  { key: "events", noun: "event", icon: "solar:bolt-linear" },
];

// A count, or null when the view never loaded the field: a missing array is
// "not loaded", never zero. Only a real empty array is 0.
const getSpanMetricCounts = (entry) => {
  const events = entry?.observation_span?.span_events;
  return {
    evals: getOwnEvalScores(entry).length,
    annotations: Array.isArray(entry?.annotations)
      ? entry.annotations.length
      : null,
    events: Array.isArray(events) ? events.length : null,
  };
};

const SpanMetricBadges = ({ entry, visibleMetrics }) => {
  const counts = getSpanMetricCounts(entry);
  return METRICS.filter(({ key }) => visibleMetrics?.[key]).map(
    ({ key, noun, icon }) => {
      const count = counts[key];
      const unknown = count === null;
      const label = `${count} ${noun}${count === 1 ? "" : "s"}`;
      return (
        <Typography
          key={key}
          component="span"
          title={
            unknown
              ? `${noun[0].toUpperCase()}${noun.slice(1)}s not loaded for this view`
              : count
                ? label
                : `No ${noun}s`
          }
          {...(unknown
            ? { "data-span-metric-unknown": key }
            : count
              ? { "data-span-metric": key }
              : { "data-span-metric-empty": key })}
          sx={{
            fontSize: 12,
            color: count ? "text.secondary" : "text.disabled",
            display: "inline-flex",
            alignItems: "center",
            gap: "2px",
          }}
        >
          <Iconify icon={icon} width={9} />
          {unknown ? "\u2013" : count}
        </Typography>
      );
    },
  );
};

SpanMetricBadges.propTypes = {
  entry: PropTypes.object,
  visibleMetrics: PropTypes.object,
};

export default SpanMetricBadges;
