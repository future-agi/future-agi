import React, { lazy, Suspense, useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import ClosableDialog from "src/components/custom-dialog/closable-dialog";
import { useNavigate, useSearchParams } from "react-router-dom";
import {
  Alert,
  Box,
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import axios, { endpoints } from "src/utils/axios";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { useRunUnits } from "../useRunUnits";
import { useTopicSessions } from "../api/topicSessionsApi";
import { useSaveTopicAlert } from "../api/alertsApi";
import {
  formatCount,
  formatPercent,
} from "src/sections/projects/Insights/insightsFormat";
import { CLOSE_LOOP_ID, CreateEvalStep, StepTile } from "./CloseLoop";
import { useEvalStep, evalQuestion } from "./closeLoopApi";

const ObserveHandoff = lazy(
  () => import("src/sections/simulate/environments/evidence/ObserveHandoff"),
);
const COLUMNS = [
  { col_name: "input", data_type: "json", span_field: "input" },
  { col_name: "output", data_type: "json", span_field: "output" },
  { col_name: "model", data_type: "text", span_field: "model" },
];
const UUID = /^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$/i;
const FAILED = new Set([
  "escalated",
  "unresolved",
  "abandoned",
  "partially_resolved",
  "partial",
]);
const LIMIT = 50;

export function caseIds(rows, topicId, live) {
  const ids = new Set();
  for (const row of rows ?? []) {
    if (!live && row.category_id !== topicId && row.sub_category_id !== topicId)
      continue;
    if (!FAILED.has(live ? row.outcome : row.facets?.outcome)) continue;
    const id = row.unit_id;
    if (UUID.test(id)) ids.add(id);
    if (ids.size === LIMIT) break;
  }
  return [...ids];
}

export default function TopicFixPlan({
  projectId,
  topic,
  lens,
  run,
  sample,
  unit = "sessions",
  window,
  goal,
  alert,
  basic = false,
  askDenied,
  onEval,
}) {
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();
  const canRun = useCanStartRuns();
  const { user } = useSafeAuthContext();
  const card = useRef(null);
  const simulator = useRef(null);
  const live = !run;
  const filtered = live && Boolean(window?.filters?.length);
  const targetMeasure = basic ? "error_share" : "resolution_rate";
  const alarm = alert?.measure === targetMeasure ? alert : null;
  const [active, setActive] = useState(
    params.get("action") === "simulate" ? "simulate" : null,
  );
  const [handoff, setHandoff] = useState(null);
  const [name, setName] = useState(() =>
    `${topic.name} · Review cases`.slice(0, 170),
  );
  const [threshold, setThreshold] = useState(() =>
    String(
      Math.round(100 * (alarm?.threshold ?? (basic ? 0.05 : goal ?? 0.9))),
    ),
  );
  const [recipient, setRecipient] = useState(user?.email ?? "");
  const [error, setError] = useState(null);
  const [pending, setPending] = useState(false);
  const [created, setCreated] = useState(null);
  const mounted = useRef(true);
  const step = useEvalStep({
    projectId,
    question: evalQuestion(topic.name),
    run,
    enabled: canRun && !live && !askDenied,
  });
  const saveAlert = useSaveTopicAlert();
  const picking = canRun && (active === "dataset" || active === "simulate");
  const saved = useRunUnits(run?.id, { enabled: picking && !live });
  const fresh = useTopicSessions(projectId, topic.id, {
    ...window,
    kind: "ended_badly",
    page_size: LIMIT,
    enabled: picking && live,
  });
  const read = live ? fresh : saved;
  const ids = caseIds(live ? fresh.data?.rows : saved.data, topic.id, live);
  const sampleRate = live
    ? topic.outcomes?.resolved
    : topic.stats?.outcomes?.resolved;
  const total = live ? topic.sessions : topic.stats?.count;
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  useEffect(() => {
    if (params.get("action") === "fix" || params.get("action") === "simulate") {
      card.current?.scrollIntoView?.({ block: "center" });
      card.current?.focus?.({ preventScroll: true });
    }
  }, [params]);
  if (!canRun) return null;
  const close = () => {
    if (pending) return;
    setError(null);
    setActive(null);
    if (params.get("action") === "simulate") {
      const next = new URLSearchParams(params);
      next.delete("action");
      setParams(next, { replace: true });
    }
  };
  const title = {
    dataset: "Build dataset",
    simulate: "Simulate fix",
    watch: "Watch after release",
  }[active];
  const value = Number(threshold);
  const disabled =
    pending ||
    (picking && (read.isLoading || read.isError || !ids.length)) ||
    (active === "dataset" && !name.trim()) ||
    (active === "watch" &&
      (!Number.isFinite(value) ||
        value <= 0 ||
        value > 100 ||
        !recipient.trim()));
  const submit = async () => {
    if (disabled) return;
    if (active === "simulate") {
      setHandoff(ids);
      close();
      return;
    }
    setPending(true);
    setError(null);
    try {
      if (active === "dataset") {
        const response = await axios.post(endpoints.project.addNewDataset, {
          project: projectId,
          new_dataset_name: name.trim(),
          mapping_config: COLUMNS,
          ...(unit === "sessions" ? { session_ids: ids } : { trace_ids: ids }),
        });
        const id =
          response.data?.result?.dataset_id ?? response.data?.result?.datasetId;
        if (!id) throw new Error("No dataset");
        if (!mounted.current) return;
        setCreated(id);
        enqueueSnackbar("Dataset created. Check row processing in Datasets.", {
          variant: "success",
        });
      } else if (active === "watch" && !filtered) {
        const result = await saveAlert.mutateAsync({
          body: {
            project_id: projectId,
            topic_id: topic.id,
            lens,
            kind: basic ? "measure_above" : "measure_below",
            measure: targetMeasure,
            threshold: value / 100,
            emails: [recipient.trim()],
          },
        });
        if (!result?.alert?.id) throw new Error("No alert");
        if (!mounted.current) return;
        enqueueSnackbar("Topic alert saved", { variant: "success" });
      }
      setActive(null);
    } catch {
      if (mounted.current)
        setError("Could not save. Check permissions and the selected data.");
    } finally {
      if (mounted.current) setPending(false);
    }
  };
  return (
    <Stack
      component="section"
      aria-label="Close the loop"
      id={CLOSE_LOOP_ID}
      ref={card}
      tabIndex={-1}
      spacing={1.5}
      sx={{
        m: 2,
        p: 2,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        outline: "none",
      }}
    >
      <Stack direction="row" alignItems="center" flexWrap="wrap" gap={1}>
        <Typography variant="m3" component="h3" fontWeight={600}>
          Close the loop
        </Typography>
        {!basic && Number.isFinite(sampleRate) && total > 0 && (
          <Typography variant="s1" color="text.secondary">
            {formatPercent(sampleRate / total)} resolved
            {Number.isFinite(goal) ? ` · goal ${formatPercent(goal)}` : ""}
          </Typography>
        )}
      </Stack>
      <Box
        sx={{
          display: "grid",
          gridTemplateColumns: "repeat(auto-fit,minmax(min(100%,220px),1fr))",
          gridAutoRows: "1fr",
          alignItems: "stretch",
          gap: 1,
        }}
      >
        {!askDenied && onEval && (
          <StepTile
            n={1}
            title="Create eval"
            meta="Review in Ask"
            tip="Review a question over this topic’s sessions in Ask."
            onClick={onEval}
          />
        )}
        <StepTile
          n={2}
          title={created ? "Open dataset" : "Build dataset"}
          meta={created ? "Check processing" : "Review failed cases"}
          tip={
            created
              ? "Open the dataset to check row processing."
              : "Review failed cases before creating a dataset."
          }
          onClick={() =>
            created
              ? navigate(`/dashboard/develop/${created}?tab=data`)
              : setActive("dataset")
          }
        />
        <StepTile
          ref={simulator}
          n={3}
          title="Simulate fix"
          meta="Use an environment"
          tip="Review failed cases before choosing an environment."
          onClick={() => setActive("simulate")}
        />
        {live ? (
          <StepTile
            n={4}
            title="Watch after release"
            unavailable={filtered}
            tip={
              filtered
                ? "Alerts watch the whole topic. Clear filters to create one."
                : "Review the threshold and recipient before saving an alert."
            }
            meta={
              filtered
                ? "Whole topic only"
                : alarm
                  ? "Manage alert"
                  : basic
                    ? "Set an error alert"
                    : "Set a resolution alert"
            }
            onClick={() => setActive("watch")}
          />
        ) : (
          !askDenied && (
            <CreateEvalStep
              n={4}
              title="Watch after release"
              projectId={projectId}
              topic={topic}
              run={run}
              sample={sample}
              step={step}
            />
          )
        )}
      </Box>
      {handoff && (
        <Suspense fallback={null}>
          <ObserveHandoff
            anchorEl={simulator.current}
            projectId={projectId}
            kind={unit === "sessions" ? "session" : "trace"}
            ids={handoff}
            onClose={() => setHandoff(null)}
          />
        </Suspense>
      )}
      <ClosableDialog
        open={Boolean(active)}
        onClose={close}
        aria-labelledby="topic-step"
        fullWidth
        maxWidth="xs"
      >
        <DialogTitle id="topic-step">{title}</DialogTitle>
        <DialogContent>
          <Stack spacing={2} pt={0.5}>
            <Typography variant="m3" sx={{ overflowWrap: "anywhere" }}>
              {topic.name}
            </Typography>
            {picking &&
              (read.isError ? (
                <Alert
                  severity="error"
                  action={<Button onClick={() => read.refetch()}>Retry</Button>}
                >
                  Could not load cases.
                </Alert>
              ) : read.isLoading ? (
                <Typography variant="s1">Loading cases…</Typography>
              ) : ids.length ? (
                <Typography variant="s1">
                  {formatCount(ids.length)} selected {unit} · up to {LIMIT}{" "}
                  failed or escalated cases
                </Typography>
              ) : (
                <Alert severity="info">No eligible cases in this window.</Alert>
              ))}
            {active === "dataset" && (
              <>
                <TextField
                  label="Dataset name"
                  size="small"
                  value={name}
                  inputProps={{ maxLength: 170 }}
                  onChange={(e) => setName(e.target.value)}
                />
                <Typography variant="s1" color="text.secondary">
                  Copy root inputs, outputs and model names into this workspace.
                </Typography>
              </>
            )}
            {active === "simulate" && (
              <Typography variant="s1" color="text.secondary">
                Choose an environment to create scenarios from these
                conversations. Exact playback requires recorded tool responses
                and a replay engine.
              </Typography>
            )}
            {active === "watch" && (
              <>
                <TextField
                  label={
                    basic ? "Error rate above (%)" : "Resolution below (%)"
                  }
                  type="number"
                  size="small"
                  value={threshold}
                  inputProps={{ min: 1, max: 100 }}
                  onChange={(e) => setThreshold(e.target.value)}
                />
                <TextField
                  label="Email recipient"
                  type="email"
                  size="small"
                  value={recipient}
                  onChange={(e) => setRecipient(e.target.value)}
                />
                <Typography variant="s1" color="text.secondary">
                  Watch future readings. Saving updates any existing alert for
                  this condition.
                </Typography>
              </>
            )}
            {error && <Alert severity="error">{error}</Alert>}
          </Stack>
        </DialogContent>
        <DialogActions>
          <Button disabled={pending} onClick={close} color="inherit">
            Cancel
          </Button>
          <Button variant="contained" disabled={disabled} onClick={submit}>
            {pending
              ? "Saving…"
              : active === "dataset"
                ? "Create dataset"
                : active === "simulate"
                  ? "Choose environment"
                  : "Save alert"}
          </Button>
        </DialogActions>
      </ClosableDialog>
    </Stack>
  );
}
TopicFixPlan.propTypes = {
  projectId: PropTypes.string.isRequired,
  topic: PropTypes.object.isRequired,
  lens: PropTypes.string.isRequired,
  run: PropTypes.object,
  sample: PropTypes.object,
  unit: PropTypes.string,
  window: PropTypes.object,
  goal: PropTypes.number,
  alert: PropTypes.object,
  basic: PropTypes.bool,
  askDenied: PropTypes.bool,
  onEval: PropTypes.func,
};
