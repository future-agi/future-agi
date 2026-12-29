import ErrorState from "src/components/error-state";
import React from "react";
import PropTypes from "prop-types";
import { Box, Button, Stack } from "@mui/material";
import { useInfiniteQuery } from "@tanstack/react-query";
import { Link as RouterLink } from "react-router-dom";
import axios, { endpoints } from "src/utils/axios";
import EvalStatusIndicator from "src/components/eval/EvalStatusIndicator";
import StatusBadge from "src/components/status-badge/StatusBadge";
import { EVAL_STATUS } from "src/utils/evalStatus";
import ContentSkeleton from "src/components/content-skeleton";
import { actionErrorMessage } from "src/sections/projects/requestErrors";
import { Press } from "./reader/ReaderParts";
import { dateOf, dayOf, clock } from "./reader/words";
import { readSessionEval } from "./sessionEvalRead";

// The tab checks again on its own while a result can still arrive: while the
// list is empty (a new result takes a few seconds to reach the read store) and
// while a row is still being scored. Each wait stops after a fixed number of
// checks, so a row that never finishes cannot keep the tab polling.
const POLL_MS = 5000;
const EMPTY_POLL_LIMIT = 12;
const IN_FLIGHT_POLL_LIMIT = 120;

const PASS_LABELS = ["Passed", "Pass"];
const FAIL_LABELS = ["Failed", "Fail"];

const isInFlight = (item) => {
  const { lifecycle } = readSessionEval(item);
  return lifecycle === EVAL_STATUS.PENDING || lifecycle === EVAL_STATUS.RUNNING;
};

// Same bands as before the design system: 0.7 and up passes, below 0.3 fails.
const bandOf = (score) => {
  if (score >= 0.7) return "success";
  return score >= 0.3 ? "warning" : "danger";
};

/** What one eval said: its score, its choice, or why there is neither. */
function Result({ item }) {
  const { score, label, errored, lifecycle } = readSessionEval(item);
  // Not finished (pending, running, skipped), or failed: that is the result.
  if (lifecycle || errored) {
    return (
      <EvalStatusIndicator
        status={lifecycle || "errored"}
        skippedReason={item.skipped_reason || item.reason}
      />
    );
  }
  let said = null;
  if (PASS_LABELS.includes(label)) {
    said = <StatusBadge status="passed" label={label} size="sm" />;
  } else if (FAIL_LABELS.includes(label)) {
    said = <StatusBadge status="failed" label={label} size="sm" />;
  } else if (label) said = <span>{label}</span>;
  if (score === null && !said) return <span className="dim">No score</span>;
  // The score of an answer to a question only says which answer it is, so in
  // green or red it would judge what the question does not.
  if (item.asked && said) return said;
  return (
    <>
      {typeof score === "number" && (
        <StatusBadge
          role={bandOf(score)}
          label={score.toFixed(2)}
          variant="badge"
          dot={false}
          size="sm"
        />
      )}
      {score !== null && typeof score !== "number" && (
        <span>{String(score)}</span>
      )}
      {said}
    </>
  );
}
Result.propTypes = { item: PropTypes.object.isRequired };

function Row({ item }) {
  const at = dateOf(item.created_at);
  const model = item.model || item.detail?.model;
  const about = [at && `${dayOf(at)}, ${clock(at)}`, model].filter(Boolean);
  return (
    <li>
      <b>{item.eval_name || "Eval"}</b>
      <span className="said">
        <Result item={item} />
      </span>
      {item.reason && (
        <p className="er" dir="auto">
          {item.reason}
        </p>
      )}
      {about.length > 0 && (
        <p className="evat">{about.join("\u00a0\u00b7 ")}</p>
      )}
    </li>
  );
}
Row.propTypes = { item: PropTypes.object.isRequired };

/** The evals of whole sessions, a hundred a page. The list, the tab's number
 * once they are read, and the AI's reading share them; only the list that is
 * open checks again by itself. */
