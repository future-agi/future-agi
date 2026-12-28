import React, {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import { Helmet } from "react-helmet-async";
import {
  useLocation,
  useNavigate,
  useNavigationType,
  useParams,
} from "react-router-dom";
import { Box, Stack } from "@mui/material";
import { useQueryClient } from "@tanstack/react-query";
import ErrorState from "src/components/error-state";
import ContentSkeleton from "src/components/content-skeleton";
import {
  fetchNewestTraceId,
  scoreAnalyticsKeys,
  useScoreAnalytics,
  useScoreOverview,
} from "src/api/project/score-analytics";
import { useUrlState } from "src/routes/hooks/use-url-state";
import { useObserveHeader } from "src/sections/project/context/ObserveHeaderContext";
import useObserveProjectPermissions from "src/sections/project/useObserveProjectPermissions";
import { OBSERVE_LIST_REFRESH_EVENT } from "../observeEvents";
import { observePresetDateFilter } from "../timeWindowPresets";
import { useObserveUrlDateFilter } from "../LLMTracing/useLLMTracingFilters";
import { useStepLeft } from "../TracesDrawer/useBackStep";
import {
  NoScoresHere,
  NoScoresYet,
  RangeTooLong,
  TooManyScores,
} from "./NoScores";
import OneScore from "./OneScore";
import OpenedItem from "./OpenedItem";
import ScoreControls, { ScoreCrumb } from "./ScoreControls";
import { CountedSince, SHOWN_PARAM } from "./ScorePart";
import ScoresOverview, {
  OverviewLead,
  OverviewLoading,
  OverviewTitle,
} from "./ScoresOverview";
import { isTooLong, toApiWindow } from "./scoreBars";
import { SOURCE_LABELS } from "./scoreText";

// The Annotation scores tab: all scores of the project, or the one named in
// the address (?score=, with ?compare= set against another). Who gave them and
// the dates are in the address too, so a link shows what its sender saw.

// Scores come in more slowly than traces: a month by default, so there is
// something to see and an equally long month to set it against.
const DEFAULT_RANGE = "30D";
const LONGEST_RANGE = "12M";

const errorText = (error) =>
  (typeof error?.result === "string" ? error.result : null) ??
  error?.detail ??
  error?.message ??
  "Annotation scores could not be loaded.";

/** Whether the server could not read what the address says in `field`. */
const isUnreadable = (error, field) =>
  error?.statusCode === 400 && String(errorText(error)).includes(field);

/** A score the project does not have, or no score's address at all. */
const isNotFound = (error) =>
  error?.statusCode === 404 ||
  error?.code === "not_found" ||
  isUnreadable(error, "label_id");

const timeZone = () => {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC";
  } catch {
    return "UTC";
  }
};

/** Reload and Auto refresh of the header read this page again. True while a
 * pressed Reload is under way. */
function useHeaderReload(observeId) {
  const queryClient = useQueryClient();
  const { setHeaderConfig } = useObserveHeader() ?? {};
  const [isReloading, setIsReloading] = useState(false);
  const read = useCallback(
    () => queryClient.invalidateQueries({ queryKey: scoreAnalyticsKeys.all }),
    [queryClient],
  );
  const refreshData = useCallback(() => {
    setIsReloading(true);
    Promise.resolve(read()).finally(() => setIsReloading(false));
    // Done here: the header need not ask the lists.
    return true;
  }, [read]);
  useEffect(() => {
    setHeaderConfig?.({ text: "Annotation scores", refreshData });
  }, [setHeaderConfig, refreshData]);
  useEffect(() => {
    const onRefresh = (event) => {
      const { observeId: project, target } = event.detail ?? {};
      if (project === observeId && !target) read();
    };
    window.addEventListener(OBSERVE_LIST_REFRESH_EVENT, onRefresh);
    return () =>
      window.removeEventListener(OBSERVE_LIST_REFRESH_EVENT, onRefresh);
  }, [observeId, read]);
  return { isReloading, read };
}

// Where each visited address of this page was scrolled to.
const scrolledTo = new Map();

