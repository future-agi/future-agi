import React, { useCallback, useEffect, useMemo, useState } from "react";
import PropTypes from "prop-types";
import { Link as RouterLink, useLocation, useParams } from "react-router-dom";
import { Box, Link, MenuItem, Stack, TextField } from "@mui/material";
import ErrorState from "src/components/error-state";
import ContentSkeleton from "src/components/content-skeleton";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import {
  useScoreAnalytics,
  useScoreOverview,
} from "src/api/project/score-analytics";
import { useUrlState } from "src/routes/hooks/use-url-state";
import DateRangePill from "../LLMTracing/DateRangePill";
import { observePresetDateFilter } from "../timeWindowPresets";
import { useObserveUrlDateFilter } from "../LLMTracing/useLLMTracingFilters";
import { NoScoresHere, NoScoresYet, TooManyScores } from "./NoScores";
import OneScore from "./OneScore";
import ScoresOverview, { OverviewLead } from "./ScoresOverview";
import { toApiWindow } from "./scoreBars";
import { FOCUS_SX, TEXT_LINK_SX } from "./scoreParts";

// The Annotation scores tab: all scores of the project, or the one named in
// the address (?score=, with ?compare= set against another). The source and
// the dates are in the address too, so a link shows what its sender saw.

// Matches model_hub ScoreSource.
const SOURCES = [
  { value: "", label: "Everyone" },
  { value: "human", label: "People" },
  { value: "end_user", label: "End users" },
  { value: "api", label: "API" },
  { value: "auto", label: "Automatic" },
  { value: "imported", label: "Imported" },
];
// Scores come in more slowly than traces: a month by default, so there is
// something to see and an equally long month to set it against.
const DEFAULT_RANGE = "30D";

const errorText = (error) =>
  (typeof error?.result === "string" ? error.result : null) ??
  error?.detail ??
  error?.message ??
  "Annotation scores could not be loaded.";

const isNotFound = (error) =>
  error?.statusCode === 404 || error?.code === "not_found";

const timeZone = () => {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
  } catch {
    return "UTC";
  }
};

function Controls({
  source,
  setSource,
  clearSource,
  dateFilter,
  dateOption,
  setDate,
}) {
  const sourceLabel =
    SOURCES.find((item) => item.value === source)?.label ?? source;
  return (
    <Stack direction="row" gap={1} alignItems="center" flexWrap="wrap">
      <TextField
        select
        size="small"
        value={source}
        onChange={(event) =>
          event.target.value ? setSource(event.target.value) : clearSource()
        }
        sx={{ minWidth: 150 }}
        SelectProps={{
          displayEmpty: true,
          SelectDisplayProps: { "aria-label": `Given by: ${sourceLabel}` },
          renderValue: () => (
            <>
              <Box component="span" sx={{ color: "text.tertiary" }}>
                Given by
              </Box>{" "}
              {sourceLabel}
            </>
          ),
        }}
      >
        {SOURCES.map((item) => (
          <MenuItem key={item.value} value={item.value}>
            {item.label}
          </MenuItem>
        ))}
      </TextField>
      <DateRangePill
        dateFilter={{ dateFilter, dateOption }}
        setDateFilter={setDate}
        sx={{ height: 28 }}
      />
      <CustomTooltip
        show
        title="Dates here are when a score was given, not when its trace ran. The filters of the Trace list do not apply."
      >
        <Box
          component="span"
          tabIndex={0}
          role="img"
          aria-label="Dates here are when a score was given, not when its trace ran. The filters of the Trace list do not apply."
          sx={{ display: "inline-flex", color: "text.tertiary", ...FOCUS_SX }}
        >
          <Iconify icon="solar:info-circle-linear" width={14} />
        </Box>
      </CustomTooltip>
    </Stack>
  );
}
Controls.propTypes = {
  source: PropTypes.string,
  setSource: PropTypes.func.isRequired,
  clearSource: PropTypes.func.isRequired,
  dateFilter: PropTypes.array,
  dateOption: PropTypes.string,
  setDate: PropTypes.func.isRequired,
};

