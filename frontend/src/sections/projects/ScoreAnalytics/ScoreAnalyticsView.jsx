import React, { useEffect, useMemo, useState } from "react";
import { useParams } from "react-router-dom";
import { Box, MenuItem, Stack, TextField, Typography } from "@mui/material";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import ContentSkeleton from "src/components/content-skeleton";
import { useScoreAnalytics } from "src/api/project/score-analytics";
import { useUrlState } from "src/routes/hooks/use-url-state";
import DateTimeRangePicker from "src/sections/projects/DateTimeRangePicker";
import { getDefaultObserveListDateRangeForMode } from "../dateRangeDefaults";
import { useObserveUrlDateFilter } from "../LLMTracing/useLLMTracingFilters";
import DistributionPanel from "./DistributionPanel";
import TrendPanel from "./TrendPanel";
import AgreementPanel from "./AgreementPanel";
import { toApiWindow } from "./scoreAnalyticsCharts";

// Matches model_hub ScoreSource.
const SOURCES = [
  { value: "", label: "All sources" },
  { value: "human", label: "Human" },
  { value: "api", label: "API" },
  { value: "auto", label: "Auto" },
  { value: "imported", label: "Imported" },
  { value: "end_user", label: "End user" },
];

const errorText = (error) =>
  (typeof error?.result === "string" ? error.result : null) ??
  error?.detail ??
  error?.message ??
  "Annotation scores could not be loaded.";