/** The page scrolls inside itself, so the browser does not bring back where
 * it was: this does, once there is something to scroll. A score opened from
 * the page takes the focus to its title, or to the part the link leads to:
 * the row that was pressed is gone. */
function useKeptScroll(isReady, scoreId) {
  const { key, hash, state } = useLocation();
  const arrivedBy = useNavigationType();
  const ref = useRef(null);
  const shown = useRef(null);
  // A session that is open beside the page has a step of its own in the
  // history (OpenedItem): the page stays where it is, also when that is taken
  // back.
  const isBeside = Boolean(state?.openSession);
  const pageKey = useRef(key);
  if (!isBeside) pageKey.current = key;
  const placedAt = useRef(null);
  useLayoutEffect(() => {
    if (!isReady || !ref.current) {
      placedAt.current = null;
      return;
    }
    if (isBeside) return;
    const isOpened = shown.current !== null && shown.current !== scoreId;
    shown.current = scoreId;
    const isThere = arrivedBy === "POP" && placedAt.current === key;
    placedAt.current = key;
    if (isThere) return;
    if (arrivedBy === "POP") ref.current.scrollTop = scrolledTo.get(key) ?? 0;
    if (arrivedBy !== "PUSH") return;
    // A link can lead to one part of a score's page.
    const part = hash && ref.current.querySelector(`[id="${hash.slice(1)}"]`);
    if (part) part.scrollIntoView({ block: "start" });
    else ref.current.scrollTop = 0;
    // Without answers the first heading is the one that says so.
    if (isOpened && scoreId)
      (part || ref.current.querySelector("h1, h2"))?.focus({
        preventScroll: true,
      });
  }, [isReady, key, hash, arrivedBy, scoreId, isBeside]);
  const onScroll = (event) => {
    if (event.target === ref.current)
      scrolledTo.set(pageKey.current, ref.current.scrollTop);
  };
  return { ref, onScroll };
}

/** Who gave the scores to look at, from the address and to it. */
function useGiver() {
  const [source, setSource, clearSource] = useUrlState("source", "");
  const [person, setPerson, clearPerson] = useUrlState("person", "");
  const setGiver = useCallback(
    (nextSource, nextPerson = "") => {
      if (nextSource) setSource(nextSource);
      else clearSource();
      if (nextPerson) setPerson(nextPerson);
      else clearPerson();
    },
    [setSource, clearSource, setPerson, clearPerson],
  );
  // A giver nobody knows is none, as in a link that was typed.
  const known = Object.keys(SOURCE_LABELS).includes(source) ? source : "";
  return { source: person ? "human" : known, person, setGiver };
}

