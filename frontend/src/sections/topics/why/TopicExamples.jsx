import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, Link, Stack, Typography } from "@mui/material";
import { Link as RouterLink } from "react-router-dom";
import { unitLink } from "src/sections/projects/Insights/insightsLinks";
import { useRunUnits } from "../explore/useRunUnits";
import { useRunUnit } from "src/sections/projects/Insights/insightsApi";
import { sessionPairs } from "./sessionPairs";

// Full session text is requested only for the two examples the viewer opens.
function SessionContent({ runId, unitId }) {
  const query = useRunUnit(runId, unitId, { content: true });
  const content =
    !query.isError && query.data?.unit_id === unitId && query.data.content;
  return (
    <Typography
      variant="s1"
      sx={{ whiteSpace: "pre-wrap", maxHeight: 260, overflow: "auto" }}
    >
      {query.isLoading
        ? "Reading session…"
        : typeof content === "string" && content.trim()
          ? content
          : "No saved conversation text."}
    </Typography>
  );
}
SessionContent.propTypes = {
  runId: PropTypes.string.isRequired,
  unitId: PropTypes.string.isRequired,
};

export default function TopicExamples({ explanation, step }) {
  const { run_id: runId, topic_id: topicId } = explanation.request.metric;
  const query = useRunUnits(runId);
  const [index, setIndex] = useState(0);
  const [expanded, setExpanded] = useState(false);
  const pairs = useMemo(
    () => sessionPairs(query.data, topicId, step),
    [query.data, topicId, step],
  );
  const pair = pairs.length > 0 && pairs[index % pairs.length];
  if (!pair || query.isError) return null;
  return (
    <Stack
      component="section"
      aria-label="Compare sessions"
      gap={1.25}
      sx={{
        pt: 2,
        borderTop: 1,
        borderColor: "divider",
        overflowWrap: "anywhere",
      }}
    >
      <Stack direction="row" alignItems="center" flexWrap="wrap" gap={1}>
        <Typography component="h4" variant="m3" fontWeight={600}>
          Same excerpt, different outcomes
        </Typography>
        <Typography variant="s1" color="text.secondary">
          Two sessions from this report
        </Typography>
        <Button
          size="small"
          color="inherit"
          sx={{ ml: "auto" }}
          aria-expanded={expanded}
          onClick={() => setExpanded(!expanded)}
        >
          {expanded ? "Hide conversations" : "Compare conversations"}
        </Button>
        {pairs.length > 1 && (
          <Button
            size="small"
            color="inherit"
            onClick={() => {
              setExpanded(false);
              setIndex((index + 1) % pairs.length);
            }}
          >
            Next example · {(index % pairs.length) + 1} / {pairs.length}
          </Button>
        )}
      </Stack>
      <Typography
        component="blockquote"
        variant="s1"
        sx={{
          m: 0,
          px: 1.5,
          py: 1,
          bgcolor: "background.neutral",
          borderRadius: 1,
        }}
      >
        “{pair.excerpt}”
      </Typography>
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: { xs: "1fr", sm: "repeat(2, minmax(0, 1fr))" },
          gap: 2,
        }}
      >
        {["before", "after"].map((side) => {
          const row = pair[side];
          const outcome = row.facets.outcome;
          const trace = unitLink(explanation.project_id, "sessions", row);
          const attrs = row.facets.attributes;
          const tool = attrs.tool_name || attrs.prompt_version || attrs.model;
          return (
            <Stack key={side} gap={0.75} sx={{ minWidth: 0 }}>
              <Stack
                direction="row"
                alignItems="center"
                flexWrap="wrap"
                gap={1}
              >
                <Typography variant="s1" color="text.secondary">
                  {side === "before" ? "Before" : "After"}
                </Typography>
                {typeof tool === "string" && (
                  <Box component="code" sx={{ fontSize: 11 }}>
                    {tool}
                  </Box>
                )}
                <Typography
                  variant="s1"
                  fontWeight={600}
                  sx={{
                    color:
                      outcome === "resolved" ? "success.main" : "error.main",
                    textTransform: "capitalize",
                  }}
                >
                  {outcome.replaceAll("_", " ")}
                </Typography>
              </Stack>
              {expanded && (
                <SessionContent runId={runId} unitId={row.unit_id} />
              )}
              {!expanded &&
                typeof row.summary === "string" &&
                row.summary.trim() !== pair.excerpt && (
                  <Typography variant="s1">{row.summary}</Typography>
                )}
              <Link
                component={RouterLink}
                to={trace.href}
                variant="s1"
                sx={{ alignSelf: "flex-start" }}
                aria-label={
                  side === "before"
                    ? "Open session before the change"
                    : "Open session after the change"
                }
              >
                {trace.label} ↗
              </Link>
            </Stack>
          );
        })}
      </Box>
    </Stack>
  );
}
TopicExamples.propTypes = {
  explanation: PropTypes.object.isRequired,
  step: PropTypes.object.isRequired,
};
