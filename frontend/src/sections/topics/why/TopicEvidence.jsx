import React from "react";
import PropTypes from "prop-types";
import { Box, Button, Stack, Tooltip, Typography } from "@mui/material";
import { Link as RouterLink, useLocation, useNavigate } from "react-router-dom";
import { enqueueSnackbar } from "notistack";
import { useLiveCohort } from "../explore/live/liveCohort";
import { paths } from "src/routes/paths";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import {
  changeOf,
  changeWindows,
  daysLeftOut,
  formatValue,
  unitOf,
} from "./whyApi";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { saveCsv } from "../explore/topicsCsv";
import { topicEvidenceCsv } from "./topicEvidenceCsv";

const DIMENSIONS = {
  prompt_version: "Prompt version",
  model: "Model",
  service_version: "Service version",
};
const PICK_TOPIC =
  "This number covers every topic. Pick a topic in Topics to open its fix plan.";
const isText = (value) => typeof value === "string" && value.trim() !== "";

export default function TopicEvidence({ explanation }) {
  const canRun = useCanStartRuns();
  const navigate = useNavigate();
  const { state } = useLocation();
  const scoped = Boolean(explanation.request?.scope?.filter_count);
  const cohort =
    scoped && state?.scopeId === explanation.id ? state?.cohort : null;
  const selection = useLiveCohort(explanation.project_id, cohort);
  // An erased or removed topic has no page: nothing here opens it.
  const gone = explanation.topic_gone === true;
  const mayOpen =
    !gone &&
    (!scoped ||
      Boolean(
        cohort &&
          !selection.missing &&
          selection.filters.length === explanation.request.scope.filter_count,
      ));
  const metric = explanation.request?.metric;
  // A number over every topic has no one fix plan: the button says to pick
  // a topic first (whypage.js:848-852). This page's Scope is fixed for a
  // project's number, so the topic is picked in Topics. A grouping's
  // number over all its topics ("Why did Resolution rate drop?" across
  // What users want) names no topic either: no link to a topic page.
  const oneTopic = metric?.type === "topic_measure" && isText(metric.topic_id);
  if (!oneTopic) {
    // Normal ups and downs, or no number read, has nothing to fix: the
    // design gives noise no action but its alert.
    if (!canRun || !changeOf(explanation.result)) return null;
    const pickTopic = () =>
      enqueueSnackbar(PICK_TOPIC, {
        variant: "info",
        action: () => (
          <Button
            color="inherit"
            size="small"
            onClick={() =>
              navigate(
                paths.dashboard.insightsHub.overview(explanation.project_id),
              )
            }
          >
            Open Topics
          </Button>
        ),
      });
    return (
      <Stack direction="row" justifyContent="flex-end" sx={{ py: 1 }}>
        <Tooltip title={PICK_TOPIC} arrow describeChild>
          <Button size="small" variant="outlined" onClick={pickTopic}>
            Open fix plan
          </Button>
        </Tooltip>
      </Stack>
    );
  }
  const { topic_id: topicId, lens, run_id: runId } = metric;
  // Normal ups and downs inside the topic have nothing to fix or export
  // either: the design gives noise no action but its alert.
  const result = explanation.result;
  const changed = !(
    result?.family === "noise" ||
    result?.verdict?.kind === "noise" ||
    result?.change?.is_noise === true
  );
  const { start, end } = explanation.request.window;
  const groups = explanation.result?.topic_evidence ?? [];
  // The groups and the split are read over the same days: an explanation
  // whose split left one out left it out here too.
  const missing = daysLeftOut(result, result?.decompose?.split);
  const without = missing ? `, without ${missing}` : "";
  const exportable =
    changed &&
    (groups.length > 0 || explanation.result?.series?.points?.length > 0);
  const unit = unitOf(explanation.result);
  const base = paths.dashboard.insightsHub.topic(
    explanation.project_id,
    lens,
    topicId,
  );
  const params = runId
    ? { run: runId }
    : {
        source: "live",
        measure: metric.id,
        start,
        end,
        ...(cohort ? { cohort } : {}),
      };
  // The plan's steps open on the change itself, as the hub's plan does: the
  // days after it started against the week before, so the plan reads the
  // explained number ("61% → goal 90%"), not the whole window's blend.
  const after = runId ? null : changeWindows(explanation)?.after;
  const planParams = after
    ? { ...params, start: after[0], end: after[1], compare: "prev7" }
    : params;
  const link = (action) =>
    base +
    "?" +
    new URLSearchParams(action ? { ...planParams, action } : params);
  return (
    <Stack
      component="section"
      aria-label="Topic evidence"
      spacing={1.5}
      sx={{ py: 2, borderTop: "1px solid", borderColor: "divider" }}
    >
      <Stack direction="row" gap={1} alignItems="center" flexWrap="wrap">
        {/* The same title as the page's other sections (Section's 14/600). */}
        <Typography
          component="h2"
          sx={{
            flex: 1,
            fontSize: 13,
            lineHeight: "18px",
            fontWeight: 600,
            color: "text.primary",
          }}
        >
          Inside this topic
        </Typography>
        {mayOpen ? (
          <Button
            size="small"
            component={RouterLink}
            to={link()}
            color="inherit"
          >
            Open topic
          </Button>
        ) : (
          <Typography variant="s1" color="text.secondary">
            {gone
              ? "This topic is no longer in the project."
              : "Reapply the original filters in Topics to open the selected conversations."}
          </Typography>
        )}
        {exportable && (
          <Button
            size="small"
            color="inherit"
            onClick={() =>
              saveCsv(topicEvidenceCsv(explanation), "topic-evidence.csv")
            }
          >
            Export evidence
          </Button>
        )}
        {changed && mayOpen && canRun && (
          <>
            <Button
              size="small"
              component={RouterLink}
              to={link("simulate")}
              color="inherit"
            >
              Test in Simulate
            </Button>
            <Button
              size="small"
              component={RouterLink}
              to={link("fix")}
              variant="outlined"
            >
              Open fix plan
            </Button>
          </>
        )}
      </Stack>
      <Typography variant="s1" color="text.secondary">
        {groups.length
          ? `Highest-volume groups with at least five observations${without}. Comparisons are descriptive.`
          : "No comparable versions with five observations each."}
      </Typography>
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: "repeat(auto-fit,minmax(min(100%,260px),1fr))",
          gap: 2,
        }}
      >
        {groups.map(({ key, groups: entries }) => {
          const max =
            unit === "%"
              ? 100
              : Math.max(0.00001, ...entries.map((row) => Math.abs(row.value)));
          return (
            <Stack
              key={key}
              gap={1}
              sx={{
                p: 1.5,
                border: "1px solid",
                borderColor: "divider",
                borderRadius: 1,
              }}
            >
              <Typography variant="s1" sx={{ fontWeight: 600 }}>
                {DIMENSIONS[key] ?? key}
              </Typography>
              {entries.map(({ label, value, n }, index) => (
                <Box key={index}>
                  <Stack
                    direction="row"
                    alignItems="center"
                    gap={1}
                    sx={{ mb: 0.5, fontVariantNumeric: "tabular-nums" }}
                  >
                    <Typography
                      variant="s1"
                      noWrap
                      title={label}
                      sx={{ flex: 1 }}
                    >
                      {label}
                    </Typography>
                    <Typography variant="s3" color="text.secondary">
                      {formatCount(n)}
                    </Typography>
                    <Typography variant="s1">
                      {formatValue(value, unit)}
                    </Typography>
                  </Stack>
                  <Box
                    sx={{
                      bgcolor: "action.hover",
                      height: 5,
                      borderRadius: "3px",
                      overflow: "hidden",
                    }}
                  >
                    <Box
                      sx={{
                        bgcolor: "primary.main",
                        opacity: 0.7,
                        height: "100%",
                        width: `${Math.min(100, (Math.abs(value) / max) * 100)}%`,
                      }}
                    />
                  </Box>
                </Box>
              ))}
            </Stack>
          );
        })}
      </Box>
    </Stack>
  );
}
TopicEvidence.propTypes = { explanation: PropTypes.object.isRequired };
