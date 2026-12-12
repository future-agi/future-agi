import React from "react";
import PropTypes from "prop-types";
import { Helmet } from "react-helmet-async";
import { Link, Stack, Typography } from "@mui/material";
import { Link as RouterLink } from "react-router-dom";
import { useLeaderboard } from "src/sections/common/Leaderboards/useLeaderboards";
import LeaderboardCrumbs from "./LeaderboardCrumbs";
import { parseRunsParam } from "./results/useResultsUrlState";

/** One run with a specific leaderboard to go back to is a board landing. */
export function leaderboardLanding(search) {
  const params = new URLSearchParams(search);
  const from = params.get("from") ?? "";
  const boardId =
    /^\/dashboard\/develop\/leaderboards\/([^/?#]+)(?:\/?(?:[?#]|$))/.exec(
      from,
    )?.[1];
  const runs = parseRunsParam(params.get("runs"));
  return boardId && runs.length === 1
    ? { runId: runs[0], from, boardId }
    : null;
}

function boardRunTitle(row) {
  const name = row?.name?.trim();
  if (!name) return null;
  return row.rank > 0 ? `#${row.rank} ${name}` : name;
}

const landingShape = PropTypes.shape({
  runId: PropTypes.string.isRequired,
  from: PropTypes.string.isRequired,
  boardId: PropTypes.string,
});

/** The board's read (the same one, and cache entry, as the board page). */
function useBoardRun(landing) {
  const { data: board } = useLeaderboard(landing?.boardId ?? null);
  return {
    row: [...(board?.rows ?? []), ...(board?.unranked ?? [])].find(
      (row) => row.run_id === landing?.runId,
    ),
    boardName: board?.definition?.name?.trim(),
  };
}

/** The tab title of one leaderboard run: "<#rank run> · <board>". */
export function LeaderboardRunPageTitle({ landing }) {
  const { row, boardName } = useBoardRun(landing);
  const title = boardRunTitle(row);
  return (
    <Helmet>
      <title>
        {title && boardName
          ? `${title} · ${boardName}`
          : title || "Run results"}
      </title>
    </Helmet>
  );
}
LeaderboardRunPageTitle.propTypes = { landing: landingShape.isRequired };

/**
 * The header of one leaderboard run's results: `Leaderboards / <board> /`,
 * then the run as the board names it (rank and name), and its dataset.
 * While the board's read loads, the run reads as `fallbackName`.
 */
export default function LeaderboardRunHeading({
  landing,
  fallbackName,
  datasetName,
  datasetHref,
}) {
  const { row } = useBoardRun(landing);
  const title = boardRunTitle(row) ?? fallbackName ?? null;
  return (
    <>
      <LeaderboardCrumbs from={landing.from} />
      {title ? (
        <Typography
          component="h1"
          typography="m3"
          fontWeight="fontWeightSemiBold"
          data-testid="leaderboard-run-title"
          sx={{ minWidth: 0, overflowWrap: "anywhere" }}
        >
          {title}
        </Typography>
      ) : null}
      <Stack direction="row" alignItems="center" gap={0.5} sx={{ minWidth: 0 }}>
        <Typography typography="s1" color="text.secondary" noWrap>
          Run
        </Typography>
        {datasetName ? (
          <Typography typography="s1" color="text.secondary" noWrap>
            {" · "}
            <Link
              component={RouterLink}
              to={datasetHref}
              color="inherit"
              underline="hover"
            >
              {datasetName}
            </Link>
          </Typography>
        ) : null}
      </Stack>
    </>
  );
}

LeaderboardRunHeading.propTypes = {
  landing: landingShape.isRequired,
  fallbackName: PropTypes.string,
  datasetName: PropTypes.string,
  datasetHref: PropTypes.string,
};