function ScoresPage({ observeId }) {
  const navigate = useNavigate();
  const { pathname, search } = useLocation();
  const [scoreId, , clearScore] = useUrlState("score", "");
  const [compareId, setCompareId, clearCompare] = useUrlState("compare", "");
  // Of a score with categories: the one the page is about, where one is marked.
  const [answer, setAnswer] = useUrlState("answer", "");
  const category = String(answer ?? "");
  const { source, person, setGiver } = useGiver();
  const { canEdit } = useObserveProjectPermissions();
  const { isReloading, read } = useHeaderReload(observeId);
  // Loaded again with a session open beside it, the page has none.
  useStepLeft("openSession");
  const defaultDate = useMemo(
    () => ({
      dateFilter: observePresetDateFilter(DEFAULT_RANGE),
      dateOption: DEFAULT_RANGE,
    }),
    [],
  );
  const [addressDate, setDate] = useObserveUrlDateFilter(
    "scoreDateFilter",
    defaultDate,
  );
  // Dates that cannot be read are none: the page and its button both say the
  // range that is shown.
  const readable = toApiWindow(
    addressDate?.dateFilter,
    addressDate?.dateOption,
  );
  const { dateFilter, dateOption } = readable ? addressDate : defaultDate;
  const isOne = Boolean(scoreId);

  const range = useMemo(
    () => toApiWindow(dateFilter, dateOption),
    [dateFilter, dateOption],
  );
  const tooLong = isTooLong(range);
  const shared = useMemo(
    () => ({
      ...range,
      ...(source && { score_source: source }),
      ...(person && { annotator_id: person }),
    }),
    [range, source, person],
  );
  const oneParams = useMemo(
    () => ({
      ...shared,
      label_id: scoreId,
      timezone: timeZone(),
      ...(category && { category }),
      ...(compareId &&
        compareId !== scoreId && { compare_label_id: compareId }),
    }),
    [shared, scoreId, category, compareId],
  );
  const overviewQuery =
    useScoreOverview(observeId, shared, { enabled: !isOne && !tooLong }) ?? {};
  const oneQuery =
    useScoreAnalytics(observeId, oneParams, {
      enabled: isOne && !tooLong,
    }) ?? {};
  const { data, isLoading, isError, error, refetch, isFetching } = isOne
    ? oneQuery
    : overviewQuery;

  // A score or comparison the project doesn't have (deleted, a link from
  // another project, or no score's address at all) is dropped: the page falls
  // back to what there is.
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
  const isNobody =
    isError && Boolean(person) && isUnreadable(error, "annotator_id");
  useEffect(() => {
    if (isNobody) setGiver("");
  }, [isNobody, setGiver]);

  // All scores of the project and each of them keep the giver and the dates.
  const hrefWith = useCallback(
    (id) => {
      const params = new URLSearchParams(search);
      params.delete("compare");
      params.delete("answer");
      params.delete(SHOWN_PARAM);
      if (id) params.set("score", id);
      else params.delete("score");
      const query = params.toString();
      return query ? `${pathname}?${query}` : pathname;
    },
    [pathname, search],
  );

  const setRange = useCallback(
    (picked, option = "Custom") =>
      setDate((current) => ({
        ...(current && typeof current === "object" ? current : {}),
        dateFilter: picked,
        dateOption: option,
      })),
    [setDate],
  );

  // The newest trace, with the annotation form at hand.
  const [annotated, setAnnotated] = useState(null);
  const annotateNewest = useCallback(async () => {
    const list = `/dashboard/observe/${observeId}/llm-tracing?tab=traces&selectedTab=trace`;
    try {
      const traceId = await fetchNewestTraceId(observeId);
      if (!traceId) {
        navigate(list);
        return;
      }
      setAnnotated({
        entries: [{ item: { source_type: "trace", trace_id: traceId } }],
        index: 0,
        annotate: true,
      });
    } catch {
      navigate(list);
    }
  }, [observeId, navigate]);
  const onAnnotate = canEdit ? annotateNewest : undefined;

  // Placeholder data of the score shown before is not this score's.
  const report =
    isOne && data?.distribution?.label?.id === scoreId ? data : null;
  const overview = !isOne && data?.scores ? data : null;
  const isNarrowed = Boolean(source || person);
  // Of more names than are listed, one left out can have been given.
  const isNew =
    overview !== null &&
    !overview.scores.length &&
    !overview.last_at &&
    !overview.labels_truncated &&
    !isNarrowed;
  const givers =
    (report ? report.details?.given_by : overview?.given_by) ??
    data?.given_by ??
    [];
  const givenBy = {
    source,
    person: person
      ? {
          id: person,
          name:
            givers.find((entry) => entry.annotator_id === person)?.name ?? null,
        }
      : null,
  };

  let body;
  if (tooLong) {
    body = (
      <RangeTooLong
        onYear={() =>
          setRange(observePresetDateFilter(LONGEST_RANGE), LONGEST_RANGE)
        }
      />
    );
  } else if (isError && error?.code === "too_many_scores") {
    body = (
      <TooManyScores
        detail={errorText(error)}
        dateFilter={dateFilter}
        onRange={setRange}
      />
    );
  } else if (isError && !notFound && !isNobody) {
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
      <>
        <CountedSince at={report.counted_from} />
        <OneScore
          projectId={observeId}
          report={report}
          source={source}
          person={givenBy.person}
          labels={report.labels}
          compareId={compareId}
          onCompare={(id) => (id ? setCompareId(id) : clearCompare())}
          onFollow={setAnswer}
          onSaved={read}
        />
      </>
    ) : (
      <NoScoresHere
        projectId={observeId}
        label={report.distribution.label}
        givenBy={givenBy}
        lastAt={report.details?.last_at}
        dateFilter={dateFilter}
        onRange={setRange}
        onEveryone={() => setGiver("")}
        onAnnotate={onAnnotate}
      />
    );
  } else if (overview) {
    if (overview.scores.length) {
      body = (
        <>
          <OverviewLead overview={overview} />
          <ScoresOverview
            overview={overview}
            scoreHref={hrefWith}
            givenBy={givenBy}
          />
        </>
      );
    } else if (isNew) {
      body = (
        <NoScoresYet
          projectId={observeId}
          labels={overview.unscored}
          onAnnotate={onAnnotate}
        />
      );
    } else {
      body = (
        <NoScoresHere
          givenBy={givenBy}
          lastAt={overview.last_at}
          countedFrom={overview.counted_from}
          dateFilter={dateFilter}
          onRange={setRange}
          onEveryone={() => setGiver("")}
        />
      );
    }
  } else {
    body = isOne ? (
      <ContentSkeleton variant="panel" label="Loading annotation scores" />
    ) : (
      <OverviewLoading />
    );
  }

  // The name is known before the score is read when it was a row just now.
  const listed = overviewQuery.data;
  const labels = data?.labels ?? [
    ...(listed?.scores ?? []).map((row) => row.label),
    ...(listed?.unscored ?? []),
  ];
  const name =
    report?.distribution.label.name ??
    labels.find((label) => label.id === scoreId)?.name;
  const scroll = useKeptScroll(Boolean(report || overview), scoreId);
  // Reading again in the background changes nothing on the page; other dates
  // or another giver, and a pressed Reload, are seen to be under way.
  const isBusy =
    isReloading ||
    (isFetching &&
      !isLoading &&
      Boolean((isOne ? oneQuery : overviewQuery).isPlaceholderData));

  return (
    <Box
      ref={scroll.ref}
      onScroll={scroll.onScroll}
      sx={{ p: { xs: 1.5, md: 2 }, overflow: "auto", height: 1 }}
    >
      <Box sx={{ maxWidth: 1280 }}>
        <Stack
          direction="row"
          gap={1.5}
          alignItems="flex-start"
          justifyContent="space-between"
          flexWrap="wrap"
          sx={{ mb: isOne ? 1.5 : 2 }}
        >
          <Box sx={{ flex: "1 1 320px", minWidth: 0 }}>
            {isOne ? (
              <ScoreCrumb
                name={name}
                scoreId={scoreId}
                labels={labels}
                scoreHref={hrefWith}
              />
            ) : (
              <OverviewTitle />
            )}
            {!isOne && missing && (
              <Box
                role="status"
                sx={{
                  fontSize: 12,
                  lineHeight: "18px",
                  mt: 0.5,
                  color: "text.secondary",
                }}
              >
                That score is not in this project.
                {overview?.scores.length > 0 && " These are the ones that are."}
              </Box>
            )}
          </Box>
          {/* Nothing to narrow down where there is no score at any time. */}
          {!isNew && (
            <ScoreControls
              givers={givers}
              source={source}
              person={person}
              onGiver={setGiver}
              dateFilter={dateFilter}
              dateOption={dateOption}
              setDate={setDate}
            />
          )}
        </Stack>
        <Box
          aria-busy={isBusy ? "true" : undefined}
          sx={{ transition: "opacity 150ms", opacity: isBusy ? 0.6 : 1 }}
        >
          {body}
        </Box>
      </Box>
      {annotated && (
        <OpenedItem
          projectId={observeId}
          // Asked to give one score: that one stands above the trace too.
          label={report?.distribution.label}
          form={report?.details?.form}
          scale={report?.details?.scale}
          opened={annotated}
          onMove={() => {}}
          onClose={() => setAnnotated(null)}
          onSaved={read}
        />
      )}
    </Box>
  );
}

ScoresPage.propTypes = { observeId: PropTypes.string };

export default function ScoreAnalyticsView() {
  const { observeId } = useParams();
  return (
    <>
      <Helmet>
        <title>Observe - Annotation scores</title>
      </Helmet>
      <ScoresPage key={observeId} observeId={observeId} />
    </>
  );
}