function ScoreAnalyticsReport({ observeId }) {
  const [scoreId, setScoreId] = useUrlState("score", "");
  const [compareId, setCompareId] = useUrlState("compare", "");
  const [source, setSource, clearSource] = useUrlState("source", "");
  const defaultDate = useMemo(
    () => getDefaultObserveListDateRangeForMode(false),
    [],
  );
  const [{ dateFilter, dateOption }, setDate] = useObserveUrlDateFilter(
    "scoreDateFilter",
    defaultDate,
  );
  // The labels list arrives with every report; remember it so the pickers
  // stay filled while a new selection loads.
  const [labels, setLabels] = useState([]);

  const selected = scoreId || labels[0]?.id || "";
  const params = useMemo(() => {
    const next = { ...toApiWindow(dateFilter) };
    if (selected) next.label_id = selected;
    if (selected && compareId && compareId !== selected)
      next.compare_label_id = compareId;
    if (source) next.score_source = source;
    return next;
  }, [dateFilter, selected, compareId, source]);

  const { data, isLoading, isError, error, refetch, isFetching } =
    useScoreAnalytics(observeId, params) ?? {};

  useEffect(() => {
    if (data?.labels) setLabels(data.labels);
  }, [data?.labels]);

  // A score or comparison id the project doesn't have (deleted, or a link
  // from another project) is dropped, so the pickers stay usable.
  const notFound =
    isError && (error?.statusCode === 404 || error?.code === "not_found");
  useEffect(() => {
    const known = data?.labels;
    if (known) {
      if (scoreId && !known.some((l) => l.id === scoreId)) setScoreId("");
      if (compareId && !known.some((l) => l.id === compareId)) setCompareId("");
    } else if (notFound) {
      if (scoreId || compareId) {
        setScoreId("");
        setCompareId("");
      } else if (labels.length) {
        setLabels([]);
      }
    }
  }, [
    data?.labels,
    notFound,
    scoreId,
    compareId,
    labels.length,
    setScoreId,
    setCompareId,
  ]);

  const knownLabels = data?.labels ?? labels;
  const label = knownLabels.find((item) => item.id === selected);

  let body;
  if (isLoading && !data) {
    body = <ContentSkeleton variant="panel" label="Loading annotation scores" />;
  } else if (isError) {
    body = (
      <ErrorState
        title="Annotation scores could not be loaded"
        detail={errorText(error)}
        onRetry={refetch}
        retrying={isFetching}
      />
    );
  } else if (!knownLabels.length) {
    body = (
      <EmptyState
        icon="solar:chart-2-linear"
        title="No scores in this project yet"
        description="Annotate traces, spans or sessions, or send scores from the API, to see how they spread, trend and agree."
      />
    );
  } else if (data?.distribution && label) {
    body = (
      <Stack gap={1.5}>
        {data.distribution.categories_truncated && (
          <Typography variant="body2" color="text.secondary">
            Only the {data.distribution.categories?.length ?? 0} most frequent
            values are shown; rarer values are left out.
          </Typography>
        )}
        <DistributionPanel distribution={data.distribution} />
        <TrendPanel trend={data.trend ?? []} kind={data.distribution.kind} />
        <AgreementPanel
          label={data.distribution.label}
          agreement={data.agreement}
        />
      </Stack>
    );
  } else {
    body = <ContentSkeleton variant="panel" label="Loading annotation scores" />;
  }

  return (
    <Box sx={{ p: 1.5, overflow: "auto", height: 1 }}>
      <Stack
        direction="row"
        gap={1}
        alignItems="center"
        flexWrap="wrap"
        sx={{ mb: 1.5 }}
      >
        <TextField
          select
          size="small"
          label="Score"
          value={knownLabels.some((l) => l.id === selected) ? selected : ""}
          onChange={(event) => {
            setScoreId(event.target.value);
            if (event.target.value === compareId) setCompareId("");
          }}
          sx={{ minWidth: 200 }}
          disabled={!knownLabels.length}
        >
          {knownLabels.map((item) => (
            <MenuItem key={item.id} value={item.id}>
              {item.name}
            </MenuItem>
          ))}
        </TextField>
        <TextField
          select
          size="small"
          label="Compare with"
          value={knownLabels.some((l) => l.id === compareId) ? compareId : ""}
          onChange={(event) => setCompareId(event.target.value)}
          sx={{ minWidth: 200 }}
          disabled={knownLabels.length < 2}
          SelectProps={{ displayEmpty: true }}
          InputLabelProps={{ shrink: true }}
        >
          <MenuItem value="">No comparison</MenuItem>
          {knownLabels
            .filter((item) => item.id !== selected)
            .map((item) => (
              <MenuItem key={item.id} value={item.id}>
                {item.name}
              </MenuItem>
            ))}
        </TextField>
        <TextField
          select
          size="small"
          label="Source"
          value={source}
          onChange={(event) =>
            event.target.value ? setSource(event.target.value) : clearSource()
          }
          sx={{ minWidth: 160 }}
          SelectProps={{ displayEmpty: true }}
          InputLabelProps={{ shrink: true }}
        >
          {SOURCES.map((item) => (
            <MenuItem key={item.value} value={item.value}>
              {item.label}
            </MenuItem>
          ))}
        </TextField>
        <DateTimeRangePicker
          dateFilter={dateFilter}
          dateOption={dateOption}
          setDateOption={(option) =>
            setDate((current) => ({ ...current, dateOption: option }))
          }
          setParentDateFilter={(filter) =>
            setDate((current) => ({ ...current, dateFilter: filter }))
          }
        />
      </Stack>
      <Typography
        variant="body2"
        color="text.secondary"
        component="p"
        sx={{ mb: 1.5 }}
      >
        Unfiltered: the Observe filters do not apply here. Charts cover every
        score in the date range, narrowed only by the score and source picked
        above.
      </Typography>
      {data?.labels_truncated && (
        <Typography
          variant="body2"
          color="text.secondary"
          component="p"
          sx={{ mb: 1.5 }}
        >
          Only the first {knownLabels.length} score names are listed.
        </Typography>
      )}
      {body}
    </Box>
  );
}

export default function ScoreAnalyticsView() {
  const { observeId } = useParams();
  return <ScoreAnalyticsReport key={observeId} observeId={observeId} />;
}
