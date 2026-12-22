import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import ClosableDialog from "src/components/custom-dialog/closable-dialog";
import { useNavigate, useSearchParams } from "react-router-dom";
import {
  Alert,
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  Stack,
  Typography,
} from "@mui/material";
import { useQueryClient } from "@tanstack/react-query";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { paths } from "src/routes/paths";
import { describeFilter } from "src/sections/projects/Insights/insightsScope";
import { startExplanation, useWhyInTopics, whyListKeys } from "./whyList";

const DAY = 86400000;
const LIMIT = 42 * DAY;

export function topicWhyBody({
  projectId,
  topicId,
  lens,
  measure,
  runId,
  filters,
  start,
  end,
}) {
  const lower = Date.parse(start);
  const upper = Date.parse(end);
  if (
    !Number.isFinite(lower) ||
    !Number.isFinite(upper) ||
    upper <= lower ||
    upper - lower > LIMIT
  )
    return null;
  return {
    project_id: projectId,
    ...(!runId && filters?.length ? { topic_filters: filters } : {}),
    metric: {
      type: "topic_measure",
      id: measure,
      topic_id: topicId,
      lens,
      ...(runId ? { run_id: runId } : {}),
    },
    start: new Date(lower).toISOString(),
    end: new Date(upper).toISOString(),
    bucket: upper - lower < 3 * DAY ? "hour" : "day",
  };
}

// A direct link opens a confirmation. Starting work is always a user action.
export default function TopicWhyButton(props) {
  const { projectId, topicId, lens, measure, runId, start, end, name } = props;
  const { on } = useWhyInTopics();
  const canRun = useCanStartRuns();
  const [params, setParams] = useSearchParams();
  const [open, setOpen] = useState(params.get("action") === "why");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(false);
  const mounted = useRef(true);
  const client = useQueryClient();
  const navigate = useNavigate();
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  const body = topicWhyBody({
    projectId,
    topicId,
    lens,
    measure,
    runId,
    filters: props.filters,
    start,
    end,
  });
  if (
    !on ||
    !canRun ||
    !body ||
    !measure ||
    measure === "thumbs_down_rate" ||
    (measure.includes(":") && !(measure.startsWith("eval:") && !runId))
  )
    return null;
  const close = () => {
    if (busy) return;
    setOpen(false);
    setError(false);
    if (params.get("action") === "why") {
      const next = new URLSearchParams(params);
      next.delete("action");
      setParams(next, { replace: true });
    }
  };
  const confirm = async () => {
    if (busy) return;
    setBusy(true);
    setError(false);
    try {
      const response = await startExplanation(body);
      if (!response?.id) throw new Error("Missing explanation");
      client.invalidateQueries({ queryKey: whyListKeys.list(projectId) });
      if (mounted.current)
        navigate(paths.dashboard.insightsHub.why(projectId, response.id), {
          state: {
            from: "topics",
            subject: { topic: true, name, lens },
            ...(props.cohort || body.topic_filters
              ? { cohort: props.cohort, scopeId: response.id }
              : {}),
            // The filters in words, from this page: the explanation keeps
            // only how many there are, so its chips name them from here.
            ...(body.topic_filters
              ? { filterWords: body.topic_filters.map(describeFilter) }
              : {}),
          },
          replace: params.get("action") === "why",
        });
    } catch {
      if (mounted.current) setError(true);
    } finally {
      if (mounted.current) setBusy(false);
    }
  };
  return (
    <>
      <Button
        size="small"
        color="inherit"
        variant="outlined"
        onClick={() => setOpen(true)}
      >
        Explain this change
      </Button>
      <ClosableDialog
        open={open}
        onClose={close}
        aria-labelledby="explain-topic-title"
        fullWidth
        maxWidth="xs"
      >
        <DialogTitle id="explain-topic-title">Explain this topic</DialogTitle>
        <DialogContent>
          <Stack spacing={1.25}>
            <Typography
              variant="m3"
              sx={{ fontWeight: 600, overflowWrap: "anywhere" }}
            >
              {name}
            </Typography>
            <Typography variant="s1">
              {measure.startsWith("eval:")
                ? "Selected evaluation"
                : measure.replaceAll("_", " ")}{" "}
              · {runId ? "Saved report sample" : "Sorted topic sessions"}
              {props.filters?.length
                ? ` · ${props.filters.length} active filter${props.filters.length === 1 ? "" : "s"}`
                : ""}
            </Typography>
            <Typography variant="s1" color="text.secondary">
              {body.start.slice(0, 10)} –{" "}
              {new Date(Date.parse(body.end) - 1).toISOString().slice(0, 10)}{" "}
              UTC
            </Typography>
            <Typography variant="s1">
              Save a change analysis for this topic. Version comparisons show
              associations, not proof of cause.
            </Typography>
            {error && (
              <Alert severity="error">
                Could not start this analysis. Check access and retry.
              </Alert>
            )}
          </Stack>
        </DialogContent>
        <DialogActions>
          <Button color="inherit" disabled={busy} onClick={close}>
            Cancel
          </Button>
          <Button variant="contained" disabled={busy} onClick={confirm}>
            {busy ? "Starting…" : "Start analysis"}
          </Button>
        </DialogActions>
      </ClosableDialog>
    </>
  );
}
TopicWhyButton.propTypes = {
  projectId: PropTypes.string.isRequired,
  topicId: PropTypes.string.isRequired,
  lens: PropTypes.string.isRequired,
  start: PropTypes.string,
  end: PropTypes.string,
  measure: PropTypes.string.isRequired,
  name: PropTypes.string,
  runId: PropTypes.string,
  filters: PropTypes.array,
  cohort: PropTypes.string,
};
