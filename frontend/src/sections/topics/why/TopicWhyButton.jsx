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
import { MEASURES } from "../explore/measures";
import { releaseCompareRequest } from "./whyEntry";
import { startExplanation, useWhyInTopics, whyListKeys } from "./whyList";

const DAY = 86400000;
const LIMIT = 42 * DAY;
// Two stretches of a topic's days set against each other may reach further,
// as the server takes them: 30 days and the 30 before them.
const STRETCHES_LIMIT = 60 * DAY;

// The two stretches meet when one ends this near the other's start.
const MEET = 60000;

// Where the days before the range start, when the page compares the range with
// them (`compare`, as the topic read names it: {mode, start, end}); null with
// no compare, or one that does not reach the range: a day against the same day
// last week leaves the days between out, and a question can't.
function daysBefore(compare, lower) {
  if (!compare || compare.mode === "none") return null;
  const from = Date.parse(compare.start);
  const to = Date.parse(compare.end);
  return from < lower && Math.abs(to - lower) < MEET ? from : null;
}

/**
 * The question a topic's page asks about its measure: what set the range
 * apart from the days it is compared with (`compare`), read across the time
 * they meet (`split_at`), so the change explained is the one the page shows;
 * a release it is compared with is asked about as the release. With no
 * compare, or one that does not reach the range or is too long to read with
 * it, what moved the number most inside the range. Null for a range that can't be read.
 */
export function topicWhyBody({
  projectId,
  topicId,
  lens,
  measure,
  runId,
  filters,
  start,
  end,
  compare = null,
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
  // The server takes no filters around a release.
  const release = compare?.mode === "release" && compare.marker?.id;
  if (release && !runId && !filters?.length)
    return releaseCompareRequest({
      projectId,
      topicId,
      lens,
      measure,
      markerId: compare.marker.id,
      start,
      end,
    });
  const before = runId || release ? null : daysBefore(compare, lower);
  const from =
    before !== null && upper - before <= STRETCHES_LIMIT ? before : lower;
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
    start: new Date(from).toISOString(),
    end: new Date(upper).toISOString(),
    ...(from < lower ? { split_at: new Date(lower).toISOString() } : {}),
    bucket: upper - from < 3 * DAY ? "hour" : "day",
  };
}

const day = (time) => new Date(time).toISOString().slice(0, 10);
const daysOf = (from, to) => `${day(from)} – ${day(Date.parse(to) - 1)}`;

// The days a question reads, as the dialog says them: "2026-12-16 –
// 2026-12-22 UTC, against 2026-12-09 – 2026-12-15".
function askedDays(body, compare) {
  if (body.compare === "before_marker")
    return `${daysOf(body.start, body.end)} UTC, against the days before ${compare?.marker?.name || "the release"}`;
  if (!body.split_at) return `${daysOf(body.start, body.end)} UTC`;
  return `${daysOf(body.split_at, body.end)} UTC, against ${daysOf(body.start, body.split_at)}`;
}

// The measure a question asks about, by the name the topic's page gives it.
const askedMeasure = (id) =>
  id.startsWith("eval:")
    ? "Selected evaluation"
    : MEASURES.find((item) => item.id === id)?.label ?? id.replaceAll("_", " ");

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
    compare: props.compare,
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
              {askedMeasure(measure)} ·{" "}
              {runId
                ? "this topic's sessions in the report"
                : "this topic's sessions"}
              {props.filters?.length
                ? ` · ${props.filters.length} active filter${props.filters.length === 1 ? "" : "s"}`
                : ""}
            </Typography>
            <Typography variant="s1" color="text.secondary">
              {askedDays(body, props.compare)}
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
  // What the page compares the range with, as the topic read names it.
  compare: PropTypes.shape({
    mode: PropTypes.string,
    start: PropTypes.string,
    end: PropTypes.string,
    marker: PropTypes.object,
  }),
};
