import React from "react";
import PropTypes from "prop-types";
import { Link, Stack, Typography } from "@mui/material";
import { Link as RouterLink } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";

const BOARDS_PATH = "/dashboard/develop/leaderboards";
const BOARD_ID = /^\/dashboard\/develop\/leaderboards\/([^/?#]+)/;
// The query key of one board's read (useLeaderboards.leaderboardKey).
const boardKey = (id) => ["w5", "leaderboards", "one", id];

/** The board's name from the read its page left in the cache, else null. */
export function cachedBoardName(queryClient, id) {
  if (!id) return null;
  const name = queryClient?.getQueryData(boardKey(id))?.data?.result?.definition
    ?.name;
  return typeof name === "string" && name.trim() ? name.trim() : null;
}

const Slash = () => (
  <Typography typography="s1" color="text.disabled" aria-hidden>
    /
  </Typography>
);

/**
 * `Leaderboards / <board> /` before a page's title when it was opened from a
 * leaderboard (`from`): the list, then the board with its sort, one click
 * each. The board reads "Leaderboard" when its name is not at hand.
 */
export default function LeaderboardCrumbs({ from }) {
  const queryClient = useQueryClient();
  const id = BOARD_ID.exec(from ?? "")?.[1] ?? null;
  const name = cachedBoardName(queryClient, id);
  return (
    <Stack
      component="nav"
      aria-label="Breadcrumb"
      direction="row"
      alignItems="center"
      gap={0.75}
      data-testid="compare-breadcrumb"
      sx={{ minWidth: 0 }}
    >
      <Link
        component={RouterLink}
        to={BOARDS_PATH}
        color="text.secondary"
        underline="hover"
        typography="s1"
        noWrap
      >
        Leaderboards
      </Link>
      <Slash />
      {id ? (
        <>
          <Link
            component={RouterLink}
            to={from}
            color="text.secondary"
            underline="hover"
            typography="s1"
            noWrap
            title={name ?? undefined}
            sx={{ display: "block", maxWidth: { xs: 140, sm: 240 } }}
          >
            {name ?? "Leaderboard"}
          </Link>
          <Slash />
        </>
      ) : null}
    </Stack>
  );
}

LeaderboardCrumbs.propTypes = {
  from: PropTypes.string,
};