function ScoresPage({ observeId }) {
  const { pathname, search } = useLocation();
  const [scoreId, , clearScore] = useUrlState("score", "");
  const [compareId, setCompareId, clearCompare] = useUrlState("compare", "");
  const [source, setSource, clearSource] = useUrlState("source", "");
  const defaultDate = useMemo(
    () => ({
      dateFilter: observePresetDateFilter(DEFAULT_RANGE),
      dateOption: DEFAULT_RANGE,
    }),
    [],
  );
  const [{ dateFilter, dateOption }, setDate] = useObserveUrlDateFilter(
    "scoreDateFilter",
    defaultDate,
  );
  const isOne = Boolean(scoreId);

  const shared = useMemo(
    () => ({
      ...toApiWindow(dateFilter),
      ...(source && { score_source: source }),
    }),
    [dateFilter, source],
  );
  const oneParams = useMemo(
    () => ({
      ...shared,
      label_id: scoreId,
      timezone: timeZone(),
      ...(compareId &&
        compareId !== scoreId && { compare_label_id: compareId }),
    }),
    [shared, scoreId, compareId],
  );
  const overviewQuery =
    useScoreOverview(observeId, shared, { enabled: !isOne }) ?? {};
  const oneQuery =
    useScoreAnalytics(observeId, oneParams, { enabled: isOne }) ?? {};
  const { data, isLoading, isError, error, refetch, isFetching } = isOne
    ? oneQuery
    : overviewQuery;

  // A score or comparison the project doesn't have (deleted, or a link from
  // another project) is dropped: the page falls back to what there is.
  const [missing, setMissing] = useState(false);
  const notFound = isOne && isError && isNotFound(error);
  useEffect(() => {
    if (!notFound) return;
    if (compareId) {
      clearCompare();
      return;
    }
    clearScore();
    setMissing(true);
  }, [notFound, compareId, clearCompare, clearScore]);

  // All scores of the project and each of them keep the source and the dates.
  const hrefWith = useCallback(
    (id) => {
      const params = new URLSearchParams(search);
      params.delete("compare");
      if (id) params.set("score", id);
      else params.delete("score");
      const query = params.toString();
      return query ? `${pathname}?${query}` : pathname;
    },
    [pathname, search],
  );

  const setRange = useCallback(
    (range) =>
      setDate((current) => ({
        ...current,
        dateFilter: range,
        dateOption: "Custom",
      })),
    [setDate],
  );

  // Placeholder data of the score shown before is not this score's.
  const report =
    isOne && data?.distribution?.label?.id === scoreId ? data : null;
  const overview = !isOne && data?.scores ? data : null;
  const isNew =
    overview !== null &&
    !overview.scores.length &&
    !overview.last_at &&
    !source;

  let lead = null;
  let body;
  if (isError && error?.code === "too_many_scores") {
    body = (
      <TooManyScores
        detail={errorText(error)}
        dateFilter={dateFilter}
        onRange={setRange}
      />
    );
  } else if (isError && !notFound) {
    body = (
      <ErrorState
        title="Annotation scores could not be loaded"
        detail={errorText(error)}
        onRetry={refetch}
        retrying={isFetching}
      />
    );
  } else if (isOne && report) {
    body = report.distribution.n ? (
      <OneScore
        projectId={observeId}
        report={report}
        source={source}
        labels={report.labels}
        compareId={compareId}
        onCompare={(id) => (id ? setCompareId(id) : clearCompare())}
      />
    ) : (
      <NoScoresHere
        name={report.distribution.label.name}
        source={source}
        lastAt={report.details?.last_at}
        dateFilter={dateFilter}
        onRange={setRange}
        onClearSource={clearSource}
      />
    );
  } else if (overview) {
    if (overview.scores.length) {
      lead = <OverviewLead overview={overview} />;
      body = <ScoresOverview overview={overview} scoreHref={hrefWith} />;
    } else if (isNew) {
      body = <NoScoresYet projectId={observeId} />;
    } else {
      body = (
        <NoScoresHere
          source={source}
          lastAt={overview.last_at}
          countedFrom={overview.counted_from}
          dateFilter={dateFilter}
          onRange={setRange}
          onClearSource={clearSource}
        />
      );
    }
  } else {
    body = (
      <ContentSkeleton variant="panel" label="Loading annotation scores" />
    );
  }

  const name =
    report?.distribution.label.name ??
    data?.labels?.find((label) => label.id === scoreId)?.name;
  const crumb = isOne && (
    <Stack
      component="nav"
      aria-label="Annotation scores"
      direction="row"
      gap={0.75}
      alignItems="center"
      sx={{ fontSize: 13, lineHeight: "20px", minWidth: 0 }}
    >
      <Link
        component={RouterLink}
        to={hrefWith("")}
        sx={{
          ...TEXT_LINK_SX,
          color: "text.secondary",
          whiteSpace: "nowrap",
          textDecoration: "none",
          "&:hover": { textDecoration: "underline" },
        }}
      >
        Annotation scores
      </Link>
      <Box component="span" aria-hidden sx={{ color: "text.disabled" }}>
        /
      </Box>
      <Box
        component="span"
        aria-current="page"
        sx={{
          fontWeight: 600,
          overflow: "hidden",
          textOverflow: "ellipsis",
          whiteSpace: "nowrap",
        }}
      >
        {name ?? "…"}
      </Box>
    </Stack>
  );

  return (
    <Box sx={{ p: { xs: 1.5, md: 2 }, overflow: "auto", height: 1 }}>
      <Box sx={{ maxWidth: 1280 }}>
        <Stack
          direction="row"
          gap={1.5}
          alignItems="flex-start"
          justifyContent="space-between"
          flexWrap="wrap"
          sx={{ mb: 2 }}
        >
          <Box sx={{ flex: "1 1 320px", minWidth: 0 }}>
            {crumb || lead}
            {!isOne && missing && (
              <Box
                role="status"
                sx={{
                  fontSize: 12,
                  lineHeight: "18px",
                  color: "text.secondary",
                }}
              >
                That score is not in this project. These are the ones that are.
              </Box>
            )}
          </Box>
          {/* Nothing to narrow down where there is no score at any time. */}
          {!isNew && (
            <Controls
              source={source}
              setSource={setSource}
              clearSource={clearSource}
              dateFilter={dateFilter}
              dateOption={dateOption}
              setDate={setDate}
            />
          )}
        </Stack>
        <Box
          aria-busy={isFetching && !isLoading ? "true" : undefined}
          sx={{
            transition: "opacity 150ms",
            opacity: isFetching && !isLoading ? 0.6 : 1,
          }}
        >
          {body}
        </Box>
      </Box>
    </Box>
  );
}

ScoresPage.propTypes = { observeId: PropTypes.string };

export default function ScoreAnalyticsView() {
  const { observeId } = useParams();
  return <ScoresPage key={observeId} observeId={observeId} />;
}
