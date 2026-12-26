import React from "react";
import Box from "@mui/material/Box";
import { Helmet } from "react-helmet-async";
import { Outlet, useLocation } from "react-router-dom";
import CompareWrapperView from "src/sections/experiment-detail/CompareWrapperView";
import {
  leaderboardLanding,
  LeaderboardRunPageTitle,
} from "src/sections/experiment-detail/LeaderboardRunHeading";
import RunActionConfirmHost from "src/sections/develop-detail/Experiment/RunActionConfirmHost";
import { useDsxOnlyCompareRedirect } from "src/sections/experiment-detail-classic/dsxOnlyRoute";
import { classifyLegacyCompare } from "src/utils/legacyRunIds";

/**
 * Compare runs page (PRODUCT-SPEC §2.1, L6):
 * `/dashboard/develop/:dataset/compare/data|matrix|summary`. CompareWrapperView
 * renders the header, the Data · Matrix · Summary tabs and the body of the tab in
 * the last path segment.
 * Prototype builds and builds with SHOW_UNRELEASED_PARTS select this surface.
 * Other builds land on the dataset page; experimentsBasic does not select it.
 */
export default function DatasetCompare() {
  const { pathname, search } = useLocation();
  const hidden = useDsxOnlyCompareRedirect();
  if (hidden) return hidden;
  // R3: `/compare/tasks` is the full-width side-by-side page (its own route,
  // pages/dashboard/Develop/TaskCompare.jsx); never wrap it in compare tabs.
  if (/\/compare\/tasks\/?$/.test(pathname)) return null;
  // Bare `/compare`: let the index route redirect to the default tab first.
  const match = /\/compare\/(data|matrix|paths|summary)\/?$/.exec(pathname); // R4-F frozen line
  if (!match) return <Outlet />;
  const tab = match[1];
  const blocked = classifyLegacyCompare(search);
  const landing =
    !blocked && tab === "data" ? leaderboardLanding(search) : null;
  return (
    <>
      {/* One run opened from a leaderboard: titled as the board names it. */}
      {landing ? (
        <LeaderboardRunPageTitle landing={landing} />
      ) : (
        <Helmet>
          <title>Compare runs</title>
        </Helmet>
      )}
      {/* Own the overflow here, inside the dashboard's Ask AI gutter.
          The grid's minimum height can otherwise spill into the gutter. */}
      <Box
        sx={{
          display: "flex",
          flexDirection: "column",
          flex: 1,
          minHeight: 0,
          minWidth: 0,
          overflow: "auto",
        }}
      >
        <CompareWrapperView tab={tab} />
      </Box>
      {/* This host sits outside the wrapper and must not retain a warm dialog. */}
      {!blocked && <RunActionConfirmHost />}
    </>
  );
}
