import React, { useEffect, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  Chip,
  CircularProgress,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { useMutation, useQuery } from "@tanstack/react-query";
import { useWatch } from "react-hook-form";
import axios, { endpoints } from "src/utils/axios";
import Iconify from "src/components/iconify";
import { FormSearchSelectFieldState } from "src/components/FromSearchSelectField";
import { postTraceRun } from "src/api/develop/trace-runs";
import RunCardShell from "./RunCardShell";
import { useExperimentForm } from "./ExperimentFormContext";
import { DEFAULT_TRACES } from "./experimentFormValues";
import { InfoTip } from "./RunFromCodeParts";
import {
  DEFAULT_WINDOW,
  TRACE_MATCH_KEY,
  WINDOW_OPTIONS,
  filterLabel,
  traceRunBody,
  traceRunLine,
  tracesIssues,
} from "./linkedTracesModel";

const FIELD_W = 220;
const Label = ({ children, tip }) => (
  <Stack
    direction="row"
    alignItems="center"
    gap={0.5}
    sx={{ width: 176, flexShrink: 0 }}
  >
    <Typography typography="s2" color="text.secondary">
      {children}
    </Typography>
    {tip ? <InfoTip title={tip} /> : null}
  </Stack>
);
Label.propTypes = { children: PropTypes.node, tip: PropTypes.string };

const Row = ({ label, tip, children }) => (
  <Stack direction="row" alignItems="center" gap={1} sx={{ minWidth: 0 }}>
    <Label tip={tip}>{label}</Label>
    <Stack
      direction="row"
      alignItems="center"
      gap={1}
      flexWrap="wrap"
      sx={{ minWidth: 0, flex: 1 }}
    >
      {children}
    </Stack>
  </Stack>
);
Row.propTypes = {
  label: PropTypes.string,
  tip: PropTypes.string,
  children: PropTypes.node,
};

const Pick = ({ value, options, onChange, label, width = FIELD_W }) => (
  <Box sx={{ width, flexShrink: 0 }}>
    <FormSearchSelectFieldState
      size="small"
      fullWidth
      label={label}
      value={value ?? ""}
      options={options}
      showClear={false}
      onChange={(e) => onChange(e?.target?.value ?? e)}
      sx={{ bgcolor: "background.paper" }}
    />
  </Box>
);
Pick.propTypes = {
  value: PropTypes.any,
  options: PropTypes.array.isRequired,
  onChange: PropTypes.func.isRequired,
  label: PropTypes.string,
  width: PropTypes.number,
};

/**
 * Traces I already have: score traces already sent to an Observe project as
 * a run on this dataset, without running anything again. The server reads
 * the project's root spans and matches each to a row by the match key
 * (POST /model-hub/datasets/{id}/trace-runs/). The card previews the match
 * (nothing is created), then starts the run on request.
 *
 * Writes `${fieldPrefix}.traces` and `${fieldPrefix}._matchedRows` (the live
 * match count; not sent). Props are those of ExternalRunCard.
 */
const LinkedTracesCard = ({
  control,
  setValue,
  fieldPrefix,
  letters = [],
  onRemove,
  showErrors = false,
  error,
}) => {
  const { datasetId } = useExperimentForm();
  const traces =
    useWatch({ control, name: `${fieldPrefix}.traces` }) ?? DEFAULT_TRACES;
  const datasetVersionId = useWatch({ control, name: "datasetVersionId" });
  const evals = useWatch({ control, name: "userEvalMetrics" });
  const evaluatorMetricIds = (evals ?? []).map((m) => m?.id).filter(Boolean);
  const set = (key, value) =>
    setValue?.(`${fieldPrefix}.traces.${key}`, value, { shouldDirty: true });

  // Observe projects you can read.
  const { data: observe = [] } = useQuery({
    queryKey: ["tracer", "project-ids"],
    queryFn: () => axios.get(endpoints.project.listProjects()),
    select: (res) => res.data?.result?.projects ?? [],
    staleTime: 60 * 1000,
  });
  const projects = observe;
  const project = projects.find((p) => p.id === traces.project_id) ?? null;

  // Live match line: the server's preview, debounced. Creates nothing.
  const previewRun = useMutation({
    mutationFn: (body) => postTraceRun(datasetId, body),
  });
  const [result, setResult] = useState(null);
  const [previewError, setPreviewError] = useState(null);
  const previewBody =
    datasetId && datasetVersionId && traces.project_id
      ? traceRunBody({
          traces,
          datasetVersionId,
          evaluatorMetricIds,
          preview: true,
        })
      : null;
  // The window is a time window ending now: key the request on its choice.
  const requestKey = JSON.stringify(
    previewBody ? { ...previewBody, window: traces.window } : null,
  );
  useEffect(() => {
    if (!previewBody) {
      setResult(null);
      return undefined;
    }
    const t = setTimeout(() => {
      previewRun.mutate(previewBody, {
        onSuccess: (res) => {
          setPreviewError(null);
          setResult(res);
          setValue?.(`${fieldPrefix}._matchedRows`, res?.matched ?? 0);
          set("matched_count", res?.matched ?? 0);
        },
        onError: (e) => {
          setResult(null);
          setPreviewError(
            e?.response?.data?.result ??
              e?.response?.data?.message ??
              "Could not read the traces.",
          );
        },
      });
    }, 250);
    return () => clearTimeout(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [requestKey]);
  const line = traceRunLine(result);

  const startRun = useMutation({
    mutationFn: (body) => postTraceRun(datasetId, body),
  });
  const started = startRun.data?.run ?? null;
  const canStart =
    Boolean(previewBody) &&
    evaluatorMetricIds.length > 0 &&
    (line?.matched ?? 0) > 0 &&
    !startRun.isPending &&
    !started;

  const filters = Array.isArray(traces.filters) ? traces.filters : [];
  const [draftFilter, setDraftFilter] = useState(null);

  return (
    <RunCardShell
      icon={
        <Iconify
          icon="solar:plug-circle-linear"
          width={16}
          sx={{ color: "text.secondary" }}
        />
      }
      letters={letters}
      title="Traces I already have"
      typeLabel="Nothing runs again"
      onRemove={onRemove}
      error={showErrors ? error : null}
    >
      <Stack spacing={1}>
        <Row label="Project">
          <Pick
            value={traces.project_id}
            label="Project"
            options={projects.map((p) => ({ label: p.name, value: p.id }))}
            onChange={(v) => set("project_id", v)}
            width={300}
          />
        </Row>
        {project ? (
          <Row label="Which traces">
            <Stack spacing={0.75} sx={{ flex: 1 }}>
              <Stack direction="row" spacing={1} alignItems="center">
                <Pick
                  value={traces.window ?? DEFAULT_WINDOW}
                  label="Window"
                  options={WINDOW_OPTIONS}
                  onChange={(v) => set("window", v)}
                  width={160}
                />
                <Button
                  size="small"
                  data-testid="linked-add-filter"
                  startIcon={<Iconify icon="solar:add-linear" width={14} />}
                  sx={{ typography: "s2" }}
                  onClick={() =>
                    setDraftFilter({ key: "", op: "=", value: "" })
                  }
                  disabled={Boolean(draftFilter)}
                >
                  Filter
                </Button>
              </Stack>
              {filters.length ? (
                <Stack direction="row" spacing={0.5} flexWrap="wrap" useFlexGap>
                  {filters.map((f, i) => (
                    <Chip
                      key={`${filterLabel(f)}-${i}`}
                      size="small"
                      label={filterLabel(f)}
                      data-testid="linked-filter-chip"
                      onDelete={() =>
                        set(
                          "filters",
                          filters.filter((_, j) => j !== i),
                        )
                      }
                    />
                  ))}
                </Stack>
              ) : null}
              {draftFilter ? (
                <Stack
                  direction="row"
                  spacing={1}
                  alignItems="center"
                  data-testid="linked-filter-form"
                >
                  <TextField
                    size="small"
                    label="Attribute"
                    value={draftFilter.key}
                    onChange={(e) =>
                      setDraftFilter((d) => ({ ...d, key: e.target.value }))
                    }
                    sx={{ width: 170 }}
                  />
                  <Typography typography="s2">=</Typography>
                  <TextField
                    size="small"
                    label="Value"
                    value={draftFilter.value}
                    inputProps={{ "data-testid": "linked-filter-value" }}
                    onChange={(e) =>
                      setDraftFilter((d) => ({ ...d, value: e.target.value }))
                    }
                    sx={{ width: 150 }}
                  />
                  <Button
                    size="small"
                    variant="contained"
                    disabled={!draftFilter.key}
                    onClick={() => {
                      set("filters", [...filters, draftFilter]);
                      setDraftFilter(null);
                    }}
                  >
                    Add
                  </Button>
                  <Button size="small" onClick={() => setDraftFilter(null)}>
                    Cancel
                  </Button>
                </Stack>
              ) : null}
            </Stack>
          </Row>
        ) : null}
        <Row
          label="Match a trace to a row by"
          tip="The span attribute or metadata key that holds the row's example id (or its external id). Each trace becomes the result of the row it matches; a second trace for the same row becomes its next trial."
        >
          <TextField
            size="small"
            label="Key"
            value={traces.match?.key ?? TRACE_MATCH_KEY}
            inputProps={{ "data-testid": "linked-match-key" }}
            onChange={(e) =>
              set("match", { by: "metadata", key: e.target.value })
            }
            sx={{ width: FIELD_W }}
          />
        </Row>
        {project ? (
          <Stack
            direction="row"
            alignItems="center"
            gap={1}
            data-testid="linked-match-line"
            sx={{
              px: 1.25,
              py: 0.75,
              borderRadius: 0.5,
              bgcolor: "background.neutral",
              minHeight: 32,
            }}
          >
            {previewRun.isPending ? (
              <CircularProgress size={12} thickness={5} />
            ) : (
              <Iconify
                icon={
                  line?.matched
                    ? "solar:check-circle-linear"
                    : "solar:danger-circle-linear"
                }
                width={16}
                sx={{
                  color: line?.matched ? "status.success.fg" : "text.disabled",
                }}
              />
            )}
            {line ? (
              <Typography typography="s2" sx={{ minWidth: 0 }}>
                {line.head}
                {" · "}
                {line.unmatchedHead}
                {" · "}
                {line.tail}
              </Typography>
            ) : (
              <Typography typography="s2" color="text.secondary">
                {previewError ??
                  (previewBody
                    ? "Matching…"
                    : "Choose the dataset version to match traces to rows.")}
              </Typography>
            )}
          </Stack>
        ) : null}
        {project ? (
          <Stack direction="row" alignItems="center" gap={1}>
            <Button
              size="small"
              variant="contained"
              data-testid="linked-start"
              disabled={!canStart}
              onClick={() =>
                startRun.mutate(
                  traceRunBody({
                    traces,
                    datasetVersionId,
                    evaluatorMetricIds,
                    preview: false,
                  }),
                )
              }
            >
              Score these traces
            </Button>
            {started ? (
              <Typography typography="s2" data-testid="linked-started">
                Run started. Open it from the experiment runs.
              </Typography>
            ) : startRun.isError ? (
              <Typography typography="s2" color="error.main">
                Could not start the run.
              </Typography>
            ) : !evaluatorMetricIds.length ? (
              <Typography typography="s2" color="text.secondary">
                Add an evaluation to score the traces.
              </Typography>
            ) : null}
          </Stack>
        ) : null}
      </Stack>
    </RunCardShell>
  );
};

LinkedTracesCard.propTypes = {
  index: PropTypes.number,
  control: PropTypes.object,
  setValue: PropTypes.func,
  fieldPrefix: PropTypes.string,
  onRemove: PropTypes.func,
  letters: PropTypes.arrayOf(PropTypes.string),
  showErrors: PropTypes.bool,
  error: PropTypes.string,
  trials: PropTypes.number,
};

/** Stepper issues (stepIssues.js): a project, and at least one matched row. */
export const issues = (item) => tracesIssues(item);

export default LinkedTracesCard;