export function useSessionEvals(
  sessionId,
  { enabled = true, pollIntervalMs = null } = {},
) {
  // Data updates already counted when checking began for the current session.
  const pollStart = React.useRef({ queryHash: null, updates: 0 });
  return useInfiniteQuery({
    queryKey: ["sessionEvalLogs", sessionId],
    initialPageParam: 0,
    // With its signal: a read of a session that somebody has gone on from is
    // taken back, and does not stand in the way of the next one's.
    queryFn: ({ pageParam, signal }) =>
      axios
        // page is 0-indexed on the backend (offset = page * page_size); the
        // response shape is { total, page, page_size, items }.
        .get(endpoints.project.getSessionEvalLogs(sessionId), {
          params: { page: pageParam, page_size: 100 },
          signal,
        })
        .then((res) => res.data?.result || { items: [], total: 0 }),
    getNextPageParam: (lastPage, pages) => {
      const loadedCount = pages.reduce(
        (count, page) => count + page.items.length,
        0,
      );
      return lastPage.items.length > 0 && loadedCount < lastPage.total
        ? lastPage.page + 1
        : undefined;
    },
    enabled: Boolean(sessionId) && enabled,
    // The tab says what failed.
    meta: { errorHandled: true },
    refetchInterval: (query) => {
      const { state } = query;
      if (pollIntervalMs === null || state.status !== "success") return false;
      if (pollStart.current.queryHash !== query.queryHash) {
        pollStart.current = {
          queryHash: query.queryHash,
          updates: state.dataUpdateCount,
        };
      }
      const checks = state.dataUpdateCount - pollStart.current.updates;
      const loaded =
        state.data?.pages?.flatMap((page) => page?.items || []) || [];
      let limit = 0;
      if (loaded.length === 0) limit = EMPTY_POLL_LIMIT;
      else if (loaded.some(isInFlight)) limit = IN_FLIGHT_POLL_LIMIT;
      return checks < limit ? pollIntervalMs : false;
    },
  });
}

/** The evals of single turns, which came with the words. */
function SingleTurns({ turns, onGo }) {
  return (
    <>
      <h3 className="evh">Single turns</h3>
      <ol className="evs">
        {turns.map((turn) => (
          <li key={turn.index}>
            <p>
              <Press className="ref" onClick={() => onGo?.(turn.index)}>
                {`Turn ${turn.index + 1}`}
              </Press>
            </p>
            {turn.evals.map((one) => (
              <p className="en" key={one.name}>
                <b>{one.name}</b>
                <span className="dim">{one.result}</span>
              </p>
            ))}
          </li>
        ))}
      </ol>
    </>
  );
}
SingleTurns.propTypes = {
  turns: PropTypes.array.isRequired,
  onGo: PropTypes.func,
};

/**
 * `turns`: the loaded turns of the conversation, for the evals of single
 * ones; `onGo(index)` leads to one. `newTask`: where a task is set up.
 */
const SessionEvalsList = ({
  sessionId,
  pollIntervalMs = POLL_MS,
  turns = [],
  onGo,
  newTask,
}) => {
  const {
    data,
    isLoading,
    isError,
    error,
    fetchNextPage,
    hasNextPage,
    isFetchingNextPage,
    isFetchNextPageError,
    refetch,
  } = useSessionEvals(sessionId, { pollIntervalMs });
  const single = turns.filter((turn) => turn.evals.length > 0);
  const singleTurns = single.length > 0 && (
    <SingleTurns turns={single} onGo={onGo} />
  );

  if (isLoading) {
    return (
      <Box sx={{ display: "flex", justifyContent: "center", py: 4 }}>
        <ContentSkeleton variant="rows" />
      </Box>
    );
  }

  // A failed background check keeps the rows already on screen.
  if (isError && !isFetchNextPageError && !data) {
    return (
      <>
        <ErrorState
          title="Failed to load session evals"
          detail={actionErrorMessage(error, {
            fallback: "Couldn't load evals for this session.",
          })}
          onRetry={() => refetch()}
          sx={{ height: "auto", flexGrow: 0 }}
        />
        {singleTurns}
      </>
    );
  }

  const items = data?.pages.flatMap((page) => page.items) || [];
  return (
    <>
      {items.length > 0 && singleTurns && (
        <h3 className="evh">Whole session</h3>
      )}
      {items.length > 0 && (
        <ol className="evs">
          {items.map((item) => (
            <Row key={item.id} item={item} />
          ))}
        </ol>
      )}
      {items.length === 0 && (
        <div className="gone">
          <p className="lead">No evals of this session yet</p>
          <p>
            {"Set up a task with row type "}
            <b>Sessions</b>
            {" to evaluate whole sessions."}
          </p>
          {newTask && (
            <Button
              variant="outlined"
              color="inherit"
              size="medium"
              component={RouterLink}
              to={newTask}
            >
              New task
            </Button>
          )}
        </div>
      )}
      {hasNextPage && (
        <Stack alignItems="center" spacing={1} sx={{ py: 2 }}>
          {isFetchNextPageError && (
            <ErrorState
              title="Failed to load more session evals"
              detail={error?.message || "unknown error"}
              sx={{ height: "auto", flexGrow: 0 }}
            />
          )}
          {/* Background checks never lock Load more. */}
          <Button
            variant="outlined"
            disabled={isFetchingNextPage}
            onClick={() => fetchNextPage()}
          >
            {isFetchingNextPage
              ? "Loading more..."
              : isFetchNextPageError
                ? "Retry loading more"
                : "Load more"}
          </Button>
        </Stack>
      )}
      {singleTurns}
    </>
  );
};

SessionEvalsList.propTypes = {
  sessionId: PropTypes.string,
  pollIntervalMs: PropTypes.number,
  turns: PropTypes.array,
  onGo: PropTypes.func,
  newTask: PropTypes.string,
};

export default SessionEvalsList;
