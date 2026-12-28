import React, { useEffect, useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import { useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { Box, Skeleton, Stack, Typography } from "@mui/material";
import ErrorState from "src/components/error-state";
import { unitWords } from "../api/configApi";
import { defaultMeasureId } from "../measures";
import { Results } from "../TopicViews";
import { liveReadKey, useLiveRead } from "./liveApi";
import {
  currentWindow,
  liveRows,
  liveTopicPath,
  noFeelingRow,
  reportWindow,
  scopeParams,
} from "./liveModel";

// The topics of a project whose first 30 days are still being sorted: the
// list as bars, with the counts so far. This week is sorted before the days
// before it, so nothing is set against an earlier period yet, and the views
// and pages that read more than counts wait for the sort to end.

const DAYS = "7";
const nothing = () => {};

/** Whether the first sort has found topics for the grouping to show. */
// eslint-disable-next-line react-refresh/only-export-components
export const hasFirstTopics = (config, lensId) =>
  Number(config?.topics_per_lens?.[lensId]) > 0;

/**
 * Whether the sort is still looking for the first topics: nothing is sorted
 * and no grouping has a topic, so there is no share of it to show.
 */
// eslint-disable-next-line react-refresh/only-export-components
export const findingTopics = (config) =>
  config?.status === "backfilling" &&
  !(config.backfill?.done > 0) &&
  !Object.values(config.topics_per_lens ?? {}).some((n) => n > 0);

export default function FirstSortTopics({ projectId, config, lens }) {
  const client = useQueryClient();
  const words = unitWords(config);
  const basic = config.reading_mode === "basic";
  // The window the page opened on: the sort reads what came before it.
  const [end] = useState(() => currentWindow());
  const params = scopeParams({
    projectId,
    lens: lens.id,
    range: reportWindow(DAYS, end),
    measure: basic ? "error_share" : defaultMeasureId(lens.id),
    filters: [],
    compare: "none",
  });
  const overview = useLiveRead("overview", params);
  // Each batch the settings read reports is counted in the list too.
  const done = config.backfill?.done ?? 0;
  const counted = useRef(done);
  const key = JSON.stringify(liveReadKey("overview", params));
  useEffect(() => {
    if (counted.current === done) return;
    counted.current = done;
    client.invalidateQueries({ queryKey: JSON.parse(key) });
  }, [client, done, key]);
  const source = overview.data;
  const topics = useMemo(
    () => liveRows(source, null, null, basic, Number(DAYS)),
    [source, basic],
  );
  if (!source)
    return overview.isError ? (
      <ErrorState
        title="Could not read the topics found so far"
        onRetry={overview.refetch}
      />
    ) : (
      <Skeleton variant="rounded" height={290} aria-label="Loading topics" />
    );
  // A topic page compares and explains, so it opens once there is a week
  // before to set this one against.
  const wait = (event) => {
    const link = event.target.closest?.("a[href]");
    if (!link) return;
    event.preventDefault();
    event.stopPropagation();
    enqueueSnackbar("Topic pages open when the first sort is done.", {
      variant: "info",
    });
  };
  return (
    <Stack gap={1.5} data-testid="first-sort-topics">
      <Typography variant="s1" color="text.secondary">
        Counts so far for the last 7 days, which are sorted first. What changed,
        Explore and the topic pages open when all 30 days are done.
      </Typography>
      {topics.some((topic) => topic.sessions > 0) ? (
        <Box onClickCapture={wait} sx={{ display: "contents" }}>
          <Results
            key={lens.id}
            topics={topics}
            model={{
              ...source,
              splits: [],
              source: "live",
              basic,
              subset: true,
            }}
            view="bars"
            lens={lens}
            topicPath={(topic) => liveTopicPath({ ...params, basic }, topic)}
            onOpen={nothing}
            handoffs={{ live: true }}
            noProblem={lens.id === "short" ? source.no_problem : null}
            noFeeling={noFeelingRow(source, lens.id)}
          />
        </Box>
      ) : (
        <Typography variant="s1" sx={{ py: 3 }}>
          {`None of the ${words.many} sorted so far are from the last 7 days.`}
        </Typography>
      )}
    </Stack>
  );
}

FirstSortTopics.propTypes = {
  projectId: PropTypes.string.isRequired,
  config: PropTypes.object.isRequired,
  lens: PropTypes.object.isRequired,
};
