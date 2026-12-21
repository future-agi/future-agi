import React from "react";
import { Helmet } from "react-helmet-async";
import { useParams } from "react-router-dom";
import { Box } from "@mui/material";
import LeaderboardsList from "src/sections/common/Leaderboards/LeaderboardsList";
import LeaderboardBoard from "src/sections/common/Leaderboards/LeaderboardBoard";

export default function Leaderboards() {
  const { leaderboardId } = useParams();
  return (
    <>
      <Helmet>
        <title>Leaderboards</title>
      </Helmet>
      <Box
        data-testid="leaderboards-page"
        sx={{ p: 2, width: "100%", minWidth: 0 }}
      >
        {leaderboardId ? (
          <LeaderboardBoard id={leaderboardId} />
        ) : (
          <LeaderboardsList />
        )}
      </Box>
    </>
  );
}
