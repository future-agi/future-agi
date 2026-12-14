// A list row's leader: "gpt-4o · concise-v2 · 95.0% Answer correctness", read
// with the board's own rules (the board read, limit 1). Each row has its own
// loading state; a read that fails or times out reads "Leader unavailable"
// with Retry.
import React from "react";
import PropTypes from "prop-types";
import { Button, Skeleton, Stack, Typography } from "@mui/material";
import { BestMark } from "src/sections/common/Leaderboards/BoardParts";
import { leaderLine } from "src/sections/common/Leaderboards/leaderboardModel";
import { useBoardLeader } from "src/sections/common/Leaderboards/useLeaderboards";

/**
 * The state of a row's leader read, shared by the leader line, the eval chips
 * and the sources chip of one row: "skip" (the board's runs cannot be read),
 * "failed", "loading" or "ready".
 */
export function useRowLeader(board) {
  const skip = Boolean(board.read_error);
  const q = useBoardLeader(board.id, !skip);
  let state = "loading";
  // A failed or paused refetch keeps the names and leader already read.
  if (skip) state = "skip";
  else if (q.data) state = "ready";
  else if (q.isError || q.isPaused) state = "failed";
  return {
    state,
    read: state === "ready" ? q.data : null,
    retrying: Boolean(q.isFetching),
    retry: () => q.refetch?.(),
  };
}

const LEADER_UNAVAILABLE = "Leader unavailable";

/**
 * @param {boolean} [wrap]  a phone card: the line is labelled "Leader" and
 *   wraps onto a second line instead of being cut short.
 */
export default function LeaderboardLeader({ board, wrap = false }) {
  const { state, read, retrying, retry } = useRowLeader(board);
  const sortKey = board.sort?.column ?? board.definition?.sort?.column;
  if (state === "skip" || state === "failed")
    return (
      <Stack
        direction="row"
        alignItems="center"
        gap={0.5}
        sx={{ minWidth: 0 }}
        data-testid="leaderboards-list-leader"
      >
        <Typography
          variant="body2"
          color="text.secondary"
          noWrap
          title={board.read_error ?? undefined}
        >
          {LEADER_UNAVAILABLE}
        </Typography>
        {state === "failed" && (
          <Button
            size="small"
            variant="text"
            color="primary"
            disabled={retrying}
            onClick={retry}
            data-testid="leaderboards-list-leader-retry"
            sx={{ minWidth: 0, px: 0.75, py: 0, typography: "body2" }}
          >
            {retrying ? "Retrying…" : "Retry"}
          </Button>
        )}
      </Stack>
    );
  if (state === "loading")
    return (
      <Skeleton
        variant="text"
        width={180}
        aria-label="Loading leader"
        data-testid="leaderboards-list-leader-skeleton"
      />
    );
  const line = leaderLine(read, sortKey);
  if (wrap && line)
    return (
      <Stack
        direction="row"
        alignItems="flex-start"
        gap={0.75}
        sx={{ minWidth: 0 }}
        data-testid="leaderboards-list-leader"
      >
        <Typography
          variant="caption"
          color="text.secondary"
          sx={{ flexShrink: 0, lineHeight: "20px" }}
        >
          Leader
        </Typography>
        <Stack
          direction="row"
          alignItems="flex-start"
          gap={0.5}
          sx={{ minWidth: 0 }}
        >
          <BestMark size={14} label="Leader" />
          <Typography
            variant="body2"
            data-testid="leaderboards-list-leader-line"
            sx={{ minWidth: 0, overflowWrap: "anywhere", mt: "-1px" }}
          >
            {line}
          </Typography>
        </Stack>
      </Stack>
    );
  return (
    <Stack
      direction="row"
      alignItems="center"
      gap={0.5}
      sx={{ minWidth: 0 }}
      data-testid="leaderboards-list-leader"
    >
      {line ? (
        <>
          <BestMark size={14} label="Leader" />
          <Typography
            variant="body2"
            noWrap
            title={line}
            data-testid="leaderboards-list-leader-line"
          >
            {line}
          </Typography>
        </>
      ) : (
        <Typography variant="body2" color="text.secondary">
          No ranked runs yet
        </Typography>
      )}
    </Stack>
  );
}

LeaderboardLeader.propTypes = {
  board: PropTypes.shape({
    id: PropTypes.string,
    read_error: PropTypes.string,
    sort: PropTypes.object,
    definition: PropTypes.object,
  }).isRequired,
  wrap: PropTypes.bool,
};
